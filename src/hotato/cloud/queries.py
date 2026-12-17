"""Read models for the pages. Every function takes a project id that the caller
already proved reachable through ``deps.project_ctx``, and filters on it."""

from __future__ import annotations

import datetime as dt
from collections import Counter
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.orm import Session as DbSession

from . import db as m
from . import timing

DAYS = 7


def overview(db: DbSession, pid: str, now: Optional[dt.datetime] = None) -> dict:
    now = now or m.utcnow()
    d1, d7 = now - dt.timedelta(hours=24), now - dt.timedelta(days=7)

    def count_since(t):
        return db.scalar(select(func.count()).select_from(m.Call)
                         .where(m.Call.project_id == pid, m.Call.ts >= t)) or 0

    types: Counter = Counter()
    rows = db.execute(select(m.Call.incidents).where(
        m.Call.project_id == pid, m.Call.ts >= d7, m.Call.n_incidents > 0).limit(20000)).all()
    for (incs,) in rows:
        for i in incs or []:
            types[i.get("type", "?")] += 1

    start = (now - dt.timedelta(days=DAYS - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
    per_day = [[0, 0, 0] for _ in range(DAYS)]  # calls, scored calls, scored calls with no critical incident
    for ts, score, incs in db.execute(select(m.Call.ts, m.Call.score, m.Call.incidents).where(
            m.Call.project_id == pid, m.Call.ts >= start).limit(100000)):
        idx = (ts - start).days
        if 0 <= idx < DAYS:
            per_day[idx][0] += 1
            if score is not None:   # a call that was scored (the figure itself is not shown)
                per_day[idx][1] += 1
                per_day[idx][2] += not any(i.get("severity") == "critical" for i in incs or [])
    scored7 = sum(d[1] for d in per_day if True)
    runs = db.scalars(select(m.TestRun).where(m.TestRun.project_id == pid)
                      .order_by(m.TestRun.started_at.desc()).limit(20)).all()
    runs.reverse()
    latest = runs[-1] if runs else None
    return {
        "calls_24h": count_since(d1), "calls_7d": count_since(d7),
        "incidents_by_type": types.most_common(),
        "calls_per_day": [d[0] for d in per_day],
        "critical_free_7d": (sum(d[2] for d in per_day) / scored7) if scored7 else None,
        "critical_free_per_day": [(100.0 * d[2] / d[1]) if d[1] else None for d in per_day],
        "latest_run": latest,
        "latest_run_summary": run_summary(db, latest) if latest else None,
        "recent_incidents": recent_incidents(db, pid),
        "run_trend": [r.pass_rate for r in runs],
        "total_calls": db.scalar(select(func.count()).select_from(m.Call)
                                 .where(m.Call.project_id == pid)) or 0,
        # The turn-timing figures of the last 7 days (timing.summarize).
        "timing_7d": timing_summary(db, pid, since="7d", now=now),
    }


TURN_TYPES = ("barge-in", "talk-over", "dead-air", "latency-spike")  # stored engine types


def recent_incidents(db: DbSession, pid: str, limit: int = 8) -> list:
    """The newest turn-taking faults across the project's calls, newest
    first: [{"call": Call, "incident": {...}, "fault": one of timing.FAULTS}]
    (an interruption the agent yielded to is no fault and is left out)."""
    out = []
    for call in db.scalars(select(m.Call).where(m.Call.project_id == pid, m.Call.n_incidents > 0)
                           .order_by(m.Call.ts.desc()).limit(limit)):
        for inc in sorted(call.incidents or [], key=lambda i: i.get("severity") != "critical"):
            if inc.get("type") in TURN_TYPES and timing.fault_of(inc):
                out.append({"call": call, "incident": inc, "fault": timing.fault_of(inc)})
        if len(out) >= limit:
            break
    return out[:limit]


def run_summary(db: DbSession, run: m.TestRun) -> dict:
    """A test run in words: what it ran and its verdict counts."""
    sim = db.get(m.SimRun, run.id)
    if sim is None:
        return {"name": f"Pushed run, {run.n_cases} case{'s' * (run.n_cases != 1)}",
                "passed": run.n_pass_all, "judged": run.n_cases,
                "failed": run.n_cases - run.n_pass_all, "status": None}
    cfg = sim.config or {}
    parts = []
    if cfg.get("personas"):
        parts.append(f"{len(cfg['personas'])} persona{'s' * (len(cfg['personas']) != 1)}")
    if cfg.get("probes"):
        parts.append(f"{len(cfg['probes'])} red-team probe{'s' * (len(cfg['probes']) != 1)}")
    kind = "Red-team test" if cfg.get("probes") and not cfg.get("personas") else "Persona test"
    if cfg.get("scenarios"):
        n = len(cfg["scenarios"])
        kind = "Scenario test"
        parts.append(f"{n} scenario{'s' * (n != 1)}")
    statuses = Counter(db.scalars(select(m.SimCase.status)
                                  .where(m.SimCase.test_run_pk == run.id)).all())
    judged = statuses["passed"] + statuses["failed"] + statuses["error"]
    return {"name": f"{kind}: {' and '.join(parts) or 'no cases'}, "
                    f"{run.n_cases} call{'s' * (run.n_cases != 1)}",
            "passed": statuses["passed"], "failed": statuses["failed"] + statuses["error"],
            "judged": judged, "status": sim.status}


SINCE = {"24h": dt.timedelta(hours=24), "7d": dt.timedelta(days=7),
         "30d": dt.timedelta(days=30), "all": None}
PAGE = 50


def calls_page(db: DbSession, pid: str, *, agent=None, since="7d", incident_type=None,
               only_incidents=False, score_below: Optional[float] = None, page=1):
    q = select(m.Call).where(m.Call.project_id == pid)
    span = SINCE.get(since, SINCE["7d"])
    if span is not None:
        q = q.where(m.Call.ts >= m.utcnow() - span)
    if agent:
        q = q.where(m.Call.agent_id == agent)
    if only_incidents:
        q = q.where(m.Call.n_incidents > 0)
    if incident_type:
        q = q.where(m.Call.incident_types.contains(f",{incident_type},", autoescape=True))
    if score_below is not None:
        q = q.where(m.Call.score < score_below)
    total = db.scalar(select(func.count()).select_from(q.subquery())) or 0
    rows = db.scalars(q.order_by(m.Call.ts.desc()).offset((page - 1) * PAGE).limit(PAGE)).all()
    return rows, total


def call_filters(db: DbSession, pid: str):
    agents = [a for (a,) in db.execute(select(m.Call.agent_id).where(
        m.Call.project_id == pid, m.Call.agent_id.is_not(None)).distinct().limit(200))]
    return sorted(agents)


# ------------------------------------------------------------------ timing
# Turn-timing read models (timing.py holds the definitions). Every figure is
# pooled from the calls' timing blocks: reply P50/P95 across every turn, not an
# average of per-call figures.

TIMING_SPANS = {"24h": dt.timedelta(hours=24), "7d": dt.timedelta(days=7),
                "30d": dt.timedelta(days=30), "90d": dt.timedelta(days=90), "all": None}
TIMING_LIMIT = 20000
# The calls-list columns, in order: (key in the call's timing block, label,
# glossary key). Sorting by any of them: sort_by_timing.
TIMING_COLUMNS = (("reply_p50_s", "Reply P50", "reply_p50"),
                  ("reply_p95_s", "Reply P95", "reply_p95"),
                  ("talk_over_s", "Talk-over s", "talk_over"),
                  ("missed_interruption_count", "Missed interruptions", "missed_interruption"),
                  ("dead_air_longest_s", "Dead air s", "dead_air"),
                  ("slow_reply_count", "Slow replies", "slow_reply"))


def _timing_calls(db: DbSession, pid: str, *, since: str = "7d", agent: Optional[str] = None,
                  start: Optional[dt.datetime] = None, end: Optional[dt.datetime] = None,
                  now: Optional[dt.datetime] = None) -> list:
    q = select(m.Call).where(m.Call.project_id == pid)
    if start is None:
        span = TIMING_SPANS.get(since, TIMING_SPANS["7d"])
        if span is not None:
            start = (now or m.utcnow()) - span
    if start is not None:
        q = q.where(m.Call.ts >= start)
    if end is not None:
        q = q.where(m.Call.ts < end)
    if agent:
        q = q.where(m.Call.agent_id == agent)
    return list(db.scalars(q.order_by(m.Call.ts.desc()).limit(TIMING_LIMIT)))


def call_timing(call: m.Call) -> dict:
    """One call's timing block (timing.call_timing): the call page's numbers,
    the calls-list columns and fact rows all read this."""
    return timing.call_timing(call)


def timing_summary(db: DbSession, pid: str, *, since: str = "7d", agent: Optional[str] = None,
                   start: Optional[dt.datetime] = None, end: Optional[dt.datetime] = None,
                   now: Optional[dt.datetime] = None) -> dict:
    """The project's turn timing over a period: reply P50/P95/max across all
    turns, slow-reply rate, talk-over rate (s per call minute), dead-air rate
    (share of calls), fault counts (timing.summarize), plus ``since``."""
    calls = _timing_calls(db, pid, since=since, agent=agent, start=start, end=end, now=now)
    out = timing.summarize([timing.call_timing(c) for c in calls])
    out["since"] = since if start is None else None
    out["truncated"] = len(calls) >= TIMING_LIMIT
    return out


def timing_by_agent(db: DbSession, pid: str, *, since: str = "7d",
                    now: Optional[dt.datetime] = None) -> list:
    """timing_summary per agent over the period, most calls first:
    [{"agent_id": str or None, **summary}]."""
    groups: dict = {}
    for c in _timing_calls(db, pid, since=since, now=now):
        groups.setdefault(c.agent_id, []).append(timing.call_timing(c))
    rows = [{"agent_id": a, **timing.summarize(b)} for a, b in groups.items()]
    return sorted(rows, key=lambda r: (-r["calls"], r["agent_id"] or ""))


def timing_series(db: DbSession, pid: str, *, days: int = 30, agent: Optional[str] = None,
                  now: Optional[dt.datetime] = None) -> list:
    """One point per UTC day for the last ``days`` days, oldest first:
    [{"day": "YYYY-MM-DD", **timing.summarize(calls of that day)}]. A day
    with no calls has calls 0 and None figures (a gap in the line, never 0)."""
    now = now or m.utcnow()
    first = (now - dt.timedelta(days=days - 1)).replace(hour=0, minute=0, second=0,
                                                         microsecond=0)
    buckets: list = [[] for _ in range(days)]
    for c in _timing_calls(db, pid, agent=agent, start=first, now=now):
        idx = (c.ts - first).days
        if 0 <= idx < days:
            buckets[idx].append(timing.call_timing(c))
    return [{"day": (first + dt.timedelta(days=i)).strftime("%Y-%m-%d"),
             **timing.summarize(b)} for i, b in enumerate(buckets)]


def sort_by_timing(calls: list, key: str, descending: bool = True) -> list:
    """Calls ordered by one timing column (TIMING_COLUMNS); calls with no value
    for it go last either way."""
    keys = {k for k, _l, _g in TIMING_COLUMNS}
    if key not in keys:
        raise ValueError(f"unknown timing column {key!r}")
    vals = [(c, timing.call_timing(c).get(key)) for c in calls]
    have = sorted([x for x in vals if x[1] is not None], key=lambda x: x[1],
                  reverse=descending)
    return [c for c, _v in have] + [c for c, v in vals if v is None]
