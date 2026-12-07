"""hotato cloud, hosted plans: the plan table, monthly usage, the Free-plan 402,
Free on signup, the /billing page and the operator plan endpoints."""

from __future__ import annotations

import datetime as dt
import re
from urllib.parse import parse_qs, urlsplit

import pytest

for _mod in ("fastapi", "sqlalchemy", "jinja2", "argon2", "cryptography", "httpx", "multipart"):
    pytest.importorskip(_mod)

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import select, text  # noqa: E402

from hotato.cloud import db as m  # noqa: E402
from hotato.cloud import plans, usage  # noqa: E402
from hotato.cloud.app import create_app  # noqa: E402
from hotato.cloud.config import Settings  # noqa: E402
from hotato.cloud.security import (  # noqa: E402
    checkout_ref,
    checkout_ref_ok,
    new_secret_token,
    sha256_hex,
)

SECRET = "test-secret-test-secret-test-secret"
ADMIN = "admin-token-admin-token-admin"
PW = "correct horse battery"
CSRF_RE = re.compile(r'name="csrf_token" value="([0-9a-f]+)"')
H = {"Authorization": f"Bearer {ADMIN}"}
HREF_RE = re.compile(r'<a class="btn[^"]*" href="([^"]+)">([^<]+)</a>')


def make_app(**kw):
    kw.setdefault("allow_signup", True)
    kw.setdefault("plans", True)
    return create_app(Settings.from_env(secret=SECRET, database_url="sqlite://",
                                        admin_token=kw.pop("admin_token", ADMIN), **kw))


class Browser:
    def __init__(self, app):
        self.app = app
        self.c = TestClient(app, follow_redirects=False)

    def csrf(self, path="/login"):
        return CSRF_RE.search(self.c.get(path).text).group(1)

    def post(self, path, data, form_page=None):
        data = dict(data, csrf_token=self.csrf(form_page or path))
        return self.c.post(path, data=data)

    def signup(self, email, org="Acme", **extra):
        r = self.post("/signup", {"email": email, "password": PW, "org_name": org, **extra})
        assert r.status_code == 303, r.text
        self.pid = re.search(r"/p/([0-9a-f]+)/", r.headers["location"]).group(1)
        with self.app.state.sessions() as db:
            self.org_id = db.get(m.Project, self.pid).org_id
        return self


def token(app, pid):
    raw = new_secret_token("hto_")
    with app.state.sessions() as db:
        db.add(m.ApiToken(project_id=pid, name="t", token_hash=sha256_hex(raw), hint=raw[:8]))
        db.commit()
    return {"Authorization": f"Bearer {raw}"}


def iso(delta_h=0):
    return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=delta_h)).isoformat()


def event(call_id):
    return {"schema": "hotato.monitorevent.v1", "call_id": call_id, "stack": "vapi",
            "agent_id": "a", "started_at": iso(1), "duration_s": 30.0, "score": 0.9,
            "incidents": [], "alerts_fired": [], "report_path": None, "scored_at": iso(0)}


def testrun(run_id="run-1", turn_ts=(0.5, 42.0)):
    transcript = [{"role": "caller" if i % 2 == 0 else "agent", "text": "hi", "t": t}
                  for i, t in enumerate(turn_ts)]
    return {"schema": "hotato.testrun.v1", "run_id": run_id, "started_at": iso(2),
            "finished_at": iso(1), "agent": {"stack": "vapi", "id": "a"},
            "judge": {"provider": "ollama", "model": "m"},
            "cases": [{"case_id": "c", "name": "C", "persona": "p", "goal": "g", "repeats": 2,
                       "passed": 1, "pass_rate": 0.5, "pass_all": False, "criteria": [],
                       "runs": [{"run_index": 0, "tool_calls": [], "transcript": transcript,
                                 "verdicts": [], "error": None},
                                {"run_index": 1, "tool_calls": [], "transcript": [],
                                 "verdicts": [], "error": "timeout"}]}],
            "summary": {"cases": 1, "pass_rate": 0.5, "pass_all": 0}}


def fill_calls(app, org_id, pid, n, at=None):
    with app.state.sessions() as db:
        for i in range(n):
            db.add(m.CallUsage(org_id=org_id, project_id=pid, call_id=f"seed-{i}",
                               first_seen_at=at or m.utcnow()))
        db.commit()


def fill_sim(app, org_id, pid, seconds, at=None, run_id="seed"):
    with app.state.sessions() as db:
        db.add(m.SimUsage(org_id=org_id, project_id=pid, run_id=run_id, seconds=seconds,
                          first_seen_at=at or m.utcnow()))
        db.commit()


