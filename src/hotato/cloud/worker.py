"""The periodic worker: everything the app expects to happen without a request.

``python -m hotato.cloud worker`` runs, once, each phase below, then exits. A
cron entry, or a Cloud Run job started by Cloud Scheduler, runs it every minute or so:

1. ``monitor``: every project monitor that is due (monitoring.run_due_monitors),
   then the reply times of stored recordings not yet measured
   (monitoring.backfill_timing, a bounded pass);
2. ``jobs``: first the test sets whose schedule is due get a run queued
   (testset.queue_due), then queued background jobs whose time has come: pulls,
   test-set runs, end-of-call webhooks and their retries (jobs.run_due);
3. ``runs``: due scenario schedules, then queued console test runs
   (simrun.drain), until none is left or the time budget is spent.

Overlapping runs are safe. Each item is already claimed atomically (a monitor
by moving its next run time, a job or a test run by its status), so two
workers never run one twice. On top of that each phase is held by a lease
(db.WorkerLease): a worker that finds a phase leased by a live worker skips
it, so a long test-run drain does not gather a queue of workers behind it,
and the next run still does the monitor and the jobs. A lease expires on its
own when its holder dies; the drain renews its lease between runs.

The daily work stays its own job (retention.py): retention policies, the
purge of deleted projects and workspaces past their grace period (access.py)
and audit-log pseudonymisation. SSO re-validation and token expiry are checked
on each request (deps.py), so they need no periodic phase.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import socket
import sys
import time
import uuid
from typing import Any, Callable, Dict, Optional

from sqlalchemy import delete, update
from sqlalchemy.exc import IntegrityError

from . import db as m

log = logging.getLogger(__name__)

PHASES = ("monitor", "jobs", "runs", "reports")
LEASE_S = {"monitor": 900, "jobs": 900, "runs": 900, "reports": 900}
DEFAULT_BUDGET_S = 3000      # under the hosted job's 3600 s task timeout


def holder_id() -> str:
    return f"{socket.gethostname()[:30]}-{os.getpid()}-{uuid.uuid4().hex[:8]}"


def acquire(sessions, name: str, holder: str, ttl_s: float,
            now: Optional[dt.datetime] = None) -> bool:
    """Take (or renew) the lease ``name`` for ``ttl_s`` seconds. True when
    ``holder`` holds it afterwards; False when another live holder does."""
    now = now or m.utcnow()
    until = now + dt.timedelta(seconds=ttl_s)
    with sessions() as db:
        taken = db.execute(update(m.WorkerLease)
                           .where(m.WorkerLease.name == name,
                                  (m.WorkerLease.holder == holder)
                                  | (m.WorkerLease.expires_at <= now))
                           .values(holder=holder, expires_at=until)
                           .execution_options(synchronize_session=False)).rowcount
        db.commit()
        if taken == 1:
            return True
        if db.get(m.WorkerLease, name) is not None:
            return False
        db.add(m.WorkerLease(name=name, holder=holder, expires_at=until))
        try:
            db.commit()
        except IntegrityError:   # another worker inserted it first
            db.rollback()
            return False
        return True


def release(sessions, name: str, holder: str) -> None:
    with sessions() as db:
        db.execute(delete(m.WorkerLease).where(m.WorkerLease.name == name,
                                               m.WorkerLease.holder == holder))
        db.commit()


def _phase(state, name: str, holder: str, body: Callable[[], Any]) -> Dict[str, Any]:
    if not acquire(state.sessions, name, holder, LEASE_S[name]):
        return {"phase": name, "status": "skipped", "reason": "another worker holds it"}
    t0 = time.monotonic()
    try:
        out = body()
        res = {"phase": name, "status": "ok", "result": out}
    except Exception as exc:  # noqa: BLE001 - one phase never stops the others
        log.exception("worker phase %s failed", name)
        res = {"phase": name, "status": "error", "error": f"{type(exc).__name__}: {exc}"[:500]}
    finally:
        release(state.sessions, name, holder)
    res["seconds"] = round(time.monotonic() - t0, 2)
    return res


def run_once(state, *, budget_s: float = DEFAULT_BUDGET_S, phases=PHASES,
             holder: Optional[str] = None) -> Dict[str, Any]:
    """Run each phase once (see the module text); returns a summary."""
    from . import jobs, reports, simrun, testset
    from .monitoring import backfill_timing, run_due_monitors

    holder = holder or holder_id()
    deadline = time.monotonic() + budget_s
    out = []

    def monitor():
        res = run_due_monitors(state=state)
        out = {"projects": len(res)}
        try:
            measured = backfill_timing(state)
        except Exception:  # noqa: BLE001 - a recording never fails the monitor phase
            log.exception("timing backfill failed")
        else:
            if any(measured.values()):
                out["timing_backfill"] = measured
        return out

    def due_jobs():
        queued = testset.queue_due(state)
        out = {"ran": jobs.run_due(state)}
        if queued:
            out["scheduled_testsets"] = queued
        return out

    def runs():
        n = 0
        while time.monotonic() < deadline:
            if simrun.drain(state, limit=1) == 0:
                break
            n += 1
            if not acquire(state.sessions, "runs", holder, LEASE_S["runs"]):
                break   # the lease lapsed and another worker took over
        return {"ran": n}

    def due_reports():
        return reports.run_due(state)

    bodies = {"monitor": monitor, "jobs": due_jobs, "runs": runs, "reports": due_reports}
    for name in phases:
        out.append(_phase(state, name, holder, bodies[name]))
    return {"worker": holder, "phases": out,
            "ok": all(p["status"] != "error" for p in out)}


def main(argv=None) -> int:
    from .._safe_args import SafeParser
    from .config import ConfigError

    p = SafeParser(prog="python -m hotato.cloud worker")
    p.add_argument("--budget-s", type=float, default=DEFAULT_BUDGET_S,
                   help="stop draining test runs after this many seconds")
    p.add_argument("--phase", action="append", choices=PHASES,
                   help="run only this phase (repeatable); default all")
    a = p.parse_args(argv)
    try:
        from . import simrun
        from .app import create_app
        app = create_app(executor=simrun.InlineExecutor())
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    summary = run_once(app.state, budget_s=a.budget_s, phases=tuple(a.phase or PHASES))
    print(json.dumps(summary, default=str))
    return 0 if summary["ok"] else 1
