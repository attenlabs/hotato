"""Billing: the /billing page of an organisation."""

from __future__ import annotations

import datetime as dt
from typing import Optional
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session as DbSession

from . import db as m
from . import (
    plans,
    usage,
)
from .deps import (
    get_db,
    render,
    require_user,
    safe_href,
)
from .security import (
    checkout_ref,
)

router = APIRouter()


# -------------------------------------------------------------------- billing

BILLING_ROLES = ("owner", "admin")


def _billing_org(db: DbSession, user: m.User, org_id: str) -> m.Org:
    """The org whose billing the caller may see: the named one, else the caller's
    first org as owner. A member who is not an owner or admin gets 403."""
    q = (select(m.Org, m.Membership.role).join(m.Membership, m.Membership.org_id == m.Org.id)
         .where(m.Membership.user_id == user.id))
    rows = db.execute(q.where(m.Org.id == org_id) if org_id else q.order_by(m.Org.name)).all()
    if not rows:
        raise HTTPException(404, "not found")
    for org, role in rows:
        if role in BILLING_ROLES:
            return org
    raise HTTPException(403, "only an organisation owner can see billing")


def with_query(url: str, **params) -> str:
    """``url`` with ``params`` set in its query string (replacing any same-named
    keys already there), URL-encoded."""
    p = urlsplit(url)
    q = [kv for kv in parse_qsl(p.query, keep_blank_values=True) if kv[0] not in params]
    q += list(params.items())
    return urlunsplit((p.scheme, p.netloc, p.path, urlencode(q), p.fragment))


def contact_href(settings, subject: str) -> Optional[str]:
    """The billing URL, else a mailto to the billing email, else None."""
    if safe_href(settings.billing_url):
        return settings.billing_url
    if "@" in settings.billing_email:
        return "mailto:" + quote(settings.billing_email, safe="@") + "?subject=" + quote(subject)
    return None


def upgrade_href(settings, plan_key: str, org: m.Org, email: str) -> Optional[str]:
    """Where an Upgrade button goes: the plan's Stripe Payment Link carrying the
    signed org reference (security.checkout_ref: the buyer can edit it, so the
    operator API checks the signature) and the owner's email; else contact_href.
    None = the page shows no button rather than a dead one."""
    link = {"pro": settings.checkout_pro, "team": settings.checkout_team}.get(plan_key, "")
    if safe_href(link):
        return with_query(link, client_reference_id=checkout_ref(settings.secret, org.id),
                          prefilled_email=email)
    return contact_href(settings, f"Upgrade {org.name} to {plans.PLANS[plan_key].name}")


@router.get("/billing")
def billing(request: Request, org: str = "", user=Depends(require_user),
            db: DbSession = Depends(get_db)):
    st = request.app.state.settings
    if not st.plans:
        raise HTTPException(404, "not found")
    o = _billing_org(db, user, org)
    bill = db.get(m.OrgBilling, o.id)
    plan = plans.get(bill.plan) if bill is not None else None
    period = usage.current_period()
    used = usage.usage_for(db, o.id, period)
    over = usage.overage(plan, used) if plan else dict.fromkeys(plans.METRICS, 0)
    meters = [{"metric": k, "label": plans.METRIC_LABELS[k], "used": used[k],
               "limit": plan.limit(k) if plan else None, "over": over[k],
               "rate": plans.OVERAGE_USD[k]} for k in plans.METRICS]
    upgrades = [{"plan": plans.PLANS[k], "current": plan is not None and plan.key == k,
                 "href": upgrade_href(st, k, o, user.email)} for k in plans.UPGRADES]
    seats = db.scalar(select(func.count()).select_from(m.Membership).where(
        m.Membership.org_id == o.id)) or 0
    first = db.scalar(select(m.Project).where(m.Project.org_id == o.id)
                      .order_by(m.Project.created_at))
    return render(request, "billing.html", user=user, billing_org=o, bill=bill, plan=plan,
                  period=period, period_last=period.end - dt.timedelta(days=1), meters=meters,
                  seats=seats, upgrades=upgrades, first_project=first, rates=plans.OVERAGE_USD,
                  portal=safe_href(st.billing_portal_url),
                  contact=contact_href(st, f"Enterprise plan for {o.name}"))
