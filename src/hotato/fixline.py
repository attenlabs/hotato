"""Which setting to check first: one line per incident and platform.

Each incident ``hotato check`` finds gets, for every platform the user named
(``--platform vapi|retell|livekit|pipecat``, or the ``--from`` platform), one
fix: the setting path, the direction, a suggested value, and why, in one
clause tied to the incident's measured numbers.

* Setting names, defaults and directions come from each platform's public
  docs, read on 7 Dec 2026; the doc URL sits beside every table row below.
  Only settings confirmed in a current doc are listed. Where no confirmed
  setting exists for a kind on a platform, that platform gets no line, except
  dead air after the caller finished, where the line names the cause instead
  (pipeline time is not a turn setting).
* Step sizes are hotato's own: one bounded move per round. No vendor
  publishes them. Re-check the call (and ``hotato prove``) after each move.
* With ``--from vapi|retell`` and credentials, :func:`read_live` reads the
  agent's config with read-only GETs, so a fix says "from X to Y". Nothing
  here ever writes to a platform.

Routing is on the scanner's ``scan_kind`` and the agent's measured reaction,
never on the display label: "talk-over" in the report means the agent started
early (an end-of-turn problem), not the caller's interruption.
"""

from __future__ import annotations

import copy
from typing import Callable, Dict, List, Optional, Tuple

from .scan import no_reply_seen

PLATFORMS = ("vapi", "retell", "livekit", "pipecat")
LIVE_PLATFORMS = ("vapi", "retell")

# The fix kinds (one per row group below).
TALK_OVER = "talk-over"
BARGE_IN = "barge-in"
BACKCHANNEL = "stopped-for-backchannel"
DEAD_AIR = "dead-air"
SLOW_REPLY = "latency-spike"
ECHO = "echo-suspected"
# Dead air after the agent finished and nobody spoke (routed apart from a
# gap after the caller finished; reported as kind "dead-air").
_SILENCE = "dead-air-silence"

# --- doc URLs (all read 7 Dec 2026) -----------------------------------------
_VAPI_DOC = "https://docs.vapi.ai/api-reference/assistants/get"
_RETELL_DOC = "https://docs.retellai.com/api-references/get-agent"
_LIVEKIT_DOC = "https://docs.livekit.io/reference/agents/turn-handling-options"
_PIPECAT_STRATEGIES_DOC = ("https://docs.pipecat.ai/api-reference/server/"
                           "utilities/turn-management/user-turn-strategies")
_PIPECAT_VAD_DOC = ("https://docs.pipecat.ai/server/utilities/audio/"
                    "silero-vad-analyzer")


class _Row:
    """One confirmed setting: path, how to move it, and its documented
    default. ``lo``/``hi`` bound a numeric move; ``when`` picks the row from
    a live config (the first row whose ``when`` holds wins)."""

    __slots__ = ("path", "direction", "step", "default", "lo", "hi", "doc",
                 "value", "when", "unit")

    def __init__(self, path: str, direction: str, doc: str, *,
                 step: Optional[float] = None, default=None,
                 lo: Optional[float] = None, hi: Optional[float] = None,
                 value=None, when: Optional[Callable[[dict], bool]] = None,
                 unit: str = ""):
        self.path = path
        self.direction = direction  # "raise" | "lower" | "set"
        self.step = step
        self.default = default
        self.lo = lo
        self.hi = hi
        self.doc = doc
        self.value = value          # the value a "set" row sets
        self.when = when
        self.unit = unit


def _get(cfg: Optional[dict], path: str):
    """The value at a dotted path in a live config, or None."""
    cur = cfg
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def _num(v):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return v


def _vapi_num_words(cfg: dict) -> float:
    return _num(_get(cfg, "stopSpeakingPlan.numWords")) or 0


def _retell_responsiveness(cfg: dict) -> float:
    v = _num(_get(cfg, "responsiveness"))
    return 1 if v is None else v


