"""hotato cloud, sign-up and sign-in by emailed link (emailauth.py): the link flow,
one use, expiry, no account enumeration, the verify-email gate on the password
form, and a link-made organisation landing on Free with its hard limits."""

from __future__ import annotations

import datetime as dt
import email
import os
import re

import pytest

for _mod in ("fastapi", "sqlalchemy", "jinja2", "argon2", "cryptography", "httpx", "multipart"):
    pytest.importorskip(_mod)

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import func, select  # noqa: E402

from hotato.cloud import db as m  # noqa: E402
from hotato.cloud import emailauth  # noqa: E402
from hotato.cloud.app import create_app  # noqa: E402
from hotato.cloud.config import Settings  # noqa: E402
from hotato.cloud.security import new_secret_token, sha256_hex, verify_password  # noqa: E402

SECRET = "test-secret-test-secret-test-secret"
ADMIN = "admin-token-admin-token-admin"
CSRF_RE = re.compile(r'name="csrf_token" value="([0-9a-f]+)"')
LINK_RE = re.compile(r"(https?://\S+/auth/email\?t=(\S+))")
H = {"Authorization": f"Bearer {ADMIN}"}


@pytest.fixture
def outbox(tmp_path):
    return str(tmp_path / "outbox")


def make_app(outbox, **kw):
    kw.setdefault("allow_signup", True)
    kw.setdefault("plans", True)
    kw.setdefault("verify_email", True)
    return create_app(Settings.from_env(secret=SECRET, database_url="sqlite://",
                                        admin_token=ADMIN, mail_outbox=outbox, **kw))


def mails(outbox):
    if not os.path.isdir(outbox):
        return []
    out = []
    for name in sorted(os.listdir(outbox)):
        with open(os.path.join(outbox, name), encoding="utf-8") as fh:
            out.append(email.message_from_string(fh.read()))
    return out


def body_of(msg):
    return msg.get_payload(decode=True).decode()


def link_of(msg):
    return LINK_RE.search(body_of(msg)).group(2)


class Browser:
    def __init__(self, app):
        self.app = app
        self.c = TestClient(app, follow_redirects=False)

    def csrf(self, path):
        return CSRF_RE.search(self.c.get(path).text).group(1)

    def post(self, path, data, form_page):
        return self.c.post(path, data=dict(data, csrf_token=self.csrf(form_page)))

    def open_link(self, token):
        page = self.c.get(f"/auth/email?t={token}")
        assert page.status_code == 200, page.text
        csrf = CSRF_RE.search(page.text).group(1)
        return self.c.post("/auth/email", data={"t": token, "csrf_token": csrf})


def first_owner(app):
    """The first account (password form, with the admin token a closed install asks
    for), so later sign-ups are self-serve."""
    b = Browser(app)
    r = b.post("/signup", {"email": "op@example.com", "password": "correct horse battery",
                           "org_name": "Operator", "token": ADMIN}, "/signup")
    assert r.status_code == 303
    return b


def link_signup(app, outbox, addr="new@example.com", org="Acme"):
    b = Browser(app)
    r = b.post("/signup/email", {"email": addr, "org_name": org}, "/signup")
    assert r.status_code == 200 and "Check your email" in r.text
    return b, link_of(mails(outbox)[-1])


def test_signup_by_link_opens_a_free_workspace(outbox):
    app = make_app(outbox)
    first_owner(app)
    b, tok = link_signup(app, outbox)
    msg = mails(outbox)[-1]
    assert msg["To"] == "new@example.com" and "Confirm your email" in msg["Subject"]
    # opening the link (GET) only shows the confirm button: a mail scanner uses nothing up
    assert b.c.get(f"/auth/email?t={tok}").status_code == 200
    r = b.open_link(tok)
    assert r.status_code == 303
    pid = re.search(r"/p/([0-9a-f]+)/", r.headers["location"]).group(1)
    assert b.c.get(f"/p/{pid}/").status_code == 200  # signed in
    with app.state.sessions() as db:
        u = db.scalar(select(m.User).where(m.User.email == "new@example.com"))
        org = db.get(m.Org, db.get(m.Project, pid).org_id)
        bill = db.get(m.OrgBilling, org.id)
        assert org.name == "Acme" and bill.plan == "free"
        assert not verify_password(u.pw_hash, emailauth.NO_PASSWORD)  # no password signs in
    # one use only
    assert Browser(app).c.get(f"/auth/email?t={tok}").status_code == 400
    r = b.c.post("/auth/email", data={"t": tok, "csrf_token": b.csrf(f"/p/{pid}/")})
    assert r.status_code == 400


