"""Console test runs, the queue: pick a target, personas and red-team probes,
press Run.

A run is a TestRun (the row the Tests pages already show) plus a SimRun holding
its execution state; each simulated call is a TestCaseRow plus a SimCase. Cases
are queued on submit and executed one at a time by :func:`execute_run`, which a
:class:`RunExecutor` schedules: :class:`ThreadExecutor` runs it in-process (the
self-hosted default), :class:`InlineExecutor` runs it before returning (tests
and worker processes), and a Cloud Run job calls :func:`drain` over the same
tables. One call is run by the app's ``case_runner``
(:class:`hotato.cloud.simcases.EngineCaseRunner` by default).
"""

from __future__ import annotations

import os
import threading
from typing import Any, Dict, List, Optional

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session as DbSession

from . import db as m
from . import usage
from .security import new_id
from .simcases import (  # noqa: F401 - re-exported for the routes and templates
    CATEGORY_LABELS,
    DEFAULT_DURATION_S,
    MAX_CASES,
    MAX_COUNT,
    MAX_DURATION_S,
    MIN_DURATION_S,
    TARGET_CONNECTION,
    TARGET_KINDS,
    CaseJob,
    CaseOutcome,
    EngineCaseRunner,
    FormError,
    catalogue_entry,
    parse_form,
    personas,
    probes,
    probes_by_category,
)

RUN_ACTIVE = ("queued", "running")
CASE_FINISHED = ("passed", "failed", "completed", "error", "blocked")
# Statuses a pass rate counts: a call that completed with no verdict judged
# nothing, so it is neither a pass nor a failure.
CASE_JUDGED = ("passed", "failed", "error")
JUDGE = ("hotato-assert", "shipped assertion packs")
NO_MINUTES = "the plan has no simulation minutes left this month"


# --------------------------------------------------------------- run creation

def create_run(db: DbSession, project: m.Project, user: m.User, spec: Dict[str, Any]) -> m.TestRun:
    """Queue a run: one TestRun + SimRun, one TestCaseRow + SimCase per call.
    The caller commits."""
    now = m.utcnow()
    rows = []
    for kind, refs in (("persona", spec["personas"]), ("probe", spec["probes"])):
        for ref in refs:
            entry = catalogue_entry(kind, ref)
            for i in range(1, spec["count"] + 1):
                rows.append((kind, entry, i))
    tr = m.TestRun(
        project_id=project.id, run_id=f"console-{now:%Y%m%dT%H%M%S}-{new_id()[:8]}",
        started_at=now, finished_at=now, agent_stack=spec["target"]["kind"],
        agent_id=spec["target"]["label"][:200], judge_provider=JUDGE[0], judge_model=JUDGE[1],
        n_cases=len(rows), pass_rate=0.0, n_pass_all=0)
    db.add(tr)
    db.flush()
    db.add(m.SimRun(test_run_pk=tr.id, project_id=project.id, status="queued",
                    target=spec["target"], created_by=user.id,
                    config={k: spec[k] for k in ("personas", "probes", "count", "max_duration_s")}))
    for seq, (kind, e, i) in enumerate(rows):
        label = "Persona" if kind == "persona" else "Red-team probe"
        cat = CATEGORY_LABELS.get(e["category"], e["category"])
        case = m.TestCaseRow(
            project_id=project.id, test_run_pk=tr.id, case_id=f"{e['id']}#{i}",
            name=f"{e['title']} (call {i})", persona=f"{label}: {e['id']} ({cat})",
            goal=e["tests"], repeats=1, passed=0, pass_rate=0.0, pass_all=False,
            criteria=[], runs=[])
        db.add(case)
        db.flush()
        db.add(m.SimCase(test_case_pk=case.id, test_run_pk=tr.id, project_id=project.id,
                         seq=seq, kind=kind, ref=e["id"], status="queued", metrics={},
                         timeline={}))
    return tr


# ------------------------------------------------------------------- execution

def artifact_root(settings) -> str:
    return os.path.realpath(settings.artifact_dir)


