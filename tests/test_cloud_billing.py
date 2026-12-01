"""hotato cloud, hosted operation: the operator API (tenants, suspension, usage).
Self-hosted installs never set the admin token, so these routes 404 there."""

from __future__ import annotations

import datetime as dt
import re

import pytest

for _mod in ("fastapi", "sqlalchemy", "jinja2", "argon2", "cryptography", "httpx", "multipart"):
    pytest.importorskip(_mod)

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import select  # noqa: E402

from hotato.cloud import db as m  # noqa: E402
from hotato.cloud.app import create_app  # noqa: E402
from hotato.cloud.config import Settings  # noqa: E402
from hotato.cloud.security import new_secret_token, sha256_hex  # noqa: E402

SECRET = "test-secret-test-secret-test-secret"
ADMIN = "admin-token-admin-token-admin"
PW = "correct horse battery"
CSRF_RE = re.compile(r'name="csrf_token" value="([0-9a-f]+)"')
H = {"Authorization": f"Bearer {ADMIN}"}


def make_app(admin_token=ADMIN):
    return create_app(Settings.from_env(secret=SECRET, database_url="sqlite://",
                                        allow_signup=False, admin_token=admin_token))


def iso(delta_h=0):
    return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=delta_h)).isoformat()


def event(call_id):
    return {"schema": "hotato.monitorevent.v1", "call_id": call_id, "stack": "vapi",
            "agent_id": "a", "started_at": iso(1), "duration_s": 30.0, "score": 0.9,
            "incidents": [], "alerts_fired": [], "report_path": None, "scored_at": iso(0)}


def period():
    now = dt.datetime.now(dt.timezone.utc)
    return int((now - dt.timedelta(days=3)).timestamp()), int((now + dt.timedelta(days=27)).timestamp())


def provision(c, ext="sub_1", **kw):
    start, end = period()
    body = {"external_id": ext, "email": "buyer@example.com", "org_name": "Acme",
            "customer_id": "cus_1", "status": "active", "period_start": start, "period_end": end}
    body.update(kw)
    return c.post("/api/admin/v1/tenants", json=body, headers=H)


def project_token(app, org_id):
    with app.state.sessions() as db:
        proj = db.scalar(select(m.Project).where(m.Project.org_id == org_id))
        raw = new_secret_token("hto_")
        db.add(m.ApiToken(project_id=proj.id, name="t", token_hash=sha256_hex(raw), hint=raw[:8]))
        db.commit()
        return proj.id, raw


def test_admin_routes_absent_without_token():
    c = TestClient(make_app(admin_token=""))
    assert c.get("/api/admin/v1/tenants", headers=H).status_code == 404
    assert c.post("/api/admin/v1/tenants", json={"external_id": "x"}, headers=H).status_code == 404


def test_short_admin_token_is_off():
    c = TestClient(make_app(admin_token="short"))
    assert c.get("/api/admin/v1/tenants", headers={"Authorization": "Bearer short"}).status_code == 404


def test_admin_rejects_wrong_token():
    c = TestClient(make_app())
    r = c.get("/api/admin/v1/tenants", headers={"Authorization": "Bearer nope-nope-nope-nope"})
    assert r.status_code == 401
    assert c.get("/api/admin/v1/tenants").status_code == 401


def test_provision_is_idempotent_and_invite_makes_owner():
    app = make_app()
    c = TestClient(app, follow_redirects=False)
    r = provision(c)
    assert r.status_code == 200, r.text
    first = r.json()
    assert first["created"] is True and first["invite_path"].startswith("/invite/")
    again = provision(c).json()
    assert again["created"] is False and again["org_id"] == first["org_id"]
    assert again["invite_path"] is None
    with app.state.sessions() as db:
        assert db.scalar(select(m.Org).where(m.Org.id == first["org_id"])).name == "Acme"
        assert len(db.scalars(select(m.OrgBilling)).all()) == 1
    # the buyer opens the invite and becomes the owner, with signup closed
    page = c.get(first["invite_path"])
    tok = CSRF_RE.search(page.text).group(1)
    r = c.post(first["invite_path"], data={"email": "buyer@example.com", "password": PW,
                                           "csrf_token": tok})
    assert r.status_code == 303 and r.headers["location"].startswith("/p/")
    with app.state.sessions() as db:
        mem = db.scalar(select(m.Membership).where(m.Membership.org_id == first["org_id"]))
        assert mem.role == "owner"
    assert c.get(r.headers["location"]).status_code == 200
    # the invite is single use; a fresh one can be issued
    other = TestClient(app, follow_redirects=False)
    tok2 = CSRF_RE.search(other.get("/login").text).group(1)
    assert other.post(first["invite_path"], data={"email": "x@example.com", "password": PW,
                                                  "csrf_token": tok2}).status_code == 404
    r = c.post("/api/admin/v1/tenants/sub_1/invite", headers=H)
    assert r.json()["invite_path"].startswith("/invite/")


