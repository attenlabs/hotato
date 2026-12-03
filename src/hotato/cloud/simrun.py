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

import datetime as dt
import os
import re
import threading
from typing import Any, Dict, List, Optional

from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session as DbSession

from . import db as m
from . import jobs, storage, usage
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
    parse_target,
    personas,
    probes,
    probes_by_category,
    scenario_checks,
    scenario_doc,
    scenario_snapshot,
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
    artifact root and exists (fetched from the artifact bucket into the local
    root first, when one is configured: storage.py)."""
    if not rel:
        return None
    root = artifact_root(settings)
    path = os.path.realpath(os.path.join(root, rel))  # a symlink cannot lead out
    if not _inside(root, path) or path == root:
        return None
    if not os.path.isfile(path):
        storage.fetch(settings, os.path.relpath(path, root))
        path = os.path.realpath(path)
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
            spec = _scenario_spec(config, sc)
            entry = _case_entry(sc, spec)
            limit = float(config["max_duration_s"])
            job = CaseJob(kind=sc.kind, ref=sc.ref, scenario={}, seed=int(entry.get("seed", 0)),
                          target=target, secret=secret,
                          max_duration_s=limit if left is None else min(limit, left),
                          artifact_dir=os.path.join(artifact_root(st), project.id, run_pk,
                                                    sc.test_case_pk),
                          assert_pack=entry.get("assert_pack"), private_ok=st.private_targets,
                          category=_case_category(spec, entry))
            case_pk = sc.test_case_pk
        try:
            job.scenario = _case_scenario(job, spec, simulate_pack)
            out = runner(job)
            if spec is not None:
                out.verdicts = list(out.verdicts) + scenario_checks(spec, target["kind"], out)
        except Exception as exc:  # noqa: BLE001 - one call's failure is that call's result
            out = CaseOutcome(error=f"{type(exc).__name__}: {exc}"[:500])
        if out.audio_path:
            root, ap = artifact_root(st), os.path.realpath(out.audio_path)
            out.audio_path = os.path.relpath(ap, root) if _inside(root, ap) else None
            if out.audio_path:
                storage.publish(st, ap)   # the bucket keeps it past this instance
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


class QueueExecutor(RunExecutor):
    """Leaves the run queued for a worker (``python -m hotato.cloud worker``):
    for a server that gets no CPU between requests (HOTATO_CLOUD_BACKGROUND=queue)."""

    def submit(self, state, run_pk: str) -> None:
        return None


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
        queue_due_schedules(db, settings=getattr(state, "settings", None))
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


# ------------------------------------------------------------ scenario runs
#
# A run of saved scenarios (db.Scenario) uses the same tables and executor: each
# call is a SimCase of kind "scenario" whose ref is the scenario id, and the
# run's config keeps a snapshot of every scenario it holds.

JUDGE_SCENARIOS = ("hotato-assert", "deterministic scenario checks")
SCENARIO_CADENCES = {"off": "Off", "hourly": "Every hour", "daily": "Every day",
                     "weekly": "Every week"}
CADENCE_SECONDS = {"hourly": 3600, "daily": 24 * 3600, "weekly": 7 * 24 * 3600}


def _scenario_spec(config: Dict[str, Any], sc: m.SimCase) -> Optional[Dict[str, Any]]:
    if sc.kind != "scenario":
        return None
    return (config.get("scenarios") or {}).get(sc.ref)


def _case_entry(sc: m.SimCase, spec: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """The shipped persona or probe a call drives (its seed and assertion pack)."""
    if sc.kind != "scenario":
        return catalogue_entry(sc.kind, sc.ref) or {}
    if not spec or not spec.get("persona_ref"):
        return {}
    kind = "persona" if spec.get("kind") == "scenario" else "probe"
    return catalogue_entry(kind, spec["persona_ref"]) or {}


def _case_category(spec: Optional[Dict[str, Any]], entry: Dict[str, Any]) -> Optional[str]:
    """A scenario call's turn-taking expectation: its shipped persona's category;
    none for a probe or a custom persona. None keeps the catalogue lookup."""
    if spec is None:
        return None
    return entry.get("category", "") if spec.get("kind") == "scenario" else ""


def _case_scenario(job: CaseJob, spec: Optional[Dict[str, Any]], pack) -> Dict[str, Any]:
    """The scenario.v1 document one call drives: a shipped one by name, or a
    custom persona's script built from the scenario's goal lines."""
    if job.kind != "scenario":
        return pack.load_scenario(job.ref)
    if spec is None:
        raise ValueError("this run holds no copy of the scenario")
    if spec.get("persona_ref"):
        return pack.load_scenario(spec["persona_ref"])
    return scenario_doc(spec, job.seed)


def create_scenario_run(db: DbSession, project: m.Project, user_id: str,
                        target: Dict[str, Any], scenarios: List[m.Scenario],
                        max_duration_s: int) -> m.TestRun:
    """Queue a run of saved scenarios: each scenario repeats its own ``repeat``
    times. Raises FormError (nothing queued) for an empty selection, too many
    calls, or a custom scenario with no line for the caller to say. The caller
    commits."""
    if not scenarios:
        raise FormError("Pick at least one scenario.")
    if not MIN_DURATION_S <= int(max_duration_s) <= MAX_DURATION_S:
        raise FormError(f"Max duration is {MIN_DURATION_S} to {MAX_DURATION_S} seconds.")
    snaps = {s.id: scenario_snapshot(s) for s in scenarios}
    for s in scenarios:
        if not s.persona_ref:
            try:
                scenario_doc(snaps[s.id])
            except ValueError as exc:
                raise FormError(f"Scenario {s.name!r}: {exc}.") from None
    n = sum(max(1, min(int(s.repeat or 1), MAX_COUNT)) for s in scenarios)
    if n > MAX_CASES:
        raise FormError(f"That is {n} calls; a run holds at most {MAX_CASES}.")
    now = m.utcnow()
    tr = m.TestRun(
        project_id=project.id, run_id=f"console-{now:%Y%m%dT%H%M%S}-{new_id()[:8]}",
        started_at=now, finished_at=now, agent_stack=target["kind"],
        agent_id=str(target.get("label") or "")[:200], judge_provider=JUDGE_SCENARIOS[0],
        judge_model=JUDGE_SCENARIOS[1], n_cases=n, pass_rate=0.0, n_pass_all=0)
    db.add(tr)
    db.flush()
    db.add(m.SimRun(test_run_pk=tr.id, project_id=project.id, status="queued",
                    target=target, created_by=user_id,
                    config={"personas": [], "probes": [], "count": 1,
                            "max_duration_s": int(max_duration_s), "scenarios": snaps}))
    seq = 0
    for s in scenarios:
        label = "Red-team probe" if s.kind == "redteam" else "Scenario"
        slug = re.sub(r"[^a-z0-9]+", "-", s.name.lower()).strip("-")[:120] or "scenario"
        for i in range(1, max(1, min(int(s.repeat or 1), MAX_COUNT)) + 1):
            case = m.TestCaseRow(
                project_id=project.id, test_run_pk=tr.id, case_id=f"{slug}-{s.id[:6]}#{i}",
                name=f"{s.name} (call {i})"[:300], persona=f"{label}: {s.persona}",
                goal=s.goal, repeats=1, passed=0, pass_rate=0.0, pass_all=False,
                criteria=[], runs=[])
            db.add(case)
            db.flush()
            db.add(m.SimCase(test_case_pk=case.id, test_run_pk=tr.id, project_id=project.id,
                             seq=seq, kind="scenario", ref=s.id, status="queued", metrics={},
                             timeline={}))
            seq += 1
    return tr


def _due_schedules(now):
    return (m.ScenarioSchedule.cadence.in_(tuple(CADENCE_SECONDS)),
            or_(m.ScenarioSchedule.next_run_at.is_(None),
                m.ScenarioSchedule.next_run_at <= now))


def queue_due_schedules(db: DbSession, now=None, settings=None) -> List[str]:
    """Queue one run for every scenario schedule that is due at ``now`` (naive
    UTC). Each schedule is claimed first by moving its next run one interval
    past ``now``, so overlapping workers never queue it twice. A schedule that
    cannot run (its scenarios were deleted, say) records why. With
    ``settings``, a scheduled run counts against the plan exactly as Run now
    does: an organisation with no simulation minutes left skips that interval,
    recorded as a skipped scheduled run (the Tests page lists it) instead of a
    queued run whose calls are all blocked. Returns the queued run ids;
    commits."""
    now = now or m.utcnow()
    queued = []
    for pid in db.scalars(select(m.ScenarioSchedule.project_id).where(*_due_schedules(now))
                          .order_by(m.ScenarioSchedule.project_id)).all():
        row = db.get(m.ScenarioSchedule, pid)
        nxt = now + dt.timedelta(seconds=CADENCE_SECONDS[row.cadence])
        claimed = db.execute(update(m.ScenarioSchedule)
                             .where(m.ScenarioSchedule.project_id == pid, *_due_schedules(now))
                             .values(next_run_at=nxt)
                             .execution_options(synchronize_session=False)).rowcount
        db.commit()
        if claimed != 1:
            continue
        db.refresh(row)
        project = db.get(m.Project, pid)
        ids = list(row.scenario_ids or [])
        rows = db.scalars(select(m.Scenario).where(m.Scenario.project_id == pid,
                                                   m.Scenario.id.in_(ids))).all() if ids else []
        rows = sorted(rows, key=lambda s: ids.index(s.id))
        skip = _schedule_limit(settings, db, project) if settings is not None else None
        if skip:
            row.last_error, row.last_run_at = skip, now
            jobs.record(db, pid, jobs.SCHEDULE, "skipped", error=skip, now=now)
            db.commit()
            continue
        try:
            if not rows:
                raise FormError("the scheduled scenarios were deleted; pick scenarios again")
            tr = create_scenario_run(db, project, row.created_by or "schedule",
                                     dict(row.target or {}), rows, row.max_duration_s)
            row.last_run_pk, row.last_error = tr.id, None
            queued.append(tr.id)
        except FormError as exc:
            db.rollback()
            row = db.get(m.ScenarioSchedule, pid)
            row.last_error = str(exc)[:500]
        row.last_run_at = now
        db.commit()
    return queued


def _schedule_limit(settings, db: DbSession, project: m.Project) -> Optional[str]:
    """Why a scheduled run cannot start under the organisation's plan, or None.
    The same test as Run now (usage.enforce of one simulated second): a
    hard-limit plan with no simulation minutes left skips the interval."""
    left = usage.sim_seconds_left(settings, db, project.org_id)
    if left is None or left >= 1.0:
        return None
    plan = usage.plan_for(settings, db, project.org_id)
    return (f"Skipped at the plan limit: the {plan.name} plan's {plan.limit('sim_minutes')} "
            "simulation minutes this month are used, so this scheduled run did not start. "
            "The schedule runs again at its next interval once the plan renews or is upgraded.")