def billing_row(app, org_id):
    with app.state.sessions() as db:
        return db.get(m.OrgBilling, org_id)


# ----------------------------------------------------------------- plan table

def test_plan_table_is_the_single_frozen_source():
    free, pro, team, ent = (plans.PLANS[k] for k in ("free", "pro", "team", "enterprise"))
    assert (free.scored_calls, free.sim_minutes, free.seats, free.price_usd) == (500, 60, 3, 0)
    assert (pro.scored_calls, pro.sim_minutes, pro.seats, pro.price_usd) == (5000, 500, 5, 99)
    assert (team.scored_calls, team.sim_minutes, team.seats, team.price_usd) == (25000, 2500, 10, 499)
    assert "Review queue" in team.features and "Alert rules" in team.features
    assert ent.limit("scored_calls") is None and ent.price_usd is None
    assert free.hard_limits and not free.overage
    assert pro.overage and team.overage and not pro.hard_limits and not ent.overage
    assert dict(plans.OVERAGE_USD) == {"scored_calls": 0.02, "sim_minutes": 0.20}
    with pytest.raises(TypeError):
        plans.PLANS["free"] = pro
    with pytest.raises(AttributeError):
        free.scored_calls = 1
    assert plans.is_plan("team") and not plans.is_plan("gold") and not plans.is_plan(None)


# ---------------------------------------------------------------------- usage

def test_current_period_is_the_calendar_month():
    p = usage.current_period(dt.datetime(2026, 12, 31, 23, 59))
    assert p == (dt.datetime(2026, 12, 1), dt.datetime(2027, 1, 1))
    assert usage.current_period(dt.datetime(2027, 1, 1)).start == dt.datetime(2027, 1, 1)


def test_usage_counts_each_month_apart_across_the_boundary():
    app = make_app()
    b = Browser(app).signup("a@example.com")
    nov_end = dt.datetime(2026, 11, 30, 23, 59, 59)
    dec_start = dt.datetime(2026, 12, 1, 0, 0, 0)
    fill_calls(app, b.org_id, b.pid, 2, at=nov_end)
    with app.state.sessions() as db:
        db.add(m.CallUsage(org_id=b.org_id, project_id=b.pid, call_id="dec", first_seen_at=dec_start))
        db.commit()
    fill_sim(app, b.org_id, b.pid, 90, at=nov_end, run_id="nov")
    fill_sim(app, b.org_id, b.pid, 30, at=dec_start, run_id="dec")
    with app.state.sessions() as db:
        nov = usage.usage_for(db, b.org_id, usage.current_period(nov_end))
        dec = usage.usage_for(db, b.org_id, usage.current_period(dec_start))
    assert nov == {"scored_calls": 2, "sim_minutes": 1.5}
    assert dec == {"scored_calls": 1, "sim_minutes": 0.5}


def test_test_run_records_simulation_minutes_once():
    app = make_app()
    b = Browser(app).signup("a@example.com")
    auth = token(app, b.pid)
    url = f"/api/v1/projects/{b.pid}/testruns"
    assert b.c.post(url, json=testrun(turn_ts=(1.0, 120.0)), headers=auth).status_code == 201
    assert b.c.post(url, json=testrun(turn_ts=(1.0, 60.0)), headers=auth).status_code == 201
    with app.state.sessions() as db:
        rows = db.scalars(select(m.SimUsage)).all()
        assert len(rows) == 1 and rows[0].seconds == 60.0  # re-sent: updated, not added
        assert usage.usage_for(db, b.org_id, usage.current_period())["sim_minutes"] == 1.0


# ----------------------------------------------------------------- enforcement

def test_free_org_at_call_limit_gets_402_body():
    app = make_app()
    b = Browser(app).signup("a@example.com")
    auth = token(app, b.pid)
    url = f"/api/v1/projects/{b.pid}/events"
    fill_calls(app, b.org_id, b.pid, 499)
    assert b.c.post(url, json=event("last"), headers=auth).status_code == 201
    r = b.c.post(url, json=event("over"), headers=auth)
    assert r.status_code == 402
    assert r.json() == {"ok": False, "error": "plan_limit", "metric": "scored_calls",
                        "limit": 500, "used": 500, "upgrade_url": "/billing"}
    # a call already counted is re-sent freely; nothing was written for the refused one
    assert b.c.post(url, json=event("last"), headers=auth).status_code == 201
    with app.state.sessions() as db:
        assert db.scalar(select(m.Call).where(m.Call.call_id == "over")) is None


