"""``hotato investigate``: one recording (a local WAV you hand it, or a live
pull from a connected stack by call id) -> ranked candidate turn-taking
moments, an honestly-authenticated capture origin, the K6 verdict-eligibility
gate, and -- for every candidate -- the EXACT next command that turns it into
a signed, CI-ready contract.

This is discovery + guidance, nothing more: ``hotato investigate`` never
labels intent (energy is not intent) and never mints a label itself. The
human keeps the one decision that matters -- which candidate is a real bug,
and whether it should have yielded or held -- by running the command this
tool prints: ``hotato investigate label <candidate_ref> --expect yield|hold``.

Every step reuses an existing, shipped primitive; nothing here reimplements
one:

  * audio in            -- ``hotato.capture`` (``fetch_one``/``resolve_creds``,
                            the SAME per-stack fetch ``hotato pull`` uses), or
                            the local file the operator handed us directly.
  * capture-origin note  -- authenticated from what we actually know: a
                            previously-frozen fixture clip, a fetch from the
                            stack's own API for a named call id, or an
                            operator-asserted local file. Never conflated with
                            ``hotato.receipt``'s signed, machine-verified
                            fresh-recapture tier (a stronger, distinct claim
                            this command never makes).
  * input health + K6    -- ``hotato.trust.trust_report`` (contract mode: the
                            same stricter bar ``contract create`` itself
                            checks, since this whole command is aimed at
                            producing a contract). A suspected channel swap or
                            crosstalk refuses the VERDICT path, never the
                            advisory candidates.
  * candidate discovery  -- ``hotato.scan.scan_recording`` (whole-call
                            candidate scanner; timing facts, never intent).
  * the label itself     -- ``hotato.contract.create_contract`` (which itself
                            calls ``fixture.create_fixture`` ->
                            ``labelrecord.mint_label_record``): a REAL signed
                            human label-record bound to the exact decoded
                            audio, when a signing key is configured. Never
                            fabricated here.

State is persisted to ``.hotato/investigate-state.json`` (mirroring
``loop.py``'s state-file precedent: schema-tagged, atomically written,
run-numbered, with a history log). Additively, the persisted file is written
in the SAME ``kind: "analyze"`` shape ``hotato analyze``/``hotato sweep``
already write, so it IS a valid ``FILE#N`` candidate ref: ``hotato fixture
promote`` and ``hotato contract create --from-candidate`` can read it
directly, with no second ref-resolution path anywhere.
"""

from __future__ import annotations

import json
import os
import re
import shlex
from datetime import datetime, timezone
from typing import Optional, Tuple

from ._advice import quote_path
from ._engine.score import ScoreConfig
from .errors import open_regular as _open_regular

STATE_SCHEMA_ID = "hotato.investigate-state.v1"
DEFAULT_OUT_DIR = "contracts"

# Acceptable prompt-yield talk-over ceiling for an auto-pinned yield contract.
# When `investigate label --expect yield` pins a TALK-OVER catch
# (overlap_while_agent_talking) and the human gave no explicit --max-talk-over,
# a bare yield/hold policy passes on did_yield alone, so a call where the agent
# kept the floor for seconds still goes GREEN -- the opposite of the first-catch
# promise in README / docs/GETTING-STARTED (a pinned failure that stays red until
# the agent is fixed). This ceiling is the prompt-yield talk-over the shipped
# full-duplex scenarios treat as acceptable (fdx-01 clean yield / fdx-02 talk-over,
# 01-hard-interruption, 03-filler-start all pin ~1.0s): a caller-yield that holds
# the floor LONGER than this is the failure being pinned. Applied ONLY when the
# caught overlap EXCEEDS it, so a genuinely prompt yield is never turned red.
# 1.0 -> 0.815 in 1.20.0. This grades a scan candidate's durations.overlap_sec,
# which is a boundary measurement and now reads the trimmed track: the same audio
# reports one hangover less overlap per run boundary inside the window, so the
# bar has to come down with it or it silently stops catching what it caught.
# 0.815 is the measured optimum over the 119 bundled candidates carrying more
# than 0.6s of overlap either side of the change: it preserves the above/below
# classification on 116, against 104 at the old 1.0. It is NOT the raw argmax --
# 0.81 also scores 116, but only because it exactly equals a cluster of 14
# candidates, which puts the bar on a knife edge where a one-frame move
# reclassifies all of them at once. 0.815 sits in the gap between that cluster
# and the next value up, so no candidate sits on the bar at all.
# Kept in lockstep with autopsy.TALK_OVER_CRITICAL_SEC, which the comment there
# names as the same bar.
YIELD_TALK_OVER_CEILING_SEC = 0.815

# The stereo demo call shipped INSIDE the package (installed with the wheel
# under ``hotato/data/demo/failing/audio/``) so ``hotato investigate --demo``
# runs the scorer from a bare ``pip install`` with no recording on disk -- the
# same posture ``hotato simulate --example`` takes with its bundled scenario.
# A scorable missed barge-in; a sibling scenario file names it, so its capture
# origin authenticates honestly as a previously-frozen fixture clip.
DEMO_RECORDING_FILENAME = "fd-01-missed-interruption.example.wav"

__all__ = [
    "STATE_SCHEMA_ID",
    "DEFAULT_OUT_DIR",
    "YIELD_TALK_OVER_CEILING_SEC",
    "DEMO_RECORDING_FILENAME",
    "default_state_path",
    "demo_recording_path",
    "load_state",
    "save_state",
    "run_investigate",
    "run_investigate_transcript",
    "render_text",
    "run_investigate_label",
    "render_label_text",
    "label_result_json",
]


def default_state_path() -> str:
    """``.hotato/investigate-state.json`` under the current directory
    (project-local, git-ignorable), mirroring ``loop.default_state_path``.
    Override with ``--state PATH``."""
    return os.path.join(os.getcwd(), ".hotato", "investigate-state.json")


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load_state(path: str) -> Optional[dict]:
    """Read a prior investigate-state file, or ``None`` if it does not exist.
    A malformed/foreign file raises ``ValueError`` (exit 2), never a silent
    reset -- mirrors ``loop.load_state``."""
    if not os.path.exists(path):
        return None
    try:
        with _open_regular(path, "r", encoding="utf-8") as fh:
            obj = json.load(fh)
    except (OSError, ValueError) as exc:
        raise ValueError(
            f"investigate state {path!r} is not readable JSON ({exc}). Fix "
            "or delete it and re-run hotato check CALL.wav --rank."
        ) from exc
    if not isinstance(obj, dict) or obj.get("schema") != STATE_SCHEMA_ID:
        raise ValueError(
            f"{path!r} is not an investigate-state file for hotato check --rank. Delete it and "
            "re-run."
        )
    run = obj.get("run", 0)
    if isinstance(run, bool) or not isinstance(run, int):
        raise ValueError(
            f"{path!r} has a corrupt 'run' field ({run!r}; expected an "
            "integer). Delete the investigate state and re-run."
        )
    if not isinstance(obj.get("history", []), list):
        raise ValueError(
            f"{path!r} has a corrupt 'history' field (expected a list). "
            "Delete the investigate state and re-run."
        )
    return obj