def test_free_limits_hold_for_a_link_made_org(outbox):
    app = make_app(outbox)
    first_owner(app)
    b, tok = link_signup(app, outbox)
    pid = re.search(r"/p/([0-9a-f]+)/", b.open_link(tok).headers["location"]).group(1)
    raw = new_secret_token("hto_")
    with app.state.sessions() as db:
        org_id = db.get(m.Project, pid).org_id
        db.add(m.ApiToken(project_id=pid, name="t", token_hash=sha256_hex(raw), hint=raw[:8]))
        now = m.utcnow()
        for i in range(500):
            db.add(m.CallUsage(org_id=org_id, project_id=pid, call_id=f"c{i}", first_seen_at=now))
        db.commit()
    iso = dt.datetime.now(dt.timezone.utc).isoformat()
    ev = {"schema": "hotato.monitorevent.v1", "call_id": "over", "stack": "vapi",
          "agent_id": "a", "started_at": iso, "duration_s": 30.0, "score": 0.9,
          "incidents": [], "alerts_fired": [], "report_path": None, "scored_at": iso}
    r = b.c.post(f"/api/v1/projects/{pid}/events", json=ev,
                 headers={"Authorization": f"Bearer {raw}"})
    assert r.status_code == 402 and r.json()["limit"] == 500


def test_signup_link_for_an_existing_account_signs_it_in_instead(outbox):
    app = make_app(outbox)
    first_owner(app)
    b, tok = link_signup(app, outbox, addr="op@example.com", org="Second")
    assert "sign-in link" in mails(outbox)[-1]["Subject"]
    r = b.open_link(tok)
    assert r.status_code == 303 and r.headers["location"] == "/"
    with app.state.sessions() as db:
        assert db.scalar(select(m.Org).where(m.Org.name == "Second")) is None


def test_login_link_and_no_enumeration(outbox):
    app = make_app(outbox)
    first_owner(app)
    b = Browser(app)
    unknown = b.post("/login/email", {"email": "nobody@example.com"}, "/login")
    known = b.post("/login/email", {"email": "op@example.com", "next": "/billing"}, "/login")
    assert unknown.status_code == known.status_code == 200
    assert "Check your email" in unknown.text and "Check your email" in known.text
    sent = mails(outbox)
    assert [x["To"] for x in sent] == ["op@example.com"]
    r = b.open_link(link_of(sent[0]))
    assert r.status_code == 303 and r.headers["location"] == "/billing"


def test_expired_link_is_refused(outbox):
    app = make_app(outbox)
    first_owner(app)
    _b, tok = link_signup(app, outbox)
    with app.state.sessions() as db:
        row = db.scalar(select(m.EmailLink))
        row.expires_at = m.utcnow() - dt.timedelta(seconds=1)
        db.commit()
    assert Browser(app).c.get(f"/auth/email?t={tok}").status_code == 400


def test_verify_email_closes_the_password_form_after_the_first_account(outbox):
    app = make_app(outbox)
    first_owner(app)  # the first account still uses the password form
    b = Browser(app)
    page = b.c.get("/signup").text
    assert 'action="/signup/email"' in page and 'action="/signup"' not in page
    r = b.post("/signup", {"email": "x@example.com", "password": "correct horse battery",
                           "org_name": "X"}, "/signup")
    assert r.status_code == 403


def test_password_form_stays_when_verify_email_is_off(outbox):
    app = make_app(outbox, verify_email=False)
    first_owner(app)
    page = Browser(app).c.get("/signup").text
    assert 'action="/signup/email"' in page and 'action="/signup"' in page


def test_without_mail_the_link_routes_are_off(monkeypatch):
    for var in ("HOTATO_SMTP_HOST", "HOTATO_SMTP_FROM"):
        monkeypatch.delenv(var, raising=False)
    app = make_app("", verify_email=False)
    first_owner(app)
    b = Browser(app)
    assert 'action="/signup/email"' not in b.c.get("/signup").text
    assert 'action="/login/email"' not in b.c.get("/login").text
    r = b.post("/signup/email", {"email": "a@example.com", "org_name": "A"}, "/signup")
    assert r.status_code == 404


