"""Real per-stack capture: turn a call you actually ran into a scored verdict.

This is the *out-of-box aha*. Instead of scoring synthetic fixtures, point Hotato
at one of YOUR OWN recordings and get the same three timing signals and the same
honest fix. One command per stack:

    hotato capture --stack vapi   --call-id <id>          # + VAPI_API_KEY
    hotato capture --stack retell --call-id <id>          # + RETELL_API_KEY
    hotato capture --stack twilio --recording-sid RE...   # + TWILIO_ACCOUNT_SID/TOKEN
    hotato capture --stack livekit --caller a.wav --agent b.wav
    hotato check captured.wav

    hotato connect --setup <stack>          # scaffold the exact recording config
    hotato capture --stack <stack> --demo # prove the loop, fully offline, no deps

Design rules honoured here:
  * The core scorer stays stdlib-only. Vapi, Retell and Twilio capture use nothing
    but ``urllib`` + your API key -> near-zero friction. LiveKit and Pipecat live
    capture run inside YOUR infra; ``setup`` scaffolds them and ``capture`` scores
    the file they produce. Every stack SDK is imported lazily, never at module load.
  * Every stack has a ``--demo`` that copies a bundled two-channel reference and
    runs it straight through the scorer, so the capture -> score loop works
    end-to-end OFFLINE with zero third-party deps and zero network.
  * Honesty is unchanged: energy is not intent; no accuracy percentage; no claim
    that any adapter was tested against a live stack in this build -- the live
    paths use the documented APIs and are marked for live verification on your side.

The scoring itself is delegated unchanged to ``hotato.core.run_single`` (the
vendored MIT engine). This module adds only capture plumbing.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import sys
import tempfile
from typing import Callable, Optional, Tuple

from . import errors as _errors
from ._advice import quote_path
from ._engine.audio import write_wav  # noqa: F401  (used by the pipecat scaffold)
from .core import process_exit_code, run_single
from .errors import wav_read as _wav_read

# Provider metadata and action responses are small JSON documents.  Recording
# downloads are deliberately given a much larger ceiling, but still cannot ask
# the process to allocate without bound.
_HTTP_JSON_RESPONSE_MAX_BYTES = 8 * 1024 * 1024
_HTTP_RECORDING_RESPONSE_MAX_BYTES = 512 * 1024 * 1024
_HTTP_ERROR_DETAIL_MAX_BYTES = 4 * 1024

__all__ = [
    "STACKS",
    "SETUP_STACKS",
    "MONO_STACKS",
    "CAPTURE_STACKS",
    "DUAL_PULL_STACKS",
    "PULL_STACKS",
    "CONNECT_STACKS",
    "LIST_STACKS",
    "STACK_CHANNELS",
    "CONNECT_SPECS",
    "score",
    "score_two_channel",
    "report",
    "demo",
    "capture",
    "capture_vapi",
    "capture_twilio",
    "capture_retell",
    "capture_bland",
    "capture_elevenlabs",
    "capture_synthflow",
    "capture_millis",
    "capture_cartesia",
    "capture_telnyx",
    "fetch_one",
    "list_calls",
    "pull",
    "resolve_stack",
    "resolve_creds",
    "auth_check",
    "setup_text",
    "run_capture",
    "run_setup",
    "run_connect",
    "run_pull",
    "run_sweep",
]

# The original five capture/setup stacks (unchanged: existing tests + `setup`
# scaffolds are keyed on exactly this tuple).
STACKS = ("vapi", "twilio", "livekit", "pipecat", "retell")

# Stacks treated as mono/mixed (no trusted per-party channel separation), so
# every one is scored ONLY behind an explicit --allow-mono / HOTATO_ALLOW_MONO=1
# opt-in, labelled indicative only. NOTE the two provenance tiers, kept honest:
#   * bland / elevenlabs / synthflow / millis are spec-CONFIRMED mono-only
#     (each platform's own documentation, read 7 July 2026).
#   * cartesia is spec-tagged [unclear]: the spec could NOT confirm its channel
#     count either way (dual_channel: UNCLEAR / NOT CONFIRMED IN DOCS), so it is
#     DEFENSIVELY treated as mono (fail-safe default) until a live test proves
#     otherwise -- NOT because the spec verified it. capture_cartesia's own
#     docstring says the same; do not "upgrade" this to a verified claim.
MONO_STACKS = ("bland", "elevenlabs", "synthflow", "millis", "cartesia")

# `hotato connect --setup STACK` prints a recording scaffold for these: the
# capture stacks plus Telnyx, which records dual-channel WAV on request, Bland,
# which records mono on request, Cartesia, whose saved call recordings are
# pulled as mono (channel layout unconfirmed, see MONO_STACKS above),
# ElevenLabs, whose conversation audio is one mono mix, Synthflow, which
# documents no dual-channel option, Plivo, whose stereo channel order is
# undocumented, so it is read as mixed audio, Daily, whose cloud recording
# is mixed room audio, and Kore.ai, whose mixed call recording is downloaded
# as one mixed channel; all eight are pulled with `hotato scan --from STACK`,
# not `hotato capture`.
SETUP_STACKS = STACKS + ("telnyx", "bland", "cartesia", "elevenlabs",
                         "synthflow", "plivo", "daily", "kore")

# `hotato capture --stack` accepts the original five plus the mono adapters.
CAPTURE_STACKS = STACKS + MONO_STACKS

# Auto-pull, dual-channel: Hotato fetches a separated (2-channel) recording.
# Telnyx recordings made with dual channels are fetched and checked for 2.
DUAL_PULL_STACKS = ("vapi", "twilio", "retell", "telnyx")

# `connect` / `pull` / `sweep` operate on the vendor-hosted-recording stacks.
# LiveKit and Pipecat are capture-in-your-infra (no vendor list/fetch), so they
# are deliberately NOT here; Regal is webhook-push only (no list, no REST fetch).
PULL_STACKS = DUAL_PULL_STACKS + MONO_STACKS
CONNECT_STACKS = PULL_STACKS

# Channel mode per stack (drives the --allow-mono gate on pull/capture).
STACK_CHANNELS = {
    "vapi": "dual", "twilio": "dual", "retell": "dual", "telnyx": "dual",
    "bland": "mono", "elevenlabs": "mono", "synthflow": "mono",
    "millis": "mono", "cartesia": "mono",
}

# Stacks whose list-recent-calls endpoint is documented by the vendor.
# Retell's is ``POST /v3/list-calls``; ``get-call`` stays on v2.
LIST_STACKS = ("vapi", "twilio", "retell", "telnyx", "bland", "elevenlabs",
               "synthflow", "millis", "cartesia")

# Per-stack credential contract for connect/pull/sweep. ``fields`` are required;
# ``optional`` are only needed for the list endpoint (e.g. Synthflow's model_id,
# Cartesia's agent_id) and are surfaced with an honest error at list time if
# missing. ``env`` maps each field to the environment variable it falls back to.
CONNECT_SPECS = {
    "vapi": {"fields": ["api_key"], "optional": [],
             "env": {"api_key": "VAPI_API_KEY"}},
    "retell": {"fields": ["api_key"], "optional": [],
               "env": {"api_key": "RETELL_API_KEY"}},
    "twilio": {"fields": ["account_sid", "auth_token"], "optional": [],
               "env": {"account_sid": "TWILIO_ACCOUNT_SID",
                       "auth_token": "TWILIO_AUTH_TOKEN"}},
    "bland": {"fields": ["api_key"], "optional": [],
              "env": {"api_key": "BLAND_API_KEY"}},
    "telnyx": {"fields": ["api_key"], "optional": [],
               "env": {"api_key": "TELNYX_API_KEY"}},
    "elevenlabs": {"fields": ["api_key"], "optional": ["agent_id"],
                   "env": {"api_key": "ELEVENLABS_API_KEY",
                           "agent_id": "ELEVENLABS_AGENT_ID"}},
    "synthflow": {"fields": ["api_key"], "optional": ["model_id"],
                  "env": {"api_key": "SYNTHFLOW_API_KEY",
                          "model_id": "SYNTHFLOW_MODEL_ID"}},
    "millis": {"fields": ["api_key"], "optional": ["base_url"],
               "env": {"api_key": "MILLIS_API_KEY",
                       "base_url": "MILLIS_BASE_URL"}},
    "cartesia": {"fields": ["api_key"], "optional": ["agent_id"],
                 "env": {"api_key": "CARTESIA_API_KEY",
                         "agent_id": "CARTESIA_AGENT_ID"}},
}

# Each stack's --demo uses a bundled two-channel reference so the loop runs with
# zero deps and zero network. All bundled fixtures PASS, so every demo exits 0.
_DEMO_SCENARIO = {
    "vapi": "01-hard-interruption",     # clean yield -- the flagship happy path
    "twilio": "05-telephony-8khz",      # telephony-flavoured yield
    "livekit": "01-hard-interruption",  # yield
    "pipecat": "02-backchannel-mhm",    # a HOLD: the agent should keep the floor
    "retell": "08-rapid-turn-taking",   # yield
}


# --- platforms in their own modules (src/hotato/<platform>_pull.py) --------
# Each module holds list_calls(creds, since, limit), fetch(ident, creds,
# out_path, allow_mono=) and, where the platform returns a transcript,
# call_record(ident, creds, audio_path). Modules are imported on first use, so
# importing capture stays cheap. Field/endpoint basis: each module docstring.
PLATFORM_MODULES = {
    "ultravox": "ultravox_pull",
    "vocode": "vocode_pull",
    "daily": "daily_pull",
    "plivo": "plivo_pull",
    "genesys": "genesys_pull",
    "amazon-connect": "amazon_connect_pull",
    "dialogflow-cx": "dialogflow_cx_pull",
    "kore": "kore_pull",
}
# Amazon Connect documents its stereo layout (customer left, agent right), so
# it joins the trusted two-channel set; the others do not document which party
# is on which channel and are scored behind --allow-mono.
_PLATFORM_DUAL = ("amazon-connect",)
_PLATFORM_RECORDS = ("ultravox", "vocode", "daily", "amazon-connect",
                     "dialogflow-cx", "kore")
_PLATFORM_SPECS = {
    "ultravox": {"fields": ["api_key"], "optional": ["agent_id"],
                 "env": {"api_key": "ULTRAVOX_API_KEY",
                         "agent_id": "ULTRAVOX_AGENT_ID"}},
    "vocode": {"fields": ["api_key"], "optional": [],
               "env": {"api_key": "VOCODE_API_KEY"}},
    "daily": {"fields": ["api_key"], "optional": [],
              "env": {"api_key": "DAILY_API_KEY"}},
    "plivo": {"fields": ["auth_id", "auth_token"], "optional": [],
              "env": {"auth_id": "PLIVO_AUTH_ID", "auth_token": "PLIVO_AUTH_TOKEN"}},
    "genesys": {"fields": ["client_id", "client_secret"], "optional": ["base_url"],
                "env": {"client_id": "GENESYS_CLIENT_ID",
                        "client_secret": "GENESYS_CLIENT_SECRET",
                        "base_url": "GENESYS_API_HOST"}},
    "amazon-connect": {"fields": ["access_key_id", "secret_access_key", "region",
                                  "instance_id"],
                       "optional": ["session_token"],
                       "env": {"access_key_id": "AWS_ACCESS_KEY_ID",
                               "secret_access_key": "AWS_SECRET_ACCESS_KEY",
                               "region": "AWS_REGION",
                               "instance_id": "AMAZON_CONNECT_INSTANCE_ID",
                               "session_token": "AWS_SESSION_TOKEN"}},
    "dialogflow-cx": {"fields": ["access_token", "agent"],
                      "optional": ["audio_bucket", "audio_prefix"],
                      "env": {"access_token": "GOOGLE_OAUTH_ACCESS_TOKEN",
                              "agent": "DIALOGFLOW_AGENT",
                              "audio_bucket": "DIALOGFLOW_AUDIO_BUCKET",
                              "audio_prefix": "DIALOGFLOW_AUDIO_PREFIX"}},
    "kore": {"fields": ["api_key", "project_id"], "optional": ["base_url"],
             "env": {"api_key": "KORE_API_KEY", "project_id": "KORE_PROJECT_ID",
                     "base_url": "KORE_BASE_URL"}},
}
CAPTURE_STACKS = CAPTURE_STACKS + tuple(PLATFORM_MODULES)
DUAL_PULL_STACKS = DUAL_PULL_STACKS + _PLATFORM_DUAL
PULL_STACKS = PULL_STACKS + tuple(PLATFORM_MODULES)
CONNECT_STACKS = PULL_STACKS
LIST_STACKS = LIST_STACKS + tuple(PLATFORM_MODULES)
STACK_CHANNELS.update({s: ("dual" if s in _PLATFORM_DUAL else "mono")
                       for s in PLATFORM_MODULES})
CONNECT_SPECS.update(_PLATFORM_SPECS)

# How each stack's own name is written in a sentence (error messages).
STACK_DISPLAY = {
    "vapi": "Vapi", "retell": "Retell", "twilio": "Twilio", "telnyx": "Telnyx",
    "elevenlabs": "ElevenLabs", "cartesia": "Cartesia", "bland": "Bland",
    "synthflow": "Synthflow", "millis": "Millis", "livekit": "LiveKit",
    "pipecat": "Pipecat", "plivo": "Plivo",
}


def _platform(stack: str):
    """The module implementing ``stack`` (imported on first use)."""
    import importlib

    return importlib.import_module(f".{PLATFORM_MODULES[stack]}", __package__)


# --- bundled resources ----------------------------------------------------

def _bundled_audio(name: str):
    from importlib import resources  # deferred: costs ~17ms at interpreter start

    return resources.files("hotato").joinpath("data", "audio", name)


def _scenario_meta(scenario_id: str) -> Tuple[Optional[float], str, str]:
    """Read a bundled scenario label -> (caller_onset_sec, expect, title)."""
    from importlib import resources  # deferred: costs ~17ms at interpreter start

    label = resources.files("hotato").joinpath(
        "data", "scenarios", scenario_id + ".json"
    )
    # open-ok: bundled importlib resource (installed package data, not a user path)
    sc = json.loads(label.read_text(encoding="utf-8"))
    onset = sc.get("caller_onset_sec")
    expect = "yield" if sc.get("expected", {}).get("yield", True) else "hold"
    return onset, expect, sc.get("title", scenario_id)


# --- scoring (the one thing every path funnels into) ----------------------

class _RecordingPath(str):
    """A path with layout evidence for this fetch only, not a filename convention."""

    caller_channel: Optional[int]
    record: Optional[dict] = None

    def __new__(cls, path: str, caller: Optional[int] = None):
        obj = super().__new__(cls, path)
        obj.caller_channel = caller
        return obj


def _known_caller(path: str) -> Optional[int]:
    return path.caller_channel if isinstance(path, _RecordingPath) else None


def _channel_pair(stack: str, caller: Optional[int], agent: Optional[int], *,
                  known: Optional[int] = None) -> Tuple[int, int]:
    if known is not None:
        if caller not in (None, known) or agent not in (None, 1 - known):
            raise ValueError(f"{stack}: the adapter identified caller channel {known}. "
                             "Scan recordings with different layouts separately.")
        return known, 1 - known
    # Nothing says which side is the caller: 2.11 does not stop. Left stays the
    # default, and the result says that it was assumed (channels.platform_why).
    if caller is None:
        caller = 1 - agent if agent in (0, 1) else 0
    if agent is None:
        agent = 0 if caller == 1 else 1
    if caller == agent or caller < 0 or agent < 0:
        raise ValueError("Use distinct caller and agent channels (0 and 1).")
    return caller, agent


def _saved_side(stack: str, path: str) -> Optional[int]:
    """The caller channel of an earlier download, from the recording kind the
    platform gave, as saved in the call record beside that one file."""
    if stack != "amazon-connect":
        return None
    from .integrations.call_record import record_path_for

    try:
        with _errors.open_regular(record_path_for(path), "r", encoding="utf-8") as fh:
            kind = json.load(fh)["provider"]["recording_participant_type"]
        return {"AGENT": 0, "IVR": 1}.get(kind)
    except (ValueError, OSError, KeyError, TypeError):
        return None  # no record, or not one that says


def _folder_channels(stack, folder, pulled, caller, agent, sides=None):
    """The caller and agent channels of one folder scan. ``sides``, a dict, is
    filled with ``by_file`` (recordings whose known layout differs from that
    pair), ``known_files`` (every recording whose layout is known), ``source`` and ``why`` for the ``channel_mapping`` block."""
    # The analyzer also opens earlier downloads. Never infer their layout
    # from the stack or the layout of another file in this pull.
    from .channels import platform_why, side_name
    from .scanfolder import _iter_audio

    layouts = {os.path.abspath(row["path"]): _known_caller(row["path"]) for row in pulled}
    explicit = caller is not None or agent is not None
    pair = _channel_pair(stack, caller, agent)
    known, unknown = {}, 0
    for _, path in _iter_audio(folder):
        try:
            channels = _wav_channels(path) or 0
        except (ValueError, OSError):
            continue  # the scan refuses this one file by name and goes on
        if channels < 2:
            continue
        side = layouts.get(os.path.abspath(path))
        if side is None and os.path.abspath(path) not in layouts:
            side = _saved_side(stack, path)
        if side is None:
            unknown += 1
        else:
            known[os.path.abspath(path)] = side
    if explicit:
        for side in known.values():
            _channel_pair(stack, caller, agent, known=side)  # refuses a contradiction
    elif known and not unknown and len(set(known.values())) == 1:
        side = next(iter(known.values()))
        pair = (side, 1 - side)
    by_file = {path: side for path, side in known.items() if side != pair[0]}
    source = why = None
    if not explicit and (known or unknown):
        source = "assumed" if unknown else "platform"
        why = platform_why(source, pair[0], stack)
        if by_file:
            why += (f"; {len(by_file)} recording(s) were read with the caller on "
                    f"the {side_name(1 - pair[0])}, as the platform made them")
    if sides is not None:
        sides.update(by_file=by_file, known_files=set(known), source=source, why=why)
    return pair


def score(
    wav_path: str,
    *,
    stack: str = "generic",
    onset_sec: Optional[float] = None,
    expect: str = "yield",
    caller_channel: Optional[int] = None,
    agent_channel: Optional[int] = None,
) -> dict:
    """Score ONE two-channel capture (caller on ``caller_channel``, agent on
    ``agent_channel``) through the tool and return the standard envelope.

    ``expect`` is 'yield' (the agent should stop for a real interruption) or
    'hold' (the caller event is a backchannel and the agent should keep the floor).
    """
    explicit = caller_channel is not None or agent_channel is not None
    known = _known_caller(wav_path)
    caller_channel, agent_channel = _channel_pair(
        stack, caller_channel, agent_channel, known=known)
    # A channel choice is not proof that a mono mix was not duplicated.
    # Use the same separation check as ingest, without changing the scoring
    # thresholds or applying additional verdict gates to ordinary calls.
    from . import trust

    health = trust.trust_report(wav_path, caller_channel=caller_channel,
                                agent_channel=agent_channel)
    if not health["scorability"]["separated_tracks"]:
        raise ValueError(trust.not_scorable_message(wav_path, health))
    env = run_single(
        stereo=wav_path,
        stack=stack,
        onset_sec=onset_sec,
        expect=expect,
        caller_channel=caller_channel,
        agent_channel=agent_channel,
    )
    if stack != "generic":
        from .channels import mapping_block, platform_why

        source = None if explicit else ("assumed" if known is None else "platform")
        env["channel_mapping"] = mapping_block(
            caller_channel, agent_channel, explicit, None,
            platform_why(source, caller_channel, stack) if source else None, source)
    return env


def score_two_channel(
    caller_wav: str,
    agent_wav: str,
    *,
    stack: str = "generic",
    onset_sec: Optional[float] = None,
    expect: str = "yield",
    aligned: bool = False,
) -> dict:
    """Score two MONO recordings (one per party) -- e.g. two LiveKit track egresses.
    Pass ``aligned=True`` only when both start at the same instant; recordings
    whose lengths differ by more than 0.5 s are refused without it."""
    return run_single(
        caller=caller_wav,
        agent=agent_wav,
        aligned=aligned,
        stack=stack,
        onset_sec=onset_sec,
        expect=expect,
    )


def report(env: dict, fmt: str = "text") -> int:
    """Print the scored verdict (the three timing signals + PASS/FAIL + any fix)
    and return the process exit code for the envelope. ``fmt`` is 'text' or
    'json'. The JSON envelope itself is printed untouched; the return value is
    ``core.process_exit_code(env)``, which maps a run whose every event is not
    scorable to the CLI's exit-2 unusable-input convention."""
    pec = process_exit_code(env)
    if fmt == "json":
        print(_errors.safe_json_dumps(env, indent=2))
        return pec
    ev = env["events"][0]
    v = ev["verdict"]
    print(f"hotato [capture] stack={env['stack']} offline={env['offline']}")
    if env.get("channel_mapping"):
        from .channels import mapping_line

        print(mapping_line(env["channel_mapping"]))
    if ev.get("scorable") is False:
        # An input problem, never an agent verdict: no PASS, no FAIL.
        print(f"  [NOT SCORABLE] {ev['event_id']}")
        print(f"         reason: {ev['not_scorable_reason']}")
    else:
        tty = v["seconds_to_yield"]
        tty_s = "-" if tty is None else f"{tty:.2f}s"
        mark = "PASS" if v["passed"] else "FAIL"
        print(
            f"  [{mark}] {ev['event_id']}: did_yield={v['did_yield']} "
            f"seconds_to_yield={tty_s} talk_over={v['talk_over_sec']:.2f}s"
        )
        echo = (ev.get("signals") or {}).get("echo") or {}
        if v["did_yield"] and echo.get("echo_suspected"):
            print(
                "         WARNING: this yield coincides with high cross-channel "
                f"echo coherence ({echo.get('coherence')} at lag "
                f"{echo.get('lag_sec')}s). The caller channel looks like a copy "
                "of the agent's own audio, so the agent may have yielded to its "
                "own voice bleed, not a real caller. Do not treat this as a "
                "clean yield; check echo cancellation / channel separation."
            )
        if not v["passed"] and ev.get("fix"):
            fx = ev["fix"]
            print(f"         fix[{fx['fix_class']}]: {fx['title']}")
            if fx["fix_class"] == "config" and fx.get("knob"):
                print(f"            knob: {fx['knob']['parameter']}")
                print(f"            move: {fx['knob']['direction']}")
            elif fx["fix_class"] == "engagement-control" and fx.get("pointer"):
                print(f"            -> {fx['pointer']['layer']}")
    # Fully-scorable runs keep the exact `exit_code=` line; when the process
    # code differs (all-not-scorable single run -> 2), print that instead of
    # the misleading envelope 0.
    if pec != env["exit_code"]:
        print(f"  process_exit_code={pec}")
    else:
        print(f"  exit_code={env['exit_code']}")
    return pec


