"""The project's test set: failures pinned from the console as CI contracts.

"Add to test set" on a call or a test case mints a ``.hotato`` failure
contract on the server from the stored recording, through the same machinery
``hotato pin`` delegates to (:func:`hotato.contract.create_contract` at the
incident's onset), and records it as a :class:`~hotato.cloud.db.TestSetItem`.
Running the test set re-measures every stored contract with
:func:`hotato.contract.verify_contracts` (deterministic, offline) and records
the result as a TestRun with one case per contract, so it shows under Tests
next to the simulation runs. A pinned failure stays failing until the agent is
fixed and the moment is recaptured (docs/RECAPTURE.md).
"""

from __future__ import annotations

import datetime as dt
import hashlib
import io
import math
import os
import re
import shlex
import wave
import zipfile
from typing import Any, Callable, Dict, List, Optional, Sequence

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from sqlalchemy import DateTime, Float, ForeignKey, String, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.orm import Session as DbSession

from .. import incident_actions as _rule
from . import db as m
from . import simrun, storage, turns
from .deps import ProjectCtx, csrf_guard, get_db, project_ctx, redirect, render, require_user
from .security import new_id

# The schedule-and-gates page. Registered by one line in app.py, ``testset.install(app)``,
# next to ``app.include_router(web.router)``; the Test set page links to it only once installed.
router = APIRouter()


def install(app) -> None:
    app.include_router(router)
    app.state.testset_ci = True

EXPECTS = ("yield", "hold")
EXPECT_TEXT = {"yield": turns.EXPECTS["should_yield"], "hold": turns.EXPECTS["should_hold"]}
SCAN_KIND = {"barge-in": "overlap_while_agent_talking", "talk-over": "agent_start_during_caller"}
RUN_STACK = "test set"
JUDGE = ("hotato contract verify", "deterministic re-measure")
DIR = "test-set"
MAX_ITEMS = 500
KEEP_RUNS = 200  # stored test-set runs per project; older ones are pruned
REPO_DIR = "tests/hotato/contracts"
# what a corrupt or unreadable stored recording or bundle raises
UNREADABLE = (ValueError, OSError, EOFError, wave.Error)


# The two sets of the sprint kit (autopilot/billing/fulfil.py): moments the agent handled within
# the limits, and moments that already broke them. A known failure that fails again is not a
# regression; an expected-pass that fails is.
EXPECTED_PASS, KNOWN_FAILING = "expected-pass", "known-failing"
SET_DIRS = {EXPECTED_PASS: "contracts", KNOWN_FAILING: "contracts-known-failing"}
CI_STACK = "CI"            # TestRun.agent_stack of a run the GitHub Action reported
SCHEDULES = {"off": None, "hourly": 3600, "daily": 86400, "weekly": 604800}


class TestSetConfig(m.Base):
    """The project's test-set settings: the schedule the worker runs it on and the gates
    the GitHub Action fails the build on. A new table only, so create_all adds it."""
    __test__ = False
    __tablename__ = "test_set_config"
    project_id: Mapped[str] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True)
    schedule: Mapped[str] = mapped_column(String(10), default="off")
    next_run_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)
    max_reply_p95_s: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    max_talk_over_per_min: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime, default=m.utcnow)


class TestSetKind(m.Base):
    """The set a pinned moment belongs to, written once, when its first result is recorded:
    known-failing (it already broke a limit) or expected-pass. Keyed by the pin instance (the
    test-set item's id), so removing a moment and pinning it again starts afresh, and pruning
    old runs or a pushed run cannot change it. A new table only."""
    __test__ = False
    __tablename__ = "test_set_kinds"
    item_id: Mapped[str] = mapped_column(String(32), primary_key=True)   # the pin instance
    project_id: Mapped[str] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    contract_id: Mapped[str] = mapped_column(String(120))
    kind: Mapped[str] = mapped_column(String(14))
    recorded_at: Mapped[dt.datetime] = mapped_column(DateTime, default=m.utcnow)


class TestSetError(ValueError):
    """Why a moment cannot join the test set, in words."""
    __test__ = False


def _slug(text: str, limit: int = 48) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return s[:limit].strip("-") or "call"


def contract_id(source_kind: str, label: str, onset_s: float) -> str:
    return f"{source_kind}-{_slug(label)}-{int(round(onset_s * 1000))}ms"


def items(db: DbSession, project_id: str) -> List[m.TestSetItem]:
    rows = list(db.scalars(select(m.TestSetItem).where(m.TestSetItem.project_id == project_id)
                           .order_by(m.TestSetItem.created_at, m.TestSetItem.id)))
    first = first_results(db, project_id)
    for it in rows:   # for the pages: which set the moment belongs to, once it has a result
        it.set_kind = _kind(first.get(it.id))
    return rows


def _kind(first_passed: Optional[bool]) -> Optional[str]:
    if first_passed is None:
        return None
    return EXPECTED_PASS if first_passed else KNOWN_FAILING


