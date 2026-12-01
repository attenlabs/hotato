"""The call list and the call page: the list's search and filters, a call's
verdict and per-metric results, and the two-channel waveform with one marker
per incident that heads the call page.

The waveform is drawn on the turn timeline's horizontal geometry
(``turns._W``/``_GUT``/``_PW``), so the two drawings line up when both scale to
their card's width, and the page script can place one playhead on both.
"""

from __future__ import annotations

import datetime as dt
import functools
import os
from typing import Any, Dict, List, Optional, Sequence, Tuple

from markupsafe import Markup, escape
from sqlalchemy import Text, and_, cast, exists, func, not_, or_, select
from sqlalchemy.orm import Session as DbSession

from ..theme import REPORT as _C
from . import db as m
from . import queries, turns

VERDICTS = ("pass", "fail")
# The turn-taking checks every scored call is measured on, in page order.
METRICS = (("barge-in", "Barge-in", "the agent stops when the caller takes the floor"),
           ("talk-over", "Talk-over", "the agent does not start over the caller"),
           ("dead-air", "Dead air", "no silence of 5 s or more"),
           ("latency-spike", "Latency spike", "no silence of 2 s to 5 s"))
METRIC_LABELS = {k: label for k, label, _ in METRICS}
_CRITICAL_LIKE = ('%"severity": "critical"%', '%"severity":"critical"%')


def metric_key(incident_type: Any) -> str:
    return str(incident_type or "").strip().lower().replace("_", "-")


def metric_label(incident_type: Any) -> str:
    key = metric_key(incident_type)
    return METRIC_LABELS.get(key) or key.replace("-", " ").capitalize() or "Incident"


# ----------------------------------------------------------------- the list

def _critical():
    text = cast(m.Call.incidents, Text)
    return or_(*(text.like(p) for p in _CRITICAL_LIKE))


def _day(raw: str) -> Optional[dt.datetime]:
    try:
        return dt.datetime.strptime((raw or "").strip(), "%Y-%m-%d")
    except ValueError:
        return None


def search_calls(db: DbSession, pid: str, *, q: str = "", agent: str = "", verdict: str = "",
                 incident_type: str = "", tag: str = "", since: str = "7d",
                 date_from: str = "", date_to: str = "", only_incidents: bool = False,
                 score_below: Optional[float] = None, page: int = 1,
                 per_page: int = queries.PAGE) -> Tuple[List[m.Call], int]:
    """The call list: free text over the call id, the agent and the transcript;
    agent, verdict (pass = scored with no critical incident, fail = a critical
    incident), metric (an incident of that type), tag and date filters. A
    from/to date replaces the period."""
    w = [m.Call.project_id == pid]
    start, end = _day(date_from), _day(date_to)
    if start or end:
        if start:
            w.append(m.Call.ts >= start)
        if end:
            w.append(m.Call.ts < end + dt.timedelta(days=1))
    else:
        span = queries.SINCE.get(since, queries.SINCE["7d"])
        if span is not None:
            w.append(m.Call.ts >= m.utcnow() - span)
    if agent:
        w.append(m.Call.agent_id == agent)
    if only_incidents:
        w.append(m.Call.n_incidents > 0)
    if incident_type:
        w.append(m.Call.incident_types.contains(f",{incident_type},", autoescape=True))
    if score_below is not None:
        w.append(m.Call.score < score_below)
    if verdict == "fail":
        w.append(_critical())
    elif verdict == "pass":
        w.append(and_(m.Call.score.is_not(None), not_(_critical())))
    if tag:
        w.append(exists().where(m.CallTag.call_pk == m.Call.id,
                                m.CallTag.tag == " ".join(tag.lower().split())))
    words = (q or "").strip().lower()[:200]
    if words:
        w.append(or_(
            func.lower(m.Call.call_id).contains(words, autoescape=True),
            func.lower(func.coalesce(m.Call.agent_id, "")).contains(words, autoescape=True),
            exists().where(m.CallTranscript.call_pk == m.Call.id,
                           m.CallTranscript.search.contains(words, autoescape=True))))
    q_ = select(m.Call).where(*w)
    total = db.scalar(select(func.count()).select_from(q_.subquery())) or 0
    rows = db.scalars(q_.order_by(m.Call.ts.desc(), m.Call.id)
                      .offset((page - 1) * per_page).limit(per_page)).all()
    return list(rows), total


def metric_options(db: DbSession, pid: str) -> List[str]:
    """The incident types the project's calls carry, for the metric filter."""
    seen = set()
    for (types,) in db.execute(select(m.Call.incident_types).where(
            m.Call.project_id == pid, m.Call.n_incidents > 0).distinct().limit(500)):
        seen.update(t for t in (types or "").split(",") if t)
    order = {k: i for i, (k, _l, _d) in enumerate(METRICS)}
    return sorted(seen, key=lambda t: (order.get(metric_key(t), 99), t))


# ------------------------------------------------------------- one call's result

