"""Recording upload: the app's second door (the first is a platform connection).

An uploaded recording is scored by the scheduled monitor's own machinery
(``hotato.monitor.Monitor`` over ``monitoring.DbStore``): the same autopsy engine,
the same Call row, plan usage and alert rules as a pulled call. The upload only
replaces the vendor listing and download with the one file the user sent, and runs
on a scratch monitor row so the project's pull cursor never moves."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
from typing import Any, Dict

from sqlalchemy import delete, select
from sqlalchemy.orm import Session as DbSession

from . import db as m
from . import monitoring

STACK = "upload"
MAX_FILES = 10
MAX_BYTES = 100 * 1024 * 1024         # one file
MAX_BODY_BYTES = 250 * 1024 * 1024    # one request
# What the CLI reads: WAV directly, the rest through ffmpeg when it is on PATH.
EXTENSIONS = (".wav", ".mp3", ".m4a", ".mp4", ".ogg", ".opus", ".flac", ".webm", ".aac")
_SAFE = re.compile(r"[^A-Za-z0-9._-]+")


def safe_name(filename: str) -> str:
    base = os.path.basename((filename or "").replace("\\", "/")) or "recording"
    return _SAFE.sub("_", base)[:120]


def extension_ok(filename: str) -> bool:
    return safe_name(filename).lower().endswith(EXTENSIONS)


def call_id_for(data_digest: str, filename: str) -> str:
    """The same recording uploaded twice is one call."""
    stem = os.path.splitext(safe_name(filename))[0][:40]
    return f"up-{data_digest[:12]}-{stem}"


class _UploadMonitor(monitoring.CloudMonitor):
    stacks = (STACK,)


def score_file(state, db: DbSession, project: m.Project, path: str, filename: str, *,
               now=None) -> Dict[str, Any]:
    """Score one recording file. Returns {"call_id", "pk", "status"} where status is
    "scored", "duplicate" or "unreadable" (the file is not a call recording hotato
    can read: nothing is stored). Commits."""
    h = hashlib.sha256()
    # open-ok: the temp copy the upload route just wrote
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    cid = call_id_for(h.hexdigest(), filename)
    existing = db.scalar(select(m.Call).where(m.Call.project_id == project.id,
                                              m.Call.call_id == cid))
    if existing is not None:
        return {"call_id": cid, "pk": existing.id, "status": "duplicate"}
    now = now or m.utcnow()
    db.commit()   # nothing of the caller's is held open while this waits its turn
    with monitoring.project_run_lock(state, project.id):
        return _score(state, db, project, path, filename, cid, now)


def _score(state, db: DbSession, project: m.Project, path: str, filename: str, cid: str,
           now) -> Dict[str, Any]:
    real = db.get(m.ProjectMonitor, project.id, populate_existing=True)
    if real is None:
        real = m.ProjectMonitor(project_id=project.id, schedule="off", state={})
        db.add(real)
        db.commit()
    shared = real.state if isinstance(real.state, dict) else {}
    row = m.ProjectMonitor(project_id=project.id, schedule="off", provider=STACK, cursor=None,
                           destinations_enc=real.destinations_enc,
                           state=json.loads(json.dumps(
                               {k: shared[k] for k in monitoring._SHARED_STATE if k in shared})))
    dest, _refused = monitoring.build_destinations(
        state.settings, monitoring.load_destinations(state.vault, real))
    rules_row = db.get(m.ProjectRules, project.id)
    rules, _skipped = monitoring.core_rules(rules_row.rules if rules_row else [])
    base = state.settings.public_url or ""
    epoch = monitoring._epoch(monitoring._naive_utc(now))
    ext = os.path.splitext(safe_name(filename))[1].lower() or ".wav"

    def fetch(_stack, _cid, _creds, dest_wav, allow_mono=False):
        target = os.path.splitext(dest_wav)[0] + ext
        shutil.copyfile(path, target)
        if ext == ".wav":
            return target
        # a compressed file is decoded once, so the recording the call keeps is
        # the WAV it was scored on (a missing ffmpeg is an unreadable upload)
        from .. import autopsy

        return autopsy._resolve_input(target, os.path.dirname(target))

    item = {"id": cid, "created": epoch, "agent_id": None}
    with tempfile.TemporaryDirectory(prefix="hotato-upload-") as work:
        # with settings, the call keeps its recording, timeline and reply times
        # (evidence.keep), as a pulled call does: playable and pinnable
        store = monitoring.DbStore(db, project, row, work, epoch - 60, now,
                                   settings=state.settings)
        mon = _UploadMonitor(
            STACK, store, rules, dest, creds={}, limit=1, allow_mono=True,
            lister=lambda *a, **k: [dict(item)], fetcher=fetch, clock=lambda: epoch,
            link_for=lambda c: f"{base}/p/{project.id}/calls/{store.pk_for(c)}")
        summary = mon.run_cycle()
    pk = db.scalar(select(m.Call.id).where(m.Call.project_id == project.id,
                                           m.Call.call_id == cid))
    if summary["unscored"] or summary["retry"]:
        # not a readable recording: keep nothing (an unscored upload is no call)
        if pk:
            db.execute(delete(m.Call).where(m.Call.id == pk))
        db.commit()
        return {"call_id": cid, "pk": None, "status": "unreadable"}
    real = db.get(m.ProjectMonitor, project.id) or real
    merged = dict(real.state) if isinstance(real.state, dict) else {}
    new = row.state if isinstance(row.state, dict) else {}
    merged.update({k: new[k] for k in monitoring._SHARED_STATE if k in new})
    real.state = json.loads(json.dumps(merged))
    db.commit()
    return {"call_id": cid, "pk": pk, "status": "scored"}
