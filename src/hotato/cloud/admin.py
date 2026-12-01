"""Operator API for running the app as a hosted service: create a tenant when a
subscription starts, suspend or restore it as billing changes, and read usage
for metering. Bearer-token auth (HOTATO_CLOUD_ADMIN_TOKEN); with no token set
every route here answers 404, so a self-hosted install has no such surface.

Every tenant gets the same app a self-hoster runs. A plan (plans.py) sets monthly
usage allowances, enforced only when the operator turns plans on
(HOTATO_CLOUD_PLANS); POST /orgs/{org_id}/plan links a subscription to a
self-serve organisation and upgrades it in place.
"""

from __future__ import annotations

import datetime as dt
import hmac
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session as DbSession

from . import db as m
from . import plans, usage
from .deps import get_db
from .security import checkout_ref_ok, new_secret_token, sha256_hex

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


def _plan(v) -> str:
    if not plans.is_plan(v):
        raise HTTPException(422, f"plan must be one of {', '.join(plans.PLANS)}")
    return v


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
    project and a single-use owner invite; later calls only update billing fields.
    ``plan`` is optional: a new tenant without one starts on Free, an existing one
    keeps its plan."""
    b = await _body(request)
    ext = str(b.get("external_id") or "").strip()[:200]
    if not ext:
        raise HTTPException(422, "external_id is required")
    status = _status(b.get("status"))
    plan = _plan(b["plan"]) if "plan" in b else None
    row = db.scalar(select(m.OrgBilling).where(m.OrgBilling.external_id == ext))
    created, invite = False, None
    if row is None:
        name = (str(b.get("org_name") or "").strip() or str(b.get("email") or "").strip()
                or "Hosted team")[:200]
        org = m.Org(name=name)
        db.add(org)
        db.flush()
        db.add(m.Project(org_id=org.id, name="Default"))
        row = m.OrgBilling(org_id=org.id, external_id=ext, plan=plans.DEFAULT_PLAN)
        db.add(row)
        invite = _owner_invite(db, org.id)
        created = True
    row.customer_id = (str(b["customer_id"])[:200] if b.get("customer_id") else row.customer_id)
    row.status = status
    if plan is not None:
        row.plan = plan
    if "period_start" in b:
        row.period_start = _ts(b.get("period_start"))
    if "period_end" in b:
        row.period_end = _ts(b.get("period_end"))
    row.updated_at = m.utcnow()
    db.commit()
    return {"ok": True, "created": created, "org_id": row.org_id, "status": row.status,
            "plan": row.plan, "invite_path": invite}


@router.post("/tenants/{external_id}/status", dependencies=[Depends(require_admin)])
async def set_status(external_id: str, request: Request, db: DbSession = Depends(get_db)):
    b = await _body(request)
    row = _bill(db, external_id)
    row.status = _status(b.get("status"))
    if "plan" in b:
        row.plan = _plan(b["plan"])
    if "period_start" in b:
        row.period_start = _ts(b.get("period_start"))
    if "period_end" in b:
        row.period_end = _ts(b.get("period_end"))
    row.updated_at = m.utcnow()
    db.commit()
    return {"ok": True, "org_id": row.org_id, "status": row.status, "plan": row.plan}


@router.post("/orgs/{org_id}/plan", dependencies=[Depends(require_admin)])
async def set_org_plan(org_id: str, request: Request, db: DbSession = Depends(get_db)):
    """Link a Stripe subscription (external_id) and customer to an existing
    organisation, self-serve or not, and set its plan: an org that pays is upgraded
    in place. external_id is required unless the org already has a billing row.

    ``ref``, when present, is the client_reference_id a checkout carried (the billing
    webhook always forwards it): it must be the reference the app signed for this
    org (security.checkout_ref), else 403 and nothing changes. A buyer can edit the
    Payment Link URL, so an unsigned org id never binds a subscription to an org.
    Without ``ref`` (the operator calling with the admin token) nothing is checked."""
    b = await _body(request)
    if "ref" in b and not checkout_ref_ok(request.app.state.settings.secret, org_id,
                                          b.get("ref")):
        raise HTTPException(403, "the checkout reference is not signed for this organisation")
    if db.get(m.Org, org_id) is None:
        raise HTTPException(404, "no organisation with that id")
    plan = _plan(b.get("plan"))
    ext = str(b.get("external_id") or "").strip()[:200]
    row = db.get(m.OrgBilling, org_id)
    if ext:
        other = db.scalar(select(m.OrgBilling).where(m.OrgBilling.external_id == ext))
        if other is not None and other.org_id != org_id:
            raise HTTPException(409, "that external id belongs to another organisation")
    elif row is None:
        raise HTTPException(422, "external_id is required for an organisation with no billing row")
    # The org id this acts on comes from client_reference_id, which a buyer can edit
    # in the Payment Link URL: an org already linked to a Stripe customer only takes
    # a subscription from that same customer, so nobody can relink someone else's org.
    cust = str(b.get("customer_id") or "").strip()[:200]
    if row is not None and row.customer_id:
        if cust and cust != row.customer_id:
            raise HTTPException(409, "that organisation is linked to a different customer")
        if not cust and ext and ext != row.external_id:
            raise HTTPException(409, "a new subscription for a linked organisation needs "
                                     "its customer_id")
    if row is None:
        row = m.OrgBilling(org_id=org_id, external_id=ext, status="active")
        db.add(row)
    elif ext:
        row.external_id = ext
    if cust:
        row.customer_id = cust
    row.plan = plan
    row.updated_at = m.utcnow()
    db.commit()
    return {"ok": True, "org_id": org_id, "plan": row.plan, "external_id": row.external_id,
            "customer_id": row.customer_id, "status": row.status}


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
    (period_start <= first_seen_at < period_end). The metering job reads this.

    ``usage`` is this calendar month's plan usage (the period plans count in, given
    as ``usage_period``) and ``overage`` the part past the plan's allowance.
    ``self_serve`` marks an org from signup with no subscription linked yet."""
    out = []
    month = usage.current_period()
    for row in db.scalars(select(m.OrgBilling).order_by(m.OrgBilling.external_id)):
        n = None
        if row.period_start and row.period_end:
            n = db.scalar(select(func.count()).select_from(m.CallUsage).where(
                m.CallUsage.org_id == row.org_id,
                m.CallUsage.first_seen_at >= row.period_start,
                m.CallUsage.first_seen_at < row.period_end)) or 0
        used = usage.usage_for(db, row.org_id, month)
        out.append({"external_id": row.external_id, "org_id": row.org_id,
                    "customer_id": row.customer_id, "status": row.status,
                    "period_start": _iso(row.period_start), "period_end": _iso(row.period_end),
                    "calls_in_period": n, "plan": row.plan,
                    "self_serve": row.external_id.startswith(m.SELF_SERVE_PREFIX),
                    "usage": used, "overage": usage.overage(plans.get(row.plan), used),
                    "usage_period": {"start": _iso(month.start), "end": _iso(month.end)}})
    return {"ok": True, "tenants": out}
