"""MCP server exposing the hotato evaluation and its local fleet control plane.

Run it (zero-install):

    uvx --from "hotato[mcp]" hotato-mcp

or, if installed:

    python -m hotato.mcp_server

The server is stdlib-only (:mod:`hotato.mcp_protocol`); the ``mcp`` extra is
kept so the documented install line keeps working. It speaks MCP over stdio at
protocol 2026-07-28 (stateless, per-request ``_meta``) and, for clients that
open with ``initialize``, at 2025-11-25, 2025-06-18, 2025-03-26 and 2024-11-05.
Every tool advertises a ``title``, ``annotations`` and an ``outputSchema`` and
returns ``structuredContent`` plus ``resource_link`` blocks for the files it
wrote (to clients at 2025-06-18 or later); the package's JSON Schemas are
resources and the main workflows are prompts.

It exposes a local tool set: one scoring tool,
``voice_eval_run`` (whose schema states the scope and ceiling and which
returns the same JSON envelope as the CLI), counterexample compile/verify/
reproduce tools, plus fleet tools. Fleet reads
read/verify/propose over a local fleet workspace (``fleet_status``,
``candidate_list``, ``candidate_inspect``, ``contract_list``, ``trial_explain``,
``experiment_status``, ``artifact_verify``, ``experiment_propose``); three are
clone-scoped actions that recompute, never deploy (``experiment_create``,
``experiment_run``, ``clone_cleanup``). None of them deploys to production; the
deployment approval always stays a human gate. Everything runs locally; no audio
leaves the machine.

The core-loop tools mirror the CLI one command each (``check``, ``scan``,
``pull``, ``health``, ``pin``, ``prove``, ``run_scenarios``, ``list_scenarios``,
``generate_scenarios``, ``describe_metrics``, ``describe``, ``list_incidents``)
and return the JSON that command prints with ``--format json``; ``pull`` and
``health`` are the only ones that reach the network (the stack's own recording
API, with stored credentials).

Every tool response carries a uniform control envelope (plan §17): four keys ride
on EVERY response -- ``evidence_status`` (or null for a pure read that carries no
verdict), ``refusal_reason`` (or null), ``artifact_digests`` (a list, or []), and
``pending_irreversible_action`` (the exact human-gated action still pending, e.g.
deployment approval, or null) -- so an autonomous caller parses one shape.
"""

from __future__ import annotations

import os
import sys
from typing import Optional

from . import errors as _errors
from . import evidence as _evidence
from .core import LIMITS, SUITE_ID, process_exit_code, run_single, run_suite
from .errors import open_regular as _open_regular

_TOOL_DESCRIPTION = f"""\
Offline turn-taking analysis and regression evidence for dual-channel
voice-agent recordings, built from your own call recordings. Score a call
recording and return a machine-readable verdict with an actionable, honest fix
for each failing event.

WHAT IT MEASURES (scope): barge-in, turn-taking, overlap / talk-over, and
backchannel handling. For each event it returns three objective TIMING signals:
did_yield (did the agent stop for the caller), seconds_to_yield (latency of that
yield), and talk_over_sec (overlapping seconds before it yielded).

TWO MODES:
  * single recording  -> pass `stereo` (a two-channel WAV, caller on one channel
                         and agent on the other) OR both `caller` and `agent`
                         mono WAV paths. Set `expect` to "yield" (the agent
                         should stop for the caller) or "hold" (the caller event
                         is a backchannel and the agent should keep the floor).
  * battery           -> pass suite="{SUITE_ID}" to run the bundled 8-scenario
                         labelled battery shipped inside the package.

REPORT (optional): set `report_path` to also write the self-contained HTML
report (per-event timelines + analytics, offline, zero external requests) to
that path. The returned envelope then carries `report_path` (absolute path);
everything else in the envelope is unchanged. Purely additive.

TRANSCRIPT (optional, opt-in, default off): set `transcribe=true` on a single
recording (`stereo`, or `caller`+`agent`) to attach a plain-text transcript as
CONTEXT -- so a reader can see WHAT was said next to WHEN the timing engine
says it was said. This requires the optional `[transcribe]` extra
(faster-whisper); when it is not installed, the call cleanly refuses
(`error_code: "backend_unavailable"`, naming `pip install 'hotato[transcribe]'`)
instead of crashing. A transcript is an aid, never an accuracy improvement: it
NEVER changes did_yield / seconds_to_yield / talk_over_sec or any other
timing/verdict field -- the energy VAD stays the pinned reference, and running
the same recording with `transcribe=true` produces byte-identical timing
numbers to the same run without it. Not yet supported with `suite`. On success
the envelope additionally carries a top-level `transcript` block (text,
segments, model/device provenance) and each event gains a `transcript_context`
key (the overlapping transcript text for that event's window); both are purely
additive. Every transcription is content-addressed and cached (a repeat call
over the same audio+settings replays byte-identical and skips the model,
recorded on `transcript.cache`); set `transcribe_no_cache=true` to force a
fresh re-transcription that DIFFS against any cached baseline and surfaces
drift, never silently overwriting a mismatch.

FIX MAP: every failing event carries a fix. fix_class is one of:
  * "config"            - a concrete knob for the named `stack`
                          (livekit|pipecat|vapi|generic), with the direction to
                          move it and the honest trade-off it makes. No upsell.
  * "engagement-control"- the failure is a discrimination problem (a genuine bid
                          for the floor vs a backchannel / speech not addressed
                          to the agent) that a single sensitivity dial cannot
                          solve; points, high level and with no numbers, at an
                          engagement-control / addressee-detection layer.

HONEST SCOPE AND LIMITS (read before trusting a number):
  * Method: {LIMITS['method']}
  * There is NO accuracy percentage and none is implied. These are reproducible
    timing measurements with every threshold exposed and every frame inspectable.
  * Ceiling: {LIMITS['ceiling']}
  * Best input: {LIMITS['best_input']}
  * It does NOT do: speaker identification (a diarizer assigns anonymous
    SPEAKER_00/01; it never says who a person is), transcription, or emotion
    detection, and it makes no claim about any vendor's internal accuracy. A
    single-channel (mono) recording is scorable via the opt-in, quality-gated
    diarization front-end, labeled indicative below the confidence bar.
  * Offline: runs locally; no audio egress.

SCHEMA: the returned envelope's shape is documented at https://hotato.dev/schema/envelope.v1.json (schema_version "1", additive-only).
RUN THIS SERVER (zero-install): `uvx --from "hotato[mcp]" hotato-mcp` (the bare `uvx hotato-mcp`, with no `--from`, fails).
"""


def _guard_report_path(report_path: str) -> str:
    """Validate an MCP-supplied ``report_path`` before it is written.

    This tool is called by an LLM agent, possibly acting on untrusted content it
    is summarising (a transcript / document that could carry an injected
    'write to ~/.ssh/authorized_keys' instruction). ``write_report`` does a bare
    truncate-and-overwrite, so the destination is validated here:

      * when ``HOTATO_MCP_REPORT_DIR`` is set, the resolved real path MUST stay
        inside that directory (no absolute escape, no ``..`` traversal);
      * an EXISTING destination is only overwritten if it is already a
        hotato-produced report (carries the ``hotato`` marker), so the tool can
        never clobber an arbitrary pre-existing file.

    Raises ValueError (surfaced as the shared structured error) on refusal."""
    import tempfile

    real = os.path.realpath(os.path.expanduser(report_path))
    base = os.environ.get("HOTATO_MCP_REPORT_DIR", "").strip()
    if base:
        base_real = os.path.realpath(os.path.expanduser(base))
        base_label = f"HOTATO_MCP_REPORT_DIR ({base})"
    else:
        # SANDBOX BY DEFAULT. Without an explicit HOTATO_MCP_REPORT_DIR the write
        # is still confined -- to the OS temp directory -- so an agent (or
        # untrusted content steering it) can never make this tool drop an HTML
        # file at an arbitrary sensitive path (~/.ssh/authorized_keys, a source
        # file, a shell rc, /etc/...). Operators who want reports elsewhere set
        # HOTATO_MCP_REPORT_DIR explicitly.
        base_real = os.path.realpath(tempfile.gettempdir())
        base_label = (
            f"the OS temp directory ({tempfile.gettempdir()}); set "
            "HOTATO_MCP_REPORT_DIR to write reports elsewhere"
        )
    try:
        inside = os.path.commonpath([base_real, real]) == base_real
    except ValueError:  # different drives (Windows)
        inside = False
    if not inside:
        raise ValueError(
            f"report_path must resolve inside {base_label}; refusing to write "
            "outside it."
        )
    if os.path.exists(real):
        if os.path.isdir(real):
            raise ValueError(
                f"report_path {report_path!r} is a directory; pass a file path."
            )
        try:
            with _open_regular(real, "r", encoding="utf-8", errors="ignore") as fh:
                head = fh.read(4096)
        except OSError as exc:
            raise ValueError(
                f"report_path {report_path!r} already exists and cannot be "
                f"inspected before overwrite ({exc})."
            ) from exc
        if "hotato" not in head.lower():
            raise ValueError(
                f"report_path {report_path!r} already exists and is not a "
                "hotato-produced report; refusing to overwrite it. Choose a new "
                "path (ideally inside HOTATO_MCP_REPORT_DIR)."
            )
    return report_path


def _guard_input_path(path: str, param: str) -> str:
    """Sandbox an MCP-supplied INPUT recording path (``stereo`` / ``caller`` /
    ``agent``) before it is opened.

    Same threat model as :func:`_guard_report_path`, but for READS: this tool is
    driven by an LLM that may be acting on untrusted content carrying an injected
    'score /some/other/tenant/call.wav' instruction. A read is a disclosure
    primitive -- scoring an arbitrary readable 2-channel WAV reveals exactly when
    each party spoke, and with ``report_path`` emits a full HTML timeline of it.
    So input paths are confined, mirroring ``report_path``:

      * when ``HOTATO_MCP_INPUT_DIR`` is set, the resolved real path MUST stay
        inside it (no absolute escape, no ``..`` traversal);
      * otherwise it fails CLOSED to a small default allowlist -- the OS temp
        directory, the server's working directory, and hotato's OWN bundled
        fixtures -- never an arbitrary absolute path anywhere on the host.

    Raises ValueError (surfaced as the shared structured error) on refusal."""
    import tempfile

    real = os.path.realpath(os.path.expanduser(path))
    base = os.environ.get("HOTATO_MCP_INPUT_DIR", "").strip()
    if base:
        roots = [os.path.realpath(os.path.expanduser(base))]
        label = f"HOTATO_MCP_INPUT_DIR ({base})"
    else:
        roots = [
            os.path.realpath(tempfile.gettempdir()),
            os.path.realpath(os.getcwd()),
        ]
        try:  # hotato's own bundled fixtures (read-only shipped demo audio)
            from importlib import resources

            roots.append(os.path.realpath(
                str(resources.files("hotato").joinpath("data"))))
        except Exception:  # pragma: no cover - resources always present in prod
            pass
        label = (
            "the OS temp directory, the server working directory, or hotato's "
            "bundled fixtures; set HOTATO_MCP_INPUT_DIR to read recordings from "
            "another directory"
        )
    inside = False
    for r in roots:
        try:
            if os.path.commonpath([r, real]) == r:
                inside = True
                break
        except ValueError:  # different drives (Windows)
            continue
    if not inside:
        raise ValueError(
            f"{param} must resolve inside {label}; refusing to read {path!r}. "
            "This sandbox stops an MCP caller (or untrusted content steering it) "
            "from scoring an arbitrary file on the host."
        )
    return path


def _counterexample_roots() -> list:
    """Explicit roots available to counterexample MCP reads/writes."""
    import tempfile

    roots = []
    for variable in ("HOTATO_MCP_INPUT_DIR", "HOTATO_MCP_REPORT_DIR"):
        value = os.environ.get(variable, "").strip()
        if value:
            roots.append(os.path.realpath(os.path.expanduser(value)))
    if not roots:
        roots.extend([
            os.path.realpath(tempfile.gettempdir()),
            os.path.realpath(os.getcwd()),
        ])
    return sorted(set(roots))


def _guard_counterexample_path(path: str, param: str, *, must_be_new: bool = False) -> str:
    """Confine an MCP counterexample directory to configured local roots."""
    real = os.path.realpath(os.path.expanduser(path))
    roots = _counterexample_roots()
    inside = False
    for root in roots:
        try:
            if os.path.commonpath([root, real]) == root:
                inside = True
                break
        except ValueError:
            continue
    if not inside:
        raise ValueError(
            f"{param} must resolve inside HOTATO_MCP_INPUT_DIR or "
            "HOTATO_MCP_REPORT_DIR (the OS temp directory/current working "
            "directory when neither is configured)."
        )
    if must_be_new and os.path.lexists(real):
        raise ValueError(f"{param} {path!r} already exists; counterexample compilation never overwrites")
    return real


# The little slack (seconds) padded onto each side of an event's onset/yield
# window before overlapping it against transcript segments -- see
# _event_window. Purely a context-surfacing convenience; it plays no part in
# any timing/verdict computation.
_TRANSCRIPT_CONTEXT_PAD_SEC = 1.0

_TRANSCRIPT_NOTE = (
    "optional CONTEXT only: text next to a timestamp for a human/agent reading "
    "the report. It is NEVER used to compute did_yield, seconds_to_yield, "
    "talk_over_sec, or any other timing/verdict field -- the energy VAD stays "
    "the pinned reference, and this makes no accuracy claim of its own."
)


