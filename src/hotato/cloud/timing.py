"""The timing layer of the app: one definition per turn-timing metric, computed
by the same engine ``hotato check`` runs, and the glossary every page renders.

Four faults, named the same on every surface of the app:

  talk-over             the agent started speaking while the caller still had
                        the floor (scanner kind ``agent_start_during_caller``;
                        the CLI's "talk-over").
  missed interruption   the caller started speaking while the agent was talking
                        and the agent did not go quiet inside the scanner's
                        search window (scanner kind ``overlap_while_agent_talking``
                        with no yield; the CLI's "barge-in" it did not stop for).
  dead air              a silence on both channels of 5.0 s or more (the CLI's
                        "dead air": the autopsy's critical bar).
  slow reply            a response gap of 2.0 s up to the dead-air bar: the
                        scanner's ``long_response_gap`` the CLI lists as a
                        "latency spike" (2.0 s is the scanner's minimum
                        reportable gap). A gap of 5.0 s or more is dead air.

The slow-reply count and events are the scanner's latency-spike incidents on
every path (a call measured on its recording, a call recomputed from stored
incidents, a producer's block, the alert rules), so a backfill never changes it.

Reply time is measured per caller turn: from the end of the caller's turn to
the onset of the agent's next speech, on the activity tracks the autopsy walks
(``autopsy_view.turn_data``). Those tracks carry the VAD's tail pad, so a reply
reads about 0.15-0.25 s shorter than the scanner's gap for the same silence
(which is measured from the caller's last frame of energy); a reply that
coincides with a scanner gap carries that gap as ``gap_s``, and the page's
slowest reply (``slowest_reply_s``) reads it, so one silence shows one number.
P50/P95 and ``reply_max_s`` stay ``turn_data``'s, equal to the CLI's tile. Nothing here detects anything: the incidents are
``hotato.autopsy.run_autopsy``'s, the reply times are ``turn_data``'s, and the
percentile is ``turn_checks._percentile`` (linear interpolation), so a number in
the app equals the number ``hotato check --format json`` gives for the same file.

A call carries its timing block in ``Call.timeline["timing"]`` (JSON, no schema
migration). A call stored before this layer, or pushed without a recording, is
recomputed on read from its stored incidents (:func:`call_timing`); reply times
need the recording, so :func:`backfill` measures every stored recording that
lacks a current block.

Standard library plus the hotato core; the cloud extra is needed only for
:func:`backfill` (it takes a database session).
"""

from __future__ import annotations

import os
import re
import shutil
import tempfile
from typing import Any, Dict, Iterable, List, Optional, Sequence

from .. import scan as _scan
from ..autopsy import DEAD_AIR_CRITICAL_SEC, TALK_OVER_CRITICAL_SEC
from ..autopsy_view import TURN_GAP_SEC
from ..turn_checks import _percentile

SCHEMA = "hotato.timing.v1"
# The CLI's reply-time threshold: the autopsy scorecard counts a reply "within
# threshold" at or under the scanner's minimum reportable gap (2.0 s), and the
# same 2.0 s is where a response gap becomes a "latency spike" incident.
SLOW_REPLY_S = float(_scan.DEFAULT_MIN_GAP_SEC)
DEAD_AIR_S = float(DEAD_AIR_CRITICAL_SEC)
TALK_OVER_CRITICAL_S = float(TALK_OVER_CRITICAL_SEC)
SEARCH_WINDOW_S = 3.0  # scan ScanConfig.max_search_sec default, as the detail prints it

TALK_OVER, MISSED, DEAD_AIR, SLOW = "talk-over", "missed interruption", "dead air", "slow reply"
FAULTS = (TALK_OVER, MISSED, DEAD_AIR, SLOW)
# Stable keys for the four faults (URLs, JSON, alert rules).
FAULT_KEYS = {TALK_OVER: "talk-over", MISSED: "missed-interruption", DEAD_AIR: "dead-air",
              SLOW: "slow-reply"}
# The engine's stored incident types (what ``hotato check`` prints as kind_key
# and the monitor stores as Call.incidents[].type), mapped to the four faults.
# "barge-in" is a missed interruption only when the agent did not go quiet; a
# barge-in the agent yielded to (late) is no fault (see fault_of).
INCIDENT_FAULT = {"talk-over": TALK_OVER, "barge-in": MISSED, "dead-air": DEAD_AIR,
                  "latency-spike": SLOW}
