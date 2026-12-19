"""Dashboards a team builds itself: named pages of widgets over the project's calls.

A project has several dashboards. Anyone who can change the project adds, edits,
orders and removes widgets with ordinary forms; viewers read them. An owner can
make one dashboard the first page of the project for everyone.

A widget is one of four kinds, over any figure of the calls list's metric filter
(``queries.TIMING_COLUMNS``, the list the calls page filters on):

- ``series``  a figure over time (a point per day or per week), as a chart
- ``single``  one figure for the period, with the change since the period before
- ``agents``  a table by agent
- ``fault``   how many calls had one of the four faults

The statistic (median, 95th and 99th percentile, mean, highest, calls above a
limit, share of calls above the limit) is taken over each call's own figure, on
the calls where it could be measured. A figure no call measured reads "not
measured", never 0. "Above the limit" is the calls list's own ``figure > limit``
filter, so a count here is the count the list shows.

Every point and every row opens the calls list with the same filters (dates,
agent, figure and limit), and the number it shows is the number of calls the list
then holds. The dates are whole UTC days, as the list's date filters are.

Nothing here defines a figure: a call's figures come from ``timing.call_timing``
and the statistics from the same percentile the engine uses. The calls a page
reads are loaded once and shared by every widget on it.

Tables (new, made by ``create_all``): ``dashboards``, ``dashboard_widgets``,
``dashboard_home`` (the one dashboard an owner made the first page).
"""

from __future__ import annotations

import bisect
import datetime as dt
import hashlib
import json
import math
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import PlainTextResponse
from markupsafe import Markup, escape
from sqlalchemy import JSON, DateTime, ForeignKey, Integer, String, delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.orm import Session as DbSession

from hotato.theme import BORDER, INK, MUTED

from . import agents as agents_mod
from . import audit, callview, queries, timing
from . import db as m
from .deps import (
    ProjectCtx,
    client_ip,
    csrf_guard,
    get_db,
    member_ctx,
    owner_ctx,
    project_ctx,
    redirect,
    render,
    require_user,
    user_projects,
)
from .reports import MIN_COMPARE
from .trends import ORANGE, SKY, _nice_max

router = APIRouter()

MAX_DASHBOARDS = 20
MAX_WIDGETS = 24
MAX_NAME = 60
MAX_TITLE = 80
SCAN_LIMIT = 100000       # most calls one page reads
MAX_AGENT_ROWS = 50
PERIODS = {7: "7 days", 14: "14 days", 30: "30 days", 90: "90 days"}
KINDS = {"series": "A figure over time", "single": "One figure",
         "agents": "A table by agent", "fault": "The count of a fault"}
STATS = {"median": "Median", "p95": "95th percentile", "p99": "99th percentile", "mean": "Mean",
         "max": "Highest", "count": "Calls above the limit", "share": "Share of calls above the limit"}
GROUPS = {"day": "A point per day", "week": "A point per week"}
WIDTHS = {1: "narrow", 2: "wide", 3: "full width"}

# The figures: the calls list's metric filter columns (key, label, unit). A key
# ending in "_count" is a number of events, anything else is seconds.
FIGURES = {k: (label, "n" if k.endswith("_count") else "s") for k, label, _g in queries.TIMING_COLUMNS}
COLS = tuple(FIGURES)
# A fault is "found on a call" when its calls-list figure is above 0.
FAULT_FIGURE = {"talk-over": "talk_over_s", "missed-interruption": "missed_interruption_count",
                "dead-air": "dead_air_longest_s", "slow-reply": "slow_reply_count"}
FAULT_LABELS = {k: timing.FAULT_WORDS[k] for k in FAULT_FIGURE}
# Above this a reply is slow (the calls list marks it the same way); 0 for the rest.
DEFAULT_LIMIT = {k: (timing.SLOW_REPLY_S if k.startswith("reply_") else 0.0) for k in COLS}


# ------------------------------------------------------------------ tables

class Dashboard(m.Base):
    __tablename__ = "dashboards"
    id: Mapped[str] = m._pk()
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(MAX_NAME))
    position: Mapped[int] = mapped_column(Integer, default=0)
    created_by: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=m.utcnow)


class DashboardWidget(m.Base):
    __tablename__ = "dashboard_widgets"
    id: Mapped[str] = m._pk()
    dashboard_id: Mapped[str] = mapped_column(ForeignKey("dashboards.id", ondelete="CASCADE"),
                                              index=True)
    position: Mapped[int] = mapped_column(Integer, default=0)
    width: Mapped[int] = mapped_column(Integer, default=2)
    config: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict)


class DashboardHome(m.Base):
    """The dashboard an owner made the first page of the project (one row each)."""
    __tablename__ = "dashboard_home"
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"),
                                            primary_key=True)
    dashboard_id: Mapped[str] = mapped_column(ForeignKey("dashboards.id", ondelete="CASCADE"))
    set_by: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    set_at: Mapped[dt.datetime] = mapped_column(DateTime, default=m.utcnow)


def home_path(db: DbSession, pid: str) -> Optional[str]:
    """Where the project's first page goes, when an owner chose a dashboard."""
    did = db.scalar(select(DashboardHome.dashboard_id).where(DashboardHome.project_id == pid))
    return f"/p/{pid}/dashboards/{did}" if did else None


# ------------------------------------------------------------ widget settings

def default_title(cfg: Dict[str, Any]) -> str:
    if cfg["kind"] == "fault":
        return FAULT_LABELS[cfg["fault"]]
    return f"{FIGURES[cfg['figure']][0]}, {STATS[cfg['stat']].lower()}"


def limit_of(cfg: Dict[str, Any]) -> float:
    if cfg["kind"] == "fault":
        return 0.0
    return cfg["limit"] if cfg.get("limit") is not None else DEFAULT_LIMIT[cfg["figure"]]


def _limit_text(value):
    return str(float(value)).removesuffix(".0")


