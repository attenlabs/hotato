"""Stripe webhook handling and usage metering, with mocked Stripe payloads."""
import io
import json
import time
import urllib.error

import pytest

import common
import meter
from billing import hosted as hosted_mod
from billing import plans, stripe_sig, webhook

SECRET = "whsec_test_secret"
SID = "cs_test_a1B2c3D4e5F6g7H8"
REF = "0123456789abcdef01234567_" + "ab12" * 8  # "<org id>_<32 hex signature>"


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("DRY_RUN", "0")
    monkeypatch.setenv("SPRINT_PRICE_ID", "price_sprint")
    monkeypatch.setenv("PLAN_PRICE_IDS", "pro=price_pro;team=price_team_m,price_team_y")
    return common.Store(local_dir=str(tmp_path))


class FakeHosted:
    def __init__(self):
        self.calls, self.rows = [], []

    def set_org_plan(self, org_id, body):
        self.calls.append(("org_plan", org_id, body))
        return {"ok": True, "org_id": org_id}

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


def hosted_session(**kw):
    s = sprint_session(id="cs_test_hostedHOSTED01", mode="subscription",
                       subscription="sub_123", customer="cus_9", amount_total=9900,
                       metadata={"price_id": "price_pro"})
    s.update(kw)
    return s


def sub(status="active", price="price_pro", **kw):
    s = {"id": "sub_123", "object": "subscription", "status": status, "customer": "cus_9",
         "items": {"data": [{"current_period_start": 1700000000,
                             "current_period_end": 1702592000, "price": {"id": price}}]}}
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
    assert hosted.calls[-1] == ("status", "sub_123", {"status": "suspended", "plan": "pro",
                                                      "period_start": 1700000000,
                                                      "period_end": 1702592000})
    # an older update delivered late changes nothing
    n = len(hosted.calls)
    _, body = post(h, evt("evt_d", "customer.subscription.updated", sub("active"), created=t0))
    assert body["result"]["stale"] is True and len(hosted.calls) == n
    post(h, evt("evt_e", "customer.subscription.deleted", sub("canceled"), created=t0 + 3))
    assert hosted.calls[-1][2]["status"] == "active"  # cancelled: back to Free, still usable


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


# ---- hosted plans ---------------------------------------------------------------

def test_price_ids_parse_to_plans():
    m = plans.parse_price_ids(" pro = price_a, price_b ;team=price_c;free=price_f;gold=price_g;junk")
    assert m == {"price_a": "pro", "price_b": "pro", "price_c": "team"}
    assert plans.parse_price_ids("") == {}
    assert plans.plan_for_prices({"price_a", "price_c"}, m) == "team"  # larger allowance wins
    assert plans.plan_for_prices({"price_x"}, m) is None


def test_checkout_with_client_reference_upgrades_the_existing_org(store):
    hosted = FakeHosted()
    h = webhook.Handler(store, hosted)
    t0 = int(time.time())
    post(h, evt("evt_a", "customer.subscription.created", sub(price="price_team_y"), created=t0))
    s = hosted_session(client_reference_id=REF, metadata={"price_id": "price_team_y"})
    status, body = post(h, evt("evt_b", "checkout.session.completed", s, created=t0 + 1))
    assert status == 200 and body["result"]["status"] == "provisioned"
    # the org id part names the route; the whole signed reference goes along as "ref"
    assert hosted.calls[0] == ("org_plan", "0123456789abcdef01234567",
                               {"plan": "team", "external_id": "sub_123", "customer_id": "cus_9",
                                "ref": REF})
    assert hosted.calls[1] == ("status", "sub_123", {"status": "active", "plan": "team",
                                                     "period_start": 1700000000,
                                                     "period_end": 1702592000})
    assert not [c for c in hosted.calls if c[0] == "provision"]
    order = store.get_json("billing/orders/cs_test_hostedHOSTED01.json")
    assert order["upgraded"] is True and order["org_id"] == "0123456789abcdef01234567"
    assert order["plan"] == "team" and order["invite_path"] is None
    # later subscription events reach the upgraded org through its subscription id
    post(h, evt("evt_c", "customer.subscription.updated", sub(price="price_pro"), created=t0 + 2))
    assert hosted.calls[-1] == ("status", "sub_123", {"status": "active", "plan": "pro",
                                                      "period_start": 1700000000,
                                                      "period_end": 1702592000})