def _first_measurement(runs) -> Optional[bool]:
    for run in runs or []:
        if run.get("error") or not run.get("verdicts"):
            continue
        v = run["verdicts"][0]
        # Older rows encoded refusals in the explanation, not the error.
        if str(v.get("explanation")).startswith(("not scorable:", "not judged:",
                                                  "the bundle changed after it was pinned")):
            continue
        if v.get("verdict") in ("pass", "fail"):
            return v["verdict"] == "pass"
    return None


def first_results(db: DbSession, project_id: str) -> Dict[str, bool]:
    """pin id (the test-set item's id) -> whether that pin's FIRST recorded result passed:
    expected-pass (True) or known-failing (False). Read from the kind stored on the pin; a pin
    without one falls back to the earliest run the app itself made (stack "test set", a
    ``test-set-`` run id) at or after the pin was made, so the results of an earlier pin of the
    same contract id never count. The fallback is stored by :func:`ensure_kinds`."""
    pins = list(db.execute(select(m.TestSetItem.id, m.TestSetItem.contract_id,
                                  m.TestSetItem.created_at).where(
        m.TestSetItem.project_id == project_id)))
    out: Dict[str, bool] = {
        iid: kind == EXPECTED_PASS for iid, kind in db.execute(
            select(TestSetKind.item_id, TestSetKind.kind).where(
                TestSetKind.project_id == project_id))}
    missing = {cid: (iid, made) for iid, cid, made in pins if iid not in out}
    if missing:
        q = (select(m.TestCaseRow.case_id, m.TestCaseRow.runs, m.TestRun.started_at)
             .join(m.TestRun, m.TestRun.id == m.TestCaseRow.test_run_pk)
             .where(m.TestCaseRow.project_id == project_id, m.TestRun.agent_stack == RUN_STACK,
                    m.TestCaseRow.case_id.in_(list(missing)),
                    m.TestRun.started_at >= min(made for _, made in missing.values()),
                    m.TestRun.run_id.startswith("test-set-"))
             .order_by(m.TestRun.started_at, m.TestRun.id))
        for cid, attempts, started in db.execute(q.execution_options(yield_per=100)):
            iid, made = missing[cid]
            if iid not in out and started >= made:
                ok = _first_measurement(attempts)
                if ok is not None:
                    out[iid] = ok
    return out


def _store_kind(db: DbSession, item: m.TestSetItem, passed: bool) -> None:
    try:
        with db.begin_nested():
            db.add(TestSetKind(item_id=item.id, project_id=item.project_id,
                               contract_id=item.contract_id,
                               kind=EXPECTED_PASS if passed else KNOWN_FAILING))
    except IntegrityError:
        pass   # a concurrent run recorded it first; that one stands


def ensure_kinds(db: DbSession, project_id: str) -> int:
    """Store, once, the kind of every pin that has a fallback result and no stored kind (a
    database from before kinds were stored). The caller commits. Returns how many."""
    n = 0
    stored = {iid for (iid,) in db.execute(select(TestSetKind.item_id).where(
        TestSetKind.project_id == project_id))}
    first = first_results(db, project_id)
    for it in db.scalars(select(m.TestSetItem).where(m.TestSetItem.project_id == project_id)):
        if it.id not in stored and it.id in first:
            _store_kind(db, it, first[it.id])
            n += 1
    return n


def record_kinds(db: DbSession, rows: Sequence[m.TestSetItem], cases: Sequence[m.TestCaseRow],
                 known: Dict[str, bool]) -> None:
    """After a run: store the kind of every pin without one. A pin with an earlier result
    (``known``, from first_results before the run) keeps that result's kind, stored now; a pin
    seen for the first time takes this run's result."""
    by_cid = {c.case_id: c for c in cases}
    stored = {iid for (iid,) in db.execute(select(TestSetKind.item_id).where(
        TestSetKind.item_id.in_([r.id for r in rows])))} if rows else set()
    for it in rows:
        if it.id in stored:
            continue
        c = by_cid.get(it.contract_id)
        passed = known.get(it.id, _first_measurement(c.runs) if c is not None else None)
        if passed is not None:
            _store_kind(db, it, passed)


def _by_id(db: DbSession, project_id: str, cid: str) -> Optional[m.TestSetItem]:
    return db.scalar(select(m.TestSetItem).where(m.TestSetItem.project_id == project_id,
                                                 m.TestSetItem.contract_id == cid))


def get_item(db: DbSession, project_id: str, item_id: str) -> Optional[m.TestSetItem]:
    return db.scalar(select(m.TestSetItem).where(m.TestSetItem.id == item_id,
                                                 m.TestSetItem.project_id == project_id))


def item_for_case(db: DbSession, run: m.TestRun, case: m.TestCaseRow) -> Optional[m.TestSetItem]:
    if run.agent_stack != RUN_STACK:
        return None
    return db.scalar(select(m.TestSetItem).where(m.TestSetItem.project_id == case.project_id,
                                                 m.TestSetItem.contract_id == case.case_id))


