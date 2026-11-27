"""Stripe event handling, framework-free: verified event in, store writes and hosted
calls out. Idempotent on event id. Any HTTP front end (Cloud Run service) calls
handle_request(); it returns (http_status, json_body).

State (STATE_BUCKET, or STATE_DIR locally):
  billing/events/<evt>.json          one per event id: processing | done | failed
  billing/orders/<checkout id>.json  one per paid checkout (sprint or hosted)
  billing/subscriptions/<sub>.json   latest subscription snapshot (newest event wins)

Write mode: DRY_RUN=1 (default) records everything and calls nothing outside the
bucket (no hosted provisioning); DRY_RUN=0 is live. Kill switch: flags/billing-kill
-> 503 so Stripe retries once the flag is cleared; nothing is recorded.

Which checkout is a proof sprint: SPRINT_PRICE_ID (comma-separated Stripe price ids) must be
set, and the session's line-item price, or its metadata price_id with offer=sprint (set on
the Payment Link; Stripe copies it to each session), must be one of them. Unset fails closed:
no sprint order is created. Any other one-time checkout creates nothing and is logged.
"""
import datetime as dt
import json
import os
import re

import common
from billing import stripe_sig

KILL_KEY = "flags/billing-kill"
SESSION_RE = re.compile(r"^cs_(test|live)_[A-Za-z0-9]{10,200}$")
ACTIVE = {"active", "trialing", "past_due"}  # past_due keeps access while Stripe retries the card
STALE_PROCESSING_S = 600


class Exists(Exception):
    pass


def now():
    return dt.datetime.now(dt.timezone.utc)


def live():
    return os.environ.get("DRY_RUN", "1").strip() == "0"


def create_once(store, key, obj):
    """Create key only when absent (GCS generation 0 precondition / local file lock)."""
    def fn(old):
        if old is not None:
            raise Exists(key)
        return json.dumps(obj, indent=2, sort_keys=True).encode()
    store.update_bytes(key, fn)


def sprint_prices():
    return {p.strip() for p in os.environ.get("SPRINT_PRICE_ID", "").split(",") if p.strip()}


def line_item_prices(session):
    out = set()
    for item in ((session.get("line_items") or {}).get("data") or []):
        price = item.get("price")
        pid = price.get("id") if isinstance(price, dict) else price
        if pid:
            out.add(pid)
    return out


def offer_of(session):
    """"hosted" for a subscription checkout; "sprint" for a one-time checkout carrying a
    configured sprint price; None for anything else (and for every one-time checkout while
    SPRINT_PRICE_ID is unset)."""
    if session.get("mode") == "subscription":
        return "hosted"
    prices = sprint_prices()
    if not prices:
        return None
    md = session.get("metadata") or {}
    if line_item_prices(session) & prices:
        return "sprint"
    if md.get("offer") == "sprint" and md.get("price_id") in prices:
        return "sprint"
    return None


def period_of(sub):
    """current_period_start/end: on the subscription in older API versions, on its items in newer."""
    s, e = sub.get("current_period_start"), sub.get("current_period_end")
    if s is None:
        items = ((sub.get("items") or {}).get("data") or [{}])
        s, e = items[0].get("current_period_start"), items[0].get("current_period_end")
    return s, e


def hosted_status(stripe_status, deleted=False):
    return "active" if (not deleted and stripe_status in ACTIVE) else "suspended"


