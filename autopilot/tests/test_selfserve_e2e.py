"""Self-serve hosted Free, end to end and offline: a visitor signs up by emailed link on the
hosted app (src/hotato/cloud), lands on Free, hits the Free allowance (402), pays the Pro
Payment Link the /billing page hands out, and the billing webhook (billing/webhook.py, fed a
Stripe test-mode event signed with a test secret) upgrades that same organisation through the
app's operator API. Cancelling the subscription puts it back on Free. The webhook reaches the
app through HostedAdmin with an opener that forwards to the app in process: no network."""
import email
import io
import json
import os
import re
import sys
import time
import urllib.error
from urllib.parse import parse_qs, urlsplit

import pytest

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                   "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)
for _mod in ("fastapi", "sqlalchemy", "jinja2", "argon2", "cryptography", "httpx", "multipart"):
    pytest.importorskip(_mod)
# this tree's app (run with PYTHONPATH=../src when another checkout is installed)
pytest.importorskip("hotato.cloud.emailauth")

import common  # noqa: E402
from billing import stripe_sig, webhook  # noqa: E402
from billing.hosted import HostedAdmin  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from hotato.cloud import db as m  # noqa: E402
from hotato.cloud.app import create_app  # noqa: E402
from hotato.cloud.config import Settings  # noqa: E402
from hotato.cloud.security import new_secret_token, sha256_hex  # noqa: E402

APP_SECRET = "e2e-secret-e2e-secret-e2e-secret"
ADMIN = "e2e-admin-token-e2e-admin-token"
WHSEC = "whsec_test_e2e"
PRO_LINK = "https://buy.stripe.com/test_pro"
CSRF_RE = re.compile(r'name="csrf_token" value="([0-9a-f]+)"')
LINK_RE = re.compile(r"/auth/email\?t=(\S+)")


class InProcess:
    """urllib opener for HostedAdmin that answers from the app's TestClient."""

    def __init__(self, client):
        self.c = client

    def __call__(self, req, timeout=None):
        r = self.c.request(req.get_method(), urlsplit(req.full_url).path, content=req.data,
                           headers=dict(req.header_items()))
        if r.status_code >= 400:
            raise urllib.error.HTTPError(req.full_url, r.status_code, "refused", {},
                                         io.BytesIO(r.content))
        return io.BytesIO(r.content)


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("DRY_RUN", "0")
    monkeypatch.setenv("PLAN_PRICE_IDS", "pro=price_pro_test;team=price_team_test")
    monkeypatch.delenv("OVERAGE_PRICE_IDS", raising=False)
    outbox = str(tmp_path / "outbox")
    app = create_app(Settings.from_env(
        secret=APP_SECRET, database_url="sqlite://", admin_token=ADMIN, allow_signup=True,
        plans=True, verify_email=True, mail_outbox=outbox, checkout_pro=PRO_LINK,
        checkout_team="https://buy.stripe.com/test_team", public_url="https://app.test"))
    admin_client = TestClient(app, base_url="https://app.test")
    hook = webhook.Handler(common.Store(local_dir=str(tmp_path / "state")),
                           HostedAdmin("https://app.test", ADMIN, opener=InProcess(admin_client)))
    return app, outbox, hook


def post_event(hook, eid, typ, obj, created):
    body = json.dumps({"id": eid, "type": typ, "created": created, "livemode": False,
                       "data": {"object": obj}}).encode()
    return hook.handle_request(body, stripe_sig.sign(body, WHSEC), WHSEC)


def subscription(status="active", price="price_pro_test"):
    return {"id": "sub_e2e", "object": "subscription", "status": status, "customer": "cus_e2e",
            "items": {"data": [{"current_period_start": 1700000000,
                                "current_period_end": 1702592000, "price": {"id": price}}]}}


def plan_of(app, org_id):
    with app.state.sessions() as db:
        return db.get(m.OrgBilling, org_id).plan