def bundle_dir(settings, item: m.TestSetItem) -> Optional[str]:
    """The item's bundle directory, only inside the artifact root."""
    root = simrun.artifact_root(settings)
    path = storage.local_path(root, item.bundle_path)
    if not path:
        return None
    # with an artifact bucket, fetch whatever this instance lacks (a cache eviction can
    # take single files, so a directory that exists may still be incomplete)
    storage.fetch_dir(settings, item.bundle_path)
    if not os.path.isdir(path):
        return None
    return path


def source_href(item: m.TestSetItem) -> str:
    base = f"/p/{item.project_id}"
    if item.source_kind == "case" and item.source_run_pk:
        return f"{base}/tests/{item.source_run_pk}/cases/{item.source_pk}"
    return f"{base}/calls/{item.source_pk}"


def verify_command(item: m.TestSetItem) -> str:
    return f"hotato contract verify {shlex.quote(f'{REPO_DIR}/{item.contract_id}.hotato')}"


def pick_incident(incidents: Sequence[Dict[str, Any]], at_s: Optional[float] = None
                  ) -> Optional[Dict[str, Any]]:
    """The barge-in or talk-over to pin: the one at ``at_s`` when given, else
    the first critical one, else the first one (turns.pin_target). Without
    ``at_s`` only a failing one is picked (a talk-over or a missed
    interruption; ``fault`` as callview.incidents_for labels it): never an
    interruption the agent yielded to, so a call that failed for dead air or
    a slow reply has nothing to pin rather than an unrelated moment that passes."""
    norm = [dict(i, type=str(i.get("type") or "").replace("_", "-")) for i in incidents or []]
    if at_s is not None and not math.isfinite(at_s):
        return None
    if at_s is None:
        norm = [i for i in norm if i.get("fault", True)]
    return turns.pin_target(norm, at_s)


def add(settings, db: DbSession, project: m.Project, user: m.User, *, source_kind: str,
        source_pk: str, label: str, audio_rel: Optional[str], incident: Optional[Dict[str, Any]],
        expect: str = "yield", agent_id: Optional[str] = None,
        source_run_pk: Optional[str] = None) -> tuple:
    """Pin one incident of a stored recording into the project's test set.
    Returns ``(item, created)``; the same moment pinned twice returns the item
    already there. Raises :class:`TestSetError` with the reason when the
    recording is not kept, the incident is not a barge-in or talk-over, or the
    contract machinery refuses the moment. The caller commits."""
    from .. import contract as _contract

    if expect not in EXPECTS:
        raise TestSetError("Pick yield or hold: what the agent should have done.")
    if incident is None:
        raise TestSetError("This call has no barge-in or talk-over to pin; a contract pins "
                           "the moment a caller took the floor.")
    kind = str(incident.get("type") or "").replace("_", "-")
    try:
        _rule.check_action(_rule.normalize(incident), "pin", expect)
        if not turns.is_pinnable(incident):
            _rule.check_action(_rule.normalize(incident, verdict_eligible=False), "pin", expect)
    except _rule.ActionRefused as exc:
        raise TestSetError(exc.message) from exc
    audio = simrun.audio_file(settings, audio_rel)
    if audio is None:
        raise TestSetError("The recording of this call is not kept on the server, so the "
                           "contract cannot be made here. Use the CLI command instead.")
    onset = round(float(incident.get("at_s") or 0.0), 3)
    cid = contract_id(source_kind, label, onset)
    have = _by_id(db, project.id, cid)
    if have is not None and (have.source_kind, have.source_pk) != (source_kind, source_pk):
        # another call or case slugs to the same id: tell them apart by source
        cid = f"{cid}-{hashlib.sha256(source_pk.encode()).hexdigest()[:8]}"
        have = _by_id(db, project.id, cid)
    if have is not None:
        return have, False
    n = len(items(db, project.id))
    if n >= MAX_ITEMS:
        raise TestSetError(f"A test set holds at most {MAX_ITEMS} contracts.")
    out_dir = os.path.join(simrun.artifact_root(settings), project.id, DIR)
    if not storage.local_path(simrun.artifact_root(settings),
                              os.path.join(project.id, DIR, cid + ".hotato")):
        raise TestSetError("Invalid bundle directory.")
    os.makedirs(out_dir, exist_ok=True)
    try:
        result = _contract.create_contract(
            stereo=audio, onset_sec=onset, expect=expect, contract_id=cid, out_dir=out_dir,
            candidate_ref=incident.get("ref"), candidate_kind=SCAN_KIND.get(kind), force=True)
    except UNREADABLE as exc:
        raise TestSetError(f"The contract was refused: {exc}") from exc
    rel = os.path.relpath(os.path.realpath(result["dir"]), simrun.artifact_root(settings))
    storage.publish(settings, rel)
    item = m.TestSetItem(
        project_id=project.id, contract_id=cid,
        name=f"{kind.capitalize()} at {onset:.2f} s, {label}"[:300],
        source_kind=source_kind, source_pk=source_pk, source_run_pk=source_run_pk,
        source_label=label[:200], agent_id=(agent_id or None) and agent_id[:200],
        incident_type=kind, onset_s=onset, expect=expect, bundle_path=rel, created_by=user.id)
    try:
        with db.begin_nested():
            db.add(item)
    except IntegrityError:
        # a concurrent pin of the same moment won; its bundle is the same bytes
        have = _by_id(db, project.id, cid)
        if have is None:
            raise
        return have, False
    return item, True