# --- zero-dependency, offline demo ----------------------------------------

def demo(stack: str, fmt: str = "text") -> int:
    """Copy a bundled two-channel reference for ``stack`` and score it end to end.

    No live agent, no third-party deps, no network: this stands in for "a capture
    wrote this WAV" and proves the capture -> score loop before you wire anything.
    """
    stack = stack.strip().lower()
    scenario_id = _DEMO_SCENARIO.get(stack, "01-hard-interruption")
    onset, expect, title = _scenario_meta(scenario_id)
    out = tempfile.NamedTemporaryFile(
        prefix=f"hotato-{stack}-", suffix=".captured.wav", delete=False
    ).name
    from importlib import resources  # deferred: costs ~17ms at interpreter start

    with resources.as_file(_bundled_audio(scenario_id + ".example.wav")) as src:
        shutil.copyfile(src, out)
    # Progress is logging, not output: it goes to STDERR so that under
    # --format json stdout stays a single, parseable envelope (the live
    # vapi/retell/twilio paths already log their '[stack] downloaded' lines to
    # stderr for the same reason). In text mode it still shows, just on stderr.
    sys.stderr.write(
        f"[demo] {stack}: bundled two-channel reference '{scenario_id}' ({title})\n")
    sys.stderr.write(f"[demo] wrote two-channel capture -> {out}\n")
    env = score(out, stack=stack, onset_sec=onset, expect=expect, caller_channel=0)
    env.pop("channel_mapping", None)  # the bundled file: nobody chose a side
    return report(env, fmt)


# --- tiny stdlib HTTP (keeps the core zero-dependency) --------------------

class _HTTPStatusError(ValueError):
    """HTTP error that keeps the status code so callers can branch on it
    (e.g. Twilio returns 400 when dual-channel media is unavailable)."""

    def __init__(self, message: str, code: int):
        super().__init__(message)
        self.code = code


class _CredentialSafeRedirectHandler:
    """urllib follows 3xx redirects and, by default, RE-SENDS every original
    request header -- INCLUDING ``Authorization`` -- to the redirect target even
    when it is a DIFFERENT host. Every authenticated call here carries a Bearer
    API key (Vapi/Retell/Bland/Synthflow/Millis/Cartesia) or a Twilio Basic
    ``AccountSid:AuthToken`` token, so a tampered/compromised vendor endpoint, a
    malicious CDN/proxy in front of it, a DNS-poisoned path, or an operator's bad
    ``--base-url`` could 302 the request to attacker infra and receive the full
    credential verbatim (= vendor-account takeover).

    This handler strips credential headers whenever a redirect crosses to a
    different normalized origin (scheme + canonical host + effective port), so
    a path-only redirect on the same origin still works but a different port or
    an HTTPS-to-HTTP downgrade never receives the secret. It complements
    ``_auth_headers_for``, which only guards the vendor-JSON-supplied URL BEFORE
    the fetch and does nothing once the vendor's own endpoint issues a redirect
    mid-request."""

    def __new__(cls):
        import urllib.request

        base = urllib.request.HTTPRedirectHandler

        class _Handler(base):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                # A caller can pin where a request may be redirected (the
                # rubric judge does). It runs first, before any lookup of the
                # new host, and raises to refuse the redirect.
                guard = getattr(req, "hotato_redirect_guard", None)
                if guard is not None:
                    guard(newurl)
                new = super().redirect_request(req, fp, code, msg, headers, newurl)
                if new is not None and guard is not None:
                    new.hotato_redirect_guard = guard  # and on the next hop
                if new is not None and not _same_origin(req.full_url, new.full_url):
                    # Keep only headers that cannot hold a secret. A list of
                    # key names would miss the next vendor's, or a user's own.
                    for collection in (new.headers, new.unredirected_hdrs):
                        for h in list(collection):
                            if h.lower() not in (
                                "accept", "accept-encoding", "accept-language",
                                "user-agent", "range",
                            ):
                                del collection[h]
                # A 3xx can point the request at an internal / metadata IP just as
                # the original URL could, so re-apply the default-deny SSRF guard
                # to the redirect TARGET (not just the credential-stripping check).
                if new is not None:
                    from urllib.parse import urlparse

                    host = urlparse(new.full_url).hostname
                    if host:
                        _reject_private_host(host, "a redirected recording fetch")
                return new

        return _Handler()


_SAFE_OPENER_INSTALLED = False


def _ensure_safe_opener() -> None:
    """Install (once, process-wide) a default urllib opener whose redirect handler
    strips credentials on a cross-origin redirect. Installed lazily on the first
    network call so importing the module has no global side effect. Tests that
    monkeypatch ``urllib.request.urlopen`` replace the call entirely and are
    unaffected; the real ``urlopen`` uses this opener in production.

    ``build_opener()`` always installs a default ``ProxyHandler``, which honors
    the standard ``HTTP_PROXY``/``HTTPS_PROXY``/``NO_PROXY`` env-var convention
    (like curl/pip/git) so hotato works behind a corporate proxy. TLS
    certificate verification is never disabled, so a proxy cannot silently
    read or alter a credentialed request without also controlling a CA the
    machine already trusts. See docs/THREAT-MODEL.md's "Network trust"
    section for the full reasoning. A caller who does not trust the ambient
    proxy environment can set ``HOTATO_NO_PROXY=1`` to force this opener to
    ignore ``HTTP_PROXY``/``HTTPS_PROXY`` for every request in this process,
    or unset those env vars before running the command."""
    global _SAFE_OPENER_INSTALLED
    if _SAFE_OPENER_INSTALLED:
        return
    import urllib.request

    handlers: list = [_CredentialSafeRedirectHandler()]
    if os.environ.get("HOTATO_NO_PROXY", "").strip().lower() in (
        "1", "true", "yes", "on",
    ):
        # An empty proxies dict REPLACES the default (env-derived) ProxyHandler
        # that build_opener() would otherwise install, forcing every request
        # through this opener to ignore HTTP_PROXY/HTTPS_PROXY.
        handlers.append(urllib.request.ProxyHandler({}))
    urllib.request.install_opener(urllib.request.build_opener(*handlers))
    _SAFE_OPENER_INSTALLED = True


def _version() -> str:
    try:
        from . import __version__
        return __version__
    except Exception:  # pragma: no cover
        return "0"