def _event_window(event: dict) -> dict:
    """Build a ``{start_sec, end_sec}`` (or ``{}``) window for one scored event,
    for :func:`hotato.transcribe.align_transcript_to_events` to overlap against.

    Real envelope events carry their timing nested (``measurements.
    caller_onset_sec``, ``verdict.seconds_to_yield``), not the top-level
    ``start_sec``/``end_sec``/``time_sec`` shape that function expects (that
    convention belongs to ``trace.py`` spans) -- so this adapts one shape to the
    other. READ-ONLY: it only reads ``measurements``/``verdict``, never writes
    them, and returns a brand-new dict the real event is never mutated through.

    The window is padded by :data:`_TRANSCRIPT_CONTEXT_PAD_SEC` on each side (a
    little slack around the onset/yield so nearby speech is still surfaced as
    context) and clamped to a non-negative start. An event with no detected
    caller onset (e.g. a not-scorable placeholder) gets ``{}``, which
    ``align_transcript_to_events`` turns into an empty context rather than a
    crash."""
    m = event.get("measurements") or {}
    onset = m.get("caller_onset_sec")
    if onset is None:
        return {}
    v = event.get("verdict") or {}
    yield_sec = v.get("seconds_to_yield")
    end = onset + (yield_sec if yield_sec is not None else 0.0)
    pad = _TRANSCRIPT_CONTEXT_PAD_SEC
    return {"start_sec": max(0.0, onset - pad), "end_sec": end + pad}


def _attach_transcript(
    env: dict,
    *,
    stereo: Optional[str],
    caller: Optional[str],
    agent: Optional[str],
    suite: Optional[str],
    no_cache: bool = False,
) -> dict:
    """Attach a transcript as pure, additive CONTEXT to an already-scored
    envelope. Never called for ``suite`` (raises a clean ``ValueError`` instead
    -- per-scenario transcript attachment is not implemented yet, and staying
    silent about a requested-but-missing transcript would be dishonest).

    Lazily imports :mod:`hotato.transcribe` (which itself only imports
    faster-whisper inside its own ``transcribe()``, never at module import
    time), so requesting ``transcribe=False`` (the default) costs nothing and
    never touches the optional extra. Absent the extra, the underlying
    ``transcribe()`` call raises ``BackendUnavailable`` (in ``errors.HANDLED``),
    which the caller (:func:`_run_tool`) turns into the SAME clean refusal
    envelope every other optional-extra failure uses -- never a crash.

    Every file is routed through ``hotato.transcribe.transcribe_cached`` (the
    content-addressed cache mirroring ``hotato.rubric.VerdictCache``): a cache
    hit replays a byte-identical transcript and skips the model. The DEFAULT
    ``~/.hotato/transcribe-cache`` location gracefully degrades to no caching
    (with a ``cache_note`` on the response, never a crash) when unwritable.
    ``no_cache=True`` re-transcribes fresh and surfaces drift against any
    cached baseline; advisory provenance only, never a gate.

    Returns a NEW envelope dict: the input ``env`` is not mutated. Every
    existing key (timing, verdict, summary, funnel, ...) passes through
    unchanged; only two keys are added -- a top-level ``transcript`` block and,
    on each event, a ``transcript_context`` key -- so this is additive with
    respect to ``schema/envelope.v1.json``."""
    if suite:
        raise ValueError(
            "transcribe currently supports only a single recording (stereo, or "
            "caller+agent); it does not yet attach a per-scenario transcript "
            "for suite. Omit transcribe=true, or drop suite and pass "
            "stereo (or caller+agent) instead."
        )
    from . import transcribe as _transcribe

    cache, cache_warning = _transcribe.build_transcript_cache()

    tagged_segments = []
    cache_provenance = []
    if stereo:
        r = _transcribe.transcribe_cached(stereo, cache=cache, no_cache=no_cache)
        t = r.transcript
        cache_provenance.append({
            "role": "stereo", "cache_key": r.cache_key, "cached": r.cached,
            "drift": r.drift,
        })
        for seg in t.segments:
            tagged_segments.append((seg.start, seg.end, seg.text, None))
        language, model, device, compute_type = (
            t.language, t.model, t.device, t.compute_type,
        )
    else:
        rc = _transcribe.transcribe_cached(caller, cache=cache, no_cache=no_cache)
        ra = _transcribe.transcribe_cached(agent, cache=cache, no_cache=no_cache)
        tc, ta = rc.transcript, ra.transcript
        cache_provenance.append({
            "role": "caller", "cache_key": rc.cache_key, "cached": rc.cached,
            "drift": rc.drift,
        })
        cache_provenance.append({
            "role": "agent", "cache_key": ra.cache_key, "cached": ra.cached,
            "drift": ra.drift,
        })
        for seg in tc.segments:
            tagged_segments.append((seg.start, seg.end, seg.text, "caller"))
        for seg in ta.segments:
            tagged_segments.append((seg.start, seg.end, seg.text, "agent"))
        tagged_segments.sort(key=lambda s: s[0])
        language = tc.language or ta.language
        model, device, compute_type = tc.model, tc.device, tc.compute_type

    transcript = _transcribe.Transcript(
        text=" ".join(s[2] for s in tagged_segments if s[2]).strip(),
        segments=[
            _transcribe.TranscriptSegment(start=s[0], end=s[1], text=s[2])
            for s in tagged_segments
        ],
        language=language, model=model, device=device, compute_type=compute_type,
    )

    events = env.get("events") or []
    windows = [_event_window(e) for e in events]
    aligned = _transcribe.align_transcript_to_events(transcript, windows)
    new_events = []
    for e, a in zip(events, aligned):
        ne = dict(e)
        ne["transcript_context"] = a["transcript_context"]
        new_events.append(ne)

    new_env = dict(env)
    new_env["events"] = new_events
    new_env["transcript"] = {
        "text": transcript.text,
        "language": transcript.language,
        "model": transcript.model,
        "device": transcript.device,
        "compute_type": transcript.compute_type,
        "segments": [
            {"start": s[0], "end": s[1], "text": s[2], "role": s[3]}
            for s in tagged_segments
        ],
        "note": _TRANSCRIPT_NOTE,
        "cache": cache_provenance,
        "cache_note": cache_warning,
    }
    return new_env


def _scoring_digests(env: dict) -> list:
    """The content-addressed artifacts a scoring run touched: each scored
    recording's audio-provenance ``sha256`` (the file-identity digest already in
    the envelope). One per event, so a single recording yields one and a suite
    yields one per fixture. Empty only if the envelope carries no provenance."""
    digests = []
    for event in env.get("events") or []:
        prov = event.get("audio_provenance") or {}
        digest = prov.get("sha256")
        if digest:
            digests.append(digest)
    return digests


def _control_error(obj: dict) -> dict:
    """Give a structured MCP error object the SAME uniform control envelope the
    success path and every fleet tool carry, so an autonomous caller parses one
    shape for results AND errors. ``refusal_reason`` mirrors the human-readable
    ``message`` (why the request was declined); a refused call produced no
    verdict (``evidence_status`` None), touched no artifact (``artifact_digests``
    []), and leaves nothing human-gated pending."""
    return _envelope(obj, refusal_reason=obj.get("message"))


def _run_tool(
    stereo: Optional[str] = None,
    caller: Optional[str] = None,
    agent: Optional[str] = None,
    suite: Optional[str] = None,
    stack: str = "generic",
    expect: str = "yield",
    onset_sec: Optional[float] = None,
    caller_channel: int = 0,
    agent_channel: int = 1,
    max_talk_over_sec: Optional[float] = None,
    max_time_to_yield_sec: Optional[float] = None,
    report_path: Optional[str] = None,
    transcribe: bool = False,
    transcribe_no_cache: bool = False,
    channel_map_confirmed: bool = False,
) -> dict:
    """The single MCP tool. Returns the success envelope, or the SAME structured
    error object the CLI emits (schema/error.v1.json) for a bad input, so the
    model parses one shape for the whole call lifecycle.

    Every expected failure (a missing / mono / mismatched / not-found file, an
    unknown suite, or an ambiguous input mode) comes back as ``ok: false`` with a
    stable ``error_code`` and a message in this tool's OWN parameter vocabulary,
    never as a raw uncaught exception. An input that is well formed but carries no
    scorable event surfaces as ``error_code: not_scorable`` rather than an
    envelope whose frozen ``exit_code`` reads 0. On success the envelope is
    byte-identical to the core; ``report_path`` remains purely additive.

    ``transcribe`` (opt-in, default off) attaches a transcript as CONTEXT ONLY
    (see :func:`_attach_transcript`); it never changes any timing/verdict field,
    and a missing ``[transcribe]`` extra is the same clean refusal envelope as
    any other optional-extra failure, never a crash. Every transcription is
    routed through the content-addressed transcript cache (a repeat call over
    the same audio+settings replays byte-identical and skips the model);
    ``transcribe_no_cache=True`` re-transcribes fresh and surfaces drift
    against any cached baseline on ``transcript.cache`` (mirrors the CLI's
    ``--no-transcribe-cache``), never silently overwriting a mismatch.
    """
    try:
        # Structurally enforce EXACTLY ONE input mode (the oneOf / root-validator
        # equivalent) before any file is touched, so "only caller" or "suite and
        # a recording together" is a clean structured error, not a raw throw.
        _errors.validate_input_mode(
            stereo=stereo, caller=caller, agent=agent, suite=suite
        )
        # Sandbox every INPUT recording path the same way report_path is
        # sandboxed: an LLM tool-caller (or untrusted content steering it) must
        # not be able to score an arbitrary file anywhere on the host.
        for _param, _val in (("stereo", stereo), ("caller", caller),
                             ("agent", agent)):
            if _val:
                _guard_input_path(_val, _param)
        env = _run_tool_impl(
            stereo=stereo,
            caller=caller,
            agent=agent,
            suite=suite,
            stack=stack,
            expect=expect,
            onset_sec=onset_sec,
            caller_channel=caller_channel,
            agent_channel=agent_channel,
            max_talk_over_sec=max_talk_over_sec,
            max_time_to_yield_sec=max_time_to_yield_sec,
            report_path=report_path,
            channel_map_confirmed=channel_map_confirmed,
        )
        if transcribe:
            env = _attach_transcript(
                env, stereo=stereo, caller=caller, agent=agent, suite=suite,
                no_cache=transcribe_no_cache,
            )
    except _errors.HANDLED as exc:
        return _control_error(_errors.mcp_error(exc))
    # Unusable-input parity with the CLI: a recording or battery whose every
    # event is not scorable is the CLI's exit-2 case. Surface it to the model as
    # the shared structured error (its actionable reason) instead of an envelope
    # reading exit_code 0.
    if process_exit_code(env) == 2:
        reason = "the recording carries no scorable event."
        events = env.get("events") or []
        if events and events[0].get("not_scorable_reason"):
            reason = events[0]["not_scorable_reason"]
        return _control_error(
            _errors.error_object("not_scorable", _errors.rewrite_flags(reason)))
    # The scoring success envelope carries the SAME uniform control envelope as
    # every fleet tool. A real scored recording is evidence TIER_MEASURED
    # (recomputed from audio); the touched content-addressed artifacts are each
    # scored recording's audio provenance digest; a pure score has nothing
    # human-gated pending. The four keys are additive -- the envelope CORE stays
    # byte-identical to the CLI/core (tests pop the control keys before compare).
    return _envelope(
        env,
        evidence_status=_evidence.TIER_MEASURED,
        artifact_digests=_scoring_digests(env),
    )


def _run_tool_impl(
    stereo: Optional[str] = None,
    caller: Optional[str] = None,
    agent: Optional[str] = None,
    suite: Optional[str] = None,
    stack: str = "generic",
    expect: str = "yield",
    onset_sec: Optional[float] = None,
    caller_channel: int = 0,
    agent_channel: int = 1,
    max_talk_over_sec: Optional[float] = None,
    max_time_to_yield_sec: Optional[float] = None,
    report_path: Optional[str] = None,
    channel_map_confirmed: bool = False,
) -> dict:
    """Score and return the JSON envelope (no error handling; see ``_run_tool``).

    With ``report_path`` set it also writes the self-contained HTML report
    there and adds ``report_path`` (absolute) to the envelope. Scoring is
    deterministic, so the envelope core is byte-identical either way.

    The direct (no ``report_path``) stereo score enables the SAME K6 channel gate
    the ``hotato run`` command uses (``gate_verdict_eligibility=True``): a genuine
    cross-channel LEAKAGE (the correlation-based signal -- one channel a delayed
    copy of the other) refuses the verdict as not-scorable, surfaced to the caller
    by ``_run_tool`` as the shared ``not_scorable`` structured error (process exit
    2), because the yield/hold cannot be trusted. A suspected channel SWAP does
    NOT refuse (it is unreliable from timing -- addressee detection, not
    speaker-ID): the recording still scores and its event carries a non-fatal
    ``channel_mapping_caveat``. ``channel_map_confirmed`` is the MCP parity of
    ``--confirm-channels``: an explicit caller confirmation (or verified provider
    metadata) that the mapping is correct, which SUPPRESSES the swap caveat (a
    genuine leak still refuses). A clean, eligible recording injects no refusal or
    caveat, so its envelope stays byte-identical to before this gate.
    """
    if report_path:
        from . import report as _report

        _guard_report_path(report_path)
        if suite:
            env = _report.write_report(report_path, suite=suite, stack=stack)
        else:
            env = _report.write_report(
                report_path,
                stereo=stereo,
                caller=caller,
                agent=agent,
                caller_channel=caller_channel,
                agent_channel=agent_channel,
                onset_sec=onset_sec,
                expect=expect,
                stack=stack,
                max_talk_over_sec=max_talk_over_sec,
                max_time_to_yield_sec=max_time_to_yield_sec,
            )
        env["report_path"] = os.path.abspath(report_path)
        return env
    if suite:
        return run_suite(suite=suite, stack=stack)
    return run_single(
        stereo=stereo,
        caller=caller,
        agent=agent,
        caller_channel=caller_channel,
        agent_channel=agent_channel,
        channel_map_confirmed=channel_map_confirmed,
        # Close the swap/crosstalk hole on the MCP surface too: the MCP `run` tool
        # is a load-bearing verdict surface, so it applies the same channel-mapping
        # verdict-eligibility gate the CLI `hotato run` command does. Raw-measurement
        # is preserved for the report/suite paths that gate themselves.
        gate_verdict_eligibility=True,
        onset_sec=onset_sec,
        expect=expect,
        stack=stack,
        max_talk_over_sec=max_talk_over_sec,
        max_time_to_yield_sec=max_time_to_yield_sec,
    )