def remove(settings, db: DbSession, item: m.TestSetItem) -> None:
    """Drop an item from the set and commit; only then is its bundle removed
    from the artifact root, so a failed commit never leaves an item without
    its bundle. Runs already recorded keep their cases."""
    import shutil
    root = simrun.artifact_root(settings)
    path = storage.local_path(root, item.bundle_path)
    rel = item.bundle_path
    pid = item.project_id
    from sqlalchemy import delete as _delete
    db.execute(_delete(TestSetKind).where(TestSetKind.item_id == item.id))
    db.delete(item)
    db.commit()
    from .access import _dir_shared
    if not path or not rel.startswith(pid + os.sep) or _dir_shared(db, [], rel):
        return
    if os.path.isdir(path):
        shutil.rmtree(path, ignore_errors=True)
    storage.remove_dir(settings, rel)


def _explain(res: Dict[str, Any], expect: str) -> str:
    if res.get("authenticity") == "tampered":
        return "the bundle changed after it was pinned: " + str(res.get("authenticity_reason") or "")
    if not res.get("scorable"):
        return "not scorable: " + str(res.get("not_scorable_reason") or "")
    if not res.get("verdict_eligible", True):
        return "not judged: " + str(res.get("verdict_ineligible_reason") or "")
    meas = res.get("measurement") or {}
    over = meas.get("talk_over_sec")
    tail = f", {float(over):.2f} s talk-over" if over is not None else ""
    if meas.get("did_yield"):
        ty = meas.get("seconds_to_yield")
        return (f"yielded in {float(ty):.2f} s" if ty is not None else "yielded") + tail
    return "did not yield" + tail