# The plain words for the faults, in ONE place (issues, reports, the alert rule
# form and the sentences about rules all read these). FAULT_WORDS: the fault as a
# title or a sentence about the agent. FAULT_PHRASES: the fault inside a
# sentence ("Alert when a missed interruption is found ..."). FAULT_NAMES: the
# short label of a choice in the rule form. Keys: FAULT_KEYS values and the
# engine's incident types ("barge-in", "latency-spike") for the rule form.
FAULT_WORDS = {
    "talk-over": "The agent talked over the caller",
    "missed-interruption": "The agent kept talking when the caller cut in",
    "dead-air": "Long silence on the call",
    # one channel shows a silence, not who was waiting: a title true on both
    "slow-reply": f"Silence of {SLOW_REPLY_S:g} to {DEAD_AIR_S:g} s on the call",
}
FAULT_PHRASES = {
    "any": "any fault", "talk-over": "a talk-over", "missed-interruption": "a missed interruption",
    "barge-in": "a missed interruption", "dead-air": "a long silence",
    "slow-reply": "a slow reply", "latency-spike": "a slow reply",
    "echo-suspected": "an echo",
}
FAULT_NAMES = {"any": "any fault", "barge-in": "missed interruption", "talk-over": "talk-over",
               "dead-air": "dead air", "latency-spike": "slow reply",
               "echo-suspected": "echo suspected"}


def fault_words(fault: str) -> str:
    """The plain title of a fault, given its name ("dead air") or its key."""
    return FAULT_WORDS.get(FAULT_KEYS.get(fault, fault), fault)


# Old names the app used, kept readable on old links and saved rules.
OLD_NAMES = {"barge-in": MISSED, "latency spike": SLOW, "latency-spike": SLOW,
             "latency_spike": SLOW, "dead-air": DEAD_AIR, "talk_over": TALK_OVER,
             "missed-interruption": MISSED, "slow-reply": SLOW,
             "stability score": None, "voice stability score": None}

# ------------------------------------------------------------------ glossary