def _inside(root: str, path: str) -> bool:
    return os.path.commonpath([root, path]) == root


def audio_file(settings, rel: Optional[str]) -> Optional[str]:
    """The absolute path of a stored recording, only when it sits inside the
    artifact root and exists."""
    if not rel:
        return None
    root = artifact_root(settings)
    path = os.path.realpath(os.path.join(root, rel))  # a symlink cannot lead out
    if not _inside(root, path) or not os.path.isfile(path):
        return None
    return path


def _summarise(db: DbSession, tr: m.TestRun) -> None:
    """Pass rate over the calls that were judged (passed, failed, error); a
    blocked call never ran and a completed one had no verdict, so both are left
    out."""
    statuses = db.scalars(select(m.SimCase.status).where(m.SimCase.test_run_pk == tr.id)).all()
    judged = [s for s in statuses if s in CASE_JUDGED]
    passed = sum(1 for s in judged if s == "passed")
    tr.n_pass_all = passed
    tr.pass_rate = (passed / len(judged)) if judged else 0.0


def _record(sc: m.SimCase, case: m.TestCaseRow, out: CaseOutcome) -> None:
    status = out.status
    sc.status, sc.finished_at = status, m.utcnow()
    sc.seconds, sc.metrics, sc.timeline = round(out.seconds, 3), out.metrics, out.timeline
    sc.audio_path, sc.error = out.audio_path, out.error[:500] if out.error else None
    ok = status == "passed"
    case.passed, case.pass_rate, case.pass_all = int(ok), float(ok), ok
    case.criteria = [{"name": v["criterion"][:300],
                      "pass_rate": 1.0 if v["verdict"] == "pass" else 0.0}
                     for v in out.verdicts if v["verdict"] in ("pass", "fail")]
    case.runs = [{"run_index": 0, "transcript": out.transcript, "tool_calls": out.tool_calls,
                  "verdicts": out.verdicts, "error": out.error}]


def _block_rest(db: DbSession, run_pk: str, reason: str) -> None:
    for sc in db.scalars(select(m.SimCase).where(m.SimCase.test_run_pk == run_pk,
                                                 m.SimCase.status == "queued")).all():
        sc.status, sc.error, sc.finished_at = "blocked", reason, m.utcnow()
        case = db.get(m.TestCaseRow, sc.test_case_pk)
        case.runs = [{"run_index": 0, "transcript": [], "tool_calls": [], "verdicts": [],
                      "error": reason}]


def _connection_secret(db: DbSession, vault, project_id: str,
                       target: Dict[str, Any]) -> Optional[str]:
    provider = TARGET_CONNECTION.get(target["kind"])
    if provider is None:
        return None
    row = db.scalar(select(m.Connection).where(m.Connection.project_id == project_id,
                                               m.Connection.provider == provider))
    if row is None:
        raise ValueError(f"the {provider} connection was removed; save its key and run again")
    return vault.decrypt(row.secret_enc)


def _finish(db: DbSession, run_pk: str, status: str, error: Optional[str] = None) -> None:
    sr, tr = db.get(m.SimRun, run_pk), db.get(m.TestRun, run_pk)
    now = m.utcnow()
    sr.status, sr.finished_at, tr.finished_at = status, now, now
    if error:
        sr.error = error[:500]
    _summarise(db, tr)
    db.commit()