def save_state(path: str, state: dict) -> None:
    """Atomic write: a temp file in the same directory, then ``os.replace``
    (mirrors ``loop.save_state``): a crash mid-write never leaves a
    truncated state file in place."""
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


# --- capture origin: authenticate what we actually know, nothing more ------

def _sanitize_slug_part(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    s = re.sub(r"-+", "-", s)
    return s or "x"


def _frozen_regression_scenario(path: str) -> Optional[str]:
    """If ``path`` is a fixture example WAV already written by
    ``hotato fixture create``/``promote`` (``DIR/audio/<id>.example.wav``
    with a sibling ``DIR/scenarios/<id>.json``), return that scenario path:
    this recording is a previously-frozen regression clip, not fresh
    evidence. ``None`` otherwise -- never guessed; the sibling file must
    actually exist on disk."""
    ap = os.path.abspath(path)
    parent = os.path.basename(os.path.dirname(ap))
    if parent != "audio":
        return None
    root = os.path.dirname(os.path.dirname(ap))
    stem = os.path.splitext(os.path.basename(ap))[0]
    sid = stem[: -len(".example")] if stem.endswith(".example") else stem
    scenario_path = os.path.join(root, "scenarios", sid + ".json")
    return scenario_path if os.path.isfile(scenario_path) else None


def _capture_origin(path: str, *, stack: Optional[str],
                    call_id: Optional[str], transcript: bool = False) -> dict:
    """Authenticate where this audio came from, honestly. Distinct kinds --
    deliberately NOT the ``runner_attested`` / ``operator_asserted``
    vocabulary :mod:`hotato.receipt` / :mod:`hotato.evidence` use for a
    before/after fresh-recapture PAIR (a stronger, distinct claim this
    single-shot discovery command never makes):

      frozen_regression        a previously-created fixture clip (a sibling
                                scenario file names this exact audio): a
                                pinned regression, not a live call.
      provider_pulled          fetched just now from the STACK's own
                                recording API for this exact call id
                                (``capture.fetch_one``). Stronger than an
                                arbitrary file (the vendor itself served it
                                for a named call id), but this is NOT a
                                signed capture receipt -- never read it as
                                "runner-attested" or "machine-verified".
      operator_asserted_local  you handed hotato a local WAV path directly;
                                nothing here independently verifies it.
      transcript_asserted      you handed hotato a timestamped, speaker-labeled
                                TRANSCRIPT (no audio): the turn timings are
                                text-derived, so acoustic overlap is not
                                represented and is reported null (with a reason).
    """
    if transcript:
        return {
            "kind": "transcript_asserted",
            "path": os.path.basename(path),
            "note": (
                "you supplied a timestamped, speaker-labeled transcript "
                "directly; hotato scored its text-derived turn timings, not "
                "audio, so acoustic overlap (talk-over, premature start) is "
                "not represented on this path and is reported as null with a "
                "reason"
            ),
        }
    frozen = _frozen_regression_scenario(path)
    if frozen is not None:
        return {
            "kind": "frozen_regression",
            "note": (
                "this recording is a clip pinned earlier "
                f"({os.path.basename(frozen)}), not a live call: a pinned "
                "regression, not fresh evidence"
            ),
            "scenario_path": frozen,
        }
    if stack and call_id:
        return {
            "kind": "provider_pulled",
            "stack": stack,
            "call_id": call_id,
            "note": (
                f"fetched directly from {stack}'s own recording API for "
                f"call {call_id!r}. Stronger provenance than an arbitrary "
                "file, but this is NOT a signed capture receipt (see "
                "hotato.receipt): never read it as a machine-verified or "
                "runner-attested recapture."
            ),
        }
    return {
        "kind": "operator_asserted_local",
        "path": os.path.basename(path),
        "note": (
            "you supplied this WAV path directly; hotato has not "
            "independently verified it against any vendor, so its origin "
            "is operator-asserted only"
        ),
    }


# --- config identity: auto-attach the live turn-taking config snapshot -----

def _capture_config_snapshot(
    stack: str, *, agent_id: Optional[str], api_key: Optional[str],
) -> dict:
    """Best-effort: run the read-only ``hotato inspect`` config snapshot for a
    LIVE stack and wrap it in the bundle's ``{stack, config, note}`` shape, so
    ``investigate --stack`` fills ``source/stack_config_snapshot.json`` with a
    real turn-taking baseline instead of the bare placeholder (silent config
    drift is a confirmed cross-provider failure class).

    Never raises and never fabricates: an inspect that cannot run -- an
    unsupported stack, a static-config stack with no call-time file, a missing
    ``--agent-id`` or credential, or a network/parse error -- returns an honest
    ``captured: False`` note naming the real reason, so the bundle records WHY
    the baseline is absent rather than a fabricated snapshot. Non-identifying by
    construction: only the normalized turn-taking config and observations are
    kept, never the assistant/agent id or raw target."""
    from . import inspectcfg as _inspect

    stack_l = (stack or "").strip().lower()

    def _note_only(reason: str) -> dict:
        return {"stack": stack_l or "generic", "config": {},
                "captured": False, "note": reason}

    if stack_l not in _inspect.INSPECT_STACKS:
        return _note_only(
            f"no live config reader for {stack_l!r}; attach the configuration by hand."
        )
    if stack_l in ("livekit", "pipecat"):
        return _note_only(
            f"{stack_l} turn-taking config lives in a local agent file, not a "
            "call pull; use --config <file.py> for static inspection."
        )
    if not agent_id:
        return _note_only(
            "no assistant/agent id given (--agent-id); pass "
            "--agent-id to auto-capture the baseline."
        )
    try:
        if stack_l == "vapi":
            result = _inspect.run_inspect(
                stack="vapi", assistant_id=agent_id, api_key=api_key)
        else:  # retell
            result = _inspect.run_inspect(
                stack="retell", agent_id=agent_id, api_key=api_key)
    except Exception as exc:  # best-effort: never fail investigate on inspect
        return _note_only(
            f"{stack_l} configuration read could not run ({exc}); the "
            "config baseline was not captured."
        )
    prov = result.get("fetched_at_provenance") or {}
    # The provenance method is a request line like "GET .../assistant/<id>", so
    # the assistant/agent id is embedded in its URL. Strip it before the method
    # enters the share-safe bundle -- the endpoint shape is useful provenance,
    # the id is not, and this snapshot is a share-safe surface.
    method = prov.get("method")
    if method and agent_id:
        method = method.replace(agent_id, "<agent-id>")
    return {
        "stack": stack_l,
        "config": result.get("turn_taking", {}),
        "observations": result.get("observations", []),
        "captured": True,
        "inspect_method": method,
        "note": (
            "captured live during the configuration read "
            "(read-only GET); a later config drift can be diffed against this "
            "baseline."
        ),
    }


# --- audio in: reuse capture.py wholesale, never a second fetch path -------

def demo_recording_path() -> str:
    """Absolute path to the stereo demo call bundled INSIDE the package
    (shipped in the wheel under ``hotato/data/demo/failing/audio/``), so
    ``hotato investigate --demo`` scores it from a bare ``pip install`` with no
    recording on disk. Resolved through ``importlib.resources`` (never a
    repo-relative path), mirroring ``hotato.scenario.example_scenario_path``."""
    from importlib import resources  # deferred: import cost at interpreter start

    return str(
        resources.files("hotato").joinpath(
            "data", "demo", "failing", "audio", DEMO_RECORDING_FILENAME)
    )


def _resolve_audio(
    source: Optional[str], *, stack: Optional[str], call_id: Optional[str],
    api_key: Optional[str], account_sid: Optional[str],
    auth_token: Optional[str], model_id: Optional[str],
    agent_id: Optional[str], base_url: Optional[str], allow_mono: bool,
    demo: bool = False,
) -> Tuple[str, dict]:
    """Resolve the local WAV path to investigate, plus its fetch metadata
    (``{"stack", "call_id"}``, empty for a local SOURCE). Reuses
    ``capture.resolve_creds`` / ``capture.fetch_one`` -- the exact per-stack
    fetch ``hotato pull`` loops over -- so a live pull is never a second HTTP
    client or a re-implemented adapter."""
    from . import capture as _capture

    # --demo scores the recording bundled with hotato: no SOURCE, no live
    # pull. Its empty fetch metadata means the capture origin authenticates
    # honestly from the file itself (a previously-frozen fixture clip, since a
    # sibling scenario names it) -- never a fabricated provider pull.
    if demo:
        if source or stack or call_id:
            raise ValueError(
                "--demo investigates the recording bundled with hotato; do "
                "not also pass a SOURCE path or --stack/--call-id"
            )
        return demo_recording_path(), {}

    if source and (stack or call_id):
        raise ValueError(
            "provide either a local SOURCE path or --stack/--call-id, not "
            "both"
        )
    if source:
        if not os.path.isfile(source):
            raise ValueError(f"{source!r}: no such file.")
        return source, {}
    if not (stack and call_id):
        raise ValueError(
            "hotato check --rank needs either a local SOURCE WAV path, or "
            "--stack STACK --call-id ID to pull one from a connected stack"
        )
    stack = stack.strip().lower()
    if stack not in _capture.PULL_STACKS:
        raise ValueError(
            f"{stack!r} has no direct fetch for hotato check --rank; "
            f"connectable stacks: {', '.join(_capture.PULL_STACKS)}. "
            "LiveKit/Pipecat are capture-in-your-infra: run `hotato connect "
            f"--setup {stack}` and pass the resulting WAV as SOURCE instead."
        )
    overrides = _capture._overrides_from(
        api_key=api_key, account_sid=account_sid, auth_token=auth_token,
        model_id=model_id, agent_id=agent_id, base_url=base_url,
    )
    creds = _capture.resolve_creds(stack, overrides)
    path = _capture.fetch_one(stack, call_id, creds, allow_mono=allow_mono)
    return path, {"stack": stack, "call_id": call_id}


# --- investigate: trust (K6) + scan, persisted, with the label commands ----

def run_investigate(
    source: Optional[str] = None,
    *,
    stack: Optional[str] = None,
    call_id: Optional[str] = None,
    api_key: Optional[str] = None,
    account_sid: Optional[str] = None,
    auth_token: Optional[str] = None,
    model_id: Optional[str] = None,
    agent_id: Optional[str] = None,
    base_url: Optional[str] = None,
    allow_mono: bool = False,
    caller_channel: int = 0,
    agent_channel: int = 1,
    min_gap: float = 2.0,
    top: int = 10,
    state_path: Optional[str] = None,
    channel_map_confirmed: bool = False,
    demo: bool = False,
    channel_explicit: bool = False,
    snapshot_refs: bool = False,
) -> Tuple[dict, int]:
    """Investigate one recording end to end: pull/open it, authenticate its
    capture origin, run the K6 trust gate, scan it for candidate moments, and
    persist all of it. Returns ``(result, exit_code)``.

    ``exit_code`` is 0 when the recording is candidate-eligible (scan ran; a
    real yield/hold VERDICT may still be refused -- see
    ``result["verdict_status"]``) and 2 when it is not scorable at all,
    mirroring ``hotato trust``'s own exit-code convention. Raises
    ``ValueError`` (exit 2) for a bad usage combination (both SOURCE and
    --stack/--call-id, neither given, a bad --min-gap, or an out-of-range
    channel flag) before any network call or file read.

    ``demo`` scores the stereo demo call bundled with the package (resolved via
    ``importlib.resources``, so it works from any cwd after a bare install),
    the same scorer on a bundled sample -- a no-recording on-ramp mirroring
    ``hotato simulate --example``. It is mutually exclusive with ``source`` and
    ``stack``/``call_id`` (a clear ``ValueError`` otherwise).
    """
    from . import acoustic as _acoustic
    from . import analyze as _analyze
    from . import scan as _scan
    from . import trust as _trust

    _analyze.validate_scan_args(
        caller_channel=caller_channel, agent_channel=agent_channel,
        min_gap_sec=min_gap,
    )
    state_path = state_path or default_state_path()

    path, fetch_meta = _resolve_audio(
        source, stack=stack, call_id=call_id, api_key=api_key,
        account_sid=account_sid, auth_token=auth_token, model_id=model_id,
        agent_id=agent_id, base_url=base_url, allow_mono=allow_mono,
        demo=demo,
    )
    origin = _capture_origin(
        path, stack=fetch_meta.get("stack"), call_id=fetch_meta.get("call_id"),
    )

    # A pulled call takes the side the fetch knows, else says it was assumed.
    mapping = None
    pulled_stack = fetch_meta.get("stack")
    if pulled_stack:
        from . import capture as _capture
        from .channels import mapping_block, platform_why

        explicit = channel_explicit or (caller_channel, agent_channel) != (0, 1)
        known = _capture._known_caller(path)
        caller_channel, agent_channel = _capture._channel_pair(
            pulled_stack, caller_channel if explicit else None,
            agent_channel if explicit else None, known=known)
        source_kind = None if explicit else (
            "assumed" if known is None else "platform")
        if _capture._wav_channels(path) == 1:
            # One channel has no sides to name: say so, as autopsy does.
            mapping = mapping_block(None, None, False)
        else:
            mapping = mapping_block(
                caller_channel, agent_channel, explicit, None,
                platform_why(source_kind, caller_channel, pulled_stack)
                if source_kind else None, source_kind)

    # Config identity auto-attach: only for a LIVE stack pull (never a bare
    # local WAV), best-effort and fail-closed. Carried in this state file so
    # `investigate label` writes it into the contract bundle's
    # source/stack_config_snapshot.json instead of the bare placeholder.
    config_snapshot = None
    if fetch_meta.get("stack"):
        config_snapshot = _capture_config_snapshot(
            fetch_meta["stack"], agent_id=agent_id, api_key=api_key)

    cfg = ScoreConfig()
    # K6, contract mode: the SAME stricter crosstalk/leakage bar
    # `contract create` itself checks, since this discovery is aimed at
    # producing a contract -- a false-confident pass here would ship as a
    # false-confident pass there too.
    shared: dict = {}  # trust's one frame pass, reused by the scan below
    trust_rep = _trust.trust_report(
        path, caller_channel=caller_channel, agent_channel=agent_channel,
        cfg=cfg, mode=_trust.VERDICT_MODE_CONTRACT,
        channel_map_confirmed=channel_map_confirmed, frames_out=shared,
    )

    # Acoustic health: per-channel signal measures (SNR estimate, percent
    # silence, energy-burst rate, clipping, duration) over the SAME decoded
    # audio and reference VAD gate the trust/scan steps read. Audio path only
    # (the transcript path has no audio to measure and carries no such block);
    # signal quality only, never intelligibility or intent -- see
    # acoustic.ACOUSTIC_NOTE, carried inside the block itself.
    acoustic = _acoustic.acoustic_report(
        path, caller_channel=caller_channel, agent_channel=agent_channel,
        cfg=cfg, _shared=shared,
    )

    candidates: list = []
    scan_note = _scan.SCAN_NOTE
    signal: dict = {}
    if trust_rep.get("scorable"):
        # Only scan a candidate-eligible input: scan_recording itself raises
        # a hard ValueError on a mono/undersized file, which trust's own
        # not-scorable report (with the honest reason + next step) already
        # covers more gracefully -- so a not-scorable input never reaches it.
        scan_result = _scan.scan_recording(
            path, caller_channel=caller_channel, agent_channel=agent_channel,
            cfg=cfg, min_gap_sec=min_gap, frames=shared.get("frames"),
            health=trust_rep,
        )
        signal = {k: scan_result[k] for k in
                  ("signal_check", "short_overlaps", "short_stops", "pause_starts",
                   "keypad_tones") if k in scan_result}
        candidates = scan_result["candidates"]
        scan_note = scan_result["note"]

    source_name = os.path.basename(path)
    folder_path = os.path.dirname(os.path.abspath(path))
    for c in candidates:
        # scan_recording's per-candidate dicts carry no "source" (a
        # single-file scan names it once, at the top level); add it here so
        # this state file's candidates match the SAME shape
        # fixture.parse_candidate_ref / _resolve_source_audio already read
        # (analyze.py's aggregation does the identical thing across many
        # files) -- one candidate-ref resolver, never a second one.
        c["source"] = source_name

    # K6: verdict_eligible is a NARROWER gate than candidate_eligible (scan
    # already ran above regardless): a suspected swap or crosstalk/leakage at
    # the contract-mode bar refuses a real yield/hold VERDICT, never the
    # advisory timing candidates.
    verdict_status = {
        "eligible": bool(trust_rep.get("verdict_eligible")),
        "reason": trust_rep.get("verdict_ineligible_reason"),
        "mode": trust_rep.get("verdict_mode"),
    }

    if not verdict_status["eligible"]:
        scan_note = "Advisory timing only; the channel verdict was refused."
        for c in candidates:
            _trust.mark_verdict_refused(c, trust_rep)
            c["eligible_actions"] = {}

    from .contract import _sha256_file

    prior = load_state(state_path)
    run_no = (prior.get("run", 0) if prior else 0) + 1
    history = list(prior.get("history") or []) if prior else []
    updated_at = _now()

    state = {
        "schema": STATE_SCHEMA_ID,
        "tool": "hotato",
        # Additive: makes this state file ITSELF a valid FILE#N candidate
        # ref for `hotato fixture promote` / `hotato contract create
        # --from-candidate` (both read exactly this shape) -- never a
        # second ref-resolution path.
        "kind": "analyze",
        "schema_version": "1",
        "run": run_no,
        "created_at": (prior or {}).get("created_at") or updated_at,
        "updated_at": updated_at,
        "source_path": os.path.abspath(path),
        "source_sha256": _sha256_file(path),
        "folder": os.path.basename(folder_path) or folder_path,
        "folder_path": folder_path,
        "note": scan_note,
        "capture_origin": origin,
        "stack_config_snapshot": config_snapshot,
        "trust": trust_rep,
        "acoustic": acoustic,
        "verdict_status": verdict_status,
        "config": {
            "caller_channel": caller_channel, "agent_channel": agent_channel,
            "min_gap_sec": min_gap,
        },
        "total_candidates": len(candidates),
        "candidates": candidates,
        "history": history,
    }
    state["history"].append({
        "run": run_no,
        "at": updated_at,
        "source": source_name,
        "capture_origin": origin["kind"],
        "candidate_eligible": bool(trust_rep.get("scorable")),
        "verdict_eligible": verdict_status["eligible"],
        "total_candidates": len(candidates),
    })
    save_state(state_path, state)

    top_n = len(candidates) if top <= 0 else min(top, len(candidates))
    shown = candidates[:top_n]
    ref_path = state_path
    if snapshot_refs and shown:
        # The history file is mutable. A command copied before the next
        # check must still select the same recording, mapping and rank.
        import hashlib

        snapshot = {key: state[key] for key in (
            "tool", "kind", "schema_version", "folder_path", "source_sha256",
            "config", "verdict_status", "candidates")}
        snapshot["trust"] = {"channel_map_confirmed": trust_rep.get("channel_map_confirmed")}
        digest = hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()
        ref_path = os.path.join(os.path.dirname(state_path), f"candidates-{digest[:12]}.json")
        save_state(ref_path, snapshot)
    next_cmds = [
        _next_entry(i, f"{ref_path}#{i}", shown[i - 1],
                    two_channel=True,
                    verdict_eligible=bool(verdict_status["eligible"] and shown[
                        i - 1].get("verdict_eligible", True)))
        for i in range(1, top_n + 1)
    ]

    exit_code = 0 if trust_rep.get("scorable") else 2
    result = {
        "tool": "hotato",
        "kind": "investigate",
        "schema_version": "1",
        "state_path": state_path,
        "run": run_no,
        "source": source_name,
        "capture_origin": origin,
        "stack_config_snapshot": config_snapshot,
        "trust": {
            "recommendation": trust_rep.get("recommendation"),
            "scorable": trust_rep.get("scorable"),
            "not_scorable_reason": trust_rep.get("not_scorable_reason"),
            "warnings": trust_rep.get("warnings"),
        },
        "acoustic": acoustic,
        **signal,
        "verdict_status": verdict_status,
        "note": _scan.visible_note(scan_note, shown),
        "total_candidates": len(candidates),
        "shown": len(shown),
        "candidates": shown,
        "next": next_cmds,
        "exit_code": exit_code,
    }
    if mapping:
        result["channel_mapping"] = mapping
    return result, exit_code


def run_investigate_transcript(
    path: str,
    *,
    caller_role: Optional[str] = None,
    agent_role: Optional[str] = None,
    min_gap: Optional[float] = None,
    top: Optional[int] = None,
    state_path: Optional[str] = None,
) -> Tuple[dict, int]:
    """Investigate a timestamped, speaker-labeled TRANSCRIPT (no audio): score
    it through hotato's EXISTING turn-taking scorer so a text/chat agent is
    scorable, and persist the SAME investigate-state shape a WAV investigation
    writes -- so ``hotato investigate label`` and the ``FILE#N`` candidate ref
    are unchanged.

    Mirrors :func:`run_investigate`'s state/serialization, minus the audio
    resolve/trust path (there is no audio to health-check). The HONESTY GATE is
    mandatory: a sequential transcript cannot represent acoustic overlap, so
    ``talk_over_sec`` and ``premature_start_sec`` are reported null with a
    reason; ``did_yield`` / ``seconds_to_yield`` / ``response_gap_sec`` /
    ``caller_onset_sec`` are honestly derived from the turn timings. The
    overlap/crosstalk candidate kinds are suppressed (not derivable from a
    sequential transcript).

    Returns ``(result, exit_code)``: 0 when the transcript scored, 2 (via a
    ``ValueError`` the CLI maps) for bad input (a missing file, a bad --min-gap,
    an unmapped role, or a non-numeric/degenerate turn span)."""
    from . import core as _core
    from . import diarize as _diarize
    from . import scan as _scan
    from . import transcript_input as _tx

    min_gap = _scan.DEFAULT_MIN_GAP_SEC if min_gap is None else min_gap
    top = 10 if top is None else top
    if min_gap <= 0:
        raise ValueError(f"--min-gap must be > 0 seconds; got {min_gap}.")
    state_path = state_path or default_state_path()

    if not os.path.isfile(path):
        raise ValueError(f"{path!r}: no such file.")

    # No audio resolve, no trust/K6 (there is no audio channel to health-check);
    # the reference config, the same the audio path scores under.
    cfg = ScoreConfig()
    sample_rate = 16000
    hop_samples = _diarize._hop_samples(sample_rate, cfg)
    hop_sec = hop_samples / sample_rate

    segments = _tx.load_transcript_segments(path)
    timelines = _tx.transcript_to_timelines(
        segments, hop_sec, cfg,
        caller_role=caller_role, agent_role=agent_role,
    )
    caller_tl = timelines[_diarize.SPEAKER_A]
    agent_tl = timelines[_diarize.SPEAKER_B]
    n_frames = len(caller_tl)
    duration_sec = round(n_frames * hop_sec, 3)

    source_name = os.path.basename(path)

    # Score through the UNCHANGED engine, then apply the mandatory honesty gate.
    score = _tx.score_transcript_timelines(timelines, sample_rate=sample_rate, cfg=cfg)
    event = _core._event_from_result(
        event_id=_sanitize_slug_part(os.path.splitext(source_name)[0]),
        result=score,
        expected={},
        stack=None,
        title=source_name,
        onset_provided=False,
    )
    _tx.apply_transcript_honesty_gate(event)

    # Candidate walk over the two timelines, with the overlap/crosstalk kinds
    # suppressed (not derivable from a sequential transcript).
    scan_result = _scan.scan_tracks(
        caller_tl, agent_tl, hop_sec,
        sample_rate=sample_rate, duration_sec=duration_sec,
        source=source_name, cfg=cfg,
        min_gap_sec=min_gap, overlap_derivable=False,
    )
    candidates = scan_result["candidates"]
    scan_note = scan_result["note"]
    for c in candidates:
        # Same per-candidate "source" the WAV path stamps, so this state file's
        # candidates resolve through the identical FILE#N ref resolver.
        c["source"] = source_name

    origin = _capture_origin(path, stack=None, call_id=None, transcript=True)

    # On the transcript path the timing signals are text-derived, so there is no
    # acoustic channel-swap / crosstalk risk to gate the verdict on: the scored
    # event is verdict-eligible (the honesty gate has already nulled the two
    # overlap signals it cannot honestly derive).
    verdict_status = {
        "eligible": True,
        "reason": None,
        "mode": "transcript",
    }

    prior = load_state(state_path)
    run_no = (prior.get("run", 0) if prior else 0) + 1
    history = list(prior.get("history") or []) if prior else []
    updated_at = _now()
    folder_path = os.path.dirname(os.path.abspath(path))

    state = {
        "schema": STATE_SCHEMA_ID,
        "tool": "hotato",
        # Additive: makes this state file ITSELF a valid FILE#N candidate ref
        # (kind "analyze" with a candidates list), exactly like the WAV path.
        "kind": "analyze",
        "schema_version": "1",
        "run": run_no,
        "created_at": (prior or {}).get("created_at") or updated_at,
        "updated_at": updated_at,
        "source_path": os.path.abspath(path),
        "folder": os.path.basename(folder_path) or folder_path,
        "folder_path": folder_path,
        "note": scan_note,
        "capture_origin": origin,
        "stack_config_snapshot": None,
        "trust": None,
        "verdict_status": verdict_status,
        "event": event,
        "config": {
            "input_kind": "transcript",
            "min_gap_sec": min_gap,
            "hop_sec": hop_sec,
            "sample_rate": sample_rate,
        },
        "total_candidates": len(candidates),
        "candidates": candidates,
        "history": history,
    }
    state["history"].append({
        "run": run_no,
        "at": updated_at,
        "source": source_name,
        "capture_origin": origin["kind"],
        "candidate_eligible": True,
        "verdict_eligible": verdict_status["eligible"],
        "total_candidates": len(candidates),
    })
    save_state(state_path, state)

    top_n = len(candidates) if top <= 0 else min(top, len(candidates))
    shown = candidates[:top_n]
    next_cmds = [
        _next_entry(i, f"{state_path}#{i}", shown[i - 1],
                    two_channel=False, verdict_eligible=False)
        for i in range(1, top_n + 1)
    ]

    exit_code = 0
    result = {
        "tool": "hotato",
        "kind": "investigate",
        "schema_version": "1",
        "state_path": state_path,
        "run": run_no,
        "source": source_name,
        "capture_origin": origin,
        "stack_config_snapshot": None,
        "trust": {
            "recommendation": (
                "transcript input: text-derived turn timings (no audio "
                "channel-health check applies)"
            ),
            "scorable": True,
            "not_scorable_reason": None,
            "warnings": [],
        },
        "verdict_status": verdict_status,
        "note": scan_note,
        "event": event,
        "total_candidates": len(candidates),
        "shown": len(shown),
        "candidates": shown,
        "next": next_cmds,
        "exit_code": exit_code,
    }
    return result, exit_code


def _render_capture_origin_lines(origin: dict) -> list:
    """The SAME honest three-way capture-origin classification (K6's
    provenance, not a mutation/recapture claim -- see the module docstring)
    rendered identically wherever a result carries a ``capture_origin`` block:
    ``hotato investigate``'s own report and ``hotato investigate label``'s
    terminal summary both call this, so the two can never describe the same
    origin differently."""
    lines = []
    if origin["kind"] == "provider_pulled":
        lines.append(
            f"  capture origin: pulled from {origin['stack']} call "
            f"{origin['call_id']!r}"
        )
    elif origin["kind"] == "frozen_regression":
        lines.append(
            f"  capture origin: frozen regression clip "
            f"({origin['scenario_path']})"
        )
    elif origin["kind"] == "transcript_asserted":
        lines.append(f"  capture origin: operator-asserted transcript "
                     f"({origin['path']})")
    else:
        lines.append(f"  capture origin: operator-asserted local file "
                     f"({origin['path']})")
    lines.append(f"    {origin['note']}")
    return lines


def _investigate_input_ref(result: dict) -> str:
    """The re-runnable ``hotato investigate`` input for this result: the
    ``--stack``/``--call-id`` pair for a live pull, else the local source
    name. Used only to point the reader at ``--all`` for the full list."""
    origin = result.get("capture_origin") or {}
    if origin.get("kind") == "provider_pulled":
        return (f"--stack {origin['stack']} "
                f"--call-id {shlex.quote(str(origin['call_id']))}")
    path = quote_path(origin.get("path") or result["source"])
    return f"--transcript {path}" if origin.get("kind") == "transcript_asserted" else path


def _candidate_line(cand: dict, rank: int) -> str:
    from . import scan as _scan
    return (f"    [{rank}] t={cand['t_sec']}s {cand['kind']}  "
            f"{_scan.candidate_detail(cand)}")


def _capture_and_health_lines(result: dict) -> list:
    """The provenance caveats for one investigate result: the authenticated
    capture origin, the config baseline, and the input-health recommendation
    plus any warnings. Rendered together so the same result never describes its
    provenance two ways."""
    lines = list(_render_capture_origin_lines(result["capture_origin"]))
    snap = result.get("stack_config_snapshot")
    if isinstance(snap, dict):
        if snap.get("captured"):
            lines.append("  config baseline: captured live "
                         "(source/stack_config_snapshot.json in the contract)")
        else:
            lines.append(f"  config baseline: not captured ({snap.get('note')})")
    t = result["trust"]
    lines.append(f"  input health: {t['recommendation']}")
    for w in t.get("warnings") or []:
        lines.append(f"    warning: {w}")
    # Acoustic health rides just under the input-health line it extends.
    # Audio path only: a transcript result carries no acoustic block (there
    # is no audio to measure), so nothing renders there.
    acoustic = result.get("acoustic")
    if acoustic:
        from . import acoustic as _acoustic
        lines.append("  acoustic health (signal measures, not speech "
                     "content):")
        for ch in acoustic.get("channels") or []:
            lines.append(f"    {_acoustic.channel_summary_line(ch)}")
    return lines


def _verdict_lines(vs: dict) -> list:
    from . import trust

    if vs["eligible"]:
        return ["  verdict path: eligible (a labeled event here can carry a "
                "yield/hold verdict)"]
    refusal = f"  verdict path: REFUSED ({vs['mode']} mode): {vs['reason']}"
    if vs["reason"] == trust.LEAKAGE_REASON:
        return [refusal]
    return [
        refusal,
        "    the candidates shown are still timing facts, never a "
        "verdict; fix crosstalk or rerun check --rank with "
        "--confirm-channels after verifying the mapping",
    ]


def _next_entry(rank: int, ref: str, cand: dict, *, two_channel: bool,
                verdict_eligible: bool) -> dict:
    """One ``next`` row. The pin command exists only for a moment the one rule
    (:mod:`hotato.incident_actions`) allows; any other row says why not."""
    from . import incident_actions as _rule

    inc = _rule.normalize(cand, two_channel=two_channel and cand.get("two_channel", True),
                          verdict_eligible=verdict_eligible and cand.get("verdict_eligible", True))
    entry = {"rank": rank, "ref": ref,
             "eligible_actions": _rule.eligible_actions_json(inc)}
    if _rule.eligible_actions(inc):
        entry["command"] = _rule.command_for(inc, "pin", ref=ref,
                                             expect="yield")
    else:
        entry["command"] = None
        # Transcript gaps have no audio, not a mono recording.
        entry["not_pinnable"] = _rule.not_pinnable_line(
            inc if two_channel else _rule.normalize(cand, verdict_eligible=False))
    return entry


def _story_lead_index(nexts: list, cands: list) -> int:
    """Index into ``nexts`` of the most story-worthy candidate to headline.

    Candidates are salience-sorted, but salience is not comparable across kinds
    (seconds of acoustic overlap vs seconds of dead air), so a passive
    end-of-call trailing silence can out-rank a real missed barge-in. Headline
    by the canonical kind severity (:data:`hotato.scan.KINDS` order, most severe
    first), tie-broken by the existing salience rank. Deterministic; never
    reorders ``nexts`` itself."""
    from . import scan as _scan

    tier = {k: i for i, k in enumerate(_scan.KINDS)}
    unknown = len(tier)

    def key(pair):
        i, nx = pair
        kind = (cands[nx["rank"] - 1] or {}).get("kind", "")
        return (tier.get(kind, unknown), i)

    return min(enumerate(nexts), key=key)[0]


def render_text(result: dict, *, show_all: bool = False, source_ref=None, flags=()) -> str:
    from . import scan as _scan

    t = result["trust"]
    lines = [f"hotato check --rank [run {result['run']}]: {result['source']}"]
    if result.get("channel_mapping"):
        from .channels import mapping_line

        lines.append(f"  {mapping_line(result['channel_mapping'])}")

    # No catch to lead with (not scorable): keep the caveat-first report
    # -- capture origin, input health, the reason, and the fix.
    if not t["scorable"]:
        lines.extend(_capture_and_health_lines(result))
        lines.append(f"  NOT SCORABLE: {t['not_scorable_reason']}")
        lines.append("  no candidates scanned; fix the input and re-run.")
        lines.append(f"  state remembered at: {result['state_path']}")
        return "\n".join(lines)

    lines.extend(f"  {line}" for line in _scan.signal_lines(result))
    nexts = result["next"]
    cands = result["candidates"]
    vs = result["verdict_status"]

    if not nexts:
        lines.extend(_capture_and_health_lines(result))
        lines.extend(_verdict_lines(vs))
        lines.append(
            "  no candidate moments found in this recording."
            if (result.get("signal_check") or {}).get("judged", True) else
            "  no candidate moments found, but this call was not judged: do "
            "not read it as clean.")
        lines.append(f"  state remembered at: {result['state_path']}")
        return "\n".join(lines)

    # Lead with the most STORY-WORTHY catch, not merely the longest by raw
    # salience: overlap and gap salience are on different scales (seconds of
    # overlap vs seconds of dead air), so a passive end-of-call trailing
    # silence can otherwise out-rank a real missed barge-in and headline a
    # non-story. Headline by the canonical kind severity (scan.KINDS order),
    # tie-broken by the existing salience rank, so the agent talking over or
    # stepping on the caller leads over a trailing gap. The full candidate
    # list and every FILE#N ref keep their salience order, unchanged.
    lead_i = _story_lead_index(nexts, cands)
    top = nexts[lead_i]
    rest = [n for j, n in enumerate(nexts) if j != lead_i]
    top_cand = cands[top["rank"] - 1]
    rule = "  " + "-" * 64
    lines.append("  most likely failure (top-ranked candidate):")
    lines.append(rule)
    lines.append(_candidate_line(top_cand, top["rank"]))
    lines.append(f"    {_scan.candidate_plain_english(top_cand)}")
    lines.append(rule)
    if top.get("command"):
        lines.append("  turn it into a CI contract (use --expect hold instead "
                     "if the agent was right to keep talking):")
        lines.append(f"    {top['command']}")
    else:
        lines.append(f"  {top['not_pinnable']}")
        pin_rows = [n for n in nexts if n.get("command")]
        if pin_rows:
            lines.append("  a barge-in or talk-over row can be pinned: "
                         f"{pin_rows[0]['command']}")

    # The provenance/health caveats, now BELOW the hit.
    lines.append("")
    lines.extend(_capture_and_health_lines(result))
    lines.extend(_verdict_lines(vs))

    if show_all and len(nexts) > 1:
        lines.append(f"  all {len(nexts)} candidate moment(s):")
        for n in rest:
            lines.append(_candidate_line(cands[n["rank"] - 1], n["rank"]))
            lines.append("        " + (f"label: {n['command']}"
                                       if n.get("command")
                                       else n["not_pinnable"]))
    elif len(nexts) > 1:
        more = len(nexts) - 1
        options = shlex.join(["--rank", "--all", *flags])
        lines.append(
            f"  {more} more candidate(s). See all: hotato check "
            f"{source_ref or _investigate_input_ref(result)} {options}"
        )
    lines.append(f"  state remembered at: {result['state_path']}")
    return "\n".join(lines)


# --- investigate label: the human's decision -> a real signed contract -----

def _auto_contract_id(cand: dict, expect: str) -> str:
    """A readable default contract id when ``--id`` is not given: the
    source's stem, the onset second, and the label -- never a bare counter,
    so it stays informative even skimmed out of context."""
    source = os.path.splitext(os.path.basename(str(cand.get("source") or "call")))[0]
    t = cand.get("t_sec")
    t_slug = f"{int(round(float(t)))}s" if isinstance(t, (int, float)) else "x"
    return _sanitize_slug_part(f"{source}-{t_slug}-{expect}")


def run_investigate_label(
    ref: str,
    *,
    expect: str,
    contract_id: Optional[str] = None,
    out_dir: str = DEFAULT_OUT_DIR,
    folder: Optional[str] = None,
    stack: Optional[str] = None,
    rationale: Optional[str] = None,
    max_talk_over_sec: Optional[float] = None,
    max_time_to_yield_sec: Optional[float] = None,
    pre_sec: float = 2.0,
    post_sec: float = 6.0,
    no_clip: bool = False,
    force: bool = False,
    caller_channel: int = 0,
    agent_channel: int = 1,
    include_identifiers: bool = False,
    confirm_channels: bool = False,
    reviewer: Optional[str] = None,
) -> dict:
    """The human's yield/hold decision for one ``hotato investigate``
    candidate. This IS the label step: ``expect`` goes straight to
    :func:`hotato.contract.create_contract` (``from_candidate=ref``), which
    -- via :func:`hotato.fixture.create_fixture` ->
    :func:`hotato.labelrecord.mint_label_record` -- mints a REAL signed
    label-record bound to the exact decoded audio, when a signing key is
    configured. Nothing here fabricates a label or a verdict; a human ran
    this command and chose ``--expect``.

    ``reviewer`` names that human (falling back to the env default --
    ``HOTATO_REVIEWER``, else ``"unsigned"``; never the OS login -- when omitted); it is bound
    into the minted label-record AND the produced contract's
    ``identity.reviewer`` (see :func:`hotato.contract.create_contract`).
    Absent any signing key, minting never crashes and never fabricates a
    human attestation: the label-record stays ``None`` and the contract
    honestly floors its ``label_authority`` at ``"asserted"`` -- the SAME
    tier :func:`hotato.manifest.build_manifest` derives from an explicit,
    unsigned expectation.

    Building a CONTRACT (not a bare fixture) is deliberate: a contract
    carries the K6 trust block, the CI policy, and the exact
    ``hotato contract verify`` command -- the CI-ready artifact
    ``hotato investigate`` exists to produce. Raises ``ValueError`` (exit 2)
    for a bad ``ref``, a bad ``--expect``, or a candidate that turns out not
    scorable -- identical to ``contract create``'s own refusal, since this
    wraps it.
    """
    if str(expect).strip().lower() not in ("yield", "hold"):
        raise ValueError(f"--expect must be 'yield' or 'hold', got {expect!r}")

    from . import contract as _contract
    from . import fixture as _fixture

    path, call, number = _fixture.parse_candidate_ref(ref)
    doc = _fixture._load_result(path, allow_scan=True)
    cand = _fixture._resolve_candidate(doc, path=path, call=call, number=number)
    _fixture.gate_candidate(doc, cand, path=path, call=call, expect=expect)

    # Auto-pin the talk-over so a headlined talk-over catch becomes a RED gate.
    # A bare --expect yield policy passes on did_yield alone, so pinning a call
    # where investigate just reported "the agent kept talking over them for
    # N.NNs" would go GREEN -- contradicting the README / GETTING-STARTED
    # first-catch promise (a pinned failure that stays red until the agent is
    # fixed). When the caught candidate is a talk-over (overlap_while_agent_talking)
    # whose overlap EXCEEDS the acceptable prompt-yield ceiling and the human gave
    # no explicit --max-talk-over, derive the pass bound from the caught overlap:
    # pin the ceiling as max_talk_over_sec so the caught magnitude is red now and a
    # talk-over regression stays red. An explicit --max-talk-over always wins; a
    # prompt yield (overlap within the ceiling) is never turned red; a --expect
    # hold label is untouched (its policy carries no talk-over bound).
    auto_talk_over_bound = None
    if (
        max_talk_over_sec is None
        and str(expect).strip().lower() == "yield"
        and cand.get("kind") == "overlap_while_agent_talking"
    ):
        observed_overlap = (cand.get("durations") or {}).get("overlap_sec")
        if (
            isinstance(observed_overlap, (int, float))
            and observed_overlap > YIELD_TALK_OVER_CEILING_SEC
        ):
            max_talk_over_sec = YIELD_TALK_OVER_CEILING_SEC
            auto_talk_over_bound = {
                "max_talk_over_sec": YIELD_TALK_OVER_CEILING_SEC,
                "observed_overlap_sec": round(float(observed_overlap), 3),
            }

    auto_id = contract_id is None
    cid = contract_id or _auto_contract_id(cand, expect)

    # Config identity auto-attach: when this ref resolves to an investigate-state
    # file that captured a live turn-taking config snapshot, thread it into the
    # bundle's source/stack_config_snapshot.json (a plain analyze/sweep FILE#N
    # ref carries none, so this stays None and the placeholder is written).
    config_snapshot = doc.get("stack_config_snapshot") if isinstance(doc, dict) else None

    result = _contract.create_contract(
        from_candidate=ref,
        config_snapshot=config_snapshot,
        # `investigate label` is a deliberate human-review act that already
        # requires an explicit --reviewer, so that reviewer IS the human
        # attestation (R-09); the tty/--i-attest gate applies to the plain
        # `fixture create`/`contract create` scripted path, not this one.
        human_review_attested=True,
        contract_id=cid,
        expect=expect,
        out_dir=out_dir,
        folder=folder,
        stack=stack,
        max_talk_over_sec=max_talk_over_sec,
        max_time_to_yield_sec=max_time_to_yield_sec,
        rationale=rationale,
        pre_sec=pre_sec,
        post_sec=post_sec,
        no_clip=no_clip,
        force=force,
        caller_channel=caller_channel,
        agent_channel=agent_channel,
        include_identifiers=include_identifiers,
        confirm_channels=confirm_channels,
        reviewer_principal=reviewer,
    )
    result["candidate_ref"] = ref
    result["auto_id"] = auto_id
    # Transparency: record the auto-derived talk-over bound (None unless a
    # talk-over catch was pinned red without an explicit --max-talk-over), so the
    # rendered output and the JSON both state that hotato, not the human, set it.
    result["auto_talk_over_bound"] = auto_talk_over_bound
    # Additive, honest classification: the SAME capture-origin block
    # `hotato investigate` reported for this exact recording, when the
    # candidate ref resolves to an investigate-state file (a plain analyze/
    # sweep FILE#N ref carries no such field, and this stays None -- never
    # guessed).
    result["capture_origin"] = doc.get("capture_origin")
    result["stack_config_snapshot"] = config_snapshot
    return result


def _pr_create_command(result: dict) -> str:
    """The ONE next step for a CI-ready contract: the ``hotato prove`` gate
    over the directory this bundle was written into, the same command the
    GitHub Action runs on every pull request."""
    import os
    return "hotato prove --contracts " + quote_path(
        os.path.dirname(result["dir"].rstrip("/")) or ".")


def _next_ladder(result: dict) -> list:
    """The one next step from a just-created contract: the ``hotato prove``
    command that gates CI on this exact bundle.
    The analog of the demo golden path's own next-steps ladder
    (``start._next_commands_text``), bound to THIS contract's real bundle
    directory.

    Shown only when the contract is CI-ready (scorable and verdict-eligible): a
    not-scorable or verdict-withheld contract keeps only
    ``render_create_text``'s fix-the-input guidance, so we never point a dev at
    a CI gate that ``contract verify`` would refuse.
    """
    c = result.get("contract") or {}
    m = c.get("measurement") or {}
    if not m.get("scorable") or not m.get("verdict_eligible", True):
        return []
    return [
        "This bundle contains call audio. Commit it only if approved for this repo.",
        "Re-check it in CI:",
        f"  {_pr_create_command(result)}",
    ]


def render_label_text(result: dict) -> str:
    from . import contract as _contract

    lines = [f"hotato pin --promote: {result['candidate_ref']}"]
    if result.get("auto_id"):
        lines.append("  (id auto-generated from the candidate; pass --id to "
                     "name it yourself)")
    origin = result.get("capture_origin")
    if origin:
        lines.extend(_render_capture_origin_lines(origin))
    lines.append(_contract.render_create_text(result))
    bound = result.get("auto_talk_over_bound")
    if bound:
        lines.append(
            "  talk-over bound: pinned max_talk_over_sec="
            f"{bound['max_talk_over_sec']}s (the caught yield held the floor for "
            f"{bound['observed_overlap_sec']}s); this gate stays red until the "
            "agent yields within the bound. Pass --max-talk-over to set your own."
        )
    ladder = _next_ladder(result)
    if ladder:
        lines.append("")
        lines.extend(ladder)
    return "\n".join(lines)


def label_result_json(result: dict) -> dict:
    from . import contract as _contract

    out = _contract.create_result_json(result)
    out["kind"] = "investigate-label"
    out["candidate_ref"] = result["candidate_ref"]
    out["auto_id"] = result["auto_id"]
    out["auto_talk_over_bound"] = result.get("auto_talk_over_bound")
    out["capture_origin"] = result.get("capture_origin")
    if _next_ladder(result):
        # structured, not the rendered indentation: the ONE next step, the
        # prove command that gates CI on this bundle
        out["next_commands"] = [_pr_create_command(result)]
    return out
