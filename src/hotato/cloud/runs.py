"""Run test pages: the form that queues a console test run, its live-status JSON
and the recordings of its calls. Included before ``web.router`` so
``/tests/new`` is matched ahead of ``/tests/{run_pk}``."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from sqlalchemy import select
from sqlalchemy.orm import Session as DbSession

from . import db as m
from . import simrun, usage
from .deps import (
    ProjectCtx,
    csrf_guard,
    get_db,
    member_ctx,
    project_ctx,
    redirect,
    render,
    require_user,
    user_projects,
)

router = APIRouter()


def _saved(db: DbSession, ctx: ProjectCtx) -> set:
    return set(db.scalars(select(m.Connection.provider).where(
        m.Connection.project_id == ctx.project.id)))


def _form_page(request: Request, ctx: ProjectCtx, user, db: DbSession, *, error=None,
               values=None, status: int = 200):
    st = request.app.state.settings
    left = usage.sim_seconds_left(st, db, ctx.org.id)
    return render(
        request, "run_new.html", status, user=user, ctx=ctx, project=ctx.project, org=ctx.org,
        section="tests", projects=user_projects(db, user), error=error,
        v=values or {"target_kind": "", "count": "1",
                     "max_duration_s": str(simrun.DEFAULT_DURATION_S),
                     "personas": [], "probes": []},
        kinds=simrun.TARGET_KINDS, needs=simrun.TARGET_CONNECTION, saved=_saved(db, ctx),
        personas=simrun.personas(), probe_groups=simrun.probes_by_category(),
        labels=simrun.CATEGORY_LABELS, max_count=simrun.MAX_COUNT, max_cases=simrun.MAX_CASES,
        min_dur=simrun.MIN_DURATION_S, max_dur=simrun.MAX_DURATION_S,
        minutes_left=None if left is None else round(left / 60.0, 1))


@router.get("/p/{pid}/tests/new")
def run_form(request: Request, ctx: ProjectCtx = Depends(member_ctx),
             user=Depends(require_user), db: DbSession = Depends(get_db)):
    return _form_page(request, ctx, user, db)


@router.post("/p/{pid}/tests/new", dependencies=[Depends(csrf_guard)])
async def run_submit(request: Request, ctx: ProjectCtx = Depends(member_ctx),
                     user=Depends(require_user), db: DbSession = Depends(get_db)):
    form = await request.form()
    st = request.app.state.settings
    values = {k: str(form.get(k) or "") for k in
              ("target_kind", "agent_id", "to_number", "from_number", "ws_url", "count",
               "max_duration_s")}
    values["personas"], values["probes"] = form.getlist("personas"), form.getlist("probes")
    try:
        spec = simrun.parse_form(form, form.getlist, saved=_saved(db, ctx),
                                 private_ok=st.private_targets)
    except simrun.FormError as exc:
        return _form_page(request, ctx, user, db, error=str(exc), values=values, status=400)
    # A Free org with no simulation minutes left gets the 402 page before anything queues.
    usage.enforce(request, db, ctx.org.id, "sim_minutes", 1 / 60)
    tr = simrun.create_run(db, ctx.project, user, spec)
    db.commit()
    request.app.state.executor.submit(request.app.state, tr.id)
    return redirect(f"/p/{ctx.project.id}/tests/{tr.id}")


def _sim_run(db: DbSession, ctx: ProjectCtx, run_pk: str) -> m.SimRun:
    sr = db.scalar(select(m.SimRun).where(m.SimRun.test_run_pk == run_pk,
                                          m.SimRun.project_id == ctx.project.id))
    if sr is None:
        raise HTTPException(404, "not found")
    return sr


@router.get("/p/{pid}/tests/{run_pk}/status.json")
def run_status(run_pk: str, ctx: ProjectCtx = Depends(project_ctx),
               db: DbSession = Depends(get_db)):
    _sim_run(db, ctx, run_pk)
    return JSONResponse(simrun.run_status(db, run_pk), headers={"Cache-Control": "no-store"})


@router.get("/p/{pid}/tests/{run_pk}/cases/{case_pk}/audio")
def case_audio(run_pk: str, case_pk: str, request: Request,
               ctx: ProjectCtx = Depends(project_ctx), db: DbSession = Depends(get_db)):
    _sim_run(db, ctx, run_pk)
    sc = db.scalar(select(m.SimCase).where(m.SimCase.test_case_pk == case_pk,
                                           m.SimCase.test_run_pk == run_pk,
                                           m.SimCase.project_id == ctx.project.id))
    path = simrun.audio_file(request.app.state.settings, sc.audio_path if sc else None)
    if path is None:
        raise HTTPException(404, "no recording for this call")
    return FileResponse(path, media_type="audio/wav", headers={"Cache-Control": "private, no-store"})
