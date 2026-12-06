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
  slow reply            a reply time over 2.0 s, the threshold the CLI's
                        reply-time tile counts against (``within_threshold``).

Reply time is measured per caller turn: from the end of the caller's turn to
the onset of the agent's next speech, on the activity tracks the autopsy walks
(``autopsy_view.turn_data``). Nothing here detects anything: the incidents are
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
        "definition": "The longest reply time of the call.", "how": "",
    },
    "slow_reply": {
        "name": "Slow reply", "unit": "", "fault": True, "threshold_s": SLOW_REPLY_S,
        "definition": f"A reply time over {SLOW_REPLY_S:g} s.",
        "how": f"The {SLOW_REPLY_S:g} s threshold `hotato check` counts replies against. "
               f"A reply of {DEAD_AIR_S:g} s or more is also dead air.",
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
        "definition": f"Share of replies over {SLOW_REPLY_S:g} s.",
        "how": "Slow replies divided by all replies in the period.",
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
    if fault == MISSED and "agent went silent" in str(inc.get("detail") or ""):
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
        yielded = kind == "barge-in" and "agent went silent" in str(inc.get("detail") or "")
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


def build(*, incidents: Sequence[Dict[str, Any]], duration_s: Optional[float],
          replies: Optional[Sequence[Dict[str, Any]]], mode: str = "stereo",
          source: str = "recording") -> Dict[str, Any]:
    """The timing block of one call from the engine's incidents and the reply
    list ([{"end_s", "onset_s", "reply_s"}], None when not measured)."""
    ev = _events(incidents)
    stereo = mode == "stereo"

    def of(fault):
        return [e for e in ev if e["fault"] == fault]

    def total(items):
        return round(sum((e["size_s"] or 0.0 for e in items), 0.0), 3)

    def longest(items):
        return round(max((e["size_s"] or 0.0 for e in items), default=0.0), 3)

    to, mi, da, sl = of(TALK_OVER), of(MISSED), of(DEAD_AIR), of(SLOW)
    yielded = [e for e in ev if e["yielded"]]
    vals = [float(r["reply_s"]) for r in replies] if replies is not None else None
    minutes = (float(duration_s) / 60.0) if duration_s else None
    gaps = [e["size_s"] for e in ev if e["type"] in ("dead-air", "latency-spike")
            and e["size_s"] is not None]
    block: Dict[str, Any] = {
        "schema": SCHEMA, "source": source, "mode": mode,
        "duration_s": _r(duration_s),
        "thresholds": {"slow_reply_s": SLOW_REPLY_S, "dead_air_s": DEAD_AIR_S,
                       "talk_over_critical_s": TALK_OVER_CRITICAL_S},
        "replies": [dict(r) for r in replies] if replies is not None else None,
        "reply_count": None if vals is None else len(vals),
        "reply_p50_s": None if not vals else _percentile(vals, 0.5),
        "reply_p95_s": None if not vals else _percentile(vals, 0.95),
        "reply_max_s": None if not vals else round(max(vals), 3),
        # With the recording: replies over the threshold. Without it (recomputed
        # from stored incidents): the scanner's 2-5 s response gaps.
        "slow_reply_count": len(sl) if vals is None else sum(1 for v in vals if v > SLOW_REPLY_S),
        "talk_over_count": len(to) if stereo else None,
        "talk_over_s": total(to) if stereo else None,
        "talk_over_max_s": longest(to) if stereo else None,
        "talk_over_rate": (round(total(to) / minutes, 3) if stereo and minutes else None),
        "missed_interruption_count": len(mi) if stereo else None,
        "missed_interruption_s": total(mi) if stereo else None,
        "missed_interruption_max_s": longest(mi) if stereo else None,
        "yielded_interruption_count": len(yielded) if stereo else None,
        "overlap_s": round(total(to) + total(mi) + total(yielded), 3) if stereo else None,
        "dead_air_count": len(da),
        "dead_air_longest_s": longest(da),
        "longest_silence_s": round(max(gaps, default=0.0), 3),
        "events": [e for e in ev if e["fault"] and (vals is None or e["fault"] != SLOW)],
    }
    block["faults"] = {
        TALK_OVER: block["talk_over_count"], MISSED: block["missed_interruption_count"],
        DEAD_AIR: block["dead_air_count"], SLOW: block["slow_reply_count"]}
    if replies is not None:
        for r in replies:
            if r.get("reply_s") is not None and float(r["reply_s"]) > SLOW_REPLY_S:
                block["events"].append({
                    "fault": SLOW, "type": "reply", "at_s": _r(r.get("end_s")),
                    "size_s": _r(r["reply_s"]), "end_s": _r(r.get("onset_s")),
                    "severity": "critical" if float(r["reply_s"]) >= DEAD_AIR_S else "warning",
                    "yielded": False,
                    "detail": f"reply {float(r['reply_s']):.2f}s"})
        block["events"].sort(key=lambda e: (e["at_s"] is None, e["at_s"] or 0.0))
    return block


def _replies_for(wav_path: str) -> List[Dict[str, Any]]:
    """Per-turn reply times on the recording: ``autopsy_view.turn_data`` on the
    activity tracks the autopsy builds (same config, same VAD), paired with the
    caller turn each reply follows."""
    from .. import autopsy_view as _view
    from .._engine.score import ScoreConfig
    from .._engine.vad import energy_vad

    cfg = ScoreConfig()
    rms_c, rms_a, hop, _sr, _dur = _scan.windowed_frame_rms(wav_path, 0, 1, cfg.frame_ms,
                                                             cfg.hop_ms)
    caller = energy_vad(rms_c, hop, cfg.caller_vad).active
    agent = energy_vad(rms_a, hop, cfg.agent_vad).active
    td = _view.turn_data(caller, agent, hop, cfg.onset_min_run_sec)
    values = list(td["reply_times_sec"])
    # Place each reply on the call: the caller turn end and agent onset it was
    # measured between, walked exactly as turn_data walks them (frames, same
    # minimum run, same turn gap). The values stay the engine's; the times are
    # kept only when this walk reproduces every value.
    n = min(len(caller), len(agent))
    caller, agent = caller[:n], agent[:n]
    min_run = max(1, int(round(cfg.onset_min_run_sec / hop)))
    turn_gap = max(1, int(round(TURN_GAP_SEC / hop)))
    merged: List[List[int]] = []
    for s, e in _view._runs(caller, min_run):
        if merged and s - merged[-1][1] < turn_gap:
            merged[-1][1] = e
        else:
            merged.append([s, e])
    aruns = _view._runs(agent, min_run)
    placed: List[Dict[str, Any]] = []
    for idx, (_s, e) in enumerate(merged):
        if e >= n or agent[e]:
            continue
        nxt_agent = next((a for a, _ in aruns if a >= e), None)
        if nxt_agent is None:
            continue
        if idx + 1 < len(merged) and merged[idx + 1][0] < nxt_agent:
            continue
        placed.append({"end_s": round(e * hop, 3), "onset_s": round(nxt_agent * hop, 3),
                       "reply_s": round((nxt_agent - e) * hop, 3)})
    if [p["reply_s"] for p in placed] != values:
        return [{"end_s": None, "onset_s": None, "reply_s": v} for v in values]
    return placed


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
                 mode="stereo", source="incidents")


