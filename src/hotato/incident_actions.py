"""The one rule for which moments of a call can become a test.

Every surface that offers to turn a moment into a yield/hold test (the CLI,
the scan and rank output, MCP, the monitor, the cloud views, the browser port)
asks this module instead of keeping its own copy of the rule.

The rule: a yield/hold test measures what the agent does when the caller cuts
in. So only a BARGE-IN or a TALK-OVER moment (scan kinds
``overlap_while_agent_talking`` and ``agent_start_during_caller``) on a
two-channel recording with a verdict-eligible channel mapping can be pinned.
Dead air, a slow reply and a suspected echo carry no such moment; pinning one
would test a different moment than the one picked, and could pass.

A path that finds its own moment from a time (``--onset``) must find a moment
of the same kind within :data:`ONSET_TOLERANCE_SEC` of the one selected, or it
refuses (:func:`check_rederived`).

``spec/incident_actions_vectors.json`` holds cases of this rule (an incident in,
the eligible actions and the refusal text out); the browser port is checked
against the same file.
"""

from __future__ import annotations

import dataclasses
import re
from typing import Any, Dict, Iterable, List, Optional, Sequence

from ._advice import quote_path, quote_word

__all__ = [
    "ONSET_TOLERANCE_SEC",
    "PINNABLE_KINDS",
    "SCAN_KIND_TO_KIND",
    "Action",
    "ActionRefused",
    "Incident",
    "alternatives_for",
    "check_action",
    "check_rederived",
    "command_for",
    "eligible_actions",
    "eligible_actions_json",
    "kind_label",
    "normalize",
    "not_pinnable_line",
    "refusal_message",
    "span_of",
]

ONSET_TOLERANCE_SEC = 0.02

#: What the caller's words showed (``reason`` of an incident, hotato.words).
STOPPED_FOR_AGREEMENT = "stopped_for_agreement"
STOP_WORD_IGNORED = "stop_word_ignored"
CUT_OFF_MID_SENTENCE = "cut_off_mid_sentence"

#: The incident kinds a yield/hold test can be made from.
PINNABLE_KINDS = ("barge-in", "talk-over")

_LABELS = {
    "barge-in": "BARGE-IN",
    "talk-over": "TALK-OVER",
    "dead-air": "DEAD AIR",
    "latency-spike": "LATENCY SPIKE",
    "echo-suspected": "ECHO SUSPECTED",
}

#: scan candidate kind -> incident kind. ``long_response_gap`` is dead air from
#: 5 s, a slow reply under it (the autopsy's own bar).
SCAN_KIND_TO_KIND = {
    "overlap_while_agent_talking": "barge-in",
    "agent_start_during_caller": "talk-over",
    "long_response_gap": "dead-air",
    "agent_stop_no_caller": "dead-air",
    "echo_correlated_activity": "echo-suspected",
}
_DEAD_AIR_CRITICAL_SEC = 5.0

_YIELD_HOLD = ("yield", "hold")

_TEMPLATE = (
    "This is a {KIND} moment ({detail}). A yield/hold test measures what the "
    "agent does when the caller cuts in, so pinning it would test a different "
    "moment and could pass. Pin a BARGE-IN or TALK-OVER row instead"
    "{alternatives}, or fix the {kind_lower} and run hotato check again."
)

_MONO_MESSAGE = (
    "This moment was measured best-effort on a mono (one-channel) recording. "
    "A yield/hold test needs the two-channel deterministic path (caller and "
    "agent on separate channels). Export a two-channel recording and run "
    "hotato check again."
)
_NOISE_MESSAGE = (
    "Cannot pin: noise or other voices on this recording are counted as talking, "
    "and a saved test would count them, so this moment may not be the caller. Pin "
    "a call with less background sound. Only if you listened and heard the caller cut in at a "
    "time that hotato check lists, name that time yourself: "
    "hotato pin --stereo CALL.wav --onset SECONDS --expect yield --id my-call "
    "--out contracts (--expect hold if the agent was right to talk on)."
)
_PAUSE_MESSAGE = (
    "Cannot pin: the agent began to answer in a caller's pause. A yield/hold test "
    "measures what it does once the caller cuts in, and this agent stopped then, so "
    "the test would pass."
)
_AGENT_PAUSE_MESSAGE = (
    "Cannot pin: the caller spoke in a pause between two of the agent's sentences. A "
    "yield/hold test begins with the caller, and the agent is silent then, so even an "
    "agent that talked on would fail it."
)