def _http_get(url: str, headers: Optional[dict] = None, timeout: int = 60,
              *, max_bytes: int = _HTTP_JSON_RESPONSE_MAX_BYTES) -> bytes:
    import http.client
    import socket
    import urllib.error
    import urllib.request

    _ensure_safe_opener()
    # Provider APIs (Vapi, Retell, ...) sit behind Cloudflare, which 403s (error
    # 1010) the DEFAULT urllib User-Agent as a bot signature -- the request never
    # reaches the vendor and a valid key looks like an auth failure. Send an
    # explicit hotato UA (honest, not a spoofed browser) so the credential probe
    # and every pull actually reach the API. Callers may still override it.
    hdrs = dict(headers or {})
    hdrs.setdefault("User-Agent", f"hotato/{_version()} (+https://hotato.dev)")
    _errors.check_key_request(url, hdrs)
    req = urllib.request.Request(url, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # nosec - user-supplied API
            return _errors.read_bounded_http_body(
                resp,
                max_bytes=max_bytes,
                subject=f"response from {_errors.sanitize_url(url)}",
            )
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = _errors.read_bounded_http_body(
                exc,
                max_bytes=_HTTP_ERROR_DETAIL_MAX_BYTES,
                subject="HTTP error response",
            ).decode("utf-8", "replace")[:400]
        except Exception:
            pass
        raise _HTTPStatusError(
            f"HTTP {exc.code} from {_errors.sanitize_url(url)}: "
            f"{_errors.sanitize_urls_in_text(exc.reason)}. "
            f"{_errors.sanitize_urls_in_text(body)}".strip(), exc.code
        ) from exc
    except urllib.error.URLError as exc:  # pragma: no cover - live path
        raise ValueError(
            f"network error fetching {_errors.sanitize_url(url)}: "
            f"{_errors.sanitize_urls_in_text(exc.reason)}"
        ) from exc
    except (TimeoutError, socket.timeout, ConnectionError, http.client.IncompleteRead) as exc:
        raise ValueError(
            f"connection interrupted while reading {_errors.sanitize_url(url)}: "
            f"{_errors.sanitize_urls_in_text(exc)}"
        ) from exc


def _http_get_json(url: str, headers: Optional[dict] = None, timeout: int = 60):
    """GET ``url`` and parse a JSON body. A 200 response whose body is NOT JSON
    (a WAF/captcha interstitial, an HTML error page, an expired-session redirect,
    or a typo'd --base-url all commonly served with HTTP 200) would otherwise
    surface as a raw, context-free ``json.JSONDecodeError`` ("Expecting value:
    line 1 column 1"). Turn it into the same clean, actionable usage error the
    sibling validators (_require_json_object / _require_url_str) give: name the
    URL and show the start of the non-JSON body."""
    raw = _http_get(url, headers=headers, timeout=timeout).decode("utf-8", "replace")
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        preview = _errors.sanitize_urls_in_text(" ".join(raw.split())[:200])
        raise ValueError(
            f"expected a JSON response from {_errors.sanitize_url(url)}, "
            "got a non-JSON body "
            f"({exc.msg}). This is usually a proxy/CDN or WAF error page, an "
            "expired-session HTML redirect, a vendor outage page served with "
            "HTTP 200, or a wrong --base-url. First bytes: "
            f"{preview!r}"
        ) from exc


def _http_post(
    url: str,
    data: bytes,
    headers: Optional[dict] = None,
    timeout: int = 60,
    content_type: str = "application/json",
    *,
    max_bytes: int = _HTTP_JSON_RESPONSE_MAX_BYTES,
) -> bytes:
    """POST ``data`` (bytes) to ``url`` and return the response body. The
    write-side twin of :func:`_http_get`, sharing every safety property that path
    already has: the lazy process-wide safe opener (so a cross-host 3xx redirect
    strips the ``Authorization`` header before it can leak a credential), the
    explicit ``hotato/<ver>`` User-Agent (Cloudflare 403s urllib's default UA
    before the key is ever checked), and the ``_HTTPStatusError``-carrying-``.code``
    on an HTTP error so a caller can branch on the status (e.g. Twilio's 400).

    The only verb this issues is POST -- there is no PUT/PATCH/DELETE surface
    here, so the drive-a-call path can CREATE a provider call but can never mutate
    an existing provider resource (an assistant config, a number) in place. The
    clone/apply path's own primitive (``apply._http_json``) enforces the same
    GET/POST-only allowlist; this is the capture-side equivalent for the call
    origination + status-poll flow."""
    import http.client
    import socket
    import urllib.error
    import urllib.request

    _ensure_safe_opener()
    hdrs = dict(headers or {})
    hdrs.setdefault("User-Agent", f"hotato/{_version()} (+https://hotato.dev)")
    hdrs.setdefault("Content-Type", content_type)
    _errors.check_key_request(url, hdrs)
    req = urllib.request.Request(url, data=data, headers=hdrs, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # nosec - user-supplied API
            return _errors.read_bounded_http_body(
                resp,
                max_bytes=max_bytes,
                subject=f"response from POST {_errors.sanitize_url(url)}",
            )
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = _errors.read_bounded_http_body(
                exc,
                max_bytes=_HTTP_ERROR_DETAIL_MAX_BYTES,
                subject="HTTP error response",
            ).decode("utf-8", "replace")[:400]
        except Exception:
            pass
        raise _HTTPStatusError(
            f"HTTP {exc.code} from POST {_errors.sanitize_url(url)}: "
            f"{_errors.sanitize_urls_in_text(exc.reason)}. "
            f"{_errors.sanitize_urls_in_text(body)}".strip(), exc.code
        ) from exc
    except urllib.error.URLError as exc:  # pragma: no cover - live path
        raise ValueError(
            f"network error posting to {_errors.sanitize_url(url)}: "
            f"{_errors.sanitize_urls_in_text(exc.reason)}"
        ) from exc
    except (TimeoutError, socket.timeout, ConnectionError, http.client.IncompleteRead) as exc:
        raise ValueError(
            f"connection interrupted while posting to {_errors.sanitize_url(url)}: "
            f"{_errors.sanitize_urls_in_text(exc)}"
        ) from exc


def _parse_json_response(raw: str, url: str) -> object:
    """Parse a JSON body or raise the same clean, named usage error the GET path
    gives (a proxy/CDN error page, an HTML redirect, or a vendor outage served
    with a 2xx would otherwise surface as a context-free JSONDecodeError). Shared
    by the POST-JSON and POST-form helpers so both write paths report a non-JSON
    body identically to :func:`_http_get_json`."""
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        preview = _errors.sanitize_urls_in_text(" ".join(raw.split())[:200])
        raise ValueError(
            f"expected a JSON response from POST {_errors.sanitize_url(url)}, "
            "got a non-JSON body "
            f"({exc.msg}). This is usually a proxy/CDN or WAF error page, an "
            "expired-session HTML redirect, a vendor outage page served with a "
            "2xx, or a wrong --base-url. First bytes: "
            f"{preview!r}"
        ) from exc


def _http_post_json(url: str, body: object, headers: Optional[dict] = None,
                    timeout: int = 60):
    """POST a JSON ``body`` and parse the JSON response, mirroring
    :func:`_http_get_json` on the write side. Used to originate a Vapi call
    (``POST /call``)."""
    raw = _http_post(
        url, json.dumps(body).encode("utf-8"), headers=headers, timeout=timeout,
        content_type="application/json",
    ).decode("utf-8", "replace")
    return _parse_json_response(raw, url)


def _http_post_form(url: str, fields: dict, headers: Optional[dict] = None,
                    timeout: int = 60):
    """POST an ``application/x-www-form-urlencoded`` body (Twilio's REST content
    type) and parse the JSON response. Used to originate a Twilio call
    (``POST /2010-04-01/Accounts/{sid}/Calls.json``)."""
    from urllib.parse import urlencode

    raw = _http_post(
        url, urlencode(fields).encode("utf-8"), headers=headers, timeout=timeout,
        content_type="application/x-www-form-urlencoded",
    ).decode("utf-8", "replace")
    return _parse_json_response(raw, url)


def _require_json_object(value, what: str) -> dict:
    """The vendor endpoints here are documented to return a single JSON OBJECT.
    A proxy/CDN error page, a misconfigured ``--base-url``, or a vendor failure can
    instead return a JSON array, string, or null -- which ``json.loads`` accepts and
    which then blows up on the first ``.get()`` with a raw AttributeError. Reject a
    non-object here so it is a clean usage error, matching the isinstance checks the
    list adapters already do."""
    if not isinstance(value, dict):
        raise ValueError(
            f"expected a JSON object for {what}, got {type(value).__name__}. The "
            "endpoint returned an unexpected shape (a proxy/error page, a wrong "
            "--base-url, or a vendor failure response)."
        )
    return value


def _require_url_str(value, what: str) -> str:
    """A recording location pulled out of a vendor JSON response (``stereoUrl``,
    ``recording_multi_channel_url``, ``recording_url``, ``recording.recording_url``
    ...) is documented to be a string, but a proxy/error page, a wrong
    ``--base-url``, or a vendor failure can put a list / dict / number there
    instead. Reject a non-string (or empty) here with a clean, named ValueError so
    it never reaches ``urlparse`` in ``_validate_download_url`` /
    ``_same_origin`` /
    ``_auth_headers_for`` as a raw AttributeError. Mirrors ``_require_json_object``
    for the URL fields the adapters read."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError(
            f"expected a URL string for {what}, got {type(value).__name__}. The "
            "vendor response returned an unexpected shape for the recording "
            "location (a proxy/error page, a wrong --base-url, or a vendor "
            "failure response)."
        )
    return value


_ALLOWED_DOWNLOAD_SCHEMES = ("http", "https")


def _canonical_host(h: str) -> str:
    """Canonicalize a hostname for HOTATO_INGEST_ALLOWED_HOSTS comparison.

    ``urlparse`` lowercases an IPv6 literal but does NOT canonicalize it, so
    ``http://[::1]/x`` and ``http://[0:0:0:0:0:0:0:1]/x`` yield the
    textually-different hostnames ``::1`` and ``0:0:0:0:0:0:0:1`` even though
    they are the same address. Comparing those raw strings against the
    operator's allowlist makes an allowed IPv6 host spuriously fail the
    allowlist check depending on which form the vendor or the operator
    happened to write. Route both the allowlist entries and the incoming
    hostname through ``ipaddress.ip_address`` first so equal addresses always
    compare equal, regardless of literal form (zero-padded, expanded,
    bracketed, or shorthand); a non-IP hostname (a DNS name) falls back to a
    plain lowercase compare, unchanged from before.

    This only affects which hosts are treated as MATCHING the allowlist; the
    default-deny SSRF guard (``_reject_private_host``) resolves and checks
    every hostname independently afterward regardless of the allowlist
    outcome, so this helper cannot widen what is ultimately fetchable -- it
    only fixes false-negative (spurious deny) allowlist comparisons."""
    stripped = h.strip().strip("[]")
    try:
        import ipaddress

        return str(ipaddress.ip_address(stripped))
    except ValueError:
        return h.strip().lower()


def _resolve_host_addresses(hostname: str):
    """Resolve ``hostname`` to a list of IP strings. A single seam so the SSRF
    guard has ONE resolver and tests can stub it. An IP literal resolves to
    itself with no network I/O."""
    import socket

    return [info[4][0] for info in socket.getaddrinfo(hostname, None)]


def _reject_private_host(hostname: str, what: str) -> None:
    """Default-deny SSRF guard: resolve ``hostname`` and refuse if ANY resolved
    address is loopback / private (RFC1918) / link-local (169.254.0.0/16 incl.
    the AWS/GCP/Azure metadata endpoint 169.254.169.254) / multicast / reserved /
    unspecified. Both the vendor-JSON download URL and the untrusted webhook
    recording_url flow through here BEFORE any fetch, so a compromised vendor
    account, tampered metadata, malicious --base-url, or a spoofed webhook can no
    longer make the host fetch an internal service or cloud-metadata endpoint.

    This is default-DENY, not opt-in: the operator can set
    ``HOTATO_ALLOW_PRIVATE_URLS=1`` to deliberately permit internal hosts (a
    local test recording server), but the safe posture requires no configuration.

    A hostname that does not resolve is left to the fetch layer to fail on its
    own (there is no reachable target, so it is not an SSRF vector); only a host
    that DOES resolve to a non-public address is refused here."""
    import ipaddress

    if os.environ.get("HOTATO_ALLOW_PRIVATE_URLS", "").strip() in ("1", "true", "TRUE"):
        return
    try:
        addrs = _resolve_host_addresses(hostname)
    except OSError:
        # Unresolvable -> the real fetch cannot reach anything either; not SSRF.
        return
    for ip_str in addrs:
        try:
            ip = ipaddress.ip_address(ip_str.split("%", 1)[0])
        except ValueError:
            continue
        # not is_global also covers 100.64.0.0/10 (overlay networks, one
        # cloud's metadata address), which is_private leaves out.
        if (not ip.is_global or ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_multicast or ip.is_reserved or ip.is_unspecified
                or getattr(ip, "is_site_local", False)):  # fec0::/10, withdrawn
            raise ValueError(
                f"refusing to fetch {what}: host {hostname!r} resolves to the "
                f"non-public address {ip_str} (loopback / private / link-local / "
                "cloud-metadata / reserved). This is a default-deny SSRF guard; "
                "set HOTATO_ALLOW_PRIVATE_URLS=1 only if you intend to reach an "
                "internal host."
            )


def _validate_download_url(url: str) -> str:
    """Every download URL here (``stereoUrl`` / ``recording_url`` /
    ``recording_multi_channel_url`` ...) is taken VERBATIM from the vendor's JSON
    RESPONSE -- untrusted data. ``urllib`` will happily open ``file://`` (arbitrary
    local-file read, e.g. ~/.hotato/connections.json holding every stack's
    credentials) or reach an internal/metadata endpoint over http, so a compromised
    account, tampered metadata, or a redirect could turn a "download the recording"
    step into local-file exfiltration or SSRF. Restrict it to an http(s) URL with a
    host before it is ever fetched. ``HOTATO_INGEST_ALLOWED_HOSTS`` (shared with
    ingest) is the operator lever to also pin the allowed download hosts."""
    from urllib.parse import urlparse

    parsed = urlparse(url)
    scheme = (parsed.scheme or "").lower()
    if scheme not in _ALLOWED_DOWNLOAD_SCHEMES:
        raise ValueError(
            f"refusing to download a recording from scheme {scheme or '(none)'!r}: "
            "the URL comes from the vendor's response, and only http(s) is allowed. "
            "file://, data:, ftp:// and similar are refused so a tampered or "
            "compromised response cannot read a local file or an internal endpoint."
        )
    if not parsed.hostname:
        raise ValueError(
            "refusing to download a recording from a URL with no host "
            "(from the vendor's response); only http(s) URLs with a host are fetched."
        )
    allow = os.environ.get("HOTATO_INGEST_ALLOWED_HOSTS", "").strip()
    if allow:
        hosts = {_canonical_host(h) for h in allow.split(",") if h.strip()}
        if _canonical_host(parsed.hostname) not in hosts:
            raise ValueError(
                f"recording download host {parsed.hostname!r} is not in "
                "HOTATO_INGEST_ALLOWED_HOSTS; refusing to fetch it."
            )
    # Default-deny SSRF: block a host that resolves to an internal / metadata IP.
    _reject_private_host(parsed.hostname, "a recording download")
    return url


def _download(
    url: str,
    dest: str,
    headers: Optional[dict] = None,
    timeout: int = 120,
    validate: Optional[Callable[[str], None]] = None,
) -> str:
    _validate_download_url(url)
    data = _http_get(
        url,
        headers=headers,
        timeout=timeout,
        max_bytes=_HTTP_RECORDING_RESPONSE_MAX_BYTES,
    )
    # Atomic local write: a temp file in dest's OWN directory, then os.replace,
    # mirroring _atomic_write_text / cli._atomic_write_text / connections.save.
    # ``open(dest, "wb")`` truncates any pre-existing file the instant it opens,
    # so a local write failure AFTER a successful fetch (ENOSPC / quota /
    # permission race / kill mid-write) would clobber a previously-good file at
    # --out with a truncated mix. Writing to a sibling temp and renaming means
    # dest is only ever the old bytes or the complete new bytes -- never partial.
    #
    # Validate-before-publish: ``validate`` (e.g. the 2-channel check) runs on
    # the TEMP file BEFORE os.replace. A rejected download therefore never lands
    # at dest and never overwrites a pre-existing user file there -- the temp is
    # unlinked and the rejection propagates, so unvalidated/unscoreable audio is
    # deleted, not kept (audit: rejected provider audio must fail closed).
    d = os.path.dirname(os.path.abspath(dest)) or "."
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".hotato-dl-", suffix=".part")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        if validate is not None:
            validate(tmp)
        os.replace(tmp, dest)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return dest


_DEFAULT_ORIGIN_PORTS = {"http": 80, "https": 443}


def _normalized_origin(url: str):
    """Return ``(scheme, canonical host, effective port)`` or ``None``.

    Credential forwarding follows RFC origin boundaries.  Default ports are
    made explicit so ``https://example.test`` and
    ``https://example.test:443`` compare equal, while a different port or
    protocol never does.  Invalid ports fail closed.
    """
    from urllib.parse import urlparse

    try:
        parsed = urlparse(url)
        scheme = (parsed.scheme or "").lower()
        host = parsed.hostname
        if not scheme or not host:
            return None
        port = parsed.port
    except (TypeError, ValueError):
        return None
    effective_port = port if port is not None else _DEFAULT_ORIGIN_PORTS.get(scheme)
    if effective_port is None:
        return None
    return scheme, _canonical_host(host), effective_port


def _same_origin(url: str, base_url: str) -> bool:
    """True only when both URLs have the same normalized network origin."""
    left = _normalized_origin(url)
    return left is not None and left == _normalized_origin(base_url)


def _auth_headers_for(url: str, base_url: str, headers: Optional[dict]) -> Optional[dict]:
    """Return ``headers`` (the credential) ONLY when ``url`` is on the vendor's
    own origin (``base_url``). A ``recording_url`` comes from the vendor's JSON
    RESPONSE, not from something the operator typed, so if it points off-domain
    (a compromised account, tampered metadata, a redirect, or a mis-set
    ``--base-url``) attaching the API key would exfiltrate the credential to that
    host. Vendor download URLs are pre-signed and need no auth, so dropping the
    header when the host does not match keeps the download working while never
    sending the secret anywhere but the vendor's own API host."""
    if headers and _same_origin(url, base_url):
        return headers
    return None


def _out_wav(out_path: Optional[str], prefix: str) -> str:
    if out_path:
        return out_path
    return tempfile.NamedTemporaryFile(
        prefix=prefix, suffix=".captured.wav", delete=False
    ).name


# --- channel validation + the mono policy ----------------------------------

_MONO_WHY = (
    "a mono recording mixes caller and agent into one signal, so talk-over "
    "cannot be attributed to either party; separated scoring needs one party "
    "per channel"
)


def _wav_channels(path: str) -> Optional[int]:
    """Channel count of a PCM WAV, or None if the file is not readable as WAV."""
    import struct
    import wave

    from .audioin import InvalidWav

    try:
        with _wav_read(path) as wf:
            return wf.getnchannels()
    except (wave.Error, EOFError, OSError, RuntimeError, struct.error, InvalidWav):
        # RuntimeError: stdlib ``wave`` raises it for a well-formed RIFF/WAVE
        # header with a malformed/oversized inner sub-chunk; treat as unreadable.
        # struct.error: a truncated/garbage header can fault inside ``wave``'s own
        # ``struct.unpack`` before it raises wave.Error; that is still "unreadable",
        # not a traceback the adapter should leak.
        return None


def _require_two_channels(path: str, source: str) -> None:
    ch = _wav_channels(path)
    if ch is None:
        raise ValueError(
            f"downloaded file from {source} is not a readable PCM WAV; the scorer "
            "reads 2-channel PCM WAV (one party per channel)."
        )
    if ch != 2:
        raise ValueError(
            f"downloaded WAV from {source} has {ch} channel(s), expected 2. "
            f"Scoring needs a 2-channel file: {_MONO_WHY}."
        )


def _env_allow_mono() -> bool:
    return os.environ.get("HOTATO_ALLOW_MONO", "").strip().lower() in (
        "1", "true", "yes", "on",
    )


# --- Vapi (flagship): GET /call/{id} -> artifact.recording.stereoUrl -------

def _vapi_party_urls(artifact: dict, recording: dict):
    """``(customer_url, assistant_url)`` when the call has both separate-party
    recordings, else None. Documented fields first (``recording.mono``), the
    presigned fields on the artifact as fallback."""
    mono = recording.get("mono")
    mono = mono if isinstance(mono, dict) else {}
    pairs = (
        (mono.get("customerUrl"), mono.get("assistantUrl")),
        (artifact.get("presignedCustomerUrl"), artifact.get("presignedAssistantUrl")),
    )
    for cust, asst in pairs:
        if isinstance(cust, str) and cust and isinstance(asst, str) and asst:
            return cust, asst
    return None


def _vapi_build_stereo(pair, dest: str, *, timeout: int) -> bool:
    """Download the customer and assistant recordings and write them as one
    stereo WAV (customer = channel 0, assistant = channel 1). False when the
    pair cannot be merged (a URL is refused, the files are not one-channel PCM
    at one sample rate), so the caller falls back to the vendor's stereo file;
    the fallback and its reason go to stderr as one line (query strings, which
    carry the presigned credentials, are left out)."""
    import shutil
    import struct
    import wave

    from . import audioin as _audioin
    from .channels import PairAlignmentError

    tmpdir = tempfile.mkdtemp(prefix="hotato-vapi-")
    try:
        paths = []
        for i, url in enumerate(pair):
            url = _require_url_str(url, "Vapi separate-party recording URL")
            p = os.path.join(tmpdir, f"party{i}.wav")
            _download(url, p, timeout=max(timeout, 120))
            paths.append(p)
        _audioin.interleave_mono_pair(paths[0], paths[1], dest)
        _require_two_channels(dest, "Vapi (customer + assistant recordings)")
        return True
    except (ValueError, OSError, wave.Error, EOFError, struct.error, RuntimeError) as exc:
        reason = exc.reason if isinstance(exc, PairAlignmentError) else str(exc)
        why = " ".join(reason.split()) or type(exc).__name__
        why = re.sub(r"\?[^\s'\"]*", "?...", why)
        print("hotato: could not build stereo from Vapi's separate customer "
              f"and assistant recordings ({why}); using Vapi's stereo file "
              "instead, whose channel order is not documented",
              file=sys.stderr)
        return False
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def capture_vapi(
    *,
    call_id: str,
    api_key: str,
    out_path: Optional[str] = None,
    base_url: str = "https://api.vapi.ai",
    timeout: int = 60,
) -> str:
    """Download a Vapi call's TWO-CHANNEL recording and return the local WAV path.

    API basis (docs.vapi.ai):
      ``GET {base_url}/call/{id}`` with ``Authorization: Bearer <private key>``
      -> the Call object. Vapi documents the stereo file only as "customer +
      assistant on separate channels"; the order is NOT documented. So when the
      call carries the two parties as SEPARATE recordings
      (``artifact.recording.mono.customerUrl`` and ``assistantUrl``, else
      ``artifact.presignedCustomerUrl`` and ``presignedAssistantUrl``), hotato
      downloads both and builds the stereo file itself with the customer
      (caller) on channel 0 and the assistant (agent) on channel 1, so the
      order is known, not guessed. When the separate recordings are absent or cannot
      be merged safely, it uses the vendor's stereo file (``artifact.recording.stereoUrl``,
      else ``artifact.presignedStereoUrl``, then the deprecated
      ``artifact.stereoRecordingUrl`` / ``call.stereoRecordingUrl``), whose
      order is not known: the caller is then taken as the left channel, and the
      result says it was assumed. No SDK required; the only egress is Vapi ->
      your machine.

    Live-verification is on your side: recording must be enabled and the call must
    have ENDED for the stereo artifact to exist.
    """
    # ``telephony`` owns the provider lifecycle URL contract. Capture owns only
    # the provider response -> validated local recording transition.
    from .telephony import provider_lifecycle_url

    call = _require_json_object(
        _http_get_json(
            provider_lifecycle_url(
                "vapi", "get", base_url=base_url, call_id=call_id,
            ),
            headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
            timeout=timeout,
        ),
        f"Vapi call {call_id!r}",
    )
    # artifact / recording are documented objects; a wrong-typed vendor response
    # (a string/list where a dict is expected) must be a clean usage error, not a
    # raw AttributeError on the next ``.get``.
    artifact = _require_json_object(
        call.get("artifact") or {}, f"artifact on Vapi call {call_id!r}"
    )
    recording = _require_json_object(
        artifact.get("recording") or {},
        f"artifact.recording on Vapi call {call_id!r}",
    )
    # Vapi "Get Call": high confidence in the named parties, not in a
    # universal stereoUrl order. Only the file we interleave has a known order.
    pair = _vapi_party_urls(artifact, recording)
    if pair is not None:
        dest = _out_wav(out_path, "hotato-vapi-")
        if _vapi_build_stereo(pair, dest, timeout=timeout):
            return _RecordingPath(dest, 0)
    # Defensive: some payload variants nest a {"url": ...} dict under
    # recording.stereo; read it only when it is actually a dict.
    stereo_obj = recording.get("stereo")
    stereo_obj_url = stereo_obj.get("url") if isinstance(stereo_obj, dict) else None
    # Current shape first, then defensive variants, then the two deprecated
    # legacy shapes.
    url = (
        recording.get("stereoUrl")
        or recording.get("stereoRecordingUrl")
        or stereo_obj_url
        or artifact.get("presignedStereoUrl")
        or artifact.get("stereoRecordingUrl")
        or call.get("stereoRecordingUrl")
    )
    if not url:
        raise ValueError(
            "no stereo recording on this call: looked for the separate "
            "customer and assistant recordings, then "
            "artifact.recording.stereoUrl (current), artifact.presignedStereoUrl, "
            "then the deprecated "
            "artifact.stereoRecordingUrl and call.stereoRecordingUrl. Ensure "
            "recording is enabled and the call has ended; a stereo (2-channel) "
            f"artifact is what Hotato needs ({_MONO_WHY})."
        )
    url = _require_url_str(url, "Vapi stereo recording URL (artifact.recording.stereoUrl)")
    dest = _out_wav(out_path, "hotato-vapi-")

    def _validate_vapi(tmp: str) -> None:
        # Validate on the temp download BEFORE it is published to dest, so a
        # rejected file is deleted and never lands at --out. Fail closed at the
        # capture boundary exactly like retell/twilio: reject the
        # unreadable/corrupt/non-audio (ch is None) case too, not just ch != 2 --
        # the old check let a non-WAV download (e.g. an HTML error body served at
        # the stereo URL) pass silently and returned it as a "valid" recording.
        _require_two_channels(tmp, "Vapi (artifact.recording.stereoUrl)")

    _download(url, dest, timeout=max(timeout, 120), validate=_validate_vapi)
    return dest


# --- Retell: GET /v2/get-call/{id} -> *_multi_channel_url -------------------

def capture_retell(
    *,
    call_id: str,
    api_key: str,
    out_path: Optional[str] = None,
    base_url: str = "https://api.retellai.com",
    timeout: int = 60,
    allow_mono: bool = False,
) -> str:
    """Download a Retell call's TWO-CHANNEL recording and return the local WAV path.

    API basis (verified against docs.retellai.com/api-references/get-call,
    2026-07-06):
      ``GET {base_url}/v2/get-call/{call_id}`` with
      ``Authorization: Bearer <RETELL_API_KEY>`` -> the call object, which
      carries per-party recordings once the call has ended:
        * ``scrubbed_recording_multi_channel_url`` -- each party on its own
          channel, PII scrubbed (preferred),
        * ``recording_multi_channel_url`` -- each party on its own channel,
        * ``recording_url`` -- the plain mono mix.

    We prefer the scrubbed multi-channel file, fall back to the unscrubbed one,
    and validate the download has exactly 2 channels. The plain mono
    ``recording_url`` is rejected unless ``allow_mono=True``: a mono mix cannot
    attribute talk-over to caller vs agent.
    """
    from .telephony import provider_lifecycle_url

    call = _require_json_object(
        _http_get_json(
            provider_lifecycle_url(
                "retell", "get", base_url=base_url, call_id=call_id,
            ),
            headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
            timeout=timeout,
        ),
        f"Retell call {call_id!r}",
    )
    # Retell "Get Call": high confidence in separated parties, not in a
    # guaranteed caller index. A multi-channel URL is not an order marker.
    url = call.get("scrubbed_recording_multi_channel_url") or call.get(
        "recording_multi_channel_url"
    )
    if url:
        url = _require_url_str(url, "Retell recording_multi_channel_url")
        dest = _out_wav(out_path, "hotato-retell-")
        # Validate 2 channels on the temp download BEFORE publishing to dest: a
        # mono/mislabelled multi-channel URL is rejected and deleted, never kept.
        _download(
            url, dest, timeout=max(timeout, 120),
            validate=lambda tmp: _require_two_channels(
                tmp, "Retell (multi-channel recording)"
            ),
        )
        return dest
    mono_url = call.get("recording_url")
    if mono_url:
        mono_url = _require_url_str(mono_url, "Retell recording_url")
        if not allow_mono:
            raise ValueError(
                "this Retell call only exposes the mono recording_url; no "
                "recording_multi_channel_url / scrubbed_recording_multi_channel_url "
                f"is present yet. Hotato will not score it silently: {_MONO_WHY}. "
                "Multi-channel URLs appear after the call ends, on accounts with "
                "call recording enabled. To score the mono mix anyway (degraded, "
                "indicative only), pass --allow-mono (adapter) or set "
                "HOTATO_ALLOW_MONO=1."
            )
        sys.stderr.write(
            "[retell] degraded: downloading the MONO recording_url on your "
            f"explicit --allow-mono; {_MONO_WHY}. Treat results as indicative "
            "only.\n"
        )
        dest = _out_wav(out_path, "hotato-retell-")
        return _download(mono_url, dest, timeout=max(timeout, 120))
    raise ValueError(
        "no recording on this Retell call (no scrubbed_recording_multi_channel_url, "
        "recording_multi_channel_url, or recording_url). Recordings are available "
        "after the call ends, on agents with call recording enabled."
    )


# --- Twilio: dual-channel recording media ---------------------------------

def capture_twilio(
    *,
    recording_sid: str,
    account_sid: str,
    auth_token: str,
    out_path: Optional[str] = None,
    base_url: str = "https://api.twilio.com",
    timeout: int = 60,
    allow_mono: bool = False,
) -> str:
    """Download a Twilio DUAL-CHANNEL recording as WAV and return the local path.

    API basis (verified against twilio.com/docs/voice/api/recording, 2026-07-06):
      ``GET {base}/2010-04-01/Accounts/{AccountSid}/Recordings/{RecordingSid}
      .wav?RequestedChannels=2`` with HTTP Basic auth (AccountSid:AuthToken).
      Appending ``?RequestedChannels=2`` to the media URL is the documented way
      to request the dual-channel file. When the dual-channel format is not
      available, Twilio returns ``400 Bad Request``; the documented fallback is
      to re-request with ``RequestedChannels=1`` (mono), which we do only on
      your explicit ``allow_mono=True``. We validate the download has exactly
      2 channels.

    Channel order: Twilio's recording page (twilio.com/docs/voice/api/recording)
    says a two-party dual-channel file holds each call leg in a separate
    channel; it states the order only for conferences (first channel = the
    first participant to join with recording enabled, second = everyone else).
    A call leg is not a role. The caller is taken as the left channel, and the
    result says it was assumed; if it is on the right, pass
    ``--caller-channel right``.

    Two-party recordings are stored dual-channel by default; the create-time
    paths that request it explicitly are ``RecordingChannels=dual`` on the REST
    API and ``<Dial record="record-from-answer-dual">``. The ``<Record>`` verb
    records one channel only, so it never yields a 2-channel file.
    """
    token = base64.b64encode(f"{account_sid}:{auth_token}".encode()).decode()
    auth = {"Authorization": f"Basic {token}"}
    # Twilio "Recording resource" (high confidence): conference track 1
    # is the first participant; a leg or join order does not label a caller.
    media_base = (
        f"{base_url.rstrip('/')}/2010-04-01/Accounts/{account_sid}"
        f"/Recordings/{recording_sid}.wav"
    )
    dest = _out_wav(out_path, "hotato-twilio-")
    try:
        # Validate 2 channels on the temp download BEFORE publishing to dest, so
        # a 200-OK-but-mono media response is rejected and deleted, never kept.
        _download(
            media_base + "?RequestedChannels=2", dest, headers=auth,
            timeout=max(timeout, 120),
            validate=lambda tmp: _require_two_channels(
                tmp, "Twilio (RequestedChannels=2 media)"
            ),
        )
    except _HTTPStatusError as exc:
        if exc.code != 400:
            raise
        if not allow_mono:
            raise ValueError(
                f"Twilio returned 400 for recording {recording_sid} with "
                "RequestedChannels=2: the dual-channel format is not available, "
                f"so this recording is a mono mix and {_MONO_WHY}. Re-record "
                "with RecordingChannels=dual (REST) or "
                '<Dial record="record-from-answer-dual"> (TwiML) for a valid '
                "score; the <Record> verb records one channel only. "
                "To score the mono mix anyway (degraded, indicative only), pass "
                "--allow-mono (adapter) or set HOTATO_ALLOW_MONO=1."
            ) from exc
        sys.stderr.write(
            "[twilio] degraded: dual-channel media unavailable (HTTP 400); "
            f"downloading the MONO mix on your explicit --allow-mono; {_MONO_WHY}. "
            "Treat results as indicative only.\n"
        )
        return _download(
            media_base + "?RequestedChannels=1", dest, headers=auth,
            timeout=max(timeout, 120),
        )
    # The 2-channel download was already validated on its temp file inside
    # _download (validate-before-publish); dest holds a verified 2-channel WAV.
    return dest


# --- dispatcher used by the adapters + CLI --------------------------------

def capture(stack: str, **kwargs) -> str:
    """Fetch/produce a two-channel WAV for ``stack`` and return its local path.

    Only the HTTP-fetch stacks (vapi, retell, twilio) capture directly here.
    LiveKit and Pipecat live capture run inside your infra (see
    ``setup``/``adapters``); for those, score the file your infra produced with
    ``score()`` / ``score_two_channel()``.
    """
    stack = stack.strip().lower()
    if stack == "vapi":
        return capture_vapi(**kwargs)
    if stack == "retell":
        return capture_retell(**kwargs)
    if stack == "twilio":
        return capture_twilio(**kwargs)
    raise ValueError(
        f"stack {stack!r} has no direct fetch. Run `hotato connect --setup {stack}` "
        "for the recording scaffold, then score the resulting WAV with "
        "`hotato check FILE`."
    )


# --- setup scaffolds (copy-paste recording config per runtime) ------------

_LIVEKIT_EGRESS_TEMPLATE = '''\
LiveKit Agents -- two lines in your agent's entrypoint, nothing to export or
convert. hotato reads LiveKit's own two-channel session recording (the caller
on channel 0, the agent's played audio on channel 1) and writes the
turn-taking report when the session ends.

    pip install 'hotato[livekit]'

    from hotato.integrations.livekit import RECORD_AUDIO_ONLY
    from hotato.integrations.livekit_reporter import HotatoReporter

    async def entrypoint(ctx: JobContext):
        session = AgentSession(stt=..., llm=..., tts=..., vad=...)
        HotatoReporter(out_dir="hotato-output").attach(session, ctx)   # added
        await session.start(agent=MyAgent(), room=ctx.room,
                            record=RECORD_AUDIO_ONLY)                  # added

In a pytest of your agent, one line at the end of the audio test instead:

    from hotato.integrations.livekit import RECORD_AUDIO_ONLY, assert_turn_taking
    await session.start(agent=MyAgent(), room=room, record=RECORD_AUDIO_ONLY)
    ...                                              # the conversation
    await assert_turn_taking(session, max_dead_air_sec=4.0)

Then open the recording and turn a bad moment into a test:

    hotato check hotato-output/livekit-*/livekit-*.wav
    hotato pin <id printed by check>
    hotato prove --contracts contracts

To replay the pinned caller against the agent itself (so a fix turns the gate
green), add --replay-agent 'livekit:ws://127.0.0.1:7880' (a running LiveKit
Agents worker) or 'cmd:<a command that speaks hotato.replay.v1>' (docs/REPLAY.md).
If your agent cannot be reached that way, the frozen re-score is all prove can do.

Guides: docs/livekit-reporter.md, docs/integrations-pipecat-livekit.md.
'''

_PIPECAT_PROCESSOR_TEMPLATE = '''\
Pipecat -- one observer on your pipeline task, no audio tap to wire
and no WAV to write. hotato records the user on channel 0 and the bot on
channel 1 on one timeline and writes the turn-taking report when the call ends.

    pip install 'hotato[pipecat]'

    from hotato.integrations.pipecat_observer import HotatoObserver

    worker = PipelineWorker(pipeline,
                            observers=[HotatoObserver(out_dir="hotato-output")])
    await runner.run(worker)

(Before Pipecat 1.3 the worker is called PipelineTask; the observers argument
is the same.) In a Pipecat Evals test, one line around the run instead:

    from hotato.integrations.pipecat import turn_taking
    with turn_taking(max_dead_air_sec=4.0):          # the added line
        ...                                          # run the eval

Then open the recording and turn a bad moment into a test:

    hotato check hotato-output/pipecat-*/session.wav
    hotato pin <id printed by check>
    hotato prove --contracts contracts

To replay the pinned caller against the bot itself (so a fix turns the gate
green), add --replay-agent 'pipecat:ws://127.0.0.1:8765' (a bot on a WebSocket
transport with ProtobufFrameSerializer) or 'cmd:<a command that speaks
hotato.replay.v1>' (docs/REPLAY.md). If your bot cannot be reached that way,
the frozen re-score is all prove can do.

Guides: docs/pipecat-observer.md, docs/integrations-pipecat-livekit.md.
'''

_VAPI_SETUP_TEMPLATE = '''\
Vapi -- a stereo (2-channel) recording is produced for recorded calls; you only
need the call id + your private API key. Near-zero friction: no SDK, no export step.

    1. Enable recording on your assistant/call (the stereo artifact puts the
       customer and the assistant on separate channels; Vapi does not document
       which is which, so hotato builds the file from the two separate
       recordings when the call has them, and reports the mapping it used).
    2. After the call ENDS, grab its call id (dashboard, or the end-of-call webhook).
    3. Score it:
         export VAPI_API_KEY=YOUR_API_KEY
         hotato scan --from vapi --call-id CALL_ID

Under the hood: GET https://api.vapi.ai/call/<id> -> the separate customer and
assistant recordings (artifact.recording.mono, else the presigned fields), merged
here with the customer on channel 0; else artifact.recording.stereoUrl (a
2-channel WAV whose order Vapi does not document), artifact.presignedStereoUrl,
or the deprecated artifact.stereoRecordingUrl / call.stereoRecordingUrl
-> scored offline. The only network egress is the direct download from Vapi to
your machine; your audio is never sent anywhere else.
API basis: docs.vapi.ai.
'''

_TWILIO_SETUP_TEMPLATE = '''\
Twilio -- record DUAL-CHANNEL so caller and agent land on separate channels.

    1. Two-party recordings are stored dual-channel by default; to request it
       explicitly at creation (<Record> records one channel only):
         <Dial record="record-from-answer-dual">         (TwiML Dial)
         RecordingChannels=dual                          (REST create-recording)
    2. After the recording completes, grab its Recording SID (RE...).
    3. Score it:
         export TWILIO_ACCOUNT_SID=AC...  TWILIO_AUTH_TOKEN=...
         hotato scan --from twilio

Under the hood: GET .../Accounts/<sid>/Recordings/<RE...>.wav?RequestedChannels=2
(HTTP Basic auth; appending ?RequestedChannels=2 is the documented way to request
the dual-channel file) -> a 2-channel WAV, validated and scored offline. When the
dual-channel format is not available Twilio returns 400 Bad Request; Hotato then
stops with a clear message (the recording is mono and cannot attribute talk-over)
unless you opt into the degraded mono path with --allow-mono / HOTATO_ALLOW_MONO=1.

Channel order: Twilio documents that a two-party dual-channel file keeps each
call leg on its own channel, but states the order only for CONFERENCE recordings
(first channel = the first participant to join with recording enabled, second =
everyone else; twilio.com/docs/voice/api/recording). Check which leg is the
caller and add --caller-channel left or --caller-channel right. Only group
calls with the same order.
API basis verified against twilio.com/docs/voice/api/recording, 2026-07-06.
'''

_RETELL_SETUP_TEMPLATE = '''\
Retell -- multi-channel recording export is built in; you only need the call id
plus your API key. No SDK, no export step.

    1. Enable call recording on your agent. Retell then exposes per-party
       recordings on the call object after the call ends.
    2. Grab the call id (dashboard, or the call webhook payload).
    3. Score it:
         export RETELL_API_KEY=YOUR_API_KEY
         hotato scan --from retell --call-id CALL_ID

Under the hood: GET https://api.retellai.com/v2/get-call/<call-id> (Bearer auth)
-> scrubbed_recording_multi_channel_url (PII scrubbed, preferred) or
recording_multi_channel_url (each party on its own channel) -> a 2-channel WAV,
validated and scored offline. The only network egress is the direct download
from Retell to your machine.

The plain recording_url is a mono mix: it cannot attribute talk-over to caller
vs agent, so Hotato rejects it by default. To score it anyway (degraded,
indicative only) pass --allow-mono (adapter) or set HOTATO_ALLOW_MONO=1.
API basis verified against docs.retellai.com/api-references/get-call, 2026-07-06.
'''

_TELNYX_SETUP_TEMPLATE = '''\
Telnyx -- record DUAL-CHANNEL WAV so caller and agent land on separate channels.

    1. Turn on dual-channel WAV recording (TeXML <Record> defaults to mp3):
         POST /v2/calls/<call_control_id>/actions/record_start
           {"format": "wav", "channels": "dual"}             (Call Control)
         <Record channels="dual" format="wav"/>               (TeXML)
    2. After the recording completes, it is listed by GET /v2/recordings.
    3. Score it:
         export TELNYX_API_KEY=YOUR_API_KEY
         hotato scan --from telnyx

Under the hood: GET https://api.telnyx.com/v2/recordings/<id> (Bearer auth)
-> download_urls.wav -> a 2-channel WAV, validated and scored offline. A
recording whose channels field says single, or a WAV without two channels,
is refused unless you opt into the degraded mono path with --allow-mono /
HOTATO_ALLOW_MONO=1. The only network egress is the direct download from
Telnyx to your machine.

Channel order: Telnyx documents the first call leg on channel A and the
other legs on channel B. Check which leg is the caller and add
--caller-channel left or --caller-channel right.
API basis: developers.telnyx.com/api/call-control/start-call-record and
developers.telnyx.com/docs/voice/programmable-voice/texml-verbs/record.
'''

_BLAND_SETUP_TEMPLATE = '''\
Bland -- turn recording on when you send the call. The recording is MONO: one
mixed track with no per-party channel, so it cannot attribute talk-over to
caller vs agent. Hotato scores it only behind --allow-mono /
HOTATO_ALLOW_MONO=1, and the results are indicative only.

Under the hood: GET https://api.bland.ai/v1/calls/<call-id> (authorization
header) -> recording_url -> downloaded and scored offline. The only network
egress is the direct download from Bland to your machine.
API basis: docs.bland.ai/api-v1/post/calls (record) and
docs.bland.ai/api-v1/get/calls-id (recording_url).

    1. Ask Bland to record the call (no recording_url exists without it):
         POST https://api.bland.ai/v1/calls
           {"phone_number": "...", "task": "...", "record": true}   (Send Call)
    2. After the call ENDS, its recording_url is on the call object.
    3. Score it:
         export BLAND_API_KEY=YOUR_API_KEY
         hotato scan --from bland --allow-mono
'''

_CARTESIA_SETUP_TEMPLATE = '''\
Cartesia -- every connected agent call is saved with a recording (unless zero
data retention is on), so there is no recording switch to turn on. Hotato
treats the recording as MONO because its channel layout is unconfirmed: it
cannot attribute talk-over to caller vs agent, so Hotato scores it only
behind --allow-mono / HOTATO_ALLOW_MONO=1, and the results are indicative
only.

Under the hood: GET https://api.cartesia.ai/agents/calls?agent_id=<agent-id>
(Bearer auth, Cartesia-Version header) lists an agent's calls, then
GET https://api.cartesia.ai/agents/calls/<call-id>/audio downloads the WAV
recording of an ended call; it is scored offline. The only network egress is
the direct download from Cartesia to your machine.
API basis: docs.cartesia.ai/agents/transcripts-and-recordings.

    1. Make a call with your Cartesia agent and let it end; the recording is
       saved with the call (Playground Calls page, or the Calls API above).
    2. Listing calls needs your agent id as well as your API key.
    3. Score it:
         export CARTESIA_API_KEY=YOUR_API_KEY  CARTESIA_AGENT_ID=YOUR_AGENT_ID
         hotato scan --from cartesia --allow-mono
'''

_ELEVENLABS_SETUP_TEMPLATE = '''\
ElevenLabs -- keep conversation audio on the agent. The recording is MONO: one
combined track of both parties with no per-party channel, so it
cannot attribute talk-over to caller vs agent. Hotato scores it only behind
--allow-mono / HOTATO_ALLOW_MONO=1, and the results are indicative only.

Under the hood: GET https://api.elevenlabs.io/v1/convai/conversations lists
conversations, then GET .../v1/convai/conversations/<id>/audio (xi-api-key
header) downloads an MP3, which is scored offline (needs ffmpeg). It also
fetches each conversation's transcript and metadata (GET
.../v1/convai/conversations/<id>) and saves them beside the audio as
<audio>.call.json (<audio> is the audio name without its extension). The only
network egress is these requests from your machine to ElevenLabs.

    1. Set the agent to record the conversation (check that it is on):
         PATCH https://api.elevenlabs.io/v1/convai/agents/<agent-id>
           {"platform_settings": {"privacy": {"record_voice": true}}}
    2. Check the settings that remove audio, in the same privacy object:
         delete_audio         leave false; true deletes the audio
         retention_days       how long conversations are kept (-1: no limit)
         zero_retention_mode  leave false; true stores no PII data
    3. Have a conversation with the agent and let it end.
    4. Score it (ELEVENLABS_AGENT_ID is optional: it limits the scan to one
       agent):
         export ELEVENLABS_API_KEY=YOUR_API_KEY
         hotato scan --from elevenlabs --allow-mono
'''

_SYNTHFLOW_SETUP_TEMPLATE = '''\
Synthflow -- turn on Save Recordings for the agent. The recording is treated as
MONO: Synthflow documents no dual-channel option, so it cannot attribute
talk-over to caller vs agent. Hotato scores it only behind --allow-mono /
HOTATO_ALLOW_MONO=1, and the results are indicative only.

Under the hood: GET https://api.synthflow.ai/v2/calls?model_id=<agent-id>
(Bearer auth) lists an agent's calls, then GET
.../v2/calls/<call-id>/recording?format=json gives a signed download link ->
downloaded and scored offline. The only network egress is these requests from
your machine to Synthflow and to the host of that link. An MP3 needs ffmpeg.
API basis: docs.synthflow.ai/security-and-compliance (Save Recordings) and
docs.synthflow.ai/recording-links (the recording endpoint).

    1. Set the agent to record: Save Recordings under Security & Compliance in
       the agent editor, or through the API:
         PUT https://api.synthflow.ai/v2/assistants/<agent-id>
           {"is_recording": true}
       It applies to new calls only. With "Limit Data Retention to 30 days"
       on, recording links are blanked 30 days after a call ends.
    2. Have a call with the agent and let it end.
    3. Listing calls needs SYNTHFLOW_MODEL_ID as well as the API key. It is the
       agent ID on the agent's page in the Synthflow dashboard.
    4. Score it:
         export SYNTHFLOW_API_KEY=YOUR_API_KEY  SYNTHFLOW_MODEL_ID=YOUR_AGENT_ID
         hotato scan --from synthflow --allow-mono
'''

_PLIVO_SETUP_TEMPLATE = '''\
Plivo -- turn recording on in the XML your answer_url returns. Plivo records
stereo by default, each party on its own channel, but does not document which
channel is the caller. Hotato therefore reads Plivo recordings as mixed audio:
it cannot attribute talk-over to caller vs agent, scores them only behind
--allow-mono / HOTATO_ALLOW_MONO=1, and the results are indicative only.

Under the hood: hotato lists the account's recordings with the Plivo Recording
API and downloads each recording_url, which is scored offline. The only network
egress is the direct download from Plivo to your machine.
API basis: plivo.com/docs/voice/xml/record and
plivo.com/docs/voice/xml/record/record-complete-session.

    1. Record the whole call: put <Record> first in the answer XML, before the
       elements that run the call (<Dial>, <Speak>, <Stream>, ...):
         <Response>
           <Record recordSession="true" maxLength="3600" fileFormat="wav"/>
           ...
         </Response>
       maxLength is in seconds and defaults to 60: set it above your longest
       call, or the recording stops early.
    2. Make a call and let it end.
    3. Score it:
         export PLIVO_AUTH_ID=YOUR_AUTH_ID  PLIVO_AUTH_TOKEN=YOUR_AUTH_TOKEN
         hotato scan --from plivo --allow-mono
'''

_DAILY_SETUP_TEMPLATE = '''\
Daily -- turn on cloud recording for the room. Daily's cloud recording is the
mixed audio of the room, so hotato cannot tell who talked over whom: it reads
the file as mixed audio, downloads and scores it only behind --allow-mono /
HOTATO_ALLOW_MONO=1, and the results are indicative only. The recording is an
MP4/M4A, so ffmpeg is needed to read it.

hotato refuses a raw-tracks recording. To get caller/agent attribution, export
a two-channel WAV with the caller on the left and the agent on the right, then
run:
         hotato check call.wav

Under the hood: GET https://api.daily.co/v1/recordings lists the account's
recordings (Bearer auth), then GET /recordings/<id>/access-link downloads the
mixed cloud recording, which is scored offline. The only network egress is
these requests from your machine to Daily and to the access-link host.
API basis: docs.daily.co/docs/guides/features/recording.

    1. Allow cloud recording on the room or the meeting token: set
       enable_recording to "cloud" (or "cloud-audio-only"). Daily's REST API
       accepts:
         POST https://api.daily.co/v1/rooms
         {"properties": {"enable_recording": "cloud"}}
       Setting enable_recording only allows a recording; it does not start one.
    2. Start the recording: call startRecording() in the call, or set
       start_cloud_recording on the meeting token, which starts it when the
       holder joins.
    3. Make a call and let it end.
    4. Score it:
         export DAILY_API_KEY=YOUR_API_KEY
         hotato scan --from daily --allow-mono
'''

_KORE_SETUP_TEMPLATE = '''\
Kore.ai -- enable call recording on your Kore.ai Agent Platform project.
hotato takes the recording file Kore.ai labels mixed, or otherwise the first
file with an address that is not a single caller or agent track. On mixed
audio hotato cannot tell who talked over whom, so --allow-mono /
HOTATO_ALLOW_MONO=1 permits the download and scoring, and the results are
indicative only. Each session's transcript is also saved beside the audio.

Under the hood: hotato sends your project API key in the x-api-key header to
https://agents.kore.ai (or KORE_BASE_URL) to list voice sessions
(conversation-history, needs analytics:read), fetch transcripts
(session:read), and fetch recordings (recordings.read), then downloads the
recording media URL directly and scores it offline. The only network egress is
these requests from your machine to your Kore.ai host.
API basis: docs.kore.ai/agent-platform/sessions and
docs.kore.ai/agent-platform/api-reference/recording-overview.

    1. Turn on call recording in Kore.ai Agent Platform: ask a workspace admin
       to enable call recording for the workspace, then open
       Project -> Settings -> Recording and turn on Enable call recording.
    2. Create a project-bound platform API key with the analytics:read,
       session:read and recordings.read scopes, and note your project ID.
    3. Make a voice call and let it end.
    4. Score it (set KORE_BASE_URL too if your platform uses another https
       host instead of https://agents.kore.ai):
         export KORE_API_KEY=YOUR_API_KEY  KORE_PROJECT_ID=YOUR_PROJECT_ID
         hotato scan --from kore --allow-mono
'''

_SETUP = {
    "vapi": _VAPI_SETUP_TEMPLATE,
    "twilio": _TWILIO_SETUP_TEMPLATE,
    "livekit": _LIVEKIT_EGRESS_TEMPLATE,
    "pipecat": _PIPECAT_PROCESSOR_TEMPLATE,
    "retell": _RETELL_SETUP_TEMPLATE,
    "telnyx": _TELNYX_SETUP_TEMPLATE,
    "bland": _BLAND_SETUP_TEMPLATE,
    "cartesia": _CARTESIA_SETUP_TEMPLATE,
    "elevenlabs": _ELEVENLABS_SETUP_TEMPLATE,
    "synthflow": _SYNTHFLOW_SETUP_TEMPLATE,
    "plivo": _PLIVO_SETUP_TEMPLATE,
    "daily": _DAILY_SETUP_TEMPLATE,
    "kore": _KORE_SETUP_TEMPLATE,
}


def setup_text(stack: str) -> str:
    """Return the copy-paste recording scaffold for ``stack``."""
    stack = stack.strip().lower()
    if stack not in _SETUP:
        raise ValueError(
            f"unknown stack {stack!r}; choose one of {', '.join(SETUP_STACKS)}")
    return _SETUP[stack]


# --- orchestration the CLI calls ------------------------------------------

def run_setup(stack: str) -> int:
    text = setup_text(stack)
    print(text, end="" if text.endswith("\n") else "\n")
    return 0


def run_capture(
    stack: str,
    *,
    demo: bool = False,
    stereo: Optional[str] = None,
    caller: Optional[str] = None,
    agent: Optional[str] = None,
    aligned: bool = False,
    onset: Optional[float] = None,
    expect: str = "yield",
    caller_channel: Optional[int] = None,
    agent_channel: Optional[int] = None,
    call_id: Optional[str] = None,
    api_key: Optional[str] = None,
    recording_sid: Optional[str] = None,
    account_sid: Optional[str] = None,
    auth_token: Optional[str] = None,
    allow_mono: bool = False,
    out: Optional[str] = None,
    fmt: str = "text",
) -> int:
    """Resolve a two-channel recording for ``stack`` and print its scored verdict.

    Resolution order: --demo, then an already-captured file (--stereo, or
    --caller/--agent), then a live per-stack fetch (vapi/retell/twilio). LiveKit
    and Pipecat have no direct fetch here (see ``setup``); pass the file your
    infra produced via --stereo / --caller+--agent.

    ``allow_mono`` (or env HOTATO_ALLOW_MONO=1) opts into the degraded mono path
    on retell/twilio when no 2-channel media exists; default is a clean rejection.
    """
    stack = (stack or "").strip().lower()
    if stack not in CAPTURE_STACKS:
        raise ValueError(
            f"unknown stack {stack!r}; choose one of {', '.join(CAPTURE_STACKS)}"
        )

    if demo:
        return _demo(stack, fmt)

    if stereo:
        env = score(
            stereo, stack=stack, onset_sec=onset, expect=expect,
            caller_channel=caller_channel, agent_channel=agent_channel,
        )
        return report(env, fmt)

    if caller and agent:
        env = score_two_channel(caller, agent, stack=stack, onset_sec=onset,
                                expect=expect, aligned=aligned)
        return report(env, fmt)

    allow_mono = allow_mono or _env_allow_mono()

    if stack == "vapi":
        if not call_id:
            raise ValueError(
                "vapi capture needs --call-id (of an ended, recorded call), plus "
                "--api-key or VAPI_API_KEY. Try `hotato connect --setup vapi`, or "
                "`hotato scan --from vapi --demo`, or score an existing "
                "2-channel WAV with --stereo."
            )
        key = api_key or os.environ.get("VAPI_API_KEY")
        if not key:
            raise ValueError(
                "vapi capture needs your private API key: pass --api-key or set "
                "VAPI_API_KEY."
            )
        path = capture_vapi(call_id=call_id, api_key=key, out_path=out)
        sys.stderr.write(f"[vapi] downloaded stereo recording -> {path}\n")
        env = score(
            path, stack="vapi", onset_sec=onset, expect=expect,
            caller_channel=caller_channel, agent_channel=agent_channel,
        )
        return report(env, fmt)

    if stack == "retell":
        if not call_id:
            raise ValueError(
                "retell capture needs --call-id (of an ended, recorded call), plus "
                "--api-key or RETELL_API_KEY. Try `hotato connect --setup retell`, or "
                "`hotato scan --from retell --demo`, or score an existing "
                "2-channel WAV with --stereo."
            )
        key = api_key or os.environ.get("RETELL_API_KEY")
        if not key:
            raise ValueError(
                "retell capture needs your API key: pass --api-key or set "
                "RETELL_API_KEY."
            )
        path = capture_retell(
            call_id=call_id, api_key=key, out_path=out, allow_mono=allow_mono
        )
        sys.stderr.write(f"[retell] downloaded recording -> {path}\n")
        env = _score_capture(
            "retell", path, onset=onset, expect=expect,
            caller_channel=caller_channel, agent_channel=agent_channel,
        )
        return report(env, fmt)

    if stack == "twilio":
        if not recording_sid:
            raise ValueError(
                "twilio capture needs --recording-sid (RE...) of a DUAL-CHANNEL "
                "recording, plus --account-sid/--auth-token or TWILIO_ACCOUNT_SID/"
                "TWILIO_AUTH_TOKEN. Try `hotato connect --setup twilio`, or "
                "`hotato scan --from twilio --demo`."
            )
        sid = account_sid or os.environ.get("TWILIO_ACCOUNT_SID")
        tok = auth_token or os.environ.get("TWILIO_AUTH_TOKEN")
        if not (sid and tok):
            raise ValueError(
                "twilio capture needs credentials: pass --account-sid/--auth-token "
                "or set TWILIO_ACCOUNT_SID/TWILIO_AUTH_TOKEN."
            )
        path = capture_twilio(
            recording_sid=recording_sid, account_sid=sid, auth_token=tok,
            out_path=out, allow_mono=allow_mono,
        )
        sys.stderr.write(f"[twilio] downloaded recording -> {path}\n")
        env = _score_capture(
            "twilio", path, onset=onset, expect=expect,
            caller_channel=caller_channel, agent_channel=agent_channel,
        )
        return report(env, fmt)

    if stack in MONO_STACKS:
        ident = call_id or recording_sid
        if not ident:
            raise ValueError(
                f"{stack} capture needs --call-id (the recording id from "
                f"`hotato scan --from {stack}` or your {stack} dashboard), plus "
                f"--api-key or {CONNECT_SPECS[stack]['env']['api_key']}. {stack} "
                "recordings are mono/mixed, so scoring is degraded and needs "
                "--allow-mono."
            )
        key = api_key or os.environ.get(CONNECT_SPECS[stack]["env"]["api_key"])
        if not key:
            raise ValueError(
                f"{stack} capture needs your API key: pass --api-key or set "
                f"{CONNECT_SPECS[stack]['env']['api_key']}."
            )
        if not allow_mono:
            raise ValueError(
                f"{stack} exposes only a mono/mixed recording; {_MONO_WHY}. To "
                "score it anyway (degraded, indicative only) pass --allow-mono "
                "or set HOTATO_ALLOW_MONO=1."
            )
        path = fetch_one(stack, ident, {"api_key": key}, out, allow_mono=True)
        sys.stderr.write(f"[{stack}] downloaded recording -> {path}\n")
        env = _score_capture(
            stack, path, onset=onset, expect=expect,
            caller_channel=caller_channel, agent_channel=agent_channel,
        )
        return report(env, fmt)

    if stack in PLATFORM_MODULES:
        ident = call_id or recording_sid
        if not ident:
            raise ValueError(
                f"{stack} capture needs --call-id (an id from `hotato scan --from "
                f"{stack}` or your {stack} console) and credentials "
                f"({', '.join(CONNECT_SPECS[stack]['env'][f] for f in CONNECT_SPECS[stack]['fields'])}"
                f") or `hotato connect {stack}`.")
        creds = resolve_creds(stack, _overrides_from(api_key, account_sid, auth_token))
        dual = STACK_CHANNELS.get(stack) == "dual"
        if not dual and not allow_mono:
            raise ValueError(
                f"{stack} does not document which party is on which channel, so "
                f"its recording is treated as mono/mixed; {_MONO_WHY}. To score it "
                "anyway (degraded, indicative only) pass --allow-mono or set "
                "HOTATO_ALLOW_MONO=1.")
        path = fetch_one(stack, ident, creds, out, allow_mono=allow_mono)
        sys.stderr.write(f"[{stack}] downloaded recording -> {path}\n")
        env = _score_capture(
            stack, path, onset=onset, expect=expect,
            caller_channel=caller_channel, agent_channel=agent_channel,
        )
        return report(env, fmt)

    # livekit / pipecat: no direct fetch -- point at setup + the file path.
    hint = {
        "livekit": (
            "LiveKit capture runs in YOUR agent: `hotato connect --setup livekit` "
            "prints the two lines (HotatoReporter) that record each session. "
            "To score a recording you already have:\n"
            "  hotato check session.wav"
        ),
        "pipecat": (
            "Pipecat capture runs INSIDE your pipeline: `hotato connect --setup "
            "pipecat` prints the one observer (HotatoObserver) that records "
            "each call. To score a recording you already have:\n"
            "  hotato check captured.wav"
        ),
    }[stack]
    raise ValueError(hint)


def _score_capture(
    stack: str,
    path: str,
    *,
    onset: Optional[float],
    expect: str,
    caller_channel: Optional[int],
    agent_channel: Optional[int],
) -> dict:
    """Score a fetched capture, honestly gated on the STACK's verified channel
    status -- not merely on how many channels the download happens to have.

    A confident dual-channel verdict is produced ONLY for stacks whose separated
    (2-channel) recording the integration spec confirms verbatim
    (``DUAL_PULL_STACKS`` = vapi / twilio / retell). For every other stack --
    the spec-confirmed mono ones AND cartesia, whose channel order the spec
    marks [unclear] and never verified -- the download is scored degraded /
    indicative only, even if it happens to arrive with 2 channels, because we
    cannot trust which channel carries which party. A mono file from ANY stack
    is likewise degraded. In every degraded case a single channel stands in for
    both parties, so talk-over is not attributable, and we say so loudly."""
    nch = _wav_channels(path)
    trusted_dual = stack in DUAL_PULL_STACKS and nch == 2
    if not trusted_dual:
        if nch == 1:
            why = "mono file"
        else:
            why = (f"{nch}-channel file, but this stack's channel separation is "
                   "not spec-verified")
        sys.stderr.write(
            f"[{stack}] degraded: {why}, scoring WITHOUT party attribution (a "
            "single channel stands in for both parties). Treat results as "
            "indicative only.\n"
        )
        return score_two_channel(path, path, stack=stack, onset_sec=onset, expect=expect)
    return score(
        path, stack=stack, onset_sec=onset, expect=expect,
        caller_channel=caller_channel, agent_channel=agent_channel,
    )


# internal alias so run_capture(demo=True) doesn't shadow the public demo()
_demo = demo


# ==========================================================================
# connect -> pull -> sweep: list recent calls, bulk-fetch, then analyze.
#
# Every list/fetch endpoint below is used EXACTLY as the platform's own
# documentation gave it on 7 July 2026 (Retell's list step uses its
# later-documented POST /v3/list-calls). Where a platform is
# capture-in-your-infra (LiveKit, Pipecat) or webhook-push-only (Regal), no
# endpoint is fabricated -- the honest fallback + limitation is documented in
# docs/ADAPTER-STATUS.md and surfaced as a clean error here.
#
# Platform payloads are DATA, never instructions: parsing only reads documented
# id / URL / timestamp fields and downloads the vendor's own recording URL. A
# malformed payload raises a clean ValueError (CLI exit 2); nothing in a payload
# is ever executed or acted on beyond fetching the recording it points to.
# ==========================================================================

def _iso(epoch: float) -> str:
    """UTC epoch seconds -> an ISO8601 'Z' timestamp (Vapi createdAtGt)."""
    import datetime

    return datetime.datetime.utcfromtimestamp(epoch).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ymd(epoch: float) -> str:
    """UTC epoch seconds -> YYYY-MM-DD (Twilio DateCreated filter)."""
    import datetime

    return datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc).strftime("%Y-%m-%d")


