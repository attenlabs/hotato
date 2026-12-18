"""Background jobs: the console's heavy work, out of the web request.

"Pull calls now" (up to 20 calls fetched and scored), a test-set run (up to 500
contracts re-measured), the re-check after "Add to test set", and each call an
end-of-call webhook names are stored as a :class:`~hotato.cloud.db.Job` and run
by a worker; the request returns at once and the page polls
``/p/<project>/jobs/<id>``.

The queue is the database, like the console test runs (simrun.py): a job is
claimed atomically (queued -> running), so two workers never run it twice, on
SQLite and Postgres alike. :class:`ThreadJobRunner` runs jobs on a small
in-process thread pool (the self-hosted default); :class:`InlineJobRunner` runs
each before ``submit`` returns (tests and ``--drain`` workers); a worker or
cron job calls :func:`run_due` over the same table.

Limits that keep one member from overloading a shared install:

- one pull and one test-set run in flight per project: a second click opens
  the job already running (the ``slot`` unique column holds the place);
- a member starts at most :data:`RATE_LIMIT` pulls and test-set runs per
  :data:`RATE_WINDOW_S` seconds;
- a job whose worker stopped (a restart) is failed after a bound, so it never
  holds its project's place;
- a webhook call whose recording is not ready yet is retried a bounded number
  of times (:data:`RETRY_DELAYS_S`, about 30 minutes in all).
"""

from __future__ import annotations

import datetime as dt
import logging
import math
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, List, Optional

from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session as DbSession

from . import db as m

log = logging.getLogger(__name__)

PULL, TESTSET, WEBHOOK, SCHEDULE = "pull", "testset", "webhook", "schedule"
KINDS = (PULL, TESTSET, WEBHOOK, SCHEDULE)
ONE_AT_A_TIME = (PULL, TESTSET)      # one in flight per project
RATE_LIMITED = (PULL, TESTSET)       # counted against the member's rate limit
ACTIVE = ("queued", "running")
FINISHED = ("done", "failed", "skipped")
RATE_LIMIT = 6
RATE_WINDOW_S = 600
STALE_QUEUED_S = 900                 # a queued one-at-a-time job no worker picked up
STALE_RUNNING_S = 1800               # a running job whose worker stopped
STALE_REASON = "the job stopped before finishing (the server restarted); start it again"
RETRY_DELAYS_S = (120, 300, 600, 780)  # webhook retries: 2, 7, 17 and 30 minutes after the event
WORKERS = 4
SWEEP_GRACE_S = 120                   # a due job this recent is still with its own worker
KEEP_DAYS = 30                        # finished jobs older than this are deleted
LABELS = {PULL: "pull", TESTSET: "test-set run", WEBHOOK: "webhook call",
          SCHEDULE: "scheduled run"}


class RateLimited(Exception):
    """A member started too many jobs in the window; ``message`` says so in
    words and ``retry_after_s`` says when the next one can start."""

    def __init__(self, used: int, retry_after_s: int):
        self.used, self.retry_after_s = used, max(1, int(retry_after_s))
        mins = max(1, math.ceil(self.retry_after_s / 60))
        self.message = (
            f"You started {used} pulls and test-set runs in the last "
            f"{RATE_WINDOW_S // 60} minutes, the most one member can start in that time. "
            f"The next one can start in about {mins} minute{'s' * (mins != 1)}.")
        super().__init__(self.message)


def _slot(project_id: str, kind: str) -> Optional[str]:
    return f"{project_id}:{kind}" if kind in ONE_AT_A_TIME else None


def get(db: DbSession, project_id: str, job_id: str) -> Optional[m.Job]:
    return db.scalar(select(m.Job).where(m.Job.id == job_id, m.Job.project_id == project_id))