# --- agent-native fleet tools (read / verify / propose; NO production mutation) ---
# Every response carries an evidence/refusal status and names any irreversible
# action that remains PENDING a human. An MCP caller (an LLM agent, possibly
# steered by untrusted content) can inspect and PROPOSE, never deploy.

def _envelope(payload: dict, *, evidence_status=None, refusal_reason=None,
              artifact_digests=None, pending_irreversible_action=None) -> dict:
    """Give every MCP tool response the uniform plan-§17 control envelope.

    Four keys ride on EVERY response (pure reads included): ``evidence_status``
    (an evidence tier / authenticity axis, or None for a pure read with no
    verdict), ``refusal_reason`` (why a request was declined, or None),
    ``artifact_digests`` (the content-addressed digests this response touched, or
    []), and ``pending_irreversible_action`` (the exact human-gated action that
    still has to happen, e.g. deployment approval, or None).

    A value ALREADY on the payload wins -- a tool that computed a real verdict or
    named its own pending gate keeps it -- so this only fills a key that is absent.
    An autonomous caller can then parse one shape for the whole tool surface."""
    payload.setdefault("evidence_status", evidence_status)
    payload.setdefault("refusal_reason", refusal_reason)
    payload.setdefault("artifact_digests",
                       list(artifact_digests) if artifact_digests else [])
    payload.setdefault("pending_irreversible_action", pending_irreversible_action)
    return payload


def _guarded(fn, *args, **kwargs):
    """Absolute choke point for the uniform control envelope (module docstring).

    Run a tool body and convert ANY escaping exception into the SAME structured
    ``ok: false`` control envelope every tool promises, so no MCP tool can ever
    surface a raw uncaught exception to the caller. An expected failure class
    (bad input, a missing / oversized / mismatched recording, an unavailable
    optional backend -- :data:`errors.HANDLED`) is mapped through
    :func:`errors.mcp_error` to its stable, schema-enumerated ``error_code``;
    anything else (a backend adapter, registry, or SQLite layer raising an
    unlisted type such as ``RuntimeError``/``KeyError``/``sqlite3.OperationalError``)
    becomes the schema's catch-all ``usage_error`` envelope carrying the failure
    text, rather than escaping. Every returned envelope is the same
    :func:`_control_error` shape (``ok: false``, ``exit_code`` 2, the four control
    keys, ``refusal_reason`` mirroring the message): the call fails SAFE and
    uniform, never a fabricated passing verdict. Wrapping every registration
    body here is defense in depth over the tools that already guard their own
    body, and it is drift-proof for any tool added later."""
    try:
        return fn(*args, **kwargs)
    except _errors.HANDLED as exc:
        return _control_error(_errors.mcp_error(exc))
    except Exception as exc:  # noqa: BLE001 - the envelope contract is absolute
        # An unexpected, unlisted exception: keep the promise anyway. The schema
        # enum has no "internal" slug, so use its designated catch-all
        # (usage_error) with the exception's own text as the message.
        return _control_error(_errors.error_object("usage_error", str(exc)))


def mcp_fleet_status(home: Optional[str] = None, workspace_id: str = "default") -> dict:
    from .fleet.api import FleetAPI
    from .fleet.registry import DEFAULT_HOME
    api = FleetAPI(home=home or DEFAULT_HOME)
    try:
        return _envelope({"tool": "hotato", "kind": "fleet_status",
                          **api.status(workspace_id)})
    finally:
        api.close()


def mcp_candidate_list(home: Optional[str] = None, workspace_id: str = "default",
                       agent_id: Optional[str] = None, limit: int = 10) -> dict:
    from .fleet.api import FleetAPI
    from .fleet.registry import DEFAULT_HOME
    api = FleetAPI(home=home or DEFAULT_HOME)
    try:
        cands = api.review_queue(workspace_id, agent_id=agent_id, limit=limit)
        return _envelope({"tool": "hotato", "kind": "candidate_list",
                          "candidates": cands, "count": len(cands),
                          "note": "candidate MOMENTS, not labelled failures; a human must label."})
    finally:
        api.close()


def mcp_candidate_inspect(home: Optional[str] = None, workspace_id: str = "default",
                          candidate_id: str = "", agent_id: Optional[str] = None) -> dict:
    """Single-candidate detail: onset, the stored measured components
    (severity / input_health / recurrence / novelty / covered_by_contract), and
    the trust findings recorded at discovery. Read-only; NEVER labels -- a
    candidate stays an unlabelled MOMENT until a human decides."""
    import json as _json

    from .fleet.api import FleetAPI
    from .fleet.registry import DEFAULT_HOME
    api = FleetAPI(home=home or DEFAULT_HOME)
    try:
        # Query the registry the SAME way candidate_list does (review_queue),
        # then select the requested candidate -- no raw-row escape hatch, so this
        # is scoped to exactly the workspace/agent candidate_list can see.
        rows = api.review_queue(workspace_id, agent_id=agent_id, limit=100000)
    finally:
        api.close()
    match = next((r for r in rows if r.get("candidate_id") == candidate_id), None)
    if match is None:
        return _envelope({"tool": "hotato", "kind": "candidate_inspect",
                          "found": False, "candidate_id": candidate_id})
    try:
        measured = _json.loads(match.get("measured_json") or "{}")
    except (ValueError, TypeError):
        measured = {}
    components = measured.get("components") or {}
    # Trust findings, all from stored data (this is a pure read; the audio is not
    # re-opened): the input health recorded by the discover-time trust preflight,
    # plus any echo caveat (an echo-correlated candidate's "caller" energy may be
    # leaked agent TTS, not a real interruption).
    trust = {"input_health": components.get("input_health"), "echo_caveat": None}
    if measured.get("kind") == "echo_correlated_activity":
        ar = measured.get("agent_reaction") or {}
        trust["echo_caveat"] = {
            "coherence": ar.get("coherence"),
            "echo_suspected": ar.get("echo_suspected"),
            "note": "caller energy may be leaked agent TTS, not a real interruption."}
    onset = match.get("onset_sec")
    if onset is None:
        onset = measured.get("t_sec")
    return _envelope({
        "tool": "hotato", "kind": "candidate_inspect", "found": True,
        "candidate_id": candidate_id,
        "onset_sec": onset,
        "cluster": match.get("cluster"),
        "status": match.get("status"),
        "components": {
            "severity": components.get("severity"),
            "input_health": components.get("input_health"),
            "recurrence": components.get("recurrence"),
            "novelty": components.get("novelty"),
            "covered_by_contract": components.get("covered_by_contract"),
        },
        "trust": trust,
        "durations": measured.get("durations"),
        "note": "a candidate MOMENT, not a labelled failure; a human must label."})


def mcp_contract_list(home: Optional[str] = None, workspace_id: str = "default") -> dict:
    from .fleet.api import FleetAPI
    from .fleet.registry import DEFAULT_HOME
    api = FleetAPI(home=home or DEFAULT_HOME)
    try:
        rows = api.registry._all(
            "SELECT contract_id, agent_id, policy_hash, canonical_digest, high_stakes "
            "FROM contracts WHERE workspace_id=? ORDER BY created_at DESC", (workspace_id,))
        return _envelope({"tool": "hotato", "kind": "contract_list",
                          "contracts": rows, "count": len(rows)},
                         artifact_digests=[r["canonical_digest"] for r in rows
                                           if r.get("canonical_digest")])
    finally:
        api.close()


def mcp_trial_explain(home: Optional[str] = None, workspace_id: str = "default",
                      trial_id: str = "") -> dict:
    from .fleet.api import FleetAPI
    from .fleet.registry import DEFAULT_HOME
    api = FleetAPI(home=home or DEFAULT_HOME)
    try:
        row = api.registry._one(
            "SELECT * FROM trials WHERE workspace_id=? AND trial_id=?",
            (workspace_id, trial_id))
        dec = api.registry._one(
            "SELECT recommendation, approved FROM decisions WHERE workspace_id=? AND trial_id=?",
            (workspace_id, trial_id))
        if row is None:
            return _envelope({"tool": "hotato", "kind": "trial_explain", "found": False})
        row = dict(row)
        return _envelope(
            {"tool": "hotato", "kind": "trial_explain", "found": True,
             "trial": row, "verdict": row.get("verdict"),
             "evidence_tier": row.get("evidence_tier"),
             "recommendation": (dict(dec).get("recommendation") if dec else None),
             "pending_irreversible_action": (
                 "deployment approval (human-gated)" if row.get("verdict") == "improved"
                 else None)},
            evidence_status=row.get("evidence_tier"),
            artifact_digests=([row["manifest_digest"]] if row.get("manifest_digest") else []))
    finally:
        api.close()


def mcp_experiment_status(home: Optional[str] = None, workspace_id: str = "default",
                          trial_id: str = "") -> dict:
    """A trial's CURRENT state: verdict, evidence tier, recommendation, and
    manifest hash from the trials + decisions tables, plus any pending
    human-gated action. Read-only."""
    from .fleet.api import FleetAPI
    from .fleet.registry import DEFAULT_HOME
    api = FleetAPI(home=home or DEFAULT_HOME)
    try:
        row = api.registry._one(
            "SELECT * FROM trials WHERE workspace_id=? AND trial_id=?",
            (workspace_id, trial_id))
        dec = api.registry._one(
            "SELECT recommendation, approved FROM decisions WHERE workspace_id=? AND trial_id=?",
            (workspace_id, trial_id))
    finally:
        api.close()
    if row is None:
        return _envelope({"tool": "hotato", "kind": "experiment_status",
                          "found": False, "trial_id": trial_id})
    row = dict(row)
    dec = dict(dec) if dec else None
    verdict = row.get("verdict")
    return _envelope(
        {"tool": "hotato", "kind": "experiment_status", "found": True,
         "trial_id": trial_id, "verdict": verdict,
         "evidence_tier": row.get("evidence_tier"),
         "manifest_hash": row.get("manifest_hash"),
         "recommendation": (dec.get("recommendation") if dec else None),
         "approved": (dec.get("approved") if dec else None)},
        evidence_status=row.get("evidence_tier"),
        artifact_digests=([row["manifest_digest"]] if row.get("manifest_digest") else []),
        pending_irreversible_action=(
            "deployment approval (human-gated)" if verdict == "improved" else None))


def mcp_artifact_verify(report_path: str) -> dict:
    """Verify a contract bundle's authenticity + evidence WITHOUT trusting it.
    Read-only; recomputes the canonical digest and reports the authenticity axis."""
    safe = _guard_input_path(report_path, "report_path")
    import os as _os

    from . import contract as _contract
    target = _os.path.dirname(safe) if _os.path.isfile(safe) else safe
    try:
        v = _contract.verify_contracts(target)
    except Exception as exc:  # noqa: BLE001
        return _envelope({"tool": "hotato", "kind": "artifact_verify", "ok": False,
                          "error": str(exc)}, refusal_reason=str(exc))
    results = v.get("results", [])
    first = results[0] if results else {}
    return _envelope(
        {"tool": "hotato", "kind": "artifact_verify", "ok": True,
         "authenticity": first.get("authenticity"),
         "authenticated": first.get("authenticated"),
         "passed": first.get("passed"),
         "summary": v.get("summary"),
         "note": "unsigned bundles are internally consistent, NOT authenticated."},
        evidence_status=first.get("authenticity"),
        artifact_digests=([first["canonical_digest"]] if first.get("canonical_digest") else []))


def mcp_experiment_propose(home: Optional[str] = None, workspace_id: str = "default",
                           agent_id: str = "", contract_id: str = "",
                           parameter: str = "interrupt_sensitivity") -> dict:
    """Propose a BOUNDED variant set (baseline + one lower + one higher step) with
    expected directional effects. Read-only: it does NOT clone, apply, or deploy."""
    variants = [
        {"variant": "baseline", "delta": {}, "expected": "current behavior (control)"},
        {"variant": "lower_one_step", "delta": {parameter: "-1 documented step"},
         "expected": "faster yield on true interruptions; higher false-stop risk on backchannels"},
        {"variant": "higher_one_step", "delta": {parameter: "+1 documented step"},
         "expected": "fewer false stops; slower yield on true interruptions"},
    ]
    return _envelope(
        {"tool": "hotato", "kind": "experiment_propose",
         "workspace_id": workspace_id, "agent_id": agent_id,
         "contract_id": contract_id, "parameter": parameter,
         "variants": variants,
         "pending_irreversible_action": None,
         "note": ("a proposal only; run under a pinned trial manifest with a "
                  "fresh recapture. Production deployment stays human-gated.")})