_YEAR_1 = -62135596800.0     # 0001-01-01 UTC, the first date Python can write


def short_repr(value) -> str:
    """``value`` as an error message repeats it: a very long one is cut."""
    text = str(value)
    return repr(text if len(text) <= 40 else text[:37] + "...")


def since_epoch(spec: Optional[str]) -> Optional[float]:
    """Parse a ``--since`` window (e.g. ``7d``, ``12h``, ``30m``, ``2w``) into an
    absolute UTC epoch-seconds cutoff, or ``None`` when unset. Raises a clean
    ValueError on a malformed value."""
    if not spec:
        return None
    import time

    # up to nine digits, then the unit; no pattern, so a long text costs no more than its length
    text = spec.strip().lower()
    digits = text[:-1].rstrip()
    mult = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}.get(text[-1:])
    if mult and len(digits) <= 9 and digits.isdecimal():
        cutoff = time.time() - int(digits) * mult
        if cutoff >= _YEAR_1:
            return cutoff
    raise ValueError(
        f"--since {short_repr(spec)} is not a duration; use e.g. 7d, 12h, 30m, 2w "
        "(s=seconds, m=minutes, h=hours, d=days, w=weeks)."
    )


_ISO_FRACTION = re.compile(r"(T\d{2}:\d{2}:\d{2})\.(\d+)")