def _is_stale(job: m.Job, now: dt.datetime) -> bool:
    if job.status == "queued":
        # a queued webhook call holds no place: it waits for a sweep or a worker
        return job.kind in ONE_AT_A_TIME and \
            (now - job.created_at).total_seconds() > STALE_QUEUED_S
    if job.status == "running":
        since = job.beat_at or job.started_at or job.created_at
        return (now - since).total_seconds() > STALE_RUNNING_S
    return False


def reap(db: DbSession, job: m.Job, now: Optional[dt.datetime] = None) -> bool:
    """Fail ``job`` when it is stale (see the module doc); True when it was.
    The update is guarded by the status it read, so a job that moved on in
    the meantime is left alone. Commits when it reaps."""
    now = now or m.utcnow()
    if not _is_stale(job, now):
        return False
    done = db.execute(update(m.Job).where(m.Job.id == job.id, m.Job.status == job.status)
                      .values(status="failed", slot=None, error=STALE_REASON, finished_at=now)
                      .execution_options(synchronize_session=False)).rowcount
    db.commit()
    db.refresh(job)
    return bool(done)


def active(db: DbSession, project_id: str, kind: str) -> Optional[m.Job]:
    """The project's queued or running job of ``kind`` (stale ones are failed
    first), else None."""
    for job in db.scalars(select(m.Job).where(m.Job.project_id == project_id, m.Job.kind == kind,
                                              m.Job.status.in_(ACTIVE))
                          .order_by(m.Job.created_at.desc())).all():
        if not reap(db, job):
            return job
    return None


def latest(db: DbSession, project_id: str, kind: str) -> Optional[m.Job]:
    return db.scalar(select(m.Job).where(m.Job.project_id == project_id, m.Job.kind == kind)
                     .order_by(m.Job.created_at.desc()).limit(1))


def check_rate(db: DbSession, user_id: str, now: Optional[dt.datetime] = None) -> None:
    """Raise :class:`RateLimited` when the member started :data:`RATE_LIMIT`
    rate-limited jobs in the last :data:`RATE_WINDOW_S` seconds (any project)."""
    now = now or m.utcnow()
    since = now - dt.timedelta(seconds=RATE_WINDOW_S)
    q = select(m.Job.created_at).where(m.Job.created_by == user_id,
                                       m.Job.kind.in_(RATE_LIMITED), m.Job.created_at > since)
    used = db.scalar(select(func.count()).select_from(q.subquery())) or 0
    if used >= RATE_LIMIT:
        oldest = db.scalar(q.order_by(m.Job.created_at).limit(1)) or now
        wait = (oldest + dt.timedelta(seconds=RATE_WINDOW_S) - now).total_seconds()
        raise RateLimited(used, wait)


def start(db: DbSession, project_id: str, user_id: Optional[str], kind: str,
          payload: Optional[Dict[str, Any]] = None) -> tuple:
    """Queue a one-at-a-time job for a member. Returns ``(job, created)``: the
    job already in flight (``created`` False) when there is one, else a new
    queued job. Raises :class:`RateLimited` past the member's rate limit.
    Commits."""
    for tries in range(3):
        have = active(db, project_id, kind)
        if have is not None:
            return have, False
        if user_id:
            check_rate(db, user_id)
        job = m.Job(project_id=project_id, kind=kind, status="queued",
                    slot=_slot(project_id, kind), payload=dict(payload or {}), result={},
                    progress={}, created_by=user_id)
        db.add(job)
        try:
            db.commit()
            return job, True
        except IntegrityError:  # a concurrent click took the slot first
            db.rollback()
            if tries == 2:
                raise
    raise AssertionError("unreachable")


def enqueue(db: DbSession, project_id: str, kind: str, payload: Dict[str, Any], *,
            attempt: int = 1, run_after: Optional[dt.datetime] = None,
            created_by: Optional[str] = None, slot: Optional[str] = None) -> Optional[m.Job]:
    """Queue a job (webhook calls and their retries). With ``slot``, None when
    a queued or running job already holds it. Commits."""
    job = m.Job(project_id=project_id, kind=kind, status="queued", payload=dict(payload),
                result={}, progress={}, attempt=attempt, run_after=run_after,
                created_by=created_by, slot=slot)
    db.add(job)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        if slot is None:
            raise
        return None
    return job