def test_relay_without_public_url_sends_no_links(monkeypatch):
    """Links are never built from a Host header: a relay alone does not turn them on."""
    monkeypatch.setenv("HOTATO_SMTP_HOST", "smtp.example.test")
    monkeypatch.setenv("HOTATO_SMTP_FROM", "no-reply@example.test")
    assert not emailauth.links_ready(Settings.from_env(secret=SECRET, database_url="sqlite://"))
    assert emailauth.links_ready(Settings.from_env(secret=SECRET, database_url="sqlite://",
                                                   public_url="https://app.example.test"))


def test_a_link_is_claimed_once(outbox):
    app = make_app(outbox)
    first_owner(app)
    _b, tok = link_signup(app, outbox)
    with app.state.sessions() as db:
        row = emailauth.valid(db, tok)
        assert emailauth.claim(db, row) is True
        assert emailauth.claim(db, row) is False  # a racing second request loses


def test_links_per_email_are_throttled(outbox):
    app = make_app(outbox)
    first_owner(app)
    b = Browser(app)
    codes = [b.post("/login/email", {"email": "op@example.com"}, "/login").status_code
             for _ in range(emailauth.PER_EMAIL[0] + 1)]
    assert codes[:-1] == [200] * emailauth.PER_EMAIL[0] and codes[-1] == 429
    assert len(mails(outbox)) == emailauth.PER_EMAIL[0]


def test_link_points_at_the_public_url(outbox):
    app = make_app(outbox, public_url="https://app.example.test")
    first_owner(app)
    link_signup(app, outbox)
    assert LINK_RE.search(body_of(mails(outbox)[-1])).group(1).startswith(
        "https://app.example.test/auth/email?t=")


def test_signup_closed_refuses_link_requests(outbox):
    app = make_app(outbox, allow_signup=False)
    first_owner(app)
    b = Browser(app)
    assert 'action="/signup/email"' not in b.c.get("/signup").text
    r = b.post("/signup/email", {"email": "a@example.com", "org_name": "A"}, "/login")
    assert r.status_code == 403 and mails(outbox) == []


def test_server_wide_cap_sends_nothing_answers_the_same_and_alerts_once(outbox, capsys):
    app = make_app(outbox, link_max_per_hour=2)
    first_owner(app)
    b = Browser(app)
    pages = []
    for i in range(4):  # different addresses: only the server-wide cap applies
        r = b.post("/signup/email", {"email": f"u{i}@example.com", "org_name": "A"}, "/signup")
        pages.append((r.status_code, "Check your email" in r.text))
    assert pages == [(200, True)] * 4
    assert len(mails(outbox)) == 2
    alerts = [ln for ln in capsys.readouterr().out.splitlines() if '"hotato_alert"' in ln]
    assert len(alerts) == 1 and '"link_email_cap"' in alerts[0]
    with app.state.sessions() as db:  # refused requests record nothing
        assert db.scalar(select(func.count()).select_from(m.LoginAttempt).where(
            m.LoginAttempt.key == emailauth.GLOBAL_KEY)) == 2


def test_cap_reads_its_setting(monkeypatch):
    monkeypatch.setenv("HOTATO_CLOUD_LINK_MAX_PER_HOUR", "7")
    assert Settings.from_env(secret=SECRET, database_url="sqlite://").link_max_per_hour == 7
    monkeypatch.delenv("HOTATO_CLOUD_LINK_MAX_PER_HOUR")
    assert Settings.from_env(secret=SECRET, database_url="sqlite://").link_max_per_hour == 200


def test_relay_failure_answers_the_same_page_and_logs(outbox, monkeypatch, caplog):
    app = make_app(outbox)
    first_owner(app)
    monkeypatch.setattr(emailauth, "send", lambda *a, **k: False)
    b = Browser(app)
    with caplog.at_level("ERROR", logger="hotato.cloud.emailauth"):
        known = b.post("/login/email", {"email": "op@example.com"}, "/login")
        unknown = b.post("/login/email", {"email": "nobody@example.com"}, "/login")
    assert known.status_code == unknown.status_code == 200
    assert "Check your email" in known.text and "Check your email" in unknown.text
    assert any("could not be handed to the relay" in r.getMessage() for r in caplog.records)
