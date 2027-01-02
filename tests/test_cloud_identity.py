"""hotato cloud identity and access: two-factor sign-in, password policy and
lockout, session limits, roles (auditor, project roles, role changes), scoped
expiring rotatable API tokens, SCIM 2.0 (Okta- and Entra-shaped requests),
deletion and personal-data export, signed outbound webhooks, Retell and Vapi
inbound checks, the audit log API and audit pseudonymisation. No network."""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import re
import sys
import time
import types

import pytest

for _mod in ("fastapi", "sqlalchemy", "jinja2", "argon2", "cryptography", "httpx", "multipart"):
    pytest.importorskip(_mod)

from sqlalchemy import select  # noqa: E402

from hotato import monitor as mon  # noqa: E402
from hotato import notify  # noqa: E402
from hotato.cloud import access, audit, jobs, monitoring, web  # noqa: E402
from hotato.cloud import db as m  # noqa: E402
from hotato.cloud.app import create_app  # noqa: E402
from hotato.cloud.config import Settings  # noqa: E402
from hotato.cloud.security import (  # noqa: E402
    new_login_refusal,
    totp_at,
    verify_webhook,
)
from tests.test_cloud_app import PW, SECRET, Browser, auth, make_event  # noqa: E402
from tests.test_cloud_firstrun import RETELL_END, VAPI_END  # noqa: E402

SCIM = "application/scim+json"
PATCH = "urn:ietf:params:scim:api:messages:2.0:PatchOp"


def make_app(tmp_path, **kw):
    # An accepted webhook leaves its fetch job queued. The default runner would ask
    # the real platform for the call, and again two minutes later in another test.
    return create_app(Settings.from_env(secret=SECRET, database_url="sqlite://",
                                        allow_signup=True, artifact_dir=str(tmp_path / "art"),
                                        **kw), job_runner=jobs.QueueJobRunner())


@pytest.fixture()
def app(tmp_path):
    return make_app(tmp_path)


def owner(app, email="alice@acme.test"):
    b = Browser(app)
    b.pid = b.signup(email, "Acme")
    with app.state.sessions() as db:
        b.org = db.get(m.Project, b.pid).org_id
    return b


def invite(b, role="member", email="guest@example.test"):
    r = b.post(f"/p/{b.pid}/settings/invites", {"role": role, "email": email},
               form_page=f"/p/{b.pid}/settings")
    return re.search(r"(/invite/[A-Za-z0-9_\-]+)", r.text).group(1)


def join(app, b, email, role="member"):
    other = Browser(app)
    link = invite(b, role, email)
    r = other.post(link, {"email": email, "password": PW}, form_page=link)
    assert r.status_code == 303, r.text
    other.pid, other.org = b.pid, b.org
    return other


def user_id(app, email):
    with app.state.sessions() as db:
        return db.scalar(select(m.User.id).where(m.User.email == email))


def login(b, email, password=PW):
    return b.post("/login", {"email": email, "password": password, "next": "/"})


def logout(b):
    b.post("/logout", {}, form_page="/account")


def totp_secret(app, uid):
    with app.state.sessions() as db:
        return app.state.vault.decrypt(db.get(m.UserMfa, uid).secret_enc)


def step():
    return int(time.time()) // 30


def enable_mfa(app, b, email):
    r = b.post("/account/mfa/setup", {}, form_page="/account")
    secret = re.search(r'class="token">([A-Z2-7]+)<', r.text).group(1)
    r = b.post("/account/mfa/confirm", {"code": totp_at(secret, step())}, form_page="/account")
    assert r.status_code == 200 and "recovery codes" in r.text
    codes = re.findall(r"<li>([a-z0-9]{5}-[a-z0-9]{5})</li>", r.text)
    assert len(codes) == 10
    return secret, codes


def make_token(b, scopes=("ingest", "read"), expires=""):
    r = b.post(f"/p/{b.pid}/settings/tokens",
               {"name": "t", "scope": list(scopes), "expires_days": expires},
               form_page=f"/p/{b.pid}/settings")
    assert r.status_code == 200, r.text
    return re.search(r"hto_[A-Za-z0-9_\-]+", r.text).group(0)


# --------------------------------------------------------------- passwords

def test_password_policy_refuses_short_common_and_email_like():
    assert new_login_refusal("short") and new_login_refusal("password123")
    assert new_login_refusal("aliceinwonderland", "alice@acme.test")
    assert new_login_refusal("aaaaaaaaaaaa")
    assert new_login_refusal(PW, "bob@acme.test") is None


def test_signup_refuses_a_weak_password(app):
    b = Browser(app)
    r = b.post("/signup", {"email": "x@acme.test", "password": "password123", "org_name": "X"})
    assert r.status_code == 400 and "too common" in r.text


def test_breached_password_check_is_opt_in(tmp_path):
    app = make_app(tmp_path, pwned_check=True)
    full = hashlib.sha1(PW.encode()).hexdigest().upper()
    import httpx
    app.state.pwned_transport = httpx.MockTransport(
        lambda req: httpx.Response(200, text=f"{full[5:]}:42\r\nABC:1"))
    r = Browser(app).post("/signup", {"email": "x@acme.test", "password": PW, "org_name": "X"})
    assert r.status_code == 400 and "known data breaches" in r.text


