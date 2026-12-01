"""Read models for the pages. Every function takes a project id that the caller
already proved reachable through ``deps.project_ctx``, and filters on it."""

from __future__ import annotations

import datetime as dt
from collections import Counter
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.orm import Session as DbSession

from . import db as m

DAYS = 14


def overview(db: DbSession, pid: str, now: Optional[dt.datetime] = None) -> dict:
    now = now or m.utcnow()
    d1, d7 = now - dt.timedelta(hours=24), now - dt.timedelta(days=7)

    def count_since(t):
        return db.scalar(select(func.count()).select_from(m.Call)
                         .where(m.Call.project_id == pid, m.Call.ts >= t)) or 0

    avg7 = db.scalar(select(func.avg(m.Call.score))
                     .where(m.Call.project_id == pid, m.Call.ts >= d7))
    types: Counter = Counter()
    rows = db.execute(select(m.Call.incidents).where(
        m.Call.project_id == pid, m.Call.ts >= d7, m.Call.n_incidents > 0).limit(20000)).all()
    for (incs,) in rows:
        for i in incs or []:
            types[i.get("type", "?")] += 1

    start = (now - dt.timedelta(days=DAYS - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
    per_day = [[0, 0.0, 0] for _ in range(DAYS)]  # count, score sum, score n
    for ts, score in db.execute(select(m.Call.ts, m.Call.score).where(
            m.Call.project_id == pid, m.Call.ts >= start).limit(100000)):
        idx = (ts - start).days
        if 0 <= idx < DAYS:
            per_day[idx][0] += 1
            if score is not None:
                per_day[idx][1] += score
                per_day[idx][2] += 1
    runs = db.scalars(select(m.TestRun).where(m.TestRun.project_id == pid)
                      .order_by(m.TestRun.started_at.desc()).limit(20)).all()
    runs.reverse()
    latest = runs[-1] if runs else None
    return {
        "calls_24h": count_since(d1), "calls_7d": count_since(d7),
        "avg_score_7d": avg7,
        "incidents_by_type": types.most_common(),
        "calls_per_day": [d[0] for d in per_day],
        "critical_free_7d": (avg7 / 100.0) if avg7 is not None else None,
        "score_per_day": [(d[1] / d[2]) if d[2] else None for d in per_day],
        "latest_run": latest,
        "latest_run_summary": run_summary(db, latest) if latest else None,
        "recent_incidents": recent_incidents(db, pid),
        "run_trend": [r.pass_rate for r in runs],
        "total_calls": db.scalar(select(func.count()).select_from(m.Call)
                                 .where(m.Call.project_id == pid)) or 0,
    }


TURN_TYPES = ("barge-in", "talk-over", "dead-air", "latency-spike")


def recent_incidents(db: DbSession, pid: str, limit: int = 8) -> list:
    """The newest turn-taking incidents across the project's calls, newest
    first: [{"call": Call, "incident": {...}}]."""
    out = []
    for call in db.scalars(select(m.Call).where(m.Call.project_id == pid, m.Call.n_incidents > 0)
                           .order_by(m.Call.ts.desc()).limit(limit)):
        for inc in sorted(call.incidents or [], key=lambda i: i.get("severity") != "critical"):
            if inc.get("type") in TURN_TYPES:
                out.append({"call": call, "incident": inc})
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
