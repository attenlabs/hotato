"""The public demo workspace: ``/demo`` opens the organisation named by
``HOTATO_CLOUD_DEMO_ORG`` read-only, with no account.

A demo session is a signed cookie (``deps.DEMO_COOKIE``), so opening the demo
writes no row. It acts as the demo account (``deps.DEMO_EMAIL``), a viewer whose
only membership is the demo org, so every page reaches the demo org's data
through the same membership checks as any other visitor. Nothing a demo session
sends other than a read gets past ``deps.refuse_demo_writes``. The demo org and
its data come from ``python -m hotato.cloud.demoseed`` (``demoseed.py``).
"""

from __future__ import annotations

import hashlib
import re
import time
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session as DbSession

from . import db as m
from .deps import DEMO_COOKIE, DEMO_EMAIL, get_db, redirect, set_cookie

router = APIRouter()
DEMO_HOURS = 12
NOT_SET_UP = "The demo workspace is not set up on this server."
# Not an argon2 hash. The managed viewer has no password sign-in.
NO_PASSWORD = "!demo-account-has-no-password"


def did(org_id: str, *parts: str) -> str:
    """Stable ids shared by demo provisioning and the viewer checks."""
    return hashlib.sha256("|".join(("hotato-demo", org_id) + parts).encode()).hexdigest()[:24]


DEMO_USER_ID = did("", "account")


def dedicated(db: DbSession, org: m.Org) -> bool:
    """A pre-provisioned org with no members, or just the seeded viewer."""
    if org.delete_after is not None:
        return False
    members = db.execute(select(m.Membership.id, m.Membership.user_id, m.Membership.role)
                         .where(m.Membership.org_id == org.id).limit(2)).all()
    return not members or members == [(did(org.id, "membership"), DEMO_USER_ID, "viewer")]


def slug(name: str) -> str:
    """An org name as a slug: lowercase, every run of other characters one dash."""
    return re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")


def resolve_org(db: DbSession, ref: str) -> Optional[m.Org]:
    """The dedicated org with id ``ref``, else the seeded demo matching its slug.

    A slug only ever names an org the demo account already belongs to (a
    membership the seeder alone grants): org names are chosen at signup, so a
    customer org whose name happens to slug to ``ref`` is never matched, never
    seeded and never opened by /demo. Adopting an existing org takes its id."""
    ref = (ref or "").strip()
    if not ref:
        return None
    org = db.get(m.Org, ref)
    if org is not None:
        return org if dedicated(db, org) else None
    user = demo_account(db)
    if user is None:
        return None
    want = slug(ref)
    for o in db.scalars(select(m.Org).join(m.Membership, m.Membership.org_id == m.Org.id)
                        .where(m.Membership.user_id == user.id)
                        .order_by(m.Org.created_at, m.Org.id)):
        if slug(o.name) == want and dedicated(db, o):
            return o
    return None


def demo_account(db: DbSession) -> Optional[m.User]:
    return db.scalar(select(m.User).where(m.User.id == DEMO_USER_ID,
                                          m.User.email == DEMO_EMAIL,
                                          m.User.pw_hash == NO_PASSWORD))


def viewer(db: DbSession, org: Optional[m.Org]) -> Optional[m.User]:
    """Check the viewer's sole membership against the resolved workspace."""
    if org is None:
        return None
    orgs = db.scalars(select(m.Membership.org_id)
                      .where(m.Membership.user_id == DEMO_USER_ID).limit(2)).all()
    return demo_account(db) if orgs == [org.id] else None


def landing(db: DbSession, ref: str) -> Optional[str]:
    """The path a new demo session opens on (the demo org's first project), or
    None when the demo org, the demo account or its membership is missing."""
    org = resolve_org(db, ref)
    if org is None or viewer(db, org) is None:
        return None
    first = db.scalar(select(m.Project).where(m.Project.org_id == org.id)
                      .order_by(m.Project.created_at, m.Project.name))
    return f"/p/{first.id}/" if first is not None else None


@router.get("/demo")
def demo_start(request: Request, db: DbSession = Depends(get_db)):
    """Start a read-only demo session and open the demo workspace."""
    st = request.app.state
    if not st.settings.demo_org:
        raise HTTPException(404, "not found")
    path = landing(db, st.settings.demo_org)
    if path is None:
        raise HTTPException(404, NOT_SET_UP)
    resp = redirect(path)
    seconds = DEMO_HOURS * 3600
    set_cookie(request, resp, DEMO_COOKIE, st.vault.demo_token(int(time.time()) + seconds),
               max_age=seconds)
    return resp