def test_breached_password_check_sends_only_a_prefix_once(tmp_path):
    app = make_app(tmp_path, pwned_check=True)
    full = hashlib.sha1(PW.encode()).hexdigest().upper()
    import httpx
    seen = []

    def handler(req):
        seen.append(req)
        return httpx.Response(200, text=f"{full[5:]}:3")

    app.state.pwned_transport = httpx.MockTransport(handler)
    r = Browser(app).post("/signup", {"email": "x@acme.test", "password": PW, "org_name": "X"})
    assert r.status_code == 400
    assert len(seen) == 1
    assert seen[0].url.path == "/range/" + full[:5]
    assert seen[0].headers["Add-Padding"] == "true"
    assert PW not in str(seen[0].url) and full[5:] not in str(seen[0].url)


def test_breached_password_check_off_by_default_and_fails_open(tmp_path):
    import httpx

    from hotato.cloud.security import pwned_count

    def boom(req):
        raise httpx.ConnectError("unreachable")

    full = hashlib.sha1(PW.encode()).hexdigest().upper()
    calls = []

    def match(req):
        calls.append(req)
        return httpx.Response(200, text=f"{full[5:]}:3")

    off = make_app(tmp_path / "off")
    off.state.pwned_transport = httpx.MockTransport(match)
    r = Browser(off).post("/signup", {"email": "x@acme.test", "password": PW, "org_name": "X"})
    assert calls == []
    assert r.status_code in (200, 303) and "known data breaches" not in r.text

    assert pwned_count(PW, transport=httpx.MockTransport(boom)) is None
    assert pwned_count(PW, transport=httpx.MockTransport(
        lambda req: httpx.Response(503))) is None
    assert pwned_count(PW, transport=httpx.MockTransport(
        lambda req: httpx.Response(200, text="ABC:1"))) == 0
    on = make_app(tmp_path / "on", pwned_check=True)
    on.state.pwned_transport = httpx.MockTransport(boom)
    r = Browser(on).post("/signup", {"email": "y@acme.test", "password": PW, "org_name": "Y"})
    assert "known data breaches" not in r.text and r.status_code != 400


def test_wrong_passwords_lock_the_account_with_backoff(app):
    b = owner(app)
    logout(b)
    u = m.User(email="z@z", pw_hash="")
    now = m.utcnow()
    for _ in range(4):
        web.lock_after_failure(u, now)
    assert u.locked_until is None
    web.lock_after_failure(u, now)
    assert u.locked_until == now + dt.timedelta(minutes=1)
    web.lock_after_failure(u, now)
    assert u.locked_until == now + dt.timedelta(minutes=2)
    for _ in range(20):
        web.lock_after_failure(u, now)
    assert u.locked_until == now + dt.timedelta(minutes=web.LOCK_MAX_MINUTES)
    for _ in range(5):
        assert login(b, "alice@acme.test", "wrong password!").status_code == 401
    r = login(b, "alice@acme.test")          # the right password is refused while locked
    assert r.status_code == 429
    with app.state.sessions() as db:
        u = db.scalar(select(m.User).where(m.User.email == "alice@acme.test"))
        u.locked_until = m.utcnow() - dt.timedelta(seconds=1)
        db.commit()
    assert login(b, "alice@acme.test").status_code == 303
    with app.state.sessions() as db:
        assert db.scalar(select(m.User.failed_logins).where(
            m.User.email == "alice@acme.test")) == 0


def test_password_change_signs_out_other_sessions(app):
    b = owner(app)
    other = Browser(app)
    assert login(other, "alice@acme.test").status_code == 303
    assert other.c.get("/account").status_code == 200
    new = "another long passphrase"
    r = b.post("/account/password", {"current": PW, "new": new}, form_page="/account")
    assert r.status_code == 303
    assert other.c.get("/account").status_code == 303           # signed out
    assert b.c.get("/account").status_code == 200               # this one stays


# --------------------------------------------------------------------- MFA

def test_totp_sign_in_recovery_codes_and_replay(app):
    b = owner(app)
    uid = user_id(app, "alice@acme.test")
    secret, codes = enable_mfa(app, b, "alice@acme.test")
    logout(b)
    r = login(b, "alice@acme.test")
    assert r.status_code == 303 and r.headers["location"] == "/login/mfa"
    assert b.c.get("/account").status_code == 303                 # no session yet
    assert b.post("/login/mfa", {"code": "000000"}).status_code == 401
    code = totp_at(secret, step() + 1)
    r = b.post("/login/mfa", {"code": code})
    assert r.status_code == 303 and b.c.get("/account").status_code == 200
    with app.state.sessions() as db:
        assert all(s.mfa for s in db.scalars(select(m.Session).where(m.Session.user_id == uid)))
    logout(b)
    login(b, "alice@acme.test")
    assert b.post("/login/mfa", {"code": code}).status_code == 401   # one use per step
    assert b.post("/login/mfa", {"code": codes[0].upper()}).status_code == 303
    logout(b)
    login(b, "alice@acme.test")
    assert b.post("/login/mfa", {"code": codes[0]}).status_code == 401   # recovery: once
    with app.state.sessions() as db:
        assert len(db.get(m.UserMfa, uid).recovery) == 9
    rows = [e["action"] for e in log_rows(app, b.org)]
    assert "account.mfa_confirm" in rows and "auth.sign_in_failed" in rows