def _iso_for_fromisoformat(s: str) -> str:
    """Normalise an ISO8601 string to the subset ``datetime.fromisoformat``
    reads on every supported Python. Before 3.11 it rejects a trailing ``Z``
    and any fraction that is not exactly 3 or 6 digits (``10:00:03.5``), so
    map ``Z`` to ``+00:00`` and pad/truncate the fraction to microseconds."""
    if s[-1:] in ("Z", "z"):
        s = s[:-1] + "+00:00"
    return _ISO_FRACTION.sub(
        lambda m: f"{m.group(1)}.{m.group(2)[:6].ljust(6, '0')}", s, count=1)


def _as_epoch(value) -> Optional[float]:
    """Best-effort parse of a vendor timestamp (unix seconds, unix millis, or an
    ISO8601 string) into epoch seconds; ``None`` when it cannot be read. Used
    only to sort/filter listings, so an unreadable value degrades to 'unknown'
    rather than failing the whole pull."""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        v = float(value)
        return v / 1000.0 if v > 1e12 else v
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        try:
            return float(s) / (1000.0 if float(s) > 1e12 else 1.0)
        except ValueError:
            pass
        try:
            import datetime

            return datetime.datetime.fromisoformat(_iso_for_fromisoformat(s)).timestamp()
        except ValueError:
            return None
    return None