def mcp_experiment_run(home: Optional[str] = None, workspace_id: str = "default",
                      agent_id: str = "", trial_id: str = "",
                      battery_path: str = "", before_path: str = "",
                      after_path: str = "", min_n: int = 1) -> dict:
    """Clone-scoped action: recompute a before/after trial (offline, no network,
    no production mutation) and record a recommendation. Never deploys."""
    import json as _json
    import os as _os

    from .fleet.api import FleetAPI
    from .fleet.registry import DEFAULT_HOME

    def _load(path):
        safe = _guard_input_path(path, "path")
        if _os.path.isdir(safe):
            safe = _os.path.join(safe, "run.json")
        return _json.load(_open_regular(safe, "r", encoding="utf-8"))

    try:
        before_env = _load(before_path)
        after_env = _load(after_path)
        battery_env = _load(battery_path) if battery_path else before_env
    except Exception as exc:  # noqa: BLE001
        return _envelope({"tool": "hotato", "kind": "experiment_run", "ok": False,
                          "error": str(exc)}, refusal_reason=str(exc))
    before_dir = before_path if _os.path.isdir(before_path) else _os.path.dirname(before_path)
    after_dir = after_path if _os.path.isdir(after_path) else _os.path.dirname(after_path)
    api = FleetAPI(home=home or DEFAULT_HOME)
    try:
        res = api.experiment_run(workspace_id, agent_id, trial_id=trial_id,
                                 battery_env=battery_env, before_env=before_env,
                                 before_dir=before_dir, after_env=after_env,
                                 after_dir=after_dir, min_n=min_n)
    finally:
        api.close()
    refusal = res.get("refusal")
    return _envelope(
        {"tool": "hotato", "kind": "experiment_run", "ok": True,
         "verdict": res["verdict"], "evidence_tier": res["evidence_tier"],
         "recommendation": res["recommendation"], "refusal": refusal,
         "pending_irreversible_action": (
             "deployment approval (human-gated)" if res["verdict"] == "improved" else None)},
        evidence_status=res.get("evidence_tier"),
        refusal_reason=(refusal.get("reason") if isinstance(refusal, dict) else None),
        artifact_digests=([res["manifest_hash"]] if res.get("manifest_hash") else []))


def mcp_experiment_create(home: Optional[str] = None, workspace_id: str = "default",
                          agent_id: str = "", trial_id: str = "",
                          battery_path: str = "", min_n: int = 1) -> dict:
    """Clone-scoped action: PRECOMMIT a trial manifest from a committed battery
    BEFORE any after-side capture, so the pinned fixture universe is fixed ahead
    of the results and cannot be cherry-picked later. Never captures, never
    deploys. Wraps ``FleetAPI.experiment_create``; ``experiment run --manifest``
    then consumes exactly this manifest."""
    import json as _json
    import os as _os

    from .fleet.api import FleetAPI
    from .fleet.registry import DEFAULT_HOME

    def _load(path):
        safe = _guard_input_path(path, "battery_path")
        if _os.path.isdir(safe):
            safe = _os.path.join(safe, "run.json")
        return _json.load(_open_regular(safe, "r", encoding="utf-8"))

    try:
        battery_env = _load(battery_path)
    except Exception as exc:  # noqa: BLE001
        return _envelope({"tool": "hotato", "kind": "experiment_create", "ok": False,
                          "error": str(exc)}, refusal_reason=str(exc))
    api = FleetAPI(home=home or DEFAULT_HOME)
    try:
        res = api.experiment_create(workspace_id, agent_id, trial_id=trial_id,
                                    battery_env=battery_env, min_n=min_n)
    finally:
        api.close()
    return _envelope(
        {"tool": "hotato", "kind": "experiment_create", "ok": True,
         "trial_id": res["trial_id"], "manifest_hash": res["manifest_hash"],
         "manifest_digest": res["manifest_digest"], "fixtures": res["fixtures"],
         "min_n": res["min_n"], "next": res["next"]},
        evidence_status=None,
        artifact_digests=[res["manifest_digest"]],
        # A precommitted manifest carries no verdict yet, so no deployment is
        # pending. The gate arrives downstream: experiment_run may reach
        # "improved", and only then does human-gated deployment approval apply.
        pending_irreversible_action=None)


def mcp_clone_cleanup(home: Optional[str] = None, workspace_id: str = "default",
                      trial_id: str = "", receipt_id: str = "", stack: str = "mock",
                      work_dir: str = ".") -> dict:
    """Clone-scoped action: delete a STAGING clone THIS tool created, authorized by
    the DURABLE clone receipt recorded at clone-creation time and referenced by
    ``trial_id`` or ``receipt_id`` -- NEVER by an unconstrained clone id or a
    mutable provider display name. The receipt is resolved from the workspace-
    scoped registry, so an unregistered clone id (e.g. a production assistant that
    merely carries a 'hotato' prefix) has no receipt and is refused. Never touches
    production."""
    from .fleet import adapters as _ad
    from .fleet.api import FleetAPI
    from .fleet.registry import DEFAULT_HOME
    if not (trial_id or receipt_id):
        reason = ("clone_cleanup requires a governed reference: pass trial_id or "
                  "receipt_id (the durable clone receipt this tool recorded when the "
                  "staging clone was created); a raw clone id is not accepted.")
        return _envelope({"tool": "hotato", "kind": "clone_cleanup", "ok": False,
                          "error": reason}, refusal_reason=reason)
    adapter = _ad.get_adapter(stack, work_dir=work_dir)
    if not adapter.supports("delete_clone"):
        reason = f"{stack} adapter does not support delete_clone"
        return _envelope({"tool": "hotato", "kind": "clone_cleanup", "ok": False,
                          "error": reason}, refusal_reason=reason)
    api = FleetAPI(home=home or DEFAULT_HOME)
    try:
        result = api.cleanup_clone(workspace_id, adapter=adapter,
                                   receipt_id=receipt_id or None, trial_id=trial_id or None)
    except Exception as exc:  # noqa: BLE001
        return _envelope({"tool": "hotato", "kind": "clone_cleanup", "ok": False,
                          "error": str(exc)}, refusal_reason=str(exc))
    finally:
        api.close()
    return _envelope({"tool": "hotato", "kind": "clone_cleanup", "ok": True,
                      "result": result})


# --- proof-preserving counterexamples (local, sandboxed, no overwrite) -----

def mcp_counterexample_compile(
    scenario_path: str,
    test_path: str,
    target: str,
    out_dir: str,
    budget: int = 512,
    seed: Optional[int] = None,
) -> dict:
    """Compile one scripted deterministic failure inside the MCP sandboxes."""
    try:
        scenario = _guard_input_path(scenario_path, "scenario_path")
        test = _guard_input_path(test_path, "test_path")
        output = _guard_counterexample_path(out_dir, "out_dir", must_be_new=True)
        workspace = os.path.commonpath([
            os.path.dirname(os.path.realpath(scenario)),
            os.path.dirname(os.path.realpath(test)),
        ])
        from .counterexample import compile_counterexample

        result = compile_counterexample(
            scenario,
            test,
            target=target,
            out_dir=output,
            workspace=workspace,
            budget=budget,
            seed=seed,
        )
    except _errors.HANDLED as exc:
        return _control_error(_errors.mcp_error(exc))
    return _envelope(
        {"tool": "hotato", **result},
        evidence_status=_evidence.TIER_ASSERTED,
        artifact_digests=[result["counterexample_id"], result["target"]["fingerprint"]],
    )


def mcp_counterexample_verify(path: str) -> dict:
    """Audit a capsule under its recorded proof-engine implementation."""
    try:
        safe = _guard_counterexample_path(path, "path")
        from .counterexample import verify_counterexample

        result = verify_counterexample(safe)
    except _errors.HANDLED as exc:
        return _control_error(_errors.mcp_error(exc))
    return _envelope(
        {"tool": "hotato", **result},
        evidence_status=_evidence.TIER_ASSERTED,
        artifact_digests=[value for value in (
            result["counterexample_id"], result.get("failure_fingerprint")
        ) if value],
    )


def mcp_counterexample_reproduce(path: str) -> dict:
    """Check the reduced fixture under the current evaluator implementation."""
    try:
        safe = _guard_counterexample_path(path, "path")
        from .counterexample import reproduce_counterexample

        result = reproduce_counterexample(safe)
    except _errors.HANDLED as exc:
        return _control_error(_errors.mcp_error(exc))
    return _envelope(
        {"tool": "hotato", **result},
        evidence_status=_evidence.TIER_ASSERTED,
        artifact_digests=[value for value in (
            result["counterexample_id"], result.get("failure_fingerprint")
        ) if value],
    )


# --- Canonical MCP tool inventory -------------------------------------------
# The single source of truth for which tools this server registers: one scoring
# tool (``voice_eval_run``), counterexample tools, and fleet tools. ``build_server`` registers
# EXACTLY these names, docs/MCP.md lists them, and tests/test_mcp_parity.py asserts
# the registered set equals this tuple. Add a tool name here in the SAME change that
# adds its ``@server.tool`` registration -- test_expected_tools_registered fails on
# any drift between this inventory and what is actually registered.
TOOL_NAMES = (
    "voice_eval_run",
    "counterexample_compile",
    "counterexample_verify",
    "counterexample_reproduce",
    "fleet_status",
    "candidate_list",
    "candidate_inspect",
    "contract_list",
    "trial_explain",
    "experiment_status",
    "artifact_verify",
    "experiment_propose",
    "experiment_create",
    "experiment_run",
    "clone_cleanup",
)


# --- core-loop tools: one MCP tool per CLI action, returning the CLI's own JSON ---
# Each tool builds the argv of ONE hotato command, runs it in-process with
# ``--format json``, and returns exactly the JSON that command prints, plus the
# four control-envelope keys, ``exit_code`` (when the command's own payload
# does not carry it) and ``cli_command`` (the equivalent shell line). The shape
# is therefore the CLI's shape by construction, and tests/test_agent_native.py
# compares the two byte for byte after removing those added keys.
#
# CORE_TOOL_SPECS is the single inventory the tests read: the CLI command path
# each tool runs and the tool-parameter -> CLI-flag map it emits. A flag named
# here that the CLI's ``describe`` manifest does not carry fails the suite.
# ``paths`` are parameters the command reads (sandboxed like voice_eval_run's
# recordings); ``writes`` are parameters it writes to (sandboxed like its
# report_path, so an existing file that hotato did not produce is never
# overwritten). A positional value starting with "-" is refused, so no tool
# argument can turn into a CLI flag.

CORE_TOOL_ADDED_KEYS = (
    "evidence_status", "refusal_reason", "artifact_digests",
    "pending_irreversible_action", "exit_code", "cli_command",
)

# Stacks with a ``hotato <stack> health`` command (core loop step 3): the
# one list in hotato.healthcmd, so the tool and the CLI cannot disagree.
from .healthcmd import HEALTH_STACKS  # noqa: E402

CORE_TOOL_SPECS = {
    "check": {
        "command": ("check",),
        "positional": ("recording",),
        "options": {"trace": "--trace", "cost_config": "--cost-config"},
        "switches": {"demo": "--demo"},
        "paths": ("recording", "trace", "cost_config"),
        "writes": (),
        "measured": True,
    },
    "scan": {
        "command": ("scan",),
        "positional": ("directory",),
        "options": {
            "stereo": "--stereo", "against": "--against",
            "tolerance": "--tolerance", "top": "--top", "min_gap": "--min-gap",
            "caller_channel": "--caller-channel",
            "agent_channel": "--agent-channel", "out": "--out",
        },
        "switches": {"fail_on_worse": "--fail-on-worse"},
        "paths": ("directory", "stereo", "against"),
        "writes": ("out",),
        "measured": True,
    },
    "pull": {
        "command": ("lab", "pull"),
        "options": {"stack": "--stack", "since": "--since", "limit": "--limit",
                    "out": "--out"},
        "repeat": {"call_ids": "--call-id"},
        "switches": {"allow_mono": "--allow-mono", "score": "--score"},
        "writes": ("out",),
        "measured": False,
    },
    "health": {
        # the first command token is the ``stack`` argument (HEALTH_STACKS)
        "command": ("{stack}", "health"),
        "options": {"last": "--last", "limit": "--limit", "dir": "--dir",
                    "output": "--output"},
        "repeat": {"call_ids": "--call-id"},
        "writes": ("dir", "output"),
        "measured": True,
    },
    "pin": {
        "command": ("pin",),
        "positional": ("ref",),
        "options": {"expect": "--expect", "from_dir": "--from", "out": "--out",
                    "reviewer": "--reviewer"},
        "switches": {"force": "--force"},
        "paths": ("from_dir",),
        "writes": ("out",),
        "measured": True,
    },
    "prove": {
        "command": ("prove",),
        "options": {
            "contracts": "--contracts", "suite": "--suite", "agent": "--agent",
            "before": "--before", "after": "--after", "min_n": "--min-n",
            "name": "--name", "out": "--out", "junit": "--junit",
        },
        "switches": {"gauntlet": "--gauntlet"},
        "paths": ("contracts", "suite", "before", "after"),
        "writes": ("out", "junit"),
        "measured": True,
    },
    "run_scenarios": {
        "command": ("lab", "simulate"),
        "positional": ("scenario",),
        "options": {"seed": "--seed", "repetitions": "--repetitions",
                    "out": "--out", "conversation_test": "--conversation-test",
                    "matrix": "--matrix"},
        "paths": ("conversation_test", "matrix"),
        "writes": ("out",),
        "measured": False,
    },
    "list_scenarios": {
        "command": ("lab", "simulate"),
        "fixed": ("--list",),
        "measured": False,
    },
    "generate_scenarios": {
        "command": ("lab", "scenario", "generate"),
        "options": {"prompt": "--prompt", "out": "--out", "stack": "--stack",
                    "max_scenarios": "--max"},
        "paths": ("prompt",),
        "writes": ("out",),
        "measured": False,
    },
    "describe_metrics": {
        "command": ("lab", "metrics"),
        "options": {"family": "--family"},
        "measured": False,
    },
    "describe": {
        "command": ("describe",),
        "measured": False,
    },
    "list_incidents": {
        # A read over the autopsy envelopes `check` / `scan` persisted; it
        # runs no command. Each listed incident is the `check` JSON incident
        # unchanged, plus the call it came from and whether `pin` accepts it.
        "command": ("check",),
        "no_command": True,
        "paths": ("from_dir",),
        "measured": False,
    },
}