def test_mfa_challenge_gives_up_after_five_wrong_codes(app):
    b = owner(app)
    enable_mfa(app, b, "alice@acme.test")
    logout(b)
    login(b, "alice@acme.test")
    for _ in range(5):
        b.post("/login/mfa", {"code": "111111"})
    assert b.c.get("/login/mfa").status_code == 303     # the challenge is spent


def test_workspace_can_require_mfa_and_members_enrol_at_sign_in(app):
    b = owner(app)
    bob = join(app, b, "bob@acme.test")
    page = f"/orgs/{b.org}/security"
    r = b.post(f"{page}/signin", {"require_mfa": "all"}, form_page=page)
    assert r.status_code == 400 and "your own account first" in r.text
    enable_mfa(app, b, "alice@acme.test")
    r = b.post(f"{page}/signin", {"require_mfa": "all"}, form_page=page)
    assert r.status_code == 303
    assert bob.c.get(f"/p/{b.pid}/").status_code == 303          # old session ends
    r = login(bob, "bob@acme.test")
    assert r.headers["location"] == "/login/mfa"
    pg = bob.c.get("/login/mfa").text
    secret = re.search(r'class="token">([A-Z2-7]+)<', pg).group(1)
    r = bob.post("/login/mfa", {"code": totp_at(secret, step())}, form_page="/login/mfa")
    assert r.status_code == 200 and "recovery codes" in r.text
    assert bob.c.get(f"/p/{b.pid}/").status_code == 200


def test_mfa_cannot_be_turned_off_while_required(app):
    b = owner(app)
    secret, _ = enable_mfa(app, b, "alice@acme.test")
    page = f"/orgs/{b.org}/security"
    b.post(f"{page}/signin", {"require_mfa": "owners"}, form_page=page)
    r = b.post("/account/mfa/disable", {"password": PW, "code": totp_at(secret, step() + 1)},
               form_page="/account")
    assert r.status_code == 409


# ---------------------------------------------------------------- sessions

def test_idle_timeout_and_maximum_session_length(app):
    b = owner(app)
    page = f"/orgs/{b.org}/security"
    assert b.post(f"{page}/signin", {"require_mfa": "off", "idle_minutes": "30",
                                     "max_session_hours": "8"}, form_page=page).status_code == 303
    assert b.c.get("/account").status_code == 200
    with app.state.sessions() as db:
        s = db.scalar(select(m.Session))
        s.last_seen_at = m.utcnow() - dt.timedelta(minutes=31)
        db.commit()
    assert b.c.get("/account").status_code == 303
    login(b, "alice@acme.test")
    with app.state.sessions() as db:
        s = db.scalar(select(m.Session))
        s.created_at = m.utcnow() - dt.timedelta(hours=9)
        db.commit()
    assert b.c.get("/account").status_code == 303


def test_account_page_lists_and_revokes_sessions(app):
    b = owner(app)
    other = Browser(app)
    login(other, "alice@acme.test")
    page = b.c.get("/account").text
    assert "this session" in page and page.count("/revoke") >= 1
    r = b.post("/account/sessions/revoke-others", {}, form_page="/account")
    assert r.status_code == 303
    assert other.c.get("/account").status_code == 303 and b.c.get("/account").status_code == 200


def test_sso_recheck_signs_out_a_user_the_idp_refuses(app, monkeypatch):
    from hotato.cloud import oidc
    b = owner(app)
    uid = user_id(app, "alice@acme.test")
    with app.state.sessions() as db:
        db.add(m.SsoConnection(org_id=b.org, issuer="https://idp.test", client_id="c",
                               client_secret_enc=app.state.vault.encrypt("s"),
                               recheck_minutes=5, enabled=True))
        s = db.scalar(select(m.Session).where(m.Session.user_id == uid))
        s.method, s.sso_org_id = "sso", b.org
        s.sso_refresh_enc = app.state.vault.encrypt("rt-1")
        s.sso_checked_at = m.utcnow() - dt.timedelta(minutes=6)
        db.commit()
    outcome = ["ok"]
    monkeypatch.setattr(oidc, "available", lambda: True)
    monkeypatch.setattr(oidc, "discover", lambda *a: {"token_endpoint": "https://idp.test/t"})
    monkeypatch.setattr(oidc, "refresh_grant", lambda *a: (outcome[0], "rt-2"))
    assert b.c.get("/account").status_code == 200           # the IdP still accepts it
    with app.state.sessions() as db:
        s = db.scalar(select(m.Session).where(m.Session.user_id == uid))
        assert app.state.vault.decrypt(s.sso_refresh_enc) == "rt-2"
        s.sso_checked_at = m.utcnow() - dt.timedelta(minutes=6)
        db.commit()
    outcome[0] = "refused"                                   # disabled at the IdP
    assert b.c.get("/account").status_code == 303


# ------------------------------------------------------------------- roles