# Vapi ranges (numWords 0-10, voiceSeconds 0-0.5, waitSeconds 0-5) come from
# the July 2026 read of the speech-configuration page; today's API reference
# gives the defaults below but no ranges.
_ROWS: Dict[Tuple[str, str], List[_Row]] = {
    # --- talk-over: the agent started before the caller finished. Wait longer.
    (TALK_OVER, "vapi"): [
        _Row("startSpeakingPlan.waitSeconds", "raise", _VAPI_DOC,  # docs.vapi.ai/api-reference/assistants/get
             step=0.2, default=0.4, lo=0, hi=5, unit="s"),
    ],
    (TALK_OVER, "retell"): [
        _Row("responsiveness", "lower", _RETELL_DOC,  # docs.retellai.com/api-references/get-agent
             step=0.1, default=1, lo=0, hi=1),
    ],
    (TALK_OVER, "livekit"): [
        _Row("turn_handling.endpointing.min_delay", "raise", _LIVEKIT_DOC,  # docs.livekit.io/reference/agents/turn-handling-options
             step=0.1, default=0.5, lo=0, unit="s"),
    ],
    (TALK_OVER, "pipecat"): [
        _Row("SpeechTimeoutUserTurnStopStrategy.user_speech_timeout", "raise",
             _PIPECAT_STRATEGIES_DOC,  # docs.pipecat.ai/.../user-turn-strategies
             step=0.1, default=0.6, lo=0, unit="s"),
    ],

    # --- barge-in: missed, or the agent stopped too late. Stop sooner.
    (BARGE_IN, "vapi"): [
        _Row("stopSpeakingPlan.numWords", "lower", _VAPI_DOC,  # docs.vapi.ai/api-reference/assistants/get
             step=1, default=0, lo=0, hi=10,
             when=lambda cfg: _vapi_num_words(cfg) > 0),
        _Row("stopSpeakingPlan.voiceSeconds", "lower", _VAPI_DOC,  # docs.vapi.ai/api-reference/assistants/get
             step=0.1, default=0.2, lo=0, hi=0.5, unit="s"),
    ],
    (BARGE_IN, "retell"): [
        _Row("interruption_sensitivity", "raise", _RETELL_DOC,  # docs.retellai.com/api-references/get-agent
             step=0.1, default=1, lo=0, hi=1),
    ],
    (BARGE_IN, "livekit"): [
        _Row("turn_handling.interruption.min_duration", "lower", _LIVEKIT_DOC,  # docs.livekit.io/reference/agents/turn-handling-options
             step=0.1, default=0.5, lo=0, unit="s"),
    ],
    (BARGE_IN, "pipecat"): [
        _Row("VADParams.start_secs", "lower", _PIPECAT_VAD_DOC,  # docs.pipecat.ai/server/utilities/audio/silero-vad-analyzer
             step=0.1, default=0.2, lo=0, unit="s"),
    ],

    # --- stopped for a backchannel: the agent went quiet for "mhm". Hold on.
    (BACKCHANNEL, "vapi"): [
        _Row("stopSpeakingPlan.numWords", "raise", _VAPI_DOC,  # docs.vapi.ai/api-reference/assistants/get
             step=1, default=0, lo=0, hi=10,
             when=lambda cfg: _vapi_num_words(cfg) > 0),
        _Row("stopSpeakingPlan.voiceSeconds", "raise", _VAPI_DOC,  # docs.vapi.ai/api-reference/assistants/get
             step=0.1, default=0.2, lo=0, hi=0.5, unit="s"),
    ],
    (BACKCHANNEL, "retell"): [
        _Row("interruption_sensitivity", "lower", _RETELL_DOC,  # docs.retellai.com/api-references/get-agent
             step=0.1, default=1, lo=0, hi=1),
    ],
    (BACKCHANNEL, "livekit"): [
        _Row("turn_handling.interruption.min_duration", "raise", _LIVEKIT_DOC,  # docs.livekit.io/reference/agents/turn-handling-options
             step=0.1, default=0.5, lo=0, unit="s"),
    ],
    (BACKCHANNEL, "pipecat"): [
        _Row("VADParams.start_secs", "raise", _PIPECAT_VAD_DOC,  # docs.pipecat.ai/server/utilities/audio/silero-vad-analyzer
             step=0.1, default=0.2, lo=0, unit="s"),
    ],

    # --- slow reply (2-5 s): answer sooner.
    (SLOW_REPLY, "vapi"): [
        _Row("startSpeakingPlan.smartEndpointingPlan.waitFunction", "set",
             _VAPI_DOC,  # docs.vapi.ai/api-reference/assistants/get
             value="a lower curve",
             when=lambda cfg: bool(_get(cfg, "startSpeakingPlan.smartEndpointingPlan.provider"))),
        _Row("startSpeakingPlan.transcriptionEndpointingPlan.onNoPunctuationSeconds",
             "lower", _VAPI_DOC,  # docs.vapi.ai/api-reference/assistants/get
             step=0.3, default=1.5, lo=0, unit="s"),
    ],
    (SLOW_REPLY, "retell"): [
        _Row("responsiveness", "raise", _RETELL_DOC,  # docs.retellai.com/api-references/get-agent
             step=0.1, default=1, lo=0, hi=1,
             when=lambda cfg: _retell_responsiveness(cfg) < 1),
        _Row("enable_dynamic_responsiveness", "set", _RETELL_DOC,  # docs.retellai.com/api-references/get-agent
             default=False, value=True,
             when=lambda cfg: _get(cfg, "enable_dynamic_responsiveness") is not True),
    ],
    (SLOW_REPLY, "livekit"): [
        _Row("turn_handling.endpointing.min_delay", "lower", _LIVEKIT_DOC,  # docs.livekit.io/reference/agents/turn-handling-options
             step=0.1, default=0.5, lo=0, unit="s"),
    ],
    (SLOW_REPLY, "pipecat"): [
        _Row("SpeechTimeoutUserTurnStopStrategy.user_speech_timeout", "lower",
             _PIPECAT_STRATEGIES_DOC,  # docs.pipecat.ai/.../user-turn-strategies
             step=0.1, default=0.6, lo=0, unit="s"),
    ],

    # --- dead air after the caller finished (gap >= 5 s). Vapi and Retell
    # document no turn setting for it: the line names the cause instead.
    (DEAD_AIR, "livekit"): [
        _Row("turn_handling.endpointing.max_delay", "lower", _LIVEKIT_DOC,  # docs.livekit.io/reference/agents/turn-handling-options
             step=0.5, default=3.0, lo=0, unit="s"),
    ],
    (DEAD_AIR, "pipecat"): [
        _Row("LLMUserAggregatorParams.user_turn_stop_timeout", "lower",
             _PIPECAT_STRATEGIES_DOC,  # docs.pipecat.ai/.../user-turn-strategies
             step=1.0, default=5.0, lo=1.0, unit="s"),
    ],

    # --- dead air after the agent finished (nobody spoke): re-prompt sooner.
    (_SILENCE, "retell"): [
        _Row("reminder_max_count", "raise", _RETELL_DOC,  # docs.retellai.com/api-references/get-agent
             step=1, default=1, lo=0,
             when=lambda cfg: _num(_get(cfg, "reminder_max_count")) == 0),
        _Row("reminder_trigger_ms", "lower", _RETELL_DOC,  # docs.retellai.com/api-references/get-agent
             step=2000, default=10000, lo=2000, unit="ms"),
    ],

    # --- echo: the agent's own voice on the caller channel. Audio path.
    (ECHO, "vapi"): [
        _Row("backgroundSpeechDenoisingPlan.smartDenoisingPlan.enabled", "set",
             _VAPI_DOC,  # docs.vapi.ai/api-reference/assistants/get
             default=True, value=True,
             when=lambda cfg: _get(cfg, "backgroundSpeechDenoisingPlan.smartDenoisingPlan.enabled") is not True),
    ],
    (ECHO, "retell"): [
        _Row("denoising_mode", "set", _RETELL_DOC,  # docs.retellai.com/api-references/get-agent
             default="noise-cancellation",
             value="noise-and-background-speech-cancellation",
             when=lambda cfg: _get(cfg, "denoising_mode") != "noise-and-background-speech-cancellation"),
    ],
}

