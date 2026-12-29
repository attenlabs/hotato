"""Per-workspace retention and the purge job.

A workspace owner sets, under Security, how many days each kind of data is
kept (``OrgDataPolicy``; empty keeps it):

- calls: the call row with its transcript, comments, tags, traces, review
  items, alert log rows and recording;
- recordings: only the audio file (scores, incidents and transcript stay);
- transcripts: only the transcript;
- test runs: the run with its cases, simulated calls and their recordings.

``purge`` applies every workspace's policy once. Run it daily::

    python -m hotato.cloud.retention            # purge now
    python -m hotato.cloud.retention --dry-run  # count only

It never removes usage rows (what billing counts), pinned test-set contracts
or the audit log, and it deletes a recording file only when it sits inside the
artifact root and no remaining row names it. Each workspace's purge is one
``retention.purge`` entry in its audit log. The same run redacts, once, the
transcripts a workspace stored before it turned redaction on (redact.py).
"""

from __future__ import annotations

import datetime as dt
import os
import sys
from typing import Dict, Iterable, List, Optional

from sqlalchemy import delete, func, select, tuple_, update
from sqlalchemy.orm import Session as DbSession

from . import audit, redact, simrun, storage
from . import db as m

MAX_DAYS = 3650
CHUNK = 500
KINDS = ("calls_days", "recordings_days", "transcripts_days", "runs_days")
LABELS = {"calls_days": "Calls", "recordings_days": "Recordings",
          "transcripts_days": "Transcripts", "runs_days": "Test runs"}
BUSY = ("queued", "running")


class PolicyError(ValueError):
    pass


def parse_days(raw: Optional[str], label: str) -> Optional[int]:
    """A form value: empty keeps the data; else a whole number of days, 1 to MAX_DAYS."""
    raw = (raw or "").strip()
    if not raw:
        return None
    if not raw.isdigit() or not 1 <= int(raw) <= MAX_DAYS:
        raise PolicyError(f"{label}: a whole number of days from 1 to {MAX_DAYS}, "
                          "or empty to keep them")
    return int(raw)


def policy(db: DbSession, org_id: str, create: bool = False) -> Optional[m.OrgDataPolicy]:
    row = db.get(m.OrgDataPolicy, org_id)
    if row is None and create:
        row = m.OrgDataPolicy(org_id=org_id, last_purge_result={})
        db.add(row)
        db.flush()
    return row


def _chunks(ids: List[str]) -> Iterable[List[str]]:
    for i in range(0, len(ids), CHUNK):
        yield ids[i:i + CHUNK]


def _remove_files(settings, rels: Iterable[Optional[str]], db: DbSession) -> int:
    """Delete recordings inside the artifact root (and the artifact bucket,
    storage.py) that no remaining row names."""
    root = simrun.artifact_root(settings)
    n = 0
    for rel in sorted({r for r in rels if r}):
        still = (db.scalar(select(func.count()).select_from(m.Call)
                           .where(m.Call.audio_path == rel)) or 0) + \
                (db.scalar(select(func.count()).select_from(m.SimCase)
                           .where(m.SimCase.audio_path == rel)) or 0)
        if still:
            continue
        path = storage.local_path(root, rel)
        if not path:
            continue
        gone = storage.remove(settings, rel, strict=True)
        try:
            os.remove(path)
            gone = True
        except FileNotFoundError:
            pass
        n += bool(gone)
    return n


def _queue_files(db: DbSession, org_id: str, paths: Iterable[Optional[str]]) -> None:
    # Commit the work with the last reference, before touching storage.
    db.add_all(m.PendingRecordingDelete(org_id=org_id, path=rel)
               for rel in set(paths) if rel)
    db.commit()


def _retry_files(settings, db: DbSession, org_id: str, out: Dict[str, int]) -> None:
    pending = m.PendingRecordingDelete
    rows = db.execute(select(pending.id, pending.path).where(
        pending.org_id == org_id).order_by(pending.id).limit(CHUNK)).all()
    done = []
    for pk, path in rows:
        try:
            n = _remove_files(settings, [path], db)
        except (OSError, storage.StoreError):
            out["files_pending"] = out.get("files_pending", 0) + 1
            continue
        out["files"] = out.get("files", 0) + n
        done.append(pk)
    for part in _chunks(done):
        db.execute(delete(pending).where(pending.id.in_(part)))
    db.commit()


def _reviews(db: DbSession, source: str, part: List[str]) -> List[str]:
    """Queue all three files made by fixture.create_fixture, even if bucket-only."""
    review = m.ReviewItem
    where = (review.source == source, review.ref_pk.in_(part))
    files = []
    for pid, fid in db.execute(select(review.project_id, review.fixture_id).where(*where)):
        if fid and os.path.basename(fid) == fid:
            base = os.path.join(pid, "fixtures")
            files.extend([os.path.join(base, "audio", fid + ".example.wav"),
                          os.path.join(base, "scenarios", fid + ".json"),
                          os.path.join(base, "labels", fid + ".label.json")])
    db.execute(delete(review).where(*where))
    return files