def test_auditor_reads_the_audit_log_and_nothing_else_changes(app):
    b = owner(app)
    aud = join(app, b, "audit@acme.test", "auditor")
    assert aud.c.get(f"/orgs/{b.org}/audit").status_code == 200
    assert aud.c.get(f"/orgs/{b.org}/audit.jsonl").status_code == 200
    assert aud.c.get(f"/p/{b.pid}/").status_code == 200                # reads the project
    r = aud.post(f"/p/{b.pid}/settings/tokens", {"name": "x"}, form_page=f"/p/{b.pid}/settings")
    assert r.status_code == 403
    viewer = join(app, b, "view@acme.test", "viewer")
    assert viewer.c.get(f"/orgs/{b.org}/audit").status_code == 403


def test_role_change_and_last_owner_guard(app):
    b = owner(app)
    bob = join(app, b, "bob@acme.test")
    bob_id, alice_id = user_id(app, "bob@acme.test"), user_id(app, "alice@acme.test")
    p = f"/p/{b.pid}/settings"
    assert b.post(f"{p}/members/{alice_id}/role", {"role": "member"},
                  form_page=p).status_code == 409                       # the only owner
    assert b.post(f"{p}/members/{bob_id}/role", {"role": "owner"}, form_page=p).status_code == 303
    assert bob.c.get(f"/orgs/{b.org}/security").status_code == 303   # a role change signs out
    login(bob, "bob@acme.test")
    assert bob.c.get(f"/orgs/{b.org}/security").status_code == 200
    assert b.post(f"{p}/members/{bob_id}/role", {"role": "viewer"}, form_page=p).status_code == 303
    login(bob, "bob@acme.test")
    assert bob.c.get(f"/orgs/{b.org}/security").status_code == 403
    assert "member.role_changed" in [e["action"] for e in log_rows(app, b.org)]


def test_project_role_narrows_one_project(app):
    b = owner(app)
    bob = join(app, b, "bob@acme.test")
    bob_id = user_id(app, "bob@acme.test")
    p = f"/p/{b.pid}/settings"
    assert b.post(f"{p}/members/{bob_id}/project-role", {"role": "none"},
                  form_page=p).status_code == 303
    login(bob, "bob@acme.test")
    assert bob.c.get(f"/p/{b.pid}/").status_code == 404
    assert b.post(f"{p}/members/{bob_id}/project-role", {"role": "viewer"},
                  form_page=p).status_code == 303
    login(bob, "bob@acme.test")
    assert bob.c.get(f"/p/{b.pid}/").status_code == 200
    r = bob.post(f"/p/{b.pid}/alerts", {"rules_json": "[]"}, form_page=f"/p/{b.pid}/alerts")
    assert r.status_code == 403                    # a viewer cannot replace the rules
    from hotato.cloud.deps import effective_role
    with app.state.sessions() as db:
        assert effective_role(db, b.pid, bob_id, "member") == "viewer"
        assert effective_role(db, b.pid, user_id(app, "alice@acme.test"), "owner") == "owner"


def test_removing_a_member_ends_their_sessions(app):
    b = owner(app)
    bob = join(app, b, "bob@acme.test")
    bob_id = user_id(app, "bob@acme.test")
    p = f"/p/{b.pid}/settings"
    assert b.post(f"{p}/members/{bob_id}/remove", {}, form_page=p).status_code == 303
    with app.state.sessions() as db:
        assert not db.scalars(select(m.Session).where(m.Session.user_id == bob_id)).all()


# ------------------------------------------------------------------ tokens

def test_token_scopes_are_enforced(app):
    b = owner(app)
    read = make_token(b, ("read",))
    ingest = make_token(b, ("ingest",))
    url = f"/api/v1/projects/{b.pid}"
    assert b.c.post(f"{url}/events", json=make_event(), headers=auth(read)).status_code == 403
    assert b.c.post(f"{url}/events", json=make_event(), headers=auth(ingest)).status_code == 201
    assert b.c.get(f"{url}/rules", headers=auth(ingest)).status_code == 403
    assert b.c.get(f"{url}/rules", headers=auth(read)).status_code == 200


def test_expired_token_is_refused(app):
    b = owner(app)
    tok = make_token(b, expires="30")
    url = f"/api/v1/projects/{b.pid}/rules"
    assert b.c.get(url, headers=auth(tok)).status_code == 200
    with app.state.sessions() as db:
        t = db.scalar(select(m.ApiToken))
        assert t.expires_at > m.utcnow() + dt.timedelta(days=29)
        t.expires_at = m.utcnow() - dt.timedelta(seconds=1)
        db.commit()
    assert b.c.get(url, headers=auth(tok)).status_code == 401


def test_rotation_keeps_the_old_token_for_a_day(app):
    b = owner(app)
    old = make_token(b)
    with app.state.sessions() as db:
        tid = db.scalar(select(m.ApiToken.id))
    r = b.post(f"/p/{b.pid}/settings/tokens/{tid}/rotate", {}, form_page=f"/p/{b.pid}/settings")
    new = re.search(r"hto_[A-Za-z0-9_\-]+", r.text).group(0)
    assert new != old
    url = f"/api/v1/projects/{b.pid}/rules"
    assert b.c.get(url, headers=auth(old)).status_code == 200
    assert b.c.get(url, headers=auth(new)).status_code == 200
    again = b.post(f"/p/{b.pid}/settings/tokens/{tid}/rotate", {},
                   form_page=f"/p/{b.pid}/settings")
    assert again.status_code == 409                       # rotate the successor instead
    with app.state.sessions() as db:
        t = db.get(m.ApiToken, tid)
        assert t.rotated_to and t.expires_at <= m.utcnow() + dt.timedelta(hours=24)
        t.expires_at = m.utcnow() - dt.timedelta(seconds=1)
        db.commit()
    assert b.c.get(url, headers=auth(old)).status_code == 401
    assert b.c.get(url, headers=auth(new)).status_code == 200


