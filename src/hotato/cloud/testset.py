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

import hashlib
import io
import math
import os
import re
import shlex
import wave
import zipfile
from typing import Any, Callable, Dict, List, Optional, Sequence

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session as DbSession

from . import db as m
from . import simrun, storage, turns
from .security import new_id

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


class TestSetError(ValueError):
    """Why a moment cannot join the test set, in words."""
    __test__ = False


def _slug(text: str, limit: int = 48) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return s[:limit].strip("-") or "call"


def contract_id(source_kind: str, label: str, onset_s: float) -> str:
    return f"{source_kind}-{_slug(label)}-{int(round(onset_s * 1000))}ms"


def items(db: DbSession, project_id: str) -> List[m.TestSetItem]:
    return list(db.scalars(select(m.TestSetItem).where(m.TestSetItem.project_id == project_id)
                           .order_by(m.TestSetItem.created_at, m.TestSetItem.id)))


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
    path = os.path.realpath(os.path.join(root, item.bundle_path))
    if os.path.commonpath([root, path]) != root or path == root:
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
    the first critical one, else the first one (turns.pin_target)."""
    norm = [dict(i, type=str(i.get("type") or "").replace("_", "-")) for i in incidents or []]
    if at_s is not None and not math.isfinite(at_s):
        return None
    target = turns.pin_target(norm, at_s)
    if target is None or (at_s is not None and abs(float(target.get("at_s") or 0) - at_s) >= 0.02):
        return None
    return target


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
    if kind not in turns.PINNABLE:
        raise TestSetError("A contract pins a barge-in or a talk-over.")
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
    path = os.path.realpath(os.path.join(root, item.bundle_path))
    rel = item.bundle_path
    db.delete(item)
    db.commit()
    if os.path.commonpath([root, path]) == root and path != root and os.path.isdir(path):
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


def _case_for(db: DbSession, settings, item: m.TestSetItem, run_pk: str) -> m.TestCaseRow:
    from .. import contract as _contract

    path = bundle_dir(settings, item)
    error, res = None, None
    if path is None:
        error = "the contract bundle is missing from the server's artifact store"
    else:
        try:
            res = _contract.verify_contracts(path)["results"][0]
        except UNREADABLE as exc:
            error = f"the contract could not be verified: {exc}"[:500]
    ok = bool(res and res.get("passed") and res.get("authenticity") != "tampered")
    criterion = f"Contract {item.contract_id}: expect {item.expect}"
    verdicts = [] if res is None else [{
        "criterion": criterion, "verdict": "pass" if ok else "fail", "confidence": 1.0,
        "evidence": "", "explanation": _explain(res, item.expect)}]
    who = "case" if item.source_kind == "case" else "call"
    return m.TestCaseRow(
        project_id=item.project_id, test_run_pk=run_pk, case_id=item.contract_id,
        name=item.name, persona=f"Pinned from {who} {item.source_label}"
        + (f" (agent {item.agent_id})" if item.agent_id else ""),
        goal=f"expect {item.expect}: {EXPECT_TEXT[item.expect]}", repeats=1, passed=int(ok),
        pass_rate=float(ok), pass_all=ok,
        criteria=[{"name": criterion, "pass_rate": float(ok)}] if res is not None else [],
        runs=[{"run_index": 0, "transcript": [], "tool_calls": [], "verdicts": verdicts,
               "error": error}])


def run(settings, db: DbSession, project: m.Project,
        progress: Optional[Callable[[int, int], None]] = None) -> Optional[m.TestRun]:
    """Re-measure every contract of the set; one TestRun, one case per
    contract. None when the set is empty. ``progress(done, total)`` is called
    after each contract, before anything of the run is added to the session
    (so it may commit the session). The caller commits."""
    rows = items(db, project.id)
    if not rows:
        return None
    now = m.utcnow()
    run_pk = new_id()
    cases = []
    for it in rows:
        cases.append(_case_for(db, settings, it, run_pk))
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
        path = os.path.realpath(os.path.join(root, project_id, pk))
        if os.path.commonpath([root, path]) == root and path != root and os.path.isdir(path):
            shutil.rmtree(path, ignore_errors=True)
        storage.remove_dir(settings, os.path.join(project_id, pk))
    return len(old)


def latest_runs(db: DbSession, project_id: str, limit: int = 10) -> List[m.TestRun]:
    return list(db.scalars(select(m.TestRun).where(m.TestRun.project_id == project_id,
                                                   m.TestRun.agent_stack == RUN_STACK)
                           .order_by(m.TestRun.started_at.desc()).limit(limit)))


def bundle_zip(settings, item: m.TestSetItem) -> Optional[bytes]:
    """The contract bundle as a zip whose one top-level folder is
    ``<id>.hotato``, ready to unpack under tests/hotato/contracts/."""
    path = bundle_dir(settings, item)
    if path is None:
        return None
    buf = io.BytesIO()
    top = os.path.basename(path)
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for dirpath, dirnames, filenames in os.walk(path):
            dirnames.sort()
            for name in sorted(filenames):
                full = os.path.join(dirpath, name)
                if os.path.islink(full) or not os.path.isfile(full):
                    continue
                arc = os.path.join(top, os.path.relpath(full, path))
                info = zipfile.ZipInfo(arc, date_time=(1980, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_DEFLATED
                # open-ok: a regular file (islink/isfile checked) the server wrote under its artifact root
                with open(full, "rb") as fh:
                    zf.writestr(info, fh.read())
    return buf.getvalue()
