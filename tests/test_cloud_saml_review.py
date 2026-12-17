"""Fixes after review of the SAML sign-on: required sign-on cannot be skipped
with another form encoding, assertion records last as long as the assertion,
deactivated SCIM users stay out, and smaller page and settings points. Skips
cleanly without the cloud extra or the saml extra."""

from __future__ import annotations

import datetime as dt
import re

import pytest

for _mod in ("fastapi", "sqlalchemy", "jinja2", "argon2", "cryptography", "httpx", "multipart",
             "onelogin.saml2", "xmlsec", "lxml"):
    pytest.importorskip(_mod)

from sqlalchemy import select  # noqa: E402

from hotato.cloud import db as m  # noqa: E402
from hotato.cloud import oidc, saml  # noqa: E402
from tests.saml_idp import Idp  # noqa: E402
from tests.test_cloud_saml import PW, Browser, World, make_app, refused  # noqa: E402,F401


@pytest.fixture()
def w(tmp_path):
    return World(make_app(tmp_path))


@pytest.fixture()
def live(w):
    w.turn_on()
    return w


def _bob(w):
    """bob@example.com: a member of the workspace with a password."""
    from hotato.cloud.security import hash_password
    with w.app.state.sessions() as db:
        u = m.User(email="bob@example.com", pw_hash=hash_password(PW))
        db.add(u)
        db.flush()
        db.add(m.Membership(org_id=w.org, user_id=u.id, role="member"))
        db.commit()


def _required(w):
    _bob(w)
    assert w.owner.post(w.page + "/state", {"action": "enforce"},
                        form_page=w.page).status_code == 303


def signed_in(b):
    """True when the browser's cookies open a page that needs an account."""
    return b.c.get("/account").status_code == 200


def _no_session(r):
    return r.status_code == 303 and r.headers["location"].startswith("/sso")


# ------------------------------------------------- required sign-on, all encodings

def test_required_sign_on_holds_for_a_multipart_login(live):
    _required(live)
    b = Browser(live.app)
    tok = b.csrf("/login")
    r = b.c.post("/login", files={"email": (None, "bob@example.com"), "password": (None, PW),
                                  "csrf_token": (None, tok)})
    assert _no_session(r), r.headers.get("location")


def test_required_sign_on_holds_with_a_decoy_email(live):
    _required(live)
    b = Browser(live.app)
    tok = b.csrf("/login")
    body = f"email=nobody@other.test&email=bob@example.com&password={PW}&csrf_token={tok}"
    r = b.c.post("/login", content=body,
                 headers={"content-type": "application/x-www-form-urlencoded"})
    assert _no_session(r), r.headers.get("location")
    # the app reads the last value: the decoy is tried, and it is nobody's account
    body = f"email=bob@example.com&email=nobody@other.test&password={PW}&csrf_token={tok}"
    r = b.c.post("/login", content=body,
                 headers={"content-type": "application/x-www-form-urlencoded"})
    assert r.status_code == 401 and not signed_in(b)


def test_required_sign_on_holds_for_a_multipart_signup(live):
    _required(live)
    b = Browser(live.app)
    tok = b.csrf("/signup")
    r = b.c.post("/signup", files={"email": (None, "newbie@example.com"),
                                   "password": (None, PW), "org_name": (None, "X"),
                                   "csrf_token": (None, tok)})
    assert _no_session(r)
    with live.app.state.sessions() as db:
        assert db.scalar(select(m.User).where(m.User.email == "newbie@example.com")) is None


def test_required_sign_on_holds_for_a_padded_body(live):
    _required(live)
    b = Browser(live.app)
    tok = b.csrf("/login")
    body = "pad=" + "a" * 70000 + f"&email=bob@example.com&password={PW}&csrf_token={tok}"
    r = b.c.post("/login", content=body,
                 headers={"content-type": "application/x-www-form-urlencoded"})
    assert _no_session(r) and not signed_in(b)


def test_a_multipart_login_of_an_owner_still_works(live):
    _required(live)
    b = Browser(live.app)
    tok = b.csrf("/login")
    r = b.c.post("/login", files={"email": (None, "alice@example.com"), "password": (None, PW),
                                  "csrf_token": (None, tok)})
    assert r.status_code == 303 and not r.headers["location"].startswith("/sso")


# -------------------------------------------------- the one-time record

def _seen(w):
    with w.app.state.sessions() as db:
        return [r.expires_at for r in db.scalars(select(saml.SamlAssertionSeen))]