def test_tokens_from_before_scopes_keep_ingest_and_read(app):
    b = owner(app)
    tok = make_token(b, scopes=())          # no scope sent: the old default
    with app.state.sessions() as db:
        assert db.scalar(select(m.ApiToken.scopes)) == "ingest,read"
    assert b.c.get(f"/api/v1/projects/{b.pid}/rules", headers=auth(tok)).status_code == 200


def test_query_string_tokens_are_off_unless_allowed(tmp_path):
    for allowed in (False, True):
        app = make_app(tmp_path / str(allowed), query_tokens=allowed)
        b = owner(app)
        tok = make_token(b)
        with app.state.sessions() as db:
            db.add(m.Connection(project_id=b.pid, provider="vapi",
                                secret_enc=app.state.vault.encrypt("vk")))
            db.commit()
        r = b.c.post(f"/p/{b.pid}/ingest/vapi?token={tok}", json=VAPI_END)
        if allowed:
            assert r.status_code == 202 and r.headers["deprecation"] == "true"
        else:
            assert r.status_code == 401 and "Authorization: Bearer" in r.json()["error"]


# ---------------------------------------------------- inbound webhook proofs

def _conn(app, pid, provider, key):
    with app.state.sessions() as db:
        db.add(m.Connection(project_id=pid, provider=provider,
                            secret_enc=app.state.vault.encrypt(key)))
        db.commit()


def test_retell_signature_is_accepted_without_a_token(app):
    b = owner(app)
    _conn(app, b.pid, "retell", "key_retell")
    body = json.dumps(RETELL_END).encode()
    ts = str(int(time.time() * 1000))
    good = hmac.new(b"key_retell", body + ts.encode(), hashlib.sha256).hexdigest()
    url = f"/p/{b.pid}/ingest/retell"
    hdr = {"content-type": "application/json"}
    r = b.c.post(url, content=body, headers={**hdr, "x-retell-signature": f"v={ts},d={good}"})
    assert r.status_code in (200, 202), r.text
    bad = hmac.new(b"other", body + ts.encode(), hashlib.sha256).hexdigest()
    r = b.c.post(url, content=body, headers={**hdr, "x-retell-signature": f"v={ts},d={bad}"})
    assert r.status_code == 401
    old = str(int(time.time() * 1000) - 600_000)
    stale = hmac.new(b"key_retell", body + old.encode(), hashlib.sha256).hexdigest()
    r = b.c.post(url, content=body, headers={**hdr, "x-retell-signature": f"v={old},d={stale}"})
    assert r.status_code == 401
    assert b.c.post(url, content=body, headers=hdr).status_code == 401   # neither proof


def test_vapi_server_secret_is_checked_once_saved(app):
    b = owner(app)
    _conn(app, b.pid, "vapi", "vk")
    tok = make_token(b)
    p = f"/p/{b.pid}/settings"
    assert b.post(f"{p}/connections/vapi/webhook-secret", {"secret": "s3cret-vapi"},
                  form_page=p).status_code == 303
    url = f"/p/{b.pid}/ingest/vapi"
    assert b.c.post(url, json=VAPI_END, headers=auth(tok)).status_code == 401
    r = b.c.post(url, json=VAPI_END, headers={**auth(tok), "x-vapi-secret": "wrong"})
    assert r.status_code == 401
    r = b.c.post(url, json=VAPI_END, headers={**auth(tok), "x-vapi-secret": "s3cret-vapi"})
    assert r.status_code == 202


# --------------------------------------------------- outbound webhook signing

def test_signature_round_trip_and_rotation_overlap():
    body = b'{"a":1}'
    now = time.time()
    h = notify.signature_header(body, ["whsec_new", "whsec_old"], now)
    assert verify_webhook(body, h, "whsec_new", now) and verify_webhook(body, h, "whsec_old", now)
    assert not verify_webhook(body, h, "whsec_other", now)
    assert not verify_webhook(body + b" ", h, "whsec_new", now)
    assert not verify_webhook(body, h, "whsec_new", now + 301)          # replay window
    saved = {"webhook_url": "https://x.test/h"}
    first = monitoring.rotate_webhook_secret(saved)
    assert monitoring.webhook_secrets(saved) == [first]
    second = monitoring.rotate_webhook_secret(saved)
    assert monitoring.webhook_secrets(saved) == [second, first]
    later = m.utcnow() + dt.timedelta(hours=25)
    assert monitoring.webhook_secrets(saved, later) == [second]


