"""The call list and the call page: the list's search, filters, sort and
timing columns, a call's verdict and fault rows, and the two-channel waveform
with one marker per fault that heads the call page.

Every number on both pages comes from the call's timing block
(``timing.call_timing``): one definition per metric, the four fault names
(talk-over, missed interruption, dead air, slow reply), and the glossary text
as each number's tooltip. The 0-100 stability score is not shown.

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
from . import queries, timing, turns
from .style import FAULT_COLORS

VERDICTS = ("pass", "fail")
# The four faults every scored call is measured on, in page order: (key, label,
# the rule a call passes). Keys are timing.FAULT_KEYS; labels the fault names.
METRICS = tuple((timing.FAULT_KEYS[f], f.capitalize(), rule) for f, rule in (
    (timing.TALK_OVER, "the agent does not start over the caller"),
    (timing.MISSED, f"the agent goes quiet within {timing.SEARCH_WINDOW_S:g} s when the "
                    "caller cuts in"),
    (timing.DEAD_AIR, f"no silence of {timing.DEAD_AIR_S:g} s or more"),
    (timing.SLOW, f"every reply {timing.SLOW_REPLY_S:g} s or faster")))
METRIC_LABELS = {k: label for k, label, _ in METRICS}
_CRITICAL_LIKE = ('%"severity": "critical"%', '%"severity":"critical"%')


def metric_key(incident_type: Any) -> str:
    """The fault key of a stored incident type or any old name for it
    (barge-in -> missed-interruption, latency-spike -> slow-reply); an
    unknown type keeps its own normalised name."""
    raw = str(incident_type or "").strip().lower().replace("_", "-")
    fault = timing.fault_name(raw)
    return timing.FAULT_KEYS[fault] if fault else raw


def metric_label(incident_type: Any) -> str:
    key = metric_key(incident_type)
    return METRIC_LABELS.get(key) or key.replace("-", " ").capitalize() or "Incident"


def glossary() -> Dict[str, Dict[str, Any]]:
    """timing.glossary() by key, for the tooltips."""
    return {g["key"]: g for g in timing.glossary()}


# ----------------------------------------------------------------- the list

def _critical():
    text = cast(m.Call.incidents, Text)
    return or_(*(text.like(p) for p in _CRITICAL_LIKE))


def _day(raw: str) -> Optional[dt.datetime]:
    try:
        return dt.datetime.strptime((raw or "").strip(), "%Y-%m-%d")
    except ValueError:
        return None


# The list's columns beyond the timing ones, sortable too: (key, label).
BASE_SORTS = (("time", "Time"), ("agent", "Agent"), ("duration", "Duration"),
              ("verdict", "Verdict"))
_SQL_SORTS = {"time": m.Call.ts, "agent": m.Call.agent_id, "duration": m.Call.duration_s}
_VERDICT_RANK = {"fail": 2, "pass": 1, "unscored": 0}
# Above this many matching calls a timing or verdict sort reads only the newest
# ones (the read models' own cap).
SORT_LIMIT = queries.TIMING_LIMIT


def parse_sort(raw: Optional[str]) -> Optional[Tuple[str, bool]]:
    """``sort`` as (key, descending): ``-reply_p95_s`` is slowest first,
    ``reply_p95_s`` fastest first; None for empty or unknown keys."""
    s = (raw or "").strip()
    desc = s.startswith("-")
    key = s.lstrip("-")
    known = {k for k, _l in BASE_SORTS} | {k for k, _l, _g in queries.TIMING_COLUMNS}
    return (key, desc) if key in known else None


class CallRows(list):
    """One page of the call list, plus what its table shows: each row's timing
    block (read once), the timing columns with their glossary text, the active
    sort, and how many calls the project has at all (for the empty state).

    ``server_sort`` is True when the route passed ``sort`` to
    :func:`search_calls` (the whole match is sorted, page by page); otherwise
    the page script sorts the rows shown."""

    def __init__(self, rows=(), *, sort=None, server_sort=False, project_total=0,
                 truncated=False):
        super().__init__(rows)
        self.timing = {c.id: timing.call_timing(c) for c in self}
        self.sort = sort
        self.server_sort = server_sort
        self.project_total = project_total
        self.truncated = truncated
        self.columns = list_columns()
        self.base_sorts = BASE_SORTS
        self.glossary = glossary()

    def cells(self, call: m.Call) -> List[Dict[str, Any]]:
        return timing_cells(self.timing.get(call.id) or timing.call_timing(call))

    def label(self, incident_type: Any) -> str:
        return metric_label(incident_type)

    def sort_href(self, key: str) -> str:
        """The ``sort`` value a header link sets: worst first on the first
        click (descending for timing columns and time), then flips."""
        if self.sort and self.sort[0] == key:
            return key if self.sort[1] else "-" + key
        return key if key == "agent" else "-" + key

    def sorted_as(self, key: str) -> str:
        """aria-sort for a header."""
        if not self.sort or self.sort[0] != key:
            return "none"
        return "descending" if self.sort[1] else "ascending"


def list_columns() -> List[Dict[str, Any]]:
    """The timing columns of the list (queries.TIMING_COLUMNS) with their
    glossary definition and the fault each one reports."""
    g = glossary()
    out = []
    for key, label, gkey in queries.TIMING_COLUMNS:
        d = g.get(gkey, {})
        out.append({"key": key, "label": label, "glossary": gkey,
                    "definition": d.get("definition", ""), "unit": d.get("unit", "")})
    return out


def _fmt_cell(key: str, v: Any) -> str:
    if v is None:
        return "-"
    if key.endswith("_count"):
        return str(int(v))
    return "0" if float(v) == 0 else f"{float(v):.2f}"


def timing_cells(block: Dict[str, Any]) -> List[Dict[str, Any]]:
    """One cell per timing column for a list row: the text, the raw value (the
    page script sorts by it), whether it shows a fault, and a tooltip when it
    is empty."""
    out = []
    for key, _label, _g in queries.TIMING_COLUMNS:
        v = block.get(key)
        if key.startswith("reply_"):
            hot = v is not None and float(v) > timing.SLOW_REPLY_S
            why = ("Reply times are measured on the recording; this call's numbers come "
                   "from its stored incidents." if block.get("source") == "incidents"
                   else "No caller turn got a reply to measure.")
        else:
            hot = bool(v)
            why = "Not measured: the recording was a single mixed channel."
        out.append({"key": key, "text": _fmt_cell(key, v), "value": v, "hot": hot,
                    "title": "" if v is not None else why})
    return out


METRIC_OPS = {">": lambda a, b: a > b, ">=": lambda a, b: a >= b,
              "<": lambda a, b: a < b, "<=": lambda a, b: a <= b}
CSV_LIMIT = 50000


def metric_filter(metric: str, op: str, value: Any) -> Optional[Tuple[str, str, float]]:
    """The calls-list metric filter ``(timing key, operator, number)``, or None
    when none is asked for or it is not usable (an unknown column, operator or
    a value that is not a finite number is left out, never guessed)."""
    keys = {k for k, _l, _g in queries.TIMING_COLUMNS}
    if metric not in keys or op not in METRIC_OPS:
        return None
    try:
        v = float(str(value).strip())
    except ValueError:
        return None
    return (metric, op, v) if v == v and abs(v) != float("inf") else None


def _conditions(pid: str, *, q: str = "", agent: str = "", verdict: str = "",
                incident_type: str = "", tag: str = "", since: str = "7d",
                date_from: str = "", date_to: str = "", only_incidents: bool = False,
                score_below: Optional[float] = None) -> list:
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
    return w


def _by_metric(calls: list, mf: Tuple[str, str, float]) -> list:
    """The calls whose timing figure passes the filter; a call with no figure
    (not measured) never passes."""
    key, op, val = mf
    test = METRIC_OPS[op]
    out = []
    for c in calls:
        v = timing.call_timing(c).get(key)
        if v is not None and test(float(v), val):
            out.append(c)
    return out


def matching_calls(db: DbSession, pid: str, *, metric_f: Optional[Tuple[str, str, float]] = None,
                   limit: int = CSV_LIMIT, **filters) -> Tuple[list, bool]:
    """Every call the list's filters match, newest first, up to ``limit``:
    ``(calls, cut)`` where ``cut`` says more matched than were returned. The
    list page, its CSV download and the bulk actions all read this."""
    q_ = select(m.Call).where(*_conditions(pid, **filters))
    rows = list(db.scalars(q_.order_by(m.Call.ts.desc(), m.Call.id).limit(limit + 1)))
    cut = len(rows) > limit
    rows = rows[:limit]
    if metric_f:
        rows = _by_metric(rows, metric_f)
    return rows, cut


def search_calls(db: DbSession, pid: str, *, q: str = "", agent: str = "", verdict: str = "",
                 incident_type: str = "", tag: str = "", since: str = "7d",
                 date_from: str = "", date_to: str = "", only_incidents: bool = False,
                 score_below: Optional[float] = None, page: int = 1,
                 per_page: int = queries.PAGE, sort: Optional[str] = None,
                 metric_f: Optional[Tuple[str, str, float]] = None
                 ) -> Tuple[CallRows, int]:
    """The call list: free text over the call id, the agent and the transcript;
    agent, verdict (pass = scored with no critical incident, fail = a critical
    incident), fault (an incident of that stored type), tag and date filters,
    and a timing-metric filter (``metric_f``, see :func:`metric_filter`).
    A from/to date replaces the period. ``sort`` (see :func:`parse_sort`)
    orders the whole match, newest first by default; ``None`` (the route did
    not pass it) leaves sorting to the page script."""
    filters = dict(q=q, agent=agent, verdict=verdict, incident_type=incident_type, tag=tag,
                   since=since, date_from=date_from, date_to=date_to,
                   only_incidents=only_incidents, score_below=score_below)
    w = _conditions(pid, **filters)
    q_ = select(m.Call).where(*w)
    total = db.scalar(select(func.count()).select_from(q_.subquery())) or 0
    project_total = total if len(w) == 1 else (db.scalar(
        select(func.count()).select_from(m.Call).where(m.Call.project_id == pid)) or 0)
    parsed = parse_sort(sort)
    offset = (page - 1) * per_page
    truncated = False
    if metric_f:
        every = list(db.scalars(q_.order_by(m.Call.ts.desc(), m.Call.id).limit(SORT_LIMIT)))
        truncated = total > len(every)
        every = _by_metric(every, metric_f)
        total = len(every)
        if parsed and parsed[0] == "verdict":
            every.sort(key=lambda c: _VERDICT_RANK[verdict_of(c)], reverse=parsed[1])
        elif parsed and parsed[0] in _SQL_SORTS:
            col = {"time": "ts", "agent": "agent_id", "duration": "duration_s"}[parsed[0]]
            every.sort(key=lambda c: (getattr(c, col) is None, getattr(c, col) or 0),
                       reverse=False)
            if parsed[1]:
                every.reverse()
        elif parsed:
            every = queries.sort_by_timing(every, parsed[0], descending=parsed[1])
        rows = every[offset:offset + per_page]
    elif parsed and parsed[0] in _SQL_SORTS:
        col = _SQL_SORTS[parsed[0]]
        order = [col.is_(None), col.desc() if parsed[1] else col.asc(), m.Call.ts.desc(),
                 m.Call.id]
        rows = list(db.scalars(q_.order_by(*order).offset(offset).limit(per_page)))
    elif parsed:
        every = list(db.scalars(q_.order_by(m.Call.ts.desc(), m.Call.id).limit(SORT_LIMIT)))
        truncated = total > len(every)
        if parsed[0] == "verdict":
            every.sort(key=lambda c: _VERDICT_RANK[verdict_of(c)], reverse=parsed[1])
        else:
            every = queries.sort_by_timing(every, parsed[0], descending=parsed[1])
        rows = every[offset:offset + per_page]
    else:
        rows = list(db.scalars(q_.order_by(m.Call.ts.desc(), m.Call.id)
                               .offset(offset).limit(per_page)))
    return CallRows(rows, sort=parsed or (("time", True) if sort is not None else None),
                    server_sort=sort is not None, project_total=project_total,
                    truncated=truncated), total


def metric_options(db: DbSession, pid: str) -> List[str]:
    """The incident types the project's calls carry, for the fault filter
    (stored names; the page labels them with the fault names)."""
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


def verdict_of(call: m.Call) -> str:
    return verdict(call)


def metric_chips(call: m.Call) -> List[Dict[str, Any]]:
    """The call's faults for the list row: one chip per fault with its count,
    critical first, from the call's timing block (an interruption the agent
    yielded to is no fault and gets no chip)."""
    block = timing.call_timing(call)
    by: Dict[str, Dict[str, Any]] = {}
    for e in block.get("events") or []:
        key = timing.FAULT_KEYS[e["fault"]]
        c = by.setdefault(key, {"key": key, "label": METRIC_LABELS[key], "n": 0,
                                "critical": False})
        c["n"] += 1
        c["critical"] = c["critical"] or e.get("severity") == "critical"
    order = [k for k, _l, _d in METRICS]
    return sorted(by.values(), key=lambda c: (not c["critical"], order.index(c["key"])))


class Facts(list):
    """The call page's fault rows (``timing.fact_rows``), each with the one
    source its numbers come from, plus the timing block they were read from
    (``timing``), the reply-time figures (``reply``), the call's fault events
    (``events``) and the glossary by key (``glossary``)."""

    def __init__(self, rows, block):
        super().__init__(rows)
        self.timing = block
        self.glossary = glossary()
        self.events = events_of(block)
        self.reply = reply_figures(block)
        self.measured = block.get("source") == "recording"
        self.source = source_of(block)


def source_of(block: Dict[str, Any], fault: Optional[str] = None) -> str:
    """Where a fact's numbers come from, in words: one source per fact."""
    if block.get("source") != "recording":
        if fault == timing.SLOW:
            return "the monitor's stored incidents, response gaps of 2 to 5 s"
        return "the monitor's stored incidents"
    if fault == timing.SLOW or fault is None:
        return "the recording, one reply time per caller turn (hotato check engine)"
    return "the recording, the scanner's incidents (hotato check engine)"