def test_the_record_lasts_as_long_as_the_assertion_without_a_confirmation_end(live):
    w = live
    w.save(idp_initiated="1")
    xml = w.idp.response(w.org, irt=None, email="bob@example.com", confirm_after=False,
                         not_after=86400)
    r = w.acs(Browser(w.app), xml)
    assert r.status_code == 303
    ends = _seen(w)
    assert max(ends) > m.utcnow() + dt.timedelta(hours=23)


def test_an_assertion_valid_for_years_is_refused_not_an_error(live):
    w = live
    b, rid = w.start()
    far = "9999-12-31T23:59:59Z"
    xml = w.idp.response(w.org, irt=rid, email="bob@example.com", confirm_after=far,
                         not_after=far)
    r = w.acs(b, xml)
    assert refused(r), r.status_code
    assert w.sso_sessions() == 0


def test_an_assertion_with_no_end_time_is_not_recorded():
    class Db:  # never reached
        pass
    with pytest.raises(saml.SamlError):
        saml.remember_assertion(Db(), "o", "_a", None)


# ---------------------------------------------------- deactivated through SCIM

def test_a_user_deactivated_through_scim_cannot_sign_in(live):
    w = live
    r = w.login("sue@example.com")[1]
    assert r.status_code == 303
    with w.app.state.sessions() as db:
        u = db.scalar(select(m.User).where(m.User.email == "sue@example.com"))
        db.query(m.Membership).filter(m.Membership.user_id == u.id,
                                      m.Membership.org_id == w.org).delete()
        db.add(m.ScimUser(org_id=w.org, user_id=u.id, user_name="sue@example.com", active=False))
        db.commit()
    r = w.login("sue@example.com")[1]
    assert refused(r)
    assert "sue@example.com" not in (w.user_orgs("sue@example.com") or {}) and \
        w.org not in (w.user_orgs("sue@example.com") or {})


@pytest.mark.parametrize("required", [False, True])
def test_a_deactivated_person_stays_out_under_any_spelling_until_activated(live, required):
    w = live
    if required:
        _required(w)
    carol, r = w.login("carol@example.com")
    assert r.status_code == 303 and signed_in(carol)
    with w.app.state.sessions() as db:     # the rows a SCIM deactivation leaves
        u = db.scalar(select(m.User).where(m.User.email == "carol@example.com"))
        db.query(m.Membership).filter(m.Membership.user_id == u.id).delete()
        db.add(m.ScimUser(org_id=w.org, user_id=u.id, user_name="carol@example.com",
                          active=False))
        db.commit()
        before = (db.query(m.User).count(), db.query(m.Membership).count())
    # every spelling of the domain, and a name id the workspace has not seen
    for email in ("carol@example.com", "carol@example.com.", "carol@EXAMPLE.com",
                  "carol@\uff45\uff58ample.com"):
        for kw in ({}, {"nameid": "a-new-name-id"}):
            b, r = w.login(email, **kw)
            assert r.status_code == 403 and "deactivated" in r.text, (email, kw)
            assert not signed_in(b)
    with w.app.state.sessions() as db:
        assert (db.query(m.User).count(), db.query(m.Membership).count()) == before
        db.scalar(select(m.ScimUser)).active = True
        db.commit()
    b, r = w.login("carol@example.com")
    assert r.status_code == 303 and signed_in(b)


# ------------------------------------------- required sign-on, one place decides

def _bobs_sessions(db):
    uid = db.scalar(select(m.User.id).where(m.User.email == "bob@example.com"))
    return list(db.scalars(select(m.Session).where(m.Session.user_id == uid)))


def test_a_saml_sign_in_satisfies_required_sign_on(live):
    """A SAML session is made and kept; one from another workspace is ended."""
    w = live
    _required(w)
    b, r = w.login("bob@example.com")
    assert r.status_code == 303 and not r.headers["location"].startswith("/sso")
    assert signed_in(b) and signed_in(b)
    with w.app.state.sessions() as db:
        for s in _bobs_sessions(db):
            s.sso_org_id = "another-workspace"
        db.commit()
    assert not signed_in(b)


def test_requiring_saml_ends_a_session_from_another_way_in(live):
    w = live
    b, r = w.login("bob@example.com")
    with w.app.state.sessions() as db:
        for s in _bobs_sessions(db):
            s.method, s.sso_org_id = "password", None
        db.commit()
    assert signed_in(b)
    with w.app.state.sessions() as db:
        db.get(saml.SamlConnection, w.org).enforce = True
        db.commit()
    assert not signed_in(b) and signed_in(w.owner)