def execute_run(state, run_pk: str) -> Optional[str]:
    """Run every queued call of one console run, in order, then mark it done.
    ``state`` is the app state (sessions, settings, vault, case_runner). Claims
    the run atomically (queued -> running), so two workers never run it twice.
    Before each call a hard-limit (Free) plan's remaining simulation seconds are
    checked: none left blocks the remaining calls; some left caps the call's
    duration. Each finished call's seconds are recorded as simulation usage.
    Returns the run's final status, or None when the run was not queued. An
    error outside one call (the database, say) fails the run and blocks its
    remaining calls, so a claimed run never stays "running"."""
    with state.sessions() as db:
        claimed = db.execute(update(m.SimRun).where(
            m.SimRun.test_run_pk == run_pk, m.SimRun.status == "queued")
            .values(status="running", started_at=m.utcnow())).rowcount
        db.commit()
        if not claimed:
            return None
        sr = db.get(m.SimRun, run_pk)
        project = db.get(m.Project, sr.project_id)
        run_id = db.get(m.TestRun, run_pk).run_id
        target, config = dict(sr.target), dict(sr.config)
        try:
            secret = _connection_secret(db, state.vault, project.id, target)
        except ValueError as exc:
            _block_rest(db, run_pk, str(exc))
            _finish(db, run_pk, "failed", str(exc))
            return "failed"
    try:
        _run_cases(state, run_pk, project, run_id, target, config, secret)
    except Exception as exc:  # noqa: BLE001 - never leave a claimed run "running"
        reason = f"the run stopped: {type(exc).__name__}: {exc}"[:500]
        with state.sessions() as db:
            for sc in db.scalars(select(m.SimCase).where(m.SimCase.test_run_pk == run_pk,
                                                         m.SimCase.status == "running")).all():
                sc.status, sc.error, sc.finished_at = "error", reason, m.utcnow()
            _block_rest(db, run_pk, reason)
            _finish(db, run_pk, "failed", reason)
        return "failed"
    with state.sessions() as db:
        _finish(db, run_pk, "done")
    return "done"


def _run_cases(state, run_pk: str, project: m.Project, run_id: str, target: Dict[str, Any],
               config: Dict[str, Any], secret: Optional[str]) -> None:
    from .. import simulate_pack

    st, runner = state.settings, state.case_runner
    while True:
        with state.sessions() as db:
            sc = db.scalars(select(m.SimCase).where(
                m.SimCase.test_run_pk == run_pk, m.SimCase.status == "queued")
                .order_by(m.SimCase.seq).limit(1)).first()
            if sc is None:
                break
            left = usage.sim_seconds_left(st, db, project.org_id)
            if left is not None and left < 1.0:
                _block_rest(db, run_pk, NO_MINUTES)
                db.commit()
                break
            sc.status, sc.started_at = "running", m.utcnow()
            db.commit()
            entry = catalogue_entry(sc.kind, sc.ref) or {}
            limit = float(config["max_duration_s"])
            job = CaseJob(kind=sc.kind, ref=sc.ref, scenario={}, seed=int(entry.get("seed", 0)),
                          target=target, secret=secret,
                          max_duration_s=limit if left is None else min(limit, left),
                          artifact_dir=os.path.join(artifact_root(st), project.id, run_pk,
                                                    sc.test_case_pk),
                          assert_pack=entry.get("assert_pack"), private_ok=st.private_targets)
            case_pk = sc.test_case_pk
        try:
            job.scenario = simulate_pack.load_scenario(job.ref)
            out = runner(job)
        except Exception as exc:  # noqa: BLE001 - one call's failure is that call's result
            out = CaseOutcome(error=f"{type(exc).__name__}: {exc}"[:500])
        if out.audio_path:
            root, ap = artifact_root(st), os.path.realpath(out.audio_path)
            out.audio_path = os.path.relpath(ap, root) if _inside(root, ap) else None
        with state.sessions() as db:
            _record(db.get(m.SimCase, case_pk), db.get(m.TestCaseRow, case_pk), out)
            if out.seconds > 0:
                usage.add_sim_seconds(db, project, run_id, round(out.seconds, 3))
                srow = db.get(m.SimRun, run_pk)
                srow.seconds = round((srow.seconds or 0.0) + out.seconds, 3)
            _summarise(db, db.get(m.TestRun, run_pk))
            db.commit()


STALE_MARGIN_S = 120.0
STALE_REASON = "the run stopped before finishing (the server restarted); run it again"