def test_free_org_at_minute_limit_gets_402_for_a_new_test_run():
    app = make_app()
    b = Browser(app).signup("a@example.com")
    auth = token(app, b.pid)
    url = f"/api/v1/projects/{b.pid}/testruns"
    assert b.c.post(url, json=testrun("kept"), headers=auth).status_code == 201
    fill_sim(app, b.org_id, b.pid, 60 * 60)
    r = b.c.post(url, json=testrun("new"), headers=auth)
    assert r.status_code == 402
    body = r.json()
    assert body["error"] == "plan_limit" and body["metric"] == "sim_minutes"
    assert body["limit"] == 60 and body["used"] >= 60 and body["upgrade_url"] == "/billing"
    assert b.c.post(url, json=testrun("kept"), headers=auth).status_code == 201


def test_free_batch_that_would_pass_the_allowance_is_refused_whole(monkeypatch):
    from hotato.cloud import api
    monkeypatch.setattr(api, "IN_CHUNK", 7)  # the known-call lookup spans several chunks
    app = make_app()
    b = Browser(app).signup("a@example.com")
    auth = token(app, b.pid)
    url = f"/api/v1/projects/{b.pid}/events"
    assert b.c.post(url, json=[event(f"c{i}") for i in range(498)], headers=auth).status_code == 201
    r = b.c.post(url, json=[event("n1"), event("n2"), event("n3")], headers=auth)
    assert r.status_code == 402 and r.json()["used"] == 498
    with app.state.sessions() as db:
        assert db.scalar(select(m.Call).where(m.Call.call_id == "n1")) is None
    # known calls plus exactly the room left is taken
    batch = [event(f"c{i}") for i in range(498)] + [event("n1"), event("n2")]
    assert b.c.post(url, json=batch, headers=auth).status_code == 201
    assert b.c.post(url, json=event("n3"), headers=auth).status_code == 402


def test_free_resent_run_cannot_grow_past_the_minutes():
    app = make_app()
    b = Browser(app).signup("a@example.com")
    auth = token(app, b.pid)
    url = f"/api/v1/projects/{b.pid}/testruns"
    fill_sim(app, b.org_id, b.pid, 59 * 60)
    assert b.c.post(url, json=testrun("r", turn_ts=(1.0, 30.0)), headers=auth).status_code == 201
    r = b.c.post(url, json=testrun("r", turn_ts=(1.0, 600.0)), headers=auth)
    assert r.status_code == 402 and r.json()["metric"] == "sim_minutes"
    assert b.c.post(url, json=testrun("r", turn_ts=(1.0, 20.0)), headers=auth).status_code == 201
    r = b.c.post(url, json=testrun("big", turn_ts=(1.0, 120.0)), headers=auth)
    assert r.status_code == 402  # 59.33 used + 2 > 60


def test_free_org_seats_are_a_hard_limit():
    app = make_app()
    owner = Browser(app).signup("owner@example.com")
    settings_page = f"/p/{owner.pid}/settings"

    def invite():
        return owner.post(f"/p/{owner.pid}/settings/invites", {"role": "member"},
                          form_page=settings_page)

    links = [re.search(r"http://testserver(/invite/[A-Za-z0-9_\-]+)", invite().text).group(1)
             for _ in range(3)]
    for i, link in enumerate(links[:2]):
        r = Browser(app).post(link, {"email": f"m{i}@example.com", "password": PW})
        assert r.status_code == 303
    r = Browser(app).post(links[2], {"email": "m3@example.com", "password": PW})
    assert r.status_code == 402 and "3 of the 3 seats" in r.text
    with app.state.sessions() as db:
        assert db.scalar(select(m.User).where(m.User.email == "m3@example.com")) is None
    assert invite().status_code == 402
    # a paid plan lifts it
    owner.c.post(f"/api/admin/v1/orgs/{owner.org_id}/plan", headers=H,
                 json={"plan": "pro", "external_id": "sub_s"})
    assert Browser(app).post(links[2], {"email": "m3@example.com", "password": PW}).status_code == 303


@pytest.mark.parametrize("plan", ["pro", "team", "enterprise"])
def test_paid_plans_never_block_on_usage(plan):
    app = make_app()
    b = Browser(app).signup("a@example.com")
    r = b.c.post(f"/api/admin/v1/orgs/{b.org_id}/plan", headers=H,
                 json={"plan": plan, "external_id": "sub_" + plan})
    assert r.status_code == 200, r.text
    auth = token(app, b.pid)
    fill_calls(app, b.org_id, b.pid, 600)
    fill_sim(app, b.org_id, b.pid, 61 * 60)
    assert b.c.post(f"/api/v1/projects/{b.pid}/events", json=event("x"),
                    headers=auth).status_code == 201
    assert b.c.post(f"/api/v1/projects/{b.pid}/testruns", json=testrun(),
                    headers=auth).status_code == 201


