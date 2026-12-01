"""Overage prices attached to each new Pro or Team subscription after checkout."""
import json
import urllib.error

import pytest

import common
from billing import webhook
from test_billing import FakeHosted, evt, hosted_session, post, sprint_session, store  # noqa: F401

OVERAGE = ["price_over_call", "price_over_sim"]


class FakeStripe:
    def __init__(self, have=(), fail=False):
        self.have, self.fail, self.gets, self.posts = list(have), fail, [], []

    def get(self, url, headers=None):
        self.gets.append((url, headers))
        return 200, json.dumps({"id": "sub_123", "items": {"data": [
            {"price": {"id": p}} for p in self.have]}}).encode()

    def post(self, url, method="GET", headers=None, data=None):
        if self.fail:
            raise urllib.error.HTTPError(url, 403, "forbidden", {}, None)
        self.posts.append((url, method, data.decode()))
        self.have.append(data.decode().split("price=")[1])
        return 200, b"{}"


@pytest.fixture
def stripe(monkeypatch):
    monkeypatch.setenv("OVERAGE_PRICE_IDS", ",".join(OVERAGE))
    monkeypatch.setenv("STRIPE_BILLING_KEY", "rk_test_x")
    fake = FakeStripe(["price_pro"])
    monkeypatch.setattr(common, "http", lambda url, method="GET", **kw: (
        fake.post(url, method, **kw) if method == "POST" else fake.get(url, **kw)))
    return fake


def run_checkout(store, session, eid="evt_o1"):
    return post(webhook.Handler(store, FakeHosted()), evt(eid, "checkout.session.completed", session))


def test_pro_checkout_attaches_both_overage_prices(store, stripe):
    assert run_checkout(store, hosted_session())[0] == 200
    assert [p[2] for p in stripe.posts] == [f"subscription=sub_123&price={p}" for p in OVERAGE]
    assert all(p[0].endswith("/v1/subscription_items") and p[1] == "POST" for p in stripe.posts)
    assert "quantity" not in "".join(p[2] for p in stripe.posts)
    assert stripe.gets[0][1]["Authorization"] == "Bearer rk_test_x"


def test_team_checkout_attaches(store, stripe):
    run_checkout(store, hosted_session(metadata={"price_id": "price_team_m"}))
    assert len(stripe.posts) == 2


def test_replay_adds_nothing_twice(store, stripe):
    run_checkout(store, hosted_session())
    run_checkout(store, hosted_session(), eid="evt_o2")  # a second event, same subscription
    webhook.Handler(store, FakeHosted()).attach_overage("sub_123", "pro")
    assert len(stripe.posts) == 2


def test_existing_overage_price_is_skipped(store, stripe):
    stripe.have.append(OVERAGE[0])
    run_checkout(store, hosted_session())
    assert [p[2] for p in stripe.posts] == [f"subscription=sub_123&price={OVERAGE[1]}"]


def test_attach_failure_alerts_and_keeps_the_upgrade(store, stripe, capsys):
    stripe.fail = True
    hosted = FakeHosted()
    status, _ = post(webhook.Handler(store, hosted),
                     evt("evt_o3", "checkout.session.completed", hosted_session()))
    assert status == 200 and hosted.calls[0][0] == "provision"
    assert store.get_json("billing/orders/cs_test_hostedHOSTED01.json")["status"] == "provisioned"
    out = capsys.readouterr().out
    assert "overage_attach_failed" in out and "sub_123" in out


def test_missing_key_alerts(store, stripe, monkeypatch, capsys):
    monkeypatch.delenv("STRIPE_BILLING_KEY")
    monkeypatch.setattr(common, "_secret_manager", lambda name: None)
    assert run_checkout(store, hosted_session())[0] == 200
    assert stripe.posts == [] and "overage_attach_failed" in capsys.readouterr().out


def test_not_attempted_for_sprint_dry_run_or_unset(store, stripe, monkeypatch):
    run_checkout(store, sprint_session(id="cs_test_sprintSPRINT01"))
    assert stripe.gets == []
    monkeypatch.setenv("DRY_RUN", "1")
    run_checkout(store, hosted_session(id="cs_test_dryDRYDRY0001"), eid="evt_o4")
    monkeypatch.setenv("DRY_RUN", "0")
    monkeypatch.delenv("OVERAGE_PRICE_IDS")
    run_checkout(store, hosted_session(id="cs_test_unsetUNSET001"), eid="evt_o5")
    assert stripe.gets == [] and stripe.posts == []


def test_late_provision_by_the_subscription_event_attaches_once(store, stripe):
    from test_billing import sub
    hosted = FakeHosted()
    h = webhook.Handler(store, hosted)
    # the checkout names no mapped price: it waits, and attaches nothing yet
    post(h, evt("evt_l1", "checkout.session.completed", hosted_session(metadata={})))
    assert hosted.calls == [] and stripe.posts == []
    # the subscription event supplies the plan and provisions the order: attach now
    post(h, evt("evt_l2", "customer.subscription.created", sub(price="price_team_m")))
    assert [c[0] for c in hosted.calls] == ["provision"]
    assert [p[2] for p in stripe.posts] == [f"subscription=sub_123&price={p}" for p in OVERAGE]
    # retries and later events add nothing twice
    post(h, evt("evt_l2", "customer.subscription.created", sub(price="price_team_m")))
    post(h, evt("evt_l3", "customer.subscription.updated", sub(price="price_team_m")))
    post(h, evt("evt_l4", "checkout.session.completed", hosted_session(metadata={})))
    assert len(stripe.posts) == 2


def test_late_upgrade_of_an_org_attaches(store, stripe):
    from test_billing import REF, sub
    hosted = FakeHosted()
    h = webhook.Handler(store, hosted)
    post(h, evt("evt_u1", "checkout.session.completed",
                hosted_session(metadata={}, client_reference_id=REF)))
    post(h, evt("evt_u2", "customer.subscription.created", sub(price="price_pro")))
    assert [c[0] for c in hosted.calls] == ["org_plan", "status"]
    assert len(stripe.posts) == 2


def test_late_provision_of_an_unmetered_plan_attaches_nothing(store, stripe, monkeypatch):
    from test_billing import sub
    monkeypatch.setenv("PLAN_PRICE_IDS", "enterprise=price_ent;pro=price_pro")
    hosted = FakeHosted()
    h = webhook.Handler(store, hosted)
    post(h, evt("evt_f1", "checkout.session.completed", hosted_session(metadata={})))
    post(h, evt("evt_f2", "customer.subscription.created", sub(price="price_ent")))
    assert hosted.calls[0][0] == "provision" and hosted.calls[0][1]["plan"] == "enterprise"
    assert stripe.gets == [] and stripe.posts == []
