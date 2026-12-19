"""Machine API: authenticated by a per-project bearer token, no cookies, so no
CSRF surface. Ingest only reads/writes the token's own project."""

from __future__ import annotations

import json
import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy import delete, select
from sqlalchemy.orm import Session as DbSession

from . import db as m
from . import monitoring, schemas
from .deps import get_db, token_project

router = APIRouter(prefix="/api/v1/projects/{pid}")
IN_CHUNK = 500
log = logging.getLogger("hotato.cloud")


async def read_limited(request: Request) -> bytes:
    limit = request.app.state.settings.max_body_bytes
    declared = request.headers.get("content-length")
    if declared and (len(declared) > 20 or not declared.isdecimal() or int(declared) > limit):
        raise HTTPException(413, f"body larger than {limit} bytes")
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > limit:
            raise HTTPException(413, f"body larger than {limit} bytes")
        raw.extend(chunk)
    return bytes(raw)


async def _json_body(request: Request, raw=None):
    if raw is None:
        raw = await read_limited(request)
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise HTTPException(400, "body is not valid JSON")


def _bad(exc: schemas.SchemaError) -> JSONResponse:
    """422 with a fixed body; the reason goes to the server log, never to the caller."""
    log.warning("rejected an artifact: %s", exc)
    return JSONResponse({"ok": False, "error": "invalid_artifact",
                         "detail": "The artifact was rejected; the reason is in the server log."},
                        status_code=422)


@router.post("/testruns", status_code=201)
async def ingest_testrun(pid: str, request: Request, db: DbSession = Depends(get_db)):
    project = token_project(request, pid, db)  # auth before reading the body
    body = await _json_body(request)
    try:
        run = schemas.validate_testrun(body)
    except schemas.SchemaError as exc:
        return _bad(exc)
    from . import testset
    if run["agent"]["stack"] == testset.RUN_STACK or run["run_id"].startswith("test-set-"):
        # the app's own test-set runner writes these through an internal path only; a pushed
        # run could otherwise stand in for a moment's first result
        return _bad(schemas.SchemaError(
            f"run_id/agent.stack: \"{testset.RUN_STACK}\" runs and test-set- ids are the "
            "app's own; use another stack name or run id"))
    from .bounds import check_repeats
    check_repeats(request.app.state.settings, ((c["repeats"], c["passed"], len(c["runs"]))
                                              for c in run["cases"]))
    old = db.scalar(select(m.TestRun).where(
        m.TestRun.project_id == project.id, m.TestRun.run_id == run["run_id"]))
    if old is not None:
        db.execute(delete(m.TestCaseRow).where(m.TestCaseRow.test_run_pk == old.id))
        db.delete(old)
        db.flush()
    tr = m.TestRun(
        project_id=project.id, run_id=run["run_id"], started_at=run["started_at"],
        finished_at=run["finished_at"], agent_stack=run["agent"]["stack"],
        agent_id=run["agent"]["id"], judge_provider=run["judge"]["provider"],
        judge_model=run["judge"]["model"], n_cases=run["summary"]["cases"],
        pass_rate=run["summary"]["pass_rate"], n_pass_all=run["summary"]["pass_all"])
    db.add(tr)
    db.flush()
    for c in run["cases"]:
        db.add(m.TestCaseRow(
            project_id=project.id, test_run_pk=tr.id, case_id=c["case_id"], name=c["name"],
            persona=c["persona"], goal=c["goal"], repeats=c["repeats"], passed=c["passed"],
            pass_rate=c["pass_rate"], pass_all=c["pass_all"], criteria=c["criteria"],
            runs=c["runs"]))
    db.commit()
    return {"ok": True, "id": tr.id, "run_id": tr.run_id, "replaced": old is not None,
            "cases": len(run["cases"])}


