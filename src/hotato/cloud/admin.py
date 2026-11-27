"""Operator API for running the app as a hosted service: create a tenant when a
subscription starts, suspend or restore it as billing changes, and read usage
for metering. Bearer-token auth (HOTATO_CLOUD_ADMIN_TOKEN); with no token set
every route here answers 404, so a self-hosted install has no such surface.

Nothing here gates a feature: a tenant gets the same app a self-hoster runs.
"""

from __future__ import annotations

import datetime as dt
import hmac
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session as DbSession

from . import db as m
from .deps import get_db
from .security import new_secret_token, sha256_hex

router = APIRouter(prefix="/api/admin/v1")

STATUSES = ("active", "suspended")
INVITE_DAYS = 14


def require_admin(request: Request) -> None:
    want = request.app.state.settings.admin_token
    if not want:
        raise HTTPException(404, "not found")
    got = request.headers.get("authorization", "")
    if not (got.lower().startswith("bearer ") and hmac.compare_digest(got[7:].strip(), want)):
        raise HTTPException(401, "invalid admin token", headers={"WWW-Authenticate": "Bearer"})


def _ts(v) -> Optional[dt.datetime]:
    """Unix seconds or ISO 8601 -> naive UTC (the app's convention); None stays None."""
    if v in (None, ""):
        return None
    if isinstance(v, (int, float)):
        return dt.datetime.fromtimestamp(v, dt.timezone.utc).replace(tzinfo=None)
    t = dt.datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    return t.astimezone(dt.timezone.utc).replace(tzinfo=None) if t.tzinfo else t


def _iso(t: Optional[dt.datetime]) -> Optional[str]:
    return t.replace(tzinfo=dt.timezone.utc).isoformat() if t else None


def _status(v) -> str:
    s = str(v or "active")
    if s not in STATUSES:
        raise HTTPException(422, f"status must be one of {', '.join(STATUSES)}")
    return s


def _owner_invite(db: DbSession, org_id: str) -> str:
    raw = new_secret_token()
    db.add(m.Invite(org_id=org_id, token_hash=sha256_hex(raw), role="owner", created_by="billing",
                    expires_at=m.utcnow() + dt.timedelta(days=INVITE_DAYS)))
    return f"/invite/{raw}"


def _bill(db: DbSession, external_id: str) -> m.OrgBilling:
    row = db.scalar(select(m.OrgBilling).where(m.OrgBilling.external_id == external_id))
    if row is None:
        raise HTTPException(404, "no tenant with that external id")
    return row


async def _body(request: Request) -> dict:
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(400, "body is not valid JSON")
    if not isinstance(body, dict):
        raise HTTPException(400, "body must be a JSON object")
    return body


@router.post("/tenants", dependencies=[Depends(require_admin)])
async def provision(request: Request, db: DbSession = Depends(get_db)):
    """Idempotent on external_id: the first call creates the organisation, a Default
    project and a single-use owner invite; later calls only update billing fields."""
    b = await _body(request)
    ext = str(b.get("external_id") or "").strip()[:200]
    if not ext:
        raise HTTPException(422, "external_id is required")
    status = _status(b.get("status"))
    row = db.scalar(select(m.OrgBilling).where(m.OrgBilling.external_id == ext))
    created, invite = False, None
    if row is None:
        name = (str(b.get("org_name") or "").strip() or str(b.get("email") or "").strip()
                or "Hosted team")[:200]
        org = m.Org(name=name)
        db.add(org)
        db.flush()
        db.add(m.Project(org_id=org.id, name="Default"))
        row = m.OrgBilling(org_id=org.id, external_id=ext)
        db.add(row)
        invite = _owner_invite(db, org.id)
        created = True
    row.customer_id = (str(b["customer_id"])[:200] if b.get("customer_id") else row.customer_id)
    row.status = status
    if "period_start" in b:
        row.period_start = _ts(b.get("period_start"))
    if "period_end" in b:
        row.period_end = _ts(b.get("period_end"))
    row.updated_at = m.utcnow()
    db.commit()
    return {"ok": True, "created": created, "org_id": row.org_id, "status": row.status,
            "invite_path": invite}


@router.post("/tenants/{external_id}/status", dependencies=[Depends(require_admin)])
async def set_status(external_id: str, request: Request, db: DbSession = Depends(get_db)):
    b = await _body(request)
    row = _bill(db, external_id)
    row.status = _status(b.get("status"))
    if "period_start" in b:
        row.period_start = _ts(b.get("period_start"))
    if "period_end" in b:
        row.period_end = _ts(b.get("period_end"))
    row.updated_at = m.utcnow()
    db.commit()
    return {"ok": True, "org_id": row.org_id, "status": row.status}


@router.post("/tenants/{external_id}/invite", dependencies=[Depends(require_admin)])
def reissue_invite(external_id: str, db: DbSession = Depends(get_db)):
    """A fresh single-use owner invite, for a buyer who lost the first link."""
    row = _bill(db, external_id)
    path = _owner_invite(db, row.org_id)
    db.commit()
    return {"ok": True, "org_id": row.org_id, "invite_path": path}


@router.get("/tenants", dependencies=[Depends(require_admin)])
def tenants(db: DbSession = Depends(get_db)):
    """Every hosted tenant with the calls first seen inside its current billing period
    (period_start <= first_seen_at < period_end). The metering job reads this."""
    out = []
    for row in db.scalars(select(m.OrgBilling).order_by(m.OrgBilling.external_id)):
        n = None
        if row.period_start and row.period_end:
            n = db.scalar(select(func.count()).select_from(m.CallUsage).where(
                m.CallUsage.org_id == row.org_id,
                m.CallUsage.first_seen_at >= row.period_start,
                m.CallUsage.first_seen_at < row.period_end)) or 0
        out.append({"external_id": row.external_id, "org_id": row.org_id,
                    "customer_id": row.customer_id, "status": row.status,
                    "period_start": _iso(row.period_start), "period_end": _iso(row.period_end),
                    "calls_in_period": n})
    return {"ok": True, "tenants": out}