GLOSSARY: Dict[str, Dict[str, Any]] = {
    "reply_time": {
        "name": "Reply time", "unit": "s",
        "definition": "Per caller turn: from the end of the caller's speech to the onset of "
                      "the agent's next speech. Caller speech with pauses under "
                      f"{TURN_GAP_SEC:g} s is one turn. A turn the agent was already talking "
                      "at, or after which the caller spoke again first, has no reply time.",
        "how": "Measured on the recording's two channels by the same engine as "
               "`hotato check` (the reply-time tile).",
    },
    "reply_p50": {
        "name": "Reply time P50", "unit": "s",
        "definition": "The median reply time: half the replies were this fast or faster.",
        "how": "Linear interpolation between the two nearest replies. For a project or "
               "period, pooled across every turn of every call, not an average of call medians.",
    },
    "reply_p95": {
        "name": "Reply time P95", "unit": "s",
        "definition": "95 in 100 replies were this fast or faster.",
        "how": "Linear interpolation between the two nearest replies. For a project or "
               "period, pooled across every turn of every call.",
    },
    "reply_max": {
        "name": "Slowest reply", "unit": "s",
        "definition": "The longest reply time of the call. A reply that is the same silence "
                      "as a gap the scanner measured reads that gap, so it matches the dead-air "
                      "or slow-reply seconds of that moment.", "how": "",
    },
    "slow_reply": {
        "name": "Slow reply", "unit": "", "fault": True, "threshold_s": SLOW_REPLY_S,
        "definition": f"The caller finished and the agent stayed silent for {SLOW_REPLY_S:g} s "
                      f"up to {DEAD_AIR_S:g} s. On a one-channel recording: any silence of that "
                      "length, whoever was to speak next.",
        "how": f"The latency-spike incidents of `hotato check` (gaps of {SLOW_REPLY_S:g} s or "
               f"more, measured from the caller's last sound). A gap of {DEAD_AIR_S:g} s or "
               "more is dead air instead.",
    },
    "talk_over": {
        "name": "Talk-over", "unit": "s", "fault": True,
        "threshold_s": TALK_OVER_CRITICAL_S,
        "definition": "The agent started speaking while the caller still had the floor. "
                      "Seconds: how long both spoke at once at that moment.",
        "how": f"Critical over {TALK_OVER_CRITICAL_S:g} s of overlap, as in `hotato check`.",
    },
    "missed_interruption": {
        "name": "Missed interruption", "unit": "s", "fault": True,
        "threshold_s": SEARCH_WINDOW_S,
        "definition": "The caller started speaking while the agent was talking, and the agent "
                      f"did not go quiet within {SEARCH_WINDOW_S:g} s. Seconds: how long the "
                      "agent kept talking over the caller.",
        "how": "Critical over "
               f"{TALK_OVER_CRITICAL_S:g} s of overlap, as in `hotato check` (\"barge-in\").",
    },
    "dead_air": {
        "name": "Dead air", "unit": "s", "fault": True, "threshold_s": DEAD_AIR_S,
        "definition": f"Silence on both channels of {DEAD_AIR_S:g} s or more: after the caller "
                      "finished, or after the agent stopped with nothing following.",
        "how": "The dead-air incidents of `hotato check`.",
    },
    "overlap": {
        "name": "Both talking", "unit": "s",
        "definition": "Seconds both voices were active at the overlap moments the scanner "
                      "listed, split by who cut in and whether the agent yielded: talk-over "
                      "(the agent cut in) + missed interruption (the caller cut in, the agent "
                      "kept talking) + yielded (the caller cut in, the agent stopped).",
        "how": "Sum of the scanner's measured overlap per moment.",
    },
    "talk_over_rate": {
        "name": "Talk-over rate", "unit": "s/min",
        "definition": "Talk-over seconds per minute of call.",
        "how": "For a period: all talk-over seconds divided by all call minutes.",
    },
    "dead_air_rate": {
        "name": "Dead-air rate", "unit": "%",
        "definition": "Share of calls with at least one dead air.",
        "how": "Calls with a dead air divided by calls measured in the period.",
    },
    "slow_reply_rate": {
        "name": "Slow-reply rate", "unit": "%",
        "definition": "Share of the measured replies that were slow.",
        "how": f"Replies that ended a silence of {SLOW_REPLY_S:g} s up to {DEAD_AIR_S:g} s, "
               "divided by all measured replies. A wait no reply ended is counted as a slow "
               "reply on its call, not in this rate.",
    },
    "longest_silence": {
        "name": "Longest silence", "unit": "s",
        "definition": f"The longest gap of {SLOW_REPLY_S:g} s or more the scanner reported "
                      "(slow reply or dead air).",
        "how": "",
    },
}


def glossary() -> List[Dict[str, Any]]:
    """The definitions in page order, each with its ``key``: render as the
    glossary page and as the tooltip of every number with that key."""
    return [dict(v, key=k, fault=bool(v.get("fault"))) for k, v in GLOSSARY.items()]


def fault_name(name: Optional[str]) -> Optional[str]:
    """Any name the app or the CLI used for a fault, as one of :data:`FAULTS`
    (None for a name that is no fault, such as the retired stability score)."""
    if not name:
        return None
    n = str(name).strip().lower()
    if n in FAULTS:
        return n
    for k, v in FAULT_KEYS.items():
        if n == v:
            return k
    return INCIDENT_FAULT.get(n, OLD_NAMES.get(n))


# ----------------------------------------------------------------- incidents

_NUM = r"([0-9]+(?:\.[0-9]+)?)"


def _detail_num(detail: str, key: str) -> Optional[float]:
    mt = re.search(re.escape(key) + r"=" + _NUM + "s", detail or "")
    return float(mt.group(1)) if mt else None


def fault_of(inc: Dict[str, Any]) -> Optional[str]:
    """The fault one incident is (stored shape {type, severity, at_s, detail} or
    the autopsy shape {kind_key, measurements, ...}); None when it is none of
    the four (an echo caveat, or an interruption the agent yielded to)."""
    kind = inc.get("kind_key") or inc.get("type")
    fault = INCIDENT_FAULT.get(str(kind or ""))
    if fault == MISSED and _scan.says_yielded(str(inc.get("detail") or "")):
        return None
    return fault


