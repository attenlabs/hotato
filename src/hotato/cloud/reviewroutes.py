"""Human review and evaluators: the review queue, labels, fixtures, the
project's evaluators and the evaluator panels other pages show."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import Response
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session as DbSession

from . import db as m
from . import (
    evaluators,
    review,
    timing,
)
from .deps import (
    ProjectCtx,
    base_ctx,
    csrf_guard,
    get_db,
    is_demo,
    member_ctx,
    project_ctx,
    redirect,
    render,
    require_user,
)

router = APIRouter()


# ----------------------------------------------------------------- evaluators

@router.get("/p/{pid}/evaluators")
def evaluators_page(request: Request, ctx: ProjectCtx = Depends(project_ctx),
                    user=Depends(require_user), db: DbSession = Depends(get_db)):
    return _evaluators_render(request, ctx, user, db)


def _evaluators_render(request, ctx, user, db, *, evals=None, error=None, status=200):
    evals = evals if evals is not None else evaluators.settings(db, ctx.project.id)
    groups = [(key, label, [e for e in evals if e["group"] == key])
              for key, label in evaluators.GROUPS]
    return render(request, "evaluators.html", status, **base_ctx(
        request, ctx, user, db, "evaluators", groups=groups, ops=list(evaluators.OPS),
        applies_labels=evaluators.APPLIES_LABELS, error=error, glossary=timing.glossary(),
        saved=request.query_params.get("saved"),
        cli=[e["cli"] for e in evals if e["enabled"] and e.get("cli")
             and e["group"] in ("assert_packs", "rubric_packs")]))


@router.post("/p/{pid}/evaluators", dependencies=[Depends(csrf_guard)])
async def evaluators_save(request: Request, ctx: ProjectCtx = Depends(member_ctx),
                          user=Depends(require_user), db: DbSession = Depends(get_db)):
    form = await request.form()
    try:
        config = evaluators.parse_form(form)
    except evaluators.FormError as exc:
        return _evaluators_render(request, ctx, user, db, error=str(exc), status=400)
    evaluators.save(db, ctx.project.id, config, user.id)
    db.commit()
    return redirect(f"/p/{ctx.project.id}/evaluators?saved=1")


def eval_panel(db, ctx, source: str, ref_pk: str, results: list) -> dict:
    """What the evaluator panel on a call or case page shows: the results and
    the item's place in the review queue."""
    item = db.scalar(select(m.ReviewItem).where(
        m.ReviewItem.project_id == ctx.project.id, m.ReviewItem.source == source,
        m.ReviewItem.ref_pk == ref_pk))
    return {"results": results, "item": item, "source": source, "ref_pk": ref_pk}


def run_eval_summary(db, ctx, cases, sim_cases) -> list:
    """Per evaluator over a run's cases: how many passed, failed or were measured."""
    evals = evaluators.settings(db, ctx.project.id)
    out: dict = {}
    for c in cases:
        for r in evaluators.evaluate(evals, "case", evaluators.case_metrics(sim_cases.get(c.id)),
                                     evaluators.case_verdicts(c)):
            row = out.setdefault(r["key"], {"label": r["label"], "rule": r["rule"],
                                            "pass": 0, "fail": 0, "other": 0})
            row[r["verdict"] if r["verdict"] in ("pass", "fail") else "other"] += 1
    return list(out.values())


# --------------------------------------------------------------------- review

def _review_item(db, ctx, item_id) -> m.ReviewItem:
    it = db.scalar(select(m.ReviewItem).where(m.ReviewItem.id == item_id,
                                              m.ReviewItem.project_id == ctx.project.id))
    if it is None:
        raise HTTPException(404, "not found")
    return it