def test_json_webhook_deliveries_carry_the_signature(monkeypatch):
    seen = {}

    class Resp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self, *a):
            return b""

        def getcode(self):
            return 200

    def fake_open(req, timeout=None):
        seen["headers"] = dict(req.header_items())
        seen["body"] = req.data
        return Resp()

    monkeypatch.setattr(notify.urllib.request, "urlopen", fake_open)
    monkeypatch.setattr(notify._errors, "read_bounded_http_body", lambda *a, **k: b"")
    dest = mon.Destinations(webhook_url="https://hooks.test/x", use_env=False,
                            webhook_secrets=["whsec_abc"])
    notify.post_notification(dest.webhook_url, {"k": 1}, secrets=dest.webhook_secrets)
    sig = {k.lower(): v for k, v in seen["headers"].items()}["x-hotato-signature"]
    assert verify_webhook(seen["body"], sig, "whsec_abc", time.time())


def test_console_shows_the_signing_secret_once_and_rotates_it(app):
    b = owner(app)
    p = f"/p/{b.pid}/alerts"
    r = b.post(f"{p}/destinations", {"webhook_url": "https://hooks.example.com/x"}, form_page=p)
    first = re.search(r"whsec_[A-Za-z0-9_\-]+", r.text).group(0)
    assert first not in b.c.get(p).text and "X-Hotato-Signature" in b.c.get(p).text
    r = b.post(f"{p}/destinations", {"email_to": ""}, form_page=p)       # an unrelated save
    with app.state.sessions() as db:
        saved = monitoring.load_destinations(app.state.vault, db.get(m.ProjectMonitor, b.pid))
    assert saved["webhook_secret"] == first
    r = b.post(f"{p}/destinations/webhook-secret", {}, form_page=p)
    second = re.search(r"whsec_[A-Za-z0-9_\-]+", r.text).group(0)
    with app.state.sessions() as db:
        saved = monitoring.load_destinations(app.state.vault, db.get(m.ProjectMonitor, b.pid))
    assert monitoring.webhook_secrets(saved) == [second, first]
    dest, _ = monitoring.build_destinations(app.state.settings, saved,
                                            resolver=lambda *_a: [])
    assert dest.webhook_secrets == [second, first]


# -------------------------------------------------------------------- SCIM

def scim_setup(app, b, domain="acme.test"):
    with app.state.sessions() as db:
        db.add(m.SsoDomain(org_id=b.org, domain=domain, token="t", verified_at=m.utcnow(),
                           verified_domain=domain))
        db.commit()
    page = f"/orgs/{b.org}/security"
    r = b.post(f"{page}/scim/token", {}, form_page=page)
    tok = re.search(r"scim_[A-Za-z0-9_\-]+", r.text).group(0)
    return {"Authorization": f"Bearer {tok}", "content-type": SCIM}


def test_scim_needs_its_token(app):
    b = owner(app)
    scim_setup(app, b)
    r = b.c.get("/scim/v2/Users", headers={"Authorization": "Bearer scim_nope"})
    assert r.status_code == 401 and r.headers["content-type"].startswith(SCIM)
    assert r.json()["schemas"] == ["urn:ietf:params:scim:api:messages:2.0:Error"]


def test_scim_okta_lifecycle(app):
    b = owner(app)
    h = scim_setup(app, b)
    c = b.c
    assert c.get("/scim/v2/ServiceProviderConfig", headers=h).json()["patch"]["supported"]
    assert c.get("/scim/v2/ResourceTypes", headers=h).status_code == 200
    r = c.get('/scim/v2/Users?filter=userName eq "carol@acme.test"&startIndex=1&count=100',
              headers=h)
    assert r.json()["totalResults"] == 0
    new = {"schemas": ["urn:ietf:params:scim:schemas:core:2.0:User"],
           "userName": "carol@acme.test", "name": {"givenName": "Carol", "familyName": "C"},
           "emails": [{"primary": True, "value": "carol@acme.test", "type": "work"}],
           "displayName": "Carol C", "locale": "en-US", "externalId": "00u1", "active": True}
    r = c.post("/scim/v2/Users", headers=h, json=new)
    assert r.status_code == 201, r.text
    sid = r.json()["id"]
    assert c.post("/scim/v2/Users", headers=h, json=new).status_code == 409
    r = c.get('/scim/v2/Users?filter=userName eq "carol@acme.test"', headers=h)
    assert r.json()["totalResults"] == 1 and r.json()["Resources"][0]["id"] == sid
    carol = user_id(app, "carol@acme.test")
    with app.state.sessions() as db:
        db.add(m.ProjectRole(project_id=b.pid, user_id=carol, role="member"))
        db.commit()
    with app.state.sessions() as db:
        assert db.scalar(select(m.Membership.role).where(
            m.Membership.org_id == b.org, m.Membership.user_id == carol)) == "member"
    outsider = dict(new, userName="eve@evil.test", emails=[{"value": "eve@evil.test"}])
    assert c.post("/scim/v2/Users", headers=h, json=outsider).status_code == 400
    r = c.patch(f"/scim/v2/Users/{sid}", headers=h, json={
        "schemas": [PATCH], "Operations": [{"op": "replace", "value": {"active": False}}]})
    assert r.status_code == 200 and r.json()["active"] is False
    with app.state.sessions() as db:
        assert db.scalar(select(m.Membership).where(m.Membership.user_id == carol)) is None
        assert db.scalar(select(m.ProjectRole).where(m.ProjectRole.user_id == carol)) is None
    r = c.put(f"/scim/v2/Users/{sid}", headers=h, json={"userName": "carol@acme.test"})
    assert r.status_code == 200 and r.json()["active"] is False   # absent active: unchanged
    r = c.put(f"/scim/v2/Users/{sid}", headers=h, json=dict(new, active=True))
    assert r.status_code == 200 and r.json()["active"] is True
    assert c.delete(f"/scim/v2/Users/{sid}", headers=h).status_code == 204
    assert c.get(f"/scim/v2/Users/{sid}", headers=h).status_code == 404