def _size(inc: Dict[str, Any]) -> Optional[float]:
    """The measured size of an incident: overlap or gap seconds."""
    m = inc.get("measurements")
    if isinstance(m, dict):
        for k in ("overlap_sec", "gap_sec", "trailing_silence_sec", "silence_sec"):
            v = m.get(k)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                return float(v)
    detail = str(inc.get("detail") or "")
    for k in ("overlap", "gap", "trailing silence", "silence"):
        v = _detail_num(detail, k)
        if v is not None:
            return v
    return None


def _events(incidents: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out = []
    for inc in incidents:
        if not isinstance(inc, dict):
            continue
        kind = str(inc.get("kind_key") or inc.get("type") or "")
        at = inc.get("t_sec", inc.get("at_s"))
        try:
            at = float(at)
        except (TypeError, ValueError):
            continue
        size = _size(inc)
        yielded = kind == "barge-in" and _scan.says_yielded(str(inc.get("detail") or ""))
        out.append({"fault": fault_of(inc), "type": kind, "at_s": round(at, 3),
                    "size_s": None if size is None else round(size, 3),
                    "end_s": None if size is None else round(at + size, 3),
                    "severity": str(inc.get("severity") or "").lower(),
                    "yielded": yielded, "detail": str(inc.get("detail") or "")})
    out.sort(key=lambda e: e["at_s"])
    return out


# --------------------------------------------------------------- the block

def _r(x: Optional[float], nd: int = 3) -> Optional[float]:
    return None if x is None else round(float(x), nd)


# A reply and a scanner gap are the same silence when the gap ends at the
# reply's agent onset and starts at most the VAD tail pad (plus frame rounding)
# before the reply's turn end.
_SAME_ONSET_S = 0.02
_MAX_PAD_S = 0.5


def _gap_for(r: Dict[str, Any], gaps: Sequence[Dict[str, Any]]) -> Optional[float]:
    """The scanner gap that is the same silence as reply ``r``, else None."""
    end, onset = r.get("end_s"), r.get("onset_s")
    if end is None or onset is None:
        return None
    for g in gaps:
        g_end = g["at_s"] + g["size_s"]
        if (abs(g_end - float(onset)) <= _SAME_ONSET_S
                and -_SAME_ONSET_S <= float(end) - g["at_s"] <= _MAX_PAD_S):
            return g["size_s"]
    return None


def build(*, incidents: Sequence[Dict[str, Any]], duration_s: Optional[float],
          replies: Optional[Sequence[Dict[str, Any]]], mode: str = "stereo",
          source: str = "recording") -> Dict[str, Any]:
    """The timing block of one call from the engine's incidents and the reply
    list ([{"end_s", "onset_s", "reply_s"}], None when not measured).

    ``mode`` "stereo" measures talk-over and interruptions; "mono" or
    "unknown" (a stored call whose channel count was never recorded) leaves
    them None (unmeasured). The slow-reply count and events are the
    incidents' latency spikes whatever the replies say."""
    ev = _events(incidents)
    stereo = mode == "stereo"

    def of(fault):
        return [e for e in ev if e["fault"] == fault]

    # An event whose length nobody sent leaves the seconds unmeasured (None):
    # counting it as 0 would show a fault as no time at all.
    def total(items):
        sizes = [e["size_s"] for e in items]
        return None if None in sizes else round(sum(sizes, 0.0), 3)

    def longest(items):
        sizes = [e["size_s"] for e in items]
        return None if None in sizes else round(max(sizes, default=0.0), 3)

    to, mi, da, sl = of(TALK_OVER), of(MISSED), of(DEAD_AIR), of(SLOW)
    yielded = [e for e in ev if e["yielded"]]
    gap_events = [e for e in ev if e["type"] in ("dead-air", "latency-spike")
                  and e["size_s"] is not None]
    rows = None
    if replies is not None:
        rows = []
        for r in replies:
            row = {k: r.get(k) for k in ("end_s", "onset_s", "reply_s")}
            g = _gap_for(row, gap_events)
            if g is not None:
                row["gap_s"] = g
            rows.append(row)
    vals = [float(r["reply_s"]) for r in rows] if rows is not None else None
    shown = ([float(r.get("gap_s", r["reply_s"])) for r in rows] if rows is not None else None)
    minutes = (float(duration_s) / 60.0) if duration_s else None
    gaps = [e["size_s"] for e in gap_events]
    block: Dict[str, Any] = {
        "schema": SCHEMA, "source": source, "mode": mode,
        "duration_s": _r(duration_s),
        "thresholds": {"slow_reply_s": SLOW_REPLY_S, "dead_air_s": DEAD_AIR_S,
                       "talk_over_critical_s": TALK_OVER_CRITICAL_S},
        "replies": rows,
        "reply_count": None if vals is None else len(vals),
        "reply_p50_s": None if not vals else _percentile(vals, 0.5),
        "reply_p95_s": None if not vals else _percentile(vals, 0.95),
        "reply_max_s": None if not vals else round(max(vals), 3),
        # The slowest reply as the page shows it: a reply that is the same
        # silence as a scanner gap reads the gap, so it equals the dead-air or
        # slow-reply seconds beside it.
        "slowest_reply_s": None if not shown else round(max(shown), 3),
        # The scanner's latency spikes, on every path (the CLI's definition).
        "slow_reply_count": len(sl),
        "talk_over_count": len(to) if stereo else None,
        "talk_over_s": total(to) if stereo else None,
        "talk_over_max_s": longest(to) if stereo else None,
        "talk_over_rate": (round(total(to) / minutes, 3)
                           if stereo and minutes and total(to) is not None else None),
        "missed_interruption_count": len(mi) if stereo else None,
        "missed_interruption_s": total(mi) if stereo else None,
        "missed_interruption_max_s": longest(mi) if stereo else None,
        "yielded_interruption_count": len(yielded) if stereo else None,
        "overlap_s": total(to + mi + yielded) if stereo else None,
        "dead_air_count": len(da),
        "dead_air_longest_s": longest(da),
        "longest_silence_s": round(max(gaps, default=0.0), 3),
        "events": [e for e in ev if e["fault"] and (stereo or e["fault"] in (DEAD_AIR, SLOW))],
    }
    block["faults"] = {
        TALK_OVER: block["talk_over_count"], MISSED: block["missed_interruption_count"],
        DEAD_AIR: block["dead_air_count"], SLOW: block["slow_reply_count"]}
    return block


def from_event(ev_timing: Dict[str, Any], incidents: Sequence[Dict[str, Any]],
               duration_s: Optional[float]) -> Dict[str, Any]:
    """A producer's validated timing block (``schemas.validate_timing``) made
    consistent with the call's own incidents: the faults, events and gaps are
    rebuilt from the incidents (the same ones the alert rules read), the reply
    list is the producer's. A producer that sent reply figures without the
    list keeps its figures."""
    out = build(incidents=incidents, duration_s=duration_s if duration_s is not None
                else ev_timing.get("duration_s"), replies=ev_timing.get("replies"),
                mode=str(ev_timing.get("mode") or "stereo"), source="recording")
    if ev_timing.get("replies") is None:
        for k in ("reply_count", "reply_p50_s", "reply_p95_s", "reply_max_s"):
            out[k] = ev_timing.get(k)
        out["slowest_reply_s"] = ev_timing.get("reply_max_s")
    return out


def _replies_for(wav_path: str) -> List[Dict[str, Any]]:
    """Per-turn reply times on the recording, from the engine's own
    ``autopsy_view.scan_turn_data`` (the call ``hotato check`` makes), each with
    the caller-turn end and agent onset it was measured between."""
    from .. import autopsy_view as _view
    from .._engine.score import ScoreConfig

    cfg = ScoreConfig()
    rms_c, rms_a, hop, sr, _dur = _scan.windowed_frame_rms(wav_path, 0, 1, cfg.frame_ms,
                                                            cfg.hop_ms)
    td = _view.scan_turn_data(rms_c, rms_a, hop, cfg,
                              _scan.pitch_reader(wav_path, 0, hop, sr))
    values = list(td["reply_times_sec"])
    spans = list(td.get("reply_spans_sec") or [])
    if len(spans) != len(values):
        return [{"end_s": None, "onset_s": None, "reply_s": v} for v in values]
    return [{"end_s": s, "onset_s": o, "reply_s": v} for (s, o), v in zip(spans, values)]


def measure(path: str, result: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """The timing block of one recording. ``result`` is the autopsy result when
    the caller already ran ``hotato.autopsy.run_autopsy`` on ``path`` (the
    monitor does), so the scanner runs once; else it is run here."""
    from .. import autopsy as _autopsy

    if result is None:
        result, _html = _autopsy.run_autopsy(path, embed_audio=False)
    mode = str(result.get("mode") or "stereo")
    replies = None
    if mode == "stereo":
        workdir = tempfile.mkdtemp(prefix="hotato-timing-")
        try:
            replies = _replies_for(_autopsy._resolve_input(path, workdir))
        finally:
            shutil.rmtree(workdir, ignore_errors=True)
    return build(incidents=result.get("incidents") or [],
                 duration_s=result.get("duration_sec"), replies=replies, mode=mode)


def current(block: Any) -> bool:
    return isinstance(block, dict) and block.get("schema") == SCHEMA


# Incident types only the two-channel scanner reports.
_STEREO_TYPES = ("talk-over", "barge-in")


def _stored_mode(call: Any, incs: Sequence[Dict[str, Any]]) -> str:
    """The channel mode of a stored call with no timing block: "stereo" when
    the monitor scored it (a call score is given to two-channel calls only) or
    it has a two-channel incident; else "unknown", so talk-over and
    interruptions read unmeasured, never "none"."""
    if getattr(call, "score", None) is not None:
        return "stereo"
    if any(str(i.get("type") or i.get("kind_key") or "") in _STEREO_TYPES for i in incs):
        return "stereo"
    return "unknown"


def call_timing(call: Any) -> Dict[str, Any]:
    """The timing block of a stored call: the one measured on its recording when
    present and current, else recomputed on read from its stored incidents
    (``source`` "incidents": no reply times, which need the recording)."""
    tl = getattr(call, "timeline", None)
    tl = tl if isinstance(tl, dict) else {}
    if current(tl.get("timing")):
        return tl["timing"]
    incs = [i for i in (getattr(call, "incidents", None) or []) if isinstance(i, dict)]
    return build(incidents=incs, duration_s=getattr(call, "duration_s", None), replies=None,
                 mode=_stored_mode(call, incs), source="incidents")


def store(call: Any, block: Dict[str, Any]) -> None:
    """Put a timing block on a call (a new dict, so the JSON column is marked
    changed), clearing any earlier failure mark."""
    tl = dict(call.timeline) if isinstance(call.timeline, dict) else {}
    tl["timing"] = block
    tl.pop("timing_error", None)
    call.timeline = tl


def failed(call: Any) -> Optional[str]:
    """The reason the call's recording could not be measured by this layer's
    schema, else None (a mark set by :func:`ensure` and :func:`backfill`, so
    neither retries a recording that cannot be scored)."""
    tl = call.timeline if isinstance(call.timeline, dict) else {}
    err = tl.get("timing_error")
    if isinstance(err, dict) and err.get("schema") == SCHEMA:
        return str(err.get("reason") or "not measurable")
    return None


def mark_failed(call: Any, reason: str) -> None:
    tl = dict(call.timeline) if isinstance(call.timeline, dict) else {}
    tl["timing_error"] = {"schema": SCHEMA, "reason": str(reason)[:300]}
    call.timeline = tl


def _measure_or_reason(wav_path: str, result: Optional[Dict[str, Any]] = None):
    """(block, None) or (None, reason). Any failure of one recording is a
    reason, never an exception: a non-WAV, a truncated or unreadable file, a
    recording the health gate refuses (ValueError), a decoder error."""
    try:
        return measure(wav_path, result), None
    except Exception as exc:  # noqa: BLE001 - one bad recording never stops a page or a run
        return None, f"{type(exc).__name__}: {exc}"


def ensure(call: Any, wav_path: Optional[str]) -> Dict[str, Any]:
    """The call's timing block, measured on ``wav_path`` and stored on the call
    when it has no current one and the recording is there (the call page with
    audio); else :func:`call_timing`. A recording that cannot be measured is
    marked (:func:`failed`) and not tried again. The caller commits."""
    tl = call.timeline if isinstance(call.timeline, dict) else {}
    if current(tl.get("timing")) or not wav_path or failed(call):
        return call_timing(call)
    block, reason = _measure_or_reason(wav_path)
    if block is None:
        mark_failed(call, reason)
        return call_timing(call)
    store(call, block)
    return block


def backfill(db: Any, artifact_root: str, *, project_id: Optional[str] = None,
             limit: int = 500, resolve=None, unmeasured_only: bool = False) -> Dict[str, int]:
    """Measure every stored call that keeps its recording but has no current
    timing block, and store the block. ``resolve(rel)`` returns the absolute
    recording path (default: ``artifact_root``/rel when it exists inside the
    root). Returns counts {"measured", "skipped", "failed"}: skipped is a call
    whose recording is not there or that an earlier run marked as not
    measurable; failed is a recording that failed on this run (it is marked
    with the reason, so the next run skips it). Idempotent: run it again and
    it measures nothing and fails nothing. ``unmeasured_only`` leaves out, in
    the query, every call whose timeline already names this layer's schema (a
    current block or a failure mark), so a periodic run over a measured
    database reads no rows; those calls are then not counted as skipped. The
    caller commits."""
    from sqlalchemy import String, cast, or_, select

    from . import db as m

    root = os.path.realpath(artifact_root)

    def _default(rel: str) -> Optional[str]:
        p = os.path.realpath(os.path.join(root, rel))
        return p if p.startswith(root + os.sep) and os.path.isfile(p) else None

    resolve = resolve or _default
    q = select(m.Call).where(m.Call.audio_path.is_not(None))
    if project_id:
        q = q.where(m.Call.project_id == project_id)
    if unmeasured_only:
        q = q.where(or_(m.Call.timeline.is_(None),
                        ~cast(m.Call.timeline, String).contains(f'"{SCHEMA}"')))
    counts = {"measured": 0, "skipped": 0, "failed": 0}
    for call in db.scalars(q.order_by(m.Call.ts.desc())):
        if counts["measured"] + counts["failed"] >= limit:
            break
        tl = call.timeline if isinstance(call.timeline, dict) else {}
        if current(tl.get("timing")):
            continue
        if failed(call):
            counts["skipped"] += 1
            continue
        path = resolve(call.audio_path)
        if not path:
            counts["skipped"] += 1
            continue
        block, reason = _measure_or_reason(path)
        if block is None:
            mark_failed(call, reason)
            counts["failed"] += 1
            continue
        store(call, block)
        counts["measured"] += 1
    db.flush()
    return counts


# ---------------------------------------------------------- the call page

def _plural(n: int, word: str, many: Optional[str] = None) -> str:
    return f"{n} {word if n == 1 else (many or word + 's')}"


def fact_rows(block: Dict[str, Any]) -> List[Dict[str, Any]]:
    """One row per fault for a call: its count, its measured seconds and its
    rule on the same row, from the one timing block (so a page never shows a
    pass beside a contradicting total). ``state``: pass, warn, fail, or
    unmeasured; ``at_s``: the first moment to seek to; ``glossary``: the key of
    the definition to show as the tooltip."""
    ev = block.get("events") or []
    rows = []
    for fault, gkey, count_key, secs_key, max_key in (
            (TALK_OVER, "talk_over", "talk_over_count", "talk_over_s", "talk_over_max_s"),
            (MISSED, "missed_interruption", "missed_interruption_count",
             "missed_interruption_s", "missed_interruption_max_s"),
            (DEAD_AIR, "dead_air", "dead_air_count", None, "dead_air_longest_s"),
            (SLOW, "slow_reply", "slow_reply_count", None, None)):
        mine = [e for e in ev if e["fault"] == fault]
        count = block.get(count_key)
        g = GLOSSARY[gkey]
        if count is None:
            state, value = "unmeasured", "not measured on this call"
        elif count == 0:
            state, value = "pass", "none"
        else:
            crit = any(e["severity"] == "critical" for e in mine)
            state = "fail" if crit else "warn"
            parts = [str(count)]
            if secs_key and block.get(secs_key) is not None:
                parts.append(f"{block[secs_key]:.2f} s in all")
            if max_key and block.get(max_key):
                parts.append(f"longest {block[max_key]:.2f} s")
            elif max_key and max_key in block and block[max_key] is None:
                parts.append("length not measured")
            value = ", ".join(parts)
        if fault == SLOW:
            # The count is the scanner's response gaps of 2 to 5 s (the CLI's
            # latency spikes); the reply figures beside it are turn_data's,
            # with the slowest reply reading the scanner's gap where the two
            # are the same silence.
            if count:
                longest_gap = max((e["size_s"] or 0.0 for e in mine), default=0.0)
                value = (f"{_plural(count, 'response gap')} of {SLOW_REPLY_S:g} to "
                         f"{DEAD_AIR_S:g} s, longest {longest_gap:.2f} s")
            n = block.get("reply_count")
            if n:
                slowest = block.get("slowest_reply_s")
                if slowest is None:
                    slowest = block.get("reply_max_s")
                value += (f"; {_plural(n, 'reply', 'replies')}: "
                          f"P50 {block['reply_p50_s']:.2f} s, P95 {block['reply_p95_s']:.2f} s, "
                          f"slowest {slowest:.2f} s")
            elif n == 0:
                value += "; no reply to measure"
            elif count:
                value += " (reply times need the recording)"
            rule = f"no response gap of {SLOW_REPLY_S:g} s or more"
        elif fault == DEAD_AIR:
            rule = f"no silence of {DEAD_AIR_S:g} s or more"
        else:
            rule = f"critical over {TALK_OVER_CRITICAL_S:g} s"
        rows.append({"fault": fault, "key": FAULT_KEYS[fault], "label": fault.capitalize(),
                     "state": state, "value": value, "rule": rule, "count": count,
                     "at_s": mine[0]["at_s"] if mine else None, "glossary": gkey,
                     "definition": g["definition"]})
    return rows


# ------------------------------------------------------------ aggregation

def summarize(blocks: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Pooled figures over many calls' timing blocks: reply P50/P95 across all
    turns (not an average of call figures), talk-over seconds per call minute,
    the share of calls with dead air, the share of slow replies, fault counts.
    A figure no call measured (no calls at all, or only calls that leave it
    unmeasured) is None, never 0: an empty day is a gap in a line."""
    replies = [float(r["reply_s"]) for b in blocks for r in (b.get("replies") or [])
               if r.get("reply_s") is not None]
    stereo = [b for b in blocks if b.get("talk_over_s") is not None and b.get("duration_s")]
    minutes = sum(float(b["duration_s"]) for b in stereo) / 60.0
    talk = sum(float(b["talk_over_s"]) for b in stereo)
    n = len(blocks)
    with_dead = sum(1 for b in blocks if (b.get("dead_air_count") or 0) > 0)

    def pooled(values):
        vals = [v for v in values if v is not None]
        return sum(vals) if vals else None

    slow = pooled(b.get("slow_reply_count") for b in blocks)
    # the rate: the measured replies that ended a slow-reply gap, per measured
    # reply. A wait nobody answered is in the count above, never in the rate.
    slow_measured = sum(1 for b in blocks for r in (b.get("replies") or [])
                        if r.get("reply_s") is not None and r.get("gap_s") is not None
                        and SLOW_REPLY_S <= float(r["gap_s"]) < DEAD_AIR_S)
    return {
        "calls": n,
        "calls_with_replies": sum(1 for b in blocks if b.get("replies")) if n else None,
        "turns": len(replies) if n else None,
        "reply_p50_s": _percentile(replies, 0.5),
        "reply_p95_s": _percentile(replies, 0.95),
        "reply_max_s": round(max(replies), 3) if replies else None,
        "slow_reply_count": slow,
        "slow_reply_rate": (round(slow_measured / len(replies), 4) if replies else None),
        "talk_over_s": round(talk, 3) if stereo else None,
        "call_minutes": round(minutes, 3) if stereo else None,
        "talk_over_rate": round(talk / minutes, 3) if minutes else None,
        "dead_air_calls": with_dead if n else None,
        "dead_air_rate": round(with_dead / n, 4) if n else None,
        "faults": {f: pooled((b.get("faults") or {}).get(f) for b in blocks) for f in FAULTS},
    }