def test_required_saml_covers_every_spelling_of_the_domain(live):
    from hotato.cloud import deps
    w = live
    _required(w)
    with w.app.state.sessions() as db:
        for dom in ("example.com", "example.com.", "EXAMPLE.com", "\uff45\uff58ample.com"):
            assert deps.needs_sso(db, f"new@{dom}"), dom
            assert not deps.needs_sso(db, f"new@{dom}", w.org), dom
            assert saml.lookup(db, f"new@{dom}").org_id == w.org, dom
        assert not deps.needs_sso(db, "alice@example.com")    # the owner
        assert not deps.needs_sso(db, "new@else.test")


def test_start_session_refuses_every_other_way_in_under_required_saml(live):
    """Whatever a route forgets to check, no session is made."""
    from starlette.requests import Request
    from starlette.responses import Response

    from hotato.cloud import deps
    w = live
    _required(w)
    req = Request({"type": "http", "method": "GET", "path": "/login", "headers": [],
                   "app": w.app, "query_string": b"", "client": ("127.0.0.1", 1),
                   "scheme": "https"})
    with w.app.state.sessions() as db:
        u = db.scalar(select(m.User).where(m.User.email == "bob@example.com"))
        for kw in ({}, {"method": "invite", "mfa": True}, {"method": "saml"},
                   {"method": "saml", "sso_org_id": "another-workspace"}):
            with pytest.raises(deps.SsoRequired):
                deps.start_session(req, db, u, Response(), **kw)


def test_a_saml_session_is_not_ended_by_old_openid_connect_settings(live):
    """The re-check asks the OpenID Connect provider; a SAML session has none."""
    w = live
    with w.app.state.sessions() as db:
        db.add(m.SsoConnection(org_id=w.org, issuer="https://old.example.test", client_id="c",
                               enabled=False, recheck_minutes=5))
        db.commit()
    b, r = w.login("bob@example.com")
    assert r.status_code == 303 and signed_in(b)


def test_a_saml_sign_in_meets_a_required_second_factor(live):
    """As with OpenID Connect, the provider answers for the second factor."""
    w = live
    with w.app.state.sessions() as db:
        db.add(m.OrgAuthPolicy(org_id=w.org, require_mfa="all"))
        db.commit()
    b, r = w.login("bob@example.com")
    assert r.status_code == 303 and signed_in(b)


# ------------------------------------------------ the extra missing on the server

def test_a_member_of_a_required_domain_is_told_the_truth_when_the_extra_is_missing(live, monkeypatch):
    w = live
    _required(w)
    monkeypatch.setattr(saml, "available", lambda: False)
    monkeypatch.setattr(oidc, "available", lambda: True)
    b = Browser(w.app)
    r = b.post("/sso", {"email": "bob@example.com"}, form_page="/sso")
    assert "not set up" not in r.text
    assert "administrator" in r.text.lower() and r.status_code in (404, 503)


# ------------------------------------------------------------ metadata

def test_our_metadata_does_not_lapse_in_days(w):
    w.save()
    r = w.owner.c.get(f"/sso/saml/{w.org}/metadata")
    until = re.search(r'validUntil="([^"]+)"', r.text).group(1)
    end = dt.datetime.strptime(until, "%Y-%m-%dT%H:%M:%SZ")
    assert end > dt.datetime.utcnow() + dt.timedelta(days=300)


# ------------------------------------------------ moving the provider while on

def test_moving_the_provider_while_on_turns_saml_off_until_tested(live):
    w = live
    other = Idp(entity="https://other.example.test/meta", sso="https://other.example.test/sso")
    w.save(idp=other)
    with w.app.state.sessions() as db:
        c = db.get(saml.SamlConnection, w.org)
        assert not c.enabled and not c.enforce and c.last_test_ok is None
    r = w.owner.post(w.page + "/state", {"action": "enable"}, form_page=w.page)
    assert r.status_code in (400, 403)


# ------------------------------------------------------------ the page

def test_the_required_note_shows_only_when_required(live):
    w = live
    page = w.owner.c.get(w.page).text
    assert "sign in through your provider only" not in page
    _required(w)
    assert "sign in through your provider only" in w.owner.c.get(w.page).text