_NOT_ELIGIBLE_MESSAGE = (
    "The caller and agent channels of this recording could not be confirmed, "
    "so a yield/hold test would not give a verdict. Run hotato check again "
    "and name the caller's channel with --caller-channel left or right. If "
    "that is refused too, each channel carries the other voice: export them "
    "separately."
)


class ActionRefused(ValueError):
    """An action the rule does not allow. ``code`` is one of ``not-pinnable``,
    ``mono``, ``channels``, ``bad-expect``, ``moved``; the message is the text
    every surface shows. A ValueError, so the CLI exits 2 with it."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


#: What an incident says about being pinned; a copy that drops these offers a
#: refused one.
PIN_FLAGS = ("two_channel", "verdict_eligible", "crosstalk_verdict_refused",
             "noise_verdict_refused", "agent_paused")


@dataclasses.dataclass(frozen=True)
class Incident:
    kind: str                       # barge-in | talk-over | dead-air | latency-spike | echo-suspected
    t_sec: float
    end_sec: Optional[float] = None
    caller_channel: Optional[int] = None
    agent_channel: Optional[int] = None
    source_digest: str = ""         # apx id or file hash
    two_channel: bool = True        # False: measured best-effort on one channel
    verdict_eligible: bool = True
    crosstalk_verdict_refused: bool = False
    noise_verdict_refused: bool = False
    reason: Optional[str] = None    # what the caller's words showed (hotato.words)
    agent_paused: bool = False      # the agent was between two sentences at t_sec


@dataclasses.dataclass(frozen=True)
class Action:
    name: str
    default_expect: str
    expects: tuple = _YIELD_HOLD

    def as_dict(self) -> Dict[str, Any]:
        return {"default_expect": self.default_expect,
                "expects": list(self.expects)}


def kind_label(kind: str) -> str:
    return _LABELS.get(kind, str(kind).replace("-", " ").upper())


def _num(v) -> Optional[float]:
    try:
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None


def _kind_from(obj: dict) -> str:
    """The incident kind of an autopsy incident (``kind_key``), a scan
    candidate (``kind`` / ``scan_kind``), a monitor or cloud incident (``type``
    with ``_`` or ``-``), or a label ("DEAD AIR")."""
    if obj.get("echo_covered"):
        return "echo-suspected"
    scan_kind = obj.get("scan_kind")
    if scan_kind in SCAN_KIND_TO_KIND:
        scan_kind_kind = SCAN_KIND_TO_KIND[scan_kind]
    else:
        scan_kind_kind = None
    for key in ("kind_key", "type", "kind"):
        raw = obj.get(key)
        if not isinstance(raw, str):
            continue
        low = raw.strip().lower().replace("_", "-").replace(" ", "-")
        if low in _LABELS:
            return low
        if raw in SCAN_KIND_TO_KIND:
            k = SCAN_KIND_TO_KIND[raw]
            if raw == "long_response_gap":
                d = obj.get("durations") or {}
                gap = _num(d.get("gap_sec"))
                if gap is not None and gap < _DEAD_AIR_CRITICAL_SEC:
                    return "latency-spike"
            return k
    if scan_kind_kind:
        return scan_kind_kind
    return "unknown"


def span_of(obj: dict) -> tuple:
    """``(start, end)`` seconds of a scan candidate or incident dict."""
    t = _num(obj.get("t_sec"))
    if t is None:
        t = _num(obj.get("at_s"))
    if t is None:
        t = _num(obj.get("start_sec"))
    d = obj.get("durations") or obj.get("measurements") or {}
    length = None
    for key in ("overlap_sec", "gap_sec", "trailing_silence_sec", "activity_sec", "silence_sec"):
        length = _num(d.get(key))
        if length is not None:
            break
    end = _num(obj.get("end_sec"))
    if end is None and t is not None and length is not None:
        end = t + length
    return t, end


def normalize(obj: dict, **extra) -> Incident:
    """An :class:`Incident` from an autopsy incident, a scan candidate, a
    monitor/cloud incident dict or the shared vectors' fields. ``extra``
    overrides fields (``source_digest``, ``two_channel``, ...)."""
    t, end = span_of(obj)
    fields = dict(
        kind=_kind_from(obj),
        t_sec=0.0 if t is None else t,
        end_sec=end,
        caller_channel=obj.get("caller_channel"),
        agent_channel=obj.get("agent_channel"),
        source_digest=str(obj.get("source_digest") or ""),
        two_channel=bool(obj.get("two_channel", True)),
        verdict_eligible=bool(obj.get("verdict_eligible", True)),
        crosstalk_verdict_refused=bool(obj.get("crosstalk_verdict_refused")),
        noise_verdict_refused=bool(obj.get("noise_verdict_refused")),
        reason=obj.get("reason") if isinstance(obj.get("reason"), str) else None,
        agent_paused=bool(obj.get("agent_paused")),
    )
    fields.update(extra)
    return Incident(**fields)


def eligible_actions(inc: Incident) -> Dict[str, Action]:
    """``{"pin": Action}`` for a barge-in or talk-over on a two-channel,
    verdict-eligible recording, else ``{}``."""
    if (inc.kind in PINNABLE_KINDS and inc.two_channel
            and inc.verdict_eligible and inc.reason != CUT_OFF_MID_SENTENCE
            and not inc.agent_paused):
        # Stopping for a mere "yes" is wrong: the agent should have talked on.
        return {"pin": Action("pin", "hold" if inc.reason == STOPPED_FOR_AGREEMENT else "yield")}
    return {}


def eligible_actions_json(inc: Incident) -> Dict[str, Any]:
    """The JSON shape MCP check/scan output carries per incident."""
    return {k: v.as_dict() for k, v in eligible_actions(inc).items()}


def _detail(inc: Incident) -> str:
    span = None
    if inc.end_sec is not None and inc.end_sec > inc.t_sec:
        span = inc.end_sec - inc.t_sec
    if inc.kind == "dead-air":
        if span is not None:
            return f"{span:.2f} s of silence from {inc.t_sec:.2f} s"
        return f"silence from {inc.t_sec:.2f} s"
    if inc.kind == "latency-spike":
        if span is not None:
            return f"a wait of {span:.2f} s from {inc.t_sec:.2f} s"
        return f"a slow reply from {inc.t_sec:.2f} s"
    if inc.kind == "echo-suspected":
        return (f"the caller channel may carry the agent's own audio at "
                f"{inc.t_sec:.2f} s")
    if span is not None:
        return f"{span:.2f} s of overlap from {inc.t_sec:.2f} s"
    return f"at {inc.t_sec:.2f} s"


def alternatives_for(items: Iterable[tuple]) -> List[str]:
    """The refs of the eligible rows from ``(ref, Incident)`` pairs."""
    return [ref for ref, inc in items if eligible_actions(inc)]


def refusal_message(inc: Incident, alternatives: Sequence[str] = ()) -> str:
    """The shared text for a moment that cannot be pinned. The browser port
    copies :data:`_TEMPLATE` verbatim."""
    label = kind_label(inc.kind)
    alt = (" (" + ", ".join(alternatives) + ")") if alternatives else ""
    template = _TEMPLATE
    if inc.kind == "echo-suspected":
        template = template.replace("a {KIND}", "an {KIND}")
    return template.format(
        KIND=label, detail=_detail(inc), alternatives=alt,
        kind_lower="suspected echo" if inc.kind == "echo-suspected" else label.lower())


def not_pinnable_line(inc: Incident) -> str:
    """The short per-row line for a rank list: ``not pinnable: dead air
    (silence timing)``."""
    if not inc.two_channel:
        return "not pinnable: mono recording (a test needs two channels)"
    if inc.kind in PINNABLE_KINDS and not inc.verdict_eligible:
        if inc.crosstalk_verdict_refused:
            return "not pinnable: cross-channel leakage"
        if inc.noise_verdict_refused:
            return "not pinnable: noise or other voices counted as talking (--onset names a moment you heard)"
        return "not pinnable: channel mapping not confirmed"
    if inc.reason == CUT_OFF_MID_SENTENCE:
        return "not pinnable: the agent began in a caller's pause and stopped when the caller went on"
    if inc.agent_paused:
        return "not pinnable: the caller spoke in a pause of the agent"
    why = {
        "dead-air": "silence timing",
        "latency-spike": "silence timing",
        "echo-suspected": "possibly leaked audio; listen to this moment",
    }.get(inc.kind, "no caller cut-in")
    return f"not pinnable: {kind_label(inc.kind).lower()} ({why})"


def check_action(inc: Incident, action: str = "pin",
                 expect: Optional[str] = None,
                 alternatives: Sequence[str] = ()) -> str:
    """Return the expect decision to use (``expect`` or the default), or raise
    :class:`ActionRefused` with the shared message."""
    if action != "pin":
        raise ActionRefused("bad-action", f"unknown action {action!r}")
    if not inc.two_channel:
        raise ActionRefused("mono", _MONO_MESSAGE)
    if inc.kind not in PINNABLE_KINDS:
        if inc.crosstalk_verdict_refused:
            # No other row of this recording can be pinned either.
            from .trust import LEAKAGE_REASON

            raise ActionRefused("channels", f"Cannot pin: {LEAKAGE_REASON}.")
        raise ActionRefused("not-pinnable", refusal_message(inc, alternatives))
    if not inc.verdict_eligible:
        if inc.crosstalk_verdict_refused:
            from .trust import LEAKAGE_REASON

            raise ActionRefused("channels", f"Cannot pin: {LEAKAGE_REASON}.")
        raise ActionRefused("channels", _NOISE_MESSAGE if inc.noise_verdict_refused
                            else _NOT_ELIGIBLE_MESSAGE)
    if inc.reason == CUT_OFF_MID_SENTENCE:
        raise ActionRefused("not-pinnable", _PAUSE_MESSAGE)
    if inc.agent_paused:
        raise ActionRefused("not-pinnable", _AGENT_PAUSE_MESSAGE)
    act = eligible_actions(inc)["pin"]
    chosen = (str(expect).strip().lower() if expect else act.default_expect)
    if chosen not in act.expects:
        raise ActionRefused(
            "bad-expect", f"--expect must be 'yield' or 'hold', got {expect!r}")
    return chosen


def check_rederived(selected: Incident, found: Optional[Incident]) -> None:
    """A path that re-derived its own moment (from ``--onset``, a rescan) must
    land on the selected one: same kind, start within
    :data:`ONSET_TOLERANCE_SEC`. Otherwise it refuses, because it would pin a
    different moment than the one picked."""
    if found is None:
        raise ActionRefused(
            "moved",
            f"No matching moment was found at {selected.t_sec:.2f} s for the "
            f"{kind_label(selected.kind)} moment that was selected, so it "
            "was not pinned. Pin it again from the hotato check output.")
    if (found.kind != selected.kind
            or abs(found.t_sec - selected.t_sec) > ONSET_TOLERANCE_SEC + 1e-9):
        raise ActionRefused(
            "moved",
            f"The moment found at {found.t_sec:.2f} s "
            f"({kind_label(found.kind)}) is not the "
            f"{kind_label(selected.kind)} moment at {selected.t_sec:.2f} s "
            "that was selected, so it was not pinned. Pin it again from the "
            "hotato check output.")


def command_for(inc: Incident, action: str = "pin", *, ref: str,
                expect: Optional[str] = None) -> str:
    """The exact command for this row. ``ref`` is ``apx-<id>#<rank>`` (a
    ``hotato check`` incident) or ``FILE#N`` (a scan result file). Raises
    :class:`ActionRefused` for a row that cannot be pinned."""
    chosen = check_action(inc, action, expect)
    if re.fullmatch(r"apx-[0-9a-f]{12}(?:#[0-9]+)?", ref):
        base = f"hotato pin {quote_word(ref)}"
        return base if chosen == "yield" else f"{base} --expect {chosen}"
    return f"hotato pin --promote {quote_path(ref)} --expect {chosen}"
