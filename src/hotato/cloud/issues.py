"""The issues inbox: recurring faults, one issue per agent and fault type.

An issue is computed on read from the calls already stored, so nothing is
counted twice and nothing goes stale. Only what a person decides is stored: the
state of an issue (open, acknowledged, resolved), who set it, when, and a note,
in the one small table :class:`IssueState`.

A resolved issue reopens by itself when the fault shows up in a call that
started after it was resolved. That is also computed on read: the stored state
stays "resolved" and the page says it was seen again.

A call whose recording could not be measured is never counted as clean: it is
left out of "scored" and shown on its own as "not scored".
"""

from __future__ import annotations

import datetime as dt
import hashlib
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from sqlalchemy import DateTime, ForeignKey, String, Text, UniqueConstraint, case, func, or_, select
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.orm import Session as DbSession

from . import agents, timing
from . import db as m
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

STATES = ("open", "acknowledged", "resolved")
SORTS = {"calls": "Calls affected", "recent": "Last seen", "first": "First seen"}
FAULT_WORDS = {
    "talk-over": "The agent talked over the caller",
    "missed-interruption": "The agent kept talking when the caller cut in",
    "dead-air": "Long silence on the call",
    "slow-reply": "The agent answered late",
}
WEEKS = 8
MAX_NOTE = 1000
MAX_FAULT_ROWS = 50000   # most stored calls with faults read for one page
DETAIL_CALLS = 50
LIST_CALLS = 3


class IssueState(m.Base):
    """What a person decided about one issue. ``issue_key`` is the stable id of
    (stack, agent, fault); the issue itself is never stored. A row whose calls
    are gone is simply not shown, and goes with its project."""
    __tablename__ = "issue_states"
    __table_args__ = (UniqueConstraint("project_id", "issue_key"),)
    id: Mapped[str] = m._pk()
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"),
                                            index=True)
    issue_key: Mapped[str] = mapped_column(String(40))
    state: Mapped[str] = mapped_column(String(14), default="open")
    note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    updated_by: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime, default=m.utcnow)


def issue_key(stack: str, agent_ref: str, fault: str) -> str:
    return hashlib.sha256(f"{stack}\x1f{agent_ref}\x1f{fault}".encode()).hexdigest()[:24]


def _day(text: str) -> Optional[dt.datetime]:
    try:
        return dt.datetime.strptime(text, "%Y-%m-%d")
    except (TypeError, ValueError):
        return None


def _error_schema():
    return m.Call.timeline[("timing_error", "schema")].as_string()


def _unscored():
    """SQL: the call's recording could not be measured by this layer's schema,
    the same rule as timing.failed (an error of an older schema is ignored)."""
    return _error_schema() == timing.SCHEMA


def _scored():
    return or_(_error_schema().is_(None), _error_schema() != timing.SCHEMA)


def _ref(agent_id: Optional[str]) -> str:
    """The agent's key: "-" for a call with no agent id, "a:<id>" otherwise, so
    an agent whose id is literally "-" stays apart."""
    return "a:" + agent_id if agent_id else agents.NONE_REF


def _at(inc: Dict[str, Any]) -> Optional[float]:
    for k in ("at_s", "t_sec"):
        v = inc.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return float(v)
    return None


def _scored_counts(db: DbSession, pid: str, start, end) -> Dict[Tuple[str, str], List[int]]:
    """{(stack, agent_ref): [scored, not scored]} over calls in the range."""
    bad = case((_unscored(), 1), else_=0)
    q = (select(m.Call.stack, m.Call.agent_id, func.count(), func.sum(bad))
         .where(m.Call.project_id == pid).group_by(m.Call.stack, m.Call.agent_id))
    if start is not None:
        q = q.where(m.Call.ts >= start)
    if end is not None:
        q = q.where(m.Call.ts < end)
    out: Dict[Tuple[str, str], List[int]] = {}
    for stack, aid, n, n_bad in db.execute(q):
        row = out.setdefault((stack, _ref(aid)), [0, 0])
        row[0] += n - (n_bad or 0)
        row[1] += n_bad or 0
    return out


