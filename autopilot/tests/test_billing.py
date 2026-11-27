"""Stripe webhook handling and usage metering, with mocked Stripe payloads."""
import io
import json
import time
import urllib.error

import pytest

import common
import meter
from billing import stripe_sig, webhook

SECRET = "whsec_test_secret"
SID = "cs_test_a1B2c3D4e5F6g7H8"


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("DRY_RUN", "0")
    monkeypatch.setenv("SPRINT_PRICE_ID", "price_sprint")
    return common.Store(local_dir=str(tmp_path))


class FakeHosted:
    def __init__(self):
        self.calls, self.rows = [], []

    def provision(self, body):
        self.calls.append(("provision", body))
        return {"org_id": "org1", "invite_path": "/invite/tok", "created": True}

    def set_status(self, ext, body):
        self.calls.append(("status", ext, body))
        return {"ok": True}

    def tenants(self):
        return self.rows


def evt(eid, typ, obj, created=None):
    return {"id": eid, "type": typ, "created": created or int(time.time()), "livemode": False,
            "data": {"object": obj}}


def sprint_session(**kw):
    s = {"id": SID, "object": "checkout.session", "mode": "payment", "payment_status": "paid",
         "customer_details": {"email": "buyer@example.com", "name": "Acme"},
         "amount_total": 50000, "currency": "usd",
         "metadata": {"offer": "sprint", "price_id": "price_sprint"}}
    s.update(kw)
    return s


def hosted_session():
    return sprint_session(id="cs_test_hostedHOSTED01", mode="subscription",
                          subscription="sub_123", customer="cus_9", amount_total=75000)


def sub(status="active", **kw):
    s = {"id": "sub_123", "object": "subscription", "status": status, "customer": "cus_9",
         "items": {"data": [{"current_period_start": 1700000000,
                             "current_period_end": 1702592000}]}}
    s.update(kw)
    return s


def post(h, event, secret=SECRET, t=None):
    body = json.dumps(event).encode()
    return h.handle_request(body, stripe_sig.sign(body, secret, t), SECRET)


# ---- signatures ---------------------------------------------------------------

def test_signature_valid_and_rotation():
    body = b'{"id": "evt_1"}'
    hdr = stripe_sig.sign(body, "whsec_new")
    assert stripe_sig.verify(body, hdr, "whsec_old,whsec_new")["id"] == "evt_1"


@pytest.mark.parametrize("mutate", [
    lambda b, h: (b + b" ", h),                       # body changed
    lambda b, h: (b, h.replace("v1=", "v1=0")),       # signature changed
    lambda b, h: (b, "t=abc,v1=00"),                  # malformed
    lambda b, h: (b, ""),                             # missing
])
def test_signature_rejected(mutate):
    body = b'{"id": "evt_1"}'
    b2, h2 = mutate(body, stripe_sig.sign(body, SECRET))
    with pytest.raises(stripe_sig.SignatureError):
        stripe_sig.verify(b2, h2, SECRET)


def test_signature_too_old_and_wrong_secret():
    body = b'{"id": "evt_1"}'
    with pytest.raises(stripe_sig.SignatureError):
        stripe_sig.verify(body, stripe_sig.sign(body, SECRET, time.time() - 600), SECRET)
    with pytest.raises(stripe_sig.SignatureError):
        stripe_sig.verify(body, stripe_sig.sign(body, "whsec_other"), SECRET)
    with pytest.raises(stripe_sig.SignatureError):
        stripe_sig.verify(body, stripe_sig.sign(body, SECRET), "")


def test_request_with_bad_signature_is_400_and_records_nothing(store):
    h = webhook.Handler(store)
    body = json.dumps(evt("evt_1", "checkout.session.completed", sprint_session())).encode()
    status, _ = h.handle_request(body, stripe_sig.sign(body, "whsec_wrong"), SECRET)
    assert status == 400 and store.list_keys("billing/") == []


# ---- sprint ---------------------------------------------------------------------

def test_sprint_checkout_creates_order_once(store):
    h = webhook.Handler(store)
    e = evt("evt_1", "checkout.session.completed", sprint_session())
    assert post(h, e)[0] == 200
    order = store.get_json(f"billing/orders/{SID}.json")
    assert order["offer"] == "sprint" and order["status"] == "awaiting_upload"
    assert order["email"] == "buyer@example.com"
    status, body = post(h, e)  # Stripe re-delivers the same event
    assert status == 200 and body["duplicate"] is True
    # a different event for the same session does not reset the order
    order["status"] = "uploaded"
    store.put_json(f"billing/orders/{SID}.json", order)
    post(h, evt("evt_2", "checkout.session.async_payment_succeeded", sprint_session()))
    assert store.get_json(f"billing/orders/{SID}.json")["status"] == "uploaded"
    assert webhook.order_view(store, SID)["status"] == "uploaded"
    assert webhook.order_view(store, "../etc/passwd") is None


def test_unpaid_checkout_waits(store):
    h = webhook.Handler(store)
    status, body = post(h, evt("evt_1", "checkout.session.completed",
                               sprint_session(payment_status="unpaid")))
    assert status == 200 and "waiting_for_payment" in body["result"]
    assert store.get_json(f"billing/orders/{SID}.json") is None