def test_upgrade_before_the_subscription_event_sends_no_period(store):
    hosted = FakeHosted()
    h = webhook.Handler(store, hosted)
    post(h, evt("evt_b", "checkout.session.completed",
                hosted_session(client_reference_id="org_abcdefgh12")))
    assert [c[0] for c in hosted.calls] == ["org_plan"]
    assert hosted.calls[0][2]["plan"] == "pro"
    # no 32-character signature part: the reference goes whole and the hosted app judges it
    assert hosted.calls[0][1] == "org_abcdefgh12" and hosted.calls[0][2]["ref"] == "org_abcdefgh12"
    post(h, evt("evt_a", "customer.subscription.created", sub()))
    assert hosted.calls[-1][0] == "status" and hosted.calls[-1][2]["period_start"] == 1700000000


def test_malformed_client_reference_provisions_a_new_tenant(store, capsys):
    hosted = FakeHosted()
    h = webhook.Handler(store, hosted)
    post(h, evt("evt_b", "checkout.session.completed",
                hosted_session(client_reference_id="../../admin/v1/x")))
    assert [c[0] for c in hosted.calls] == ["provision"]
    alerts = [json.loads(x)["hotato_alert"] for x in capsys.readouterr().out.splitlines() if x]
    assert "client_reference_malformed" in alerts


class RefusingHosted(FakeHosted):
    """The hosted app answering set_org_plan (and set_status) with an HTTP error."""

    # the hosted app's own refusal details (src/hotato/cloud/admin.py)
    DETAILS = {403: "the checkout reference is not signed for this organisation",
               404: "no organisation with that id",
               409: "that organisation is linked to a different customer"}

    def __init__(self, org_plan_code=None, status_code=None, detail=None):
        super().__init__()
        self.org_plan_code, self.status_code, self.detail = org_plan_code, status_code, detail

    def _err(self, code, default):
        detail = self.detail if self.detail is not None else default
        return urllib.error.HTTPError("https://app.example/api", code, "refused", {},
                                      io.BytesIO(json.dumps({"detail": detail}).encode()))

    def set_org_plan(self, org_id, body):
        self.calls.append(("org_plan", org_id, body))
        if self.org_plan_code:
            raise self._err(self.org_plan_code, self.DETAILS.get(self.org_plan_code, "err"))
        return {"ok": True, "org_id": org_id}

    def set_status(self, ext, body):
        self.calls.append(("status", ext, body))
        if self.status_code:
            raise self._err(self.status_code, "no tenant with that external id")
        return {"ok": True}


@pytest.mark.parametrize("code", [403, 404, 409])
def test_refused_reference_provisions_a_new_tenant_with_an_invite(store, capsys, code):
    hosted = RefusingHosted(org_plan_code=code)
    h = webhook.Handler(store, hosted)
    status, body = post(h, evt("evt_b", "checkout.session.completed",
                               hosted_session(client_reference_id=REF)))
    assert status == 200 and body["result"]["status"] == "provisioned"
    assert [c[0] for c in hosted.calls] == ["org_plan", "provision"]
    assert hosted.calls[1][1]["external_id"] == "sub_123" and hosted.calls[1][1]["plan"] == "pro"
    order = store.get_json("billing/orders/cs_test_hostedHOSTED01.json")
    assert order["reference_refused"] == f"{code}: {RefusingHosted.DETAILS[code]}"
    assert order["invite_path"] == "/invite/tok" and order["org_id"] == "org1"
    assert not order.get("upgraded")
    alerts = [json.loads(x)["hotato_alert"] for x in capsys.readouterr().out.splitlines() if x]
    assert alerts == ["client_reference_refused"]
    # a replay of the checkout does not ask again or alert again
    post(h, evt("evt_b2", "checkout.session.completed", hosted_session(client_reference_id=REF)))
    assert [c[0] for c in hosted.calls] == ["org_plan", "provision"]
    assert "client_reference_refused" not in capsys.readouterr().out


