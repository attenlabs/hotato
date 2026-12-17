"""hotato cloud, "Require SSO": a person whose email is on a workspace's verified
domain gets a session from that workspace's single sign-on only, however a form is
encoded and whichever way in is tried, and nothing is created, used up or changed on
the way to the refusal. A person deactivated over SCIM is not let back in by single
sign-on, and the audit log names who the app itself dealt with. No network."""

from __future__ import annotations

import os
import re
import time
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest

for _mod in ("fastapi", "sqlalchemy", "jinja2", "argon2", "cryptography", "httpx", "multipart"):
    pytest.importorskip(_mod)

from sqlalchemy import select  # noqa: E402

from hotato.cloud import audit, deps, emailauth, oidc  # noqa: E402
from hotato.cloud import db as m  # noqa: E402
from hotato.cloud.app import create_app  # noqa: E402
from hotato.cloud.config import Settings  # noqa: E402
from hotato.cloud.security import totp_at  # noqa: E402
from tests.test_cloud_app import PW, SECRET, Browser, auth, make_event, make_token  # noqa: E402
from tests.test_cloud_enterprise import (  # noqa: E402
    idp,  # noqa: F401 - a fixture
    invite,
    join,
    log_rows,
    setup_sso,
    sso_login,
)
from tests.test_cloud_identity import enable_mfa, step  # noqa: E402

FRANK = "frank@acme.test"
NEW_PW = "another correct horse"
SCIM_PATCH = "urn:ietf:params:scim:api:messages:2.0:PatchOp"


def build(tmp_path, **kw):
    oidc.clear_cache()
    return create_app(Settings.from_env(
        secret=SECRET, database_url="sqlite://", allow_signup=True,
        artifact_dir=str(tmp_path / "art"), mail_outbox=str(tmp_path / "outbox"),
        # the password form stays open, so an address nobody proved can have an account
        **{"verify_email": False, **kw}))


@pytest.fixture()
def app(tmp_path):
    return build(tmp_path)


@pytest.fixture()
def alice(app):
    b = Browser(app)
    b.pid = b.signup("alice@acme.test", "Acme")
    with app.state.sessions() as db:
        b.org = db.get(m.Project, b.pid).org_id
    return b


def require_sso(app, org, domain="acme.test"):
    """The rows the Security page writes for "Require SSO" on a verified domain."""
    with app.state.sessions() as db:
        if db.scalar(select(m.SsoDomain).where(m.SsoDomain.verified_domain == domain)) is None:
            db.add(m.SsoDomain(org_id=org, domain=domain, token="t", verified_at=m.utcnow(),
                               verified_domain=domain))
        conn = db.get(m.SsoConnection, org)
        if conn is None:
            conn = m.SsoConnection(org_id=org, issuer="https://idp.example.test", client_id="c")
            db.add(conn)
        conn.enabled, conn.enforce = True, True
        db.commit()


def signed_in(b):
    """True when the browser's cookies open a page that needs an account."""
    return b.c.get("/account").status_code == 200


def to_sso(r, email=FRANK):
    loc = urlsplit(r.headers.get("location", ""))
    return (r.status_code == 303 and loc.path == "/sso"
            and parse_qs(loc.query)["email"] == [email])


def user(app, email):
    with app.state.sessions() as db:
        u = db.scalar(select(m.User).where(m.User.email == email))
        if u is not None:
            db.expunge(u)
        return u


# Every encoding of a form that names the same person. In the two-field bodies the
# other value is not an address, so nothing can happen for it either.
FORM = "application/x-www-form-urlencoded"


def _urlencoded(email, rest):
    return {"data": {"email": email, **rest}}


def _multipart(email, rest):
    return {"files": {k: (None, v) for k, v in {"email": email, **rest}.items()}}


def _pairs(*emails):
    def make(email, rest):
        pairs = [("email", e or email) for e in emails] + list(rest.items())
        return {"content": urlencode(pairs), "headers": {"content-type": FORM}}
    return make


def _multipart_pairs(*emails):
    def make(email, rest):
        return {"files": [("email", (None, e or email)) for e in emails]
                + [(k, (None, v)) for k, v in rest.items()]}
    return make


