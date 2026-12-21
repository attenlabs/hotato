"""The review queue: calls and simulated cases flagged by a rule (an enabled
evaluator that failed) or by hand, the reviewer's label, and the regression
fixture a label becomes.

A label is the human decision: whether the measured result is right, and
whether the agent should have yielded or held at the flagged moment. hotato
never infers it. A label with an expected behaviour on a call whose recording
is kept becomes a fixture through ``hotato.fixture.create_fixture``, the code
behind ``hotato pin``; its label stays an asserted expectation (no
signed human-review record is minted from a web form).
"""

from __future__ import annotations

import io
import os
import re
import zipfile
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import select
from sqlalchemy.orm import Session as DbSession

from . import db as m
from . import evaluators, simrun, storage, turns

MANUAL = "manual"
EXPECTS = ("yield", "hold")
SOURCES = ("call", "case")
RULE_SCAN_LIMIT = 200
FIXTURE_DIRS = ("scenarios", "audio", "labels")


def reason_label(reason: str, labels: Dict[str, str]) -> str:
    if reason == MANUAL:
        return "Flagged by hand"
    key = reason[5:] if reason.startswith("rule:") else reason
    return f"Rule: {labels.get(key, key)} failed"


def flag(db: DbSession, project_id: str, source: str, ref_pk: str, *, title: str,
         reason: str = MANUAL, run_pk: Optional[str] = None,
         user_id: Optional[str] = None) -> Tuple[m.ReviewItem, bool]:
    """Add a call or case to the queue; an item already there is reopened when
    flagged by hand and otherwise left as it is. Returns (item, created)."""
    item = db.scalar(select(m.ReviewItem).where(
        m.ReviewItem.project_id == project_id, m.ReviewItem.source == source,
        m.ReviewItem.ref_pk == ref_pk))
    if item is not None:
        if reason == MANUAL and item.status == "done":
            item.status, item.reason, item.flagged_by = "open", MANUAL, user_id
            item.flagged_at = m.utcnow()
        return item, False
    item = m.ReviewItem(project_id=project_id, source=source, ref_pk=ref_pk, run_pk=run_pk,
                        title=title[:300], reason=reason[:120], flagged_by=user_id)
    db.add(item)
    db.flush()
    return item, True


def flag_by_rules(db: DbSession, project_id: str, limit: int = RULE_SCAN_LIMIT) -> int:
    """Queue the newest calls and simulated cases that fail an enabled
    evaluator, once each (an item already in the queue, open or done, is not
    added again). Returns how many were added; the caller commits."""
    evals = evaluators.settings(db, project_id)
    seen = set(db.execute(select(m.ReviewItem.source, m.ReviewItem.ref_pk).where(
        m.ReviewItem.project_id == project_id)).all())
    added = 0
    for c in db.scalars(select(m.Call).where(m.Call.project_id == project_id)
                        .order_by(m.Call.ts.desc()).limit(limit)).all():
        bad = evaluators.failing(evaluators.evaluate(evals, "call", evaluators.call_metrics(c)))
        if bad and ("call", c.id) not in seen:
            flag(db, project_id, "call", c.id, title=f"Call {c.call_id}", reason="rule:" + bad[0])
            added += 1
    cases = db.execute(
        select(m.TestCaseRow, m.SimCase)
        .join(m.TestRun, m.TestRun.id == m.TestCaseRow.test_run_pk)
        .outerjoin(m.SimCase, m.SimCase.test_case_pk == m.TestCaseRow.id)
        .where(m.TestCaseRow.project_id == project_id)
        .order_by(m.TestRun.started_at.desc(), m.TestCaseRow.name).limit(limit)).all()
    for case, sc in cases:
        if sc is not None and sc.status in ("queued", "running"):
            continue
        res = evaluators.evaluate(evals, "case", evaluators.case_metrics(sc),
                                  evaluators.case_verdicts(case))
        bad = evaluators.failing(res)
        if bad and ("case", case.id) not in seen:
            flag(db, project_id, "case", case.id, title=case.name, reason="rule:" + bad[0],
                 run_pk=case.test_run_pk)
            added += 1
    return added


def subject(db: DbSession, item: m.ReviewItem):
    """(call, case, sim_case) the item points at; the absent ones are None."""
    if item.source == "call":
        c = db.scalar(select(m.Call).where(m.Call.id == item.ref_pk,
                                           m.Call.project_id == item.project_id))
        return c, None, None
    case = db.scalar(select(m.TestCaseRow).where(m.TestCaseRow.id == item.ref_pk,
                                                 m.TestCaseRow.project_id == item.project_id))
    return None, case, db.get(m.SimCase, item.ref_pk) if case is not None else None