def _safe_id(ident: str) -> str:
    """A filesystem-safe token for a call id, so the pull filename is stable and
    never escapes the output directory."""
    keep = "".join(ch if (ch.isalnum() or ch in "-_.") else "_" for ch in str(ident))
    return keep[:120] or "call"


def _bad_payload(stack: str, what: str) -> "ValueError":
    return ValueError(
        f"{stack} list response did not contain the documented {what}; the "
        "payload shape does not match the verified API. Nothing was fetched."
    )


def _page_limit_note(stack: str, pages: int, calls: int) -> None:
    """Say that a list ends at hotato's own page limit. A note, not an error: the
    calls already read are good, and an error would end a running monitor."""
    sys.stderr.write(f"note: stopped reading the {stack} list after {pages} pages "
                     f"({calls} calls found). Calls may be missing from it.\n")


# --- per-platform LIST-RECENT-CALLS (verified endpoints only) --------------

def _list_vapi(creds, since, limit):
    # GET https://api.vapi.ai/call  (params: limit, createdAtGt) -> JSON array
    # of Call objects, each with `id` and `createdAt`. (spec: Vapi list_calls)
    from urllib.parse import urlencode

    params = {"limit": str(limit)}
    if since is not None:
        params["createdAtGt"] = _iso(since)
    arr = _http_get_json(
        f"https://api.vapi.ai/call?{urlencode(params)}",
        headers={"Authorization": f"Bearer {creds['api_key']}",
                 "Accept": "application/json"},
    )
    if not isinstance(arr, list):
        raise _bad_payload("vapi", "JSON array of Call objects")
    out = []
    for c in arr:
        if isinstance(c, dict) and c.get("id"):
            item = {"id": str(c["id"]), "created": _as_epoch(c.get("createdAt"))}
            if c.get("assistantId"):
                item["agent_id"] = str(c["assistantId"])
            out.append(item)
    return out


def _list_retell(creds, since, limit):
    # POST https://api.retellai.com/v3/list-calls (Bearer). Body: limit (max
    # 1000), pagination_key, sort_order, and filter_criteria.start_timestamp as
    # a number filter {"type": "number", "op": "ge", "value": <epoch ms>}.
    # Response: {"items": [{call_id, start_timestamp, ...}], has_more,
    # pagination_key}. (docs.retellai.com/api-references/list-calls)
    headers = {"Authorization": f"Bearer {creds['api_key']}",
               "Accept": "application/json"}
    by_id = {}  # a call can move to the next page while the pages are read
    cursor = None
    for _ in range(100):  # hard bound on pages
        body = {"limit": max(1, min(int(limit) - len(by_id), 1000)),
                "sort_order": "descending"}
        if since is not None:
            body["filter_criteria"] = {"start_timestamp": {
                "type": "number", "op": "ge", "value": int(since * 1000)}}
        if cursor:
            body["pagination_key"] = cursor
        data = _http_post_json("https://api.retellai.com/v3/list-calls", body,
                               headers=headers)
        items = data.get("items") if isinstance(data, dict) else None
        if not isinstance(items, list):
            raise _bad_payload("retell", "items[] array")
        for c in items:
            if isinstance(c, dict) and c.get("call_id"):
                ts = c.get("start_timestamp")
                item = {
                    "id": str(c["call_id"]),
                    "created": (float(ts) / 1000.0
                                if isinstance(ts, (int, float)) else None),
                }
                if c.get("agent_id"):
                    item["agent_id"] = str(c["agent_id"])
                by_id.setdefault(item["id"], item)
        cursor = data.get("pagination_key")
        if len(by_id) >= limit or not data.get("has_more") or not cursor:
            break
    else:
        _page_limit_note("retell", 100, len(by_id))
    return list(by_id.values())


def _list_twilio(creds, since, limit):
    # GET .../Accounts/{Sid}/Recordings.json  (PageSize, DateCreated>) ->
    # {"recordings": [{"sid": "RE...", "date_created": ...}]}. (spec: Twilio list)
    from email.utils import parsedate_to_datetime
    from urllib.parse import parse_qs, urlencode, urlsplit

    token = base64.b64encode(
        f"{creds['account_sid']}:{creds['auth_token']}".encode()
    ).decode()
    params = {"PageSize": str(limit)}
    if since is not None:
        # Twilio documents the range filters as DateCreated>/DateCreated<;
        # an undocumented name is ignored and silently returns the newest
        # PageSize recordings instead of the window.
        params["DateCreated>"] = _ymd(since)

    base = (f"https://api.twilio.com/2010-04-01/Accounts/{creds['account_sid']}"
            "/Recordings.json")
    out = []
    ids = set()
    cursors = set()
    for _ in range(100):
        data = _http_get_json(f"{base}?{urlencode(params)}",
                              headers={"Authorization": f"Basic {token}"})
        recs = data.get("recordings") if isinstance(data, dict) else None
        if not isinstance(recs, list):
            raise _bad_payload("twilio", "recordings[] array")
        for r in recs:
            if isinstance(r, dict) and r.get("sid"):
                sid = str(r["sid"])
                if sid in ids:
                    continue
                ids.add(sid)
                stamp = r.get("date_created")
                created = _as_epoch(stamp)
                if created is None and isinstance(stamp, str):
                    try:
                        dt = parsedate_to_datetime(stamp)
                        if dt.tzinfo is not None:
                            created = dt.timestamp()
                    except (ValueError, OverflowError, OSError):
                        pass
                out.append({"id": sid, "created": created})
        nxt = data.get("next_page_uri")
        if len(out) >= limit or not isinstance(nxt, str) or not nxt:
            break
        # Rebuild at our own endpoint. Never send auth to a response URL.
        query = parse_qs(urlsplit(nxt).query)
        cursor = {k: query[k][0] for k in ("PageToken", "Page") if query.get(k)}
        key = cursor.get("PageToken") or cursor.get("Page")
        if not key or key in cursors:
            raise ValueError("Twilio returned a missing or repeated page cursor; "
                             "the recording list is incomplete. Retry with a narrower window.")
        cursors.add(key)
        params.pop("PageToken", None)
        params.pop("Page", None)
        params.update(cursor)
    else:
        raise ValueError("Twilio listing exceeded 100 pages; narrow the time window.")
    return out


def _list_bland(creds, since, limit):
    # GET https://api.bland.ai/v1/calls -> {"calls": [{call_id, ...}]}.
    # (spec: Bland list_calls; no documented date filter, so cap + client-filter.)
    data = _http_get_json(
        "https://api.bland.ai/v1/calls",
        headers={"authorization": creds["api_key"]},
    )
    calls = data.get("calls") if isinstance(data, dict) else None
    if not isinstance(calls, list):
        raise _bad_payload("bland", "calls[] array")
    out = []
    for c in calls:
        if not isinstance(c, dict):
            continue
        cid = c.get("call_id") or c.get("c_id")
        if cid:
            out.append({
                "id": str(cid),
                "created": _as_epoch(c.get("created_at") or c.get("started_at")),
            })
    return out


def _list_elevenlabs(creds, since, limit):
    # GET https://api.elevenlabs.io/v1/convai/conversations
    # (agent_id, page_size <= 100, cursor, call_start_after_unix) ->
    # {"conversations": [{conversation_id, agent_id, start_time_unix_secs,
    # status}], has_more, next_cursor}. (spec: ElevenLabs list) The optional
    # agent_id narrows the list to one agent; without it every agent the key
    # can see is listed. Pages follow next_cursor while has_more is true.
    from urllib.parse import urlencode

    headers = {"xi-api-key": creds["api_key"], "Accept": "application/json"}
    by_id = {}
    cursor = None
    for _ in range(100):  # hard bound on pages
        params = {"page_size": str(max(1, min(int(limit) - len(by_id), 100)))}
        if creds.get("agent_id"):
            params["agent_id"] = str(creds["agent_id"])
        if since is not None:
            params["call_start_after_unix"] = str(int(since))
        if cursor:
            params["cursor"] = cursor
        data = _http_get_json(
            "https://api.elevenlabs.io/v1/convai/conversations?"
            + urlencode(params),
            headers=headers,
        )
        convs = data.get("conversations") if isinstance(data, dict) else None
        if not isinstance(convs, list):
            raise _bad_payload("elevenlabs", "conversations[] array")
        for c in convs:
            if isinstance(c, dict) and c.get("conversation_id"):
                item = {
                    "id": str(c["conversation_id"]),
                    "created": _as_epoch(c.get("start_time_unix_secs")),
                }
                if c.get("agent_id"):
                    item["agent_id"] = str(c["agent_id"])
                by_id.setdefault(item["id"], item)
        nxt = data.get("next_cursor")
        cursor = nxt if isinstance(nxt, str) and nxt else None
        if len(by_id) >= limit or not data.get("has_more") or not cursor:
            break
    else:
        _page_limit_note("elevenlabs", 100, len(by_id))
    return list(by_id.values())


def _telnyx_data(doc, what: str):
    """Telnyx v2 wraps every response body in ``{"data": ...}``. Unwrap it,
    tolerating an already-bare object (a proxy or an older response)."""
    if isinstance(doc, dict) and "data" in doc:
        return doc["data"]
    if isinstance(doc, dict):
        return doc
    raise _bad_payload("telnyx", what)


def _list_telnyx(creds, since, limit):
    # GET https://api.telnyx.com/v2/recordings (Bearer TELNYX_API_KEY).
    # Params: page[number], page[size], filter[created_at][gte] (ISO 8601).
    # Response: {"data": [{id, created_at, recording_started_at, channels,
    # call_session_id, download_urls: {wav, mp3}}], "meta": {page_number,
    # total_pages}}. Field names are from Telnyx's public API reference; the
    # parser reads them defensively and the since cutoff is re-applied
    # client-side by list_calls.
    from urllib.parse import urlencode

    headers = {"Authorization": f"Bearer {creds['api_key']}",
               "Accept": "application/json"}
    by_id = {}
    page = 1
    # One page size for every page: page[number] counts in pages of this size,
    # so a smaller last page would re-read rows already listed.
    size = max(1, min(int(limit), 250))
    for _ in range(100):  # hard bound on pages
        params = {"page[number]": str(page), "page[size]": str(size)}
        if since is not None:
            params["filter[created_at][gte]"] = _iso(since)
        data = _http_get_json(
            f"https://api.telnyx.com/v2/recordings?{urlencode(params)}",
            headers=headers,
        )
        rows = data.get("data") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise _bad_payload("telnyx", "data[] array of recordings")
        for r in rows:
            if isinstance(r, dict) and r.get("id"):
                item = {
                    "id": str(r["id"]),
                    "created": _as_epoch(r.get("recording_started_at")
                                         or r.get("created_at")),
                }
                by_id.setdefault(item["id"], item)
        meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
        total = meta.get("total_pages")
        if len(by_id) >= limit or not rows:
            break
        if isinstance(total, int) and not isinstance(total, bool):
            if page >= total:
                break
        elif len(rows) < size:
            break
        page += 1
    else:
        _page_limit_note("telnyx", 100, len(by_id))
    return list(by_id.values())


def _synthflow_body(data):
    """Navigate Synthflow's ``response.response`` envelope (the spec's verbatim
    field prefix), tolerating one or two ``response`` nestings."""
    body = data
    for _ in range(2):
        if isinstance(body, dict) and isinstance(body.get("response"), dict):
            body = body["response"]
    return body if isinstance(body, dict) else {}


def _list_synthflow(creds, since, limit):
    # GET https://api.synthflow.ai/v2/calls?model_id=&limit=&from_date= ->
    # response.response.calls[].call_id. (spec: Synthflow list_calls;
    # from_date is epoch millis; model_id is required.)
    from urllib.parse import urlencode

    model_id = creds.get("model_id")
    if not model_id:
        raise ValueError(
            "synthflow list needs a model_id (the verified list endpoint "
            "GET /v2/calls requires model_id): save it with "
            "`hotato connect synthflow --model-id MODEL_ID` (add --api-key "
            "YOUR_API_KEY if the key is not saved or in SYNTHFLOW_API_KEY), "
            "or set SYNTHFLOW_MODEL_ID, or check calls you name yourself "
            "with --call-id."
        )
    params = {"model_id": model_id, "limit": str(limit)}
    if since is not None:
        params["from_date"] = str(int(since * 1000))
    data = _http_get_json(
        f"https://api.synthflow.ai/v2/calls?{urlencode(params)}",
        headers={"Authorization": f"Bearer {creds['api_key']}"},
    )
    calls = _synthflow_body(data).get("calls")
    if not isinstance(calls, list):
        raise _bad_payload("synthflow", "response.response.calls[] array")
    out = []
    for c in calls:
        if isinstance(c, dict) and c.get("call_id"):
            out.append({"id": str(c["call_id"]), "created": _as_epoch(c.get("start_time"))})
    return out


def _list_millis(creds, since, limit):
    # GET {base}/call-logs?limit= -> {"histories": [CallHistory], next_cursor}.
    # (spec: Millis list_calls; base default US region api-west.)
    from urllib.parse import urlencode

    base = creds.get("base_url") or "https://api-west.millis.ai"
    data = _http_get_json(
        f"{base.rstrip('/')}/call-logs?{urlencode({'limit': str(limit)})}",
        headers={"authorization": creds["api_key"]},
    )
    hist = data.get("histories") if isinstance(data, dict) else None
    if not isinstance(hist, list):
        raise _bad_payload("millis", "histories[] array")
    out = []
    for h in hist:
        if not isinstance(h, dict):
            continue
        sid = h.get("session_id") or h.get("call_id")
        if sid:
            out.append({"id": str(sid), "created": _as_epoch(h.get("ts"))})
    return out


def _list_cartesia(creds, since, limit):
    # GET https://api.cartesia.ai/agents/calls?agent_id=&limit= ->
    # {"data": [{id, start_time}], has_more, next_page}. (spec: Cartesia list;
    # agent_id required; requires the Cartesia-Version header.)
    from urllib.parse import urlencode

    agent_id = creds.get("agent_id")
    if not agent_id:
        raise ValueError(
            "cartesia list needs an agent_id (the verified list endpoint "
            "GET /agents/calls requires agent_id): pass --agent-id or set "
            "CARTESIA_AGENT_ID, or pull explicit --call-id values."
        )
    params = {"agent_id": agent_id, "limit": str(min(limit, 100))}
    data = _http_get_json(
        f"https://api.cartesia.ai/agents/calls?{urlencode(params)}",
        headers={"Authorization": f"Bearer {creds['api_key']}",
                 "Cartesia-Version": "2026-03-01"},
    )
    rows = data.get("data") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise _bad_payload("cartesia", "data[] array")
    # the endpoint is scoped to agent_id, so every row is that agent's call
    out = []
    for r in rows:
        if isinstance(r, dict) and r.get("id"):
            out.append({"id": str(r["id"]), "created": _as_epoch(r.get("start_time")),
                        "agent_id": str(agent_id)})
    return out


_LIST_FUNCS = {
    "vapi": _list_vapi,
    "twilio": _list_twilio,
    "retell": _list_retell,
    "telnyx": _list_telnyx,
    "bland": _list_bland,
    "elevenlabs": _list_elevenlabs,
    "synthflow": _list_synthflow,
    "millis": _list_millis,
    "cartesia": _list_cartesia,
}

_LIST_FUNCS.update({
    s: (lambda creds, since, limit, _s=s: _platform(_s).list_calls(creds, since, limit))
    for s in PLATFORM_MODULES
})


def list_calls(stack, creds, *, since=None, limit=50):
    """List up to ``limit`` recent recordings for ``stack`` using ONLY the
    documented list endpoint. ``since`` is an epoch-seconds cutoff (see
    :func:`since_epoch`). Returns ``[{"id": str, "created": float|None}, ...]``
    most-recent first.

    Raises a clean ValueError for stacks the spec gives no list endpoint for
    or that are capture-in-your-infra (LiveKit, Pipecat) -- those must
    be pulled from an explicit id list, never a fabricated endpoint."""
    stack = (stack or "").strip().lower()
    fn = _LIST_FUNCS.get(stack)
    if fn is None:
        if stack in ("livekit", "pipecat"):
            raise ValueError(
                f"{stack} is capture-in-your-infra: there is no vendor recording "
                "list to pull. Record with `hotato connect --setup "
                f"{stack}` and score the file your deployment writes."
            )
        raise ValueError(
            f"{stack!r} has no list-recent-calls support; connectable stacks "
            f"with a verified list endpoint are: {', '.join(LIST_STACKS)}."
        )
    items = fn(creds, since, max(1, int(limit)))
    # Newest first when the created time is known; unknown-time items keep their
    # server order but sort after timed ones. Then apply the since cutoff for
    # platforms where the server-side filter was not spec-confirmed.
    if since is not None:
        items = [it for it in items if it["created"] is None or it["created"] >= since]
    items.sort(key=lambda it: (it["created"] is not None, it["created"] or 0.0),
               reverse=True)
    return items[:limit]