def test_scim_entra_patch_shapes_and_groups(app):
    b = owner(app)
    h = scim_setup(app, b)
    c = b.c
    r = c.post("/scim/v2/Users", headers=h, json={
        "schemas": ["urn:ietf:params:scim:schemas:core:2.0:User",
                    "urn:ietf:params:scim:schemas:extension:enterprise:2.0:User"],
        "externalId": "dan", "userName": "dan@acme.test", "active": True,
        "displayName": "Dan", "emails": [{"primary": True, "type": "work",
                                          "value": "dan@acme.test"}],
        "name": {"formatted": "Dan D", "familyName": "D", "givenName": "Dan"}})
    assert r.status_code == 201, r.text
    sid = r.json()["id"]
    r = c.patch(f"/scim/v2/Users/{sid}", headers=h, json={
        "schemas": [PATCH], "Operations": [
            {"op": "Replace", "path": "displayName", "value": "Daniel"},
            {"op": "Replace", "path": "active", "value": "False"}]})
    assert r.status_code == 200 and r.json()["active"] is False
    r = c.patch(f"/scim/v2/Users/{sid}", headers=h, json={
        "schemas": [PATCH], "Operations": [{"op": "Replace", "path": "active", "value": "True"}]})
    assert r.json()["active"] is True
    r = c.post("/scim/v2/Groups", headers=h, json={
        "schemas": ["urn:ietf:params:scim:schemas:core:2.0:Group"],
        "displayName": "Auditors", "externalId": "g1", "members": []})
    assert r.status_code == 201, r.text
    gid = r.json()["id"]
    r = c.patch(f"/scim/v2/Groups/{gid}", headers=h, json={
        "schemas": [PATCH], "Operations": [
            {"op": "Add", "path": "members", "value": [{"value": sid}]}]})
    assert r.status_code in (200, 204)
    r = c.get('/scim/v2/Groups?filter=displayName eq "Auditors"', headers=h)
    assert r.json()["totalResults"] == 1
    page = f"/orgs/{b.org}/security"
    assert b.post(f"{page}/scim/groups/{gid}/role", {"role": "auditor"},
                  form_page=page).status_code == 303
    dan = user_id(app, "dan@acme.test")
    with app.state.sessions() as db:
        assert db.scalar(select(m.Membership.role).where(m.Membership.user_id == dan)) == "auditor"
    r = c.patch(f"/scim/v2/Groups/{gid}", headers=h, json={
        "schemas": [PATCH], "Operations": [
            {"op": "Remove", "path": f'members[value eq "{sid}"]'}]})
    assert r.status_code in (200, 204)
    with app.state.sessions() as db:
        assert db.scalar(select(m.Membership.role).where(m.Membership.user_id == dan)) == "member"


def test_scim_cannot_remove_the_last_owner(app):
    b = owner(app)
    h = scim_setup(app, b)
    r = b.c.get('/scim/v2/Users?filter=userName eq "alice@acme.test"', headers=h)
    assert r.status_code == 200
    if r.json()["totalResults"]:          # only linked users are visible to SCIM
        sid = r.json()["Resources"][0]["id"]
        r = b.c.patch(f"/scim/v2/Users/{sid}", headers=h, json={
            "schemas": [PATCH], "Operations": [{"op": "replace", "value": {"active": False}}]})
        assert r.status_code == 409


# --------------------------------------------------------- deletion and DSR

def test_project_deletion_has_a_grace_period_and_can_be_cancelled(app):
    b = owner(app)
    with app.state.sessions() as db:
        name = db.get(m.Project, b.pid).name
    p = f"/p/{b.pid}/settings"
    assert b.post(f"{p}/delete", {"confirm": "nope"}, form_page=p).status_code == 400
    assert b.post(f"{p}/delete", {"confirm": name}, form_page=p).status_code == 303
    assert b.c.get(f"/p/{b.pid}/").status_code == 423
    sec = f"/orgs/{b.org}/security"
    assert "is deleted after" in b.c.get(sec).text
    assert b.post(f"/orgs/{b.org}/projects/{b.pid}/delete/cancel", {},
                  form_page=sec).status_code == 303
    assert b.c.get(f"/p/{b.pid}/").status_code == 200
    b.post(f"{p}/delete", {"confirm": name}, form_page=p)
    res = access.purge_deletions(app.state.settings, app.state.sessions,
                                 now=m.utcnow() + dt.timedelta(days=8))
    assert f"project:{b.pid}" in res
    with app.state.sessions() as db:
        assert db.get(m.Project, b.pid) is None
    assert "project.deleted" in [e["action"] for e in log_rows(app, b.org)]