def test_plans_off_never_limits():
    app = make_app(plans=False)
    b = Browser(app).signup("a@example.com")
    assert billing_row(app, b.org_id) is None
    with app.state.sessions() as db:  # even a Free row is inert with plans off
        db.add(m.OrgBilling(org_id=b.org_id, external_id="sub_x", plan="free"))
        db.commit()
    fill_calls(app, b.org_id, b.pid, 500)
    assert b.c.post(f"/api/v1/projects/{b.pid}/events", json=event("x"),
                    headers=token(app, b.pid)).status_code == 201
    assert b.c.get("/billing").status_code == 404


def test_console_plan_limit_page_has_upgrade_button():
    app = make_app()

    @app.get("/limit-probe")
    def _probe():
        raise usage.PlanLimit("org123", "scored_calls", 500, 500)

    r = TestClient(app).get("/limit-probe")
    assert r.status_code == 402
    assert "Plan limit reached" in r.text and "500 of the 500 scored calls" in r.text
    assert '<a class="btn" href="/billing?org=org123">Upgrade</a>' in r.text


# --------------------------------------------------------------------- signup

def test_signup_lands_on_free():
    app = make_app()
    b = Browser(app).signup("a@example.com")
    row = billing_row(app, b.org_id)
    assert row.plan == "free" and row.status == "active"
    assert row.external_id == m.SELF_SERVE_PREFIX + b.org_id and row.customer_id is None
    t = b.c.get("/api/admin/v1/tenants", headers=H).json()["tenants"]
    assert t[0]["plan"] == "free" and t[0]["self_serve"] is True and t[0]["calls_in_period"] is None


def test_first_user_with_signup_closed_has_no_plan():
    app = make_app(allow_signup=False)
    b = Browser(app).signup("op@example.com", token=ADMIN)   # closed: the admin token
    assert billing_row(app, b.org_id) is None
    assert Browser(app).c.post("/signup", data={"csrf_token": "x"}).status_code == 403


# -------------------------------------------------------------------- billing

def test_billing_page_for_owner():
    app = make_app(checkout_pro="https://buy.stripe.com/test_pro",
                   checkout_team="https://buy.stripe.com/test_team?locale=en",
                   billing_portal_url="https://billing.stripe.com/p/login/x")
    b = Browser(app).signup("owner+a@example.com")
    fill_calls(app, b.org_id, b.pid, 125)
    fill_sim(app, b.org_id, b.pid, 15 * 60)
    r = b.c.get("/billing")
    assert r.status_code == 200
    html = r.text
    assert ">Free<" in html and "Calendar month, UTC" in html
    assert '<progress id="m-scored_calls" max="500" value="125">' in html
    assert '<progress id="m-sim_minutes" max="60" value="15.0">' in html
    assert "125 of 500" in html and "1 / 3" in html
    assert 'href="https://billing.stripe.com/p/login/x">Manage billing' in html
    links = {label: href for href, label in HREF_RE.findall(html)}
    pro = urlsplit(links["Upgrade to Pro"].replace("&amp;", "&"))
    assert pro.netloc == "buy.stripe.com" and pro.path == "/test_pro"
    ref = checkout_ref(SECRET, b.org_id)
    assert ref.startswith(b.org_id + "_") and len(ref) == len(b.org_id) + 33
    assert parse_qs(pro.query) == {"client_reference_id": [ref],
                                   "prefilled_email": ["owner+a@example.com"]}
    assert "prefilled_email=owner%2Ba%40example.com" in links["Upgrade to Pro"]
    team = parse_qs(urlsplit(links["Upgrade to Team"].replace("&amp;", "&")).query)
    assert team == {"locale": ["en"], "client_reference_id": [ref],
                    "prefilled_email": ["owner+a@example.com"]}
    # the project nav carries the entry for an owner
    assert f'href="/billing?org={b.org_id}">Billing' in b.c.get(f"/p/{b.pid}/").text
    assert b.c.get(f"/billing?org={b.org_id}").status_code == 200