BODIES = {
    "urlencoded": _urlencoded,
    "multipart": _multipart,
    "two-fields-first": _pairs(None, "nobody"),
    "two-fields-last": _pairs("nobody", None),
    "two-parts-first": _multipart_pairs(None, "nobody"),
    "two-parts-last": _multipart_pairs("nobody", None),
    "spaces-and-case": lambda e, rest: _urlencoded(f" \t{e.upper()} \n", rest),
    "spaces-and-case-multipart": lambda e, rest: _multipart(f"  {e.title()}  ", rest),
    "long-first-field": lambda e, rest: {
        "content": urlencode([("pad", "x" * 70_000), ("email", e), *rest.items()]),
        "headers": {"content-type": FORM}},
    "upper-case-type": lambda e, rest: {
        "content": urlencode({"email": e, **rest}), "headers": {"content-type": FORM.upper()}},
    "json": lambda e, rest: {"json": {"email": e, **rest}},
}
# Bodies from which the app reads the person's own address, so the answer is /sso.
NAMES_THEM = [k for k in BODIES if k not in ("two-fields-first", "two-parts-first", "json")]
each_body = pytest.mark.parametrize("body", list(BODIES))


def send(b, path, body, email=FRANK, form_page=None, **rest):
    rest["csrf_token"] = b.csrf(form_page or path)
    return b.c.post(path, **BODIES[body](email, rest))


def check_refused(r, body, email=FRANK):
    if body in NAMES_THEM:
        assert to_sso(r, email), (r.status_code, r.headers.get("location"))
    else:
        assert r.status_code >= 400 or to_sso(r, email), (r.status_code, r.headers)


# ----------------------------------------------------------- each way in, each body

@each_body
def test_password_sign_in_is_refused(app, alice, body):
    join(app, alice, FRANK)
    require_sso(app, alice.org)
    b = Browser(app)
    check_refused(send(b, "/login", body, password=PW), body)
    assert not signed_in(b)


@each_body
def test_sign_up_is_refused_and_opens_no_account(app, alice, body):
    require_sso(app, alice.org)
    b = Browser(app)
    check_refused(send(b, "/signup", body, email="gail@acme.test", password=PW, org_name="G"),
                  body, "gail@acme.test")
    assert not signed_in(b)
    with app.state.sessions() as db:
        assert list(db.scalars(select(m.User.email))) == ["alice@acme.test"]
        assert db.query(m.Org).count() == 1


@each_body
def test_an_invitation_is_refused_and_not_used_up(app, alice, body):
    link = invite(alice, email="gail@acme.test")
    require_sso(app, alice.org)
    b = Browser(app)
    check_refused(send(b, link, body, email="gail@acme.test", password=PW), body,
                  "gail@acme.test")
    assert not signed_in(b)
    with app.state.sessions() as db:
        assert db.scalar(select(m.Invite)).used_at is None
        assert db.query(m.User).count() == db.query(m.Membership).count() == 1
    # a person the rule does not name still joins with an invitation to them
    guest, link = Browser(app), invite(alice, email="guest@else.test")
    assert send(guest, link, "multipart", email="guest@else.test", password=PW
                ).status_code == 303
    assert signed_in(guest)


@each_body
@pytest.mark.parametrize("form", ["/login", "/signup"])
def test_no_link_is_emailed(app, alice, body, form, tmp_path):
    join(app, alice, FRANK)
    require_sso(app, alice.org)
    r = send(Browser(app), form + "/email", body, form_page=form, org_name="G")
    check_refused(r, body)
    assert not os.path.isdir(tmp_path / "outbox")
    with app.state.sessions() as db:
        assert db.query(m.EmailLink).count() == 0


def test_other_spellings_of_the_domain_are_the_same_domain(app, alice):
    require_sso(app, alice.org)
    for i, dom in enumerate(("acme.test.", "ACME.test", "ａcme.test", "ac​me.test")):
        b = Browser(app)
        r = send(b, "/signup", "multipart", email=f"u{i}@{dom}", password=PW, org_name="G")
        assert r.status_code == 303 and r.headers["location"].startswith("/sso?"), dom
        assert not signed_in(b)


def test_owners_and_other_domains_keep_their_password(app, alice):
    require_sso(app, alice.org)
    b = Browser(app)
    assert send(b, "/login", "multipart", email="alice@acme.test", password=PW
                ).headers["location"] == "/"
    assert signed_in(b) and signed_in(alice)
    other = Browser(app)
    other.signup("bob@else.test", "Else")
    assert signed_in(other)


def test_the_password_is_not_checked_for_a_person_the_rule_names(app, alice):
    join(app, alice, FRANK)
    require_sso(app, alice.org)
    right = send(Browser(app), "/login", "urlencoded", password=PW, next="/account")
    wrong = send(Browser(app), "/login", "urlencoded", password="not it", next="/account")
    assert to_sso(right) and right.headers["location"] == wrong.headers["location"]
    assert parse_qs(urlsplit(right.headers["location"]).query)["next"] == ["/account"]
    assert user(app, FRANK).failed_logins == 0