def verdict(call: m.Call) -> str:
    """pass | fail | unscored: fail on any critical incident."""
    if any(i.get("severity") == "critical" for i in call.incidents or []):
        return "fail"
    return "unscored" if call.score is None else "pass"


def metric_chips(call: m.Call) -> List[Dict[str, Any]]:
    """Per-metric results for the list row: one chip per incident type,
    critical first."""
    by: Dict[str, Dict[str, Any]] = {}
    for inc in call.incidents or []:
        key = metric_key(inc.get("type"))
        c = by.setdefault(key, {"key": key, "label": metric_label(key), "n": 0,
                                "critical": False})
        c["n"] += 1
        c["critical"] = c["critical"] or inc.get("severity") == "critical"
    return sorted(by.values(), key=lambda c: (not c["critical"], c["label"]))


def evaluators(call: m.Call, tl: Optional[dict]) -> List[Dict[str, Any]]:
    """The call's metric verdicts: each turn-taking check passed, warned or
    failed, with the measured value behind it. Empty for an unscored call."""
    incs = list(call.incidents or [])
    if call.score is None and not incs and not tl:
        return []
    out = []
    keys = [k for k, _l, _d in METRICS]
    keys += sorted({metric_key(i.get("type")) for i in incs} - set(keys))
    for key in keys:
        mine = [i for i in incs if metric_key(i.get("type")) == key]
        crit = [i for i in mine if i.get("severity") == "critical"]
        state = "fail" if crit else "warn" if mine else "pass"
        desc = next((d for k, _l, d in METRICS if k == key), "")
        if mine:
            first = (crit or mine)[0]
            at = first.get("at_s")
            times = ", ".join("%.2f s" % float(i.get("at_s") or 0) for i in mine[:3])
            value = f"{len(mine)} at {times}" + (", ..." if len(mine) > 3 else "")
            detail = str(first.get("detail") or "")
        else:
            at, value, detail = None, "none", ""
        out.append({"key": key, "label": metric_label(key), "state": state, "value": value,
                    "detail": detail, "desc": desc, "at_s": at})
    if isinstance(tl, dict) and tl.get("duration"):
        over = sum(b - a for a, b in turns._spans(tl, "talkover_spans"))
        quiet = [b - a for a, b in turns.silences(tl)]
        out.append({"key": "talk-over-seconds", "label": "Talk-over, total",
                    "state": "measure", "value": f"{over:.2f} s", "detail": "",
                    "desc": "seconds both parties spoke at once", "at_s": None})
        out.append({"key": "longest-silence", "label": "Longest silence",
                    "state": "measure", "value": f"{max(quiet, default=0.0):.2f} s",
                    "detail": "", "desc": "the longest stretch with neither party speaking",
                    "at_s": None})
    return out


def incidents_for(call: m.Call, tl: Optional[dict]) -> List[Dict[str, Any]]:
    """The incidents the page marks: the timeline's (they carry the autopsy
    ref) when it has them, else the monitor event's."""
    src = (tl or {}).get("incidents") if isinstance(tl, dict) else None
    out = []
    for i in (src or call.incidents or []):
        try:
            at = float(i.get("at_s"))
        except (TypeError, ValueError):
            continue
        out.append({"type": str(i.get("type") or ""), "key": metric_key(i.get("type")),
                    "label": metric_label(i.get("type")),
                    "severity": str(i.get("severity") or ""), "at_s": at,
                    "detail": str(i.get("detail") or ""), "ref": i.get("ref"),
                    "pinnable": metric_key(i.get("type")) in turns.PINNABLE})
    return sorted(out, key=lambda i: i["at_s"])


def duration_of(call: m.Call, tl: Optional[dict], peaks_dur: Optional[float]) -> Optional[float]:
    for d in ((tl or {}).get("duration") if isinstance(tl, dict) else None, peaks_dur,
              call.duration_s):
        try:
            if d and float(d) > 0:
                return float(d)
        except (TypeError, ValueError):
            continue
    return None


# --------------------------------------------------------------- the waveform

@functools.lru_cache(maxsize=64)
def _peaks_cached(path: str, mtime: float, size: int, buckets: int):
    from .. import scan as _scan
    from ..autopsy import _bucket_peaks
    rms_c, rms_a, _hop, _sr, dur = _scan.windowed_frame_rms(path, 0, 1)
    return (tuple(round(x, 3) for x in _bucket_peaks(rms_c, buckets)),
            tuple(round(x, 3) for x in _bucket_peaks(rms_a, buckets)), float(dur))


def peaks(path: Optional[str], buckets: int = 220):
    """(caller peaks, agent peaks, duration) of a two-channel recording, each
    peak 0..1 of its own track's loudest frame; None when it cannot be read as
    two channels."""
    if not path:
        return None
    try:
        st = os.stat(path)
        return _peaks_cached(path, st.st_mtime, st.st_size, buckets)
    except Exception:  # noqa: BLE001 - a mono or unreadable file has no waveform
        return None