def test_billing_page_refused_for_member():
    app = make_app()
    owner = Browser(app).signup("owner@example.com")
    r = owner.post(f"/p/{owner.pid}/settings/invites", {"role": "member"},
                   form_page=f"/p/{owner.pid}/settings")
    link = re.search(r"http://testserver(/invite/[A-Za-z0-9_\-]+)", r.text).group(1)
    member = Browser(app)
    r = member.post(link, {"email": "member@example.com", "password": PW})
    assert r.status_code == 303
    assert member.c.get(f"/billing?org={owner.org_id}").status_code == 403
    assert member.c.get("/billing").status_code == 403
    assert "/billing" not in member.c.get(f"/p/{owner.pid}/").text
    assert Browser(app).c.get("/billing").status_code == 303  # signed out: to login
    stranger = Browser(app).signup("x@example.com", "Other")
    assert stranger.c.get(f"/billing?org={owner.org_id}").status_code == 404


def test_empty_checkout_link_falls_back():
    app = make_app(billing_url="https://example.com/billing")
    b = Browser(app).signup("a@example.com")
    links = {label: href for href, label in HREF_RE.findall(b.c.get("/billing").text)}
    assert links["Upgrade to Pro"] == "https://example.com/billing"
    assert links["Upgrade to Team"] == "https://example.com/billing"
    assert "Manage billing" not in links

    app = make_app(billing_email="sales@example.com")
    b = Browser(app).signup("a@example.com")
    links = {label: href for href, label in HREF_RE.findall(b.c.get("/billing").text)}
    assert links["Upgrade to Pro"].startswith("mailto:sales@example.com?subject=Upgrade%20Acme")
    assert links["Contact us"].startswith("mailto:sales@example.com")

    app = make_app()
    b = Browser(app).signup("a@example.com")
    html = b.c.get("/billing").text
    assert "Upgrade to Pro" not in html  # never a dead button
    # no route to promise: no upgrade line for the plan, no setting names, no dead contact button
    assert "set up through our team" not in html and "Upgrade to Team" not in html
    assert "HOTATO_CLOUD" not in html and "operator" not in html and "Contact us" not in html

    # a link that is not http(s) is never used
    app = make_app(checkout_pro="javascript:alert(1)", billing_url="https://example.com/b",
                   billing_portal_url="javascript:x")
    b = Browser(app).signup("a@example.com")
    html = b.c.get("/billing").text
    assert "javascript:" not in html
    links = {label: href for href, label in HREF_RE.findall(html)}
    assert links["Upgrade to Pro"] == "https://example.com/b"


def test_checkout_params_replace_same_named_keys():
    from hotato.cloud.web import with_query
    out = with_query("https://buy.stripe.com/x?prefilled_email=old%40x.com&locale=fr#f",
                     client_reference_id="o1", prefilled_email="a+b@example.com")
    assert out == ("https://buy.stripe.com/x?locale=fr&client_reference_id=o1"
                   "&prefilled_email=a%2Bb%40example.com#f")


def test_billing_page_shows_overage_for_pro():
    app = make_app(checkout_team="https://buy.stripe.com/t")
    b = Browser(app).signup("a@example.com")
    b.c.post(f"/api/admin/v1/orgs/{b.org_id}/plan", headers=H,
             json={"plan": "pro", "external_id": "sub_9"})
    fill_calls(app, b.org_id, b.pid, 5010)
    html = b.c.get("/billing").text
    assert ">Pro<" in html and "Current plan" in html
    assert "10 scored calls past the allowance, billed at $0.02 each" in html
    assert "Upgrade to Pro" not in html and "Upgrade to Team" in html


# -------------------------------------------------------------- operator API

def test_admin_plan_set_and_get():
    app = make_app()
    c = TestClient(app)
    r = c.post("/api/admin/v1/tenants", headers=H,
               json={"external_id": "sub_1", "org_name": "Acme", "plan": "team"})
    assert r.status_code == 200 and r.json()["plan"] == "team"
    assert c.post("/api/admin/v1/tenants", headers=H,
                  json={"external_id": "sub_2"}).json()["plan"] == "free"
    # an update without plan keeps it; with plan sets it; a bad plan is refused
    assert c.post("/api/admin/v1/tenants", headers=H,
                  json={"external_id": "sub_1"}).json()["plan"] == "team"
    r = c.post("/api/admin/v1/tenants/sub_1/status", headers=H,
               json={"status": "active", "plan": "pro"})
    assert r.status_code == 200 and r.json()["plan"] == "pro"
    assert c.post("/api/admin/v1/tenants/sub_1/status", headers=H,
                  json={"status": "active"}).json()["plan"] == "pro"
    assert c.post("/api/admin/v1/tenants", headers=H,
                  json={"external_id": "sub_3", "plan": "gold"}).status_code == 422
    assert c.post("/api/admin/v1/tenants/sub_1/status", headers=H,
                  json={"status": "active", "plan": None}).status_code == 422
    rows = {t["external_id"]: t for t in c.get("/api/admin/v1/tenants", headers=H).json()["tenants"]}
    assert set(rows) == {"sub_1", "sub_2"}
    assert rows["sub_1"]["plan"] == "pro" and rows["sub_2"]["plan"] == "free"
    for t in rows.values():
        assert t["usage"] == {"scored_calls": 0, "sim_minutes": 0.0}
        assert "period_start" in t and t["usage_period"]["start"].endswith("T00:00:00+00:00")


