"""Sample calls in an owner's own project: copies of the demo workspace's
failing calls, so a self-hosted console's first owner, and every account that
signs up by email link (:func:`seed_new_project`), can pin a failure into the
test set and run it without first connecting a platform.

The demo organisation stays read-only; :func:`copy_failing_calls` writes new
Call rows (and new copies of their recordings under the artifact root) into the
owner's project, each tagged :data:`TAG` and named ``sample-<demo call id>``.
:func:`remove` deletes them and their recordings again. Contracts already
pinned from a sample call stay in the test set: a bundle holds its own copy of
the recording.
"""

from __future__ import annotations

import copy
import datetime as dt
import logging
import os
import shutil
from typing import List, Optional

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session as DbSession

from . import callview, simrun, storage, testset
from . import db as m

log = logging.getLogger(__name__)

TAG = "sample"
PREFIX = "sample-"
DIR = "samples"          # under the artifact root: samples/<project id>/
MAX_CALLS = 3


def _root(artifact_dir: str) -> str:
    return os.path.realpath(artifact_dir)


def _pinnable(c: m.Call, root: str) -> bool:
    tl = c.timeline if isinstance(c.timeline, dict) else None
    if callview.verdict(c) != "fail" or not c.audio_path:
        return False
    path = os.path.realpath(os.path.join(root, c.audio_path))
    if not os.path.isfile(path) or os.path.commonpath([root, path]) != root:
        return False
    return testset.pick_incident(callview.incidents_for(c, tl)) is not None


def failing_demo_calls(db: DbSession, demo_org_id: str, artifact_dir: str,
                       limit: int = MAX_CALLS, settings=None) -> List[m.Call]:
    """The demo org's newest failing calls with a kept recording and a
    barge-in or talk-over to pin, one per distinct recording."""
    root = _root(artifact_dir)
    out, seen = [], set()
    rows = db.scalars(select(m.Call).join(m.Project, m.Project.id == m.Call.project_id)
                      .where(m.Project.org_id == demo_org_id)
                      .order_by(m.Call.ts.desc(), m.Call.id))
    for c in rows:
        if settings is not None and c.audio_path:
            storage.fetch(settings, c.audio_path)   # from the artifact bucket, when one is set
        if c.audio_path in seen or not _pinnable(c, root):
            continue
        seen.add(c.audio_path)
        out.append(c)
        if len(out) >= limit:
            break
    return out


def _sample_dir_rel(project_id: str) -> str:
    return os.path.join(DIR, project_id) + os.sep


def _is_sample(project_id: str):
    """A sample call: named ``sample-...`` with its recording copied under
    ``samples/<project id>/`` (the tag is for filtering and may be removed)."""
    return (m.Call.project_id == project_id) & m.Call.call_id.startswith(PREFIX) & \
        m.Call.audio_path.startswith(_sample_dir_rel(project_id))


def count(db: DbSession, project_id: str) -> int:
    """How many sample calls the project holds."""
    return db.scalar(select(func.count()).select_from(m.Call).where(
        _is_sample(project_id))) or 0


def marker(artifact_dir: str, project_id: str) -> str:
    """Written once the samples were copied into a project, and kept when they
    are removed, so a later start never copies them again."""
    return os.path.join(_root(artifact_dir), DIR, project_id + ".copied")


def copy_once(db: DbSession, demo_org_id: str, project_id: str, artifact_dir: str,
              settings=None) -> int:
    """:func:`copy_failing_calls` unless the project's marker exists; writes the
    marker after a copy that added calls. Returns how many calls were added."""
    path = marker(artifact_dir, project_id)
    if os.path.exists(path):
        return 0
    n = copy_failing_calls(db, demo_org_id, project_id, artifact_dir, settings=settings)
    if n:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("%d\n" % n)
    return n