def store(call: Any, block: Dict[str, Any]) -> None:
    """Put a timing block on a call (a new dict, so the JSON column is marked
    changed)."""
    tl = dict(call.timeline) if isinstance(call.timeline, dict) else {}
    tl["timing"] = block
    call.timeline = tl


def ensure(call: Any, wav_path: Optional[str]) -> Dict[str, Any]:
    """The call's timing block, measured on ``wav_path`` and stored on the call
    when it has no current one and the recording is there (the call page with
    audio); else :func:`call_timing`. The caller commits."""
    tl = call.timeline if isinstance(call.timeline, dict) else {}
    if current(tl.get("timing")) or not wav_path:
        return call_timing(call)
    block = measure(wav_path)
    store(call, block)
    return block


def backfill(db: Any, artifact_root: str, *, project_id: Optional[str] = None,
             limit: int = 500, resolve=None) -> Dict[str, int]:
    """Measure every stored call that keeps its recording but has no current
    timing block, and store the block. ``resolve(rel)`` returns the absolute
    recording path (default: ``artifact_root``/rel when it exists inside the
    root). Returns counts {"measured", "skipped", "failed"}. Idempotent: run it
    again and it does nothing. The caller commits."""
    from sqlalchemy import select

    from . import db as m

    root = os.path.realpath(artifact_root)

    def _default(rel: str) -> Optional[str]:
        p = os.path.realpath(os.path.join(root, rel))
        return p if p.startswith(root + os.sep) and os.path.isfile(p) else None

    resolve = resolve or _default
    q = select(m.Call).where(m.Call.audio_path.is_not(None))
    if project_id:
        q = q.where(m.Call.project_id == project_id)
    counts = {"measured": 0, "skipped": 0, "failed": 0}
    for call in db.scalars(q.order_by(m.Call.ts.desc())):
        if counts["measured"] >= limit:
            break
        tl = call.timeline if isinstance(call.timeline, dict) else {}
        if current(tl.get("timing")):
            continue
        path = resolve(call.audio_path)
        if not path:
            counts["skipped"] += 1
            continue
        try:
            store(call, measure(path))
        except (ValueError, OSError):
            counts["failed"] += 1
            continue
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
            (SLOW, "slow_reply", "slow_reply_count", None, "reply_max_s")):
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
            if block.get(max_key):
                parts.append(f"longest {block[max_key]:.2f} s")
            value = ", ".join(parts)
        if fault == SLOW:
            n = block.get("reply_count")
            if n:
                value = (f"{count} of {_plural(n, 'reply', 'replies')}" if count else f"none of {_plural(n, 'reply', 'replies')}") + (
                    f"; P50 {block['reply_p50_s']:.2f} s, P95 {block['reply_p95_s']:.2f} s, "
                    f"slowest {block['reply_max_s']:.2f} s")
            elif n == 0:
                value = "no reply to measure"
            elif count:
                value = f"{_plural(count, 'response gap')} of 2 to 5 s (reply times need the recording)"
            rule = f"every reply {SLOW_REPLY_S:g} s or faster"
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
    the share of calls with dead air, the share of slow replies, fault counts."""
    replies = [float(r["reply_s"]) for b in blocks for r in (b.get("replies") or [])
               if r.get("reply_s") is not None]
    stereo = [b for b in blocks if b.get("talk_over_s") is not None and b.get("duration_s")]
    minutes = sum(float(b["duration_s"]) for b in stereo) / 60.0
    talk = sum(float(b["talk_over_s"]) for b in stereo)
    n = len(blocks)
    with_dead = sum(1 for b in blocks if (b.get("dead_air_count") or 0) > 0)
    slow = sum(1 for v in replies if v > SLOW_REPLY_S)
    return {
        "calls": n,
        "calls_with_replies": sum(1 for b in blocks if b.get("replies")),
        "turns": len(replies),
        "reply_p50_s": _percentile(replies, 0.5),
        "reply_p95_s": _percentile(replies, 0.95),
        "reply_max_s": round(max(replies), 3) if replies else None,
        "slow_reply_count": slow,
        "slow_reply_rate": round(slow / len(replies), 4) if replies else None,
        "talk_over_s": round(talk, 3),
        "call_minutes": round(minutes, 3),
        "talk_over_rate": round(talk / minutes, 3) if minutes else None,
        "dead_air_calls": with_dead,
        "dead_air_rate": round(with_dead / n, 4) if n else None,
        "faults": {f: sum((b.get("faults") or {}).get(f) or 0 for b in blocks) for f in FAULTS},
    }