def compute(db: DbSession, pid: str, *, start: Optional[dt.datetime] = None,
            end: Optional[dt.datetime] = None, now: Optional[dt.datetime] = None) -> Dict[str, Any]:
    """Every issue of the project, with its state. ``start``/``end`` limit the
    calls counted (end exclusive). Returns {"issues": [...], "truncated": bool,
    "totals": {(stack, agent key): [scored, not scored]} over the range}."""
    now = now or m.utcnow()
    totals = _scored_counts(db, pid, start, end)
    q = (select(m.Call.id, m.Call.stack, m.Call.agent_id, m.Call.ts, m.Call.call_id,
                m.Call.incidents)
         .where(m.Call.project_id == pid, m.Call.n_incidents > 0, _scored())
         .order_by(m.Call.ts.desc()).limit(MAX_FAULT_ROWS + 1))
    rows = db.execute(q).all()
    truncated = len(rows) > MAX_FAULT_ROWS
    by: Dict[str, Dict[str, Any]] = {}
    for pk, stack, aid, ts, call_id, incs in rows:
        ref = _ref(aid)
        seen: Dict[str, Dict[str, Any]] = {}
        for inc in incs or []:
            if not isinstance(inc, dict):
                continue
            fault = timing.fault_of(inc)
            if not fault:
                continue
            key = timing.FAULT_KEYS[fault]
            at = _at(inc)
            cur = seen.get(key)
            if cur is None or (at is not None and (cur["at_s"] is None or at < cur["at_s"])):
                seen[key] = {"at_s": at}
        for fk, hit in seen.items():
            k = issue_key(stack, ref, fk)
            it = by.get(k)
            if it is None:
                it = by[k] = {"key": k, "stack": stack, "agent_id": aid, "agent_ref": ref,
                              "fault": fk, "calls": [], "all_last": ts, "weekly": [0] * WEEKS}
            it["all_last"] = max(it["all_last"], ts)  # whole history, for reopening
            if (start is not None and ts < start) or (end is not None and ts >= end):
                continue
            it["calls"].append({"pk": pk, "call_id": call_id, "ts": ts, "at_s": hit["at_s"]})
            wk = max(0, (now - ts).days // 7)
            if wk < WEEKS:
                it["weekly"][WEEKS - 1 - wk] += 1
    states = {s.issue_key: s for s in db.scalars(select(IssueState).where(
        IssueState.project_id == pid))}
    people = {}
    uids = {s.updated_by for s in states.values() if s.updated_by}
    if uids:
        people = {uid: em for uid, em in db.execute(
            select(m.User.id, m.User.email).where(m.User.id.in_(uids)))}
    issues = []
    for it in by.values():
        if not it["calls"]:
            continue
        sc, un = totals.get((it["stack"], it["agent_ref"]), [0, 0])
        ts_list = [c["ts"] for c in it["calls"]]
        it.update(
            n_calls=len(it["calls"]), scored=max(sc, len(it["calls"])), unscored=un,
            first_seen=min(ts_list), last_seen=max(ts_list),
            title=FAULT_WORDS.get(it["fault"], it["fault"]),
            agent_label=it["agent_id"] or "No agent id")
        st = states.get(it["key"])
        stored = st.state if st is not None else "open"
        it.update(stored_state=stored, note=(st.note if st else None),
                  set_by=people.get(st.updated_by) if st else None,
                  set_at=st.updated_at if st else None, reopened=False)
        eff = stored
        if stored == "resolved" and st is not None and it["all_last"] > st.updated_at:
            eff, it["reopened"] = "open", True
        it["state"] = eff
        issues.append(it)
    return {"issues": issues, "truncated": truncated, "totals": totals}


def filter_sort(issues: List[Dict[str, Any]], *, state: str = "", agent: str = "",
                fault: str = "", sort: str = "calls") -> List[Dict[str, Any]]:
    out = [i for i in issues
           if (not state or i["state"] == state)
           and (not agent or i["agent_ref"] == agent)
           and (not fault or i["fault"] == fault)]
    if sort == "recent":
        out.sort(key=lambda i: i["last_seen"], reverse=True)
    elif sort == "first":
        out.sort(key=lambda i: i["first_seen"], reverse=True)
    else:
        out.sort(key=lambda i: (-i["n_calls"], -i["last_seen"].timestamp()))
    return out


def _find(db: DbSession, ctx: ProjectCtx, issue_id: str) -> Dict[str, Any]:
    for it in compute(db, ctx.project.id)["issues"]:
        if it["key"] == issue_id:
            return it
    raise HTTPException(404, "not found")


def _base(ctx, user, db, **extra):
    return dict(user=user, ctx=ctx, project=ctx.project, org=ctx.org, section="issues",
                projects=user_projects(db, user), **extra)


@router.get("/p/{pid}/issues")
def issues_page(request: Request, state: str = "", agent: str = "", fault: str = "",
                since: str = "", until: str = "", sort: str = "calls",
                ctx: ProjectCtx = Depends(project_ctx), user=Depends(require_user),
                db: DbSession = Depends(get_db)):
    state = state if state in STATES else ""
    fault = fault if fault in FAULT_WORDS else ""
    sort = sort if sort in SORTS else "calls"
    start, end = _day(since), _day(until)
    if end is not None:
        end += dt.timedelta(days=1)   # the "to" day is included
    data = compute(db, ctx.project.id, start=start, end=end)
    everything = data["issues"]
    shown = filter_sort(everything, state=state, agent=agent, fault=fault, sort=sort)
    seen_agents = sorted({(i["agent_ref"], i["agent_label"]) for i in everything},
                         key=lambda a: a[1].lower())
    tot = [v for (_, ref), v in data["totals"].items() if not agent or ref == agent]
    scored, unscored = sum(v[0] for v in tot), sum(v[1] for v in tot)
    counts = {s: sum(1 for i in everything if i["state"] == s) for s in STATES}
    n_calls = db.scalar(select(func.count()).select_from(m.Call)
                        .where(m.Call.project_id == ctx.project.id)) or 0
    return render(request, "issues.html", **_base(
        ctx, user, db, rows=shown, total=len(everything), counts=counts, n_calls=n_calls,
        truncated=data["truncated"], scored=scored, unscored=unscored,
        f={"state": state, "agent": agent, "fault": fault, "since": since if start else "",
           "until": until if end else "", "sort": sort},
        bad_dates=bool((since and not start) or (until and not _day(until))),
        states=STATES, sorts=SORTS, fault_words=FAULT_WORDS, agent_choices=seen_agents,
        list_calls=LIST_CALLS))


def _detail(request, ctx, user, db, it, *, status=200, error=None, saved=False, draft=None):
    calls = sorted(it["calls"], key=lambda c: c["ts"], reverse=True)
    return render(request, "issue.html", status, **_base(
        ctx, user, db, it=it, calls=calls[:DETAIL_CALLS], n_more=max(0, len(calls) - DETAIL_CALLS),
        states=STATES, error=error, saved=saved, draft=draft))


@router.get("/p/{pid}/issues/{issue_id}")
def issue_detail(issue_id: str, request: Request, ctx: ProjectCtx = Depends(project_ctx),
                 user=Depends(require_user), db: DbSession = Depends(get_db)):
    it = _find(db, ctx, issue_id)
    return _detail(request, ctx, user, db, it, saved=request.query_params.get("saved") == "1")


@router.post("/p/{pid}/issues/{issue_id}", dependencies=[Depends(csrf_guard)])
def issue_set_state(issue_id: str, request: Request, state: str = Form(""), note: str = Form(""),
                    ctx: ProjectCtx = Depends(member_ctx), user=Depends(require_user),
                    db: DbSession = Depends(get_db)):
    it = _find(db, ctx, issue_id)
    note = note.strip()
    if state not in STATES or len(note) > MAX_NOTE:
        return _detail(request, ctx, user, db, it, status=400, draft={"state": state, "note": note},
                       error=f"Pick open, acknowledged or resolved. A note is at most {MAX_NOTE} characters.")
    row = db.scalar(select(IssueState).where(IssueState.project_id == ctx.project.id,
                                             IssueState.issue_key == issue_id))
    if row is None:
        row = IssueState(project_id=ctx.project.id, issue_key=issue_id)
        db.add(row)
    row.state, row.note = state, note or None
    row.updated_by, row.updated_at = user.id, m.utcnow()
    db.commit()
    return redirect(f"/p/{ctx.project.id}/issues/{issue_id}?saved=1")