def _webhooks(db: DbSession, part: List[str]) -> None:
    # Webhook retries carry a second copy of the provider transcript.
    keys = select(m.Call.project_id, m.Call.call_id).where(m.Call.id.in_(part))
    db.execute(delete(m.Job).where(m.Job.kind == "webhook", tuple_(
        m.Job.project_id, m.Job.payload["item"]["id"].as_string()).in_(keys))
        .execution_options(synchronize_session=False))


def delete_calls(db: DbSession, org_id: str, rows: list) -> None:
    """Remove calls and commit file cleanup with the rows, also for sample removal."""
    files = [a for _, a in rows]
    for part in _chunks([pk for pk, _ in rows]):
        _webhooks(db, part)
        for model in (m.CallComment, m.CallTag, m.CallTranscript, m.CallTrace, m.CallTraceId,
                      m.AlertEvent, m.PendingEvidence):
            db.execute(delete(model).where(model.call_pk.in_(part)))
        files.extend(_reviews(db, "call", part))
        db.execute(delete(m.Call).where(m.Call.id.in_(part)))
    _queue_files(db, org_id, files)


def _purge_calls(org_id: str, db: DbSession, pids: List[str], cutoff: dt.datetime,
                 dry: bool) -> Dict[str, int]:
    rows = db.execute(select(m.Call.id, m.Call.audio_path).where(
        m.Call.project_id.in_(pids), m.Call.ts < cutoff).order_by(
            m.Call.ts, m.Call.id).limit(CHUNK)).all()
    if dry or not rows:
        return {"calls": len(rows)}
    delete_calls(db, org_id, rows)
    return {"calls": len(rows), "files": 0}


def _purge_recordings(org_id: str, db: DbSession, pids: List[str], cutoff: dt.datetime,
                      dry: bool) -> Dict[str, int]:
    rows = db.execute(select(m.Call.id, m.Call.audio_path).where(
        m.Call.project_id.in_(pids), m.Call.ts < cutoff, m.Call.audio_path.is_not(None))
        .order_by(m.Call.ts, m.Call.id).limit(CHUNK)).all()
    if dry or not rows:
        return {"recordings": len(rows)}
    for part in _chunks([pk for pk, _ in rows]):
        db.execute(update(m.Call).where(m.Call.id.in_(part)).values(audio_path=None))
        db.execute(delete(m.PendingEvidence).where(m.PendingEvidence.call_pk.in_(part)))
    _queue_files(db, org_id, (a for _, a in rows))
    return {"recordings": len(rows), "files": 0}


def _purge_transcripts(db: DbSession, pids: List[str], cutoff: dt.datetime,
                       dry: bool) -> Dict[str, int]:
    pks = list(db.scalars(select(m.CallTranscript.call_pk)
                          .join(m.Call, m.Call.id == m.CallTranscript.call_pk)
                          .where(m.Call.project_id.in_(pids), m.Call.ts < cutoff)
                          .order_by(m.Call.ts, m.Call.id).limit(CHUNK)))
    if not dry:
        for part in _chunks(pks):
            _webhooks(db, part)
            db.execute(delete(m.CallTranscript).where(m.CallTranscript.call_pk.in_(part)))
        db.commit()
    return {"transcripts": len(pks)}


def _purge_runs(org_id: str, db: DbSession, pids: List[str], cutoff: dt.datetime,
                dry: bool) -> Dict[str, int]:
    busy = select(m.SimRun.test_run_pk).where(m.SimRun.status.in_(BUSY))
    run_pks = list(db.scalars(select(m.TestRun.id).where(
        m.TestRun.project_id.in_(pids), m.TestRun.received_at < cutoff,
        m.TestRun.id.not_in(busy)).order_by(m.TestRun.received_at, m.TestRun.id).limit(CHUNK)))
    if dry or not run_pks:
        return {"runs": len(run_pks)}
    files: List[Optional[str]] = []
    for part in _chunks(run_pks):
        files += list(db.scalars(select(m.SimCase.audio_path)
                                 .where(m.SimCase.test_run_pk.in_(part))))
        case_pks = list(db.scalars(select(m.TestCaseRow.id)
                                   .where(m.TestCaseRow.test_run_pk.in_(part))))
        for cpart in _chunks(case_pks):
            files.extend(_reviews(db, "case", cpart))
        db.execute(delete(m.Job).where(m.Job.project_id.in_(pids),
                                      m.Job.result["run_pk"].as_string().in_(part))
                   .execution_options(synchronize_session=False))
        db.execute(delete(m.SimCase).where(m.SimCase.test_run_pk.in_(part)))
        db.execute(delete(m.SimRun).where(m.SimRun.test_run_pk.in_(part)))
        db.execute(delete(m.TestCaseRow).where(m.TestCaseRow.test_run_pk.in_(part)))
        db.execute(delete(m.TestRun).where(m.TestRun.id.in_(part)))
    _queue_files(db, org_id, files)
    return {"runs": len(run_pks), "files": 0}