def parse_widget(values: Dict[str, Any], known_agents: Tuple[str, ...] = ()) -> Dict[str, Any]:
    """The settings of a widget from form values, or ValueError saying which is wrong."""
    def pick(key, choices, label):
        v = str(values.get(key) or "").strip()
        if v not in {str(c) for c in choices}:
            raise ValueError(f"Pick {label} from the list.")
        return v
    kind = pick("kind", KINDS, "what to show")
    cfg: Dict[str, Any] = {"kind": kind}
    cfg["figure"] = pick("figure", FIGURES, "a figure") if kind != "fault" else COLS[0]
    cfg["stat"] = pick("stat", STATS, "a statistic") if kind != "fault" else "count"
    cfg["fault"] = pick("fault", FAULT_FIGURE, "a fault") if kind == "fault" else "talk-over"
    agent = str(values.get("agent") or "").strip()
    if len(agent) > 200:
        raise ValueError("The agent id is too long.")
    cfg["agent"] = agent
    cfg["period"] = int(pick("period", PERIODS, "a period"))
    cfg["group"] = pick("group", GROUPS, "day or week") if kind == "series" else "day"
    cfg["compare"] = str(values.get("compare") or "") in ("1", "on", "true")
    lv = values.get("limit")
    raw = "" if lv is None else str(lv).strip()
    cfg["limit"] = None
    if raw and cfg["stat"] in ("count", "share") and kind != "fault":
        try:
            lim = float(raw)
        except ValueError:
            raise ValueError("The limit is a number.") from None
        if not math.isfinite(lim) or lim < 0 or lim > 100000:
            raise ValueError("The limit is a number from 0 up.")
        cfg["limit"] = lim
    title = " ".join(str(values.get("title") or "").split())
    if len(title) > MAX_TITLE:
        raise ValueError(f"A title is at most {MAX_TITLE} characters.")
    cfg["title"] = title or default_title(cfg)
    return cfg