def test_suspend_blocks_app_and_ingest_then_restore():
    app = make_app()
    c = TestClient(app, follow_redirects=False)
    org_id = provision(c).json()["org_id"]
    pid, tok = project_token(app, org_id)
    auth = {"Authorization": f"Bearer {tok}"}
    url = f"/api/v1/projects/{pid}/events"
    assert c.post(url, json=event("c1"), headers=auth).status_code == 201
    r = c.post("/api/admin/v1/tenants/sub_1/status", json={"status": "suspended"}, headers=H)
    assert r.status_code == 200 and r.json()["status"] == "suspended"
    r = c.post(url, json=event("c2"), headers=auth)
    assert r.status_code == 402 and "suspended" in r.json()["error"]
    c.post("/api/admin/v1/tenants/sub_1/status", json={"status": "active"}, headers=H)
    assert c.post(url, json=event("c2"), headers=auth).status_code == 201


def test_bad_status_and_unknown_tenant():
    c = TestClient(make_app())
    assert provision(c, status="paused").status_code == 422
    assert provision(c, external_id="").status_code == 422
    r = c.post("/api/admin/v1/tenants/nope/status", json={"status": "active"}, headers=H)
    assert r.status_code == 404


def test_usage_counts_first_sight_inside_the_period_only():
    app = make_app()
    c = TestClient(app)
    org_id = provision(c).json()["org_id"]
    pid, tok = project_token(app, org_id)
    auth = {"Authorization": f"Bearer {tok}"}
    url = f"/api/v1/projects/{pid}/events"
    c.post(url, json=[event("a"), event("b")], headers=auth)
    c.post(url, json=event("a"), headers=auth)  # re-sent: updates, never counts twice
    c.post(url, json=[event("c"), event("c")], headers=auth)  # duplicate inside one batch
    t = c.get("/api/admin/v1/tenants", headers=H).json()["tenants"]
    assert len(t) == 1
    old = {k: t[0][k] for k in ("external_id", "org_id", "customer_id", "status",
                                "period_start", "period_end", "calls_in_period")}
    assert old == {"external_id": "sub_1", "org_id": org_id, "customer_id": "cus_1",
                   "status": "active", "period_start": t[0]["period_start"],
                   "period_end": t[0]["period_end"], "calls_in_period": 3}
    assert t[0]["plan"] == "free" and t[0]["self_serve"] is False
    assert t[0]["usage"] == {"scored_calls": 3, "sim_minutes": 0.0}
    # a period that has not started yet counts nothing
    now = dt.datetime.now(dt.timezone.utc)
    c.post("/api/admin/v1/tenants/sub_1/status", headers=H, json={
        "status": "active", "period_start": (now + dt.timedelta(days=1)).isoformat(),
        "period_end": (now + dt.timedelta(days=31)).isoformat()})
    assert c.get("/api/admin/v1/tenants", headers=H).json()["tenants"][0]["calls_in_period"] == 0


def test_self_hosted_org_has_no_billing_gate():
    app = create_app(Settings.from_env(secret=SECRET, database_url="sqlite://", allow_signup=True))
    c = TestClient(app, follow_redirects=False)
    tok = CSRF_RE.search(c.get("/signup").text).group(1)
    r = c.post("/signup", data={"email": "a@example.com", "password": PW, "org_name": "Self",
                                "csrf_token": tok})
    assert r.status_code == 303
    assert c.get(r.headers["location"]).status_code == 200