class Handler:
    def __init__(self, store, hosted=None):
        self.store = store
        self.hosted = hosted  # billing.hosted.HostedAdmin or None (not deployed)

    # ---- entry point ------------------------------------------------------
    def handle_request(self, payload, sig_header, secrets):
        if self.store.exists(KILL_KEY):
            return 503, {"ok": False, "error": "billing paused (kill switch)"}
        try:
            event = stripe_sig.verify(payload, sig_header, secrets)
        except stripe_sig.SignatureError as exc:
            return 400, {"ok": False, "error": str(exc)}
        return self.handle(event)

    def handle(self, event):
        eid = str(event.get("id") or "")
        if not eid.startswith("evt_"):
            return 400, {"ok": False, "error": "event has no id"}
        key = f"billing/events/{eid}.json"
        rec = {"type": event.get("type"), "status": "processing", "received": now().isoformat(),
               "livemode": bool(event.get("livemode"))}
        try:
            create_once(self.store, key, rec)
        except Exists:
            prev = self.store.get_json(key) or {}
            if prev.get("status") == "done":
                return 200, {"ok": True, "duplicate": True}
            age = (now() - dt.datetime.fromisoformat(prev.get("received"))).total_seconds() \
                if prev.get("received") else STALE_PROCESSING_S + 1
            if prev.get("status") == "processing" and age < STALE_PROCESSING_S:
                return 409, {"ok": False, "error": "event is being processed"}
            self.store.put_json(key, rec)  # failed or stuck: process again
        try:
            result = self.dispatch(event)
        except Exception as exc:  # Stripe retries a non-2xx; the record says why
            rec.update(status="failed", error=f"{type(exc).__name__}: {exc}"[:500])
            self.store.put_json(key, rec)
            return 500, {"ok": False, "error": "processing failed; Stripe will retry"}
        rec.update(status="done", result=result, done=now().isoformat())
        self.store.put_json(key, rec)
        return 200, {"ok": True, "result": result}

    def dispatch(self, event):
        typ, obj = event.get("type"), ((event.get("data") or {}).get("object") or {})
        if typ in ("checkout.session.completed", "checkout.session.async_payment_succeeded"):
            return self.checkout(obj)
        if typ in ("customer.subscription.created", "customer.subscription.updated",
                   "customer.subscription.deleted"):
            return self.subscription(obj, event.get("created") or 0,
                                     deleted=typ.endswith(".deleted"))
        return {"ignored": typ}

    # ---- checkout ----------------------------------------------------------
    def checkout(self, s):
        sid = str(s.get("id") or "")
        if not SESSION_RE.match(sid):
            raise ValueError("checkout session id has an unexpected shape")
        if s.get("payment_status") not in ("paid", "no_payment_required"):
            return {"waiting_for_payment": sid}  # async methods: the succeeded event follows
        cd = s.get("customer_details") or {}
        offer = offer_of(s)
        if offer is None:
            if not sprint_prices():
                common.alert("sprint_price_unset", "ERROR",
                             f"checkout {sid} paid, but SPRINT_PRICE_ID is not set: no order created")
            else:
                common.alert("checkout_not_sprint", "WARNING",
                             f"checkout {sid} paid for a price that is not the sprint price: no order created")
            return {"ignored_checkout": sid}
        order = {"session_id": sid, "offer": offer, "email": cd.get("email"),
                 "name": cd.get("name"), "customer": s.get("customer"),
                 "amount_total": s.get("amount_total"), "currency": s.get("currency"),
                 "livemode": bool(s.get("livemode")), "created": now().isoformat(),
                 "dry_run": not live()}
        if offer == "sprint":
            # the upload location is the prefix orders/<id>/uploads/ in the sprint bucket;
            # the buyer's page asks /orders/<id>/uploads for a signed URL per file
            order.update(status="awaiting_upload", upload_prefix=f"orders/{sid}/uploads/")
        else:
            order.update(status="pending_provision", subscription=s.get("subscription"))
        key = f"billing/orders/{sid}.json"
        try:
            create_once(self.store, key, order)
        except Exists:
            order = self.store.get_json(key)
        if offer == "hosted" and order.get("status") == "pending_provision":
            order = self.provision(key, order)
        return {"order": sid, "offer": offer, "status": order.get("status")}

    def provision(self, key, order):
        sub = order.get("subscription")
        if not sub:
            raise ValueError("hosted checkout carries no subscription id")
        snap = self.store.get_json(f"billing/subscriptions/{sub}.json") or {}
        if not (self.hosted and live()):
            return order  # stays pending_provision; the next subscription event or a replay retries
        res = self.hosted.provision({
            "external_id": sub, "email": order.get("email"),
            "org_name": order.get("name") or order.get("email"),
            "customer_id": order.get("customer") or snap.get("customer"),
            "status": snap.get("hosted_status", "active"),
            "period_start": snap.get("period_start"), "period_end": snap.get("period_end")})
        order.update(status="provisioned", org_id=res.get("org_id"),
                     invite_path=res.get("invite_path") or order.get("invite_path"),
                     provisioned=now().isoformat())
        self.store.put_json(key, order)
        self.store.update_json(f"billing/subscriptions/{sub}.json",
                               lambda o: {**o, "order": order["session_id"]}, default={})
        return order

    # ---- subscriptions -----------------------------------------------------
    def subscription(self, sub, created, deleted=False):
        sid = str(sub.get("id") or "")
        if not sid.startswith("sub_"):
            raise ValueError("subscription id has an unexpected shape")
        start, end = period_of(sub)
        status = hosted_status(sub.get("status"), deleted)
        key = f"billing/subscriptions/{sid}.json"
        stale = {"v": False}

        def upd(o):
            if o.get("event_created", 0) > created:
                stale["v"] = True  # an older event arrived late: keep the newer state
                return o
            return {**o, "stripe_status": "deleted" if deleted else sub.get("status"),
                    "hosted_status": status, "customer": sub.get("customer"),
                    "period_start": start, "period_end": end, "event_created": created}
        snap = self.store.update_json(key, upd, default={})
        if stale["v"]:
            return {"subscription": sid, "stale": True}
        order_id = snap.get("order")
        if order_id and self.hosted and live():
            self.hosted.set_status(sid, {"status": status, "period_start": start,
                                         "period_end": end})
            return {"subscription": sid, "hosted_status": status, "applied": True}
        if not order_id:  # checkout not seen or not provisioned yet: retry provisioning if pending
            for k in self.store.list_keys("billing/orders/"):
                o = self.store.get_json(k) or {}
                if o.get("subscription") == sid and o.get("status") == "pending_provision":
                    self.provision(k, o)
                    break
        return {"subscription": sid, "hosted_status": status, "applied": False}


def order_view(store, session_id):
    """What the buyer's order page shows; None for an unknown or malformed id."""
    if not SESSION_RE.match(session_id or ""):
        return None
    o = store.get_json(f"billing/orders/{session_id}.json")
    if not o:
        return None
    return {k: o.get(k) for k in ("offer", "status", "invite_path", "created")}