def moment(db: DbSession, settings, item: m.ReviewItem) -> Dict[str, Any]:
    """The recording and the moment a fixture would cut: {"audio", "onset",
    "ref"}; ``audio`` None when no recording is kept."""
    call, case, sc = subject(db, item)
    if call is not None:
        tl = call.timeline if isinstance(call.timeline, dict) else {}
        rel = call.audio_path
        from . import callview, testset
        target = testset.pick_incident(callview.incidents_for(call, tl), tl.get("onset"))
        onset = target.get("at_s") if target else None
    elif sc is not None:
        tl = sc.timeline if isinstance(sc.timeline, dict) else {}
        rel = sc.audio_path
        target = (turns.timeline_pin(tl) if tl.get("pin") else
                  turns.pin_target(tl.get("incidents") or [], tl.get("onset"))
                  if tl.get("onset") is not None else None)
        onset = target.get("at_s") if target else None
    else:
        return {"audio": None, "onset": None, "ref": None}
    return {"audio": simrun.audio_file(settings, rel), "onset": onset,
            "kind": target.get("type") if target else None,
            "ref": target.get("ref") if target else None}


def fixture_dir(settings, project_id: str) -> str:
    return os.path.join(simrun.artifact_root(settings), project_id, "fixtures")


def fixture_id(item: m.ReviewItem) -> str:
    return f"review-{item.source}-{re.sub(r'[^a-z0-9]', '', item.id.lower())[:12]}"


def label(db: DbSession, settings, item: m.ReviewItem, user: m.User, *,
          correct: Optional[bool], expected: Optional[str], note: str,
          make_fixture: bool) -> None:
    """Save the reviewer's label and close the item. With ``make_fixture`` and
    an expected behaviour, write the regression fixture from the kept
    recording; the outcome (or the reason none was written) is kept on the
    item. The caller commits."""
    item.correct, item.expected = correct, expected if expected in EXPECTS else None
    item.note = (note or "").strip()[:4000] or None
    item.reviewed_by, item.reviewed_at, item.status = user.id, m.utcnow(), "done"
    # A new label replaces any fixture an earlier label wrote, so the item
    # never points at a fixture whose expectation differs from its label.
    if item.fixture_id:
        for path, _arc in _files_for(settings, item.project_id, item.fixture_id):
            os.remove(path)
            storage.remove(settings, os.path.relpath(path, simrun.artifact_root(settings)))
    item.fixture_id = item.fixture_detail = None
    if not make_fixture:
        return
    if item.expected is None:
        item.fixture_detail = "Pick yield or hold to write a fixture."
        return
    mo = moment(db, settings, item)
    if mo["audio"] is None:
        item.fixture_detail = ("No recording is kept for this call, so no fixture was "
                               "written. Check the original recording locally.")
        return
    if mo["onset"] is None:
        item.fixture_detail = "The recording has no barge-in or talk-over moment to cut."
        return
    from .. import fixture as _fixture
    fid = fixture_id(item)
    base = fixture_dir(settings, item.project_id)
    if any(os.path.realpath(os.path.join(base, sub)) != os.path.join(base, sub)
           for sub in FIXTURE_DIRS):
        item.fixture_detail = "Invalid fixture directory."
        return
    try:
        from ..contract import _gate_moment
        _gate_moment(mo["kind"], {"stereo": mo["audio"]}, float(mo["onset"]),
                     "stereo", 0, 1, item.expected)
        _fixture.create_fixture(
            stereo=mo["audio"], fixture_id=fid, title=item.title[:200],
            onset_sec=float(mo["onset"]), expect=item.expected,
            out_dir=fixture_dir(settings, item.project_id), force=True,
            reviewer_principal=user.email, rationale=item.note)
    except (ValueError, OSError) as exc:
        # force=True keeps a refused fixture's files for inspection; the console
        # has no use for them, and a later label rewrites them anyway.
        for path, _arc in _files_for(settings, item.project_id, fid, local=True):
            os.remove(path)
        item.fixture_id = None
        item.fixture_detail = (f"No fixture was written: {exc}"
                               .replace(" (--force kept the files on disk for inspection)", "")
                               [:500])
        return
    item.fixture_id = fid
    for path, _arc in _files_for(settings, item.project_id, fid, local=True):
        storage.publish(settings, path)
    item.fixture_detail = (f"Fixture {fid} written (expect {item.expected} at "
                           f"{float(mo['onset']):.2f} s).")


def fixture_files(settings, item: m.ReviewItem) -> List[Tuple[str, str]]:
    """[(absolute path, archive name)] of the item's fixture files."""
    if not item.fixture_id:
        return []
    return _files_for(settings, item.project_id, item.fixture_id)


def _files_for(settings, project_id: str, fid: str,
               local: bool = False) -> List[Tuple[str, str]]:
    """The fixture's files; unless ``local``, those the artifact bucket keeps
    are fetched first (storage.py)."""
    base = fixture_dir(settings, project_id)
    if not local:
        rel = os.path.relpath(base, simrun.artifact_root(settings))
        storage.fetch_dir(settings, rel, lambda name: name.startswith((fid + ".", fid + "-")))
    out = []
    for sub in FIXTURE_DIRS:
        d = os.path.join(base, sub)
        if os.path.realpath(d) != d or not os.path.isdir(d):
            continue
        for name in sorted(os.listdir(d)):
            if name.startswith(fid + ".") or name.startswith(fid + "-"):
                p = os.path.join(d, name)
                if os.path.isfile(p) and not os.path.islink(p):
                    out.append((p, f"{sub}/{name}"))
    return out


def fixture_zip(files: List[Tuple[str, str]]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for path, arc in files:
            z.write(path, arc)
    return buf.getvalue()