@router.post("/events", status_code=201)
async def ingest_events(pid: str, request: Request, db: DbSession = Depends(get_db)):
    project = token_project(request, pid, db)
    body = await _json_body(request)
    try:
        events = schemas.validate_events(body)
    except schemas.SchemaError as exc:
        return _bad(exc)
    ids = sorted({ev["call_id"] for ev in events})
    known = set()
    for i in range(0, len(ids), IN_CHUNK):  # bounded IN lists for older SQLite builds
        known.update(db.scalars(select(m.CallUsage.call_id).where(
            m.CallUsage.project_id == project.id,
            m.CallUsage.call_id.in_(ids[i:i + IN_CHUNK]))))
    created = updated = 0
    for ev in events:  # all validated above: a bad event never leaves a partial write
        if monitoring.upsert_call(db, project, ev):
            created += 1
        else:
            updated += 1
    db.commit()
    return {"ok": True, "created": created, "updated": updated}


@router.get("/rules")
def get_rules(pid: str, request: Request, db: DbSession = Depends(get_db)):
    project = token_project(request, pid, db, "read")
    row = db.get(m.ProjectRules, project.id)
    return JSONResponse(row.rules if row else [], headers={"Cache-Control": "no-store"})


# ------------------------------------------------------- call transcripts

@router.put("/calls/{call_id}/transcript")
async def put_transcript(pid: str, call_id: str, request: Request,
                         db: DbSession = Depends(get_db)):
    """Attach the provider transcript of a call already sent as an event:
    {"transcript": [{"role": "caller"|"agent", "text", "t", "end"?}], "source"?}.
    The call page shows it beside the recording; the call list searches it.
    A second PUT replaces it."""
    from . import comments
    project = token_project(request, pid, db)
    body = await _json_body(request)
    call = db.scalar(select(m.Call).where(m.Call.project_id == project.id,
                                          m.Call.call_id == call_id))
    if call is None:
        raise HTTPException(404, "no call with that id; send its event first")
    if not isinstance(body, dict):
        return _bad(schemas.SchemaError("body: an object with a transcript list"))
    try:
        row = comments.store_transcript(db, call, body.get("transcript"),
                                        str(body.get("source") or "provider"))
    except comments.ReviewError as exc:
        return _bad(schemas.SchemaError(str(exc)))
    db.commit()
    return {"ok": True, "call_id": call.call_id, "lines": len(row.lines)}


# ------------------------------------------------- CI: the GitHub Action and the test set

@router.get("/testset")
def get_testset(pid: str, request: Request, db: DbSession = Depends(get_db)):
    """The project's pinned contracts, each in its set (expected-pass or
    known-failing), and the gates the Action fails the build on."""
    from . import testset
    project = token_project(request, pid, db, "read")
    return JSONResponse(testset.manifest(db, request.app.state.settings, project),
                        headers={"Cache-Control": "no-store"})


@router.get("/testset/bundle.zip")
def get_testset_bundle(pid: str, request: Request, db: DbSession = Depends(get_db)):
    """Every pinned bundle in one zip: ``contracts/`` (expected to pass),
    ``contracts-known-failing/``, and ``manifest.json``."""
    from . import export, testset
    project = token_project(request, pid, db, "read")
    return export.archive("testset.zip", lambda zf: testset.write_ci(
        zf, db, request.app.state.settings, project))


@router.post("/testset/runs", status_code=201)
async def post_testset_run(pid: str, request: Request, db: DbSession = Depends(get_db)):
    """The Action reports its run: per-contract outcomes and gates. The run shows
    under Tests like any other. Re-sending a run id replaces it. A run never counts
    against the plan's simulation minutes: nothing is simulated."""
    from . import testset
    project = token_project(request, pid, db)  # auth before reading the body
    body = await _json_body(request)
    try:
        tr = testset.record_ci_run(db, project, body)
    except testset.TestSetError as exc:
        return _bad(schemas.SchemaError(str(exc)))
    testset.prune_ci_runs(db, project.id)
    db.commit()
    return {"ok": True, "id": tr.id, "run_id": tr.run_id, "cases": tr.n_cases,
            "passed": tr.n_pass_all, "url": f"/p/{project.id}/tests/{tr.id}"}