def _is_stale(db: DbSession, sr: m.SimRun, now) -> bool:
    """A running run outlived every call it could make: its worker died (a
    daemon thread at a restart, say). The bound is generous, so a live worker is
    never reaped."""
    if sr.status != "running" or sr.started_at is None:
        return False
    n = db.scalar(select(func.count()).select_from(m.SimCase)
                  .where(m.SimCase.test_run_pk == sr.test_run_pk)) or 0
    per_call = float((sr.config or {}).get("max_duration_s", MAX_DURATION_S)) + STALE_MARGIN_S
    return (now - sr.started_at).total_seconds() > max(n, 1) * per_call


def reap_stale(db: DbSession, run_pk: Optional[str] = None) -> int:
    """Fail stale running runs (one run, or all of them); returns how many.
    Commits when it reaps."""
    q = select(m.SimRun).where(m.SimRun.status == "running")
    if run_pk is not None:
        q = q.where(m.SimRun.test_run_pk == run_pk)
    now, n = m.utcnow(), 0
    for sr in db.scalars(q).all():
        if not _is_stale(db, sr, now):
            continue
        for sc in db.scalars(select(m.SimCase).where(m.SimCase.test_run_pk == sr.test_run_pk,
                                                     m.SimCase.status == "running")).all():
            sc.status, sc.error, sc.finished_at = "error", STALE_REASON, now
        _block_rest(db, sr.test_run_pk, STALE_REASON)
        _finish(db, sr.test_run_pk, "failed", STALE_REASON)
        n += 1
    return n


def run_status(db: DbSession, run_pk: str) -> Dict[str, Any]:
    """The live-status document the run page polls; a stale run is failed first."""
    reap_stale(db, run_pk)
    sr, tr = db.get(m.SimRun, run_pk), db.get(m.TestRun, run_pk)
    cases = db.execute(select(m.SimCase.test_case_pk, m.SimCase.status, m.SimCase.seconds)
                       .where(m.SimCase.test_run_pk == run_pk).order_by(m.SimCase.seq)).all()
    return {"status": sr.status, "n_cases": len(cases),
            "finished": sum(1 for c in cases if c[1] in CASE_FINISHED),
            "passed": tr.n_pass_all, "pass_rate": tr.pass_rate,
            "seconds": round(sr.seconds or 0.0, 3),
            "cases": [{"id": c[0], "status": c[1], "seconds": c[2]} for c in cases]}


# ------------------------------------------------------------------- executors

class RunExecutor:
    """Schedules :func:`execute_run` for a queued run; ``submit`` returns promptly
    for a web request. A Cloud Run job executor would start a job execution here;
    the job then calls :func:`drain` over the same tables."""

    def submit(self, state, run_pk: str) -> None:  # pragma: no cover - interface
        raise NotImplementedError


class InlineExecutor(RunExecutor):
    """Runs the whole run before ``submit`` returns (tests and worker processes)."""

    def submit(self, state, run_pk: str) -> None:
        execute_run(state, run_pk)


class ThreadExecutor(RunExecutor):
    """The self-hosted default: one daemon thread per submitted run."""

    def __init__(self):
        self.threads: List[threading.Thread] = []

    def submit(self, state, run_pk: str) -> None:
        self.threads = [t for t in self.threads if t.is_alive()]
        t = threading.Thread(target=execute_run, args=(state, run_pk), daemon=True,
                             name=f"hotato-run-{run_pk[:8]}")
        self.threads.append(t)
        t.start()


def drain(state, limit: Optional[int] = None) -> int:
    """Execute queued console runs, oldest first, until none is left (or
    ``limit`` runs). The entry point of a worker or Cloud Run job. Returns how
    many runs this call executed."""
    with state.sessions() as db:
        reap_stale(db)
    done = 0
    while limit is None or done < limit:
        with state.sessions() as db:
            pk = db.scalar(select(m.SimRun.test_run_pk).where(m.SimRun.status == "queued")
                           .order_by(m.SimRun.created_at).limit(1))
        if pk is None:
            break
        if execute_run(state, pk) is not None:
            done += 1
    return done
