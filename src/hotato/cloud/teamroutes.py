"""Team: API tokens, members and invites (the forms on the settings page)."""

from __future__ import annotations

import datetime as dt

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session as DbSession

from . import db as m
from . import (
    usage,
)
from .deps import (
    ROLES,
    TOKEN_SCOPES,
    ProjectCtx,
    csrf_guard,
    get_db,
    owner_ctx,
    redirect,
    render,
    require_user,
    revoke_sessions,
    token_scopes,
)
from .security import (
    TOKEN_PREFIX,
    new_secret_token,
    sha256_hex,
)
from .settingsroutes import _settings_ctx

router = APIRouter()


TOKEN_EXPIRY_DAYS = (30, 90, 365)   # the choices; blank = never expires
ROTATE_OVERLAP_HOURS = 24


def _new_token(db: DbSession, project_id: str, name: str, scopes, expires_at, user_id):
    raw = new_secret_token(TOKEN_PREFIX)
    tok = m.ApiToken(project_id=project_id, name=(name.strip() or "token")[:100],
                     token_hash=sha256_hex(raw), hint=raw[:8], scopes=",".join(scopes),
                     expires_at=expires_at, created_by=user_id)
    db.add(tok)
    db.flush()
    return raw, tok


@router.post("/p/{pid}/settings/tokens", dependencies=[Depends(csrf_guard)])
async def token_create(request: Request, ctx: ProjectCtx = Depends(owner_ctx),
                       user=Depends(require_user), db: DbSession = Depends(get_db)):
    """A token with the scopes ticked (ingest and read when none are sent, as
    before scopes existed) and an optional expiry in days."""
    form = await request.form()
    scopes = [s for s in TOKEN_SCOPES if s in form.getlist("scope")] or ["ingest", "read"]
    days = str(form.get("expires_days") or "").strip()
    if days and (not days.isdigit() or int(days) not in TOKEN_EXPIRY_DAYS):
        raise HTTPException(400, "expires_days: 30, 90, 365 or blank")
    exp = m.utcnow() + dt.timedelta(days=int(days)) if days else None
    raw, _tok = _new_token(db, ctx.project.id, str(form.get("name") or ""), scopes, exp, user.id)
    db.commit()
    c = _settings_ctx(request, ctx, user, db)
    c["new_token"] = raw
    return render(request, "settings.html", **c)


@router.post("/p/{pid}/settings/tokens/{tok_id}/rotate", dependencies=[Depends(csrf_guard)])
def token_rotate(tok_id: str, request: Request, ctx: ProjectCtx = Depends(owner_ctx),
                 user=Depends(require_user), db: DbSession = Depends(get_db)):
    """A new token with the same name, scopes and lifetime; the old one keeps
    working for ROTATE_OVERLAP_HOURS so senders can switch without a gap."""
    old = db.scalar(select(m.ApiToken).where(m.ApiToken.id == tok_id,
                                             m.ApiToken.project_id == ctx.project.id,
                                             m.ApiToken.revoked_at.is_(None)))
    now = m.utcnow()
    if old is None or (old.expires_at is not None and old.expires_at <= now):
        raise HTTPException(404, "not found")
    if old.rotated_to:
        raise HTTPException(409, "this token was already rotated; rotate its successor")
    life = (old.expires_at - old.created_at) if old.expires_at else None
    raw, new = _new_token(db, ctx.project.id, old.name, token_scopes(old),
                          now + life if life else None, user.id)
    overlap = now + dt.timedelta(hours=ROTATE_OVERLAP_HOURS)
    old.expires_at = min(old.expires_at, overlap) if old.expires_at else overlap
    old.rotated_to = new.id
    db.commit()
    c = _settings_ctx(request, ctx, user, db)
    c["new_token"] = raw
    return render(request, "settings.html", **c)


@router.post("/p/{pid}/settings/tokens/{tok_id}/revoke", dependencies=[Depends(csrf_guard)])
def token_revoke(tok_id: str, ctx: ProjectCtx = Depends(owner_ctx), db: DbSession = Depends(get_db)):
    t = db.scalar(select(m.ApiToken).where(m.ApiToken.id == tok_id,
                                           m.ApiToken.project_id == ctx.project.id))
    if t is None:
        raise HTTPException(404, "not found")
    t.revoked_at = t.revoked_at or m.utcnow()
    db.commit()
    return redirect(f"/p/{ctx.project.id}/settings")


@router.post("/p/{pid}/settings/invites", dependencies=[Depends(csrf_guard)])
def invite_create(request: Request, role: str = Form("member"), ctx: ProjectCtx = Depends(owner_ctx),
                  user=Depends(require_user), db: DbSession = Depends(get_db)):
    if role not in ROLES:
        raise HTTPException(400, "role must be owner, member, viewer or auditor")
    usage.enforce_seat(request, db, ctx.org.id)
    raw = new_secret_token()
    db.add(m.Invite(org_id=ctx.org.id, token_hash=sha256_hex(raw), role=role, created_by=user.id,
                    expires_at=m.utcnow() + dt.timedelta(days=7)))
    db.commit()
    c = _settings_ctx(request, ctx, user, db)
    c["invite_link"] = f"{c['base_url']}/invite/{raw}"
    return render(request, "settings.html", **c)


@router.post("/p/{pid}/settings/members/{member_user_id}/remove", dependencies=[Depends(csrf_guard)])
def member_remove(member_user_id: str, request: Request, ctx: ProjectCtx = Depends(owner_ctx),
                  user=Depends(require_user), db: DbSession = Depends(get_db)):
    mem = db.scalar(select(m.Membership).where(m.Membership.org_id == ctx.org.id,
                                               m.Membership.user_id == member_user_id))
    if mem is None:
        raise HTTPException(404, "not found")
    owners = db.scalar(select(func.count()).select_from(m.Membership).where(
        m.Membership.org_id == ctx.org.id, m.Membership.role == "owner")) or 0
    if mem.role == "owner" and owners <= 1:
        c = _settings_ctx(request, ctx, user, db)
        c["error"] = "An organisation needs at least one owner."
        return render(request, "settings.html", 400, **c)
    db.delete(mem)
    db.query(m.ProjectRole).filter(
        m.ProjectRole.user_id == member_user_id,
        m.ProjectRole.project_id.in_(select(m.Project.id).where(m.Project.org_id == ctx.org.id))
    ).delete(synchronize_session=False)
    db.commit()
    revoke_sessions(db, member_user_id)
    return redirect(f"/p/{ctx.project.id}/settings" if member_user_id != user.id else "/login")