_LANE_H, _TOP = 52, 26
_CALLER_MID = _TOP + _LANE_H / 2
_AGENT_MID = _TOP + _LANE_H + 8 + _LANE_H / 2
_BOTTOM = _TOP + 2 * _LANE_H + 8
_H = _BOTTOM + 26
X0, PW, VW = turns._GUT, turns._PW, turns._W


def _f(x: float) -> str:
    return f"{x:.1f}"


def waveform_svg(duration: float, pk, tl: Optional[dict], incidents: Sequence[Dict[str, Any]]):
    """The caller and agent channels (measured RMS envelope when the recording
    is kept, else the timeline's speech spans), one labelled marker per incident
    and a playhead the page script moves. Presentation attributes only (CSP)."""
    dur = float(duration) or 1.0

    def X(t: float) -> float:
        return X0 + max(0.0, min(float(t), dur)) / dur * PW

    label = [f"Two-channel waveform of a {dur:.1f} second call"]
    label += [f"{i['label']} at {i['at_s']:.2f} s, {i['severity']}" for i in incidents]
    p = [f'<svg class="wave" viewBox="0 0 {VW} {_H}" width="100%" '
         f'preserveAspectRatio="xMinYMin meet" role="img" aria-label="{escape("; ".join(label))}" '
         f'font-family="ui-monospace, SFMono-Regular, Menlo, monospace">']
    for name, mid, color in (("Caller", _CALLER_MID, _C["caller"]),
                             ("Agent", _AGENT_MID, _C["agent"])):
        p.append(f'<text x="{X0 - 10}" y="{mid + 4:.0f}" fill="{_C["cream"]}" font-size="12" '
                 f'text-anchor="end">{name}</text>')
        p.append(f'<line x1="{X0}" y1="{mid:.0f}" x2="{X0 + PW}" y2="{mid:.0f}" '
                 f'stroke="{_C["line"]}" stroke-width="1"/>')
    if pk:
        caller, agent, _d = pk
        for vals, mid, color in ((caller, _CALLER_MID, _C["caller"]),
                                 (agent, _AGENT_MID, _C["agent"])):
            bw = PW / max(len(vals), 1)
            for b, v in enumerate(vals):
                h = max(0.75, v * (_LANE_H / 2 - 3))
                p.append(f'<rect x="{_f(X0 + b * bw)}" y="{_f(mid - h)}" width="{_f(max(bw - 0.6, 0.6))}" '
                         f'height="{_f(2 * h)}" fill="{color}"/>')
    elif isinstance(tl, dict):
        for key, mid, color in (("caller_spans", _CALLER_MID, _C["caller"]),
                                ("agent_spans", _AGENT_MID, _C["agent"])):
            for a, b in turns._spans(tl, key):
                p.append(f'<rect x="{_f(X(a))}" y="{_f(mid - _LANE_H / 2 + 6)}" '
                         f'width="{_f(max(1.5, X(b) - X(a)))}" height="{_LANE_H - 12}" rx="3" '
                         f'fill="{color}"/>')
    step = next(s for lim, s in ((10, 1.0), (24, 2.0), (70, 5.0), (240, 15.0), (1e12, 60.0))
                if dur <= lim)
    t = 0.0
    while t <= dur + 1e-9:
        p.append(f'<text x="{_f(X(t))}" y="{_BOTTOM + 16}" fill="{_C["muted"]}" font-size="11" '
                 f'text-anchor="middle">{t:g}s</text>')
        t += step
    for n, inc in enumerate(incidents, 1):
        x = X(inc["at_s"])
        color = _C["red"] if inc["severity"] == "critical" else _C["attention"]
        name = escape(f"{inc['label']} at {inc['at_s']:.2f} s ({inc['severity']}): play from here")
        p.append(f'<g class="mk" data-seek="{inc["at_s"]:.2f}" tabindex="0" role="button" '
                 f'aria-label="{name}"><title>{name}</title>'
                 f'<rect x="{_f(x - 7)}" y="2" width="14" height="{_BOTTOM - 2}" fill="{color}" '
                 f'fill-opacity="0.001"/>'
                 f'<line x1="{_f(x)}" y1="{_TOP - 4}" x2="{_f(x)}" y2="{_BOTTOM}" stroke="{color}" '
                 f'stroke-width="2"/>'
                 f'<text x="{_f(x + 4)}" y="{_TOP - 10}" fill="{color}" font-size="12" '
                 f'font-weight="700">#{n} {escape(inc["label"])}</text></g>')
    p.append(f'<line class="ph" x1="{X0}" y1="{_TOP - 4}" x2="{X0}" y2="{_BOTTOM}" '
             f'stroke="{_C["cream"]}" stroke-width="2" visibility="hidden"/>')
    p.append("</svg>")
    return Markup("".join(p))


def timeline_geometry() -> Dict[str, Any]:
    """Where the turn timeline (turns.timeline_svg) draws its tracks, for the
    playhead the page script adds to it."""
    return {"x0": turns._GUT, "pw": turns._PW, "vw": turns._W, "y1": turns._TOP,
            "y2": turns._BOT}
