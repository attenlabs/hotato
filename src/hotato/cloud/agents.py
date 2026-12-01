"""Agents: the voice agents a project's calls come from, one row per platform
and agent id.

Rows come from three places, merged: the agents each saved connection's key
can see on its platform (Vapi assistants, Retell agents; see
``connections.list_agents``), the agent ids on the project's stored calls, and,
for a connection that yields neither, one row standing for the connection. Each
row carries its last call time, its calls in the last 7 days and its pass rate
over those calls: the average stability score (100 for a call with no critical
incident, 0 with one), the same measure as the Overview."""

from __future__ import annotations

import datetime as dt
from typing import Callable, Dict, List, Optional, Tuple

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session as DbSession

from . import connections
from . import db as m

NONE_REF = "-"  # the URL segment of calls that carry no agent id
RECENT = 50


def ref(agent_id: Optional[str]) -> str:
    return agent_id or NONE_REF


def stats(db: DbSession, pid: str, now: Optional[dt.datetime] = None,
          *, stack: Optional[str] = None, agent_id: Optional[str] = None,
          one: bool = False) -> Dict[Tuple[str, Optional[str]], dict]:
    """{(stack, agent_id): {"last_ts", "calls_7d", "pass_rate"}} over the
    project's calls; ``one`` narrows to the given stack and agent id (None
    meaning calls without one)."""
    now = now or m.utcnow()
    d7 = now - dt.timedelta(days=7)
    recent = m.Call.ts >= d7
    q = (select(m.Call.stack, m.Call.agent_id, func.max(m.Call.ts),
                func.sum(case((recent, 1), else_=0)),
                func.avg(case((recent, m.Call.score), else_=None)))
         .where(m.Call.project_id == pid)
         .group_by(m.Call.stack, m.Call.agent_id))
    if one:
        q = q.where(m.Call.stack == stack, m.Call.agent_id.is_(None) if agent_id is None
                    else m.Call.agent_id == agent_id)
    out = {}
    for st, aid, last, n7, avg in db.execute(q.limit(5000)):
        out[(st, aid)] = {"last_ts": last, "calls_7d": int(n7 or 0),
                          "pass_rate": (float(avg) / 100.0) if avg is not None else None}
    return out


def platform_agents(db: DbSession, vault, pid: str,
                    lister: Callable = connections.list_agents) -> Tuple[Dict[str, list], List[str]]:
    """({provider: [{"id", "name"}]}, notes) for each saved connection; a
    platform that cannot be listed adds a note and no rows."""
    found: Dict[str, list] = {}
    notes: List[str] = []
    for c in db.scalars(select(m.Connection).where(m.Connection.project_id == pid)
                        .order_by(m.Connection.provider)):
        label = connections.PROVIDERS.get(c.provider, c.provider)
        try:
            found[c.provider] = list(lister(c.provider, vault.decrypt(c.secret_enc)) or [])
        except ValueError as exc:
            found[c.provider] = []
            notes.append(f"{label} agents could not be listed: {exc}")
    return found, notes


def rows(db: DbSession, vault, pid: str, *, lister: Callable = connections.list_agents,
         now: Optional[dt.datetime] = None) -> Tuple[List[dict], List[str]]:
    """(agent rows, notes). A row: {"stack", "platform", "agent_id", "name",
    "ref", "last_ts", "calls_7d", "pass_rate", "connected"}. Newest call first,
    agents without calls after, by platform and name."""
    found, notes = platform_agents(db, vault, pid, lister)
    by: Dict[Tuple[str, Optional[str]], dict] = {}

    def row(stack: str, aid: Optional[str], name: str = "") -> dict:
        r = by.get((stack, aid))
        if r is None:
            r = by[(stack, aid)] = {
                "stack": stack, "platform": connections.PROVIDERS.get(stack, stack),
                "agent_id": aid, "name": name, "ref": ref(aid), "last_ts": None,
                "calls_7d": 0, "pass_rate": None, "connected": stack in found}
        if name and not r["name"]:
            r["name"] = name
        return r

    for provider, agents in found.items():
        for a in agents:
            row(provider, a["id"], a.get("name") or "")
    for (stack, aid), s in stats(db, pid, now).items():
        row(stack, aid).update(s)
    for provider in found:
        if not any(st == provider for st, _ in by):
            row(provider, None, f"{connections.PROVIDERS.get(provider, provider)} connection")
    out = sorted(by.values(), key=lambda r: (r["last_ts"] is None, r["platform"],
                                             (r["name"] or r["agent_id"] or "").lower()))
    with_calls = sorted((r for r in out if r["last_ts"] is not None),
                        key=lambda r: r["last_ts"], reverse=True)
    return with_calls + [r for r in out if r["last_ts"] is None], notes


def recent_calls(db: DbSession, pid: str, stack: str, agent_id: Optional[str],
                 limit: int = RECENT) -> List[m.Call]:
    who = m.Call.agent_id.is_(None) if agent_id is None else m.Call.agent_id == agent_id
    return list(db.scalars(select(m.Call).where(m.Call.project_id == pid, m.Call.stack == stack,
                                                who).order_by(m.Call.ts.desc()).limit(limit)))
