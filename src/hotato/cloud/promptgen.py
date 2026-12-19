"""Scenarios > Generate: scenarios written from the agent's own system prompt,
and a failed production call replayed as a scenario. Included before
``web.router`` so ``/scenarios/generate`` is matched ahead of
``/scenarios/{sid}``.

The engine is :mod:`hotato.prompt2tests` (the same code ``hotato generate``
runs). Generating shows a preview; nothing is stored until the person picks the
scenarios to add. Every added scenario goes through the console's own case
validation (``simcases.spec_from_case``), so it exports and runs from the CLI
as written.
"""

from __future__ import annotations

import json
import math
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.orm import Session as DbSession
from starlette.concurrency import run_in_threadpool

from .. import prompt2tests as P
from . import bounds, evaluators, simcases
from . import db as m
from .deps import (
    ProjectCtx,
    csrf_guard,
    get_db,
    member_ctx,
    redirect,
    render,
    require_user,
    user_projects,
)

router = APIRouter()

TABS = ("prompt", "replay")
MAX_PROMPT_BYTES = 100_000
RECENT_CALLS = 50


def _llm(request: Request):
    """The model the page writes with: one the server set on
    ``app.state.prompt2tests_llm``, else the ``$HOTATO_JUDGE_PROVIDER``
    configuration (BYO key), else None -- the offline template expansion."""
    llm = getattr(request.app.state, "prompt2tests_llm", None)
    return llm if llm is not None else P.llm_from_env()


def _recent_calls(db: DbSession, project_id: str) -> List[m.Call]:
    return db.scalars(select(m.Call).where(m.Call.project_id == project_id)
                      .order_by(m.Call.ts.desc()).limit(RECENT_CALLS)).all()


def _page(request: Request, ctx: ProjectCtx, user, db: DbSession, *, tab="prompt",
          status: int = 200, **extra):
    cat = evaluators.by_key()
    c = dict(user=user, ctx=ctx, project=ctx.project, org=ctx.org, section="scenarios",
             projects=user_projects(db, user), tab=tab, error=None, suite=None,
             v={"prompt": "", "tools": "", "knowledge": "", "max": str(P.DEFAULT_MAX),
                "call": request.query_params.get("call", ""), "transcript": "",
                "name": ""},
             max_cases=P.MAX_CASES, edge_labels={e["key"]: e["label"] for e in P.EDGE_CASES},
             eval_label=lambda k: (cat.get(k) or {}).get("label", k),
             calls=_recent_calls(db, ctx.project.id) if tab == "replay" else [])
    c["edge_labels"]["red-team"] = "Red-team"
    c.update(extra)
    return render(request, "scenarios_generate.html", status, **c)


def _too_big(text: str, limit: int) -> bool:
    return len(text.encode("utf-8")) > limit


@router.get("/p/{pid}/scenarios/generate")
def generate_page(request: Request, tab: str = "prompt", ctx: ProjectCtx = Depends(member_ctx),
                  user=Depends(require_user), db: DbSession = Depends(get_db)):
    return _page(request, ctx, user, db, tab=tab if tab in TABS else "prompt")


@router.post("/p/{pid}/scenarios/generate", dependencies=[Depends(csrf_guard)])
async def generate_preview(request: Request, ctx: ProjectCtx = Depends(member_ctx),
                           user=Depends(require_user), db: DbSession = Depends(get_db)):
    form = await request.form()
    v = {k: str(form.get(k) or "") for k in ("prompt", "tools", "knowledge", "max")}
    try:
        if not v["prompt"].strip():
            raise ValueError("Paste the agent's system prompt.")
        if any(_too_big(v[k], MAX_PROMPT_BYTES) for k in ("prompt", "tools", "knowledge")):
            raise ValueError("Each field holds at most 100 KB of text.")
        try:
            n = int(v["max"] or P.DEFAULT_MAX)
        except ValueError:
            raise ValueError("Number of scenarios is a whole number.") from None
        if not 1 <= n <= P.MAX_CASES:
            raise ValueError(f"Number of scenarios is 1 to {P.MAX_CASES}.")
        # A model call (and its provider preflight) blocks: run it off the
        # event loop so other requests are served meanwhile.
        suite = await run_in_threadpool(
            lambda: P.generate(v["prompt"], tools=P.parse_tools(v["tools"]),
                               knowledge=P.parse_knowledge([v["knowledge"]]),
                               llm=_llm(request), max_cases=n))
    except ValueError as exc:
        return _page(request, ctx, user, db, status=400, error=str(exc), v=dict(v, call="",
                     transcript="", name=""))
    payload = json.dumps({"scenarios": [{"kind": i["kind"], "case": i["case"]}
                                        for i in suite["scenarios"]],
                          "evaluators": suite["evaluators"]}, sort_keys=True)
    return _page(request, ctx, user, db, suite=suite, payload=payload,
                 v=dict(v, call="", transcript="", name=""))


def _unique_name(name: str, taken: set) -> str:
    out, n = name, 2
    while out in taken:
        out, n = f"{name[:190]} ({n})", n + 1
    taken.add(out)
    return out