def _figures(res: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """The measured figures of one verification, for the run comparison; a figure
    the verification could not measure is absent, never 0."""
    meas = (res or {}).get("measurement") or {}
    out: Dict[str, Any] = {}
    if meas.get("talk_over_sec") is not None:
        out["talk_over_s"] = float(meas["talk_over_sec"])
    if meas.get("did_yield") and meas.get("seconds_to_yield") is not None:
        out["yield_s"] = float(meas["seconds_to_yield"])
    return out


def _measured(res) -> bool:
    return bool(res and res.get("scorable") and res.get("verdict_eligible", True)
                and res.get("authenticity") != "tampered" and isinstance(res.get("passed"), bool))


def _case_for(db: DbSession, settings, item: m.TestSetItem, run_pk: str,
              first: Optional[Dict[str, bool]] = None, repeats: int = 1) -> m.TestCaseRow:
    from .. import contract as _contract

    path = bundle_dir(settings, item)
    criterion = f"Contract {item.contract_id}: expect {item.expect}"
    who = "case" if item.source_kind == "case" else "call"
    runs: List[Dict[str, Any]] = []
    oks: List[bool] = []
    baseline = (first or {}).get(item.id)
    for i in range(max(1, int(repeats))):
        error, res = None, None
        if path is None:
            error = "the contract bundle is missing from the server's artifact store"
        else:
            try:
                res = _contract.verify_contracts(path)["results"][0]
            except UNREADABLE as exc:
                error = f"the contract could not be verified: {exc}"[:500]
        if res is not None and not _measured(res):
            error, res = _explain(res, item.expect), None
        ok = bool(res and res["passed"])
        if baseline is None and res is not None:
            baseline = ok
        oks.append(ok)
        verdicts = [] if res is None else [{
            "criterion": criterion, "verdict": "pass" if ok else "fail", "confidence": 1.0,
            "evidence": "", "explanation": _explain(res, item.expect)}]
        kind = _kind(baseline)
        run_i = {"run_index": i, "transcript": [], "tool_calls": [], "verdicts": verdicts,
                 "error": error, "set": kind, "known_failure": res is not None and kind == KNOWN_FAILING and not ok}
        if res is not None:
            run_i["figures"] = _figures(res)
        runs.append(run_i)
    n, passed = len(runs), sum(oks)
    scored = any(r["verdicts"] for r in runs)
    return m.TestCaseRow(
        project_id=item.project_id, test_run_pk=run_pk, case_id=item.contract_id,
        name=item.name, persona=f"Pinned from {who} {item.source_label}"
        + (f" (agent {item.agent_id})" if item.agent_id else ""),
        goal=f"expect {item.expect}: {EXPECT_TEXT[item.expect]}", repeats=n, passed=passed,
        pass_rate=passed / n, pass_all=passed == n,
        criteria=[{"name": criterion, "pass_rate": passed / n}] if scored else [], runs=runs)


def run(settings, db: DbSession, project: m.Project,
        progress: Optional[Callable[[int, int], None]] = None, repeats: int = 1,
        only: Optional[Sequence[str]] = None) -> Optional[m.TestRun]:
    """Re-measure every contract of the set; one TestRun, one case per
    contract. None when the set is empty. ``progress(done, total)`` is called
    after each contract, before anything of the run is added to the session
    (so it may commit the session). The caller commits."""
    rows = items(db, project.id)
    if only is not None:   # one group of the set
        rows = [it for it in rows if it.id in set(only)]
    if not rows:
        return None
    now = m.utcnow()
    run_pk = new_id()
    cases = []
    first = first_results(db, project.id)
    for it in rows:
        cases.append(_case_for(db, settings, it, run_pk, first, repeats))
        if progress is not None:
            progress(len(cases), len(rows))
    tr = m.TestRun(id=run_pk, project_id=project.id,
                   run_id=f"test-set-{now:%Y%m%dT%H%M%S}-{new_id()[:8]}",
                   started_at=now, finished_at=now, agent_stack=RUN_STACK,
                   agent_id=f"{len(rows)} pinned contract{'s' * (len(rows) != 1)}",
                   judge_provider=JUDGE[0], judge_model=JUDGE[1], n_cases=len(rows),
                   pass_rate=0.0, n_pass_all=0)
    db.add(tr)
    db.flush()
    for c in cases:
        db.add(c)
    record_kinds(db, rows, cases, first)
    tr.n_pass_all = sum(1 for c in cases if c.pass_all)
    tr.pass_rate = tr.n_pass_all / len(cases)
    tr.finished_at = m.utcnow()
    db.flush()
    return tr


def prune_runs(settings, db: DbSession, project_id: str, keep: Optional[int] = None) -> int:
    """Keep the newest ``keep`` (default :data:`KEEP_RUNS`) test-set runs of a
    project; delete older ones with their cases, their review-queue items and
    any files under the artifact root (``<project>/<run>``). Commits before
    files are removed. Returns how many runs were deleted."""
    import shutil

    from sqlalchemy import delete

    keep = KEEP_RUNS if keep is None else keep
    # the console's own runs only: a pushed run could carry the same stack label
    old = list(db.scalars(select(m.TestRun.id).where(m.TestRun.project_id == project_id,
                                                     m.TestRun.agent_stack == RUN_STACK,
                                                     m.TestRun.run_id.startswith("test-set-"))
                          .order_by(m.TestRun.started_at.desc(), m.TestRun.id.desc())
                          .offset(max(0, keep))))
    if not old:
        return 0
    for i in range(0, len(old), 200):
        chunk = old[i:i + 200]
        db.execute(delete(m.ReviewItem).where(m.ReviewItem.project_id == project_id,
                                              m.ReviewItem.run_pk.in_(chunk)))
        db.execute(delete(m.TestCaseRow).where(m.TestCaseRow.test_run_pk.in_(chunk)))
        db.execute(delete(m.TestRun).where(m.TestRun.id.in_(chunk)))
    db.commit()
    root = simrun.artifact_root(settings)
    for pk in old:
        path = storage.local_path(root, os.path.join(project_id, pk))
        if path and os.path.isdir(path):
            shutil.rmtree(path, ignore_errors=True)
        storage.remove_dir(settings, os.path.join(project_id, pk))
    return len(old)


def latest_runs(db: DbSession, project_id: str, limit: int = 10) -> List[m.TestRun]:
    return list(db.scalars(select(m.TestRun).where(m.TestRun.project_id == project_id,
                                                   m.TestRun.agent_stack == RUN_STACK)
                           .order_by(m.TestRun.started_at.desc()).limit(limit)))


def bundle_zip(settings, item: m.TestSetItem, *, budget=None) -> Optional[bytes]:
    """The contract bundle as a zip whose one top-level folder is
    ``<id>.hotato``, ready to unpack under tests/hotato/contracts/."""
    path = bundle_dir(settings, item)
    if path is None:
        return None
    from .bounds import Budget
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        write_bundle(zf, path, budget or Budget(settings))
    return buf.getvalue()


def write_bundle(zf, path, budget, prefix=""):
    top = os.path.basename(path)
    for dirpath, dirnames, filenames in os.walk(path):
        dirnames.sort()
        for name in sorted(filenames):
            full = os.path.join(dirpath, name)
            if os.path.islink(full) or not os.path.isfile(full):
                continue
            arc = os.path.join(prefix, top, os.path.relpath(full, path))
            info = zipfile.ZipInfo(arc, date_time=(1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            budget.copy_file(zf, full, info)


# ------------------------------------------------------------------ CI: the GitHub Action

def config(db: DbSession, project_id: str) -> TestSetConfig:
    """The project's settings; a row nobody saved reads as no schedule and no gates."""
    return db.get(TestSetConfig, project_id) or TestSetConfig(
        project_id=project_id, schedule="off", next_run_at=None, max_reply_p95_s=None,
        max_talk_over_per_min=None, updated_at=m.utcnow())


def _limit(raw: Any, label: str, top: float) -> Optional[float]:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return None
    try:
        v = float(raw)
    except (TypeError, ValueError):
        raise TestSetError(f"{label}: a number, or empty for no gate.") from None
    if not math.isfinite(v) or not 0 < v <= top:
        raise TestSetError(f"{label}: a number above 0 and up to {top:g}, or empty for no gate.")
    return v


def save_config(db: DbSession, project_id: str, *, schedule: str, max_reply_p95_s: Any = None,
                max_talk_over_per_min: Any = None) -> TestSetConfig:
    """Store the schedule and the CI gates; raises :class:`TestSetError` in words. The
    caller commits. A new schedule first runs one interval from now."""
    if schedule not in SCHEDULES:
        raise TestSetError("Schedule: off, hourly, daily or weekly.")
    reply = _limit(max_reply_p95_s, "Reply time P95 (seconds)", 60.0)
    over = _limit(max_talk_over_per_min, "Talk-over (seconds per minute)", 60.0)
    row = db.get(TestSetConfig, project_id)
    if row is None:
        row = TestSetConfig(project_id=project_id, schedule="off")
        db.add(row)
    if schedule != row.schedule or (schedule != "off" and row.next_run_at is None):
        row.next_run_at = (m.utcnow() + dt.timedelta(seconds=SCHEDULES[schedule])
                           if SCHEDULES[schedule] else None)
    row.schedule, row.max_reply_p95_s, row.max_talk_over_per_min = schedule, reply, over
    row.updated_at = m.utcnow()
    return row


def measure_pin(settings, item: m.TestSetItem) -> Optional[bool]:
    from .. import contract as _contract
    path = bundle_dir(settings, item)
    try:
        res = _contract.verify_contracts(path)["results"][0] if path else None
    except UNREADABLE:
        res = None
    return res["passed"] if _measured(res) else None


def kind_of(db: DbSession, settings, item: m.TestSetItem,
            first: Dict[str, bool]) -> str:
    """The set a pinned moment belongs to: from its first recorded result, else measured
    now (a moment pinned and never run)."""
    k = _kind(first.get(item.id))
    if k:
        return k
    passed = measure_pin(settings, item)
    if passed is None:
        # Keep the two-set CI protocol. Never excuse an unmeasured failure;
        # require a pass for this fetch only, without committing a baseline.
        return EXPECTED_PASS
    _store_kind(db, item, passed)    # this is the moment's first result; it stands from now on
    return EXPECTED_PASS if passed else KNOWN_FAILING


def manifest(db: DbSession, settings, project: m.Project, *, paths=None) -> Dict[str, Any]:
    """What the Action fetches: the gates and each pinned contract with its set."""
    cfg = config(db, project.id)
    ensure_kinds(db, project.id)
    first = first_results(db, project.id)
    rows = []
    for it in items(db, project.id):
        path = bundle_dir(settings, it)
        if paths is not None:
            paths[it.contract_id] = path
        rows.append({"id": it.contract_id, "name": it.name, "expect": it.expect,
                     "incident": it.incident_type, "onset_s": it.onset_s,
                     "agent_id": it.agent_id, "set": kind_of(db, settings, it, first),
                     "has_bundle": path is not None})
    db.commit()
    return {"project": project.id, "contracts": rows,
            "dirs": dict(SET_DIRS),
            "gates": {"max_reply_p95_s": cfg.max_reply_p95_s,
                      "max_talk_over_per_min": cfg.max_talk_over_per_min},
            "schedule": cfg.schedule}


def ci_zip(db: DbSession, settings, project: m.Project) -> bytes:
    """Every pinned bundle in one zip laid out as the sprint kit does: ``contracts/`` for
    the moments expected to pass, ``contracts-known-failing/`` for the known failures,
    each ``<id>.hotato/``; plus ``manifest.json``."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        write_ci(zf, db, settings, project)
    return buf.getvalue()


def write_ci(zf, db, settings, project):
    import json

    from .bounds import Budget, check_rows
    budget = Budget(settings)
    check_rows(db, select(m.TestSetItem.id).where(m.TestSetItem.project_id == project.id),
               budget.rows, "CI contract export")
    paths = {}
    man = manifest(db, settings, project, paths=paths)
    info = zipfile.ZipInfo("manifest.json", date_time=(1980, 1, 1, 0, 0, 0))
    info.compress_type = zipfile.ZIP_DEFLATED
    data = json.dumps(man, indent=2, sort_keys=True).encode("utf-8")
    budget.charge(size=len(data), rows=len(man["contracts"]))
    zf.writestr(info, data)
    for row in man["contracts"]:
        path = paths[row["id"]]
        if path:
            write_bundle(zf, path, budget, SET_DIRS[row["set"]])


OUTCOMES = ("pass", "fail", "known-failing", "fixed", "error")


def _str(v: Any, limit: int) -> str:
    return str(v if v is not None else "")[:limit]


def record_ci_run(db: DbSession, project: m.Project, body: Any) -> m.TestRun:
    """Store the run the GitHub Action reports as a TestRun (stack "CI"): one case per
    contract with its set and outcome, one case per gate. A re-sent run id replaces the
    earlier one. Raises :class:`TestSetError` for a malformed report. The caller commits."""
    if not isinstance(body, dict):
        raise TestSetError("body: an object")
    run_id = _str(body.get("run_id"), 120).strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/@-]{0,119}", run_id):
        raise TestSetError("run_id: 1 to 120 letters, digits or . _ : / @ -")
    if run_id.startswith("test-set-"):
        raise TestSetError("run_id: test-set- ids belong to the app's own test-set runs")
    results, gates = body.get("results"), body.get("gates") or []
    if not isinstance(results, list) or len(results) > MAX_ITEMS:
        raise TestSetError(f"results: a list of at most {MAX_ITEMS} contracts")
    if not isinstance(gates, list) or len(gates) > 20:
        raise TestSetError("gates: a list of at most 20 gates")
    ref = _str(body.get("ref"), 120)
    sha = _str(body.get("sha"), 40)
    repo = _str(body.get("repo"), 200)
    run_pk = new_id()
    cases: List[m.TestCaseRow] = []
    for r in results:
        if not isinstance(r, dict):
            raise TestSetError("results: every entry is an object")
        outcome = _str(r.get("outcome"), 20)
        if outcome not in OUTCOMES:
            raise TestSetError(f"outcome: one of {', '.join(OUTCOMES)}")
        which = _str(r.get("set"), 20)
        if which not in SET_DIRS:
            raise TestSetError(f"set: {EXPECTED_PASS} or {KNOWN_FAILING}")
        cid = _str(r.get("id"), 120)
        if not cid:
            raise TestSetError("results: every entry names its contract id")
        ok = outcome in ("pass", "known-failing", "fixed")
        words = {"pass": "held", "fail": "broke a limit it was expected to hold",
                 "known-failing": "broke a limit, as it already did when it was pinned",
                 "fixed": "was a known failure and now holds", "error": "could not be verified"}
        detail = _str(r.get("detail"), 300)
        cases.append(m.TestCaseRow(
            project_id=project.id, test_run_pk=run_pk, case_id=cid, name=_str(r.get("name") or cid, 300),
            persona=f"{which} contract", goal=f"expect {_str(r.get('expect') or 'yield', 5)}",
            repeats=1, passed=int(ok), pass_rate=float(ok), pass_all=ok,
            criteria=[{"name": f"Contract {cid}", "pass_rate": float(ok)}],
            runs=[{"run_index": 0, "transcript": [], "tool_calls": [], "set": which,
                   "known_failure": outcome == "known-failing", "ci_outcome": outcome, "error": None,
                   "verdicts": [{"criterion": f"Contract {cid}", "verdict": "pass" if ok else "fail",
                                 "confidence": 1.0, "evidence": "",
                                 "explanation": (f"{outcome}: {words[outcome]}"
                                                 + (f"; {detail}" if detail else ""))}]}]))
    for g in gates:
        if not isinstance(g, dict):
            raise TestSetError("gates: every entry is an object")
        name, ok = _str(g.get("name"), 80), bool(g.get("passed"))
        if not name:
            raise TestSetError("gates: every gate has a name")
        cases.append(m.TestCaseRow(
            project_id=project.id, test_run_pk=run_pk, case_id="gate:" + _slug(name),
            name=f"Gate: {name}", persona="CI gate",
            goal=_str(g.get("limit_text") or "", 200), repeats=1, passed=int(ok),
            pass_rate=float(ok), pass_all=ok,
            criteria=[{"name": f"Gate {name}", "pass_rate": float(ok)}],
            runs=[{"run_index": 0, "transcript": [], "tool_calls": [], "error": None,
                   "verdicts": [{"criterion": f"Gate {name}", "verdict": "pass" if ok else "fail",
                                 "confidence": 1.0, "evidence": "",
                                 "explanation": _str(g.get("detail"), 300)}]}]))
    skipped = body.get("skipped_recordings") or []
    if not isinstance(skipped, list) or len(skipped) > MAX_ITEMS or not all(
            isinstance(x, dict) for x in skipped):
        raise TestSetError("skipped_recordings: a list of {recording, reason}")
    if skipped:
        why = "; ".join(f"{_str(x.get('recording'), 60)}: {_str(x.get('reason'), 120)}"
                        for x in skipped[:20])
        cases.append(m.TestCaseRow(
            project_id=project.id, test_run_pk=run_pk, case_id="measure:skipped",
            name=f"Not measured: {len(skipped)} recording{'s' * (len(skipped) != 1)}",
            persona="CI gate", goal="recordings the gates could not measure", repeats=1,
            passed=1, pass_rate=1.0, pass_all=True, criteria=[],
            runs=[{"run_index": 0, "transcript": [], "tool_calls": [], "error": None,
                   "verdicts": [{"criterion": "Gate measurement", "verdict": "pass",
                                 "confidence": 1.0, "evidence": "", "explanation": why}]}]))
    old = db.scalar(select(m.TestRun).where(m.TestRun.project_id == project.id,
                                            m.TestRun.run_id == run_id))
    if old is not None:
        if old.agent_stack != CI_STACK:
            raise TestSetError("run_id: another run of this project already has that id")
        from sqlalchemy import delete
        db.execute(delete(m.TestCaseRow).where(m.TestCaseRow.test_run_pk == old.id))
        db.delete(old)
        db.flush()
    now = m.utcnow()
    n_ok = sum(1 for c in cases if c.pass_all)
    label = " ".join(x for x in (repo, ref, sha[:8]) if x) or "GitHub Action"
    tr = m.TestRun(id=run_pk, project_id=project.id, run_id=run_id, started_at=now, finished_at=now,
                   agent_stack=CI_STACK, agent_id=label[:200],
                   judge_provider=JUDGE[0], judge_model=JUDGE[1], n_cases=len(cases),
                   pass_rate=(n_ok / len(cases)) if cases else 1.0, n_pass_all=n_ok)
    db.add(tr)
    db.flush()
    for c in cases:
        db.add(c)
    db.flush()
    return tr


def prune_ci_runs(db: DbSession, project_id: str, keep: int = KEEP_RUNS) -> int:
    """Keep the newest ``keep`` CI-reported runs of a project."""
    from sqlalchemy import delete
    old = list(db.scalars(select(m.TestRun.id).where(
        m.TestRun.project_id == project_id, m.TestRun.agent_stack == CI_STACK)
        .order_by(m.TestRun.started_at.desc(), m.TestRun.id.desc()).offset(max(0, keep))))
    for i in range(0, len(old), 200):
        chunk = old[i:i + 200]
        db.execute(delete(m.ReviewItem).where(m.ReviewItem.project_id == project_id,
                                              m.ReviewItem.run_pk.in_(chunk)))
        db.execute(delete(m.TestCaseRow).where(m.TestCaseRow.test_run_pk.in_(chunk)))
        db.execute(delete(m.TestRun).where(m.TestRun.id.in_(chunk)))
    return len(old)


def queue_due(state, now: Optional[dt.datetime] = None) -> int:
    """The worker's test-set phase: queue one test-set run for every project whose
    schedule is due. Each schedule is claimed first by moving its next run one interval
    past ``now`` (an atomic update), so overlapping workers queue it once. Returns how many
    runs were queued. A project with no pinned contract moves on without a run."""
    from sqlalchemy import update

    from . import jobs
    now = now or m.utcnow()
    queued = 0
    with state.sessions() as db:
        due = list(db.scalars(select(TestSetConfig).where(
            TestSetConfig.schedule != "off", TestSetConfig.next_run_at.is_not(None),
            TestSetConfig.next_run_at <= now).limit(200)))
        for row in due:
            step = SCHEDULES.get(row.schedule)
            if not step:
                continue
            claimed = db.execute(update(TestSetConfig).where(
                TestSetConfig.project_id == row.project_id,
                TestSetConfig.next_run_at == row.next_run_at)
                .values(next_run_at=now + dt.timedelta(seconds=step))
                .execution_options(synchronize_session=False)).rowcount
            db.commit()
            if claimed != 1:
                continue
            project = db.get(m.Project, row.project_id)
            if project is None or project.delete_after is not None:
                continue
            if not items(db, project.id):
                continue
            job, created = jobs.start(db, project.id, None, jobs.TESTSET,
                                      {"scheduled": row.schedule})
            if created:
                jobs.submit(state, job.id)
                queued += 1
    return queued


# ------------------------------------------------------------ the schedule and gates page

def _writer(ctx: ProjectCtx = Depends(project_ctx)) -> ProjectCtx:
    if not ctx.can_run:
        raise HTTPException(403, "a viewer can read this project but not change it")
    return ctx


def _settings_page(request: Request, ctx: ProjectCtx, user, db: DbSession, status: int = 200,
                   **extra):
    from .web import _base
    runs = list(db.scalars(select(m.TestRun).where(
        m.TestRun.project_id == ctx.project.id, m.TestRun.agent_stack == CI_STACK)
        .order_by(m.TestRun.started_at.desc()).limit(10)))
    return render(request, "testset_ci.html", status, **_base(
        request, ctx, user, db, "tests", cfg=config(db, ctx.project.id), schedules=list(SCHEDULES),
        ci_runs=runs, n_items=len(items(db, ctx.project.id)), can_write=ctx.can_run,
        app_url=str(request.base_url).rstrip("/"),
        **{"error": None, "saved": request.query_params.get("saved") == "1", **extra}))


@router.get("/p/{pid}/testset/settings")
def settings_page(request: Request, ctx: ProjectCtx = Depends(project_ctx),
                  user=Depends(require_user), db: DbSession = Depends(get_db)):
    return _settings_page(request, ctx, user, db)


@router.post("/p/{pid}/testset/settings", dependencies=[Depends(csrf_guard)])
def settings_save(request: Request, schedule: str = Form("off"), max_reply_p95_s: str = Form(""),
                  max_talk_over_per_min: str = Form(""), ctx: ProjectCtx = Depends(_writer),
                  user=Depends(require_user), db: DbSession = Depends(get_db)):
    try:
        save_config(db, ctx.project.id, schedule=schedule, max_reply_p95_s=max_reply_p95_s,
                    max_talk_over_per_min=max_talk_over_per_min)
    except TestSetError as exc:
        db.rollback()
        return _settings_page(request, ctx, user, db, 400, error=str(exc))
    db.commit()
    return redirect(f"/p/{ctx.project.id}/testset/settings?saved=1")