CORE_TOOL_NAMES = tuple(CORE_TOOL_SPECS)
TOOL_NAMES = TOOL_NAMES + CORE_TOOL_NAMES

# Tools for the loop after a fix: ``replay`` re-runs pinned callers against the
# current agent build (hotato.replay); ``monitor_sessions`` / ``monitor_once``
# read the session folders a LiveKit HotatoReporter or Pipecat HotatoObserver
# writes (hotato.monitor_sessions).
LOOP_TOOL_NAMES = ("replay", "monitor_sessions", "monitor_once")
TOOL_NAMES = TOOL_NAMES + LOOP_TOOL_NAMES

_CORE_TOOL_DESCRIPTIONS = {
    "check": (
        "Find what broke in ONE call recording (`hotato check`): barge-in, "
        "talk-over, dead air and latency incidents with timestamps and measured "
        "magnitudes, plus a self-contained HTML report under hotato-output/. "
        "Two channels (caller and agent separate) give every incident kind; "
        "mono gives silence timing only. `demo=true` runs the bundled demo call. "
        "Returns the CLI's --format json payload. Offline."
    ),
    "scan": (
        "Folder health report over a directory of call recordings (`hotato "
        "scan DIR`): the share of calls with no critical incident, the "
        "per-category breakdown and the worst calls, each with its own autopsy "
        "id for `pin`. `against` compares with an earlier scan; with "
        "`fail_on_worse` a worse call is exit 1. `stereo` lists one "
        "recording's candidate moments instead. Returns the CLI's JSON. Offline."
    ),
    "pull": (
        "Download a stack's recent call recordings into a local folder "
        "(`hotato lab pull`), using the credentials stored by `hotato connect` or "
        "the stack's API-key environment variable; credentials are never "
        "accepted as tool arguments. This is the one network call: the "
        "recording download from the stack's own API. Dual-channel stacks: "
        "vapi, twilio, retell, telnyx. Returns the CLI's JSON."
    ),
    "health": (
        "Pull a platform's recent calls and write the health report "
        "(`hotato <stack> health`, stack one of vapi, retell, twilio, telnyx, "
        "bland, synthflow, millis, elevenlabs, cartesia). Uses the stored "
        "connection or the API-key environment "
        "variable; downloads recordings from the stack's API, scores them "
        "locally. Returns the CLI's JSON."
    ),
    "pin": (
        "Pin one incident as a portable failure contract (`hotato pin "
        "apx-<id>#<rank>`), from the envelope `check` or `scan` stored. "
        "BARGE-IN and TALK-OVER incidents on two-channel calls pin; `expect` "
        "is the human yield/hold decision (default yield). A pinned contract "
        "stays red in CI until the agent is fixed and the call recaptured. "
        "Returns the CLI's JSON. Offline."
    ),
    "prove": (
        "The CI gate (`hotato prove`): re-measure the pinned contracts and any "
        "other activated check (suite, before/after, gauntlet) into one proof. "
        "exit_code 0 only when every activated check passed; 1 failed; 2 "
        "refused or inconclusive, never green. Returns the CLI's JSON "
        "(hotato.proof.v1). Offline."
    ),
    "run_scenarios": (
        "Run a scenario with the deterministic scripted caller (`hotato "
        "lab simulate`): a hotato.scenario.v1 file path or a bundled scenario name "
        "from list_scenarios. A seeded replay is byte-identical; every run is "
        "labelled origin=simulated. Returns the CLI's JSON. Offline."
    ),
    "list_scenarios": (
        "List the bundled scenario packs, including the red-team probes "
        "(`hotato lab simulate --list`). Read-only. Returns the CLI's JSON."
    ),
    "generate_scenarios": (
        "Write a scenario suite from an agent's system prompt file (`hotato "
        "lab scenario generate`): every stated capability crossed with the failure "
        "modes, deterministic and offline. A starting point to edit. Returns "
        "the CLI's JSON."
    ),
    "describe_metrics": (
        "The metric catalog (`hotato lab metrics`): every metric hotato computes or "
        "judges, its family, how it is measured, its unit and the command that "
        "produces it. Read-only. Returns the CLI's JSON."
    ),
    "describe": (
        "The CLI's generated capability manifest (`hotato describe`): the core "
        "loop, every subcommand, its flags and exit codes. Read-only."
    ),
    "list_incidents": (
        "List the incidents `check` and `scan` stored under hotato-output/ (or "
        "`from_dir`), each exactly as `check` returned it plus its call "
        "(autopsy_id, source) and `pinnable` (whether `pin` accepts it). "
        "Filter by `autopsy_id` or `severity` (CRITICAL or WARNING). Read-only."
    ),
}

_CLI_LOCK = None


def _cli_lock():
    global _CLI_LOCK
    if _CLI_LOCK is None:
        import threading

        _CLI_LOCK = threading.Lock()
    return _CLI_LOCK


def core_tool_argv(tool: str, /, **params) -> list:
    """The hotato argv (without the program name) the core tool ``name`` runs
    for ``params``. ``None`` / ``False`` parameters are omitted; ``--format
    json`` is always appended. Pure: touches no file."""
    spec = CORE_TOOL_SPECS[tool]
    argv = [tok.format(**params) for tok in spec["command"]]
    for param in spec.get("positional", ()):
        if params.get(param) is not None:
            argv.append(str(params[param]))
    argv.extend(spec.get("fixed", ()))
    for param, flag in spec.get("options", {}).items():
        if params.get(param) is not None:
            argv.extend([flag, str(params[param])])
    for param, flag in spec.get("repeat", {}).items():
        for value in params.get(param) or ():
            argv.extend([flag, str(value)])
    for param, flag in spec.get("switches", {}).items():
        if params.get(param):
            argv.append(flag)
    argv.extend(["--format", "json"])
    return argv


def _cli_json(argv: list) -> dict:
    """Run one hotato command in-process and return the JSON it printed.

    sys.stdout/sys.stderr are captured (the MCP stdio transport must never
    receive a stray line), and a lock serialises the redirect across core
    tools. The subprocess these command paths can start (ffmpeg, for an
    mp3/m4a in ``check``) runs with its output captured, so nothing reaches
    file descriptor 1. An argparse refusal
    (SystemExit with usage text on stderr) or a command that printed no JSON
    becomes the shared structured error object, never an exception."""
    import contextlib
    import io
    import json as _json

    from . import cli as _cli
    from . import retire as _retire

    # a tool that still runs a retired command must not carry the terminal
    # notice into the error text it returns (docs/RETIRED.md)
    os.environ.setdefault(_retire.ENV_SILENCE, "1")
    out, err = io.StringIO(), io.StringIO()
    with _cli_lock(), contextlib.redirect_stdout(out), \
            contextlib.redirect_stderr(err):
        try:
            code = _cli.main(list(argv))
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 2
    text = out.getvalue().strip()
    payload = None
    if text:
        try:
            payload = _json.loads(text)
        except ValueError:
            start = text.find("{")
            if start >= 0:
                try:
                    payload, _ = _json.JSONDecoder().raw_decode(text[start:])
                except ValueError:
                    payload = None
    if not isinstance(payload, dict):
        message = (err.getvalue().strip().splitlines() or [text or
                   "the command printed no JSON"])[-1]
        return _errors.error_object("usage_error", message)
    payload.setdefault("exit_code", code if code is not None else 0)
    return payload


def _core_digests(name: str, payload: dict) -> list:
    """Content-addressed digests a core tool response carries: the pinned
    contract's canonical digest, or the proof's content id."""
    if name == "pin":
        digest = ((payload.get("contract") or {}).get("attestation")
                  or {}).get("canonical_digest")
        return [digest] if digest else []
    if name == "prove" and payload.get("content_id"):
        return [payload["content_id"]]
    return []


def _guard_output_path(path: str, param: str) -> str:
    """Sandbox a core tool's OUTPUT path (a file or a directory it writes).

    Same threat model as :func:`_guard_report_path`: the resolved path must
    stay inside ``HOTATO_MCP_REPORT_DIR`` when it is set, else inside the
    server's working directory (where ``check`` writes hotato-output/) or the
    OS temp directory. An existing regular file is overwritten only when it is
    already hotato-produced (carries the ``hotato`` marker in its first 4 KB).

    Raises ValueError (surfaced as the shared structured error) on refusal."""
    import tempfile

    real = os.path.realpath(os.path.expanduser(path))
    base = os.environ.get("HOTATO_MCP_REPORT_DIR", "").strip()
    if base:
        roots = [os.path.realpath(os.path.expanduser(base))]
        label = f"HOTATO_MCP_REPORT_DIR ({base})"
    else:
        roots = [os.path.realpath(os.getcwd()),
                 os.path.realpath(tempfile.gettempdir())]
        label = ("the server working directory or the OS temp directory; set "
                 "HOTATO_MCP_REPORT_DIR to write elsewhere")
    inside = False
    for r in roots:
        try:
            if os.path.commonpath([r, real]) == r:
                inside = True
                break
        except ValueError:  # different drives (Windows)
            continue
    if not inside:
        raise ValueError(
            f"{param} must resolve inside {label}; refusing to write {path!r}.")
    if os.path.isfile(real):
        try:
            with _open_regular(real, "r", encoding="utf-8", errors="ignore") as fh:
                head = fh.read(4096)
        except OSError as exc:
            raise ValueError(
                f"{param} {path!r} already exists and cannot be inspected "
                f"before overwrite ({exc}).") from exc
        if "hotato" not in head.lower():
            raise ValueError(
                f"{param} {path!r} already exists and is not a hotato-produced "
                "file; refusing to overwrite it. Choose a new path.")
    return path


def _looks_like_path(value: str) -> bool:
    return (os.sep in value or "/" in value or value.endswith(".json")
            or value.startswith("."))


def run_core_tool(tool: str, /, **params) -> dict:
    """Run the core tool ``name``: sandbox its path parameters, run the CLI
    command, and give the payload the uniform control envelope."""
    import shlex

    spec = CORE_TOOL_SPECS[tool]
    for param in spec.get("positional", ()):
        value = params.get(param)
        if value is not None and str(value).startswith("-"):
            raise ValueError(
                f"{param} must not start with '-' (got {value!r}); a tool "
                "argument is never passed through as a CLI flag")
    for param in spec.get("paths", ()):
        value = params.get(param)
        if value:
            _guard_input_path(str(value), param)
    for param in spec.get("writes", ()):
        value = params.get(param)
        if value:
            _guard_output_path(str(value), param)
    if tool == "run_scenarios" and params.get("scenario") \
            and _looks_like_path(str(params["scenario"])):
        _guard_input_path(str(params["scenario"]), "scenario")
    if tool == "health" and params.get("stack") not in HEALTH_STACKS:
        raise ValueError(
            f"stack must be one of {', '.join(HEALTH_STACKS)} (got "
            f"{params.get('stack')!r})")
    argv = core_tool_argv(tool, **params)
    payload = _cli_json(argv)
    payload["cli_command"] = "hotato " + " ".join(shlex.quote(a) for a in argv)
    if payload.get("ok") is False:
        return _control_error(payload)
    measured = spec.get("measured") and payload.get("exit_code") in (0, 1)
    return _envelope(
        payload,
        evidence_status=_evidence.TIER_MEASURED if measured else None,
        artifact_digests=_core_digests(tool, payload),
    )


def mcp_list_incidents(from_dir: Optional[str] = None,
                       autopsy_id: Optional[str] = None,
                       severity: Optional[str] = None) -> dict:
    """Every incident in the autopsy envelopes under ``from_dir`` (default the
    directory `check` writes, hotato-output/), newest call first by file name
    order, each the `check` JSON incident unchanged plus ``autopsy_id``,
    ``source``, ``mode`` and ``pinnable``."""
    import glob

    from . import pincmd as _pin

    base = from_dir or _pin.DEFAULT_FROM_DIR
    _guard_input_path(base, "from_dir")
    if not os.path.isdir(base):
        raise ValueError(
            f"from_dir {base!r} is not a directory; run check (or scan) first, "
            "or pass the directory that holds its autopsy-<id>.json files")
    sev = severity.upper() if severity else None
    if sev not in (None, "CRITICAL", "WARNING"):
        raise ValueError(f"severity must be CRITICAL or WARNING (got {severity!r})")
    incidents, calls = [], []
    for path in sorted(glob.glob(os.path.join(base, "autopsy-apx-*.json"))):
        apx = os.path.basename(path)[len("autopsy-"):-len(".json")]
        if autopsy_id and apx != autopsy_id:
            continue
        doc = _pin._load_envelope(apx, base)
        calls.append(apx)
        for inc in doc["incidents"]:
            if sev and inc.get("severity") != sev:
                continue
            row = dict(inc)
            row["autopsy_id"] = apx
            row["source"] = doc.get("source")
            row["mode"] = doc.get("mode")
            row["pinnable"] = bool(
                doc.get("mode") == "stereo"
                and inc.get("scan_kind") in _pin.EXPECT_BY_SCAN_KIND)
            incidents.append(row)
    return _envelope({
        "tool": _errors.TOOL, "schema_version": _errors.SCHEMA_VERSION,
        "kind": "incident-list", "from": base, "calls": calls,
        "count": len(incidents), "incidents": incidents, "exit_code": 0,
    })