def backfill_redaction(db: DbSession, pol: m.OrgDataPolicy, pids: List[str],
                       dry: bool = False) -> int:
    """Redact, once, the transcripts the workspace stored before redaction was on."""
    if not (pol.redact_transcripts and pol.redact_since) or pol.redact_backfilled_at:
        return 0
    n = 0
    rows = list(db.scalars(select(m.CallTranscript).where(
        m.CallTranscript.project_id.in_(pids),
        m.CallTranscript.updated_at < pol.redact_since)))
    cases = list(db.scalars(select(m.TestCaseRow)
                            .join(m.TestRun, m.TestRun.id == m.TestCaseRow.test_run_pk)
                            .where(m.TestCaseRow.project_id.in_(pids),
                                   m.TestRun.received_at < pol.redact_since)))
    if dry:
        return len(rows) + len(cases)
    for row in rows:
        redact.redact_transcript_row(row)
        n += 1
    for case in cases:
        case.runs = redact.redact_runs(case.runs)
        n += 1
    pol.redact_backfilled_at = m.utcnow()
    db.commit()
    return n


def purge_org(settings, db: DbSession, org_id: str, *, now: Optional[dt.datetime] = None,
              dry: bool = False) -> Dict[str, int]:
    """Apply one workspace's policy; returns what it removed (or would remove)."""
    pol = policy(db, org_id)
    if pol is None:
        orphaned: Dict[str, int] = {}
        if not dry:
            _retry_files(settings, db, org_id, orphaned)
        return orphaned
    now = now or m.utcnow()
    pids = list(db.scalars(select(m.Project.id).where(m.Project.org_id == org_id)))
    out: Dict[str, int] = {}
    if pids:
        steps = (("calls_days", lambda c: _purge_calls(org_id, db, pids, c, dry)),
                 ("recordings_days", lambda c: _purge_recordings(org_id, db, pids, c, dry)),
                 ("transcripts_days", lambda c: _purge_transcripts(db, pids, c, dry)),
                 ("runs_days", lambda c: _purge_runs(org_id, db, pids, c, dry)))
        for key, step in steps:
            days = getattr(pol, key)
            if days:
                for k, v in step(now - dt.timedelta(days=days)).items():
                    out[k] = out.get(k, 0) + v
        red = backfill_redaction(db, pol, pids, dry)
        if red:
            out["redacted"] = red
    if dry:
        db.rollback()
        return out
    _retry_files(settings, db, org_id, out)
    pol = policy(db, org_id)
    pol.last_purge_at, pol.last_purge_result = now, dict(out)
    db.commit()
    if any(out.values()):
        audit.append(db, org_id, "retention.purge", actor_kind="system",
                     actor_label="retention job", target=dict(out))
    return out


def purge(settings, sessions, *, now: Optional[dt.datetime] = None,
          dry: bool = False) -> Dict[str, Dict[str, int]]:
    """Every workspace that has a policy, one after another."""
    with sessions() as db:
        org_ids = list(db.scalars(select(m.OrgDataPolicy.org_id).union(
            select(m.PendingRecordingDelete.org_id))))
    out = {}
    for oid in org_ids:
        with sessions() as db:
            out[oid] = purge_org(settings, db, oid, now=now, dry=dry)
    return out


def main(argv=None) -> int:
    from .._safe_args import SafeParser
    p = SafeParser(prog="python -m hotato.cloud.retention",
                                description="Apply every workspace's retention policy once.")
    p.add_argument("--dry-run", action="store_true", help="count what would go; change nothing")
    a = p.parse_args(argv)
    from .config import ConfigError
    from .monitoring import monitor_state
    try:
        state = monitor_state()
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    failed = None
    try:
        res = purge(state.settings, state.sessions, dry=a.dry_run)
    except Exception as exc:  # noqa: BLE001 - the deletions below still run
        failed, res = exc, {}
    later = 0
    if not a.dry_run:
        from .access import daily
        try:
            ident = daily(state.settings, state.sessions)
        except Exception as exc:  # noqa: BLE001
            if failed is None:
                raise
            # both failed: log the identity error; the purge's (first) one is
            # raised, with this one as its context in the traceback
            print(f"error: identity daily job failed too: {type(exc).__name__}: {exc}",
                  file=sys.stderr)
            raise failed
        gone = [k for k, v in ident["deleted"].items() if "error" not in v]
        later = len(ident["deleted"]) - len(gone)
        later += sum(v.get("files_pending", 0) for v in ident["deleted"].values())
        print(f"identity: {sum(k.startswith('org:') for k in gone)} workspace(s) and "
              f"{sum(k.startswith('project:') for k in gone)} project(s) deleted, "
              f"{sum(ident['pseudonymised'].values())} audit entries pseudonymised"
              + (f", {later} deletion(s) postponed (artifact store error)" if later else ""))
    if failed is not None:
        raise failed
    touched = {k: v for k, v in res.items() if any(v.values())}
    verb = "would remove" if a.dry_run else "removed"
    print(f"retention: {len(res)} workspace(s) with a policy, {len(touched)} {verb} data")
    for oid, counts in sorted(touched.items()):
        print(f"  {oid}: " + ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))
    later += sum(v.get("files_pending", 0) for v in res.values())
    if later:   # a bucket outage: nonzero so the scheduler shows a failed run
        print(f"error: {later} deletion(s) postponed; the next run retries", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