@pytest.mark.parametrize("code,detail", [(404, "not found"), (403, "Forbidden"),
                                         (404, ""), (409, "something else")])
def test_deployment_fault_on_the_reference_is_retried_not_refused(store, capsys, code, detail):
    """The admin API off (404 "not found"), a wrong HOSTED_APP_URL or a Cloud Run IAM denial
    is not the hosted app refusing the reference: the event fails and Stripe retries, and the
    order is not marked refused, so the retry still upgrades the buyer's own org."""
    hosted = RefusingHosted(org_plan_code=code, detail=detail)
    h = webhook.Handler(store, hosted)
    s = hosted_session(client_reference_id=REF)
    assert post(h, evt("evt_b", "checkout.session.completed", s))[0] == 500
    assert [c[0] for c in hosted.calls] == ["org_plan"]
    order = store.get_json("billing/orders/cs_test_hostedHOSTED01.json") or {}
    assert not order.get("reference_refused")
    assert "client_reference_refused" not in capsys.readouterr().out
    hosted.org_plan_code = None  # the deployment is fixed: Stripe's retry upgrades in place
    assert post(h, evt("evt_b", "checkout.session.completed", s))[0] == 200
    assert store.get_json("billing/orders/cs_test_hostedHOSTED01.json").get("upgraded") is True


def test_refused_reference_then_a_failing_provision_retries_straight_to_the_new_tenant(store):
    hosted = RefusingHosted(org_plan_code=403)
    boom = {"n": 1}

    def provision(body):
        hosted.calls.append(("provision", body))
        if boom["n"]:
            boom["n"] -= 1
            raise urllib.error.HTTPError("https://app.example/api", 503, "down", {}, None)
        return {"org_id": "org1", "invite_path": "/invite/tok", "created": True}
    hosted.provision = provision
    h = webhook.Handler(store, hosted)
    s = hosted_session(client_reference_id=REF)
    assert post(h, evt("evt_b", "checkout.session.completed", s))[0] == 500
    assert post(h, evt("evt_b", "checkout.session.completed", s))[0] == 200  # Stripe's retry
    assert [c[0] for c in hosted.calls] == ["org_plan", "provision", "provision"]


@pytest.mark.parametrize("code", [500, 502, 503])
def test_reference_server_error_is_retried(store, code):
    hosted = RefusingHosted(org_plan_code=code)
    h = webhook.Handler(store, hosted)
    s = hosted_session(client_reference_id=REF)
    status, _ = post(h, evt("evt_b", "checkout.session.completed", s))
    assert status == 500 and [c[0] for c in hosted.calls] == ["org_plan"]
    order = store.get_json("billing/orders/cs_test_hostedHOSTED01.json")
    assert order["status"] == "pending_provision" and "reference_refused" not in order
    hosted.org_plan_code = None  # the hosted app is back: Stripe's retry upgrades in place
    assert post(h, evt("evt_b", "checkout.session.completed", s))[0] == 200
    assert store.get_json("billing/orders/cs_test_hostedHOSTED01.json")["upgraded"] is True


@pytest.mark.parametrize("typ", ["customer.subscription.deleted", "customer.subscription.updated"])
def test_event_for_a_subscription_no_tenant_carries_is_handled(store, typ):
    hosted = RefusingHosted()
    h = webhook.Handler(store, hosted)
    t0 = int(time.time())
    post(h, evt("evt_b", "checkout.session.completed", hosted_session(), created=t0))
    hosted.status_code = 404  # the org was relinked to a newer subscription
    status, body = post(h, evt("evt_d", typ, sub(), created=t0 + 1))
    assert status == 200
    assert body["result"]["applied"] is False and body["result"]["no_tenant"] is True
    assert store.get_json("billing/subscriptions/sub_123.json")["hosted_missing"]
    assert store.get_json("billing/events/evt_d.json")["status"] == "done"
    # a server error is still retried
    hosted.status_code = 503
    assert post(h, evt("evt_e", typ, sub(), created=t0 + 2))[0] == 500