def test_kill_switch_returns_503_and_records_nothing(store):
    store.put_bytes(webhook.KILL_KEY, b"stop")
    status, _ = post(webhook.Handler(store), evt("evt_1", "checkout.session.completed",
                                                 sprint_session()))
    assert status == 503 and store.list_keys("billing/") == []


def test_failure_is_retried_on_redelivery(store):
    class Boom(FakeHosted):
        def provision(self, body):
            raise RuntimeError("hosted down")
    e = evt("evt_9", "checkout.session.completed", hosted_session())
    assert post(webhook.Handler(store, Boom()), e)[0] == 500
    assert store.get_json("billing/events/evt_9.json")["status"] == "failed"
    hosted = FakeHosted()
    assert post(webhook.Handler(store, hosted), e)[0] == 200
    assert [c[0] for c in hosted.calls] == ["provision"]


def test_unknown_event_type_is_recorded_and_ignored(store):
    status, body = post(webhook.Handler(store), evt("evt_5", "invoice.paid", {"id": "in_1"}))
    assert status == 200 and body["result"] == {"ignored": "invoice.paid"}


# ---- hosted ---------------------------------------------------------------------

def test_hosted_flow_provision_update_delete(store):
    hosted = FakeHosted()
    h = webhook.Handler(store, hosted)
    t0 = int(time.time())
    post(h, evt("evt_a", "customer.subscription.created", sub(), created=t0))
    post(h, evt("evt_b", "checkout.session.completed", hosted_session(), created=t0 + 1))
    order = store.get_json("billing/orders/cs_test_hostedHOSTED01.json")
    assert order["status"] == "provisioned" and order["invite_path"] == "/invite/tok"
    kind, body = hosted.calls[0]
    assert kind == "provision" and body["external_id"] == "sub_123"
    assert body["period_start"] == 1700000000 and body["customer_id"] == "cus_9"
    post(h, evt("evt_c", "customer.subscription.updated", sub("unpaid"), created=t0 + 2))
    assert hosted.calls[-1] == ("status", "sub_123", {"status": "suspended",
                                                      "period_start": 1700000000,
                                                      "period_end": 1702592000})
    # an older update delivered late changes nothing
    n = len(hosted.calls)
    _, body = post(h, evt("evt_d", "customer.subscription.updated", sub("active"), created=t0))
    assert body["result"]["stale"] is True and len(hosted.calls) == n
    post(h, evt("evt_e", "customer.subscription.deleted", sub("canceled"), created=t0 + 3))
    assert hosted.calls[-1][2]["status"] == "suspended"


def test_hosted_checkout_before_subscription_event(store):
    hosted = FakeHosted()
    h = webhook.Handler(store, hosted)
    post(h, evt("evt_b", "checkout.session.completed", hosted_session()))
    assert hosted.calls[0][1]["status"] == "active"
    post(h, evt("evt_a", "customer.subscription.updated", sub("past_due")))
    assert hosted.calls[-1][2]["status"] == "active"  # past_due keeps access during retries


def test_dry_run_calls_nothing(store, monkeypatch):
    monkeypatch.setenv("DRY_RUN", "1")
    hosted = FakeHosted()
    h = webhook.Handler(store, hosted)
    post(h, evt("evt_b", "checkout.session.completed", hosted_session()))
    post(h, evt("evt_a", "customer.subscription.updated", sub("unpaid")))
    assert hosted.calls == []
    order = store.get_json("billing/orders/cs_test_hostedHOSTED01.json")
    assert order["status"] == "pending_provision" and order["dry_run"] is True


def test_period_from_subscription_or_items():
    assert webhook.period_of({"current_period_start": 1, "current_period_end": 2}) == (1, 2)
    assert webhook.period_of(sub()) == (1700000000, 1702592000)


# ---- metering -------------------------------------------------------------------

def tenant(n, **kw):
    t = {"external_id": "sub_123", "customer_id": "cus_9", "status": "active",
         "period_start": 1700000000, "period_end": int(time.time()) + 86400,
         "calls_in_period": n}
    t.update(kw)
    return t


def run_meter(store, rows, posts, monkeypatch, mode="0"):
    monkeypatch.setenv("DRY_RUN", mode)
    monkeypatch.setenv("STRIPE_RESTRICTED_KEY", "rk_test_x")
    hosted = FakeHosted()
    hosted.rows = rows
    common._RUN["mode"] = "live" if mode == "0" else "shadow"

    def post(url, method, data, headers):
        posts.append(dict(p.split("=", 1) for p in data.decode().split("&")))
        return 200, b"{}"
    try:
        return meter.run(store, {}, hosted=hosted, post=post)
    finally:
        common._RUN["mode"] = None