def test_free_signup_quota_and_upgrade_to_pro(world):
    app, outbox, hook = world
    c = TestClient(app, base_url="https://app.test", follow_redirects=False)

    def csrf(path):
        return CSRF_RE.search(c.get(path).text).group(1)

    # 0. the operator's first account, so the next sign-up is a self-serve one
    r = c.post("/signup", data={"email": "op@hotato.test", "password": "operator password 1",
                                "org_name": "Operator", "csrf_token": csrf("/signup")})
    assert r.status_code == 303
    c.cookies.clear()

    # 1. sign up by emailed link
    r = c.post("/signup/email", data={"email": "dev@buyer.test", "org_name": "Buyer",
                                      "csrf_token": csrf("/signup")})
    assert r.status_code == 200
    (name,) = os.listdir(outbox)
    with open(os.path.join(outbox, name), encoding="utf-8") as fh:
        body = email.message_from_string(fh.read()).get_payload(decode=True).decode()
    tok = LINK_RE.search(body).group(1)
    page = c.get(f"/auth/email?t={tok}")
    r = c.post("/auth/email", data={"t": tok,
                                    "csrf_token": CSRF_RE.search(page.text).group(1)})
    pid = re.search(r"/p/([0-9a-f]+)/", r.headers["location"]).group(1)
    with app.state.sessions() as db:
        org_id = db.get(m.Project, pid).org_id
    assert plan_of(app, org_id) == "free"

    # 2. the Free allowance holds (500 scored calls a month)
    raw = new_secret_token("hto_")
    with app.state.sessions() as db:
        db.add(m.ApiToken(project_id=pid, name="ci", token_hash=sha256_hex(raw), hint=raw[:8]))
        for i in range(500):
            db.add(m.CallUsage(org_id=org_id, project_id=pid, call_id=f"c{i}"))
        db.commit()
    iso = "2026-12-02T10:00:00+00:00"
    ev = {"schema": "hotato.monitorevent.v1", "call_id": "c-over", "stack": "vapi",
          "agent_id": "a", "started_at": iso, "duration_s": 30.0, "score": 0.9, "incidents": [],
          "alerts_fired": [], "report_path": None, "scored_at": iso}
    auth = {"Authorization": f"Bearer {raw}"}
    r = c.post(f"/api/v1/projects/{pid}/events", json=ev, headers=auth)
    assert r.status_code == 402 and r.json()["upgrade_url"] == "/billing"

    # 3. /billing hands out the Pro Payment Link with the signed org reference
    billing = c.get("/billing").text
    href = re.search(r'href="(%s\?[^"]+)"' % re.escape(PRO_LINK), billing).group(1)
    q = parse_qs(urlsplit(href.replace("&amp;", "&")).query)
    ref = q["client_reference_id"][0]
    assert ref.startswith(org_id + "_") and q["prefilled_email"] == ["dev@buyer.test"]

    # 4. Stripe (test mode) reports the paid checkout; the webhook upgrades the org in place
    t0 = int(time.time())
    assert post_event(hook, "evt_sub1", "customer.subscription.created", subscription(), t0)[0] \
        == 200
    session = {"id": "cs_test_e2eE2Ee2eE2E01", "object": "checkout.session",
               "mode": "subscription", "payment_status": "paid", "subscription": "sub_e2e",
               "customer": "cus_e2e", "client_reference_id": ref, "amount_total": 9900,
               "currency": "usd", "customer_details": {"email": "dev@buyer.test"},
               "metadata": {"price_id": "price_pro_test"}}
    status, out = post_event(hook, "evt_chk1", "checkout.session.completed", session, t0 + 1)
    assert status == 200 and out["result"]["status"] == "provisioned", out
    order = hook.store.get_json("billing/orders/cs_test_e2eE2Ee2eE2E01.json")
    assert order["upgraded"] is True and order["org_id"] == org_id and order["plan"] == "pro"
    assert plan_of(app, org_id) == "pro"
    assert c.post(f"/api/v1/projects/{pid}/events", json=ev, headers=auth).status_code == 201

    # 5. a cancelled subscription returns the org to Free; its data stays
    post_event(hook, "evt_sub2", "customer.subscription.deleted",
               subscription(status="canceled"), t0 + 2)
    assert plan_of(app, org_id) == "free"
    with app.state.sessions() as db:
        assert db.get(m.Project, pid) is not None