def test_new_subscription_is_provisioned_with_its_plan(store):
    hosted = FakeHosted()
    h = webhook.Handler(store, hosted)
    # no line items and no metadata on the session: the subscription's price decides
    post(h, evt("evt_a", "customer.subscription.created", sub(price="price_team_m")))
    post(h, evt("evt_b", "checkout.session.completed", hosted_session(metadata={})))
    kind, body = hosted.calls[0]
    assert kind == "provision" and body["plan"] == "team" and body["external_id"] == "sub_123"
    assert store.get_json("billing/orders/cs_test_hostedHOSTED01.json")["plan"] == "team"
    # line items alone are enough too
    hosted2 = FakeHosted()
    s = hosted_session(id="cs_test_itemsITEMS0001", subscription="sub_456", metadata={},
                       line_items={"data": [{"price": {"id": "price_pro"}}]})
    post(webhook.Handler(store, hosted2), evt("evt_i", "checkout.session.completed", s))
    assert hosted2.calls[0][1]["plan"] == "pro"


def test_checkout_without_a_price_waits_for_the_subscription_event(store, capsys):
    hosted = FakeHosted()
    h = webhook.Handler(store, hosted)
    status, body = post(h, evt("evt_b", "checkout.session.completed", hosted_session(metadata={})))
    assert status == 200 and body["result"]["status"] == "pending_provision"
    assert hosted.calls == [] and "plan_unknown" not in capsys.readouterr().out
    post(h, evt("evt_a", "customer.subscription.created", sub(price="price_team_m")))
    assert hosted.calls[0][0] == "provision" and hosted.calls[0][1]["plan"] == "team"
    assert store.get_json("billing/orders/cs_test_hostedHOSTED01.json")["status"] == "provisioned"


def test_unmapped_price_is_not_provisioned_and_retries(store, monkeypatch, capsys):
    monkeypatch.setenv("PLAN_PRICE_IDS", "")
    hosted = FakeHosted()
    post(webhook.Handler(store, hosted), evt("evt_a", "customer.subscription.created", sub()))
    e = evt("evt_b", "checkout.session.completed", hosted_session())
    assert post(webhook.Handler(store, hosted), e)[0] == 500
    assert hosted.calls == []
    assert store.get_json("billing/events/evt_b.json")["status"] == "failed"
    assert "plan_unknown" in capsys.readouterr().out
    monkeypatch.setenv("PLAN_PRICE_IDS", "pro=price_pro")  # fixed: Stripe's retry provisions
    assert post(webhook.Handler(store, hosted), e)[0] == 200
    assert hosted.calls[0][1]["plan"] == "pro"


def test_cancel_downgrades_to_free_and_deletes_nothing(store):
    hosted = FakeHosted()
    h = webhook.Handler(store, hosted)
    t0 = int(time.time())
    post(h, evt("evt_a", "customer.subscription.created", sub(), created=t0))
    post(h, evt("evt_b", "checkout.session.completed", hosted_session(), created=t0 + 1))
    post(h, evt("evt_e", "customer.subscription.deleted", sub("canceled"), created=t0 + 2))
    assert hosted.calls[-1] == ("status", "sub_123", {"status": "active", "plan": "free",
                                                      "period_start": 1700000000,
                                                      "period_end": 1702592000})
    assert all(c[0] in ("provision", "status") for c in hosted.calls)  # no delete call exists
    snap = store.get_json("billing/subscriptions/sub_123.json")
    assert snap["plan"] == "free" and snap["stripe_status"] == "deleted"


def test_update_with_unmapped_price_keeps_the_plan(store, capsys):
    hosted = FakeHosted()
    h = webhook.Handler(store, hosted)
    t0 = int(time.time())
    post(h, evt("evt_b", "checkout.session.completed", hosted_session(), created=t0))
    post(h, evt("evt_a", "customer.subscription.updated", sub(price="price_legacy"), created=t0 + 1))
    assert "plan" not in hosted.calls[-1][2] and hosted.calls[-1][2]["status"] == "active"
    assert store.get_json("billing/subscriptions/sub_123.json").get("plan") is None
    assert "plan_unknown" in capsys.readouterr().out