# --- mono/mixed single-fetch adapters (spec-verified, --allow-mono only) ----

def capture_bland(*, call_id, api_key, out_path=None,
                  base_url="https://api.bland.ai", timeout=60):
    """Download a Bland call's MONO recording. (spec: GET /v1/calls/{id} ->
    recording_url; Bland audio has no documented per-party channel, so it is
    mono/mixed and only scorable behind --allow-mono.)"""
    call = _http_get_json(
        f"{base_url.rstrip('/')}/v1/calls/{call_id}",
        headers={"authorization": api_key, "Accept": "application/json"},
        timeout=timeout,
    )
    url = call.get("recording_url") if isinstance(call, dict) else None
    if not url:
        raise ValueError(
            f"no recording_url on Bland call {call_id!r} (only present when the "
            "call was created with record=true, after it ends)."
        )
    url = _require_url_str(url, "Bland recording_url")
    dest = _out_wav(out_path, "hotato-bland-")
    return _download(url, dest,
                     headers=_auth_headers_for(url, base_url, {"authorization": api_key}),
                     timeout=max(timeout, 120))


def capture_elevenlabs(*, conversation_id, api_key, out_path=None,
                       base_url="https://api.elevenlabs.io", timeout=60):
    """Download an ElevenLabs conversation's MONO audio. (spec: GET
    /v1/convai/conversations/{id}/audio returns the combined full-conversation
    audio with no separate caller/agent channels -> --allow-mono only.)

    The documented body is an MP3. When the downloaded bytes are MP3 rather
    than WAV, the file is renamed to ``.mp3`` (and that path returned), so
    autopsy, scan and monitor read it through their ffmpeg path instead of
    failing to parse MP3 bytes as a WAV."""
    from urllib.parse import quote

    dest = _out_wav(out_path, "hotato-elevenlabs-")
    path = _download(
        f"{base_url.rstrip('/')}/v1/convai/conversations/"
        f"{quote(str(conversation_id), safe='')}/audio",
        dest, headers={"xi-api-key": api_key}, timeout=max(timeout, 120),
    )
    return _name_by_content(path)


def _looks_like_mp3(head: bytes) -> bool:
    """An ID3 tag, or an MPEG audio frame sync (11 set bits)."""
    if head.startswith(b"ID3"):
        return True
    return len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0


def _name_by_content(path: str) -> str:
    """Give a downloaded recording the extension its bytes call for: a file
    saved as ``.wav`` that holds MP3 bytes is renamed to ``.mp3``. Returns the
    (possibly new) path. A WAV, or anything unrecognised, keeps its name."""
    try:
        # open-ok: tool-controlled path (the regular file _download just wrote)
        with open(path, "rb") as fh:
            head = fh.read(4)
    except OSError:
        return path
    if head.startswith(b"RIFF") or not _looks_like_mp3(head):
        return path
    root, ext = os.path.splitext(path)
    if ext.lower() == ".mp3":
        return path
    if root.endswith(".captured"):  # the temp-file suffix from _out_wav
        root = root[: -len(".captured")]
    new_path = root + ".mp3"
    os.replace(path, new_path)
    return new_path


def capture_synthflow(*, call_id, api_key, out_path=None,
                      base_url="https://api.synthflow.ai", timeout=60):
    """Download a Synthflow call's MONO recording. (spec: GET
    /v2/calls/{id}/recording?format=json -> {"url": signed link, "expire_at"};
    a call without a recording answers 404. The ``recording_url`` of the calls
    endpoints stopped downloading on 14 December 2026. Synthflow documents no
    dual-channel option -> --allow-mono only.) MP3 bytes are saved as ``.mp3``."""
    from urllib.parse import quote

    data = _http_get_json(
        f"{base_url.rstrip('/')}/v2/calls/{quote(str(call_id), safe='')}/recording?format=json",
        headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
        timeout=timeout,
    )
    url = data.get("url") if isinstance(data, dict) else None
    if not url:
        raise ValueError(
            f"no recording link for Synthflow call {call_id!r} "
            "(the recording endpoint answered without `url`)."
        )
    url = _require_url_str(url, "Synthflow recording url")
    # The link is signed: the API key never goes to the storage host.
    dest = _out_wav(out_path, "hotato-synthflow-")
    return _name_by_content(_download(url, dest, timeout=max(timeout, 120)))


def capture_millis(*, session_id, api_key, out_path=None,
                   base_url="https://api-west.millis.ai", timeout=60):
    """Download a Millis call's MONO recording. (spec: GET /call-logs/{id} ->
    recording.recording_url; Millis documents no channel-mode option -> mono,
    --allow-mono only.)"""
    call = _http_get_json(
        f"{base_url.rstrip('/')}/call-logs/{session_id}",
        headers={"authorization": api_key, "Accept": "application/json"},
        timeout=timeout,
    )
    rec = call.get("recording") if isinstance(call, dict) else None
    url = rec.get("recording_url") if isinstance(rec, dict) else None
    if not url:
        raise ValueError(
            f"no recording.recording_url on Millis session {session_id!r} "
            "(recording is only present when enable_recording was set)."
        )
    url = _require_url_str(url, "Millis recording.recording_url")
    dest = _out_wav(out_path, "hotato-millis-")
    return _download(url, dest,
                     headers=_auth_headers_for(url, base_url, {"authorization": api_key}),
                     timeout=max(timeout, 120))


def capture_cartesia(*, call_id, api_key, out_path=None,
                     base_url="https://api.cartesia.ai", timeout=60,
                     version="2026-03-01"):
    """Download a Cartesia call's audio. (spec: GET /agents/calls/{id}/audio
    returns audio/wav; the spec could NOT confirm whether it is dual-channel or
    mono/mixed, so Hotato treats it as mono and requires --allow-mono until a
    live channel-count check proves otherwise.)"""
    dest = _out_wav(out_path, "hotato-cartesia-")
    return _download(
        f"{base_url.rstrip('/')}/agents/calls/{call_id}/audio",
        dest,
        headers={"Authorization": f"Bearer {api_key}", "Cartesia-Version": version},
        timeout=max(timeout, 120),
    )


def capture_telnyx(*, recording_id, api_key, out_path=None,
                   base_url="https://api.telnyx.com", timeout=60,
                   allow_mono=False):
    """Download a Telnyx call recording as WAV and return the local path.

    API basis (Telnyx public API reference, read for this build):
    ``GET {base}/v2/recordings/{id}`` with ``Authorization: Bearer
    <TELNYX_API_KEY>`` returns ``{"data": {id, channels, download_urls:
    {wav, mp3}, ...}}``. ``channels`` is ``"dual"`` when the call was recorded
    with dual channels (``RecordingChannels=dual`` on a TeXML call,
    ``record_channels=dual`` on Call Control). The WAV is fetched and must
    have exactly 2 channels; a single-channel recording is refused unless
    ``allow_mono`` is set. The download URL is pre-signed, so the API key is
    attached only when it points at the Telnyx API origin itself.

    Channel order: Telnyx does not document which party lands on which channel
    for every call shape. For a TeXML call hotato places, the first channel
    carries the leg hotato's scripted caller speaks on; if the parties look
    swapped, pass ``--caller-channel 1 --agent-channel 0``."""
    from urllib.parse import quote

    auth = {"Authorization": f"Bearer {api_key}", "Accept": "application/json"}
    doc = _http_get_json(
        f"{base_url.rstrip('/')}/v2/recordings/{quote(str(recording_id), safe='')}",
        headers=auth, timeout=timeout,
    )
    rec = _require_json_object(_telnyx_data(doc, "recording object"),
                               f"Telnyx recording {recording_id!r}")
    urls = rec.get("download_urls")
    url = urls.get("wav") if isinstance(urls, dict) else None
    if not url:
        raise ValueError(
            f"Telnyx recording {recording_id!r} has no download_urls.wav; "
            "hotato scores the WAV file (an MP3 cannot be checked for two "
            "channels). Record the call with WAV format."
        )
    # Telnyx "Start recording a call" (medium confidence): dual describes
    # legs. A recording ID alone doesn't identify the human caller's leg.
    channels = str(rec.get("channels") or "").strip().lower()
    if channels in ("single", "mono", "1") and not allow_mono:
        raise ValueError(
            f"Telnyx recording {recording_id!r} is single-channel; {_MONO_WHY}. "
            "Record with RecordingChannels=dual (TeXML) or record_channels=dual "
            "(Call Control), or pass --allow-mono to score the mix (degraded, "
            "indicative only)."
        )
    url = _require_url_str(url, "Telnyx download_urls.wav")
    dest = _out_wav(out_path, "hotato-telnyx-")
    return _download(
        url, dest,
        headers=_auth_headers_for(url, base_url,
                                  {"Authorization": f"Bearer {api_key}"}),
        timeout=max(timeout, 120),
        validate=None if allow_mono else (
            lambda tmp: _require_two_channels(tmp, "Telnyx (download_urls.wav)")
        ),
    )


def fetch_one(stack, ident, creds, out_path=None, *, allow_mono=False):
    """Fetch ONE recording for ``stack`` by id/sid into ``out_path`` (or a temp
    file) and return the local WAV path. Reuses the existing single-call
    adapters; dual stacks validate 2 channels, mono stacks download the combined
    file for degraded scoring."""
    stack = (stack or "").strip().lower()
    if stack == "vapi":
        return capture_vapi(call_id=ident, api_key=creds["api_key"], out_path=out_path)
    if stack == "retell":
        return capture_retell(call_id=ident, api_key=creds["api_key"],
                              out_path=out_path, allow_mono=allow_mono)
    if stack == "twilio":
        return capture_twilio(recording_sid=ident, account_sid=creds["account_sid"],
                             auth_token=creds["auth_token"], out_path=out_path,
                             allow_mono=allow_mono)
    if stack == "telnyx":
        return capture_telnyx(recording_id=ident, api_key=creds["api_key"],
                              out_path=out_path, allow_mono=allow_mono)
    if stack == "bland":
        return capture_bland(call_id=ident, api_key=creds["api_key"], out_path=out_path)
    if stack == "elevenlabs":
        return capture_elevenlabs(conversation_id=ident, api_key=creds["api_key"],
                                 out_path=out_path)
    if stack == "synthflow":
        return capture_synthflow(call_id=ident, api_key=creds["api_key"], out_path=out_path)
    if stack == "millis":
        return capture_millis(session_id=ident, api_key=creds["api_key"],
                             out_path=out_path,
                             base_url=creds.get("base_url") or "https://api-west.millis.ai")
    if stack == "cartesia":
        return capture_cartesia(call_id=ident, api_key=creds["api_key"], out_path=out_path)
    if stack in PLATFORM_MODULES:
        return _platform(stack).fetch(ident, creds, out_path, allow_mono=allow_mono)
    raise ValueError(f"{stack!r} has no direct fetch adapter.")


# --- credential + stack resolution (flag > connections.json > env) ----------

def resolve_stack(stack: Optional[str]) -> str:
    """Resolve the stack for pull/sweep. Explicit ``--stack`` wins; otherwise, if
    exactly one stack is connected, use it; if several, ask which; if none, point
    at connect."""
    if stack:
        return stack.strip().lower()
    from . import connections

    conn = [s for s in connections.connected_stacks() if s in PULL_STACKS]
    if len(conn) == 1:
        return conn[0]
    if not conn:
        raise ValueError(
            "no --stack given and no stack is connected. Run `hotato connect "
            f"<stack>` first (one of: {', '.join(PULL_STACKS)}), or pass --stack."
        )
    raise ValueError(
        f"several stacks are connected ({', '.join(conn)}); pass --stack to pick "
        "one."
    )


_CLI_CRED_FLAGS = ("api_key", "account_sid", "auth_token", "model_id", "agent_id",
                   "base_url")


def resolve_creds(stack: str, overrides: Optional[dict] = None) -> dict:
    """Resolve credentials for ``stack`` in order: explicit override (a CLI flag)
    > ~/.hotato/connections.json > environment variable. Raises a clean
    ValueError listing what is missing. Never logs any value."""
    from . import connections

    stack = stack.strip().lower()
    spec = CONNECT_SPECS.get(stack)
    if spec is None:
        raise ValueError(
            f"{stack!r} is not a connectable stack; connectable: "
            f"{', '.join(CONNECT_STACKS)}."
        )
    overrides = overrides or {}
    stored = connections.get(stack) or {}
    creds: dict = {}
    for field in list(spec["fields"]) + list(spec.get("optional", [])):
        val = (
            overrides.get(field)
            or stored.get(field)
            or os.environ.get(spec["env"].get(field, ""), None)
        )
        if val:
            creds[field] = val
    missing = [f for f in spec["fields"] if not creds.get(f)]
    if missing:
        # A flag is named only where the CLI has one; other fields come from
        # their environment variable or the connection store.
        hints = ", ".join(
            (f"--{f.replace('_', '-')} / " if f in _CLI_CRED_FLAGS else "")
            + spec['env'].get(f, '') for f in missing
        )
        raise ValueError(
            f"{stack} is missing credentials ({', '.join(missing)}). Provide "
            f"them ({hints}) or run `hotato connect {stack}`."
        )
    return creds


def auth_check(stack: str, creds: dict) -> None:
    """A lightweight credential probe: list one recent call. Raises the vendor's
    HTTP error (an _HTTPStatusError carrying .code) on an auth failure, or a
    ValueError when the stack has no cheap probe (Synthflow/Cartesia need model_id/agent_id to list)."""
    stack = stack.strip().lower()
    if stack not in _LIST_FUNCS:
        raise ValueError(
            f"{stack} has no list endpoint to verify against; credentials will "
            "be validated on the first pull."
        )
    _LIST_FUNCS[stack](creds, None, 1)


# --- pull: bulk-fetch recent recordings into a local directory --------------

def pull(stack, creds, *, out_dir, ids=None, since=None, limit=50,
         allow_mono=False, log=None, caller_channel=None):
    """Bulk-fetch recent recordings for ``stack`` into ``out_dir`` by looping the
    existing single-call fetch over the list results (or an explicit ``ids``
    list). Returns a summary dict ``{stack, out_dir, listed, pulled[], skipped[]}``.

    Honest per-file behaviour: a recording that cannot be fetched (missing URL,
    HTTP error, wrong channel count) is recorded in ``skipped`` with its reason
    and the loop continues -- one bad call never aborts the pull or crashes.

    Mono/mixed stacks require ``allow_mono=True``; dual stacks fetch stereo and
    validate 2 channels."""
    stack = (stack or "").strip().lower()
    if stack not in PULL_STACKS:
        if stack in ("livekit", "pipecat"):
            raise ValueError(
                f"{stack} is capture-in-your-infra (no vendor recording list to "
                f"pull). Run `hotato connect --setup {stack}` and score the file "
                "your deployment writes."
            )
        raise ValueError(
            f"{stack!r} does not support pull. Pullable stacks: "
            f"{', '.join(PULL_STACKS)}."
        )
    mode = STACK_CHANNELS.get(stack)
    if mode == "mono" and not allow_mono:
        raise ValueError(
            f"{stack} exposes only a mono/mixed recording; {_MONO_WHY}. Separated "
            "turn-taking analysis is not possible from mono. Pass --allow-mono to "
            "pull it anyway (degraded, indicative only)."
        )
    limit = max(1, int(limit))
    os.makedirs(out_dir, exist_ok=True)

    if ids:
        items = [{"id": str(i), "created": None} for i in ids][:limit]
    else:
        cutoff = since_epoch(since) if isinstance(since, str) else since
        items = list_calls(stack, creds, since=cutoff, limit=limit)

    pulled, skipped = [], []
    for it in items:
        ident = it["id"]
        dest = os.path.join(out_dir, f"{stack}__{_safe_id(ident)}.wav")
        # Remember whether dest already existed so the failure backstop below
        # only ever removes a file THIS pull wrote -- never a pre-existing user
        # file that happens to share the deterministic name.
        preexisting = os.path.exists(dest)
        try:
            path = fetch_one(stack, ident, creds, dest, allow_mono=allow_mono)
            entry = {"id": ident, "path": path}
            pulled.append(entry)
            if log:
                log(f"[{stack}] pulled {ident} -> {path}")
            _write_pulled_record(stack, ident, creds, path, entry, log, caller_channel)
        except Exception as exc:
            # Backstop for validate-before-publish (the adapters delete rejected
            # downloads before they reach dest): if a skipped call nonetheless
            # left a file at dest that was NOT there before, remove it so a
            # skipped/unscorable call never leaves unvalidated audio in out_dir.
            if not preexisting and os.path.exists(dest):
                try:
                    os.unlink(dest)
                except OSError:
                    pass
            # pull()'s contract is "one bad call never aborts the pull": a single
            # unscorable/failed call is skipped honestly and the batch continues.
            # ValueError/_HTTPStatusError/OSError are the expected failures, but
            # ANY adapter (current or future) that raises something else must not
            # take down the whole run and every other id with it -- so catch
            # broadly and record the type in the reason for diagnosis.
            reason = _errors.sanitize_urls_in_text(str(exc)) or f"{type(exc).__name__}"
            if not isinstance(exc, (ValueError, OSError)):
                reason = f"{type(exc).__name__}: {reason}"
            skipped.append({"id": ident, "reason": reason})
            if log:
                log(f"[{stack}] skipped {ident}: {reason}")
    return {
        "stack": stack,
        "out_dir": out_dir,
        "listed": len(items),
        "pulled": pulled,
        "skipped": skipped,
    }


def _elevenlabs_record(ident, creds, audio_path):
    from .integrations import elevenlabs as _el

    doc = _el.fetch_conversation(ident, creds["api_key"])
    return _el.conversation_to_call_record(doc, audio_path=audio_path)


# Stacks whose provider API returns a transcript and metadata per call. pull
# writes them as a ``hotato.call-record.v1`` file next to the audio.
_RECORD_FUNCS = {
    "elevenlabs": _elevenlabs_record,
}

_RECORD_FUNCS.update({
    s: (lambda ident, creds, audio_path, _s=s:
        _platform(_s).call_record(ident, creds, audio_path))
    for s in _PLATFORM_RECORDS
})


