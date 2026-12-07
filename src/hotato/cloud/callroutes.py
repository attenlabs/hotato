"""Calls list and call page: the list, the call page, its audio and trace,
comments, tags, and adding a call to the test set."""

from __future__ import annotations

import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from typing import Optional
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import FileResponse
from sqlalchemy import select
from sqlalchemy.orm import Session as DbSession

from . import (
    callview,
    comments,
    evaluators,
    queries,
    simrun,
    testset,
    timing,
    turns,
)
from . import db as m
from .deps import (
    ProjectCtx,
    base_ctx,
    csrf_guard,
    float_or_none,
    get_db,
    project_ctx,
    redirect,
    render,
    require_user,
    writer_ctx,
)
from .reviewroutes import eval_panel
from .simroutes import _testset_done
from .web import sample_calls

router = APIRouter()
log = logging.getLogger(__name__)


@router.get("/p/{pid}/calls")
def calls(request: Request, agent: str = "", since: str = "7d", incident_type: str = "",
          only_incidents: str = "", score_below: str = "", page: int = 1, q: str = "",
          verdict: str = "", tag: str = "", date_from: str = "", date_to: str = "",
          ctx: ProjectCtx = Depends(project_ctx), user=Depends(require_user),
          db: DbSession = Depends(get_db)):
    page = max(1, min(page, 10000))
    verdict = verdict if verdict in callview.VERDICTS else ""
    rows, total = callview.search_calls(
        db, ctx.project.id, q=q, agent=agent, verdict=verdict, incident_type=incident_type,
        tag=tag, since=since, date_from=date_from, date_to=date_to,
        only_incidents=bool(only_incidents), score_below=float_or_none(score_below), page=page)
    f = dict(agent=agent, since=since, incident_type=incident_type, only_incidents=only_incidents,
             score_below=score_below, q=q[:200], verdict=verdict, tag=tag, date_from=date_from,
             date_to=date_to)
    return render(request, "calls.html", **base_ctx(
        request, ctx, user, db, "calls", rows=rows, total=total, page=page, f=f,
        pages=max(1, -(-total // queries.PAGE)), agents=queries.call_filters(db, ctx.project.id),
        since_options=list(queries.SINCE), qs=urlencode({k: v for k, v in f.items() if v}),
        metrics=callview.metric_options(db, ctx.project.id),
        tags_all=comments.project_tags(db, ctx.project.id),
        tags=comments.call_tags(db, ctx.project.id, [r.id for r in rows]),
        verdict_of=callview.verdict, chips_of=callview.metric_chips,
        notice=request.query_params.get("notice", "")[:300],
        n_samples=sample_calls(db, ctx)))


@router.get("/p/{pid}/calls/{call_pk}")
def call_detail(call_pk: str, request: Request, ctx: ProjectCtx = Depends(project_ctx),
                user=Depends(require_user), db: DbSession = Depends(get_db)):
    return _call_page(request, ctx, user, db, _call(db, ctx, call_pk))


def _call(db, ctx, call_pk) -> m.Call:
    c = db.scalar(select(m.Call).where(m.Call.id == call_pk, m.Call.project_id == ctx.project.id))
    if c is None:
        raise HTTPException(404, "not found")
    return c


@router.get("/p/{pid}/calls/{call_pk}/audio")
def call_audio(call_pk: str, request: Request, ctx: ProjectCtx = Depends(project_ctx),
               db: DbSession = Depends(get_db)):
    path = simrun.audio_file(request.app.state.settings, _call(db, ctx, call_pk).audio_path)
    if path is None:
        raise HTTPException(404, "no recording for this call")
    return FileResponse(path, media_type="audio/wav", headers={"Cache-Control": "private, no-store"})


CALL_PAGE_MEASURE_WAIT_S = 2.0   # how long a call page waits for a measurement it starts
_measure_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="call-timing")
_measuring: dict = {}             # call pk -> the measurement running for it
_measuring_lock = threading.Lock()


def _measure_call(sessions, call_pk: str, audio: str) -> None:
    """Measure one call's reply times in its own session and store them
    (timing.ensure: a recording that cannot be measured is marked, never
    retried)."""
    try:
        with sessions() as db:
            c = db.get(m.Call, call_pk)
            if c is None:
                return
            tl = c.timeline if isinstance(c.timeline, dict) else {}
            if timing.current(tl.get("timing")) or timing.failed(c):
                return
            timing.ensure(c, audio)
            db.commit()
    except Exception:  # noqa: BLE001 - the page shows the call without reply times
        log.exception("call %s: reply times not measured", call_pk)
    finally:
        with _measuring_lock:
            _measuring.pop(call_pk, None)


def _ensure_timing(request, db, c: m.Call, audio: Optional[str]) -> None:
    """A call that keeps its recording but carries no timing block (a call
    stored by 1.26.0 lost it when its speech timeline was kept) is measured
    once, off the request: the page waits at most CALL_PAGE_MEASURE_WAIT_S for
    it, then shows the call either way, and a measurement already running for
    the call is joined, never started twice. The worker's backfill measures the
    rest (timing.backfill)."""
    if not audio:
        return
    tl = c.timeline if isinstance(c.timeline, dict) else {}
    if timing.current(tl.get("timing")) or timing.failed(c):
        return
    with _measuring_lock:
        fut = _measuring.get(c.id)
        if fut is None:
            fut = _measuring[c.id] = _measure_pool.submit(
                _measure_call, request.app.state.sessions, c.id, audio)
    try:
        fut.result(timeout=CALL_PAGE_MEASURE_WAIT_S)
    except FutureTimeout:
        return   # still measuring: the next view shows the reply times
    db.refresh(c)


def _call_page(request, ctx, user, db, c: m.Call, status: int = 200, **extra):
    """The call page: header, audio, the two-channel waveform with incident
    markers, the turn timeline, transcript, metric verdicts, comments, tags."""
    settings = request.app.state.settings
    audio = simrun.audio_file(settings, c.audio_path)
    _ensure_timing(request, db, c, audio)
    tl = c.timeline if isinstance(c.timeline, dict) else None
    # a call is offered as a CI test when it carries a critical barge-in or
    # talk-over: the moment `hotato pin` turns into a yield contract
    target = turns.pin_target((tl or {}).get("incidents") or [])
    critical = any(i.get("type") in turns.PINNABLE and i.get("severity") == "critical"
                   for i in c.incidents or [])
    pin_cmd = None
    if critical and audio and target and target.get("ref") \
            and target.get("severity") == "critical":
        pin_cmd = turns.pin_commands(target["ref"], "yield", filename=f"{c.call_id}.wav")
    elif critical:
        pin_cmd = turns.monitor_pin_command(c.call_id, c.report_path)
    n_warn = sum(1 for i in c.incidents or [] if i.get("severity") != "critical")
    pk = callview.peaks(audio)
    incidents = callview.incidents_for(c, tl)
    duration = callview.duration_of(c, tl, pk[2] if pk else None)
    pin_target = testset.pick_incident(incidents)
    pinned = [it for it in testset.items(db, ctx.project.id)
              if it.source_kind == "call" and it.source_pk == c.id]
    for key in ("comment_error", "tag_error", "testset_error", "draft"):
        extra.setdefault(key, None)
    extra.setdefault("trace", _otlp_view(db, c))
    return render(request, "call.html", status, **base_ctx(
        request, ctx, user, db, "calls", call=c, has_audio=bool(audio), timeline=tl,
        pin_cmd=pin_cmd, n_warn=n_warn, summary=turns.recording_summary(tl),
        verdict=callview.verdict(c), evaluators=callview.evaluators(c, tl),
        incidents=incidents, duration=duration,
        wave=callview.waveform_svg(duration, pk, tl, incidents) if duration else None,
        geom=callview.timeline_geometry(), transcript=comments.transcript(db, c),
        comments=comments.list_comments(db, c),
        tags=comments.call_tags(db, ctx.project.id, [c.id])[c.id],
        can_write=ctx.can_run, can_pin=bool(audio and pin_target and ctx.can_run),
        pin_target=pin_target, pinned=pinned,
        pinned_at={round(it.onset_s, 2) for it in pinned},
        can_edit=lambda cm: comments.can_edit(cm, user),
        can_delete=lambda cm: comments.can_delete(cm, user, ctx.is_owner),
        panel=eval_panel(db, ctx, "call", c.id, evaluators.for_call(db, ctx.project.id, c)),
        notice=request.query_params.get("notice", "")[:300], **extra))


def _back(ctx, c, anchor=""):
    return redirect(f"/p/{ctx.project.id}/calls/{c.id}{anchor}")


def _tl(c: m.Call):
    return c.timeline if isinstance(c.timeline, dict) else None


@router.post("/p/{pid}/calls/{call_pk}/comments", dependencies=[Depends(csrf_guard)])
def comment_add(call_pk: str, request: Request, body: str = Form(""), at_s: str = Form(""),
                ctx: ProjectCtx = Depends(writer_ctx), user=Depends(require_user),
                db: DbSession = Depends(get_db)):
    c = _call(db, ctx, call_pk)
    try:
        at = comments.parse_at(at_s, callview.duration_of(c, _tl(c), None))
        comments.add_comment(db, c, user, body, at)
    except comments.ReviewError as exc:
        db.rollback()
        return _call_page(request, ctx, user, db, c, 400, comment_error=str(exc),
                          draft={"body": body[:comments.MAX_BODY], "at_s": at_s[:20]})
    db.commit()
    return _back(ctx, c, "#comments")


def _comment(db, ctx, call_pk, comment_id):
    c = _call(db, ctx, call_pk)
    row = comments.get_comment(db, c, comment_id)
    if row is None:
        raise HTTPException(404, "not found")
    return c, row


@router.post("/p/{pid}/calls/{call_pk}/comments/{comment_id}/edit",
             dependencies=[Depends(csrf_guard)])
def comment_edit(call_pk: str, comment_id: str, request: Request, body: str = Form(""),
                 at_s: str = Form(""), ctx: ProjectCtx = Depends(writer_ctx),
                 user=Depends(require_user), db: DbSession = Depends(get_db)):
    c, row = _comment(db, ctx, call_pk, comment_id)
    if not comments.can_edit(row, user):
        raise HTTPException(403, "only the author can edit a comment")
    try:
        at = comments.parse_at(at_s, callview.duration_of(c, _tl(c), None))
        comments.edit_comment(row, user, body, at)
    except comments.ReviewError as exc:
        db.rollback()
        return _call_page(request, ctx, user, db, c, 400, comment_error=str(exc))
    db.commit()
    return _back(ctx, c, "#comments")


@router.post("/p/{pid}/calls/{call_pk}/comments/{comment_id}/delete",
             dependencies=[Depends(csrf_guard)])
def comment_delete(call_pk: str, comment_id: str, ctx: ProjectCtx = Depends(writer_ctx),
                   user=Depends(require_user), db: DbSession = Depends(get_db)):
    c, row = _comment(db, ctx, call_pk, comment_id)
    if not comments.can_delete(row, user, ctx.is_owner):
        raise HTTPException(403, "only the author or an owner can delete a comment")
    db.delete(row)
    db.commit()
    return _back(ctx, c, "#comments")


@router.post("/p/{pid}/calls/{call_pk}/tags", dependencies=[Depends(csrf_guard)])
def tag_add(call_pk: str, request: Request, tag: str = Form(""),
            ctx: ProjectCtx = Depends(writer_ctx), user=Depends(require_user),
            db: DbSession = Depends(get_db)):
    c = _call(db, ctx, call_pk)
    try:
        comments.add_tag(db, c, tag)
    except comments.ReviewError as exc:
        db.rollback()
        return _call_page(request, ctx, user, db, c, 400, tag_error=str(exc))
    db.commit()
    return _back(ctx, c)


@router.post("/p/{pid}/calls/{call_pk}/tags/delete", dependencies=[Depends(csrf_guard)])
def tag_delete(call_pk: str, tag: str = Form(""), ctx: ProjectCtx = Depends(writer_ctx),
               db: DbSession = Depends(get_db)):
    c = _call(db, ctx, call_pk)
    comments.remove_tag(db, c, tag)
    db.commit()
    return _back(ctx, c)


def _pin_call(request, ctx, user, db, c: m.Call, expect="yield", at_s=None):
    incidents = callview.incidents_for(c, _tl(c))
    incident = testset.pick_incident(incidents, at_s)
    if incident is None and at_s is None:
        failed = sorted({i["fault"] for i in incidents if i["fault"]} - set(_PIN_FAULTS))
        if failed:
            raise testset.TestSetError(
                f"This call failed for {' and '.join(failed)}, not a talk-over or missed "
                "interruption; a contract pins one of those, so nothing was pinned.")
    return testset.add(request.app.state.settings, db, ctx.project, user, source_kind="call",
                       source_pk=c.id, label=c.call_id, audio_rel=c.audio_path,
                       incident=incident, expect=expect, agent_id=c.agent_id)


_PIN_FAULTS = (timing.TALK_OVER, timing.MISSED)   # the faults a contract can pin


@router.post("/p/{pid}/calls/{call_pk}/testset", dependencies=[Depends(csrf_guard)])
def call_to_testset(call_pk: str, request: Request, expect: str = Form("yield"),
                    at_s: str = Form(""), ctx: ProjectCtx = Depends(writer_ctx),
                    user=Depends(require_user), db: DbSession = Depends(get_db)):
    c = _call(db, ctx, call_pk)
    try:
        _item, created = _pin_call(request, ctx, user, db, c, expect, float_or_none(at_s))
    except testset.TestSetError as exc:
        db.rollback()
        return _call_page(request, ctx, user, db, c, 400, testset_error=str(exc))
    notes = [] if created else ["This moment is already in the test set."]
    return _testset_done(ctx, request, db, int(created), notes, user)


@router.post("/p/{pid}/calls/testset", dependencies=[Depends(csrf_guard)])
async def calls_to_testset(request: Request, ctx: ProjectCtx = Depends(writer_ctx),
                           user=Depends(require_user), db: DbSession = Depends(get_db)):
    """Bulk "Add to test set" from the call list: each selected call's top
    barge-in or talk-over, expect yield. A call that cannot be pinned is
    skipped with its reason."""
    form = await request.form()
    pks = list(dict.fromkeys(str(v) for v in form.getlist("call")))[:100]
    if not pks:
        return redirect(f"/p/{ctx.project.id}/calls?" + urlencode(
            {"notice": "Select one or more calls first."}))
    added, notes = 0, []
    for pk in pks:
        c = db.scalar(select(m.Call).where(m.Call.id == pk, m.Call.project_id == ctx.project.id))
        if c is None:
            continue
        try:
            _item, created = _pin_call(request, ctx, user, db, c)
        except testset.TestSetError as exc:
            notes.append(f"{c.call_id}: {exc}")
            continue
        added += int(created)
        if not created:
            notes.append(f"{c.call_id}: already in the test set.")
    return _testset_done(ctx, request, db, added, notes, user)


@router.get("/p/{pid}/calls/{call_pk}/trace")
def call_trace_page(call_pk: str, request: Request, ctx: ProjectCtx = Depends(project_ctx),
                    user=Depends(require_user), db: DbSession = Depends(get_db)):
    """A call's OpenTelemetry trace: latency by stage (P50, P95, n), every
    turn's stages with the span each value was read from, the span waterfall."""
    from . import otlp
    c = _call(db, ctx, call_pk)
    row = otlp.call_trace(db, c)
    if row is None:
        raise HTTPException(404, "this call has no OpenTelemetry trace")
    return render(request, "call_trace.html", **base_ctx(
        request, ctx, user, db, "calls", call=c, trace=otlp.view(row),
        waterfall=otlp.waterfall_svg(row)))


def _otlp_view(db, c: m.Call):
    """The call page's latency-by-stage card data, when the call has a trace."""
    from . import otlp
    return otlp.view(otlp.call_trace(db, c))