def test_hosted_client_quotes_ids_into_one_segment():
    seen = []

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def opener(req, timeout):
        seen.append((req.get_method(), req.full_url, json.loads(req.data)))
        return Resp(b'{"ok": true}')
    hc = hosted_mod.HostedAdmin("https://app.example/", "tok", opener=opener)
    hc.set_org_plan("org/../x?y", {"plan": "pro", "external_id": "sub_1", "customer_id": "cus_1"})
    assert seen[0][0] == "POST"
    assert seen[0][1] == "https://app.example/api/admin/v1/orgs/org%2F..%2Fx%3Fy/plan"
    assert seen[0][2]["plan"] == "pro"


# ---- metering -------------------------------------------------------------------

def tenant(calls=0, minutes=0, plan="pro", **kw):
    t = {"external_id": "sub_123", "customer_id": "cus_9", "status": "active", "plan": plan,
         "period_start": "2023-11-14T22:13:20+00:00", "period_end": int(time.time()) + 86400,
         "usage": {"scored_calls": calls, "sim_minutes": minutes}}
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


def by_event(posts, name):
    return [p for p in posts if p["event_name"] == name]


def test_meter_pro_overage_for_calls_and_minutes(store, monkeypatch):
    posts = []
    assert run_meter(store, [tenant(5000, 500)], posts, monkeypatch) == {"sent": []}
    run_meter(store, [tenant(5250, 512.2)], posts, monkeypatch)
    calls, mins = by_event(posts, "hotato_scored_call"), by_event(posts, "hotato_sim_minute")
    assert len(calls) == 1 and calls[0]["payload%5Bvalue%5D"] == "250"
    assert calls[0]["identifier"] == "sub_123-1700000000-250"
    assert calls[0]["payload%5Bstripe_customer_id%5D"] == "cus_9"
    assert len(mins) == 1 and mins[0]["payload%5Bvalue%5D"] == "13"  # 512.2 rounds up to 513
    assert mins[0]["identifier"] == "sub_123-1700000000-sim-13"
    ledger = store.get_json("billing/meter/sub_123/1700000000.json")
    assert ledger["sent"] == 250 and ledger["sim_minutes_sent"] == 13


def test_meter_is_idempotent_and_sends_only_deltas(store, monkeypatch):
    posts = []
    run_meter(store, [tenant(5250, 512)], posts, monkeypatch)
    run_meter(store, [tenant(5250, 512)], posts, monkeypatch)  # nothing new: nothing sent
    assert len(posts) == 2
    run_meter(store, [tenant(5300, 512)], posts, monkeypatch)  # calls moved, minutes did not
    assert len(posts) == 3 and posts[-1]["event_name"] == "hotato_scored_call"
    assert posts[-1]["payload%5Bvalue%5D"] == "50" and posts[-1]["identifier"].endswith("-300")
    # a new period starts its own ledger
    run_meter(store, [tenant(5001, 501, period_start=1702592000)], posts, monkeypatch)
    assert [p["payload%5Bvalue%5D"] for p in posts[-2:]] == ["1", "1"]


def test_meter_team_allowances(store, monkeypatch):
    posts = []
    run_meter(store, [tenant(25000, 2500, plan="team")], posts, monkeypatch)
    assert posts == []
    run_meter(store, [tenant(25010, 2502, plan="team")], posts, monkeypatch)
    assert [(p["event_name"], p["payload%5Bvalue%5D"]) for p in posts] == [
        ("hotato_scored_call", "10"), ("hotato_sim_minute", "2")]


def test_meter_never_bills_free_enterprise_or_unknown_plans(store, monkeypatch, capsys):
    posts = []
    rows = [tenant(99999, 9999, plan="free"), tenant(99999, 9999, plan="enterprise"),
            tenant(99999, 9999, plan=None), tenant(99999, 9999, plan="gold")]
    res = run_meter(store, rows, posts, monkeypatch)
    assert posts == [] and res["sent"] == [] and len(res["not_metered"]) == 2
    assert store.list_keys("billing/meter/") == []
    assert "meter_unknown_plan" in capsys.readouterr().out