def clean(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """A stored config read back. A setting that is missing (an older version did
    not save it) takes its default; one that no longer exists makes the widget
    ``broken`` (kind "broken", with the reason), never another figure's widget."""
    src = cfg if isinstance(cfg, dict) else {}
    try:
        return parse_widget({**{"kind": "series", "figure": COLS[0], "stat": "median",
                                "fault": "talk-over", "period": 30, "group": "day"},
                             **{k: v for k, v in src.items() if v is not None},
                             "compare": "1" if src.get("compare") else ""})
    except ValueError as exc:
        title = " ".join(str(src.get("title") or "").split())[:MAX_TITLE] or "A widget"
        return {"kind": "broken", "broken": str(exc), "title": title, "figure": COLS[0], "stat": "median",
                "fault": "talk-over", "agent": "", "period": 30, "group": "day", "compare": False,
                "limit": None}


# --------------------------------------------------------------------- scan

class Scan:
    """The calls of one project over one date range, read once and shared by
    every widget of a page: a call's figures, its time and its agent. Counting
    the same call in two widgets reads the one record."""

    def __init__(self, db: DbSession, pid: str, start: dt.datetime, end: dt.datetime, *, limit=None):
        cap = SCAN_LIMIT if limit is None else limit
        tl = m.Call.timeline
        q = (select(m.Call.id, m.Call.ts, m.Call.agent_id, m.Call.duration_s, m.Call.incidents,
                    m.Call.score, tl["timing"], tl[("timing_error", "schema")].as_string())
             .where(m.Call.project_id == pid, m.Call.ts >= start, m.Call.ts < end)
             .order_by(m.Call.ts.desc(), m.Call.id).limit(cap + 1).execution_options(yield_per=100))
        rows = []
        for pk, ts, aid, dur, incs, score, blk, err in db.execute(q):
            line: Dict[str, Any] = {}
            if isinstance(blk, dict):
                line["timing"] = blk
            if err:
                line["timing_error"] = {"schema": err}
            block = timing.call_timing(SimpleNamespace(timeline=line, incidents=incs or [],
                                                       score=score, duration_s=dur))
            rows.append((ts, aid, tuple(block.get(c) for c in COLS), pk))
        self.truncated = len(rows) > cap
        if self.truncated and limit is not None:
            raise HTTPException(413, f"dashboard covers more than {cap} calls; shorten the period")
        rows = rows[:cap]
        # Oldest first; the same time, the list's order (id up) reversed.
        rows.sort(key=lambda r: r[3], reverse=True)
        rows.sort(key=lambda r: r[0])
        self.rows = rows
        self._by_agent: Dict[str, Tuple[List[dt.datetime], list]] = {}
        self._memo: Dict[tuple, List[float]] = {}
        self.n_read = len(rows)

    def _agent(self, agent: str) -> Tuple[List[dt.datetime], list]:
        if not self._by_agent:
            groups: Dict[str, list] = {"": self.rows}
            for r in self.rows:
                if r[1]:
                    groups.setdefault(r[1], []).append(r)
            self._by_agent = {a: ([r[0] for r in rs], rs) for a, rs in groups.items()}
        return self._by_agent.get(agent, ([], []))

    def values(self, agent: str, col: str, start: dt.datetime, end: dt.datetime
               ) -> Tuple[List[float], int, int]:
        """(the figure of each call that measured it, calls read in the range, calls
        in the range when more than the calls list reads, else 0). The calls list
        reads the newest ``SORT_LIMIT`` calls of a filter, so a range with more is
        cut to the newest of them here too, and the cut is said."""
        key = (agent, col, start, end)
        got = self._memo.get(key)
        if got is None:
            ts, rows = self._agent(agent)
            lo, hi = bisect.bisect_left(ts, start), bisect.bisect_left(ts, end)
            total, cut = hi - lo, 0
            if total > callview.SORT_LIMIT:
                lo, cut = hi - callview.SORT_LIMIT, total
            i = COLS.index(col)
            vals = [float(r[2][i]) for r in rows[lo:hi] if r[2][i] is not None]
            got = self._memo[key] = (vals, hi - lo, cut)
        return got

    def agent_groups(self, start: dt.datetime, end: dt.datetime, agent: str = ""):
        """({agent id: calls in the range}, calls with no agent id)."""
        ts, rows = self._agent(agent)
        lo, hi = bisect.bisect_left(ts, start), bisect.bisect_left(ts, end)
        calls: Dict[str, int] = {}
        none = 0
        for r in rows[lo:hi]:
            if not r[1]:
                none += 1
            else:
                calls[r[1]] = calls.get(r[1], 0) + 1
        return calls, none


class Cell:
    """One figure over one set of calls: its value (None: not measured), the calls
    it rests on, and the calls above the limit (what a count or share is of)."""
    __slots__ = ("value", "n", "above", "calls", "start", "end", "cut")

    def __init__(self, value, n, above, calls, start, end, cut=0):
        self.value, self.n, self.above, self.calls, self.start, self.end = value, n, above, calls, start, end
        self.cut = cut

    @property
    def few(self) -> bool:
        return 0 < self.n < MIN_COMPARE


def statistic(vals: List[float], stat: str, limit: float) -> Tuple[Optional[float], int]:
    """(value, calls above the limit) of one statistic over the calls' figures."""
    above = sum(1 for v in vals if v > limit)
    if not vals:
        return None, 0
    if stat == "median":
        v = timing._percentile(vals, 0.5)
    elif stat == "p95":
        v = timing._percentile(vals, 0.95)
    elif stat == "p99":
        v = timing._percentile(vals, 0.99)
    elif stat == "mean":
        v = round(sum(vals) / len(vals), 3)
    elif stat == "max":
        v = round(max(vals), 3)
    elif stat == "count":
        v = float(above)
    else:
        v = above / len(vals)
    return v, above


def cell(scan: Scan, cfg: Dict[str, Any], start: dt.datetime, end: dt.datetime) -> Cell:
    col = FAULT_FIGURE[cfg["fault"]] if cfg["kind"] == "fault" else cfg["figure"]
    vals, calls, cut = scan.values(cfg["agent"], col, start, end)
    v, above = statistic(vals, cfg["stat"], limit_of(cfg))
    return Cell(v, len(vals), above, calls, start, end, cut)


# ---------------------------------------------------------------- the windows

def windows(now: dt.datetime, days: int) -> Tuple[Tuple[dt.datetime, dt.datetime], Tuple[dt.datetime, dt.datetime]]:
    """(this period, the period before): whole UTC days, this one ending with today."""
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    end = today + dt.timedelta(days=1)
    start = end - dt.timedelta(days=days)
    return (start, end), (start - dt.timedelta(days=days), start)


def buckets(start: dt.datetime, end: dt.datetime, group: str) -> List[Tuple[dt.datetime, dt.datetime]]:
    step = dt.timedelta(days=7 if group == "week" else 1)
    out, t = [], start
    while t < end:
        out.append((t, min(t + step, end)))
        t += step
    return out


def span_text(start: dt.datetime, end: dt.datetime) -> str:
    last = end - dt.timedelta(days=1)
    return f"{start:%Y-%m-%d}" if last <= start else f"{start:%Y-%m-%d} to {last:%Y-%m-%d}"


def calls_link(pid: str, cfg: Dict[str, Any], c: Cell, agent: Optional[str] = None) -> Optional[Tuple[str, int]]:
    """(the calls list for the calls behind a cell, how many it holds), or None
    when no call is behind it. The list has the cell's dates, agent, figure and
    limit, so it holds exactly that many calls."""
    col = FAULT_FIGURE[cfg["fault"]] if cfg["kind"] == "fault" else cfg["figure"]
    counted = cfg["stat"] in ("count", "share")
    n = c.above if counted else c.n
    if not n:
        return None
    q = {"date_from": f"{c.start:%Y-%m-%d}", "date_to": f"{c.end - dt.timedelta(days=1):%Y-%m-%d}",
         "metric": col, "metric_op": ">" if counted else ">=",
         "metric_value": _limit_text(limit_of(cfg)) if counted else "0"}
    who = cfg["agent"] if agent is None else agent
    if who:
        q["agent"] = who
    return f"/p/{pid}/calls?{urlencode(q)}", n


# ------------------------------------------------------------------ words

def fmt(v: Optional[float], cfg: Dict[str, Any]) -> str:
    if v is None:
        return "not measured"
    stat = cfg["stat"]
    if stat == "share":
        return f"{v * 100:.1f}%"
    if stat == "count" or cfg["kind"] == "fault":
        return f"{int(v)}"
    # The engine's own figures are to three places: show them as they are (rounding
    # to two here would round a second time).
    if FIGURES[cfg["figure"]][1] == "s":
        text = f"{v:.3f}"
        return (text[:-1] if text.endswith("0") else text) + " s"
    return f"{v:.3f}".rstrip("0").rstrip(".")


def calls_word(n: int) -> str:
    return f"{n} call{'' if n == 1 else 's'}"


def of_text(c: Cell, cfg: Dict[str, Any]) -> str:
    """What a cell rests on, in words."""
    if not c.n:
        return "not measured on any call" if c.calls else "no calls"
    word = calls_word(c.n)
    if c.n < c.calls:
        word += f" of {c.calls}"
    if c.cut:
        word += f", the newest {c.calls} of {c.cut} calls, as the calls list reads"
    return word + (" (too few to rely on)" if c.few else "")


def change(now: Cell, before: Cell, cfg: Dict[str, Any]) -> Dict[str, Any]:
    """The change since the period before, or why there is none."""
    if now.value is None or before.value is None:
        return {"ok": False, "text": "No comparison: a figure was not measured in one of the periods."}
    if now.n < MIN_COMPARE or before.n < MIN_COMPARE:
        return {"ok": False, "text": f"Too few calls to compare: {now.n} now, {before.n} before. "
                                     f"At least {MIN_COMPARE} are needed in each period."}
    d = now.value - before.value
    if cfg["stat"] == "share":
        amount = f"{abs(d) * 100:.1f} points"
    else:
        amount = calls_word(int(round(abs(d)))) if cfg["stat"] == "count" else fmt(abs(d), cfg)
        if before.value:
            amount += f" ({abs(d) / before.value * 100:.0f}%)"
    if abs(d) < 1e-9:
        return {"ok": True, "dir": "same", "text": "No change", "was": fmt(before.value, cfg)}
    up = d > 0
    return {"ok": True, "dir": "up" if up else "down", "was": fmt(before.value, cfg),
            "text": f"{'Up' if up else 'Down'} {amount}"}


# -------------------------------------------------------------------- chart

W, H = 480, 250
PAD_L, PAD_R, PAD_T, PAD_B = 46, 14, 34, 30
BG = "#0d1117"


def _marker(shape: str, x: float, y: float, colour: str, hollow: bool) -> str:
    fill = f'fill="{BG}" stroke="{colour}" stroke-width="2"' if hollow else f'fill="{colour}"'
    if shape == "square":
        return f'<rect x="{x - 3.5:.1f}" y="{y - 3.5:.1f}" width="7" height="7" {fill}/>'
    return f'<circle cx="{x:.1f}" cy="{y:.1f}" r="3.5" {fill}/>'


def _axis(v: float, cfg: Dict[str, Any]) -> str:
    if cfg["stat"] == "share":
        return f"{v * 100:g}%"
    return f"{v:.10g}" + (" s" if cfg["stat"] != "count" and FIGURES[cfg["figure"]][1] == "s" else "")


def chart_svg(pid: str, cfg: Dict[str, Any], rows: List[Dict[str, Any]]) -> Markup:
    """A figure over time as inline SVG. ``rows``: [{"label", "full", "now": Cell,
    "before": Cell or None, "link"}]. Each point is a link to its calls and carries a
    <title>; this period is a round marker on a solid line, the period before a
    square on a dashed line, and a point on few calls is hollow, so colour is never
    the only cue."""
    n = len(rows)
    lines = [("now", "This period", SKY, "circle", "")]
    if any(r["before"] is not None and r["before"].value is not None for r in rows):
        lines.append(("before", "Period before", ORANGE, "square", "6 3"))
    vals = [r[k].value for r in rows for k, *_ in lines if r[k] is not None and r[k].value is not None]
    top = _nice_max(max(vals) * 1.05) if vals else 1.0
    if cfg["stat"] == "share":
        top = min(top, 1.0)
    ticks = [(v, _axis(v, cfg)) for v in (top * k / 4 for k in range(5))]
    left = max(PAD_L, 8 + 9 * max(len(label) for _, label in ticks))
    pw, ph = W - left - PAD_R, H - PAD_T - PAD_B

    def X(i):
        return left + pw * (i + 0.5) / n

    def Y(v):
        return PAD_T + ph * (1 - v / top)
    first = next((r["now"].value for r in rows if r["now"].value is not None), None)
    last = next((r["now"].value for r in reversed(rows) if r["now"].value is not None), None)
    summary = f"{cfg['title']}: " + ("not measured in this period" if not vals else
                                     f"from {fmt(first, cfg)} to {fmt(last, cfg)}")
    o = [f'<svg xmlns="http://www.w3.org/2000/svg" class="tchart" viewBox="0 0 {W} {H}" role="img" '
         f'width="100%" aria-label="{escape(summary)}" font-family="ui-sans-serif,system-ui,sans-serif" '
         f'font-size="13">']
    for v, label in ticks:
        o.append(f'<line x1="{left}" x2="{W - PAD_R}" y1="{Y(v):.1f}" y2="{Y(v):.1f}" stroke="{BORDER}"/>'
                 f'<text x="{left - 6}" y="{Y(v) + 4:.1f}" text-anchor="end" fill="{MUTED}">'
                 f'{escape(label)}</text>')
    every = max(1, math.ceil(n / 5))
    for i in range(0, n, every):
        o.append(f'<text x="{X(i):.1f}" y="{H - 8}" text-anchor="middle" fill="{MUTED}">'
                 f'{escape(rows[i]["label"])}</text>')
    lx = PAD_L
    for key, label, col, shape, dash in lines:
        d = f' stroke-dasharray="{dash}"' if dash else ""
        o.append(f'<line x1="{lx}" x2="{lx + 18}" y1="13" y2="13" stroke="{col}" stroke-width="2.5"{d}/>'
                 f'{_marker(shape, lx + 9, 13, col, False)}'
                 f'<text x="{lx + 24}" y="17" fill="{INK}">{escape(label)}</text>')
        lx += 36 + 7.5 * len(label)
    for key, label, col, shape, dash in lines:
        d = f' stroke-dasharray="{dash}"' if dash else ""
        run: list = []
        runs = []
        for i, r in enumerate(rows):
            c = r[key]
            if c is None or c.value is None:
                if run:
                    runs.append(run)
                run = []
            else:
                run.append((X(i), Y(c.value)))
        if run:
            runs.append(run)
        for rn in runs:
            if len(rn) > 1:
                o.append(f'<path d="M{" L".join(f"{x:.1f} {y:.1f}" for x, y in rn)}" fill="none" '
                         f'stroke="{col}" stroke-width="2.5" stroke-linejoin="round" '
                         f'stroke-linecap="round"{d}/>')
        for i, r in enumerate(rows):
            c = r[key]
            if c is None or c.value is None:
                continue
            tip = (f"{label}, {r['full'] if key == 'now' else span_text(c.start, c.end)}: "
                   f"{fmt(c.value, cfg)}, {of_text(c, cfg)}")
            pt = _marker(shape, X(i), Y(c.value), col, c.few) + \
                f'<circle cx="{X(i):.1f}" cy="{Y(c.value):.1f}" r="9" fill="transparent"/>'
            link = r["links"].get(key)
            if link:
                o.append(f'<a href="{escape(link)}" aria-label="{escape(tip)}. Open the calls">'
                         f'<title>{escape(tip)}</title>{pt}</a>')
            else:
                o.append(f'<g><title>{escape(tip)}</title>{pt}</g>')
    if not vals:
        o.append(f'<text x="{W / 2}" y="{PAD_T + ph / 2}" text-anchor="middle" fill="{MUTED}">'
                 f'Not measured in this period</text>')
    o.append("</svg>")
    return Markup("".join(o))


# ------------------------------------------------------------ widget models

def build_widget(scan: Scan, pid: str, cfg: Dict[str, Any], now: dt.datetime, namer) -> Dict[str, Any]:
    """Everything one widget shows, from the shared scan."""
    if cfg["kind"] == "broken":
        return {"cfg": cfg, "kind": "broken", "broken": cfg["broken"]}
    cur, prev = windows(now, cfg["period"])
    out: Dict[str, Any] = {"cfg": cfg, "kind": cfg["kind"], "period": PERIODS[cfg["period"]],
                           "span": span_text(*cur), "span_before": span_text(*prev) if cfg["compare"] else None}
    whole = cell(scan, cfg, *cur)
    before = cell(scan, cfg, *prev) if cfg["compare"] else None
    out.update(now=whole, before=before, value=fmt(whole.value, cfg), rests=of_text(whole, cfg),
               link=calls_link(pid, cfg, whole))
    if before is not None:
        out["before_value"] = fmt(before.value, cfg)
        out["before_rests"] = of_text(before, cfg)
        out["change"] = change(whole, before, cfg)
    if cfg["kind"] == "fault":
        out["rests"] = (f"{whole.above} of {calls_word(whole.n)} where this can be measured"
                        if whole.n else of_text(whole, cfg))
        out["value"] = str(whole.above) if whole.n else "not measured"
        out["words"] = FAULT_LABELS[cfg["fault"]]
        if before is not None:
            out["before_value"] = str(before.above) if before.n else "not measured"
            out["before_rests"] = (f"{before.above} of {calls_word(before.n)}" if before.n
                                   else of_text(before, cfg))
            sh = lambda c: (c.above / c.n) if c.n else None  # noqa: E731
            a = Cell(sh(whole), whole.n, whole.above, whole.calls, whole.start, whole.end)
            b = Cell(sh(before), before.n, before.above, before.calls, before.start, before.end)
            out["change"] = change(a, b, {**cfg, "stat": "share"})
    if cfg["kind"] == "series":
        rows = []
        pcur = buckets(*cur, cfg["group"])
        pprev = buckets(*prev, cfg["group"]) if cfg["compare"] else []
        for i, (s, e) in enumerate(pcur):
            c = cell(scan, cfg, s, e)
            b = cell(scan, cfg, *pprev[i]) if i < len(pprev) else None
            links, link_n = {}, {}
            for key, cc in (("now", c), ("before", b)):
                lk = calls_link(pid, cfg, cc) if cc is not None else None
                if lk:
                    links[key], link_n[key] = lk
            rows.append({"label": f"{s:%b %d}", "full": span_text(s, e), "now": c, "before": b,
                         "links": links, "link_n": link_n,
                         "value": fmt(c.value, cfg), "rests": of_text(c, cfg),
                         "before_value": fmt(b.value, cfg) if b is not None else None,
                         "before_rests": of_text(b, cfg) if b is not None else None})
        out["rows"] = rows
        out["svg"] = chart_svg(pid, cfg, rows)
        out["group_word"] = "week" if cfg["group"] == "week" else "day"
        out["week_note"] = (f"A week is a block of 7 days counted from {cur[0]:%Y-%m-%d}, not a calendar "
                            f"week; the last block can be shorter." if cfg["group"] == "week" else "")
    if cfg["kind"] == "agents":
        out.update(agent_rows(scan, pid, cfg, cur, prev, namer))
    return out


def agent_rows(scan: Scan, pid: str, cfg, cur, prev, namer) -> Dict[str, Any]:
    col = cfg["figure"]
    lim = limit_of(cfg)
    calls, none = scan.agent_groups(*cur, agent=cfg["agent"])
    rows = []
    for aid in sorted(calls, key=lambda a: (-calls[a], a))[:MAX_AGENT_ROWS]:
        # Each row is its own cell, read as the list reads the row's own link.
        vals, n_calls, cut = scan.values(aid, col, *cur)
        v, above = statistic(vals, cfg["stat"], lim)
        c = Cell(v, len(vals), above, n_calls, *cur, cut)
        row = {"agent": namer(aid), "id": aid, "cell": c, "value": fmt(v, cfg), "rests": of_text(c, cfg),
               "link": calls_link(pid, cfg, c, agent=aid)}
        if cfg["compare"]:
            pvals, pn, pcut = scan.values(aid, col, *prev)
            pv, pab = statistic(pvals, cfg["stat"], lim)
            pc = Cell(pv, len(pvals), pab, pn, *prev, pcut)
            row.update(before_value=fmt(pv, cfg), before_rests=of_text(pc, cfg),
                       change=change(c, pc, cfg))
        rows.append(row)
    return {"agent_rows": rows, "agent_more": max(0, len(calls) - MAX_AGENT_ROWS), "no_agent": none}


# ---------------------------------------------------------------- queries

def dashboards_of(db: DbSession, pid: str) -> List[Dashboard]:
    return list(db.scalars(select(Dashboard).where(Dashboard.project_id == pid)
                           .order_by(Dashboard.position, Dashboard.created_at, Dashboard.id)))


def widgets_of(db: DbSession, did: str) -> List[DashboardWidget]:
    return list(db.scalars(select(DashboardWidget).where(DashboardWidget.dashboard_id == did)
                           .order_by(DashboardWidget.position, DashboardWidget.id)))


def _find(db: DbSession, ctx: ProjectCtx, did: str) -> Dashboard:
    d = db.get(Dashboard, did)
    if d is None or d.project_id != ctx.project.id:
        raise HTTPException(404, "not found")
    return d


def _widget(db: DbSession, d: Dashboard, wid: str) -> DashboardWidget:
    w = db.get(DashboardWidget, wid)
    if w is None or w.dashboard_id != d.id:
        raise HTTPException(404, "not found")
    return w


def render_all(db: DbSession, pid: str, widgets: List[DashboardWidget], namer,
               now: Optional[dt.datetime] = None, *, limit=None) -> Tuple[List[Dict[str, Any]], Scan]:
    """Every widget's model from ONE read of the calls: the range is the widest any
    widget needs."""
    now = now or m.utcnow()
    cfgs = [clean(w.config) for w in widgets]
    live = [c for c in cfgs if c["kind"] != "broken"]
    if live:
        start = min((windows(now, c["period"])[1 if c["compare"] else 0][0] for c in live))
        end = max(windows(now, c["period"])[0][1] for c in live)
    else:
        start = end = now
    scan = Scan(db, pid, start, end, limit=limit)
    out = []
    for w, cfg in zip(widgets, cfgs):
        model = build_widget(scan, pid, cfg, now, namer)
        model.update(id=w.id, width=w.width)
        out.append(model)
    return out, scan


def _base(request, ctx, user, db, **extra):
    return dict(user=user, ctx=ctx, project=ctx.project, org=ctx.org, section="dashboards",
                projects=user_projects(db, user), agent_name=agents_mod.namer(request, db, ctx), **extra)


def _audit(request: Request, db: DbSession, ctx: ProjectCtx, user, action: str, **target) -> None:
    audit.append(db, ctx.org.id, action, actor_kind="user", actor_id=user.id, actor_label=user.email,
                 target=dict(target, pid=ctx.project.id), ip=client_ip(request),
                 user_agent=request.headers.get("user-agent", ""))


def _clean_name(name: str) -> str:
    name = " ".join((name or "").split())
    if not name or len(name) > MAX_NAME:
        raise ValueError(f"A dashboard needs a name of at most {MAX_NAME} characters.")
    return name


def _add_dashboard(db: DbSession, ctx: ProjectCtx, user, name: str) -> Dashboard:
    rows = dashboards_of(db, ctx.project.id)
    name = _clean_name(name)
    if len(rows) >= MAX_DASHBOARDS:
        raise ValueError(f"A project can have {MAX_DASHBOARDS} dashboards. Remove one first.")
    if any(r.name.lower() == name.lower() for r in rows):
        raise ValueError("A dashboard with this name exists.")
    d = Dashboard(project_id=ctx.project.id, name=name, created_by=user.id,
                  position=max((r.position for r in rows), default=-1) + 1)
    db.add(d)
    db.flush()
    return d


STARTER = (
    dict(kind="series", figure="reply_p50_s", stat="median", period=30, group="day", compare=True,
         title="Reply time P50", width=2),
    dict(kind="fault", fault="dead-air", period=30, compare=True, title="Long silences", width=1),
    dict(kind="series", figure="reply_p95_s", stat="median", period=30, group="day", compare=True,
         title="Reply time P95", width=2),
    dict(kind="single", figure="missed_interruption_count", stat="share", period=30, compare=True,
         title="Calls with a missed interruption", width=1),
    dict(kind="series", figure="talk_over_s", stat="mean", period=30, group="day", compare=True,
         title="Talk-over per call", width=3),
)


def _starter(db: DbSession, d: Dashboard) -> None:
    for i, spec in enumerate(STARTER):
        spec = dict(spec)
        width = spec.pop("width")
        cfg = parse_widget({**spec, "compare": "1" if spec.pop("compare") else ""})
        db.add(DashboardWidget(dashboard_id=d.id, position=i, width=width, config=cfg))


# ------------------------------------------------------------------- pages

@router.get("/p/{pid}/dashboards")
def dashboards_page(request: Request, ctx: ProjectCtx = Depends(project_ctx),
                    user=Depends(require_user), db: DbSession = Depends(get_db)):
    return _list(request, ctx, user, db)


def _list(request, ctx, user, db, error=None, status=200, name=""):
    rows = dashboards_of(db, ctx.project.id)
    home = db.scalar(select(DashboardHome.dashboard_id).where(DashboardHome.project_id == ctx.project.id))
    counts = {d.id: len(widgets_of(db, d.id)) for d in rows}
    return render(request, "dashboards.html", status, **_base(
        request, ctx, user, db, rows=rows, home=home, counts=counts, error=error, draft=name,
        notice=request.query_params.get("notice", "")[:40], max_dashboards=MAX_DASHBOARDS))


@router.post("/p/{pid}/dashboards", dependencies=[Depends(csrf_guard)])
def dashboard_create(request: Request, name: str = Form(""), starter: str = Form(""),
                     ctx: ProjectCtx = Depends(member_ctx), user=Depends(require_user),
                     db: DbSession = Depends(get_db)):
    try:
        d = _add_dashboard(db, ctx, user, name)
    except ValueError as exc:
        return _list(request, ctx, user, db, error=str(exc), status=400, name=name)
    if starter:
        _starter(db, d)
    db.commit()
    _audit(request, db, ctx, user, "dashboard.created", dashboard=d.id, name=d.name)
    return redirect(f"/p/{ctx.project.id}/dashboards/{d.id}?notice=created")


@router.get("/p/{pid}/dashboards/{did}")
def dashboard_view(did: str, request: Request, view: str = "", ctx: ProjectCtx = Depends(project_ctx),
                   user=Depends(require_user), db: DbSession = Depends(get_db)):
    d = _find(db, ctx, did)
    ws = widgets_of(db, d.id)
    namer = agents_mod.namer(request, db, ctx)
    models, scan = render_all(db, ctx.project.id, ws, namer,
                              limit=request.app.state.settings.max_scan_rows)
    home = db.scalar(select(DashboardHome.dashboard_id).where(DashboardHome.project_id == ctx.project.id))
    return render(request, "dashboard.html", **_base(
        request, ctx, user, db, d=d, widgets=models, scan=scan, is_home=(home == d.id),
        tables=(view == "tables"), notice=request.query_params.get("notice", "")[:40],
        n_widgets=len(ws), max_widgets=MAX_WIDGETS, widths=WIDTHS, limit_of=limit_of, limit_text=_limit_text,
        min_calls=MIN_COMPARE, figures={k: v[0] for k, v in FIGURES.items()}, stats=STATS, others=dashboards_of(db, ctx.project.id)))


def _guard_name(db, ctx, d, name):
    name = _clean_name(name)
    if any(r.id != d.id and r.name.lower() == name.lower() for r in dashboards_of(db, ctx.project.id)):
        raise ValueError("A dashboard with this name exists.")
    return name


@router.post("/p/{pid}/dashboards/{did}/rename", dependencies=[Depends(csrf_guard)])
def dashboard_rename(did: str, request: Request, name: str = Form(""), base: str = Form(""),
                     ctx: ProjectCtx = Depends(member_ctx), user=Depends(require_user),
                     db: DbSession = Depends(get_db)):
    d = _find(db, ctx, did)
    if base and base != d.name:
        return redirect(f"/p/{ctx.project.id}/dashboards/{d.id}?notice=changed")
    try:
        d.name = _guard_name(db, ctx, d, name)
    except ValueError as exc:
        return redirect(f"/p/{ctx.project.id}/dashboards/{d.id}?notice=" + ("name-used" if "exists" in str(exc)
                                                                          else "name-bad"))
    db.commit()
    _audit(request, db, ctx, user, "dashboard.renamed", dashboard=d.id, name=d.name)
    return redirect(f"/p/{ctx.project.id}/dashboards/{d.id}?notice=saved")


def _swap(rows: list, item, direction: str) -> bool:
    """Move ``item`` up or down in the ordered ``rows``; positions are renumbered 0..n."""
    i = next((k for k, r in enumerate(rows) if r.id == item.id), None)
    j = None if i is None else i + (-1 if direction == "up" else 1)
    if i is None or direction not in ("up", "down") or j < 0 or j >= len(rows):
        return False
    rows[i], rows[j] = rows[j], rows[i]
    for k, r in enumerate(rows):
        r.position = k
    return True


@router.post("/p/{pid}/dashboards/{did}/move", dependencies=[Depends(csrf_guard)])
def dashboard_move(did: str, direction: str = Form(""), ctx: ProjectCtx = Depends(member_ctx),
                   db: DbSession = Depends(get_db)):
    d = _find(db, ctx, did)
    _swap(dashboards_of(db, ctx.project.id), d, direction)
    db.commit()
    return redirect(f"/p/{ctx.project.id}/dashboards")


@router.post("/p/{pid}/dashboards/{did}/delete", dependencies=[Depends(csrf_guard)])
def dashboard_delete(did: str, request: Request, ctx: ProjectCtx = Depends(member_ctx),
                     user=Depends(require_user), db: DbSession = Depends(get_db)):
    d = _find(db, ctx, did)
    name = d.name
    db.execute(delete(DashboardHome).where(DashboardHome.dashboard_id == d.id))
    db.execute(delete(DashboardWidget).where(DashboardWidget.dashboard_id == d.id))
    db.delete(d)
    db.commit()
    _audit(request, db, ctx, user, "dashboard.deleted", dashboard=did, name=name)
    return redirect(f"/p/{ctx.project.id}/dashboards?notice=deleted")


@router.post("/p/{pid}/dashboards/{did}/home", dependencies=[Depends(csrf_guard)])
def dashboard_home(did: str, request: Request, on: str = Form("1"), ctx: ProjectCtx = Depends(owner_ctx),
                   user=Depends(require_user), db: DbSession = Depends(get_db)):
    """An owner makes this dashboard the first page of the project, or clears it."""
    d = _find(db, ctx, did)
    row = db.get(DashboardHome, ctx.project.id)
    if on == "1":
        if row is None:
            db.add(DashboardHome(project_id=ctx.project.id, dashboard_id=d.id, set_by=user.id))
        else:
            row.dashboard_id, row.set_by, row.set_at = d.id, user.id, m.utcnow()
    elif row is not None and row.dashboard_id == d.id:
        db.delete(row)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
    _audit(request, db, ctx, user, "dashboard.home_set" if on == "1" else "dashboard.home_cleared",
           dashboard=d.id, name=d.name)
    return redirect(f"/p/{ctx.project.id}/dashboards/{d.id}?notice=" + ("home" if on == "1" else "unhome"))


# ------------------------------------------------------------------ widgets

def _form_ctx(request, ctx, user, db, d, *, values, wid=None, error=None, status=200, token=""):
    known = queries.call_filters(db, ctx.project.id)
    namer = agents_mod.namer(request, db, ctx)
    return render(request, "dashboard_widget.html", status, **_base(
        request, ctx, user, db, d=d, wid=wid, v=values, error=error, token=token, kinds=KINDS, stats=STATS,
        figures={k: v[0] for k, v in FIGURES.items()}, faults=FAULT_LABELS, periods=PERIODS,
        groups=GROUPS, widths=WIDTHS, agent_choices=[(a, namer(a)) for a in known],
        default_limits={k: f"{v:g}" for k, v in DEFAULT_LIMIT.items()}))


def _values(cfg: Optional[Dict[str, Any]] = None, width: int = 2) -> Dict[str, Any]:
    cfg = cfg or {"kind": "series", "figure": COLS[0], "stat": "median", "fault": "talk-over",
                  "agent": "", "period": 30, "group": "day", "compare": True, "limit": None, "title": ""}
    title = "" if cfg.get("title") == default_title(cfg) else cfg.get("title", "")
    return {**cfg, "title": title, "width": width,
            "limit": "" if cfg.get("limit") is None else _limit_text(cfg["limit"])}


@router.get("/p/{pid}/dashboards/{did}/widgets/new")
def widget_new(did: str, request: Request, ctx: ProjectCtx = Depends(member_ctx),
               user=Depends(require_user), db: DbSession = Depends(get_db)):
    d = _find(db, ctx, did)
    return _form_ctx(request, ctx, user, db, d, values=_values())


@router.get("/p/{pid}/dashboards/{did}/widgets/{wid}/edit")
def widget_edit(did: str, wid: str, request: Request, ctx: ProjectCtx = Depends(member_ctx),
                user=Depends(require_user), db: DbSession = Depends(get_db)):
    d = _find(db, ctx, did)
    w = _widget(db, d, wid)
    cfg = clean(w.config)
    vals = _values(None if cfg["kind"] == "broken" else cfg, w.width)
    if cfg["kind"] == "broken":
        vals["title"] = (w.config or {}).get("title") or ""
    return _form_ctx(request, ctx, user, db, d, wid=w.id, values=vals, token=_token(w))


def _token(w: DashboardWidget) -> str:
    """What a form was opened on: changes when anyone saves the widget."""
    return hashlib.sha1(json.dumps([w.config, w.width], sort_keys=True, default=str).encode()).hexdigest()[:16]


def _width(v: Any) -> int:
    try:
        w = int(v)
    except (TypeError, ValueError):
        return 2
    return w if w in WIDTHS else 2


async def _save(request: Request, ctx, user, db, did: str, wid: Optional[str]):
    d = _find(db, ctx, did)
    w = _widget(db, d, wid) if wid else None
    form = await request.form()
    raw = {k: str(form.get(k) or "") for k in ("title", "kind", "figure", "stat", "fault", "agent",
                                              "period", "group", "compare", "limit", "width")}
    opened_on = str(form.get("base") or "")
    if w is not None and opened_on and opened_on != _token(w):
        cfg = clean(w.config)
        vals = _values(None if cfg["kind"] == "broken" else cfg, w.width)
        return _form_ctx(request, ctx, user, db, d, wid=wid, values=vals, token=_token(w), status=409,
                         error="This widget was changed by someone else after you opened it. "
                               "The form shows their settings. Make your change again.")
    try:
        if w is None and len(widgets_of(db, d.id)) >= MAX_WIDGETS:
            raise ValueError(f"A dashboard can have {MAX_WIDGETS} widgets. Remove one first.")
        cfg = parse_widget(raw)
    except ValueError as exc:
        return _form_ctx(request, ctx, user, db, d, wid=wid, values={**raw, "compare": bool(raw["compare"]),
                                                                    "width": _width(raw["width"])},
                         error=str(exc), status=400, token=opened_on)
    if w is None:
        rows = widgets_of(db, d.id)
        db.add(DashboardWidget(dashboard_id=d.id, config=cfg, width=_width(raw["width"]),
                               position=max((r.position for r in rows), default=-1) + 1))
    else:
        w.config, w.width = cfg, _width(raw["width"])
    db.commit()
    _audit(request, db, ctx, user, "dashboard.widget_saved", dashboard=d.id, title=cfg["title"])
    return redirect(f"/p/{ctx.project.id}/dashboards/{d.id}?notice=saved")


@router.post("/p/{pid}/dashboards/{did}/widgets", dependencies=[Depends(csrf_guard)])
async def widget_add(did: str, request: Request, ctx: ProjectCtx = Depends(member_ctx),
                     user=Depends(require_user), db: DbSession = Depends(get_db)):
    return await _save(request, ctx, user, db, did, None)


@router.post("/p/{pid}/dashboards/{did}/widgets/{wid}", dependencies=[Depends(csrf_guard)])
async def widget_save(did: str, wid: str, request: Request, ctx: ProjectCtx = Depends(member_ctx),
                      user=Depends(require_user), db: DbSession = Depends(get_db)):
    return await _save(request, ctx, user, db, did, wid)


@router.post("/p/{pid}/dashboards/{did}/widgets/{wid}/move", dependencies=[Depends(csrf_guard)])
def widget_move(did: str, wid: str, direction: str = Form(""), ctx: ProjectCtx = Depends(member_ctx),
                db: DbSession = Depends(get_db)):
    d = _find(db, ctx, did)
    w = _widget(db, d, wid)
    _swap(widgets_of(db, d.id), w, direction)
    db.commit()
    return redirect(f"/p/{ctx.project.id}/dashboards/{d.id}#w-{w.id}")


@router.post("/p/{pid}/dashboards/{did}/widgets/{wid}/width", dependencies=[Depends(csrf_guard)])
def widget_width(did: str, wid: str, change_: str = Form("", alias="change"),
                 ctx: ProjectCtx = Depends(member_ctx), db: DbSession = Depends(get_db)):
    d = _find(db, ctx, did)
    w = _widget(db, d, wid)
    w.width = max(1, min(3, w.width + (1 if change_ == "wider" else -1 if change_ == "narrower" else 0)))
    db.commit()
    return redirect(f"/p/{ctx.project.id}/dashboards/{d.id}#w-{w.id}")


@router.post("/p/{pid}/dashboards/{did}/widgets/{wid}/delete", dependencies=[Depends(csrf_guard)])
def widget_delete(did: str, wid: str, ctx: ProjectCtx = Depends(member_ctx),
                  db: DbSession = Depends(get_db)):
    d = _find(db, ctx, did)
    db.delete(_widget(db, d, wid))
    db.commit()
    return redirect(f"/p/{ctx.project.id}/dashboards/{d.id}?notice=removed")


# --------------------------------------------------------------------- style

CSS = f"""
.dgrid{{display:grid;gap:14px;grid-template-columns:repeat(3,minmax(0,1fr));margin-bottom:16px}}
.dgrid>.w1{{grid-column:span 1}}.dgrid>.w2{{grid-column:span 2}}.dgrid>.w3{{grid-column:span 3}}
.dgrid>.card{{margin:0}}
@media (max-width:760px){{.dgrid{{grid-template-columns:minmax(0,1fr)}}.dgrid>.w1,.dgrid>.w2,.dgrid>.w3{{grid-column:span 1}}}}
.dbig{{font-size:30px;font-weight:700;line-height:1.2;margin:4px 0}}
.dwhy{{color:{MUTED};margin:0 0 8px}}
.dchg{{margin:8px 0 0}}
.dtools{{display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin-top:10px}}
.dtools form,.dtools .nm{{margin:0}}
.dtools button,.dtools .btn{{padding:5px 11px;font-size:13px}}
.dgrid .tchart{{display:block;width:100%;height:auto;max-width:100%;max-height:340px}}
.dgrid caption{{position:absolute;left:-9999px}}
.dgrid details{{margin-top:8px}}
.dgrid summary{{cursor:pointer}}
.dform{{display:grid;gap:4px 14px;grid-template-columns:repeat(auto-fit,minmax(220px,1fr))}}
.dform .wide{{grid-column:1/-1}}
"""


@router.get("/static/dashboards.css")
def dashboards_css():
    return PlainTextResponse(CSS, media_type="text/css", headers={"Cache-Control": "public, max-age=3600"})