def test_org_plan_endpoint_upgrades_a_self_serve_org_in_place():
    app = make_app()
    b = Browser(app).signup("a@example.com")
    auth = token(app, b.pid)
    fill_calls(app, b.org_id, b.pid, 500)
    assert b.c.post(f"/api/v1/projects/{b.pid}/events", json=event("x"),
                    headers=auth).status_code == 402
    r = b.c.post(f"/api/admin/v1/orgs/{b.org_id}/plan", headers=H,
                 json={"plan": "pro", "external_id": "sub_77", "customer_id": "cus_77"})
    assert r.status_code == 200
    assert r.json() == {"ok": True, "org_id": b.org_id, "plan": "pro", "external_id": "sub_77",
                        "customer_id": "cus_77", "status": "active"}
    row = billing_row(app, b.org_id)
    assert (row.plan, row.external_id, row.customer_id) == ("pro", "sub_77", "cus_77")
    assert b.c.post(f"/api/v1/projects/{b.pid}/events", json=event("x"),
                    headers=auth).status_code == 201
    # the linked subscription now drives the same row through the tenant routes
    r = b.c.post("/api/admin/v1/tenants/sub_77/status", headers=H, json={"status": "suspended"})
    assert r.json()["org_id"] == b.org_id
    # plan change with no external_id keeps the linked one
    b.c.post("/api/admin/v1/tenants/sub_77/status", headers=H, json={"status": "active"})
    r = b.c.post(f"/api/admin/v1/orgs/{b.org_id}/plan", headers=H, json={"plan": "team"})
    assert r.json()["external_id"] == "sub_77" and r.json()["plan"] == "team"


def test_org_plan_endpoint_refusals():
    app = make_app(plans=False)
    b = Browser(app).signup("a@example.com")
    other = Browser(app).signup("b@example.com", "Other")
    url = f"/api/admin/v1/orgs/{b.org_id}/plan"
    assert b.c.post(url, json={"plan": "pro", "external_id": "s"}).status_code == 401
    assert b.c.post("/api/admin/v1/orgs/nope/plan", headers=H,
                    json={"plan": "pro", "external_id": "s"}).status_code == 404
    assert b.c.post(url, headers=H, json={"plan": "gold", "external_id": "s"}).status_code == 422
    assert b.c.post(url, headers=H, json={"plan": "pro"}).status_code == 422  # no row, no id
    assert b.c.post(url, headers=H, json={"plan": "pro", "external_id": "s1"}).status_code == 200
    r = b.c.post(f"/api/admin/v1/orgs/{other.org_id}/plan", headers=H,
                 json={"plan": "pro", "external_id": "s1"})
    assert r.status_code == 409
    assert TestClient(make_app(admin_token="")).post(
        url, json={"plan": "pro", "external_id": "s"}).status_code == 404


def test_org_plan_endpoint_refuses_an_org_linked_to_another_customer():
    app = make_app()
    b = Browser(app).signup("a@example.com")
    url = f"/api/admin/v1/orgs/{b.org_id}/plan"
    assert b.c.post(url, headers=H, json={"plan": "team", "external_id": "sub_a",
                                          "customer_id": "cus_a"}).status_code == 200
    before = billing_row(app, b.org_id)
    # a buyer edits client_reference_id to this org and pays with their own customer
    r = b.c.post(url, headers=H, json={"plan": "pro", "external_id": "sub_x",
                                       "customer_id": "cus_x"})
    assert r.status_code == 409
    # a new subscription with no customer id cannot be checked, so it is refused too
    assert b.c.post(url, headers=H, json={"plan": "pro",
                                          "external_id": "sub_y"}).status_code == 409
    after = billing_row(app, b.org_id)
    assert (after.plan, after.external_id, after.customer_id) == (
        before.plan, before.external_id, before.customer_id) == ("team", "sub_a", "cus_a")
    # the same customer may change plan or subscription
    r = b.c.post(url, headers=H, json={"plan": "pro", "external_id": "sub_a2",
                                       "customer_id": "cus_a"})
    assert r.status_code == 200 and r.json()["external_id"] == "sub_a2"
    assert b.c.post(url, headers=H, json={"plan": "team"}).status_code == 200
    # an unknown org is a 404 and creates nothing
    with app.state.sessions() as db:
        n = len(db.scalars(select(m.OrgBilling)).all())
    assert b.c.post("/api/admin/v1/orgs/no-such-org/plan", headers=H,
                    json={"plan": "pro", "external_id": "sub_z",
                          "customer_id": "cus_z"}).status_code == 404
    with app.state.sessions() as db:
        assert len(db.scalars(select(m.OrgBilling)).all()) == n