def test_meter_free_allowance_then_deltas_once(store, monkeypatch):
    posts = []
    assert run_meter(store, [tenant(900)], posts, monkeypatch) == {"sent": []}
    run_meter(store, [tenant(1250)], posts, monkeypatch)
    assert len(posts) == 1 and posts[0]["payload%5Bvalue%5D"] == "250"
    assert posts[0]["event_name"] == "hotato_scored_call"
    assert posts[0]["payload%5Bstripe_customer_id%5D"] == "cus_9"
    assert posts[0]["identifier"] == "sub_123-1700000000-250"
    run_meter(store, [tenant(1250)], posts, monkeypatch)  # nothing new: nothing sent
    assert len(posts) == 1
    run_meter(store, [tenant(1300)], posts, monkeypatch)
    assert posts[-1]["payload%5Bvalue%5D"] == "50" and posts[-1]["identifier"].endswith("-300")
    # a new period starts its own ledger
    run_meter(store, [tenant(1001, period_start=1702592000)], posts, monkeypatch)
    assert posts[-1]["payload%5Bvalue%5D"] == "1"


def test_meter_skips_incomplete_rows_and_dry_run(store, monkeypatch):
    posts = []
    rows = [tenant(5000, customer_id=None), tenant(5000, calls_in_period=None),
            tenant(5000, period_start=None)]
    assert run_meter(store, rows, posts, monkeypatch) == {"sent": []}
    res = run_meter(store, [tenant(1100)], posts, monkeypatch, mode="1")
    assert res["dry_run"] is True and res["would_send"][0]["value"] == 100 and posts == []
    assert store.list_keys("billing/meter/") == []


def test_meter_kill_switch(store, monkeypatch):
    store.put_bytes("flags/billing-kill", b"stop")
    posts = []
    assert run_meter(store, [tenant(5000)], posts, monkeypatch)["skipped"]
    assert posts == []


def test_meter_duplicate_identifier_counts_as_sent(store):
    def post(url, method, data, headers):
        raise urllib.error.HTTPError(url, 400, "bad", {}, io.BytesIO(
            b'{"error": {"message": "An event with this identifier already exists."}}'))
    ev = meter.plan([tenant(1010)], store, 1000)[0]
    assert meter.send(ev, "rk", post) == "duplicate"

    def post500(url, method, data, headers):
        raise urllib.error.HTTPError(url, 500, "err", {}, io.BytesIO(b"{}"))
    with pytest.raises(urllib.error.HTTPError):
        meter.send(ev, "rk", post500)


# ---- HTTP front end -------------------------------------------------------------

def test_service_webhook_and_order_lookup(store, tmp_path):
    pytest.importorskip("fastapi")
    from fastapi.testclient import TestClient
    from billing import service
    from billing.blobs import LocalBlobs
    c = TestClient(service.create_app(store=store, secrets=SECRET,
                                      blobs=LocalBlobs(str(tmp_path / "blobs"))))
    body = json.dumps(evt("evt_1", "checkout.session.completed", sprint_session())).encode()
    r = c.post("/stripe/webhook", content=body,
               headers={"Stripe-Signature": stripe_sig.sign(body, SECRET)})
    assert r.status_code == 200
    r = c.post("/stripe/webhook", content=body, headers={"Stripe-Signature": "t=1,v1=00"})
    assert r.status_code == 400
    o = c.get(f"/orders/{SID}").json()
    assert o["offer"] == "sprint" and o["status"] == "awaiting_upload"
    assert c.get("/orders/cs_test_unknownunknown").status_code == 404


# ---- which checkout is a proof sprint -------------------------------------------

def test_sprint_needs_the_configured_price(store, monkeypatch, capsys):
    h = webhook.Handler(store)
    other = sprint_session(id="cs_test_otherOTHER0001", metadata={"offer": "sprint", "price_id": "price_other"})
    assert post(h, evt("evt_o", "checkout.session.completed", other))[1]["result"] == \
        {"ignored_checkout": "cs_test_otherOTHER0001"}
    assert store.get_json("billing/orders/cs_test_otherOTHER0001.json") is None
    plain = sprint_session(id="cs_test_plainPLAIN0001", metadata={})
    assert "ignored_checkout" in post(h, evt("evt_p", "checkout.session.completed", plain))[1]["result"]
    logs = [json.loads(x) for x in capsys.readouterr().out.splitlines() if x]
    assert [x["hotato_alert"] for x in logs] == ["checkout_not_sprint", "checkout_not_sprint"]
    by_item = sprint_session(id="cs_test_itemITEM000001", metadata={},
                             line_items={"data": [{"price": {"id": "price_sprint"}}]})
    assert post(h, evt("evt_i", "checkout.session.completed", by_item))[1]["result"]["offer"] == "sprint"
    # unset: fails closed, even for the right metadata
    monkeypatch.delenv("SPRINT_PRICE_ID")
    sid = "cs_test_unsetUNSET0001"
    assert "ignored_checkout" in post(h, evt("evt_u", "checkout.session.completed",
                                             sprint_session(id=sid)))[1]["result"]
    assert store.get_json(f"billing/orders/{sid}.json") is None
    assert json.loads(capsys.readouterr().out.splitlines()[0])["hotato_alert"] == "sprint_price_unset"
    # subscriptions stay hosted with or without the setting
    assert post(h, evt("evt_h", "checkout.session.completed", hosted_session()))[1]["result"]["offer"] == "hosted"