# ------------------------------------------- sign-ins begun before the rule was on

def test_a_link_sent_before_the_rule_is_refused_and_kept(app, alice):
    join(app, alice, FRANK)
    with app.state.sessions() as db:
        known = emailauth.issue(db, FRANK, "login")
        fresh = emailauth.issue(db, "gail@acme.test", "signup", org_name="G")
    require_sso(app, alice.org)
    for raw, email in ((known, FRANK), (fresh, "gail@acme.test")):
        b = Browser(app)
        r = b.post("/auth/email", {"t": raw}, form_page=f"/auth/email?t={raw}")
        assert to_sso(r, email) and not signed_in(b)
    with app.state.sessions() as db:
        assert [x.used_at for x in db.scalars(select(m.EmailLink))] == [None, None]
        assert db.query(m.User).count() == 2 and db.query(m.Org).count() == 1


def test_a_second_factor_does_not_finish_the_sign_in(app, alice):
    frank = join(app, alice, FRANK)
    secret, codes = enable_mfa(app, frank, FRANK)
    with app.state.sessions() as db:
        row = db.scalar(select(m.UserMfa))
        before = (row.last_step, list(row.recovery))
    waiting = []
    for _ in range(2):
        b = Browser(app)
        assert send(b, "/login", "urlencoded", password=PW).headers["location"] == "/login/mfa"
        waiting.append(b)
    require_sso(app, alice.org)
    for b, code in zip(waiting, (totp_at(secret, step() + 1), codes[0])):
        assert to_sso(b.post("/login/mfa", {"code": code}))
        assert not signed_in(b)
    with app.state.sessions() as db:
        row = db.scalar(select(m.UserMfa))
        assert (row.last_step, list(row.recovery)) == before