def webhook_slot(project_id: str, call_id: str) -> str:
    """The place one call's webhook job holds while queued or running, so the
    same call sent twice (Retell sends two end events) is queued once."""
    import hashlib
    return "webhook:" + hashlib.sha256(f"{project_id}\0{call_id}".encode()).hexdigest()[:48]


def enqueue_webhook(db: DbSession, project_id: str, provider: str,
                    item: Dict[str, Any]) -> Optional[m.Job]:
    """Queue the call an end-of-call webhook names; None when that call is
    already queued or running. Commits."""
    return enqueue(db, project_id, WEBHOOK, {"provider": provider, "item": dict(item)},
                   slot=webhook_slot(project_id, str(item.get("id") or "")))


def record(db: DbSession, project_id: str, kind: str, status: str, *,
           error: Optional[str] = None, result: Optional[Dict[str, Any]] = None,
           now: Optional[dt.datetime] = None) -> m.Job:
    """Store a finished job that ran nowhere (a scheduled run skipped, say), so
    the pages can show it. The caller commits."""
    now = now or m.utcnow()
    job = m.Job(project_id=project_id, kind=kind, status=status, payload={}, result=result or {},
                progress={}, error=(error or "")[:500] or None, created_at=now, finished_at=now)
    db.add(job)
    return job


def recent(db: DbSession, project_id: str, kind: str, status: Optional[str] = None,
           limit: int = 5) -> List[m.Job]:
    q = select(m.Job).where(m.Job.project_id == project_id, m.Job.kind == kind)
    if status:
        q = q.where(m.Job.status == status)
    return list(db.scalars(q.order_by(m.Job.created_at.desc()).limit(limit)))


def status_doc(job: m.Job) -> Dict[str, Any]:
    """The document the pages poll."""
    prog = job.progress if isinstance(job.progress, dict) else {}
    return {"id": job.id, "kind": job.kind, "status": job.status,
            "done": int(prog.get("done") or 0), "total": int(prog.get("total") or 0),
            "error": job.error, "result": job.result if isinstance(job.result, dict) else {},
            "created_at": job.created_at.isoformat() + "Z" if job.created_at else None,
            "finished_at": job.finished_at.isoformat() + "Z" if job.finished_at else None}


# ------------------------------------------------------------------ execution

def _beat(db: DbSession, job: m.Job, done: int, total: int) -> None:
    job.progress = {"done": int(done), "total": int(total)}
    job.beat_at = m.utcnow()
    db.commit()


def _run_pull(state, db: DbSession, job: m.Job) -> Dict[str, Any]:
    from . import monitoring

    payload = job.payload or {}
    provider = str(payload.get("provider") or "")
    first = {"since": payload.get("since"), "agents": payload.get("agents") or []} \
        if payload.get("since") or payload.get("agents") else None
    return monitoring.run_now(state, db, job.project_id, provider,
                              lister=getattr(state, "monitor_lister", None),
                              fetcher=getattr(state, "monitor_fetcher", None),
                              details=getattr(state, "monitor_details", None),
                              first=first, progress=lambda n: _beat(db, job, n, 0))


def _run_testset(state, db: DbSession, job: m.Job) -> Dict[str, Any]:
    from . import repeats, testset

    project = db.get(m.Project, job.project_id)
    n, group = repeats.job_options(db, project.id, job.payload)
    tr = testset.run(state.settings, db, project, progress=lambda d, t: _beat(db, job, d, t),
                     repeats=n, only=repeats.group_item_ids(db, group) if group else None)
    if tr is None:
        return {"empty": True}
    repeats.record_info(db, tr, repeats=n, group=group)
    out = {"run_pk": tr.id, "run_id": tr.run_id, "n_cases": tr.n_cases,
           "n_pass_all": tr.n_pass_all}
    db.commit()
    out["pruned"] = testset.prune_runs(state.settings, db, project.id)
    return out