def test_meter_after_downgrade_to_free_sends_nothing_more(store, monkeypatch):
    posts = []
    run_meter(store, [tenant(5100)], posts, monkeypatch)
    assert len(posts) == 1
    run_meter(store, [tenant(9000, plan="free")], posts, monkeypatch)
    assert len(posts) == 1


def test_meter_reads_rows_from_before_the_usage_field(store, monkeypatch):
    posts = []
    row = tenant(plan="pro", calls_in_period=5007)
    del row["usage"]
    run_meter(store, [row], posts, monkeypatch)
    assert [(p["event_name"], p["payload%5Bvalue%5D"]) for p in posts] == [("hotato_scored_call", "7")]


def test_meter_skips_incomplete_rows_and_dry_run(store, monkeypatch):
    posts = []
    rows = [tenant(9000, customer_id=None), tenant(9000, period_start=None),
            tenant(usage={"scored_calls": None, "sim_minutes": None})]
    assert run_meter(store, rows, posts, monkeypatch) == {"sent": []}
    res = run_meter(store, [tenant(5100, 600)], posts, monkeypatch, mode="1")
    assert res["dry_run"] is True and posts == []
    assert [e["value"] for e in res["would_send"]] == [100, 100]
    assert store.list_keys("billing/meter/") == []


def test_meter_kill_switch(store, monkeypatch):
    store.put_bytes("flags/billing-kill", b"stop")
    posts = []
    assert run_meter(store, [tenant(50000, 5000)], posts, monkeypatch)["skipped"]
    assert posts == []


def test_meter_duplicate_identifier_counts_as_sent(store):
    def post(url, method, data, headers):
        raise urllib.error.HTTPError(url, 400, "bad", {}, io.BytesIO(
            b'{"error": {"message": "An event with this identifier already exists."}}'))
    ev = meter.plan([tenant(5010)], store)[0][0]
    assert meter.send(ev, "rk", post) == "duplicate"

    def post500(url, method, data, headers):
        raise urllib.error.HTTPError(url, 500, "err", {}, io.BytesIO(b"{}"))
    with pytest.raises(urllib.error.HTTPError):
        meter.send(ev, "rk", post500)


def test_meter_crash_before_ledger_resends_the_same_identifier(store, monkeypatch):
    posts, real = [], meter.record

    def boom(_store, _ev):
        raise RuntimeError("crash after send")
    monkeypatch.setattr(meter, "record", boom)
    with pytest.raises(RuntimeError):
        run_meter(store, [tenant(5020)], posts, monkeypatch)
    monkeypatch.setattr(meter, "record", real)
    run_meter(store, [tenant(5020)], posts, monkeypatch)
    assert [p["identifier"] for p in posts] == ["sub_123-1700000000-20"] * 2


# ---- HTTP front end -------------------------------------------------------------

def test_service_health_answers_like_healthz(store, tmp_path):
    pytest.importorskip("fastapi")
    from billing import service
    from billing.blobs import LocalBlobs
    from fastapi.testclient import TestClient
    c = TestClient(service.create_app(store=store, secrets=SECRET,
                                      blobs=LocalBlobs(str(tmp_path / "blobs"))))
    a, b = c.get("/healthz"), c.get("/health")
    assert a.status_code == b.status_code == 200
    assert a.json() == b.json() == {"ok": True}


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


def test_status_event_when_the_admin_api_is_off_is_retried(store):
    """A 404 that is not the hosted app's "no tenant" answer (admin API off or misrouted)
    must not mark the subscription hosted_missing: Stripe retries the event."""
    hosted = RefusingHosted()
    h = webhook.Handler(store, hosted)
    t0 = int(time.time())
    post(h, evt("evt_b", "checkout.session.completed", hosted_session(), created=t0))
    hosted.status_code, hosted.detail = 404, "not found"
    status, _ = post(h, evt("evt_d", "customer.subscription.deleted", sub(), created=t0 + 1))
    assert status == 500
    assert not (store.get_json("billing/subscriptions/sub_123.json") or {}).get("hosted_missing")