# The yield the scanner counts as on time (scan.ScanConfig().yield_ok_sec).
_YIELD_OK_SEC = 0.75


def fix_kind(inc: dict) -> Optional[str]:
    """The fix kind for one incident, from its scan kind and the agent's
    measured reaction; None for a mono finding (who owed the turn is not
    measured), an unknown kind, or a wait with no reply in the recording (what
    held it up, or whether the caller hung up, is not in the audio)."""
    sk = inc.get("scan_kind")
    if no_reply_seen(inc):
        return None
    if sk == "agent_start_during_caller":
        return TALK_OVER
    if sk == "overlap_while_agent_talking":
        if inc.get("reason") == "stopped_for_agreement":
            return BACKCHANNEL
        r = inc.get("agent_reaction") or {}
        after = r.get("after_sec")
        if (r.get("went_silent_within_search") and after is not None
                and float(after) <= _YIELD_OK_SEC):
            return BACKCHANNEL
        return BARGE_IN
    if sk == "long_response_gap":
        return DEAD_AIR if inc.get("kind_key") == "dead-air" else SLOW_REPLY
    if sk == "agent_stop_no_caller":
        return _SILENCE
    if sk == "echo_correlated_activity":
        return ECHO
    return None


def _why(kind: str, inc: dict) -> str:
    m = inc.get("measurements") or {}
    r = inc.get("agent_reaction") or {}
    if kind == TALK_OVER:
        o = float(m.get("overlap_sec") or 0)
        return (f"started while the caller was talking ({o:.2f} s of "
                "overlap); the audio shows when, not why, so this is the "
                "first setting to check")
    if kind == BARGE_IN:
        o = float(m.get("overlap_sec") or 0)
        if r.get("went_silent_within_search"):
            return (f"talked over the caller for {o:.2f} s before stopping; "
                    "the audio shows when it stopped, not why, so this is "
                    "the first setting to check")
        if r.get("paused_and_went_on_sec") is not None:
            return (f"talked over the caller for {o:.2f} s, went silent for "
                    f"{float(r['paused_and_went_on_sec']):.2f} s and talked on; "
                    "the audio shows when, not why, so this is the first "
                    "setting to check")
        return (f"talked over the caller for {o:.2f} s without stopping; "
                "the audio shows that it kept going, not why, so this is "
                "the first setting to check")
    if kind == BACKCHANNEL:
        o = float(m.get("overlap_sec") or 0)
        after = float(r.get("after_sec") or 0)
        return (f"stopped {after:.2f} s into a {o:.2f} s caller sound, so a "
                "short \"mhm\" may stop it")
    if kind == SLOW_REPLY:
        g = float(m.get("gap_sec") or 0)
        if r.get("wait_ended_by") == "caller":
            return (f"had not replied {g:.2f} s after the caller finished, so "
                    "the end-of-turn wait may be too long")
        return (f"took {g:.2f} s to reply after the caller finished, so the "
                "end-of-turn wait may be too long")
    if kind == DEAD_AIR:
        g = float(m.get("gap_sec") or 0)
        return f"the caller waited {g:.2f} s after finishing"
    if kind == _SILENCE:
        s = float(m.get("trailing_silence_sec") or 0)
        return (f"nobody spoke for {s:.2f} s after the agent finished, so "
                "re-prompt the caller sooner")
    return "the caller channel may carry an echo of the agent's voice; the audio path is the first thing to check"