def _run_webhook(state, db: DbSession, job: m.Job) -> Dict[str, Any]:
    """Score the one call a webhook named; while its recording is not ready,
    queue the next try until :data:`RETRY_DELAYS_S` runs out (the last try
    stores the call unscored)."""
    from . import monitoring

    p = job.payload or {}
    item, provider = dict(p.get("item") or {}), str(p.get("provider") or "")
    try:
        res = monitoring.run_now(state, db, job.project_id, provider, items=[item],
                                 fetcher=getattr(state, "monitor_fetcher", None),
                                 details=getattr(state, "monitor_details", None),
                                 attempts=max(0, job.attempt - 1))
    except Exception as exc:  # noqa: BLE001 - an unexpected error is retried like a late recording
        if job.attempt > len(RETRY_DELAYS_S):
            raise
        db.rollback()
        log.exception("webhook call %s for project %s (try %d) raised", item.get("id"),
                      job.project_id, job.attempt)
        res = {"status": "error", "error": f"{type(exc).__name__}: {exc}"[:500], "notes": [],
               "waiting": [item.get("id")]}
    if item.get("id") in (res.get("waiting") or []):
        if job.attempt <= len(RETRY_DELAYS_S):
            delay = RETRY_DELAYS_S[job.attempt - 1]
            slot, job.slot = job.slot, None  # the retry takes over this job's place
            db.commit()
            nxt = enqueue(db, job.project_id, WEBHOOK, p, attempt=job.attempt + 1,
                          run_after=m.utcnow() + dt.timedelta(seconds=delay), slot=slot)
            if nxt is not None:
                res["retry_job"], res["retry_in_s"] = nxt.id, delay
                submit(state, nxt.id, delay=delay)
        else:
            res["gave_up"] = True
    if res.get("status") != "ok" or res.get("notes"):
        log.warning("webhook call %s for project %s (try %d): %s %s %s", item.get("id"),
                    job.project_id, job.attempt, res.get("status"), res.get("error") or "",
                    "; ".join(res.get("notes") or []))
    return res


HANDLERS: Dict[str, Callable] = {PULL: _run_pull, TESTSET: _run_testset, WEBHOOK: _run_webhook}


def _due(now: dt.datetime):
    return (m.Job.status == "queued",
            or_(m.Job.run_after.is_(None), m.Job.run_after <= now))


def execute(state, job_id: str, now: Optional[dt.datetime] = None) -> Optional[str]:
    """Run one queued job whose time has come. Claims it atomically (queued ->
    running), so two workers never run it twice; returns its final status, or
    None when it was not due or another worker took it. A job never stays
    running: an exception fails it with the reason."""
    now = now or m.utcnow()
    with state.sessions() as db:
        claimed = db.execute(update(m.Job).where(m.Job.id == job_id, *_due(now))
                             .values(status="running", started_at=m.utcnow(), beat_at=m.utcnow())
                             .execution_options(synchronize_session=False)).rowcount
        db.commit()
        if not claimed:
            return None
        job = db.get(m.Job, job_id)
        db.refresh(job)
        handler = HANDLERS.get(job.kind)
        try:
            if handler is None:
                raise ValueError(f"no worker for {job.kind} jobs")
            result = handler(state, db, job)
            status, error = "done", None
        except Exception as exc:  # noqa: BLE001 - a job's failure is that job's result
            db.rollback()
            log.exception("%s job %s for project %s failed", job.kind, job_id, job.project_id)
            result, status = {}, "failed"
            error = f"{type(exc).__name__}: {exc}"[:500]
        job = db.get(m.Job, job_id, populate_existing=True)
        if job is None:  # retention or project deletion during the job
            return None
        job.status, job.slot, job.finished_at = status, None, m.utcnow()
        job.result = _jsonable(result)
        job.error = error
        db.commit()
        return status