def test_a_second_factor_is_not_set_up_on_the_way(app, alice):
    join(app, alice, FRANK)
    with app.state.sessions() as db:
        db.add(m.OrgAuthPolicy(org_id=alice.org, require_mfa="all"))
        db.commit()
    b = Browser(app)
    assert send(b, "/login", "urlencoded", password=PW).headers["location"] == "/login/mfa"
    secret = re.search(r'class="token">([A-Z2-7]+)<', b.c.get("/login/mfa").text).group(1)
    require_sso(app, alice.org)
    assert to_sso(b.post("/login/mfa", {"code": totp_at(secret, int(time.time()) // 30)}))
    with app.state.sessions() as db:
        assert db.query(m.UserMfa).count() == 0


# ------------------------------------------------------------- sessions already open

def test_a_password_session_ends_when_the_rule_is_turned_on(app, alice):
    frank = join(app, alice, FRANK)
    token = frank.csrf("/account")
    assert signed_in(frank)
    old = user(app, FRANK).pw_hash
    link = invite(alice)
    require_sso(app, alice.org)
    # the first thing the old session asks for is a password change: refused, unchanged
    r = frank.c.post("/account/password", data={"csrf_token": token, "current": PW,
                                                "new": NEW_PW})
    assert to_sso(r) and user(app, FRANK).pw_hash == old
    assert "account.change_password" not in [e["action"] for e in log_rows(app, alice.org)]
    assert to_sso(frank.c.get("/account")) or not signed_in(frank)
    with app.state.sessions() as db:
        uid = db.scalar(select(m.User.id).where(m.User.email == FRANK))
        assert db.query(m.Session).filter(m.Session.user_id == uid).count() == 0
        assert db.scalar(select(m.Invite).where(m.Invite.used_at.is_(None))) is not None
    assert link and signed_in(alice)       # the owner's session goes on


def test_a_session_ends_when_its_person_stops_being_an_owner(app, alice):
    second = join(app, alice, FRANK, role="owner")
    require_sso(app, alice.org)
    assert signed_in(second)
    with app.state.sessions() as db:
        mem = db.scalar(select(m.Membership).join(m.User, m.User.id == m.Membership.user_id)
                        .where(m.User.email == FRANK))
        mem.role = "member"
        db.commit()
    assert not signed_in(second)


def scim(app, alice):
    page = f"/orgs/{alice.org}/security"
    r = alice.post(f"{page}/scim/token", {}, form_page=page)
    tok = re.search(r"scim_[A-Za-z0-9_\-]+", r.text).group(0)
    return {"Authorization": f"Bearer {tok}"}


def test_a_session_ends_when_the_address_moves_under_the_rule(app, alice):
    require_sso(app, alice.org)
    with app.state.sessions() as db:
        db.add(m.SsoDomain(org_id=alice.org, domain="old.test", token="t",
                           verified_at=m.utcnow()))       # claimed, not verified
        db.commit()
    guest = join(app, alice, "frank@old.test")
    assert signed_in(guest)
    with app.state.sessions() as db:
        u = db.scalar(select(m.User).where(m.User.email == "frank@old.test"))
        su = m.ScimUser(org_id=alice.org, user_id=u.id, user_name="frank@old.test")
        db.add(su)
        db.commit()
        sid = su.id
    r = alice.c.patch(f"/scim/v2/Users/{sid}", headers=scim(app, alice), json={
        "schemas": [SCIM_PATCH],
        "Operations": [{"op": "replace", "path": "userName", "value": FRANK}]})
    assert r.status_code == 400 and signed_in(guest)     # not on a verified domain: not the directory's
    with app.state.sessions() as db:
        db.get(m.User, u.id).email = FRANK
        db.commit()
    assert to_sso(guest.c.get("/account"))
    assert not signed_in(guest)


def test_a_session_from_the_workspaces_own_sign_on_stays(app, alice, idp):  # noqa: F811
    setup_sso(app, alice, idp)
    carol, r = sso_login(app, idp, "carol@acme.test")
    assert r.status_code == 303
    require_sso(app, alice.org)
    assert signed_in(carol)
    dan, r = sso_login(app, idp, "dan@acme.test")
    assert r.status_code == 303 and signed_in(dan)
    # a session from another workspace's sign-on does not count
    with app.state.sessions() as db:
        uid = db.scalar(select(m.User.id).where(m.User.email == "dan@acme.test"))
        for s in db.scalars(select(m.Session).where(m.Session.user_id == uid)):
            s.sso_org_id = "another-workspace"
        db.commit()
    assert not signed_in(dan)


def test_start_session_is_the_last_word(app, alice):
    """Whatever a route forgets to check, no session is made."""
    from starlette.requests import Request
    from starlette.responses import Response
    join(app, alice, FRANK)
    require_sso(app, alice.org)
    req = Request({"type": "http", "method": "POST", "path": "/", "headers": [], "app": app,
                   "query_string": b"", "client": ("127.0.0.1", 1), "scheme": "http"})
    with app.state.sessions() as db:
        u = db.scalar(select(m.User).where(m.User.email == FRANK))
        n = db.query(m.Session).count()
        for kw in ({}, {"method": "invite", "mfa": True},
                   {"method": "sso", "sso_org_id": "another-workspace"}):
            with pytest.raises(deps.SsoRequired):
                deps.start_session(req, db, u, Response(), **kw)
        assert db.query(m.Session).count() == n
        deps.start_session(req, db, u, Response(), method="sso", sso_org_id=alice.org)
        assert db.query(m.Session).count() == n + 1


def test_api_tokens_do_not_depend_on_how_people_sign_in(app, alice):
    tok = make_token(alice, alice.pid)
    require_sso(app, alice.org)
    url = f"/api/v1/projects/{alice.pid}/events"
    assert Browser(app).c.post(url, json=[make_event()], headers=auth(tok)).status_code == 201


# --------------------------------------------------------- deactivated over SCIM

@pytest.mark.parametrize("required", [False, True])
def test_single_sign_on_refuses_a_deactivated_person(app, alice, idp, required):  # noqa: F811
    setup_sso(app, alice, idp)
    if required:
        require_sso(app, alice.org)
    h = scim(app, alice)
    sid = alice.c.post("/scim/v2/Users", headers=h, json={
        "userName": "carol@acme.test", "active": True}).json()["id"]
    carol, r = sso_login(app, idp, "carol@acme.test")
    assert r.status_code == 303 and signed_in(carol)

    def active(value):
        r = alice.c.patch(f"/scim/v2/Users/{sid}", headers=h, json={
            "schemas": [SCIM_PATCH],
            "Operations": [{"op": "replace", "value": {"active": value}}]})
        assert r.status_code == 200 and r.json()["active"] is value

    active(False)
    assert not signed_in(carol)
    b, r = sso_login(app, idp, "carol@acme.test")
    assert r.status_code == 403 and "deactivated" in r.text and not signed_in(b)
    # the same person under another subject (an app registered again at the IdP)
    b, r = sso_login(app, idp, "carol@acme.test", sub="another-subject")
    assert r.status_code == 403 and not signed_in(b)
    uid = user(app, "carol@acme.test").id
    with app.state.sessions() as db:
        assert db.scalar(select(m.Membership).where(m.Membership.user_id == uid)) is None
        assert db.query(m.SsoIdentity).filter(m.SsoIdentity.user_id == uid).count() == 1
    last = log_rows(app, alice.org)[-1]
    assert last["action"] == "auth.sign_in_failed" and "deactivated" in last["target"]["reason"]
    active(True)
    b, r = sso_login(app, idp, "carol@acme.test")
    assert r.status_code == 303 and signed_in(b)


@pytest.mark.parametrize("spelling", ["carol@acme.test.", "carol@ACME.test",
                                      "carol@\uff41\uff43\uff4d\uff45.test"])
def test_a_deactivated_person_is_refused_under_another_spelling_of_the_domain(
        app, alice, idp, spelling):  # noqa: F811
    setup_sso(app, alice, idp)
    h = scim(app, alice)
    sid = alice.c.post("/scim/v2/Users", headers=h, json={
        "userName": "carol@acme.test", "active": True}).json()["id"]
    r = alice.c.patch(f"/scim/v2/Users/{sid}", headers=h, json={
        "schemas": [SCIM_PATCH], "Operations": [{"op": "replace", "value": {"active": False}}]})
    assert r.status_code == 200
    with app.state.sessions() as db:
        before = (db.query(m.User).count(), db.query(m.Membership).count())
    b, r = sso_login(app, idp, "carol@acme.test", sub="a-new-subject", email=spelling)
    assert r.status_code == 403 and "deactivated" in r.text and not signed_in(b)
    with app.state.sessions() as db:
        assert (db.query(m.User).count(), db.query(m.Membership).count()) == before


def test_a_new_account_is_kept_under_the_canonical_address(app, alice, idp):  # noqa: F811
    setup_sso(app, alice, idp)
    b, r = sso_login(app, idp, "dave@acme.test", email="Dave@acme.test.")
    assert r.status_code == 303 and signed_in(b)
    assert user(app, "Dave@acme.test.") is None
    assert user(app, "dave@acme.test") is not None


def test_the_rule_names_an_address_on_the_domain_whatever_workspace_it_belongs_to(app, alice):
    """By design: a verified domain is the workspace's proof that it controls those
    addresses, so a person with another workspace's account on such an address uses
    that workspace's single sign-on. Tying it to membership would let a sign-up
    keep a password on the domain."""
    other = Browser(app)
    other.signup("guest@acme.test", "Other")
    require_sso(app, alice.org)
    r = Browser(app).post("/login", {"email": "guest@acme.test", "password": PW},
                          form_page="/login")
    assert to_sso(r, "guest@acme.test")


# ------------------------------------------- the audit log reads what the app reads

@pytest.mark.parametrize("body", ["urlencoded", "multipart", "two-fields-last", "two-parts-last",
                                  "spaces-and-case", "long-first-field"])
def test_a_failed_sign_in_is_logged_for_the_account_that_was_tried(app, alice, body):
    r = send(Browser(app), "/login", body, email="alice@acme.test", password="wrong password")
    assert r.status_code == 401
    last = log_rows(app, alice.org)[-1]
    assert (last["action"], last["actor_label"]) == ("auth.sign_in_failed", "alice@acme.test")


def test_a_repeated_cookie_does_not_hide_who_acted(app, alice):
    name = deps.SESSION_COOKIE
    page = f"/p/{alice.pid}/settings"
    data = {"csrf_token": alice.csrf(page), "name": "t", "scope": "ingest"}
    mine = alice.c.cookies.get(name)
    assert mine
    c = Browser(app).c
    r = c.post(page + "/tokens", data=data,
               headers={"cookie": f"{name}=other; {name}={mine}"})
    assert r.status_code == 200, r.text
    last = log_rows(app, alice.org)[-1]
    assert (last["action"], last["actor_label"]) == ("web.token_create", "alice@acme.test")


def test_a_repeated_demo_cookie_does_not_skip_the_log(tmp_path):
    app = build(tmp_path, demo_org="demo")
    alice = Browser(app)
    alice.pid = alice.signup("alice@acme.test", "Acme")
    with app.state.sessions() as db:
        org = db.get(m.Project, alice.pid).org_id
    page = f"/p/{alice.pid}/settings"
    data = {"csrf_token": alice.csrf(page), "name": "t", "scope": "ingest"}
    v, name = app.state.vault, deps.SESSION_COOKIE
    demo = v.encrypt(v.demo_token(int(time.time()) + 600))
    r = Browser(app).c.post(page + "/tokens", data=data, headers={
        "cookie": f"{deps.DEMO_COOKIE}={demo}; {deps.DEMO_COOKIE}=x; "
                  f"{name}={alice.c.cookies.get(name)}"})
    assert r.status_code == 200, r.text
    with app.state.sessions() as db:
        assert [e.action for e in audit.entries(db, org)][0] == "web.token_create"