def test_org_plan_endpoint_checks_the_signed_checkout_reference():
    app = make_app()
    b = Browser(app).signup("a@example.com")
    other = Browser(app).signup("b@example.com", "Other")
    url = f"/api/admin/v1/orgs/{b.org_id}/plan"
    good = checkout_ref(SECRET, b.org_id)
    assert re.fullmatch(r"[A-Za-z0-9_-]{8,200}", good)  # Stripe's client_reference_id alphabet
    assert checkout_ref_ok(SECRET, b.org_id, good)
    bad_refs = [b.org_id,                                   # the raw org id, unsigned
                checkout_ref(SECRET, other.org_id),         # signed for another org
                checkout_ref("another-secret-another-secret-x", b.org_id),
                good[:-1] + ("0" if good[-1] != "0" else "1"),
                good + "0", "", None, 7, "é" * 40]
    snap = lambda: (lambda r: r and (r.plan, r.external_id, r.customer_id))(  # noqa: E731
        billing_row(app, b.org_id))
    before = snap()
    for ref in bad_refs:
        r = b.c.post(url, headers=H, json={"plan": "pro", "external_id": "sub_r",
                                           "customer_id": "cus_r", "ref": ref})
        assert r.status_code == 403, ref
        assert snap() == before  # nothing changed
    r = b.c.post(url, headers=H, json={"plan": "pro", "external_id": "sub_r",
                                       "customer_id": "cus_r", "ref": good})
    assert r.status_code == 200 and r.json()["plan"] == "pro"
    # the operator, with the admin token and no ref, is unchanged
    assert b.c.post(f"/api/admin/v1/orgs/{other.org_id}/plan", headers=H,
                    json={"plan": "team", "external_id": "sub_o"}).status_code == 200


# ------------------------------------------------------------------ migration

def test_plan_column_is_added_to_an_older_database(tmp_path):
    engine = m.make_engine(f"sqlite:///{tmp_path / 'old.sqlite3'}")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE orgs (id VARCHAR(32) PRIMARY KEY, name VARCHAR(200), "
                          "created_at DATETIME)"))
        conn.execute(text(
            "CREATE TABLE org_billing (org_id VARCHAR(32) PRIMARY KEY REFERENCES orgs(id), "
            "external_id VARCHAR(200) NOT NULL UNIQUE, customer_id VARCHAR(200), "
            "status VARCHAR(20), period_start DATETIME, period_end DATETIME, updated_at DATETIME)"))
        conn.execute(text("INSERT INTO orgs (id, name) VALUES ('o1', 'Old'), ('o2', 'New')"))
        conn.execute(text("INSERT INTO org_billing (org_id, external_id, status) "
                          "VALUES ('o1', 'sub_old', 'active')"))
    assert "org_billing.plan" in m.ensure_schema(engine)
    assert m.ensure_schema(engine) == []  # idempotent
    sessions = m.make_session_factory(engine)
    with sessions() as db:
        assert db.get(m.OrgBilling, "o1").plan == plans.LEGACY_PLAN  # predates plans: unlimited
        db.add(m.OrgBilling(org_id="o2", external_id="sub_new"))
        db.commit()
        assert db.get(m.OrgBilling, "o2").plan == "free"
        assert db.scalar(select(m.SimUsage).limit(1)) is None  # new table created too
    # the app starts on that database and keeps the data
    app = create_app(Settings.from_env(secret=SECRET, database_url=str(engine.url),
                                       allow_signup=False))
    with app.state.sessions() as db:
        assert db.get(m.OrgBilling, "o1").external_id == "sub_old"