def _write_pulled_record(stack, ident, creds, audio_path, entry, log, caller_channel=None) -> None:
    """Write ``<audio>.call.json`` for a stack in :data:`_RECORD_FUNCS`. The
    audio is already pulled, so a record that cannot be fetched is noted on the
    entry (``record_error``) and the pull continues."""
    fn = _RECORD_FUNCS.get(stack)
    if fn is None:
        return
    from .integrations import call_record as _cr

    try:
        record = audio_path.record if isinstance(audio_path, _RecordingPath) else None
        if record is None:
            record = fn(ident, creds, audio_path)
        audio = record["audio"]
        if (audio.get("channels") == "dual" and audio.get("caller_channel") is None
                and caller_channel in (0, 1)):
            # Preserve the operator's mapping, not as a provider claim.
            audio.update(caller_channel=caller_channel, agent_channel=1 - caller_channel,
                         channel_source="user")
        rpath = _cr.record_path_for(audio_path)
        _cr.write_call_record(rpath, record)
        entry["record"] = rpath
        if log:
            log(f"[{stack}] call record {ident} -> {rpath}")
    except Exception as exc:  # noqa: BLE001 - the audio is pulled; keep going
        reason = _errors.sanitize_urls_in_text(str(exc)) or type(exc).__name__
        entry["record_error"] = reason
        if log:
            log(f"[{stack}] call record for {ident} not written: {reason}")


# --- CLI orchestration: connect / pull / sweep ------------------------------

def _overrides_from(api_key=None, account_sid=None, auth_token=None,
                    model_id=None, agent_id=None, base_url=None) -> dict:
    return {k: v for k, v in {
        "api_key": api_key, "account_sid": account_sid, "auth_token": auth_token,
        "model_id": model_id, "agent_id": agent_id, "base_url": base_url,
    }.items() if v}


def run_connect(stack, *, api_key=None, account_sid=None, auth_token=None,
                model_id=None, agent_id=None, base_url=None, no_verify=False,
                fmt="text") -> int:
    """`hotato connect <stack>`: capture credentials once, do a lightweight live
    auth-check (unless --no-verify), and store them in ~/.hotato/connections.json
    (mode 0600). The credentials are never printed and never sent anywhere but
    the vendor's own API."""
    from . import connections

    stack = (stack or "").strip().lower()
    if stack not in CONNECT_STACKS:
        raise ValueError(
            f"{stack!r} is not a connectable stack. Connectable (vendor-hosted "
            f"recordings): {', '.join(CONNECT_STACKS)}. LiveKit/Pipecat are "
            "capture-in-your-infra (use `hotato connect --setup STACK`)."
        )
    overrides = _overrides_from(api_key, account_sid, auth_token, model_id,
                                agent_id, base_url)
    creds = resolve_creds(stack, overrides)
    if creds.get("base_url"):
        # Before it is stored: every later pull sends the key to it, and a
        # failed auth check above all is only a note.
        _errors.check_key_address(creds["base_url"])

    verified = None
    note = ""
    if not no_verify:
        try:
            auth_check(stack, creds)
            verified = True
        except _HTTPStatusError as exc:
            if exc.code in (401, 403):
                raise ValueError(
                    f"authentication failed for {stack} (HTTP {exc.code}); the "
                    "credentials were NOT stored. Check the key and try again."
                ) from exc
            verified = False
            note = f"auth check inconclusive (HTTP {exc.code}); stored anyway"
        except ValueError as exc:
            # No cheap probe (Retell, or Synthflow/Cartesia without model/agent
            # id): store and validate on first pull. Not a failure.
            verified = None
            note = _errors.sanitize_urls_in_text(str(exc))

    path = connections.save(stack, creds)
    fields = ", ".join(sorted(creds.keys()))
    if fmt == "json":
        print(_errors.safe_json_dumps({
            "tool": "hotato", "kind": "connect", "stack": stack,
            "stored_fields": sorted(creds.keys()), "path": path,
            "verified": verified, "note": note,
        }, indent=2))
        return 0
    print(f"connected {stack}: stored {fields} in {path} (mode 0600).")
    print("  credentials stay on this machine; they are sent only to "
          f"{stack}'s own API, never to Hotato.")
    if verified is True:
        print("  auth check: OK (listed one recent call).")
    elif note:
        print(f"  auth check: {note}")
    print(f"  next: hotato scan --from {stack}")
    return 0


def _resolve_for_pull(stack, overrides):
    stack = resolve_stack(stack)
    creds = resolve_creds(stack, overrides)
    return stack, creds


def _score_pulled(res: dict, *, stack: str, caller_channel=None) -> dict:
    """Score every pulled dual-channel recording OFFLINE with the standard
    scorer (``core.run_single``, the same scoring `hotato run --stereo` does,
    expected behavior yield) and aggregate the run exit contract: exit 1 when
    a scorable event failed anywhere in the set, else 0.

    Refuses (ValueError -> the CLI's standard exit-2 error envelope) when the
    set holds no dual-channel recording to score: nothing was pulled, or every
    pulled recording is mono (--allow-mono stacks; separated scoring needs one
    channel per party). One unscoreable file inside an otherwise scoreable set
    is reported as a skip with its reason, mirroring the pull loop.

    The aggregate exit code follows ``core.process_exit_code`` per recording:
    a set with at least one scorable event keeps its scored verdict (1 when a
    scorable event failed anywhere, else 0; skips and wholly-not-scorable
    recordings are reported per file and do not gate a scored set), while a
    set in which NOT ONE recording produced a scorable event (every file
    wholly not scorable -- silent channel, low SNR -- or a scoring skip)
    could not tell anything and exits 2, the same code the same file gets
    from ``hotato run --stereo``."""
    rows = []
    worst = 0
    scored = 0
    any_scorable = False
    for item in res["pulled"]:
        path = item["path"]
        try:
            env = score(path, stack=stack, expect="yield",
                        caller_channel=caller_channel)
        except (ValueError, OSError) as exc:
            rows.append({"id": item["id"], "path": path, "scored": False,
                         "reason": _errors.sanitize_urls_in_text(str(exc))})
            continue
        scored += 1
        summary = env["summary"]
        if env.get("channel_mapping"):
            from .channels import mapping_line

            sys.stderr.write(f"{item['id']}:{mapping_line(env['channel_mapping'])}\n")
        rows.append({
            "channel_mapping": env.get("channel_mapping"),
            "id": item["id"], "path": path, "scored": True,
            "events": summary.get("events", 0),
            "passed": summary.get("passed", 0),
            "failed": summary.get("failed", 0),
            "not_scorable": summary.get("not_scorable", 0),
            "exit_code": int(env["exit_code"]),
        })
        if process_exit_code(env) == 2:
            # Wholly not scorable: never a pass, never a scored fail. It
            # gates only when the WHOLE set turns out this way (below).
            continue
        any_scorable = True
        # Not env["exit_code"]: that bit keeps the 2.7 reading, which misses a
        # yield that fails because the agent only paused and went on.
        worst = max(worst, 1 if summary.get("failed") else 0)
    if not scored:
        detail = f" First skip: {rows[0]['reason']}" if rows else ""
        raise ValueError(
            "--score needs at least one dual-channel recording in the pulled "
            "set, and this pull produced none (nothing pulled, or mono-only "
            "recordings). Pull a dual-channel stack (vapi, twilio, or retell "
            "with --call-id) and re-run, or score one file directly: "
            "hotato check call.wav." + detail
        )
    if not any_scorable:
        # Every recording that scored was wholly not scorable (and any
        # remainder failed to score): the set could not tell anything, which
        # is never green -- the CLI's exit-2 unusable-input convention,
        # mirroring `hotato run --stereo` on the same files.
        worst = 2
    return {
        "expect": "yield",
        "recordings": rows,
        "scored": scored,
        "skipped": len(rows) - scored,
        "exit_code": worst,
    }


def run_pull(stack=None, *, ids=None, since=None, limit=50, out=None,
             allow_mono=False, score=False, api_key=None, account_sid=None,
             auth_token=None, model_id=None, agent_id=None, base_url=None,
             fmt="text", caller_channel=None) -> int:
    """`hotato pull`: bulk-fetch recent recordings into a local directory.

    A pull that listed recordings but fetched NONE of them (every call
    skipped: a vendor outage, expired credentials mid-list, dead media URLs)
    exits 2 -- an outage is not a completed pull, and an exit-code-only CI
    consumer must see it red. Per-call fetch failures inside a partly
    successful pull stay skips (exit 0 without --score).

    With ``score=True`` (`--score`) the pulled dual-channel set is then scored
    offline in the same invocation (see :func:`_score_pulled`), and the exit
    code follows the run contract: 1 when a scorable event failed, 2 when the
    set holds nothing scoreable or not one recording produced a scorable
    event."""
    overrides = _overrides_from(api_key, account_sid, auth_token, model_id,
                                agent_id, base_url)
    stack, creds = _resolve_for_pull(stack, overrides)
    out_dir = out or f"hotato-pull-{stack}"
    res = pull(stack, creds, out_dir=out_dir, ids=ids, since=since, limit=limit,
               allow_mono=allow_mono, caller_channel=caller_channel,
               log=lambda m: sys.stderr.write(m + "\n"))
    score_res = _score_pulled(res, stack=stack, caller_channel=caller_channel) if score else None
    if score_res is not None:
        res["score"] = score_res
    if fmt == "json":
        print(_errors.safe_json_dumps(res, indent=2))
    else:
        print(f"hotato scan: {stack} -> {res['out_dir']}")
        print(f"  listed {res['listed']}, pulled {len(res['pulled'])}, "
              f"skipped {len(res['skipped'])}")
        for s in res["skipped"]:
            print(f"  [skip] {s['id']}: {s['reason']}")
        if score_res is not None:
            print(f"  scored {score_res['scored']} of {len(res['pulled'])} "
                  "pulled recordings offline (expected behavior: yield)")
            for r in score_res["recordings"]:
                name = os.path.basename(r["path"])
                if not r["scored"]:
                    print(f"  [skip] {name}: {r['reason']}")
                elif r["events"] and r["not_scorable"] == r["events"]:
                    print(f"  [NOT SCORABLE] {name}")
                else:
                    mark = "FAIL" if r["exit_code"] else "PASS"
                    line = f"  [{mark}] {name}: {r['passed']} passed, {r['failed']} failed"
                    if r["not_scorable"]:
                        line += f", {r['not_scorable']} not scorable"
                    print(line)
        if score_res is not None and score_res["exit_code"] == 2:
            print("  no recording in the pulled set produced a scorable "
                  "event; exit 2 (never a pass)")
        if res["pulled"]:
            print(f"  next: hotato check {quote_path(res['out_dir'])}  "
                  f"(or use `hotato scan --from {stack}` to pull + analyze in one)")
    if res["listed"] and not res["pulled"]:
        # Every listed call failed to fetch: an outage, not a completed pull.
        # The per-call reasons are in the skip lines / JSON above; the exit
        # code must read red to a consumer that sees nothing else.
        if fmt != "json":
            print(f"  every listed recording failed to fetch "
                  f"({res['listed']} listed, 0 pulled); exit 2")
        return 2
    return score_res["exit_code"] if score_res is not None else 0


def _atomic_write_text(path: str, text: str) -> None:
    """Write ``text`` to ``path`` atomically: a temp file in the SAME directory,
    then ``os.replace`` (mirroring cli._atomic_write_text / loop.save_state).
    ``open(path, "w")`` truncates the target the instant it is opened, so a crash
    / full disk / kill mid-write leaves a previously-good file truncated in
    place; writing a temp file first and renaming means the destination is only
    ever the old bytes or the complete new bytes."""
    d = os.path.dirname(os.path.abspath(path)) or "."
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".hotato-tmp-", suffix=".part")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def run_sweep(stack=None, *, ids=None, since=None, limit=50, dir=None, out=None,
              allow_mono=False, top=25, audio_top=8, pre=2.0, post=4.0,
              min_gap=2.0, no_open=False, demo=False, api_key=None,
              account_sid=None, auth_token=None, model_id=None, agent_id=None,
              base_url=None, caller_channel=None, agent_channel=None,
              fmt="html", notify=None) -> int:
    """`hotato sweep`: pull recent recordings, then run the P1 analyze over them
    -- the 'connect once, see every turn-taking problem across your real calls'
    flow. The analyze step is reused wholesale. With ``demo=True`` the pull is
    replaced by the two bundled real demo calls (the same recordings `hotato
    demo` scores), so the first sweep works with no account, no credentials and
    no network; everything from analyze onward is the identical code path.

    ``notify`` is an optional list of webhook URLs (``--notify``, repeatable):
    off by default. When given, a JSON summary (counts, top candidate timing,
    local artifact paths -- no audio, no credentials, no transcript) is POSTed
    to each once the sweep finishes; see ``hotato.notify``."""
    from . import analyze as _analyze
    from . import notify as _notify

    # Validate the global scan flags BEFORE the (slow, network) pull, so a typo'd
    # --min-gap / bad channel is an immediate exit-2 usage error, never a pull
    # followed by a false clean 'found nothing'. The --notify URLs get the same
    # treatment: a bad scheme is a usage mistake, caught here, not after the
    # sweep already ran.
    requested_caller, requested_agent = caller_channel, agent_channel
    sides: dict = {}
    if caller_channel is None:
        caller_channel = 1 if agent_channel == 0 else 0  # validation and demos
    if agent_channel is None:
        agent_channel = 1 - caller_channel
    _analyze.validate_scan_args(
        caller_channel=caller_channel, agent_channel=agent_channel,
        min_gap_sec=min_gap,
    )
    notify_urls = _notify.validate_notify_urls(notify)

    overrides = _overrides_from(api_key, account_sid, auth_token, model_id,
                                agent_id, base_url)
    if demo:
        # --demo is a source of calls, not a different sweep: it must not be
        # combined with the flags that describe a real stack. Naming the exact
        # flags to remove keeps this a one-edit fix.
        conflicts = [flag for flag, val in (
            ("--stack", stack), ("--call-id", ids), ("--since", since),
            ("--allow-mono", allow_mono), ("--dir", dir),
        ) if val]
        conflicts += sorted("--" + k.replace("_", "-") for k in overrides)
        if conflicts:
            raise ValueError(
                "--demo sweeps the two bundled demo calls on this machine and "
                "takes no stack, credential, or pull flags. Remove "
                + ", ".join(conflicts) + ", or remove --demo to sweep a real "
                "stack."
            )
        from importlib import resources

        stack = "demo"
        pull_dir = str(resources.files("hotato").joinpath(
            "data", "demo", "failing", "audio"))
        wavs = sorted(n for n in os.listdir(pull_dir)
                      if n.lower().endswith(".wav"))
        # The same result shape pull() returns, so the summary lines and the
        # JSON envelope's pull block are identical to a real sweep's.
        res = {
            "stack": stack, "out_dir": pull_dir, "listed": len(wavs),
            "pulled": [{"id": os.path.splitext(n)[0],
                        "path": os.path.join(pull_dir, n)} for n in wavs],
            "skipped": [],
        }
        sys.stderr.write(
            f"[scan] demo: {len(wavs)} bundled real calls, analyzed in "
            "place; no credentials, no network\n"
        )
    else:
        stack, creds = _resolve_for_pull(stack, overrides)
        pull_dir = dir or f"hotato-sweep-{stack}"
        res = pull(stack, creds, out_dir=pull_dir, ids=ids, since=since,
                   limit=limit, allow_mono=allow_mono,
                   log=lambda m: sys.stderr.write(m + "\n"),
                   **({} if requested_caller is None and requested_agent is None
                      else {"caller_channel": caller_channel}))
        sys.stderr.write(
            f"[scan] {stack}: pulled {len(res['pulled'])} of {res['listed']} "
            f"listed ({len(res['skipped'])} skipped) into {res['out_dir']}\n"
        )
        if res["listed"] and not res["pulled"]:
            # Every listed call failed to fetch (per-call reasons are in the
            # skip lines above): an outage, not a sweep. Refuse before the
            # analyze step so the run reads red instead of producing a
            # dashboard over zero fresh recordings.
            raise ValueError(
                f"every listed {stack} recording failed to fetch "
                f"({res['listed']} listed, 0 pulled). Check the credentials "
                "and the vendor's status, then re-run; the per-call reasons "
                "are in the skip lines above."
            )

        caller_channel, agent_channel = _folder_channels(
            stack, pull_dir, res["pulled"], requested_caller, requested_agent,
            sides)
        if sides.get("by_file"):
            # This page takes one layout for the whole folder.
            raise ValueError(
                f"{stack}: these recordings have different layouts. Run "
                f"`hotato scan --from {stack}`, which reads each one its own way.")

    aggregate, per_file = _analyze.analyze_folder(
        pull_dir, caller_channel=caller_channel, agent_channel=agent_channel,
        min_gap_sec=min_gap, pre_sec=pre, post_sec=post,
    )
    from .channels import mapping_block, mapping_line, mapping_needs_line

    aggregate["channel_mapping"] = mapping_block(
        caller_channel, agent_channel,
        requested_caller is not None or requested_agent is not None,
        None, sides.get("why"), sides.get("source"))
    if mapping_needs_line(aggregate["channel_mapping"]):
        sys.stderr.write(mapping_line(aggregate["channel_mapping"]) + "\n")
    if fmt == "json":
        capped = dict(aggregate)
        if top > 0:
            capped["candidates"] = aggregate["candidates"][:top]
        from .scan import visible_note
        capped["note"] = visible_note(capped["note"], capped["candidates"])
        capped["shown"] = len(capped["candidates"])
        capped["pull"] = {
            "stack": stack, "listed": res["listed"],
            "pulled": len(res["pulled"]), "skipped": len(res["skipped"]),
        }
        print(_errors.safe_json_dumps(capped, indent=2))
        if notify_urls:
            payload = _notify.sweep_payload(stack=stack, aggregate=aggregate,
                                            pull_dir=pull_dir)
            _notify.notify_all(notify_urls, payload)
        return 0

    out_file = out or f"hotato-sweep-{stack}.html"
    json_file = _analyze.write_report_json(
        aggregate, out_file, name=f"hotato-sweep-{stack}.json", top=top)
    html_str = _analyze.build_dashboard_html(
        aggregate, per_file, top=top, audio_top=audio_top,
        report_json=os.path.basename(json_file),
    )
    _atomic_write_text(out_file, html_str)
    size = os.path.getsize(out_file)
    print(
        f"hotato scan: {stack} -> {out_file}  "
        f"[pulled {len(res['pulled'])}, {aggregate['calls_scanned']} scanned, "
        f"{aggregate['calls_skipped']} skipped, "
        f"{aggregate['total_candidates']} candidate moments, {size / 1048576.0:.1f} MB]",
        file=sys.stderr,
    )
    print(f"hotato scan: ranked moments (the page's pin commands read it): "
          f"{json_file}", file=sys.stderr)
    if notify_urls:
        payload = _notify.sweep_payload(stack=stack, aggregate=aggregate,
                                        out_file=out_file, pull_dir=pull_dir)
        _notify.notify_all(notify_urls, payload)
    if not no_open:
        try:
            from .cli import _try_open

            _try_open(out_file)
        except Exception:  # pragma: no cover - opening is a nicety only
            pass
    return 0