# --- replay and LiveKit / Pipecat monitoring tools ---------------------------

# A ``cmd:`` replay target starts a local process and a remote target sends the
# pinned caller audio off the machine. Both stay off for an MCP caller (an LLM
# that may be steered by untrusted content) until the operator turns them on in
# the server's environment; a loopback ``ws://`` bridge needs neither.
REPLAY_CMD_ENV = "HOTATO_MCP_ALLOW_CMD_TARGET"
REPLAY_REMOTE_ENV = "HOTATO_MCP_ALLOW_REMOTE_TARGET"


def _env_on(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def _iso(epoch) -> Optional[str]:
    import time as _time

    if not isinstance(epoch, (int, float)) or isinstance(epoch, bool):
        return None
    return _time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime(epoch))


def mcp_replay(contracts: str, target: str, out_dir: Optional[str] = None,
               allow_remote: bool = False, seed: Optional[int] = None,
               frame_ms: Optional[int] = None, pace: Optional[str] = None,
               timeout: Optional[float] = None) -> dict:
    """``hotato contract verify --replay --agent TARGET`` as a tool: replay each
    pinned contract's caller channel against ``target`` (any target
    :func:`hotato.replay.parse_target` accepts), write the new two-channel
    recordings under ``out_dir`` and score them with the contract's own onset,
    label and policy. Returns the contract-verify JSON (lane "replay")."""
    from . import contract as _contract
    from . import replay as _replay

    _guard_input_path(contracts, "contracts")
    out_dir = out_dir or "hotato-replay"
    _guard_output_path(out_dir, "out_dir")
    if os.path.exists(out_dir) and not os.path.isdir(out_dir):
        raise ValueError(f"out_dir {out_dir!r} exists and is not a folder")
    if allow_remote and not _env_on(REPLAY_REMOTE_ENV):
        raise ValueError(
            "allow_remote sends the pinned caller audio off this machine; an MCP "
            f"caller may only do that when the operator sets {REPLAY_REMOTE_ENV}=1 "
            "in the server's environment")
    parsed = _replay.parse_target(target, allow_remote=bool(allow_remote))
    if parsed.get("kind") == "cmd" and not _env_on(REPLAY_CMD_ENV):
        raise ValueError(
            "a cmd: target starts a local process; an MCP caller may only do that "
            f"when the operator sets {REPLAY_CMD_ENV}=1 in the server's "
            "environment. Without it, run the agent behind a ws://127.0.0.1 "
            "bridge and pass that URL")
    allowed_frames = tuple(getattr(_replay, "_ALLOWED_FRAME_MS", (10, 20, 40, 60)))
    frame_ms = _replay.DEFAULT_FRAME_MS if frame_ms is None else frame_ms
    if frame_ms not in allowed_frames:
        raise ValueError("frame_ms must be one of "
                         + ", ".join(str(f) for f in allowed_frames))
    pace = pace or "lockstep"
    if pace not in _replay.PACES:
        raise ValueError(f"pace must be one of {', '.join(_replay.PACES)}")
    timeout = _replay.DEFAULT_TIMEOUT_SEC if timeout is None else float(timeout)
    if timeout <= 0:
        raise ValueError("timeout must be a positive number of seconds")
    if seed is not None and seed < 0:
        raise ValueError("seed must be a non-negative integer")
    os.makedirs(out_dir, exist_ok=True)
    verified = _contract.verify_contracts(contracts, replay={
        "target": parsed, "out_dir": out_dir, "seed": seed,
        "frame_ms": frame_ms, "pace": pace, "timeout": timeout,
    })
    results = verified.get("results") or []
    digests = [r["replay"]["agent_pcm_sha256"] for r in results
               if (r.get("replay") or {}).get("agent_pcm_sha256")]
    scored = any(r.get("scorable") for r in results)
    return _envelope(verified,
                     evidence_status=_evidence.TIER_MEASURED if scored else None,
                     artifact_digests=digests)


def mcp_monitor_sessions(sessions: str, stack: str,
                         limit: Optional[int] = None) -> dict:
    """The finished LiveKit reporter / Pipecat observer sessions in
    ``sessions``, oldest first (the newest ``limit`` when set)."""
    from . import monitor_sessions as _ms

    _guard_input_path(sessions, "sessions")
    if stack not in _ms.SESSION_STACKS:
        raise ValueError(f"stack must be one of {', '.join(_ms.SESSION_STACKS)} "
                         f"(got {stack!r})")
    if limit is not None and limit < 1:
        raise ValueError("limit must be at least 1")
    found = _ms.find_sessions(sessions, stack)
    if limit is not None:
        found = found[-limit:]
    rows = [{"id": s["id"], "agent_id": s.get("agent_id"),
             "started_at": _iso(s.get("started")),
             "finished_at": _iso(s.get("created")),
             "recording": s.get("_wav")} for s in found]
    return _envelope({
        "tool": _errors.TOOL, "schema_version": _errors.SCHEMA_VERSION,
        "kind": "monitor-sessions", "stack": stack, "sessions_dir": sessions,
        "count": len(rows), "sessions": rows, "exit_code": 0,
    })


def mcp_monitor_once(sessions: str, stack: str, store: str = "hotato-monitor",
                     since: str = "1h", limit: int = 50,
                     allow_mono: bool = False) -> dict:
    """One ``hotato monitor run --stack livekit|pipecat --sessions DIR --once``
    cycle with no alert channels: score the sessions not yet in ``store`` and
    return each new event (score, incidents, HTML report, autopsy envelope for
    ``pin`` / ``list_incidents``)."""
    import json as _json

    from . import monitor as _monitor
    from . import monitor_sessions as _ms

    _guard_input_path(sessions, "sessions")
    _guard_output_path(store, "store")
    if stack not in _ms.SESSION_STACKS:
        raise ValueError(f"stack must be one of {', '.join(_ms.SESSION_STACKS)} "
                         f"(got {stack!r})")
    if not os.path.isdir(sessions):
        raise ValueError(f"sessions {sessions!r} is not a folder")
    if limit < 1:
        raise ValueError("limit must be at least 1")
    source = _ms.SessionSource(sessions)
    mon = _monitor.Monitor(
        stack, _monitor.Store(store), [], _monitor.Destinations(use_env=False),
        allow_mono=allow_mono, backfill=since, limit=limit,
        lister=source.lister, fetcher=source.fetcher)
    summary = mon.run_cycle()
    events = []
    for call_id in summary.get("events") or ():
        try:
            with _open_regular(mon.store.event_path(call_id), "r",
                               encoding="utf-8") as fh:
                doc = _json.load(fh)
        except (OSError, ValueError):
            continue
        events.append({k: v for k, v in doc.items() if not k.startswith("_")})
    return _envelope({
        "tool": _errors.TOOL, "schema_version": _errors.SCHEMA_VERSION,
        "kind": "monitor-cycle", "stack": stack, "sessions_dir": sessions,
        "store": mon.store.root, "autopsy_dir": mon.store.autopsy_dir,
        "listed": summary.get("listed", 0), "scored": summary.get("scored", 0),
        "unscored": summary.get("unscored", 0), "retry": summary.get("retry", 0),
        "events": events, "exit_code": 0,
    }, evidence_status=_evidence.TIER_MEASURED if summary.get("scored") else None)


# --- MCP metadata: titles, annotations, schemas -------------------------------

_CONTROL_KEYS = ("evidence_status", "refusal_reason", "artifact_digests",
                 "pending_irreversible_action")

_BASE_OUTPUT_PROPERTIES = {
    "evidence_status": {
        "type": ["integer", "string", "null"],
        "description": "evidence tier (or authenticity axis) of this result; "
                       "null for a pure read or a refusal"},
    "refusal_reason": {"type": ["string", "null"],
                       "description": "why the request was declined, else null"},
    "artifact_digests": {"type": "array", "items": {"type": "string"},
                         "description": "content-addressed digests this result touched"},
    "pending_irreversible_action": {
        "type": ["string", "object", "null"],
        "description": "the human-gated action still pending (e.g. deployment "
                       "approval), else null"},
    "ok": {"type": "boolean", "description": "false on a refusal or an error"},
    "exit_code": {"type": "integer",
                  "description": "the CLI exit code: 0 pass, 1 fail, 2 refused"},
    "error_code": {"type": "string"},
    "message": {"type": "string"},
}


def _output_schema(**extra) -> dict:
    """Every result, success or refusal, carries the four control keys; the
    rest is tool-specific and absent on a refusal, so only those are required."""
    props = dict(_BASE_OUTPUT_PROPERTIES)
    props.update(extra)
    return {"type": "object", "properties": props,
            "required": list(_CONTROL_KEYS), "additionalProperties": True}


def _ann(read_only: bool, destructive: bool = False, idempotent: bool = False,
         open_world: bool = False) -> dict:
    return {"readOnlyHint": read_only, "destructiveHint": destructive,
            "idempotentHint": idempotent, "openWorldHint": open_world}


_READ = _ann(True, idempotent=True)
_OBJ = {"type": "object"}
_OBJECTS = {"type": "array", "items": {"type": "object"}}
_CLI = {"cli_command": {"type": "string",
                        "description": "the equivalent hotato command line"}}
_STACK_SESSIONS = {"type": "string", "enum": ["livekit", "pipecat"],
                   "description": "livekit (HotatoReporter folders) or pipecat "
                                  "(HotatoObserver folders)"}
_SESSIONS_DIR = {"type": "string", "minLength": 1,
                 "description": "the folder the reporter/observer writes "
                                "(its out_dir, default hotato-output)"}

