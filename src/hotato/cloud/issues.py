"""The issues inbox: recurring faults, one issue per agent and fault type.

An issue is computed on read from the calls already stored, so nothing is
counted twice and nothing goes stale. Only what a person decides is stored: the
state of an issue (open, acknowledged, resolved), who set it, when, and a note,
in the one small table :class:`IssueState`.

A resolved issue reopens by itself when the fault shows up in a call that
started after it was resolved. That is also computed on read: the stored state
stays "resolved" and the page says it was seen again.

A fault is counted out of the calls where it could be measured (counting.py);
a call that could not measure it is shown on its own, never counted as clean.
"""

from __future__ import annotations

import datetime as dt
import hashlib
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from sqlalchemy import (
    DateTime,
    ForeignKey,
    String,
    Text,
    UniqueConstraint,
    func,
    select,
    update,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.orm import Session as DbSession

from . import agents, counting, timing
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
FAULT_WORDS = timing.FAULT_WORDS   # the one set of plain names (timing.py)
WEEKS = 8
MAX_NOTE = 1000
NEVER_SET = "never"       # the form's version of an issue nobody has set yet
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


def _totals(db: DbSession, pid: str, start, end) -> Dict[Tuple[str, str], counting.Tally]:
    """{(stack, agent_ref): Tally} over the calls in the range."""
    out: Dict[Tuple[str, str], counting.Tally] = {}
    for row in counting.rows(db, pid, start=start, end=end):
        out.setdefault((row.stack, _ref(row.agent_id)), counting.Tally()).add(row)
    return out


def compute(db: DbSession, pid: str, *, start: Optional[dt.datetime] = None,
            end: Optional[dt.datetime] = None, now: Optional[dt.datetime] = None) -> Dict[str, Any]:
    """Every issue of the project, with its state. ``start``/``end`` limit the
    calls counted (end exclusive). Returns {"issues": [...], "truncated": bool,
    "totals": {(stack, agent key): Tally} over the range}. A fault is counted
    out of the calls where it could be measured (counting.py)."""
    now = now or m.utcnow()
    totals = _totals(db, pid, start, end)
    rows = list(counting.rows(db, pid, faulty_only=True, limit=MAX_FAULT_ROWS + 1))
    truncated = len(rows) > MAX_FAULT_ROWS
    by: Dict[str, Dict[str, Any]] = {}
    for row in rows[:MAX_FAULT_ROWS]:
        pk, stack, aid, ts, call_id = row.pk, row.stack, row.agent_id, row.ts, row.call_id
        ref = _ref(aid)
        seen: Dict[str, Dict[str, Any]] = {}
        for inc in row.incidents:
            if not isinstance(inc, dict):
                continue
            fault = timing.fault_of(inc)
            if not fault or fault not in row.found:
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
    key_fault = {v: k for k, v in timing.FAULT_KEYS.items()}
    issues = []
    for it in by.values():
        if not it["calls"]:
            continue
        tally = totals.get((it["stack"], it["agent_ref"])) or counting.Tally()
        ts_list = [c["ts"] for c in it["calls"]]
        full = key_fault[it["fault"]]
        it.update(
            n_calls=len(it["calls"]), measurable=max(tally.can[full], len(it["calls"])),
            unmeasured=tally.cannot(full),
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


def _base(request, ctx, user, db, **extra):
    return dict(user=user, ctx=ctx, project=ctx.project, org=ctx.org, section="issues",
                projects=user_projects(db, user), agent_name=agents.namer(request, db, ctx),
                **extra)


def _name_agents(issues_: List[Dict[str, Any]], namer) -> None:
    """Show each issue's agent by name, falling back to the id."""
    for i in issues_:
        i["agent_label"] = namer(i["agent_id"]) if i["agent_id"] else "No agent id"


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
    _name_agents(everything, agents.namer(request, db, ctx))
    shown = filter_sort(everything, state=state, agent=agent, fault=fault, sort=sort)
    seen_agents = sorted({(i["agent_ref"], i["agent_label"]) for i in everything},
                         key=lambda a: a[1].lower())
    tally = counting.Tally()
    for (_, ref), v in data["totals"].items():
        if not agent or ref == agent:
            tally.calls += v.calls
            tally.unreadable += v.unreadable
            for f in timing.FAULTS:
                tally.can[f] += v.can[f]
    key_fault = {v: k for k, v in timing.FAULT_KEYS.items()}
    for i in everything:
        if not agent or i["agent_ref"] == agent:
            tally.found[key_fault[i["fault"]]] += i["n_calls"]
    summary = [{"name": FAULT_WORDS[timing.FAULT_KEYS[f]], "text": counting.of_text(tally.found[f], tally.can[f]),
                "cannot": tally.cannot(f)} for f in timing.FAULTS]
    counts = {s: sum(1 for i in everything if i["state"] == s) for s in STATES}
    n_calls = db.scalar(select(func.count()).select_from(m.Call)
                        .where(m.Call.project_id == ctx.project.id)) or 0
    return render(request, "issues.html", **_base(
        request, ctx, user, db, rows=shown, total=len(everything), counts=counts, n_calls=n_calls,
        truncated=data["truncated"], summary=summary, n_range=tally.calls, unreadable=tally.unreadable,
        f={"state": state, "agent": agent, "fault": fault, "since": since if start else "",
           "until": until if end else "", "sort": sort},
        bad_dates=bool((since and not start) or (until and not _day(until))),
        states=STATES, sorts=SORTS, fault_words=FAULT_WORDS, agent_choices=seen_agents,
        list_calls=LIST_CALLS))


def _detail(request, ctx, user, db, it, *, status=200, error=None, saved=False, draft=None):
    calls = sorted(it["calls"], key=lambda c: c["ts"], reverse=True)
    _name_agents([it], agents.namer(request, db, ctx))
    return render(request, "issue.html", status, **_base(
        request, ctx, user, db, it=it, calls=calls[:DETAIL_CALLS], n_more=max(0, len(calls) - DETAIL_CALLS),
        states=STATES, error=error, saved=saved, draft=draft,
        seen=(draft or {}).get("seen") or (it["set_at"].isoformat() if it["set_at"] else NEVER_SET)))


@router.get("/p/{pid}/issues/{issue_id}")
def issue_detail(issue_id: str, request: Request, ctx: ProjectCtx = Depends(project_ctx),
                 user=Depends(require_user), db: DbSession = Depends(get_db)):
    it = _find(db, ctx, issue_id)
    return _detail(request, ctx, user, db, it, saved=request.query_params.get("saved") == "1")


def _store(db: DbSession, pid: str, key: str, seen: Optional[str], values: Dict[str, Any]) -> bool:
    """Write the state in one statement; False when ``seen`` is not the stored
    version any more. Without ``seen`` the last save wins."""
    where = [IssueState.project_id == pid, IssueState.issue_key == key]
    if seen and seen != NEVER_SET:
        try:
            where.append(IssueState.updated_at == dt.datetime.fromisoformat(seen))
        except ValueError:
            return False
    for _ in range(2):
        if seen != NEVER_SET and db.execute(update(IssueState).where(*where).values(**values)).rowcount:
            db.commit()
            return True
        if seen and seen != NEVER_SET:
            break
        try:
            db.add(IssueState(project_id=pid, issue_key=key, **values))
            db.commit()
            return True
        except IntegrityError:      # another person's first save landed in between
            db.rollback()
            if seen:
                break
    db.rollback()
    return False


@router.post("/p/{pid}/issues/{issue_id}", dependencies=[Depends(csrf_guard)])
def issue_set_state(issue_id: str, request: Request, state: str = Form(""), note: str = Form(""),
                    seen: Optional[str] = Form(None),
                    ctx: ProjectCtx = Depends(member_ctx), user=Depends(require_user),
                    db: DbSession = Depends(get_db)):
    """Save a state and note. ``seen`` is when the version the person was
    looking at was set ("never" when nobody had): a save on top of a newer one
    is refused and shown beside it, never written over it."""
    it = _find(db, ctx, issue_id)
    note = note.strip()
    if state not in STATES or len(note) > MAX_NOTE:
        return _detail(request, ctx, user, db, it, status=400, draft={"state": state, "note": note, "seen": seen},
                       error=f"Pick open, acknowledged or resolved. A note is at most {MAX_NOTE} characters.")
    if not _store(db, ctx.project.id, issue_id, seen,
                  dict(state=state, note=note or None, updated_by=user.id, updated_at=m.utcnow())):
        return _detail(request, ctx, user, db, _find(db, ctx, issue_id), status=409,
                       draft={"state": state, "note": note},
                       error="Someone else changed this issue while you had it open. Their version "
                             "is shown here and yours is still in the form. Save again to replace theirs.")
    return redirect(f"/p/{ctx.project.id}/issues/{issue_id}?saved=1")
