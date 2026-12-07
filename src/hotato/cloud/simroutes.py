"""Simulate and test: scenarios (pages, run, schedule, import and export),
the test runs list, a run and its cases, and the test set pages."""

from __future__ import annotations

import datetime as dt
import re
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session as DbSession

from . import db as m
from . import (
    evaluators,
    jobs,
    simcases,
    simrun,
    testset,
    turns,
    usage,
)
from .deps import (
    ProjectCtx,
    base_ctx,
    csrf_guard,
    get_db,
    member_ctx,
    project_ctx,
    redirect,
    render,
    require_user,
    writer_ctx,
)
from .reviewroutes import eval_panel, run_eval_summary

router = APIRouter()


# ---------------------------------------------------------------------- tests

@router.get("/p/{pid}/tests")
def tests(request: Request, page: int = 1, ctx: ProjectCtx = Depends(project_ctx),
          user=Depends(require_user), db: DbSession = Depends(get_db)):
    page = max(1, min(page, 10000))
    q = select(m.TestRun).where(m.TestRun.project_id == ctx.project.id)
    total = db.scalar(select(func.count()).select_from(q.subquery())) or 0
    rows = db.scalars(q.order_by(m.TestRun.started_at.desc()).offset((page - 1) * 50).limit(50)).all()
    sims = {s.test_run_pk: s for s in db.scalars(select(m.SimRun).where(
        m.SimRun.test_run_pk.in_([r.id for r in rows])))} if rows else {}
    return render(request, "tests.html", **base_ctx(
        request, ctx, user, db, "tests", rows=rows, page=page, pages=max(1, -(-total // 50)),
        sims=sims, skipped=jobs.recent(db, ctx.project.id, jobs.SCHEDULE, "skipped")
        if page == 1 else []))


def _run(db, ctx, run_pk) -> m.TestRun:
    r = db.scalar(select(m.TestRun).where(m.TestRun.id == run_pk,
                                          m.TestRun.project_id == ctx.project.id))
    if r is None:
        raise HTTPException(404, "not found")
    return r


@router.get("/p/{pid}/tests/{run_pk}")
def test_run(run_pk: str, request: Request, ctx: ProjectCtx = Depends(project_ctx),
             user=Depends(require_user), db: DbSession = Depends(get_db)):
    r = _run(db, ctx, run_pk)
    cases = db.scalars(select(m.TestCaseRow).where(
        m.TestCaseRow.test_run_pk == r.id, m.TestCaseRow.project_id == ctx.project.id)
        .order_by(m.TestCaseRow.name)).all()
    sim = db.get(m.SimRun, r.id)
    sim_cases = {}
    if sim is not None:
        sim_cases = {s.test_case_pk: s for s in db.scalars(select(m.SimCase).where(
            m.SimCase.test_run_pk == r.id))}
        order = {pk: s.seq for pk, s in sim_cases.items()}
        cases = sorted(cases, key=lambda c: order.get(c.id, 0))
    reasons = {c.id: turns.reason(_verdicts(c)) for c in cases}
    statuses = [s.status for s in sim_cases.values()]
    return render(request, "testrun.html", **base_ctx(
        request, ctx, user, db, "tests", run=r, cases=cases, sim=sim, sim_cases=sim_cases,
        reasons=reasons, n_judged=sum(1 for s in statuses if s in simrun.CASE_JUDGED),
        n_completed=statuses.count("completed"),
        run_evals=run_eval_summary(db, ctx, cases, sim_cases)))


def _verdicts(case: m.TestCaseRow) -> list:
    runs = case.runs if isinstance(case.runs, list) else []
    return [v for r in runs if isinstance(r, dict) for v in (r.get("verdicts") or [])]


@router.get("/p/{pid}/tests/{run_pk}/cases/{case_pk}")
def test_case(run_pk: str, case_pk: str, request: Request, ctx: ProjectCtx = Depends(project_ctx),
              user=Depends(require_user), db: DbSession = Depends(get_db)):
    return _case_page(request, ctx, user, db, run_pk, case_pk)


def _case_row(db, ctx, run_pk, case_pk):
    r = _run(db, ctx, run_pk)
    c = db.scalar(select(m.TestCaseRow).where(
        m.TestCaseRow.id == case_pk, m.TestCaseRow.test_run_pk == r.id,
        m.TestCaseRow.project_id == ctx.project.id))
    if c is None:
        raise HTTPException(404, "not found")
    return r, c


def _case_page(request, ctx, user, db, run_pk, case_pk, status=200, **extra):
    r, c = _case_row(db, ctx, run_pk, case_pk)
    sc = db.get(m.SimCase, c.id)
    has_audio = bool(sc and simrun.audio_file(request.app.state.settings, sc.audio_path))
    tl = sc.timeline if sc is not None and isinstance(sc.timeline, dict) else {}
    pin = tl.get("pin") or {}
    pin_cmd = turns.pin_commands(pin.get("ref"), pin.get("expect")) if has_audio else None
    pinned = testset.item_for_case(db, r, c)
    extra.setdefault("testset_error", None)
    return render(request, "case.html", status, **base_ctx(
        request, ctx, user, db, "tests", run=r, case=c, sim_case=sc, has_audio=has_audio,
        reason=turns.reason(_verdicts(c)), pin_cmd=pin_cmd,
        incidents=tl.get("incidents") or [], summary=turns.recording_summary(tl),
        can_pin=bool(has_audio and pin.get("ref") and ctx.can_run), pinned=pinned,
        pinned_href=testset.source_href(pinned) if pinned else None,
        pinned_cmd=testset.verify_command(pinned) if pinned else None,
        pinned_bundle=bool(pinned and testset.bundle_dir(request.app.state.settings, pinned)),
        panel=eval_panel(db, ctx, "case", c.id, evaluators.for_case(db, ctx.project.id, c, sc)),
        **extra))


def _testset_done(ctx, request, db, added: int, notes: list, user=None):
    """After pins: commit, start a re-measure of the set as a background job
    (a run under Tests) and open the test set, which polls it. A run already
    in flight, or the member's rate limit, adds a note instead; the pins are
    kept either way."""
    db.commit()
    params = {"added": str(added)}
    if added:
        job, created, err = _start_testset(request, db, ctx, user)
        if job is not None:
            params["job"] = job.id
        if err or (job is not None and not created):
            notes = [err or "A test-set run was already in progress; press Run test set when "
                     "it finishes to include the new contract."] + notes
    if notes:
        params["notice"] = notes[0][:300]
        params["skipped"] = str(len(notes))
    return redirect(f"/p/{ctx.project.id}/testset?" + urlencode(params))


@router.post("/p/{pid}/tests/{run_pk}/cases/{case_pk}/testset",
             dependencies=[Depends(csrf_guard)])
def case_to_testset(run_pk: str, case_pk: str, request: Request,
                    ctx: ProjectCtx = Depends(writer_ctx), user=Depends(require_user),
                    db: DbSession = Depends(get_db)):
    r, c = _case_row(db, ctx, run_pk, case_pk)
    sc = db.get(m.SimCase, c.id)
    tl = sc.timeline if sc is not None and isinstance(sc.timeline, dict) else {}
    pin = tl.get("pin") or {}
    incident = None
    if pin.get("ref"):
        incident = next((i for i in tl.get("incidents") or [] if i.get("ref") == pin["ref"]),
                        None)
    try:
        _item, created = testset.add(
            request.app.state.settings, db, ctx.project, user, source_kind="case",
            source_pk=c.id, source_run_pk=r.id, label=c.name, incident=incident,
            audio_rel=sc.audio_path if sc is not None else None,
            expect=pin.get("expect") or "yield", agent_id=r.agent_id)
    except testset.TestSetError as exc:
        db.rollback()
        return _case_page(request, ctx, user, db, run_pk, case_pk, 400, testset_error=str(exc))
    notes = [] if created else ["This moment is already in the test set."]
    return _testset_done(ctx, request, db, int(created), notes, user)


@router.get("/p/{pid}/testset")
def testset_page(request: Request, ctx: ProjectCtx = Depends(project_ctx),
                 user=Depends(require_user), db: DbSession = Depends(get_db)):
    settings = request.app.state.settings
    rows = testset.items(db, ctx.project.id)
    runs = testset.latest_runs(db, ctx.project.id)
    last = {}
    if runs:
        last = {c.case_id: c for c in db.scalars(select(m.TestCaseRow).where(
            m.TestCaseRow.test_run_pk == runs[0].id))}
    qp = request.query_params
    added = qp.get("added", "")
    job = jobs.get(db, ctx.project.id, qp.get("job", "")) if qp.get("job") else None
    job = job if job is not None and job.kind == jobs.TESTSET else None
    ran = ((job.result or {}).get("run_pk") if job is not None and job.status == "done"
           else qp.get("run"))
    return render(request, "testset.html", **base_ctx(
        request, ctx, user, db, "testset", items=rows, runs=runs, last=last,
        job=job, already=qp.get("already") == "1", keep_runs=testset.KEEP_RUNS,
        just_ran=next((r for r in runs if r.id == ran), None),
        added=int(added) if added.isdigit() else None,
        notice=qp.get("notice", "")[:300], href=testset.source_href,
        verify_cmd=testset.verify_command, repo_dir=testset.REPO_DIR,
        has_bundle={it.id: bool(testset.bundle_dir(settings, it)) for it in rows},
        expect_text=testset.EXPECT_TEXT, can_write=ctx.can_run,
        gone=gone_sources(db, ctx, rows)))


@router.post("/p/{pid}/testset/run", dependencies=[Depends(csrf_guard)])
def testset_run(request: Request, ctx: ProjectCtx = Depends(writer_ctx),
                user=Depends(require_user), db: DbSession = Depends(get_db)):
    """Run test set: re-measure every contract as a background job and open
    the test set, which polls it; a run already in flight is shown instead."""
    if not testset.items(db, ctx.project.id):
        return redirect(f"/p/{ctx.project.id}/testset")
    job, created, err = _start_testset(request, db, ctx, user)
    if err:
        return redirect(f"/p/{ctx.project.id}/testset?" + urlencode({"notice": err}))
    params = {"job": job.id}
    if not created:
        params["already"] = "1"
    return redirect(f"/p/{ctx.project.id}/testset?" + urlencode(params))


@router.post("/p/{pid}/testset/{item_id}/delete", dependencies=[Depends(csrf_guard)])
def testset_remove(item_id: str, request: Request, ctx: ProjectCtx = Depends(writer_ctx),
                   db: DbSession = Depends(get_db)):
    item = testset.get_item(db, ctx.project.id, item_id)
    if item is None:
        raise HTTPException(404, "not found")
    testset.remove(request.app.state.settings, db, item)
    return redirect(f"/p/{ctx.project.id}/testset")


@router.get("/p/{pid}/testset/{item_id}/bundle.zip")
def testset_bundle(item_id: str, request: Request, ctx: ProjectCtx = Depends(project_ctx),
                   db: DbSession = Depends(get_db)):
    item = testset.get_item(db, ctx.project.id, item_id)
    data = testset.bundle_zip(request.app.state.settings, item) if item else None
    if data is None:
        raise HTTPException(404, "not found")
    name = f"{item.contract_id}.hotato.zip"
    return Response(data, media_type="application/zip", headers={
        "Content-Disposition": f'attachment; filename="{name}"',
        "Cache-Control": "private, no-store"})


def gone_sources(db, ctx: ProjectCtx, items) -> set:
    """Ids of test-set items pinned from a call that no longer exists (a
    removed sample call): the test set shows their label without a link."""
    pks = {it.source_pk for it in items if it.source_kind == "call"}
    if not pks:
        return set()
    live = set(db.scalars(select(m.Call.id).where(m.Call.project_id == ctx.project.id,
                                                  m.Call.id.in_(pks))))
    return {it.id for it in items if it.source_kind == "call" and it.source_pk not in live}

SCENARIO_TABS = ("scenarios", "redteam", "personas", "import", "schedule")
TARGET_FIELDS = ("target_kind", "agent_id", "to_number", "from_number", "ws_url")


def _saved_providers(db, project_id) -> set:
    return set(db.scalars(select(m.Connection.provider).where(
        m.Connection.project_id == project_id)))


def _scenario_rows(db, project_id, kind=None):
    q = select(m.Scenario).where(m.Scenario.project_id == project_id)
    if kind:
        q = q.where(m.Scenario.kind == kind)
    return db.scalars(q.order_by(m.Scenario.name)).all()


def _scenario(db, ctx, sid) -> m.Scenario:
    s = db.scalar(select(m.Scenario).where(m.Scenario.id == sid,
                                           m.Scenario.project_id == ctx.project.id))
    if s is None:
        raise HTTPException(404, "not found")
    return s


def _target_values(src) -> dict:
    return {k: str(src.get(k) or "") for k in TARGET_FIELDS}


def _scenarios_ctx(request, ctx, user, db, tab, **extra):
    rows = _scenario_rows(db, ctx.project.id)
    sched = db.get(m.ScenarioSchedule, ctx.project.id)
    left = usage.sim_seconds_left(request.app.state.settings, db, ctx.org.id)
    tv = _target_values(sched.target if sched is not None and sched.target else {})
    if sched is not None and sched.target:
        tv["target_kind"] = sched.target.get("kind", "")
        tv["ws_url"] = sched.target.get("url", "")
    c = base_ctx(
        request, ctx, user, db, "scenarios", tab=tab, rows=rows,
        shown=[r for r in rows if r.kind == ("redteam" if tab == "redteam" else "scenario")],
        n_scenarios=sum(1 for r in rows if r.kind == "scenario"),
        n_redteam=sum(1 for r in rows if r.kind == "redteam"),
        personas=simcases.personas(), probe_groups=simcases.probes_by_category(),
        labels=simcases.CATEGORY_LABELS, kinds=simcases.TARGET_KINDS,
        needs=simcases.TARGET_CONNECTION, saved=_saved_providers(db, ctx.project.id),
        v=dict(tv, max_duration_s=str(sched.max_duration_s if sched else
                                      simcases.DEFAULT_DURATION_S),
               chosen=list(sched.scenario_ids or []) if sched else []),
        run_v={"target_kind": "", "max_duration_s": str(simcases.DEFAULT_DURATION_S),
               "chosen": []},
        sched=sched, cadences=simrun.SCENARIO_CADENCES, min_dur=simcases.MIN_DURATION_S,
        max_dur=simcases.MAX_DURATION_S, max_cases=simcases.MAX_CASES,
        minutes_left=None if left is None else round(left / 60.0, 1),
        error=None, notice=request.query_params.get("notice"),
        tool_lines=simcases.tool_lines)
    c.update(extra)
    return c


@router.get("/p/{pid}/scenarios")
def scenarios(request: Request, tab: str = "scenarios", ctx: ProjectCtx = Depends(project_ctx),
              user=Depends(require_user), db: DbSession = Depends(get_db)):
    tab = tab if tab in SCENARIO_TABS else "scenarios"
    return render(request, "scenarios.html", **_scenarios_ctx(request, ctx, user, db, tab))


def _editor(request, ctx, user, db, scenario, values, *, error=None, status=200):
    kind = values.get("kind") or "scenario"
    return render(request, "scenario.html", status, **base_ctx(
        request, ctx, user, db, "scenarios", scenario=scenario, v=values, error=error,
        library=simcases.personas() if kind == "scenario" else simcases.probes(),
        labels=simcases.CATEGORY_LABELS, kinds=simcases.SCENARIO_KINDS,
        custom=simcases.CUSTOM, max_count=simcases.MAX_COUNT,
        max_lines=simcases.MAX_SCRIPT_LINES, saved=request.query_params.get("saved")))


def _form_values(spec) -> dict:
    """The editor's field values for scenario fields (a row or a spec dict)."""
    get = spec.get if isinstance(spec, dict) else (lambda k, d=None: getattr(spec, k, d))
    return {"kind": get("kind") or "scenario", "name": get("name") or "",
            "persona_ref": get("persona_ref") or simcases.CUSTOM,
            "persona": "" if get("persona_ref") else (get("persona") or ""),
            "goal": get("goal") or "",
            "success_criteria": "\n".join(get("success_criteria") or []),
            "forbidden": "\n".join(get("forbidden") or []),
            "expected_tool_calls": simcases.tool_lines(get("expected_tool_calls")),
            "max_turns": str(get("max_turns") or 12), "repeat": str(get("repeat") or 1),
            "variables": "\n".join(f"{k}={v}" for k, v in (get("variables") or {}).items())}


def _apply_spec(row: m.Scenario, spec: dict, user) -> None:
    for k in simcases.CASE_KEYS + ("kind", "persona_ref"):
        setattr(row, k, spec[k])
    row.updated_at, row.updated_by = m.utcnow(), user.id


def _name_taken(db, ctx, name, exclude=None) -> bool:
    q = select(m.Scenario.id).where(m.Scenario.project_id == ctx.project.id,
                                    m.Scenario.name == name)
    if exclude:
        q = q.where(m.Scenario.id != exclude)
    return db.scalar(q) is not None


@router.get("/p/{pid}/scenarios/new")
def scenario_new(request: Request, kind: str = "scenario", source: str = "",
                 ctx: ProjectCtx = Depends(member_ctx), user=Depends(require_user),
                 db: DbSession = Depends(get_db)):
    kind = kind if kind in simcases.SCENARIO_KINDS else "scenario"
    values = _form_values({"kind": kind, "max_turns": 12, "repeat": 1})
    if source:
        try:
            values = _form_values(simcases.library_spec(kind, source))
        except simcases.FormError as exc:
            raise HTTPException(404, str(exc))
    return _editor(request, ctx, user, db, None, values)


@router.post("/p/{pid}/scenarios/new", dependencies=[Depends(csrf_guard)])
async def scenario_create(request: Request, ctx: ProjectCtx = Depends(member_ctx),
                          user=Depends(require_user), db: DbSession = Depends(get_db)):
    form = await request.form()
    values = {k: str(form.get(k) or "") for k in _form_values({})}
    try:
        spec = simcases.parse_scenario_form(form)
        if _name_taken(db, ctx, spec["name"]):
            raise simcases.FormError("A scenario with that name exists; pick another name.")
    except simcases.FormError as exc:
        return _editor(request, ctx, user, db, None, values, error=str(exc), status=400)
    row = m.Scenario(project_id=ctx.project.id)
    _apply_spec(row, spec, user)
    db.add(row)
    db.commit()
    return redirect(f"/p/{ctx.project.id}/scenarios/{row.id}?saved=1")


def _case_file_name(name: str) -> str:
    return (re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:80] or "scenario") + ".yaml"


@router.get("/p/{pid}/scenarios/export.zip")
def scenarios_export(request: Request, kind: str = "", ctx: ProjectCtx = Depends(project_ctx),
                     db: DbSession = Depends(get_db)):
    """Every scenario as a ``hotato test run`` case file, one per file, in a zip
    whose folder ``hotato test run scenarios/ --agent ...`` reads."""
    import io
    import zipfile
    buf, used = io.BytesIO(), set()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for s in _scenario_rows(db, ctx.project.id, kind or None):
            fn = _case_file_name(s.name)
            stem, n = fn[:-5], 2
            while fn in used:
                fn, n = f"{stem}-{n}.yaml", n + 1
            used.add(fn)
            z.writestr(f"scenarios/{fn}", simcases.dump_yaml(simcases.scenario_snapshot(s)))
    return Response(buf.getvalue(), media_type="application/zip", headers={
        "Content-Disposition": 'attachment; filename="hotato-scenarios.zip"'})


@router.post("/p/{pid}/scenarios/import", dependencies=[Depends(csrf_guard)])
async def scenarios_import(request: Request, ctx: ProjectCtx = Depends(member_ctx),
                           user=Depends(require_user), db: DbSession = Depends(get_db)):
    form = await request.form()
    text = str(form.get("cases_text") or "")
    upload = form.get("cases_file")
    if hasattr(upload, "read") and getattr(upload, "filename", ""):
        raw = await upload.read(simcases.MAX_IMPORT_BYTES + 1)
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            text = None
    try:
        if text is None:
            raise simcases.FormError("The uploaded file is not UTF-8 text.")
        specs = simcases.parse_cases_text(text, "import")
    except simcases.FormError as exc:
        return render(request, "scenarios.html", 400, **_scenarios_ctx(
            request, ctx, user, db, "import", error=str(exc), import_text=text or ""))
    taken = set(db.scalars(select(m.Scenario.name).where(
        m.Scenario.project_id == ctx.project.id)))
    for spec in specs:
        name, n = spec["name"], 2
        while name in taken:
            name, n = f"{spec['name'][:190]} ({n})", n + 1
        taken.add(name)
        row = m.Scenario(project_id=ctx.project.id)
        _apply_spec(row, dict(spec, name=name), user)
        db.add(row)
    db.commit()
    return redirect(f"/p/{ctx.project.id}/scenarios?notice=imported-{len(specs)}")


def _run_target(request, db, ctx, form) -> dict:
    return simcases.parse_target(form, saved=_saved_providers(db, ctx.project.id),
                                 private_ok=request.app.state.settings.private_targets)


def _chosen(db, ctx, ids) -> list:
    ids = [i for i in dict.fromkeys(ids) if i]
    rows = db.scalars(select(m.Scenario).where(m.Scenario.project_id == ctx.project.id,
                                               m.Scenario.id.in_(ids))).all() if ids else []
    return sorted(rows, key=lambda s: ids.index(s.id))


def _duration(form) -> int:
    try:
        return int(str(form.get("max_duration_s") or simcases.DEFAULT_DURATION_S))
    except ValueError:
        raise simcases.FormError("Max duration is a whole number of seconds.") from None


@router.post("/p/{pid}/scenarios/run", dependencies=[Depends(csrf_guard)])
async def scenarios_run(request: Request, ctx: ProjectCtx = Depends(member_ctx),
                        user=Depends(require_user), db: DbSession = Depends(get_db)):
    form = await request.form()
    tab = str(form.get("tab") or "scenarios")
    tab = tab if tab in ("scenarios", "redteam") else "scenarios"
    run_v = dict(_target_values(form), max_duration_s=str(form.get("max_duration_s") or ""),
                 chosen=form.getlist("scenario"))
    try:
        target = _run_target(request, db, ctx, form)
        tr = simrun.create_scenario_run(db, ctx.project, user.id, target,
                                        _chosen(db, ctx, form.getlist("scenario")),
                                        _duration(form))
    except simcases.FormError as exc:
        db.rollback()
        return render(request, "scenarios.html", 400, **_scenarios_ctx(
            request, ctx, user, db, tab, error=str(exc), run_v=run_v))
    db.rollback()  # validated; the 402 check runs before anything is stored
    usage.enforce(request, db, ctx.org.id, "sim_minutes", 1 / 60)
    tr = simrun.create_scenario_run(db, ctx.project, user.id, target,
                                    _chosen(db, ctx, form.getlist("scenario")), _duration(form))
    db.commit()
    request.app.state.executor.submit(request.app.state, tr.id)
    return redirect(f"/p/{ctx.project.id}/tests/{tr.id}")


@router.post("/p/{pid}/scenarios/schedule", dependencies=[Depends(csrf_guard)])
async def scenarios_schedule(request: Request, ctx: ProjectCtx = Depends(member_ctx),
                             user=Depends(require_user), db: DbSession = Depends(get_db)):
    """The project's scheduled scenario run. The first run is one interval after
    saving; a worker (``python -m hotato.cloud --drain``) queues each due run."""
    form = await request.form()
    cadence = str(form.get("cadence") or "off")
    try:
        if cadence not in simrun.SCENARIO_CADENCES:
            raise simcases.FormError("Pick how often the scenarios run.")
        row = db.get(m.ScenarioSchedule, ctx.project.id)
        if cadence == "off":
            if row is not None:
                row.cadence, row.next_run_at, row.updated_at = "off", None, m.utcnow()
                db.commit()
            return redirect(f"/p/{ctx.project.id}/scenarios?tab=schedule&notice=schedule-off")
        target = _run_target(request, db, ctx, form)
        chosen = _chosen(db, ctx, form.getlist("scenario"))
        dur = _duration(form)
        simrun.create_scenario_run(db, ctx.project, user.id, target, chosen, dur)
        db.rollback()  # the same checks a run makes; nothing is queued now
    except simcases.FormError as exc:
        db.rollback()
        v = dict(_target_values(form), max_duration_s=str(form.get("max_duration_s") or ""),
                 chosen=form.getlist("scenario"))
        return render(request, "scenarios.html", 400, **_scenarios_ctx(
            request, ctx, user, db, "schedule", error=str(exc), v=v))
    row = db.get(m.ScenarioSchedule, ctx.project.id)
    if row is None:
        row = m.ScenarioSchedule(project_id=ctx.project.id)
        db.add(row)
    now = m.utcnow()
    row.cadence, row.target, row.scenario_ids = cadence, target, [s.id for s in chosen]
    row.max_duration_s, row.created_by, row.updated_at = dur, user.id, now
    row.next_run_at = now + dt.timedelta(seconds=simrun.CADENCE_SECONDS[cadence])
    row.last_error = None
    db.commit()
    return redirect(f"/p/{ctx.project.id}/scenarios?tab=schedule&notice=schedule-saved")


@router.get("/p/{pid}/scenarios/{sid}")
def scenario_edit(sid: str, request: Request, ctx: ProjectCtx = Depends(project_ctx),
                  user=Depends(require_user), db: DbSession = Depends(get_db)):
    s = _scenario(db, ctx, sid)
    return _editor(request, ctx, user, db, s, _form_values(s))


@router.post("/p/{pid}/scenarios/{sid}", dependencies=[Depends(csrf_guard)])
async def scenario_update(sid: str, request: Request, ctx: ProjectCtx = Depends(member_ctx),
                          user=Depends(require_user), db: DbSession = Depends(get_db)):
    s = _scenario(db, ctx, sid)
    form = await request.form()
    values = {k: str(form.get(k) or "") for k in _form_values({})}
    try:
        spec = simcases.parse_scenario_form(form)
        if _name_taken(db, ctx, spec["name"], exclude=s.id):
            raise simcases.FormError("A scenario with that name exists; pick another name.")
    except simcases.FormError as exc:
        return _editor(request, ctx, user, db, s, values, error=str(exc), status=400)
    _apply_spec(s, spec, user)
    db.commit()
    return redirect(f"/p/{ctx.project.id}/scenarios/{s.id}?saved=1")


@router.post("/p/{pid}/scenarios/{sid}/delete", dependencies=[Depends(csrf_guard)])
def scenario_delete(sid: str, ctx: ProjectCtx = Depends(member_ctx),
                    db: DbSession = Depends(get_db)):
    s = _scenario(db, ctx, sid)
    tab = "redteam" if s.kind == "redteam" else "scenarios"
    db.delete(s)
    db.commit()
    return redirect(f"/p/{ctx.project.id}/scenarios?tab={tab}&notice=deleted")


@router.get("/p/{pid}/scenarios/{sid}/export.yaml")
def scenario_export(sid: str, ctx: ProjectCtx = Depends(project_ctx),
                    db: DbSession = Depends(get_db)):
    s = _scenario(db, ctx, sid)
    return Response(simcases.dump_yaml(simcases.scenario_snapshot(s)),
                    media_type="application/yaml; charset=utf-8", headers={
                        "Content-Disposition": f'attachment; filename="{_case_file_name(s.name)}"'})


def _start_testset(request, db, ctx, user) -> tuple:
    """Start a re-measure of the project's test set as a job: ``(job, created,
    error)``. ``error`` is the rate-limit message (no job then)."""
    try:
        job, created = jobs.start(db, ctx.project.id, user.id if user else None, jobs.TESTSET)
    except jobs.RateLimited as exc:
        return None, False, exc.message
    if created:
        jobs.submit(request.app.state, job.id)
    return job, created, None