def test_workspace_deletion_purges_after_grace(app):
    b = owner(app)
    with app.state.sessions() as db:
        name = db.get(m.Org, b.org).name
    sec = f"/orgs/{b.org}/security"
    assert b.post(f"/orgs/{b.org}/delete", {"confirm": name}, form_page=sec).status_code == 303
    assert b.c.get(f"/p/{b.pid}/").status_code == 423
    assert access.purge_deletions(app.state.settings, app.state.sessions) == {}
    access.purge_deletions(app.state.settings, app.state.sessions,
                           now=m.utcnow() + dt.timedelta(days=8))
    with app.state.sessions() as db:
        assert db.get(m.Org, b.org) is None and db.get(m.Project, b.pid) is None
        assert db.scalar(select(m.AuditEvent).where(m.AuditEvent.org_id == b.org,
                                                    m.AuditEvent.action == "org.deleted"))


def test_personal_data_export_and_self_delete(app):
    b = owner(app)
    bob = join(app, b, "bob@acme.test")
    r = bob.c.get("/account/export.json")
    data = r.json()
    assert r.status_code == 200 and data["account"]["email"] == "bob@acme.test"
    assert b.c.get(f"/orgs/{b.org}/members/{user_id(app, 'bob@acme.test')}/export.json"
                   ).json()["account"]["email"] == "bob@acme.test"
    r = b.post("/account/delete", {"confirm": "alice@acme.test", "password": PW},
               form_page="/account")
    assert r.status_code == 409                                         # sole owner
    r = bob.post("/account/delete", {"confirm": "bob@acme.test", "password": PW},
                 form_page="/account")
    assert r.status_code == 303 and user_id(app, "bob@acme.test") is None
    rows = log_rows(app, b.org)
    assert "account.deleted" in [e["action"] for e in rows]
    assert not any(e.get("actor_label") == "bob@acme.test" for e in rows)
    with app.state.sessions() as db:
        assert audit.verify(db, b.org)[0]


# ----------------------------------------------------------- audit log API

def log_rows(app, org_id):
    with app.state.sessions() as db:
        rows = audit.entries(db, org_id, limit=1000)
        return list(reversed(audit.views(db, rows)))


def test_audit_api_with_a_scoped_token_and_paging(app):
    b = owner(app)
    plain = make_token(b)
    tok = make_token(b, ("audit:read",))
    url = f"/api/v1/orgs/{b.org}/audit"
    assert b.c.get(url, headers=auth(plain)).status_code == 403
    r = b.c.get(f"{url}?limit=2", headers=auth(tok))
    body = r.json()
    assert r.status_code == 200 and len(body["entries"]) == 2 and body["next"]
    r2 = b.c.get(f"{url}?after={body['next']}&limit=1000", headers=auth(tok))
    seqs = [e["seq"] for e in body["entries"] + r2.json()["entries"]]
    assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)
    r = b.c.get(f"{url}.ndjson?action=auth.sign_in", headers=auth(tok))
    lines = [json.loads(x) for x in r.text.splitlines()]
    assert lines and all(x["action"] == "auth.sign_in" for x in lines)
    other = owner(app, "zed@zed.test")
    assert other.c.get(url).status_code == 404
    zt = make_token(other, ("audit:read",))
    assert b.c.get(url, headers=auth(zt)).status_code == 404


def test_audit_pseudonymisation_keeps_the_chain(app):
    b = owner(app)
    page = f"/orgs/{b.org}/security"
    b.post(f"{page}/signin", {"require_mfa": "off", "audit_pii_days": "30"}, form_page=page)
    before = [e for e in log_rows(app, b.org) if e.get("ip")]
    assert before
    res = access.pseudonymise_due(app.state.settings, app.state.sessions,
                                  app.state.vault.audit_key,
                                  now=m.utcnow() + dt.timedelta(days=31))
    assert res[b.org] >= len(before)
    after = {e["seq"]: e for e in log_rows(app, b.org)}
    for e in before:
        a = after[e["seq"]]
        assert a["ip"] != e["ip"] and a["actor_label"] != "alice@acme.test"
    with app.state.sessions() as db:
        ok, n, problem = audit.verify(db, b.org)
        assert ok, problem
        db.delete(db.scalar(select(m.AuditPii)))          # a removed record is tampering
        db.commit()
        assert audit.verify(db, b.org)[0] is False


# ---------------------------------------------------------------- OpenAPI

def test_openapi_hook_installs_the_module_when_present(tmp_path, monkeypatch):
    try:
        import hotato.cloud_openapi  # noqa: F401
        real = True
    except ImportError:
        real = False
        fake = types.ModuleType("hotato.cloud_openapi")

        def install(app):
            @app.get("/api/openapi.json")
            def _spec():
                return {"openapi": "3.1.0"}
        fake.install = install
        monkeypatch.setitem(sys.modules, "hotato.cloud_openapi", fake)
        import hotato
        monkeypatch.setattr(hotato, "cloud_openapi", fake, raising=False)
    app = make_app(tmp_path)
    r = Browser(app).c.get("/api/openapi.json")
    assert r.status_code == 200 and "openapi" in r.json(), real
