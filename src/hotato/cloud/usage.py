"""Plan usage per organisation per calendar month (UTC), and the Free-plan gate.

Scored calls are CallUsage rows (one per call, on first sight); simulation minutes
are SimUsage rows (one per test run, on first sight). A row counts in the month
its ``first_seen_at`` falls in.
"""

from __future__ import annotations

import datetime as dt
from typing import Any, Dict, NamedTuple, Optional

from fastapi import Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session as DbSession

from . import db as m
from . import plans

UPGRADE_PATH = "/billing"


class Period(NamedTuple):
    start: dt.datetime   # inclusive, naive UTC
    end: dt.datetime     # exclusive


def current_period(now: Optional[dt.datetime] = None) -> Period:
    """The calendar month (UTC) holding ``now``."""
    now = now or m.utcnow()
    start = dt.datetime(now.year, now.month, 1)
    end = dt.datetime(now.year + (now.month == 12), now.month % 12 + 1, 1)
    return Period(start, end)


def usage_for(db: DbSession, org_id: str, period: Period) -> Dict[str, Any]:
    """{"scored_calls": int, "sim_minutes": float} first seen inside ``period``."""
    calls = db.scalar(select(func.count()).select_from(m.CallUsage).where(
        m.CallUsage.org_id == org_id, m.CallUsage.first_seen_at >= period.start,
        m.CallUsage.first_seen_at < period.end)) or 0
    secs = db.scalar(select(func.coalesce(func.sum(m.SimUsage.seconds), 0.0)).where(
        m.SimUsage.org_id == org_id, m.SimUsage.first_seen_at >= period.start,
        m.SimUsage.first_seen_at < period.end)) or 0.0
    return {"scored_calls": int(calls), "sim_minutes": round(float(secs) / 60.0, 2)}


def overage(plan: plans.Plan, usage: Dict[str, Any]) -> Dict[str, Any]:
    """Use past the allowance per metric (0 when inside it or the plan has no limit)."""
    out: Dict[str, Any] = {}
    for metric in plans.METRICS:
        lim = plan.limit(metric)
        over = 0 if lim is None else max(0, usage[metric] - lim)
        out[metric] = round(over, 2) if isinstance(over, float) else over
    return out


def sim_seconds(run: Dict[str, Any]) -> float:
    """Simulated-call seconds of a validated test run. Each case run's transcript
    stamps ``t`` as seconds since that simulated call started, so its last turn's
    ``t`` is the call's length; a run with no transcript adds nothing."""
    total = 0.0
    for case in run["cases"]:
        for r in case["runs"]:
            ts = [t["t"] for t in r["transcript"] if t.get("t") is not None]
            total += max(ts) if ts else 0.0
    return total


def sim_row(db: DbSession, project: m.Project, run_id: str) -> Optional[m.SimUsage]:
    return db.scalar(select(m.SimUsage).where(m.SimUsage.project_id == project.id,
                                              m.SimUsage.run_id == run_id))


def record_sim_usage(db: DbSession, project: m.Project, run_id: str, seconds: float) -> None:
    row = sim_row(db, project, run_id)
    if row is None:
        db.add(m.SimUsage(org_id=project.org_id, project_id=project.id, run_id=run_id,
                          seconds=seconds))
    else:
        row.seconds = seconds


def plan_of(request: Request, db: DbSession, org_id: str) -> Optional[plans.Plan]:
    """The org's plan when plans are on and it has a billing row, else None (no limits)."""
    if not request.app.state.settings.plans:
        return None
    bill = db.get(m.OrgBilling, org_id)
    return plans.get(bill.plan) if bill is not None else None


class PlanLimit(Exception):
    """A hard-limit (Free) org has no room left for ``metric`` (scored_calls,
    sim_minutes or seats). The app answers 402:
    JSON under /api/, a page with an Upgrade button elsewhere."""

    def __init__(self, org_id: str, metric: str, limit: int, used):
        super().__init__(f"plan limit reached: {metric} {used}/{limit}")
        self.org_id, self.metric, self.limit, self.used = org_id, metric, limit, used

    def body(self) -> Dict[str, Any]:
        return {"ok": False, "error": "plan_limit", "metric": self.metric,
                "limit": self.limit, "used": self.used, "upgrade_url": UPGRADE_PATH}


def enforce(request: Request, db: DbSession, org_id: str, metric: str, adding: float) -> None:
    """Raise PlanLimit when the org's plan has hard limits and adding ``adding`` of
    ``metric`` would take this month's use past the allowance (a request is taken
    whole or refused whole). Soft-limit plans (overage) never block."""
    if adding <= 0:
        return
    plan = plan_of(request, db, org_id)
    if plan is None or not plan.hard_limits:
        return
    lim = plan.limit(metric)
    if lim is None:
        return
    used = usage_for(db, org_id, current_period())[metric]
    if used + adding > lim + 1e-9:
        raise PlanLimit(org_id, metric, lim, used)


def enforce_seat(request: Request, db: DbSession, org_id: str) -> None:
    """Raise PlanLimit("seats") when a hard-limit plan's org has no free seat."""
    plan = plan_of(request, db, org_id)
    if plan is None or not plan.hard_limits or plan.seats is None:
        return
    used = db.scalar(select(func.count()).select_from(m.Membership).where(
        m.Membership.org_id == org_id)) or 0
    if used >= plan.seats:
        raise PlanLimit(org_id, "seats", plan.seats, used)