def _review_render(request, ctx, user, db, status_filter, item=None, *, error=None, code=200):
    if ctx.can_run and not is_demo(request):
        try:
            if review.flag_by_rules(db, ctx.project.id):
                db.commit()
        except IntegrityError:
            db.rollback()  # a concurrent page load queued the same items first
    q = select(m.ReviewItem).where(m.ReviewItem.project_id == ctx.project.id)
    counts = {s: db.scalar(select(func.count()).select_from(
        q.where(m.ReviewItem.status == s).subquery())) or 0 for s in ("open", "done")}
    rows = db.scalars(q.where(m.ReviewItem.status == status_filter)
                      .order_by(m.ReviewItem.flagged_at.desc()).limit(200)).all()
    labels = {e["key"]: e["label"] for e in evaluators.catalogue()}
    detail = None
    if item is not None:
        call, case, sc = review.subject(db, item)
        mo = review.moment(db, request.app.state.settings, item)
        if call is not None:
            results = evaluators.for_call(db, ctx.project.id, call)
            href = f"/p/{ctx.project.id}/calls/{call.id}"
            tl = call.timeline if isinstance(call.timeline, dict) else None
        elif case is not None:
            results = evaluators.for_case(db, ctx.project.id, case, sc)
            href = f"/p/{ctx.project.id}/tests/{case.test_run_pk}/cases/{case.id}"
            tl = sc.timeline if sc is not None and isinstance(sc.timeline, dict) else None
        else:
            results, href, tl = [], None, None
        reviewer = db.get(m.User, item.reviewed_by) if item.reviewed_by else None
        detail = {"results": results, "href": href, "timeline": tl, "moment": mo,
                  "has_audio": mo["audio"] is not None, "reviewer": reviewer,
                  "files": bool(review.fixture_files(request.app.state.settings, item))}
    return render(request, "review.html", code, **base_ctx(
        request, ctx, user, db, "review", rows=rows, counts=counts, status=status_filter,
        item=item, detail=detail, error=error, reason_label=review.reason_label,
        rule_labels=labels, expects=review.EXPECTS, saved=request.query_params.get("saved")))


@router.get("/p/{pid}/review")
def review_queue(request: Request, status: str = "open", ctx: ProjectCtx = Depends(project_ctx),
                 user=Depends(require_user), db: DbSession = Depends(get_db)):
    return _review_render(request, ctx, user, db, status if status in ("open", "done") else "open")


@router.post("/p/{pid}/review/flag", dependencies=[Depends(csrf_guard)])
def review_flag(source: str = Form(""), ref_pk: str = Form(""),
                ctx: ProjectCtx = Depends(member_ctx), user=Depends(require_user),
                db: DbSession = Depends(get_db)):
    if source == "call":
        from .callroutes import _call

        c = _call(db, ctx, ref_pk)
        title, run_pk = f"Call {c.call_id}", None
    elif source == "case":
        case = db.scalar(select(m.TestCaseRow).where(m.TestCaseRow.id == ref_pk,
                                                     m.TestCaseRow.project_id == ctx.project.id))
        if case is None:
            raise HTTPException(404, "not found")
        title, run_pk = case.name, case.test_run_pk
    else:
        raise HTTPException(400, "source must be call or case")
    item, _ = review.flag(db, ctx.project.id, source, ref_pk, title=title, run_pk=run_pk,
                          user_id=user.id)
    db.commit()
    return redirect(f"/p/{ctx.project.id}/review/{item.id}")


@router.get("/p/{pid}/review/{item_id}")
def review_detail(item_id: str, request: Request, ctx: ProjectCtx = Depends(project_ctx),
                  user=Depends(require_user), db: DbSession = Depends(get_db)):
    item = _review_item(db, ctx, item_id)
    return _review_render(request, ctx, user, db, item.status, item)


@router.post("/p/{pid}/review/{item_id}", dependencies=[Depends(csrf_guard)])
def review_label(item_id: str, request: Request, correct: str = Form(""),
                 expected: str = Form(""), note: str = Form(""), fixture: str = Form(""),
                 ctx: ProjectCtx = Depends(member_ctx), user=Depends(require_user),
                 db: DbSession = Depends(get_db)):
    item = _review_item(db, ctx, item_id)
    if correct not in ("", "yes", "no") or expected not in ("",) + review.EXPECTS:
        return _review_render(request, ctx, user, db, item.status, item, code=400,
                              error="Pick correct or incorrect, and yield or hold, from the form.")
    review.label(db, request.app.state.settings, item, user,
                 correct={"yes": True, "no": False}.get(correct), expected=expected or None,
                 note=note, make_fixture=bool(fixture))
    db.commit()
    return redirect(f"/p/{ctx.project.id}/review/{item.id}?saved=1")


@router.get("/p/{pid}/review/{item_id}/fixture.zip")
def review_fixture(item_id: str, request: Request, ctx: ProjectCtx = Depends(project_ctx),
                   db: DbSession = Depends(get_db)):
    item = _review_item(db, ctx, item_id)
    files = review.fixture_files(request.app.state.settings, item)
    if not files:
        raise HTTPException(404, "no fixture was written for this item")
    return Response(review.fixture_zip(files), media_type="application/zip", headers={
        "Content-Disposition": f'attachment; filename="{item.fixture_id}.zip"'})
