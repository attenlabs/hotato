"""Bulk export of a workspace: every project's calls, test results, contracts
and review labels, as one zip of JSON Lines (default) or CSV files.

Layout of the zip::

    manifest.json                         workspace, time, format, counts
    <project-slug>-<project id>/
        calls.jsonl|csv                   one call a row: scores, incidents,
                                          transcript, tags, comments
        test_runs.jsonl|csv               one test run a row
        test_cases.jsonl|csv              one case a row (criteria, runs)
        contracts.jsonl|csv               the pinned test set
        contracts/<id>.hotato.zip         each pinned contract bundle
        labels.jsonl|csv                  review queue items and their labels
        recordings/<call pk>.<ext>        only with ``audio=1``

CSV cells that hold a list or an object carry it as JSON text. The zip is built
in a spooled temporary file (memory up to SPOOL_BYTES, then disk) and
streamed, so a large workspace does not sit in memory.
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import json
import os
import re
import tempfile
import zipfile
from typing import Any, Dict, Iterable, Iterator, List, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session as DbSession

from . import db as m
from . import simrun, testset

FORMATS = ("jsonl", "csv")
SPOOL_BYTES = 32 * 1024 * 1024
BATCH = 500
READ_CHUNK = 256 * 1024


def _iso(v: Any) -> Any:
    return v.isoformat() if isinstance(v, (dt.datetime, dt.date)) else v


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")[:40] or "project"


class _Table:
    """One output file, written as rows arrive: JSON Lines, or CSV with the
    columns of the first row (every row of a file has the same keys)."""

    def __init__(self, zf: zipfile.ZipFile, path: str, fmt: str):
        self.fmt, self.n = fmt, 0
        self._fh = zf.open(path + "." + fmt, "w", force_zip64=True)
        self._cols: List[str] = []
        self._text = io.TextIOWrapper(self._fh, encoding="utf-8", newline="")
        self._csv = csv.writer(self._text) if fmt == "csv" else None

    def add(self, row: Dict[str, Any]) -> None:
        row = {k: _iso(v) for k, v in row.items()}
        self.n += 1
        if self._csv is None:
            self._text.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
            return
        if not self._cols:
            self._cols = list(row)
            self._csv.writerow(self._cols)
        self._csv.writerow([_cell(row.get(c)) for c in self._cols])

    def close(self) -> None:
        self._text.flush()
        self._text.detach()
        self._fh.close()


def _cell(v: Any) -> Any:
    if isinstance(v, (list, dict)):
        return json.dumps(v, ensure_ascii=False, sort_keys=True)
    return "" if v is None else v


def _batches(db: DbSession, q, key) -> Iterator[list]:
    last = ""
    while True:
        rows = list(db.scalars(q.where(key > last).order_by(key).limit(BATCH)))
        if not rows:
            return
        yield rows
        last = getattr(rows[-1], key.key)


def _calls(db: DbSession, settings, pid: str, t: _Table, audio: bool) -> List[tuple]:
    """Write the call rows; return (call pk, recording path) to add after."""
    files: List[tuple] = []
    for calls in _batches(db, select(m.Call).where(m.Call.project_id == pid), m.Call.id):
        pks = [c.id for c in calls]
        trs = {r.call_pk: r.lines for r in db.scalars(
            select(m.CallTranscript).where(m.CallTranscript.call_pk.in_(pks)))}
        tags: Dict[str, List[str]] = {}
        for r in db.scalars(select(m.CallTag).where(m.CallTag.call_pk.in_(pks))
                            .order_by(m.CallTag.tag)):
            tags.setdefault(r.call_pk, []).append(r.tag)
        notes: Dict[str, List[Dict[str, Any]]] = {}
        for r in db.scalars(select(m.CallComment).where(m.CallComment.call_pk.in_(pks))
                            .order_by(m.CallComment.created_at)):
            notes.setdefault(r.call_pk, []).append(
                {"author": r.author_email, "body": r.body, "at_s": r.at_s,
                 "created_at": _iso(r.created_at)})
        for c in calls:
            t.add({"id": c.id, "call_id": c.call_id, "stack": c.stack, "agent_id": c.agent_id,
                   "started_at": c.started_at, "ts": c.ts, "scored_at": c.scored_at,
                   "duration_s": c.duration_s, "score": c.score,
                   "n_incidents": c.n_incidents, "incidents": c.incidents,
                   "alerts_fired": c.alerts_fired, "transcript": trs.get(c.id),
                   "tags": tags.get(c.id, []), "comments": notes.get(c.id, []),
                   "has_recording": bool(c.audio_path)})
            if audio and c.audio_path:
                path = simrun.audio_file(settings, c.audio_path)
                if path:
                    files.append((c.id, path))
    return files


def _runs(db: DbSession, pid: str, t: _Table) -> None:
    for runs in _batches(db, select(m.TestRun).where(m.TestRun.project_id == pid),
                         m.TestRun.id):
        for r in runs:
            t.add({"id": r.id, "run_id": r.run_id, "started_at": r.started_at,
                   "finished_at": r.finished_at, "agent_stack": r.agent_stack,
                   "agent_id": r.agent_id, "judge_provider": r.judge_provider,
                   "judge_model": r.judge_model, "n_cases": r.n_cases,
                   "pass_rate": r.pass_rate, "n_pass_all": r.n_pass_all,
                   "received_at": r.received_at})


def _cases(db: DbSession, pid: str, t: _Table) -> None:
    for cases in _batches(db, select(m.TestCaseRow).where(m.TestCaseRow.project_id == pid),
                          m.TestCaseRow.id):
        for c in cases:
            t.add({"id": c.id, "test_run_id": c.test_run_pk, "case_id": c.case_id,
                   "name": c.name, "persona": c.persona, "goal": c.goal,
                   "repeats": c.repeats, "passed": c.passed, "pass_rate": c.pass_rate,
                   "pass_all": c.pass_all, "criteria": c.criteria, "runs": c.runs})


def _contracts(db: DbSession, settings, pid: str, t: _Table) -> Dict[str, bytes]:
    """Write the contract rows; return the bundles to add after."""
    bundles: Dict[str, bytes] = {}
    for item in db.scalars(select(m.TestSetItem).where(m.TestSetItem.project_id == pid)
                           .order_by(m.TestSetItem.created_at)):
        data = testset.bundle_zip(settings, item)
        if data is not None:
            bundles[item.contract_id] = data
        t.add({"id": item.id, "contract_id": item.contract_id, "name": item.name,
               "source_kind": item.source_kind, "source_id": item.source_pk,
               "source_run_id": item.source_run_pk, "source_label": item.source_label,
               "agent_id": item.agent_id, "incident_type": item.incident_type,
               "onset_s": item.onset_s, "expect": item.expect,
               "created_at": item.created_at, "bundle_included": data is not None})
    return bundles


def _labels(db: DbSession, pid: str, t: _Table) -> None:
    for r in db.scalars(select(m.ReviewItem).where(m.ReviewItem.project_id == pid)
                        .order_by(m.ReviewItem.flagged_at)):
        t.add({"id": r.id, "source": r.source, "ref_id": r.ref_pk, "run_id": r.run_pk,
               "title": r.title, "reason": r.reason, "status": r.status,
               "flagged_at": r.flagged_at, "correct": r.correct, "expected": r.expected,
               "note": r.note, "reviewed_at": r.reviewed_at, "fixture_id": r.fixture_id})


def build(db: DbSession, settings, org: m.Org, *, fmt: str = "jsonl",
          project_ids: Optional[Iterable[str]] = None, audio: bool = False):
    """The export zip as a rewound temporary file, and the counts it holds."""
    if fmt not in FORMATS:
        raise ValueError(f"format: one of {', '.join(FORMATS)}")
    q = select(m.Project).where(m.Project.org_id == org.id, m.Project.delete_after.is_(None),
                                org.delete_after is None).order_by(m.Project.name)
    projects = [p for p in db.scalars(q)
                if project_ids is None or p.id in set(project_ids)]
    out = tempfile.SpooledTemporaryFile(max_size=SPOOL_BYTES)
    counts: Dict[str, Dict[str, int]] = {}
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, allowZip64=True) as zf:
        for p in projects:
            folder = f"{_slug(p.name)}-{p.id}"
            c: Dict[str, int] = {}

            def table(name, fill):
                t = _Table(zf, f"{folder}/{name}", fmt)  # one member open at a time
                try:
                    res = fill(t)
                finally:
                    t.close()
                c[name] = t.n
                return res

            recs = table("calls", lambda t: _calls(db, settings, p.id, t, audio))
            table("test_runs", lambda t: _runs(db, p.id, t))
            table("test_cases", lambda t: _cases(db, p.id, t))
            bundles = table("contracts", lambda t: _contracts(db, settings, p.id, t))
            table("labels", lambda t: _labels(db, p.id, t))
            for cid, data in sorted(bundles.items()):
                zf.writestr(f"{folder}/contracts/{cid}.hotato.zip", data)
            for pk, path in recs:
                ext = os.path.splitext(path)[1] or ".wav"
                zf.write(path, f"{folder}/recordings/{pk}{ext}")
            c["recordings"] = len(recs)
            counts[p.id] = c
        zf.writestr("manifest.json", json.dumps({
            "schema": "hotato.workspace-export.v1", "org_id": org.id, "org_name": org.name,
            "exported_at": _iso(m.utcnow()), "format": fmt,
            "projects": [{"id": p.id, "name": p.name, "folder": f"{_slug(p.name)}-{p.id}",
                          **counts[p.id]} for p in projects]}, indent=2, sort_keys=True))
    out.seek(0)
    return out, counts


def stream(fh) -> Iterator[bytes]:
    try:
        while True:
            chunk = fh.read(READ_CHUNK)
            if not chunk:
                return
            yield chunk
    finally:
        fh.close()