def _jsonable(value: Any) -> Any:
    import json
    return json.loads(json.dumps(value, default=str))


def run_due(state, now: Optional[dt.datetime] = None, limit: Optional[int] = None) -> int:
    """Execute queued jobs whose time has come, oldest first (the entry point
    of a worker or cron job, and of ``--drain``); fail stale ones; delete
    finished jobs older than :data:`KEEP_DAYS`. Returns how many ran."""
    now = now or m.utcnow()
    with state.sessions() as db:
        for job in db.scalars(select(m.Job).where(m.Job.status.in_(ACTIVE))).all():
            reap(db, job, now)
        cutoff = now - dt.timedelta(days=KEEP_DAYS)
        from sqlalchemy import delete
        db.execute(delete(m.Job).where(m.Job.status.in_(FINISHED), m.Job.created_at < cutoff))
        db.commit()
        ids = list(db.scalars(select(m.Job.id).where(*_due(now)).order_by(m.Job.created_at)))
    done = 0
    for jid in ids:
        if limit is not None and done >= limit:
            break
        if execute(state, jid, now) is not None:
            done += 1
    return done


# ------------------------------------------------------------------- runners

class JobRunner:
    """Starts :func:`execute` for a queued job; ``submit`` returns promptly
    for a web request. ``delay`` holds a retry back (seconds)."""

    def submit(self, state, job_id: str, delay: float = 0.0) -> None:  # pragma: no cover
        raise NotImplementedError


class InlineJobRunner(JobRunner):
    """Runs a job before ``submit`` returns (tests and worker processes). A
    delayed job stays queued for the next :func:`run_due`."""

    def submit(self, state, job_id: str, delay: float = 0.0) -> None:
        if delay <= 0:
            execute(state, job_id)


class QueueJobRunner(JobRunner):
    """Leaves every job queued for a worker's :func:`run_due`
    (HOTATO_CLOUD_BACKGROUND=queue; worker.py)."""

    def submit(self, state, job_id: str, delay: float = 0.0) -> None:
        return None


class ThreadJobRunner(JobRunner):
    """The self-hosted default: a pool of :data:`WORKERS` daemon threads, so
    at most that many jobs run at once in a server process; a delayed job is
    handed to the pool when its time comes. A job left queued by a restart is
    run by the next submit's sweep or a :func:`run_due` worker."""

    def __init__(self, workers: int = WORKERS):
        self.pool = ThreadPoolExecutor(max_workers=max(1, workers),
                                       thread_name_prefix="hotato-job")

    def submit(self, state, job_id: str, delay: float = 0.0) -> None:
        if delay > 0:
            t = threading.Timer(delay, self.pool.submit, args=(execute, state, job_id))
            t.daemon = True
            t.start()
            return
        self.pool.submit(execute, state, job_id)


def submit(state, job_id: str, delay: float = 0.0) -> None:
    """Hand a job to the app's runner (``state.job_runner``). A state with no
    runner (the monitor tick's) leaves the job queued for :func:`run_due`."""
    runner = getattr(state, "job_runner", None)
    if runner is not None:
        runner.submit(state, job_id, delay=delay)


def sweep(state, now: Optional[dt.datetime] = None, limit: int = 20) -> int:
    """Hand the runner every queued webhook job that has been due for over
    :data:`SWEEP_GRACE_S` (a retry whose timer died with a restart, say): a job
    just queued or just due is still with its own worker or timer, so a burst
    of webhooks does not hand the same jobs over again and again. Returns how
    many."""
    cutoff = (now or m.utcnow()) - dt.timedelta(seconds=SWEEP_GRACE_S)
    with state.sessions() as db:
        ids = list(db.scalars(select(m.Job.id).where(*_due(cutoff), m.Job.kind == WEBHOOK,
                                                     m.Job.created_at <= cutoff)
                              .order_by(m.Job.created_at).limit(limit)))
    for jid in ids:
        submit(state, jid)
    return len(ids)