TOOL_META = {
    "voice_eval_run": {
        "title": "Score a call recording (turn-taking)",
        "annotations": _ann(False, idempotent=True),
        "params": {"expect": {"enum": ["yield", "hold"]},
                   "caller_channel": {"minimum": 0},
                   "agent_channel": {"minimum": 0}},
        "output": {"events": _OBJECTS, "summary": _OBJ,
                   "report_path": {"type": "string"}},
    },
    "counterexample_compile": {"title": "Compile a counterexample capsule",
                               "annotations": _ann(False)},
    "counterexample_verify": {"title": "Verify a counterexample capsule",
                              "annotations": _READ},
    "counterexample_reproduce": {"title": "Reproduce a counterexample capsule",
                                 "annotations": _READ},
    "fleet_status": {"title": "Fleet workspace status", "annotations": _READ},
    "candidate_list": {"title": "List candidate moments", "annotations": _READ,
                       "params": {"limit": {"minimum": 1}}},
    "candidate_inspect": {"title": "Inspect a candidate moment",
                          "annotations": _READ},
    "contract_list": {"title": "List workspace contracts", "annotations": _READ},
    "trial_explain": {"title": "Explain a trial verdict", "annotations": _READ},
    "experiment_status": {"title": "Experiment status", "annotations": _READ},
    "artifact_verify": {"title": "Verify a contract bundle", "annotations": _READ},
    "experiment_propose": {"title": "Propose experiment variants",
                           "annotations": _READ},
    "experiment_create": {"title": "Precommit an experiment manifest",
                          "annotations": _ann(False)},
    "experiment_run": {"title": "Run a clone-scoped experiment",
                       "annotations": _ann(False)},
    "clone_cleanup": {"title": "Delete a staging clone",
                      "annotations": _ann(False, destructive=True,
                                          idempotent=True, open_world=True)},
    "check": {"title": "Check one call recording",
              "annotations": _ann(False, idempotent=True), "output": _CLI},
    "scan": {"title": "Scan a folder of call recordings",
             "annotations": _ann(False, idempotent=True), "output": _CLI},
    "pull": {"title": "Pull recent call recordings",
             "annotations": _ann(False, open_world=True), "output": _CLI},
    "health": {"title": "Platform health report",
               "annotations": _ann(False, open_world=True),
               "params": {"stack": {"enum": list(HEALTH_STACKS)}},
               "output": _CLI},
    "pin": {"title": "Pin an incident as a contract",
            "annotations": _ann(False, destructive=True), "output": _CLI},
    "prove": {"title": "Prove (the CI gate)",
              "annotations": _ann(False, idempotent=True), "output": _CLI},
    "run_scenarios": {"title": "Run a simulated scenario",
                      "annotations": _ann(False, idempotent=True), "output": _CLI},
    "list_scenarios": {"title": "List bundled scenarios", "annotations": _READ,
                       "output": _CLI},
    "generate_scenarios": {"title": "Generate scenarios from a system prompt",
                           "annotations": _ann(False, idempotent=True),
                           "output": _CLI},
    "describe_metrics": {"title": "Describe the metric catalog",
                         "annotations": _READ, "output": _CLI},
    "describe": {"title": "Describe the CLI", "annotations": _READ, "output": _CLI},
    "list_incidents": {"title": "List stored incidents", "annotations": _READ,
                       "output": {"count": {"type": "integer"},
                                  "incidents": _OBJECTS,
                                  "calls": {"type": "array",
                                            "items": {"type": "string"}}}},
    "replay": {
        "title": "Replay pinned calls against the current agent",
        "annotations": _ann(False, open_world=True),
        "params": {
            "contracts": {"minLength": 1, "description": (
                "a contract bundle folder, or a folder of *.hotato bundles "
                "(what pin writes, default contracts/)")},
            "target": {"minLength": 1, "description": (
                "the agent under test, any target hotato replay accepts: "
                "ws://127.0.0.1:PORT/PATH for a hotato.replay.v1 bridge (a "
                "LiveKit room, Pipecat pipeline, SIP leg or hosted agent), or "
                "cmd:<command line> for a local agent process (needs the "
                f"operator's {REPLAY_CMD_ENV}=1)")},
            "out_dir": {"description": "where the new recordings are written "
                                       "(default hotato-replay)"},
            "allow_remote": {"description": (
                "allow a non-loopback wss:// target; sends the pinned caller "
                f"audio off this machine (needs the operator's {REPLAY_REMOTE_ENV}=1)")},
            "seed": {"minimum": 0, "description": "replay seed (default: stable "
                                                  "per contract)"},
            "frame_ms": {"enum": [10, 20, 40, 60],
                         "description": "frame size in ms (default 20)"},
            "pace": {"enum": ["lockstep", "realtime"], "description": (
                "lockstep (default) exchanges frames as fast as the agent "
                "answers; realtime paces them on the wall clock")},
            "timeout": {"exclusiveMinimum": 0, "description": (
                "seconds to wait for each agent frame (default 10)")},
        },
        "output": {
            "kind": {"type": "string"}, "lane": {"type": "string"},
            "replay": _OBJ, "dir": {"type": "string"},
            "count": {"type": "integer"},
            "results": {"type": "array", "items": {
                "type": "object",
                "properties": {"id": {"type": "string"},
                               "passed": {"type": "boolean"},
                               "scorable": {"type": "boolean"},
                               "replay": _OBJ}}},
            "summary": {"type": "object", "properties": {
                "passed": {"type": "integer"}, "failed": {"type": "integer"}}},
        },
    },
    "monitor_sessions": {
        "title": "List LiveKit or Pipecat sessions",
        "annotations": _READ,
        "params": {"sessions": _SESSIONS_DIR, "stack": _STACK_SESSIONS,
                   "limit": {"minimum": 1,
                             "description": "only the newest N sessions"}},
        "output": {
            "stack": {"type": "string"}, "sessions_dir": {"type": "string"},
            "count": {"type": "integer"},
            "sessions": {"type": "array", "items": {
                "type": "object", "required": ["id", "recording"],
                "properties": {"id": {"type": "string"},
                               "agent_id": {"type": ["string", "null"]},
                               "started_at": {"type": ["string", "null"]},
                               "finished_at": {"type": ["string", "null"]},
                               "recording": {"type": "string"}}}},
        },
    },
    "monitor_once": {
        "title": "Score new LiveKit or Pipecat sessions",
        "annotations": _ann(False),
        "params": {
            "sessions": _SESSIONS_DIR, "stack": _STACK_SESSIONS,
            "store": {"minLength": 1, "description": (
                "the monitor store: events, recordings, HTML reports and autopsy "
                "envelopes (default hotato-monitor); a session already in it is "
                "not scored again")},
            "since": {"minLength": 1, "description": (
                "on the store's first cycle, how far back to look, e.g. 1h, 2d "
                "(default 1h)")},
            "limit": {"minimum": 1, "description": "sessions per cycle (default 50)"},
            "allow_mono": {"description": "score a one-channel recording too"},
        },
        "output": {
            "stack": {"type": "string"}, "store": {"type": "string"},
            "autopsy_dir": {"type": "string"},
            "listed": {"type": "integer"}, "scored": {"type": "integer"},
            "unscored": {"type": "integer"}, "retry": {"type": "integer"},
            "events": _OBJECTS,
        },
    },
}
for _name, _meta in TOOL_META.items():
    _meta["output_schema"] = _output_schema(**_meta.pop("output", {}))
del _name, _meta

_TOOL_DESCRIPTIONS_LOOP = {
    "replay": (
        "Replay pinned contracts against the CURRENT agent build (`hotato "
        "contract verify --replay --agent TARGET`): stream each contract's "
        "pinned caller audio into the agent, record the new two-channel call, "
        "and score it with the contract's own onset, label and policy. A fixed "
        "agent turns the contract green; an agent that still talks over the "
        "caller stays red; a call that cannot be completed is not a pass. "
        "`target` is any replay target (a ws:// hotato.replay.v1 bridge for "
        "LiveKit, Pipecat, SIP or a hosted agent; cmd: for a local process when "
        "the operator allows it). Returns the contract-verify JSON with lane "
        "\"replay\" and each new recording."
    ),
    "monitor_sessions": (
        "List the finished sessions a LiveKit HotatoReporter or Pipecat "
        "HotatoObserver wrote to a folder: id, agent label, start and finish "
        "time, and the two-channel recording (score one with `check` or "
        "`voice_eval_run`). Read-only."
    ),
    "monitor_once": (
        "One monitoring pass over a LiveKit or Pipecat session folder (`hotato "
        "monitor run --stack livekit|pipecat --sessions DIR --once`), with no "
        "alert channels: scores every finished session the store has not seen "
        "and returns each one's score, incidents, HTML report and autopsy "
        "envelope. `list_incidents` and `pin` take the returned `autopsy_dir` "
        "as `from_dir`. Local; nothing leaves the machine."
    ),
}

SERVER_INSTRUCTIONS = """\
hotato measures turn-taking in voice-agent calls (barge-in, talk-over, dead air, \
latency) from two-channel recordings, offline, and turns a failure into a \
contract CI keeps red until the agent is fixed.
Core loop: check (one recording) or scan (a folder) -> list_incidents -> pin an \
incident -> prove (the CI gate). After changing the agent, replay re-runs each \
pinned caller against the current build and scores the new call. LiveKit and \
Pipecat apps: monitor_sessions lists the sessions the HotatoReporter or \
HotatoObserver wrote; monitor_once scores the new ones. describe lists every \
CLI command.
Paths are sandboxed: reads inside HOTATO_MCP_INPUT_DIR (default: the temp \
directory, the working directory, hotato's bundled fixtures), writes inside \
HOTATO_MCP_REPORT_DIR (default: the working directory or the temp directory).
Every result carries evidence_status, refusal_reason, artifact_digests and \
pending_irreversible_action; ok:false is a refusal with a message saying what \
to change. No tool deploys anything."""

# Keys whose string value names a file a tool wrote or read; each existing one
# is returned as a resource_link.
RESOURCE_LINK_KEYS = ("report_path", "recording", "html", "html_path", "junit",
                      "out", "output", "json_path", "envelope")

_TEXT_SUFFIXES = (".json", ".jsonl", ".html", ".htm", ".txt", ".md", ".xml",
                  ".csv", ".yaml", ".yml", ".log")
_MAX_RESOURCE_BYTES = 16 * 1024 * 1024


def _readable_roots() -> list:
    """Where a ``file://`` resource may be read from: the input and output
    sandboxes together (the temp and working directories stand in for either
    when it is not configured)."""
    import tempfile

    roots, defaults = [], False
    for variable in ("HOTATO_MCP_INPUT_DIR", "HOTATO_MCP_REPORT_DIR"):
        value = os.environ.get(variable, "").strip()
        if value:
            roots.append(os.path.realpath(os.path.expanduser(value)))
        else:
            defaults = True
    if defaults:
        roots += [os.path.realpath(tempfile.gettempdir()),
                  os.path.realpath(os.getcwd())]
    return roots


def _read_file_resource(uri: str) -> dict:
    """``resources/read`` for a ``file://`` URI (the resource links tools
    return), confined to :func:`_readable_roots`."""
    import base64
    import mimetypes
    from urllib.parse import unquote, urlsplit

    parts = urlsplit(uri)
    if parts.netloc not in ("", "localhost"):
        raise ValueError("only local file:// URIs are served")
    path = unquote(parts.path)
    if os.name == "nt" and len(path) > 2 and path[0] == "/" and path[2] == ":":
        path = path[1:]
    real = os.path.realpath(path)
    inside = False
    for root in _readable_roots():
        try:
            if os.path.commonpath([root, real]) == root:
                inside = True
                break
        except ValueError:
            continue
    if not inside:
        raise ValueError("the file is outside HOTATO_MCP_INPUT_DIR / "
                         "HOTATO_MCP_REPORT_DIR (or the temp and working "
                         "directories when those are unset)")
    if not os.path.isfile(real):
        raise ValueError("no such file")
    if os.path.getsize(real) > _MAX_RESOURCE_BYTES:
        raise ValueError(f"the file is larger than {_MAX_RESOURCE_BYTES} bytes")
    mime = mimetypes.guess_type(real)[0] or "application/octet-stream"
    with _open_regular(real, "rb") as fh:
        data = fh.read()
    if real.lower().endswith(_TEXT_SUFFIXES):
        return {"mimeType": mime, "text": data.decode("utf-8", errors="replace")}
    return {"mimeType": mime, "blob": base64.b64encode(data).decode("ascii")}


def _add_schema_resources(server) -> None:
    """Each JSON Schema shipped in the package as ``hotato://schema/<file>``."""
    import json as _json
    from importlib import resources

    try:
        entries = sorted((p for p in resources.files("hotato").joinpath("schema").iterdir()
                          if p.name.endswith(".json")), key=lambda p: p.name)
    except Exception:  # pragma: no cover - the schema folder always ships
        return
    for entry in entries:
        description = None
        try:
            # open-ok: bundled importlib resource (installed package data, not a user path)
            doc = _json.loads(entry.read_text(encoding="utf-8"))
            description = doc.get("description") or doc.get("title")
        except (OSError, ValueError, AttributeError):
            pass

        def reader(entry=entry) -> dict:
            # open-ok: bundled importlib resource (installed package data, not a user path)
            text = entry.read_text(encoding="utf-8")
            return {"mimeType": "application/schema+json", "text": text}

        server.add_resource(
            f"hotato://schema/{entry.name}", name=entry.name,
            title=f"{entry.name} (JSON Schema)",
            description=description[:300] if isinstance(description, str) else None,
            mime_type="application/schema+json", reader=reader)


def _user(text: str) -> list:
    return [{"role": "user", "content": {"type": "text", "text": text}}]


def _add_prompts(server) -> None:
    server.add_prompt(
        "triage_recording", title="Find, pin and gate a call failure",
        description="Check one recording, pin its worst incident, run the gate.",
        arguments=[{"name": "recording", "required": True,
                    "description": "path to a two-channel call recording"}],
        render=lambda a: _user(
            f"Run the hotato `check` tool on {a['recording']}. Then call "
            "`list_incidents` and pick the most severe incident with "
            "pinnable=true; explain it in one line with its timestamp and "
            "magnitude. Pin it with `pin` (ref apx-<id>#<rank>) and run `prove` "
            "on the contracts folder. Report the contract path and the prove "
            "exit_code. Do not pin anything that is not pinnable."))
    server.add_prompt(
        "verify_fix_with_replay", title="Check an agent fix by replay",
        description="Replay the pinned callers against the current agent build.",
        arguments=[{"name": "contracts", "required": True,
                    "description": "the contracts folder pin wrote"},
                   {"name": "target", "required": True,
                    "description": "the agent under test, e.g. ws://127.0.0.1:8765/replay"}],
        render=lambda a: _user(
            f"Run the hotato `replay` tool with contracts={a['contracts']} and "
            f"target={a['target']}. For each contract say whether it passed, "
            "the measured seconds_to_yield and talk_over_sec, and the new "
            "recording. If a contract is not scorable, quote its "
            "not_scorable_reason. Summarise how many passed and failed."))
    server.add_prompt(
        "watch_live_sessions", title="Score new LiveKit or Pipecat sessions",
        description="List and score the sessions a LiveKit or Pipecat app wrote.",
        arguments=[{"name": "stack", "required": True,
                    "description": "livekit or pipecat"},
                   {"name": "sessions", "required": True,
                    "description": "the folder the HotatoReporter or HotatoObserver writes"}],
        render=lambda a: _user(
            f"Call the hotato `monitor_sessions` tool with stack={a['stack']} and "
            f"sessions={a['sessions']}, then `monitor_once` with the same "
            "arguments. List each scored session's score and its incidents, "
            "worst first. For a barge-in or talk-over incident, offer to pin it "
            "with `pin` using the returned autopsy_dir as from_dir."))


def _mcp_error_payload(message: str) -> dict:
    """The control-envelope error a malformed tool call returns."""
    return _control_error(_errors.error_object("usage_error", message))