def seed_new_project(settings, db: DbSession, project_id: str) -> int:
    """Copy the demo's failing calls into a new self-serve project, once (the
    project's marker), so a new account has a call to open, play and pin
    before it connects a platform. Nothing when the install has no demo
    workspace (HOTATO_CLOUD_DEMO_ORG unset or not seeded). Call it after the
    account is committed: it commits, and a failure here is logged and never
    stops the sign-up. Returns how many calls were added."""
    ref = (getattr(settings, "demo_org", "") or "").strip()
    if not ref:
        return 0
    from .demo import resolve_org
    try:
        org = resolve_org(db, ref)
        if org is None:
            return 0
        return copy_once(db, org.id, project_id, settings.artifact_dir, settings=settings)
    except Exception:  # noqa: BLE001 - sample data never fails a sign-up
        db.rollback()
        log.exception("sample calls not copied into project %s", project_id)
        return 0


def copy_failing_calls(db: DbSession, demo_org_id: str, project_id: str, artifact_dir: str,
                       now: Optional[dt.datetime] = None, settings=None) -> int:
    """Copy the demo's failing calls into ``project_id`` (recordings copied,
    rows new, tagged :data:`TAG`). A call already copied is skipped, so a
    second run adds nothing. Commits; returns how many calls were added."""
    if db.get(m.Project, project_id) is None:
        return 0
    now = now or m.utcnow()
    root = _root(artifact_dir)
    dest = os.path.join(root, DIR, project_id)
    added = 0
    for i, src in enumerate(failing_demo_calls(db, demo_org_id, artifact_dir,
                                               settings=settings)):
        call_id = PREFIX + src.call_id
        if db.scalar(select(m.Call.id).where(m.Call.project_id == project_id,
                                             m.Call.call_id == call_id)):
            continue
        os.makedirs(dest, exist_ok=True)
        wav = os.path.join(dest, call_id + ".wav")
        shutil.copyfile(os.path.join(root, src.audio_path), wav)
        if settings is not None:
            storage.publish(settings, wav)   # with an artifact bucket, the copy lives there
        # newest first in the call list, inside its default 7-day window
        ts = now - dt.timedelta(minutes=10 + 7 * i)
        row = m.Call(project_id=project_id, call_id=call_id, stack=src.stack,
                     agent_id=src.agent_id, started_at=ts, ts=ts, scored_at=ts,
                     duration_s=src.duration_s, score=src.score,
                     incidents=copy.deepcopy(src.incidents or []), alerts_fired=[],
                     report_path=None, audio_path=os.path.relpath(wav, root),
                     timeline=copy.deepcopy(src.timeline), n_incidents=src.n_incidents,
                     incident_types=src.incident_types)
        db.add(row)
        db.flush()
        db.add(m.CallTag(project_id=project_id, call_pk=row.id, tag=TAG))
        added += 1
    db.commit()
    return added


def remove(settings, db: DbSession, project_id: str) -> int:
    """Delete the project's sample calls (their comments, tags and transcript
    go with them) and their copied recordings. Commits; returns the count."""
    rows = db.execute(select(m.Call.id, m.Call.audio_path).where(_is_sample(project_id))).all()
    if not rows:
        return 0
    pks = [pk for pk, _ in rows]
    root = simrun.artifact_root(settings)
    folder = os.path.realpath(os.path.join(root, DIR, project_id))
    for model in (m.CallComment, m.CallTag, m.CallTranscript):
        db.execute(delete(model).where(model.call_pk.in_(pks)))
    db.execute(delete(m.ReviewItem).where(m.ReviewItem.project_id == project_id,
                                          m.ReviewItem.source == "call",
                                          m.ReviewItem.ref_pk.in_(pks)))
    db.execute(delete(m.Call).where(m.Call.id.in_(pks)))
    db.commit()
    for _pk, rel in rows:   # only the copies these rows name, inside the folder
        path = os.path.realpath(os.path.join(root, rel))
        if os.path.commonpath([folder, path]) != folder:
            continue
        storage.remove(settings, rel)
        if os.path.isfile(path):
            os.remove(path)
    try:
        os.rmdir(folder)    # only when nothing else is left in it
    except OSError:
        pass
    return len(pks)