def _merged_evaluator_config(db: DbSession, project_id: str,
                             chosen: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """The project's evaluator settings with the generated evaluators turned on
    and their rules applied; every other setting is kept as saved."""
    current = evaluators.settings(db, project_id)
    config: Dict[str, Dict[str, Any]] = {}
    for e in current:
        s: Dict[str, Any] = {"enabled": e["enabled"]}
        if e["type"] == "metric":
            s.update(op=e["op"], threshold=e["threshold"])
        config[e["key"]] = s
    known = {e["key"]: e for e in current}
    for key, s in P.evaluator_config(chosen).items():
        if key not in known:
            continue
        merged = dict(config[key], enabled=True)
        if known[key]["type"] == "metric":
            if isinstance(s.get("op"), str) and s["op"] in evaluators.OPS:
                merged["op"] = s["op"]
            th = s.get("threshold")
            # The rule arrives in the preview's hidden field: only a finite
            # number is applied, as on the Evaluators form.
            if isinstance(th, (int, float)) and not isinstance(th, bool) and math.isfinite(th):
                merged["threshold"] = float(th)
        config[key] = merged
    return config


@router.post("/p/{pid}/scenarios/generate/save", dependencies=[Depends(csrf_guard)])
async def generate_save(request: Request, ctx: ProjectCtx = Depends(member_ctx),
                        user=Depends(require_user), db: DbSession = Depends(get_db)):
    form = await request.form()
    raw = str(form.get("payload") or "")
    try:
        if not raw or _too_big(raw, simcases.MAX_IMPORT_BYTES):
            raise simcases.FormError("Generate the scenarios again; the preview expired.")
        try:
            doc = json.loads(raw)
            items = list(doc.get("scenarios") or [])
            chosen_evals = [e for e in doc.get("evaluators") or [] if isinstance(e, dict)
                            and isinstance(e.get("key"), str)]
        except (ValueError, AttributeError, TypeError):
            raise simcases.FormError("Generate the scenarios again; the preview "
                                     "could not be read.") from None
        picks = []
        for x in form.getlist("pick"):
            try:
                i = int(x)
            except ValueError:
                continue
            if 0 <= i < len(items) and i not in picks:
                picks.append(i)
        if not picks:
            raise simcases.FormError("Pick at least one scenario to add.")
        if len(picks) > simcases.MAX_IMPORT:
            raise simcases.FormError(f"Add at most {simcases.MAX_IMPORT} scenarios at once.")
        specs = []
        for i in picks:
            item = items[i] if isinstance(items[i], dict) else {}
            spec = simcases.spec_from_case(item.get("case"), f"scenario {i + 1}")
            if item.get("kind") == "redteam" and not spec["persona_ref"]:
                spec["kind"] = "redteam"
            specs.append(spec)
    except simcases.FormError as exc:
        return _page(request, ctx, user, db, status=400, error=str(exc))
    await run_in_threadpool(bounds.scenario_room, request, db, ctx, len(specs))
    taken = set(db.scalars(select(m.Scenario.name).where(
        m.Scenario.project_id == ctx.project.id)))
    now = m.utcnow()
    for spec in specs:
        row = m.Scenario(project_id=ctx.project.id)
        for k in simcases.CASE_KEYS + ("kind", "persona_ref"):
            setattr(row, k, spec[k])
        row.name = _unique_name(spec["name"], taken)
        row.updated_at, row.updated_by = now, user.id
        db.add(row)
    if form.get("apply_evaluators") and chosen_evals:
        evaluators.save(db, ctx.project.id,
                        _merged_evaluator_config(db, ctx.project.id, chosen_evals), user.id)
    db.commit()
    return redirect(f"/p/{ctx.project.id}/scenarios?notice=imported-{len(specs)}")


def _call(db: DbSession, ctx: ProjectCtx, pk: str) -> Optional[m.Call]:
    if not pk:
        return None
    return db.scalar(select(m.Call).where(m.Call.id == pk,
                                          m.Call.project_id == ctx.project.id))


@router.post("/p/{pid}/scenarios/generate/replay", dependencies=[Depends(csrf_guard)])
async def generate_replay(request: Request, ctx: ProjectCtx = Depends(member_ctx),
                          user=Depends(require_user), db: DbSession = Depends(get_db)):
    form = await request.form()
    v = {k: str(form.get(k) or "") for k in ("call", "transcript", "name")}
    try:
        if _too_big(v["transcript"], MAX_PROMPT_BYTES):
            raise ValueError("The transcript holds at most 100 KB of text.")
        call = _call(db, ctx, v["call"])
        if v["call"] and call is None:
            raise ValueError("Pick a call from this project.")
        doc = P.parse_transcript_text(v["transcript"])
        replay = P.replay_call(
            doc, name=v["name"].strip() or None,
            incidents=[i for i in (call.incidents or []) if isinstance(i, dict)] if call else None,
            timeline=call.timeline if call is not None and isinstance(call.timeline, dict) else None,
            source_id=call.call_id if call is not None else None)
        spec = simcases.spec_from_case(replay["case"], "replay")
    except (ValueError, simcases.FormError) as exc:
        return _page(request, ctx, user, db, tab="replay", status=400, error=str(exc),
                     v={"prompt": "", "tools": "", "knowledge": "", "max": str(P.DEFAULT_MAX),
                        **v})
    await run_in_threadpool(bounds.scenario_room, request, db, ctx, 1)
    taken = set(db.scalars(select(m.Scenario.name).where(
        m.Scenario.project_id == ctx.project.id)))
    row = m.Scenario(project_id=ctx.project.id)
    for k in simcases.CASE_KEYS + ("kind", "persona_ref"):
        setattr(row, k, spec[k])
    row.name = _unique_name(spec["name"], taken)
    row.updated_at, row.updated_by = m.utcnow(), user.id
    db.add(row)
    db.commit()
    return redirect(f"/p/{ctx.project.id}/scenarios/{row.id}?saved=1")