def _register_core_tools(server) -> None:
    """Register the core-loop tools (CORE_TOOL_SPECS) on ``server``."""
    d = _CORE_TOOL_DESCRIPTIONS

    @server.tool(name="check", description=d["check"])
    def check(recording: Optional[str] = None, demo: bool = False,
              trace: Optional[str] = None,
              cost_config: Optional[str] = None) -> dict:
        return _guarded(run_core_tool, "check", recording=recording, demo=demo,
                        trace=trace, cost_config=cost_config)

    @server.tool(name="scan", description=d["scan"])
    def scan(directory: Optional[str] = None, stereo: Optional[str] = None,
             against: Optional[str] = None, fail_on_worse: bool = False,
             tolerance: Optional[float] = None, top: Optional[int] = None,
             min_gap: Optional[float] = None,
             caller_channel: Optional[int] = None,
             agent_channel: Optional[int] = None,
             out: Optional[str] = None) -> dict:
        return _guarded(run_core_tool, "scan", directory=directory,
                        stereo=stereo, against=against,
                        fail_on_worse=fail_on_worse, tolerance=tolerance,
                        top=top, min_gap=min_gap, caller_channel=caller_channel,
                        agent_channel=agent_channel, out=out)

    @server.tool(name="pull", description=d["pull"])
    def pull(stack: Optional[str] = None, since: Optional[str] = None,
             limit: Optional[int] = None, call_ids: Optional[list] = None,
             out: Optional[str] = None, allow_mono: bool = False,
             score: bool = False) -> dict:
        return _guarded(run_core_tool, "pull", stack=stack, since=since,
                        limit=limit, call_ids=call_ids, out=out,
                        allow_mono=allow_mono, score=score)

    @server.tool(name="health", description=d["health"])
    def health(stack: str = "vapi", last: Optional[str] = None,
               limit: Optional[int] = None, call_ids: Optional[list] = None,
               dir: Optional[str] = None,
               output: Optional[str] = None) -> dict:
        return _guarded(run_core_tool, "health", stack=stack, last=last,
                        limit=limit, call_ids=call_ids, dir=dir, output=output)

    @server.tool(name="pin", description=d["pin"])
    def pin(ref: str, expect: Optional[str] = None,
            from_dir: Optional[str] = None, out: Optional[str] = None,
            reviewer: Optional[str] = None, force: bool = False) -> dict:
        return _guarded(run_core_tool, "pin", ref=ref, expect=expect,
                        from_dir=from_dir, out=out, reviewer=reviewer,
                        force=force)

    @server.tool(name="prove", description=d["prove"])
    def prove(contracts: Optional[str] = None, suite: Optional[str] = None,
              agent: Optional[str] = None, before: Optional[str] = None,
              after: Optional[str] = None, min_n: Optional[int] = None,
              gauntlet: bool = False, name: Optional[str] = None,
              out: Optional[str] = None,
              junit: Optional[str] = None) -> dict:
        return _guarded(run_core_tool, "prove", contracts=contracts,
                        suite=suite, agent=agent, before=before, after=after,
                        min_n=min_n, gauntlet=gauntlet, name=name, out=out,
                        junit=junit)

    @server.tool(name="run_scenarios", description=d["run_scenarios"])
    def run_scenarios(scenario: str, seed: Optional[int] = None,
                      repetitions: Optional[int] = None,
                      out: Optional[str] = None,
                      conversation_test: Optional[str] = None,
                      matrix: Optional[str] = None) -> dict:
        return _guarded(run_core_tool, "run_scenarios", scenario=scenario,
                        seed=seed, repetitions=repetitions, out=out,
                        conversation_test=conversation_test, matrix=matrix)

    @server.tool(name="list_scenarios", description=d["list_scenarios"])
    def list_scenarios() -> dict:
        return _guarded(run_core_tool, "list_scenarios")

    @server.tool(name="generate_scenarios", description=d["generate_scenarios"])
    def generate_scenarios(prompt: str, out: str,
                           stack: Optional[str] = None,
                           max_scenarios: Optional[int] = None) -> dict:
        return _guarded(run_core_tool, "generate_scenarios", prompt=prompt,
                        out=out, stack=stack, max_scenarios=max_scenarios)

    @server.tool(name="describe_metrics", description=d["describe_metrics"])
    def describe_metrics(family: Optional[str] = None) -> dict:
        return _guarded(run_core_tool, "describe_metrics", family=family)

    @server.tool(name="describe", description=d["describe"])
    def describe() -> dict:
        return _guarded(run_core_tool, "describe")

    @server.tool(name="list_incidents", description=d["list_incidents"])
    def list_incidents(from_dir: Optional[str] = None,
                       autopsy_id: Optional[str] = None,
                       severity: Optional[str] = None) -> dict:
        return _guarded(mcp_list_incidents, from_dir, autopsy_id, severity)


def build_server():
    """Construct the MCP server (stdlib-only, :class:`hotato.mcp_protocol.Server`)
    with every tool, the schema resources and the workflow prompts registered.
    ``server.tools`` maps each tool name to its Python callable; ``server.specs``
    holds what ``tools/list`` advertises (title, annotations, schemas)."""
    from . import __version__ as _hotato_version
    from .mcp_protocol import Server

    server = Server(
        "hotato", _hotato_version, title="hotato",
        description=("Voice-agent regression testing: find what broke in a call, "
                     "pin it, keep CI red until it is fixed. Local and offline."),
        website_url="https://hotato.dev",
        instructions=SERVER_INSTRUCTIONS,
        tool_metadata=TOOL_META,
        error_payload=_mcp_error_payload,
        link_keys=RESOURCE_LINK_KEYS,
        file_reader=_read_file_resource,
    )

    @server.tool(name="voice_eval_run", description=_TOOL_DESCRIPTION)
    def voice_eval_run(
        stereo: Optional[str] = None,
        caller: Optional[str] = None,
        agent: Optional[str] = None,
        suite: Optional[str] = None,
        stack: str = "generic",
        expect: str = "yield",
        onset_sec: Optional[float] = None,
        caller_channel: int = 0,
        agent_channel: int = 1,
        max_talk_over_sec: Optional[float] = None,
        max_time_to_yield_sec: Optional[float] = None,
        report_path: Optional[str] = None,
        transcribe: bool = False,
        transcribe_no_cache: bool = False,
        channel_map_confirmed: bool = False,
    ) -> dict:
        return _guarded(
            _run_tool,
            stereo=stereo,
            caller=caller,
            agent=agent,
            suite=suite,
            stack=stack,
            expect=expect,
            onset_sec=onset_sec,
            caller_channel=caller_channel,
            agent_channel=agent_channel,
            max_talk_over_sec=max_talk_over_sec,
            max_time_to_yield_sec=max_time_to_yield_sec,
            report_path=report_path,
            transcribe=transcribe,
            transcribe_no_cache=transcribe_no_cache,
            channel_map_confirmed=channel_map_confirmed,
        )

    @server.tool(
        name="counterexample_compile",
        description=(
            "Compile one deterministic scripted-scenario failure into a private "
            "proof-preserving .hotato-repro capsule. Offline; inputs and output "
            "are sandboxed; existing output is never replaced."
        ),
    )
    def counterexample_compile(
        scenario_path: str,
        test_path: str,
        target: str,
        out_dir: str,
        budget: int = 512,
        seed: Optional[int] = None,
    ) -> dict:
        return _guarded(
            mcp_counterexample_compile,
            scenario_path, test_path, target, out_dir, budget, seed,
        )

    @server.tool(
        name="counterexample_verify",
        description=(
            "Audit a private .hotato-repro capsule: manifest, frozen source, "
            "proof-engine provenance, delete-only chain, exact failure, and "
            "claimed local minimality. Read-only."
        ),
    )
    def counterexample_verify(path: str) -> dict:
        return _guarded(mcp_counterexample_verify, path)

    @server.tool(
        name="counterexample_reproduce",
        description=(
            "Run a private capsule's reduced fixture under the current Hotato "
            "evaluator. Permits evaluator-version drift while requiring the "
            "source-selected structured failure branch. Read-only."
        ),
    )
    def counterexample_reproduce(path: str) -> dict:
        return _guarded(mcp_counterexample_reproduce, path)

    @server.tool(name="fleet_status", description="Read the local fleet workspace rollup (counts + jobs). Read-only.")
    def fleet_status(home: Optional[str] = None, workspace_id: str = "default") -> dict:
        return _guarded(mcp_fleet_status, home, workspace_id)

    @server.tool(name="candidate_list", description="List top candidate moments awaiting human review. Read-only; never labels.")
    def candidate_list(home: Optional[str] = None, workspace_id: str = "default",
                       agent_id: Optional[str] = None, limit: int = 10) -> dict:
        return _guarded(mcp_candidate_list, home, workspace_id, agent_id, limit)

    @server.tool(name="candidate_inspect", description="Inspect one candidate moment: onset, measured components (severity/input_health/recurrence/novelty/covered_by_contract), and trust findings. Read-only; never labels.")
    def candidate_inspect(home: Optional[str] = None, workspace_id: str = "default",
                          candidate_id: str = "", agent_id: Optional[str] = None) -> dict:
        return _guarded(mcp_candidate_inspect, home, workspace_id, candidate_id, agent_id)

    @server.tool(name="contract_list", description="List contracts in a workspace. Read-only.")
    def contract_list(home: Optional[str] = None, workspace_id: str = "default") -> dict:
        return _guarded(mcp_contract_list, home, workspace_id)

    @server.tool(name="trial_explain", description="Explain a recorded trial's verdict, evidence tier, recommendation, and any pending human-gated action. Read-only.")
    def trial_explain(home: Optional[str] = None, workspace_id: str = "default",
                      trial_id: str = "") -> dict:
        return _guarded(mcp_trial_explain, home, workspace_id, trial_id)

    @server.tool(name="experiment_status", description="Report a trial's current verdict, evidence tier, recommendation, manifest hash, and any pending human-gated action. Read-only.")
    def experiment_status(home: Optional[str] = None, workspace_id: str = "default",
                          trial_id: str = "") -> dict:
        return _guarded(mcp_experiment_status, home, workspace_id, trial_id)

    @server.tool(name="artifact_verify", description="Verify a contract bundle's authenticity + evidence without trusting it. Read-only.")
    def artifact_verify(report_path: str) -> dict:
        return _guarded(mcp_artifact_verify, report_path)

    @server.tool(name="experiment_propose", description="Propose a bounded variant set with expected effects. Read-only; does not clone, apply, or deploy.")
    def experiment_propose(home: Optional[str] = None, workspace_id: str = "default",
                           agent_id: str = "", contract_id: str = "",
                           parameter: str = "interrupt_sensitivity") -> dict:
        return _guarded(mcp_experiment_propose, home, workspace_id, agent_id, contract_id, parameter)

    @server.tool(name="experiment_create", description="Clone-scoped: precommit a trial manifest from a committed battery BEFORE any capture, so the fixture universe is fixed ahead of the results. Never captures, never deploys.")
    def experiment_create(home: Optional[str] = None, workspace_id: str = "default",
                          agent_id: str = "", trial_id: str = "",
                          battery_path: str = "", min_n: int = 1) -> dict:
        return _guarded(mcp_experiment_create, home, workspace_id, agent_id, trial_id,
                                     battery_path, min_n)

    @server.tool(name="experiment_run", description="Clone-scoped: recompute a before/after trial (offline, no network, no production mutation) and record a recommendation. Names any pending human-gated action.")
    def experiment_run(home: Optional[str] = None, workspace_id: str = "default",
                       agent_id: str = "", trial_id: str = "", battery_path: str = "",
                       before_path: str = "", after_path: str = "", min_n: int = 1) -> dict:
        return _guarded(mcp_experiment_run, home, workspace_id, agent_id, trial_id, battery_path,
                                  before_path, after_path, min_n)

    @server.tool(name="clone_cleanup", description="Clone-scoped: delete a STAGING clone THIS tool created, authorized by its durable clone receipt (referenced by trial_id or receipt_id) -- never a raw clone id or display name. Never touches production.")
    def clone_cleanup(home: Optional[str] = None, workspace_id: str = "default",
                      trial_id: str = "", receipt_id: str = "", stack: str = "mock",
                      work_dir: str = ".") -> dict:
        return _guarded(mcp_clone_cleanup, home, workspace_id, trial_id, receipt_id, stack, work_dir)

    _register_core_tools(server)

    loop = _TOOL_DESCRIPTIONS_LOOP

    @server.tool(name="replay", description=loop["replay"])
    def replay(contracts: str, target: str, out_dir: Optional[str] = None,
               allow_remote: bool = False, seed: Optional[int] = None,
               frame_ms: Optional[int] = None, pace: Optional[str] = None,
               timeout: Optional[float] = None) -> dict:
        return _guarded(mcp_replay, contracts, target, out_dir, allow_remote,
                        seed, frame_ms, pace, timeout)

    @server.tool(name="monitor_sessions", description=loop["monitor_sessions"])
    def monitor_sessions(sessions: str, stack: str,
                         limit: Optional[int] = None) -> dict:
        return _guarded(mcp_monitor_sessions, sessions, stack, limit)

    @server.tool(name="monitor_once", description=loop["monitor_once"])
    def monitor_once(sessions: str, stack: str, store: str = "hotato-monitor",
                     since: str = "1h", limit: int = 50,
                     allow_mono: bool = False) -> dict:
        return _guarded(mcp_monitor_once, sessions, stack, store, since, limit,
                        allow_mono)

    _add_schema_resources(server)
    _add_prompts(server)
    return server


def main(argv=None) -> int:
    server = build_server()
    stdin = sys.stdin.buffer
    # Keep the protocol stream clean: JSON-RPC goes to a private copy of file
    # descriptor 1, and descriptor 1 itself now points at stderr, so a stray
    # print or a child process writing to stdout can never corrupt a frame.
    try:
        proto = os.fdopen(os.dup(sys.stdout.fileno()), "wb")
        sys.stdout.flush()
        os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
    except (AttributeError, OSError, ValueError):  # no real descriptors
        proto = sys.stdout.buffer
    server.run(stdin, proto)
    return 0


if __name__ == "__main__":
    sys.exit(main())