def test_settings_read_plan_env(monkeypatch):
    monkeypatch.setenv("HOTATO_CLOUD_PLANS", "true")
    monkeypatch.setenv("HOTATO_CLOUD_CHECKOUT_PRO", " https://buy.stripe.com/p ")
    monkeypatch.setenv("HOTATO_CLOUD_CHECKOUT_TEAM", "https://buy.stripe.com/t")
    monkeypatch.setenv("HOTATO_CLOUD_BILLING_PORTAL_URL", "https://billing.stripe.com/x")
    monkeypatch.setenv("HOTATO_CLOUD_BILLING_EMAIL", "sales@example.com")
    s = Settings.from_env(secret=SECRET)
    assert s.plans is True and s.checkout_pro == "https://buy.stripe.com/p"
    assert s.checkout_team == "https://buy.stripe.com/t"
    assert s.billing_portal_url == "https://billing.stripe.com/x"
    assert s.billing_email == "sales@example.com"
    monkeypatch.delenv("HOTATO_CLOUD_PLANS")
    assert Settings.from_env(secret=SECRET).plans is False


def test_checkout_settings_name_and_validate_the_links():
    from hotato.cloud import plans
    from hotato.cloud.config import Settings
    assert plans.checkout_env("pro") == "HOTATO_CLOUD_CHECKOUT_PRO"
    assert plans.checkout_env("team") == "HOTATO_CLOUD_CHECKOUT_TEAM"
    with pytest.raises(KeyError):
        plans.checkout_env("enterprise")
    st = Settings.from_env(secret="s" * 40, checkout_pro="https://buy.example.com/p",
                           checkout_team="javascript:alert(1)")
    assert plans.checkout_link(st, "pro") == "https://buy.example.com/p"
    assert plans.checkout_link(st, "team") == ""      # not an http(s) address: no link
    assert plans.checkout_link(st, "free") == ""


def test_upgrade_goes_from_the_usage_page_to_the_configured_link():
    app = make_app(checkout_pro="https://buy.example.com/pro", checkout_team="https://buy.example.com/team")
    b = Browser(app).signup("a@example.com")
    html = b.c.get("/billing").text
    links = {label: href for href, label in HREF_RE.findall(html)}
    assert links["Upgrade to Pro"].startswith("https://buy.example.com/pro?")
    assert "client_reference_id=" in links["Upgrade to Pro"]
    assert links["Upgrade to Team"].startswith("https://buy.example.com/team?")
    assert "set up through our team" not in html


def test_missing_checkout_settings_are_logged_not_shown(caplog):
    import logging

    from hotato.cloud import plans
    from hotato.cloud.config import Settings
    st = Settings.from_env(secret="s" * 40, plans=True, checkout_pro="https://buy.example.com/p")
    with caplog.at_level(logging.WARNING, logger="hotato.cloud.plans"):
        assert plans.log_missing_checkout(st) == ["HOTATO_CLOUD_CHECKOUT_TEAM"]
    assert "HOTATO_CLOUD_CHECKOUT_TEAM is unset" in caplog.text
    assert plans.log_missing_checkout(Settings.from_env(secret="s" * 40)) == []


def test_log_names_the_contact_settings_when_nothing_is_set(caplog):
    import logging

    from hotato.cloud import plans
    from hotato.cloud.config import Settings
    with caplog.at_level(logging.WARNING, logger="hotato.cloud.plans"):
        plans.log_missing_checkout(Settings.from_env(secret="s" * 40, plans=True))
    assert "HOTATO_CLOUD_CHECKOUT_PRO is unset; the Upgrade button for that plan is not shown" in caplog.text
    assert "HOTATO_CLOUD_BILLING_URL and HOTATO_CLOUD_BILLING_EMAIL are unset" in caplog.text
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="hotato.cloud.plans"):
        plans.log_missing_checkout(Settings.from_env(secret="s" * 40, plans=True,
                                                     billing_email="sales@example.com"))
    assert "falls back to the billing contact" in caplog.text
    assert "BILLING_URL and HOTATO_CLOUD_BILLING_EMAIL" not in caplog.text


def test_start_up_logs_the_unset_checkout_link(caplog):
    import logging
    with caplog.at_level(logging.WARNING, logger="hotato.cloud.plans"):
        make_app()
    assert "HOTATO_CLOUD_CHECKOUT_PRO is unset" in caplog.text


def test_limit_reached_notice_links_to_the_plans():
    app = make_app()
    b = Browser(app).signup("a@example.com")
    fill_calls(app, b.org_id, b.pid, 500)
    html = b.c.get("/billing").text
    assert "limit reached" in html and '<a href="#up">See plans</a>' in html
    assert 'aria-labelledby="up"' in html