_DEAD_AIR_CAUSE = ("which points to LLM, tool or TTS time rather than a turn setting, though audio alone cannot confirm it")
_DEAD_AIR_WHY = {
    "livekit": "so endpointing may hold the turn up to max_delay",
    "pipecat": "so a turn left open may be waiting out this timeout",
}


def _decimals(row: _Row) -> int:
    step = row.step if row.step is not None else 1
    s = f"{step:g}"
    return len(s.split(".")[1]) if "." in s else 0


def _fmt(row: _Row, v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        shown = f"{round(v, 3):g}"
        d = max(_decimals(row),
                len(shown.split(".")[1]) if "." in shown else 0)
        return f"{v:.{d}f}" if d else f"{int(round(v))}"
    return f'"{v}"' if isinstance(v, str) and v != "a lower curve" else str(v)


def _move(row: _Row, base: float) -> Optional[float]:
    """One bounded step from ``base``; None when the bound is already hit."""
    step = row.step or 0
    target = base + step if row.direction == "raise" else base - step
    if row.hi is not None:
        target = min(target, row.hi)
    if row.lo is not None:
        target = max(target, row.lo)
    target = round(target, _decimals(row) + 2)
    if target == base:
        return None
    return target


def _pick(rows: List[_Row], cfg: Optional[dict]) -> Optional[_Row]:
    for row in rows:
        if row.when is None:
            return row
        if cfg is None:
            # No live config: the row that applies to the documented defaults.
            if row.when({}):
                return row
            continue
        if row.when(cfg):
            return row
    return None


def fix_for(inc: dict, platform: str, cfg: Optional[dict] = None,
            cfg_source: Optional[str] = None) -> Optional[dict]:
    """The one fix for ``inc`` on ``platform`` (None when no confirmed
    setting applies). ``cfg`` is the agent's live config, when read."""
    kind = fix_kind(inc)
    if kind is None:
        return None
    why = _why(kind, inc)
    if kind == DEAD_AIR and platform in LIVE_PLATFORMS:
        why = f"{why}, {_DEAD_AIR_CAUSE}"
        return _entry(platform, kind, None, why, text=(
            f"first setting to check ({platform}): no setting; {why}"))
    if kind == DEAD_AIR:
        why = f"{why}, {_DEAD_AIR_WHY[platform]}"
    rows = _ROWS.get((kind, platform))
    if not rows:
        return None
    row = _pick(rows, cfg)
    if row is None:
        return None
    if row.path.startswith("SpeechTimeoutUserTurnStopStrategy."):
        # Pipecat's default is TurnAnalyzerUserTurnStopStrategy, which has no such wait.
        why += "; only if the bot uses SpeechTimeoutUserTurnStopStrategy, which is not Pipecat's default"

    # Energy is not intent: a long "mm-hm" or a cough measures the same as an
    # interruption, so only someone who listened can say the setting is wrong.
    only_if = ("the caller was interrupting, not saying \"mm-hm\" "
               f"(listen at {float(inc['t_sec']):.2f} s)"
               if kind == BARGE_IN and inc.get("t_sec") is not None else None)
    cond = f" if {only_if}" if only_if else ""

    current = None
    current_source = None
    if cfg is not None:
        live_v = _get(cfg, row.path)
        if live_v is not None:
            current, current_source = live_v, (cfg_source or "live")
        elif row.default is not None:
            current, current_source = row.default, "default"

    if row.direction == "set":
        suggested = row.value
        if current is not None:
            head = (f"set {row.path} from {_fmt(row, current)} to "
                    f"{_fmt(row, suggested)}")
        else:
            head = f"set {row.path} to {_fmt(row, suggested)}"
        return _entry(platform, kind, row, why, current=current,
                      current_source=current_source, suggested=suggested,
                      text=f"first setting to check ({platform}): {head}; {why}")

    base = _num(current) if current is not None else _num(row.default)
    if base is None:
        return None
    suggested = _move(row, base)
    unit = f" {row.unit}" if row.unit else ""
    if suggested is None and current is None:
        # No live read and the documented default already sits at the
        # bound: the move is to the bound itself, from wherever it is now.
        bound = "maximum" if row.direction == "raise" else "minimum"
        return _entry(platform, kind, row, why, suggested=base, only_if=only_if, text=(
            f"first setting to check ({platform}): {row.direction} {row.path} to "
            f"{_fmt(row, base)}{unit}, its {bound}{cond}; {why}"))
    if suggested is None:
        bound = "maximum" if row.direction == "raise" else "minimum"
        text = (f"first setting to check ({platform}): {row.path} is already {_fmt(row, base)}, "
                f"its {bound}; no {platform} setting moves this further")
        return _entry(platform, kind, row, why, current=current,
                      current_source=current_source, suggested=None,
                      at_limit=True, text=text)
    if current is not None:
        cur_txt = _fmt(row, current) + (" (default)" if current_source == "default" else "")
        head = (f"{row.direction} {row.path} from {cur_txt} to "
                f"{_fmt(row, suggested)}{unit}")
    else:
        head = f"{row.direction} {row.path} to {_fmt(row, suggested)}{unit}"
    return _entry(platform, kind, row, why, current=current,
                  current_source=current_source, suggested=suggested, only_if=only_if,
                  text=f"first setting to check ({platform}): {head}{cond}; {why}")


def _entry(platform: str, kind: str, row: Optional[_Row], why: str, *,
           current=None, current_source=None, suggested=None,
           at_limit: bool = False, only_if: Optional[str] = None, text: str) -> dict:
    return {
        "platform": platform,
        "kind": DEAD_AIR if kind == _SILENCE else kind,
        "setting": row.path if row else None,
        "direction": row.direction if row else None,
        "current": current,
        "current_source": current_source,
        "suggested": suggested,
        "default": row.default if row else None,
        "unit": (row.unit or None) if row else None,
        "at_limit": at_limit,
        "why": why,
        "doc": row.doc if row else None,
        "text": text,
        # What a listener must confirm before this setting is the right one.
        **({"only_if": only_if} if only_if else {}),
    }


def fixes_for(inc: dict, platforms: List[str],
              live: Optional[Dict[str, dict]] = None) -> List[dict]:
    """One fix per platform (in the order given) for one incident."""
    out = []
    live = live or {}
    for p in platforms:
        cfg_rec = live.get(p)
        cfg = cfg_rec.get("config") if cfg_rec else None
        src = cfg_rec.get("source") if cfg_rec else None
        f = fix_for(inc, p, cfg, src)
        if f is not None:
            out.append(f)
    return out


def attach(incidents: List[dict], platforms: List[str],
           live: Optional[Dict[str, dict]] = None) -> None:
    """Set ``inc["fix"]`` on every incident (an empty list when no confirmed
    setting applies)."""
    for inc in incidents:
        inc["fix"] = fixes_for(inc, platforms, live)


def resolve_platforms(platform_args: Optional[List[str]],
                      from_platform: Optional[str],
                      stack: Optional[str]) -> List[str]:
    """The platforms to print fixes for: --platform (repeatable or comma
    separated), else the --from platform, else a --stack that is one of the
    four, else none."""
    chosen: List[str] = []
    for raw in platform_args or []:
        for p in str(raw).split(","):
            p = p.strip().lower()
            if not p:
                continue
            if p not in PLATFORMS:
                raise ValueError(
                    f"--platform {p!r} is not one of {', '.join(PLATFORMS)}. "
                    "Omit --platform to check the recording anyway.")
            if p not in chosen:
                chosen.append(p)
    if not chosen and from_platform:
        chosen = [from_platform]
    if not chosen and stack in PLATFORMS:
        chosen = [stack]
    return chosen


# --- the live config, read-only ----------------------------------------------

def _deep_merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in over.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def _default_fetch(url: str, api_key: str) -> dict:
    from . import inspectcfg as _inspectcfg

    return _inspectcfg._http_get_json(
        url, headers={"Authorization": f"Bearer {api_key}",
                      "Accept": "application/json"})


def read_live(platform: str, *, agent_id: Optional[str] = None,
              call_id: Optional[str] = None, api_key: Optional[str] = None,
              fetch: Optional[Callable[[str, str], dict]] = None) -> dict:
    """Read an agent's config as it ran, with GETs only.

    Vapi: ``GET /call/{id}`` first (a transient ``assistant`` or
    ``assistantOverrides`` wins over the saved assistant), then
    ``GET /assistant/{id}``. Retell: ``GET /v2/get-call/{id}`` gives the
    ``agent_id`` and ``agent_version`` that ran, then
    ``GET /get-agent/{id}?version=N``. Returns ``{"config", "source",
    "target"}``; raises ValueError on a missing id or an HTTP failure."""
    if platform not in LIVE_PLATFORMS:
        raise ValueError(f"live config reads cover {', '.join(LIVE_PLATFORMS)} only")
    if not (agent_id or call_id):
        raise ValueError("needs --agent-id or --call-id")
    fetch = fetch or _default_fetch
    if platform == "vapi":
        # https://docs.vapi.ai/api-reference/calls/get
        # https://docs.vapi.ai/api-reference/assistants/get
        base = "https://api.vapi.ai"
        overrides: dict = {}
        transient = None
        if call_id:
            call = fetch(f"{base}/call/{call_id}", api_key)
            if not isinstance(call, dict):
                raise ValueError("Vapi call: expected a JSON object")
            transient = call.get("assistant") if isinstance(call.get("assistant"), dict) else None
            overrides = call.get("assistantOverrides") or {}
            agent_id = agent_id or call.get("assistantId")
        if transient is not None:
            cfg = transient
            target = f"call {call_id} (transient assistant)"
        elif agent_id:
            cfg = fetch(f"{base}/assistant/{agent_id}", api_key)
            if not isinstance(cfg, dict):
                raise ValueError("Vapi assistant: expected a JSON object")
            target = f"assistant {agent_id}"
        else:
            raise ValueError("the Vapi call names no assistant")
        if isinstance(overrides, dict) and overrides:
            cfg = _deep_merge(cfg, overrides)
            target += " + call overrides"
        return {"config": cfg, "source": "live", "target": target}
    # Retell
    # https://docs.retellai.com/api-references/get-call
    # https://docs.retellai.com/api-references/get-agent
    base = "https://api.retellai.com"
    version = None
    if call_id:
        call = fetch(f"{base}/v2/get-call/{call_id}", api_key)
        if not isinstance(call, dict):
            raise ValueError("Retell call: expected a JSON object")
        agent_id = agent_id or call.get("agent_id")
        version = call.get("agent_version")
    if not agent_id:
        raise ValueError("the Retell call names no agent")
    url = f"{base}/get-agent/{agent_id}"
    if isinstance(version, int) and not isinstance(version, bool):
        url += f"?version={version}"
    cfg = fetch(url, api_key)
    if not isinstance(cfg, dict):
        raise ValueError("Retell agent: expected a JSON object")
    target = f"agent {agent_id}" + (f" version {version}" if version is not None else "")
    return {"config": cfg, "source": "live", "target": target}


def live_context(from_platform: Optional[str], *, agent_id: Optional[str],
                 call_id: Optional[str],
                 fetch: Optional[Callable[[str, str], dict]] = None
                 ) -> Tuple[Dict[str, dict], List[str]]:
    """``({platform: live record}, notes)`` for ``check --from``. A missing
    key, id or a failed read leaves the fixes at direction + suggested value
    and adds one note; it never fails the check."""
    if from_platform not in LIVE_PLATFORMS:
        return {}, []
    if not (agent_id or call_id):
        return {}, [f"add --agent-id or --call-id to read the live "
                    f"{from_platform} config (from X to Y)"]
    from . import capture as _capture

    try:
        creds = _capture.resolve_creds(from_platform)
    except ValueError:
        # The NAMES of the environment variables the platform reads, never a value.
        spec = _capture.CONNECT_SPECS[from_platform]
        names = " / ".join(spec["env"][field] for field in spec["fields"])
        return {}, [f"no {names}: fixes show the direction and a suggested "
                    "value only"]
    try:
        rec = read_live(from_platform, agent_id=agent_id, call_id=call_id,
                        api_key=creds["api_key"], fetch=fetch)
    except ValueError as exc:
        return {}, [f"could not read the live {from_platform} config "
                    f"({exc}); fixes show the direction and a suggested "
                    "value only"]
    return {from_platform: rec}, [f"live config: {from_platform} {rec['target']}"]
