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

Hosted Cloud plans (billing.plans): PLAN_PRICE_IDS maps Stripe price ids to plans. A paid
subscription checkout with client_reference_id (the signed reference "<org id>_<sig>" the app
puts on its checkout link) upgrades that organisation in place: the whole reference is sent as
"ref" and the hosted app checks its signature. Without one it provisions a new tenant with the
plan; so does a reference the hosted app refuses (403/404/409), which is alerted
client_reference_refused and recorded on the order as reference_refused. Subscription events
set the plan and the status; a deleted subscription sets the plan to free with status active
(the Free plan's limits apply) and deletes nothing. A subscription event for a subscription no
tenant carries any more (404: its org was relinked to a newer subscription) is recorded on the
snapshot as hosted_missing and not retried. A checkout
that names no mapped price waits for its subscription event; once that event is in and no price
maps to a plan, provisioning alerts plan_unknown and fails, so Stripe retries once
PLAN_PRICE_IDS is fixed.

Overage prices: a Payment Link carries only the flat monthly price, so once a Pro or Team
subscription checkout is provisioned (live only; by the checkout event or, when the checkout
named no mapped price, by the subscription event) every price in OVERAGE_PRICE_IDS (comma list)
is added to the subscription as an item, unless the subscription already has it (it is read
first, so a replay adds nothing twice). The key is the secret stripe-billing-key (Subscriptions
write). A failure alerts overage_attach_failed with the subscription id and never blocks
provisioning or the plan upgrade. The proof-sprint path never attaches.
"""
import datetime as dt
import json
import os
import re
import urllib.error
import urllib.parse

import common
from billing import plans, stripe_sig

KILL_KEY = "flags/billing-kill"
SESSION_RE = re.compile(r"^cs_(test|live)_[A-Za-z0-9]{10,200}$")
ORG_REF_RE = re.compile(r"^[A-Za-z0-9_-]{8,200}$")  # Stripe's client_reference_id alphabet
REF_SIG_LEN = 32  # "<org id>_<32 hex signature>", signed by the hosted app (security.checkout_ref)
REF_REFUSED = (403, 404, 409)  # the hosted app will never accept this reference: no retry
# ...but only when the refusal is the hosted app's own answer: an admin API that is off (404
# "not found"), a wrong HOSTED_APP_URL or a Cloud Run IAM denial (403) is a deployment fault
# that Stripe's retry must outlive, so those raise like a 5xx.
REF_REFUSED_DETAILS = (
    "the checkout reference is not signed",
    "no organisation with that id",
    "that external id belongs to another",
    "that organisation is linked to a different customer",
    "a new subscription for a linked organisation",
)
NO_TENANT_DETAIL = "no tenant with that external id"
ACTIVE = {"active", "trialing", "past_due"}  # past_due keeps access while Stripe retries the card
STALE_PROCESSING_S = 600
STRIPE_API = "https://api.stripe.com/v1"


class Exists(Exception):
    pass


class PlanUnknown(Exception):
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


def overage_prices():
    return [p.strip() for p in os.environ.get("OVERAGE_PRICE_IDS", "").split(",") if p.strip()]


def line_item_prices(session):
    out = set()
    for item in ((session.get("line_items") or {}).get("data") or []):
        price = item.get("price")
        pid = price.get("id") if isinstance(price, dict) else price
        if pid:
            out.add(pid)
    return out


def subscription_prices(sub):
    out = set()
    for item in ((sub.get("items") or {}).get("data") or []):
        price = item.get("price") or item.get("plan")
        pid = price.get("id") if isinstance(price, dict) else price
        if pid:
            out.add(pid)
    return out


def checkout_plan(session):
    """Plan of a subscription checkout from its line items (when expanded) or the Payment
    Link's metadata price_id; None when neither maps (the subscription event supplies it)."""
    prices = line_item_prices(session)
    md_price = (session.get("metadata") or {}).get("price_id")
    if md_price:
        prices.add(md_price)
    return plans.plan_for_prices(prices)


def org_ref_of(session, sid):
    """The self-serve organisation to upgrade, or None. A malformed value is never used in
    a URL: it is alerted and the checkout provisions a new tenant instead."""
    ref = session.get("client_reference_id")
    if not ref:
        return None
    ref = str(ref)
    if not ORG_REF_RE.match(ref):
        common.alert("client_reference_malformed", "ERROR",
                     f"checkout {sid}: client_reference_id has an unexpected shape; a new tenant "
                     "is provisioned instead of upgrading an organisation")
        return None
    return ref


def org_id_of_ref(ref):
    """The org id part of a signed reference "<org id>_<sig>": everything before the final
    "_" when the last part is a 32-character signature. Anything else is passed whole, and
    the hosted app refuses it (403) because it does not carry a signature for that org."""
    head, sep, sig = ref.rpartition("_")
    return head if sep and head and len(sig) == REF_SIG_LEN else ref


def _http_reason(exc):
    """The hosted app's "detail" for a refused call, one short line; never raises."""
    try:
        detail = json.loads(exc.read() or b"{}").get("detail")
    except Exception:  # noqa: BLE001 - only used in a note
        detail = None
    return " ".join(str(detail or exc.reason or "").split())[:200]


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
    """A cancelled subscription falls back to the Free plan and stays usable (Free has hard
    limits, so nothing is given away); an unpaid one is suspended until billing is fixed."""
    if deleted:
        return "active"
    return "active" if stripe_status in ACTIVE else "suspended"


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
            order.update(status="pending_provision", subscription=s.get("subscription"),
                         plan=checkout_plan(s), client_reference_id=org_ref_of(s, sid))
        key = f"billing/orders/{sid}.json"
        try:
            create_once(self.store, key, order)
        except Exists:
            order = self.store.get_json(key)
        if offer == "hosted" and order.get("status") == "pending_provision":
            if not order.get("plan"):  # a retry after PLAN_PRICE_IDS was fixed reads it again
                order["plan"] = checkout_plan(s)
            order = self.provision(key, order)
            if order.get("status") == "provisioned":
                self.attach_overage(order.get("subscription"), order.get("plan"))
        return {"order": sid, "offer": offer, "status": order.get("status")}

    def provision(self, key, order):
        sub = order.get("subscription")
        if not sub:
            raise ValueError("hosted checkout carries no subscription id")
        snap = self.store.get_json(f"billing/subscriptions/{sub}.json") or {}
        if not (self.hosted and live()):
            return order  # stays pending_provision; the next subscription event or a replay retries
        plan = snap.get("plan") or order.get("plan")  # the subscription's own prices win
        if plan is None and not snap:
            return order  # the subscription event carries the prices; it provisions this order
        if plan is None:
            common.alert("plan_unknown", "ERROR",
                         f"hosted checkout {order['session_id']} ({sub}): no price maps to a plan; "
                         "set PLAN_PRICE_IDS. Not provisioned; Stripe retries the event")
            raise PlanUnknown(sub)
        customer = order.get("customer") or snap.get("customer")
        org_ref = order.get("client_reference_id")
        res = None
        if org_ref and not order.get("reference_refused"):
            org_id = org_id_of_ref(org_ref)
            try:
                # the whole reference goes along: the hosted app checks its signature
                res = self.hosted.set_org_plan(org_id, {"plan": plan, "external_id": sub,
                                                        "customer_id": customer, "ref": org_ref})
            except urllib.error.HTTPError as exc:
                reason = _http_reason(exc)
                if exc.code not in REF_REFUSED or not reason.startswith(REF_REFUSED_DETAILS):
                    raise  # 5xx or a deployment fault: Stripe retries
                # refused for good (unsigned or foreign reference, unknown org, org linked to
                # another customer): never fail the event, provision a new tenant instead
                order.update(reference_refused=f"{exc.code}: {reason}")
                self.store.put_json(key, order)  # a retry goes straight to the new tenant
                common.alert("client_reference_refused", "ERROR",
                             f"checkout {order['session_id']} ({sub}): the hosted app refused "
                             f"client_reference_id ({order['reference_refused']}); a new tenant "
                             "with an owner invite is provisioned instead")
            else:
                if snap.get("period_start") is not None:  # else the next subscription event sets it
                    self.hosted.set_status(sub, {
                        "status": snap.get("hosted_status", "active"), "plan": plan,
                        "period_start": snap.get("period_start"),
                        "period_end": snap.get("period_end")})
                order.update(upgraded=True)
                res = {**res, "org_id": res.get("org_id") or org_id}
        if res is None:
            res = self.hosted.provision({
                "external_id": sub, "email": order.get("email"),
                "org_name": order.get("name") or order.get("email"),
                "customer_id": customer, "plan": plan,
                "status": snap.get("hosted_status", "active"),
                "period_start": snap.get("period_start"), "period_end": snap.get("period_end")})
        order.update(status="provisioned", org_id=res.get("org_id"), plan=plan,
                     invite_path=res.get("invite_path") or order.get("invite_path"),
                     provisioned=now().isoformat())
        self.store.put_json(key, order)
        self.store.update_json(f"billing/subscriptions/{sub}.json",
                               lambda o: {**o, "order": order["session_id"]}, default={})
        return order

    def attach_overage(self, sub_id, plan):
        """Add each OVERAGE_PRICE_IDS price the Pro or Team subscription lacks. Never raises:
        a failure is alerted with the subscription id and the plan upgrade stands."""
        wanted = overage_prices()
        if not wanted or not live() or not (plans.PLANS.get(plan) or {}).get("metered"):
            return []
        try:
            key = common.read_secret("stripe-billing-key")
            if not key:
                raise RuntimeError("stripe-billing-key has no value")
            auth = {"Authorization": f"Bearer {key}"}
            _, body = common.http(
                f"{STRIPE_API}/subscriptions/{urllib.parse.quote(str(sub_id), safe='')}",
                headers=auth)
            have = subscription_prices(json.loads(body))
            added = []
            for price in wanted:
                if price in have:
                    continue
                common.http(
                    f"{STRIPE_API}/subscription_items", method="POST", headers={
                        **auth, "Content-Type": "application/x-www-form-urlencoded"},
                    data=urllib.parse.urlencode({"subscription": sub_id, "price": price}).encode())
                added.append(price)
            return added
        except Exception as exc:
            common.alert("overage_attach_failed", "ERROR",
                         f"subscription {sub_id}: overage prices not attached "
                         f"({type(exc).__name__}: {exc}); the plan upgrade stands")
            return []

    # ---- subscriptions -----------------------------------------------------
    def subscription(self, sub, created, deleted=False):
        sid = str(sub.get("id") or "")
        if not sid.startswith("sub_"):
            raise ValueError("subscription id has an unexpected shape")
        start, end = period_of(sub)
        status = hosted_status(sub.get("status"), deleted)
        prices = subscription_prices(sub)
        plan = plans.FREE if deleted else plans.plan_for_prices(prices)
        key = f"billing/subscriptions/{sid}.json"
        stale = {"v": False}

        def upd(o):
            if o.get("event_created", 0) > created:
                stale["v"] = True  # an older event arrived late: keep the newer state
                return o
            return {**o, "stripe_status": "deleted" if deleted else sub.get("status"),
                    "hosted_status": status, "customer": sub.get("customer"),
                    "plan": plan or o.get("plan"),
                    "period_start": start, "period_end": end, "event_created": created}
        snap = self.store.update_json(key, upd, default={})
        if stale["v"]:
            return {"subscription": sid, "stale": True}
        if plan is None and prices:
            common.alert("plan_unknown", "WARNING",
                         f"subscription {sid}: no price maps to a plan (PLAN_PRICE_IDS); "
                         "status updated, plan left as it was")
        order_id = snap.get("order")
        if order_id and self.hosted and live():
            body = {"status": status, "period_start": start, "period_end": end}
            if plan:
                body["plan"] = plan
            try:
                self.hosted.set_status(sid, body)
            except urllib.error.HTTPError as exc:
                if exc.code != 404 or not _http_reason(exc).startswith(NO_TENANT_DETAIL):
                    raise  # 5xx, or the admin API off or misrouted: Stripe retries
                # no tenant carries this subscription any more (its org was relinked to a
                # newer one): nothing to apply, so the event is handled, not retried
                self.store.update_json(key, lambda o: {**o, "hosted_missing": now().isoformat()},
                                       default={})
                return {"subscription": sid, "hosted_status": status, "plan": plan,
                        "applied": False, "no_tenant": True}
            return {"subscription": sid, "hosted_status": status, "plan": plan, "applied": True}
        if not order_id:  # checkout not seen or not provisioned yet: retry provisioning if pending
            for k in self.store.list_keys("billing/orders/"):
                o = self.store.get_json(k) or {}
                if o.get("subscription") == sid and o.get("status") == "pending_provision":
                    o = self.provision(k, o)
                    if o.get("status") == "provisioned":  # as checkout() does; idempotent
                        self.attach_overage(o.get("subscription"), o.get("plan"))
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