def reply_figures(block: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Reply time P50, P95 and slowest of the call, each with its glossary
    definition; value None when not measured."""
    g = glossary()
    out = []
    for key, gkey in (("reply_p50_s", "reply_p50"), ("reply_p95_s", "reply_p95"),
                      ("reply_max_s", "reply_max")):
        v = block.get(key)
        out.append({"key": key, "label": g[gkey]["name"], "value": v,
                    "text": "-" if v is None else f"{float(v):.2f} s",
                    "hot": v is not None and float(v) > timing.SLOW_REPLY_S,
                    "glossary": gkey,
                    "definition": g[gkey]["definition"] + " " + g["reply_time"]["definition"]})
    return out


def evaluators(call: m.Call, tl: Optional[dict]) -> Facts:
    """The call's fault rows: one per fault, with its count, its measured
    seconds and its rule on the same row (timing.fact_rows), each naming its
    source. Empty for an unscored call with nothing stored."""
    incs = list(call.incidents or [])
    block = page_timing(call, tl)
    if call.score is None and not incs and not tl:
        return Facts([], block)
    rows = []
    for r in timing.fact_rows(block):
        rows.append(dict(r, color=FAULT_COLORS[r["key"]],
                         source=source_of(block, r["fault"])))
    return Facts(rows, block)


def page_timing(call: m.Call, tl: Optional[dict]) -> Dict[str, Any]:
    """The timing block the call page reads, the same one its waveform marks:
    the measured block when the timeline carries a current one, else the
    block rebuilt from :func:`incidents_for` (the timeline's incidents, which
    carry the pin refs, before the monitor event's)."""
    block = (tl or {}).get("timing") if isinstance(tl, dict) else None
    if timing.current(block):
        return block
    if not isinstance(tl, dict) or not tl.get("incidents"):
        return timing.call_timing(call)
    return timing.build(incidents=incidents_for(call, tl),
                        duration_s=duration_of(call, tl, None), replies=None,
                        source="incidents")


def events_of(block: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The call's fault events in time order, numbered, each with its fault
    key, label and colour: what the waveform marks and the events table lists."""
    out = []
    for e in block.get("events") or []:
        if not e.get("fault") or e.get("at_s") is None:
            continue
        key = timing.FAULT_KEYS[e["fault"]]
        out.append(dict(e, key=key, label=METRIC_LABELS[key], color=FAULT_COLORS[key]))
    out.sort(key=lambda e: e["at_s"])
    for n, e in enumerate(out, 1):
        e["n"] = n
    return out


def incidents_for(call: m.Call, tl: Optional[dict]) -> List[Dict[str, Any]]:
    """The stored incidents of the call: the timeline's (they carry the
    autopsy ref ``hotato pin`` needs) when it has them, else the monitor
    event's; each labelled with its fault name (``fault`` None when it is no
    fault, such as an interruption the agent yielded to)."""
    src = (tl or {}).get("incidents") if isinstance(tl, dict) else None
    out = []
    for i in (src or call.incidents or []):
        try:
            at = float(i.get("at_s"))
        except (TypeError, ValueError):
            continue
        out.append({"type": str(i.get("type") or ""), "key": metric_key(i.get("type")),
                    "label": metric_label(i.get("type")), "fault": timing.fault_of(i),
                    "severity": str(i.get("severity") or ""), "at_s": at,
                    "detail": str(i.get("detail") or ""), "ref": i.get("ref"),
                    "pinnable": str(i.get("type") or "").replace("_", "-") in turns.PINNABLE})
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


_LANE_H, _ROW_H, _ROWS = 52, 15, 3
_TOP = 12 + _ROWS * _ROW_H
_CALLER_MID = _TOP + _LANE_H / 2
_AGENT_MID = _TOP + _LANE_H + 8 + _LANE_H / 2
_BOTTOM = _TOP + 2 * _LANE_H + 8
_H = _BOTTOM + 26
X0, PW, VW = turns._GUT, turns._PW, turns._W
_CHAR_W = 7.0  # 12 px monospace, in viewBox units


def _f(x: float) -> str:
    return f"{x:.1f}"


def wave_events(tl: Optional[dict], incidents: Sequence[Dict[str, Any]],
                duration: Optional[float] = None) -> List[Dict[str, Any]]:
    """The fault events the waveform marks: the call's measured timing block
    when the timeline carries a current one, else the block rebuilt from the
    stored incidents (timing.build), so a call without a recording still gets
    its markers."""
    block = (tl or {}).get("timing") if isinstance(tl, dict) else None
    if not timing.current(block):
        block = timing.build(incidents=[dict(i) for i in incidents], duration_s=duration,
                             replies=None, source="incidents")
    return events_of(block)


def _label_rows(xs: Sequence[float], widths: Sequence[float]) -> List[int]:
    """A label row per marker so no two labels overlap: the first row whose
    last label ends left of this one, else the row that ends first."""
    ends = [-1e9] * _ROWS
    rows = []
    for x, w in zip(xs, widths):
        row = next((r for r in range(_ROWS) if ends[r] + 6 <= x), None)
        if row is None:
            row = min(range(_ROWS), key=lambda r: ends[r])
        ends[row] = x + w
        rows.append(row)
    return rows


def waveform_svg(duration: float, pk, tl: Optional[dict], incidents: Sequence[Dict[str, Any]]):
    """The caller and agent channels (measured RMS envelope when the recording
    is kept, else the timeline's speech spans), one marker per fault event
    (coloured by fault, solid when critical, dashed when a warning, a band over
    the moment's measured length, labels stacked so none overlap) and a
    playhead the page script moves. Presentation attributes only (CSP)."""
    dur = float(duration) or 1.0
    events = wave_events(tl, incidents, dur)

    def X(t: float) -> float:
        return X0 + max(0.0, min(float(t), dur)) / dur * PW

    label = [f"Two-channel waveform of a {dur:.1f} second call"]
    label += [f"{e['label']} at {e['at_s']:.2f} s, {e['severity']}" for e in events]
    p = [f'<svg class="wave" viewBox="0 0 {VW} {_H}" width="100%" '
         f'preserveAspectRatio="xMinYMin meet" role="img" aria-label="{escape("; ".join(label))}" '
         f'font-family="ui-monospace, SFMono-Regular, Menlo, monospace">']
    for e in events:  # the moment's length, under everything else
        if e.get("end_s") is not None and e["end_s"] > e["at_s"]:
            p.append(f'<rect x="{_f(X(e["at_s"]))}" y="{_TOP - 4}" '
                     f'width="{_f(max(2.0, X(e["end_s"]) - X(e["at_s"])))}" '
                     f'height="{_BOTTOM - _TOP + 4}" fill="{e["color"]}" fill-opacity="0.16"/>')
    for name, mid in (("Caller", _CALLER_MID), ("Agent", _AGENT_MID)):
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
    texts = [f"#{e['n']} {e['label']}" for e in events]
    xs = [X(e["at_s"]) for e in events]
    # a label that would run off the right edge is drawn leftwards of its line
    lefts = [x + 4 + len(tx) * _CHAR_W > VW for x, tx in zip(xs, texts)]
    starts = [x - 4 - len(tx) * _CHAR_W if lf else x + 4 for x, tx, lf in zip(xs, texts, lefts)]
    rows = _label_rows(starts, [len(tx) * _CHAR_W for tx in texts])
    for e, x, tx, lf, row in zip(events, xs, texts, lefts, rows):
        color = e["color"]
        crit = e["severity"] == "critical"
        sev = "critical" if crit else "warning"
        size = f", {e['size_s']:.2f} s" if e.get("size_s") else ""
        name = escape(f"{e['label']} at {e['at_s']:.2f} s{size} ({sev}): play from here")
        ty = 12 + row * _ROW_H + 10
        dash = "" if crit else ' stroke-dasharray="4 3"'
        p.append(f'<g class="mk" data-seek="{e["at_s"]:.2f}" data-fault="{e["key"]}" tabindex="0" '
                 f'role="button" aria-label="{name}"><title>{name}</title>'
                 f'<rect x="{_f(x - 7)}" y="2" width="14" height="{_BOTTOM - 2}" fill="{color}" '
                 f'fill-opacity="0.001"/>'
                 f'<line x1="{_f(x)}" y1="{ty + 3}" x2="{_f(x)}" y2="{_BOTTOM}" stroke="{color}" '
                 f'stroke-width="2"{dash}/>'
                 f'<text x="{_f(x - 4 if lf else x + 4)}" y="{ty}" fill="{color}" font-size="12" '
                 f'font-weight="700" text-anchor="{"end" if lf else "start"}">{escape(tx)}</text></g>')
    p.append(f'<line class="ph" x1="{X0}" y1="{_TOP - 4}" x2="{X0}" y2="{_BOTTOM}" '
             f'stroke="{_C["cream"]}" stroke-width="2" visibility="hidden"/>')
    p.append("</svg>")
    return Markup("".join(p))


def timeline_geometry() -> Dict[str, Any]:
    """Where the turn timeline (turns.timeline_svg) draws its tracks, for the
    playhead the page script adds to it."""
    return {"x0": turns._GUT, "pw": turns._PW, "vw": turns._W, "y1": turns._TOP,
            "y2": turns._BOT}


# ------------------------------------------------------------------ CSV download

CSV_FORMULA_START = ("=", "+", "-", "@", "\t", "\r", "\n")


def csv_text(value: Any) -> str:
    """A text cell safe to open in a spreadsheet: a value that begins with a
    formula character (= + - @, a tab or a line break) gets a leading quote so
    the program reads it as text, never as a formula."""
    text = "" if value is None else str(value)
    return "'" + text if text.startswith(CSV_FORMULA_START) else text


CSV_HEAD = ("Time (UTC)", "Call id", "Agent id", "Agent", "Platform", "Verdict") + tuple(
    label for _k, label, _g in queries.TIMING_COLUMNS) + ("Faults", "Length (s)", "Tags")


def csv_row(call: m.Call, tags: Sequence[str], agent_name: str, platform: str) -> List[str]:
    """One call as a CSV row; a figure that was not measured reads "not measured"."""
    block = timing.call_timing(call)
    figures = []
    for key, _label, _g in queries.TIMING_COLUMNS:
        v = block.get(key)
        figures.append("not measured" if v is None else _fmt_cell(key, v))
    faults = "; ".join(f"{c['label']}" + (f" x{c['n']}" if c["n"] > 1 else "")
                       for c in metric_chips(call))
    dur = "not measured" if call.duration_s is None else f"{float(call.duration_s):.1f}"
    when = call.ts.strftime("%Y-%m-%d %H:%M:%S") if call.ts else ""
    return [csv_text(when), csv_text(call.call_id), csv_text(call.agent_id),
            csv_text(agent_name), csv_text(platform), verdict_of(call), *figures,
            csv_text(faults or "none"), dur, csv_text(", ".join(tags))]


def check_window(db, pid, filters, limit):
    """Probe the indexed date range *before* transcript and JSON predicates."""
    from .bounds import check_rows
    dates = {k: filters[k] for k in ('since', 'date_from', 'date_to') if k in filters}
    check_rows(db, select(m.Call.ts).where(*_conditions(pid, **dates)), limit,
               f'search window covers more than {limit} calls; narrow the dates')


def csv_batches(db, pid, filters, metric_f, limit, batch=64):
    """Stream a bounded cursor, including on Postgres. Don't load all tags at once."""
    from fastapi import HTTPException
    q = (select(m.Call).where(*_conditions(pid, **filters))
         .order_by(m.Call.ts.desc(), m.Call.id).limit(limit + 1)
         .execution_options(yield_per=batch))
    seen = 0
    with db.execute(q) as result:
        for rows in result.scalars().partitions(batch):
            seen += len(rows)
            if seen > limit:
                raise HTTPException(413, f'CSV covers more than {limit} calls; narrow the dates')
            yield _by_metric(rows, metric_f) if metric_f else rows
