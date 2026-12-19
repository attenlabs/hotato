"""SAML 2.0 sign-on (saml.py): setup, test sign-on, who may join, and the
security checks on a response. The tests build their own identity provider with
a key made here (tests/saml_idp.py). Skips cleanly without the cloud extra or
the saml extra; no network."""

from __future__ import annotations

import datetime as dt
import re
import time

import pytest

for _mod in ("fastapi", "sqlalchemy", "jinja2", "argon2", "cryptography", "httpx", "multipart",
             "onelogin.saml2", "xmlsec", "lxml"):
    pytest.importorskip(_mod)

from fastapi.testclient import TestClient  # noqa: E402
from lxml import etree  # noqa: E402
from sqlalchemy import func, select  # noqa: E402

from hotato.cloud import db as m  # noqa: E402
from hotato.cloud import jobs, saml  # noqa: E402
from hotato.cloud.app import create_app  # noqa: E402
from hotato.cloud.config import Settings  # noqa: E402
from tests.saml_idp import BASE, Idp, b64, make_cert, request_id_of, sp_acs, sp_entity  # noqa: E402

SECRET = "test-secret-test-secret-test-secret"
PW = "correct horse battery"
CSRF_RE = re.compile(r'name="csrf_token" value="([0-9a-f]+)"')
SAML_NS = {"saml": "urn:oasis:names:tc:SAML:2.0:assertion",
           "samlp": "urn:oasis:names:tc:SAML:2.0:protocol"}


class Browser:
    def __init__(self, app):
        self.app = app
        self.c = TestClient(app, base_url=BASE, follow_redirects=False)

    def csrf(self, path):
        return CSRF_RE.search(self.c.get(path).text).group(1)

    def post(self, path, data=None, form_page=None, **kw):
        data = dict(data or {})
        data.setdefault("csrf_token", self.csrf(form_page or path))
        return self.c.post(path, data=data, **kw)


def make_app(tmp_path, db="sqlite://", **over):
    return create_app(Settings.from_env(secret=SECRET, database_url=db, allow_signup=True,
                                        public_url=BASE, artifact_dir=str(tmp_path / "art"),
                                        **over), job_runner=jobs.InlineJobRunner())


class World:
    """An app with one workspace (Acme, owner alice, verified domain example.com)
    and an identity provider set up for it."""

    def __init__(self, app):
        self.app = app
        self.owner = Browser(app)
        r = self.owner.post("/signup", {"email": "alice@example.com", "password": PW,
                                        "org_name": "Acme"}, form_page="/signup")
        assert r.status_code == 303
        with app.state.sessions() as db:
            self.org = db.scalar(select(m.Org.id))
            db.add(m.SsoDomain(org_id=self.org, domain="example.com", token="t",
                               verified_at=m.utcnow(), verified_domain="example.com"))
            db.commit()
        self.idp = Idp()
        self.page = f"/orgs/{self.org}/security/saml"

    def save(self, idp=None, **over):
        idp = idp or self.idp
        data = {"entity_id": idp.entity, "sso_url": idp.sso, "certificate": idp.cert,
                "default_role": "member", "jit": "1"}
        data.update(over)
        return self.owner.post(self.page, data, form_page=self.page)

    def start(self, browser=None, next_path=""):
        b = browser or Browser(self.app)
        r = b.c.get(f"/sso/saml/{self.org}/start" + (f"?next={next_path}" if next_path else ""))
        assert r.status_code == 303, r.text[:300]
        assert r.headers["location"].startswith(self.idp.sso)
        return b, request_id_of(r.headers["location"])

    def acs(self, browser, xml, relay=""):
        data = {"SAMLResponse": b64(xml)}
        if relay:
            data["RelayState"] = relay
        return browser.c.post(f"/sso/saml/{self.org}/acs", data=data)

    def login(self, email="bob@example.com", idp=None, sign="assertion", mutate=None, **kw):
        """Start in a new browser and post the provider's answer."""
        b, rid = self.start()
        xml = (idp or self.idp).response(self.org, irt=rid, sign=sign, email=email, **kw)
        if mutate:
            xml = mutate(xml)
        return b, self.acs(b, xml)

    def test_signon(self, email="tester@example.com"):
        r = self.owner.post(self.page + "/test", form_page=self.page)
        assert r.status_code == 303 and r.headers["location"].startswith(self.idp.sso)
        rid = request_id_of(r.headers["location"])
        r = self.acs(self.owner, self.idp.response(self.org, irt=rid, email=email))
        assert r.status_code == 303 and "test-ok" in r.headers["location"], r.text[:300]

    def turn_on(self):
        self.save()
        self.test_signon()
        r = self.owner.post(self.page + "/state", {"action": "enable"}, form_page=self.page)
        assert r.status_code == 303

    def sso_sessions(self):
        with self.app.state.sessions() as db:
            return db.scalar(select(func.count()).select_from(m.Session)
                             .where(m.Session.method == "saml"))

    def user_orgs(self, email):
        with self.app.state.sessions() as db:
            u = db.scalar(select(m.User).where(m.User.email == email))
            if u is None:
                return None
            return {mm.org_id: mm.role for mm in db.scalars(
                select(m.Membership).where(m.Membership.user_id == u.id))}


def refused(r):
    return r.status_code in (400, 403)


@pytest.fixture()
def w(tmp_path):
    return World(make_app(tmp_path))


@pytest.fixture()
def live(w):
    w.turn_on()
    return w


# ------------------------------------------------------------------ setup

def test_page_shows_our_entity_id_response_address_and_metadata(w):
    r = w.owner.c.get(w.page)
    assert r.status_code == 200
    assert sp_entity(w.org) in r.text and sp_acs(w.org) in r.text
    w.save()
    html = w.owner.c.get(w.page).text
    assert "EntityDescriptor" in html and "AssertionConsumerService" in html
    meta = w.owner.c.get(f"/sso/saml/{w.org}/metadata")
    assert meta.status_code == 200 and sp_acs(w.org) in meta.text


def test_only_an_owner_sees_the_page(w):
    assert Browser(w.app).c.get(w.page).status_code in (303, 401, 403)
    assert w.owner.c.get(f"/orgs/{'0' * 32}/security/saml").status_code == 404


def test_entering_the_three_values_saves_them(w):
    r = w.save()
    assert r.status_code == 303
    with w.app.state.sessions() as db:
        c = db.get(saml.SamlConnection, w.org)
        assert c.idp_entity_id == w.idp.entity and c.idp_sso_url == w.idp.sso
        assert c.idp_certs.startswith("-----BEGIN CERTIFICATE-----")
        assert not c.enabled and c.last_test_ok is None and not c.allow_idp_initiated


def test_pasted_metadata_fills_the_values(w):
    r = w.owner.post(w.page, {"metadata": w.idp.metadata(), "default_role": "member"},
                     form_page=w.page)
    assert r.status_code == 303
    with w.app.state.sessions() as db:
        c = db.get(saml.SamlConnection, w.org)
        assert c.idp_entity_id == w.idp.entity and c.idp_sso_url == w.idp.sso
        assert len(saml.split_pem(c.idp_certs)) == 1


def test_uploaded_metadata_file_fills_the_values(w):
    data = {"default_role": "member", "csrf_token": w.owner.csrf(w.page)}
    r = w.owner.c.post(w.page, data=data, files={"metadata_file": (
        "idp.xml", w.idp.metadata().encode(), "text/xml")})
    assert r.status_code == 303
    with w.app.state.sessions() as db:
        assert db.get(saml.SamlConnection, w.org).idp_entity_id == w.idp.entity


def test_metadata_is_never_fetched_from_an_address(w, monkeypatch):
    import socket
    import urllib.request

    def boom(*a, **k):
        raise AssertionError("network used")
    monkeypatch.setattr(socket.socket, "connect", boom)
    monkeypatch.setattr(socket, "create_connection", boom)
    monkeypatch.setattr(urllib.request, "urlopen", boom)
    r = w.owner.post(w.page, {"metadata": "https://idp.example.test/metadata.xml",
                              "default_role": "member"}, form_page=w.page)
    assert r.status_code == 400


@pytest.mark.parametrize("bad", [
    '<?xml version="1.0"?><!DOCTYPE x [<!ENTITY e SYSTEM "file:///etc/passwd">]><x>&e;</x>',
    "<a>" * 200 + "</a>" * 200,
    "<x>" + "<y/>" * 6000 + "</x>",
    "<x>" + "a" * 250_000 + "</x>",
])
def test_hostile_metadata_is_refused(w, bad):
    r = w.owner.post(w.page, {"metadata": bad, "default_role": "member"}, form_page=w.page)
    assert r.status_code == 400
    with w.app.state.sessions() as db:
        assert db.get(saml.SamlConnection, w.org) is None


def test_weak_or_expired_certificates_are_refused(w):
    _k, weak = make_cert(bits=1024)
    assert w.save(certificate=weak).status_code == 400
    _k, old = make_cert(days=-1, start_days=-30)
    assert w.save(certificate=old).status_code == 400
    assert w.save(certificate="not a certificate").status_code == 400
    assert w.save(sso_url="ftp://idp.example.test/x").status_code == 400
    assert w.save(entity_id="").status_code == 400


def test_without_the_extra_the_page_names_it_and_the_app_runs(w, monkeypatch):
    monkeypatch.setattr(saml, "available", lambda: False)
    html = w.owner.c.get(w.page).text
    assert "hotato[saml]" in html
    assert w.owner.c.get("/healthz").status_code == 200


# ----------------------------------------------------- test before required

def test_saml_cannot_be_turned_on_before_a_test_passes(w):
    w.save()
    r = w.owner.post(w.page + "/state", {"action": "enable"}, form_page=w.page)
    assert r.status_code == 400
    r = w.owner.post(w.page + "/state", {"action": "enforce"}, form_page=w.page)
    assert r.status_code == 400
    with w.app.state.sessions() as db:
        assert not db.get(saml.SamlConnection, w.org).enabled


def test_a_failed_test_does_not_unlock(w):
    w.save()
    r = w.owner.post(w.page + "/test", form_page=w.page)
    rid = request_id_of(r.headers["location"])
    other = Idp()
    r = w.acs(w.owner, other.response(w.org, irt=rid))      # signed by a key we do not trust
    assert r.status_code == 303 and "test-failed" in r.headers["location"]
    assert w.owner.post(w.page + "/state", {"action": "enable"},
                        form_page=w.page).status_code == 400


def test_a_passed_test_signs_nobody_in_and_allows_turning_on(w):
    w.save()
    w.test_signon()
    assert w.sso_sessions() == 0
    assert w.user_orgs("tester@example.com") is None
    assert w.owner.post(w.page + "/state", {"action": "enable"},
                        form_page=w.page).status_code == 303
    assert w.owner.post(w.page + "/state", {"action": "enforce"},
                        form_page=w.page).status_code == 303
    assert "required" in w.owner.c.get(w.page).text


def test_changing_the_provider_resets_the_test(live):
    w = live
    other = Idp(entity="https://other.example.test/meta")
    w.save(idp=other)
    with w.app.state.sessions() as db:
        c = db.get(saml.SamlConnection, w.org)
        assert c.last_test_ok is None and not c.enforce


# ------------------------------------------------------------- the sign-in

def test_a_valid_sign_in_opens_the_account_joins_and_starts_a_session(live):
    w = live
    b, r = w.login()
    assert r.status_code == 303 and r.headers["location"] == "/"
    assert w.user_orgs("bob@example.com") == {w.org: "member"}
    assert w.sso_sessions() == 1
    assert b.c.get(f"/orgs/{w.org}/security/saml").status_code == 403    # a member, not an owner


def test_sign_in_returns_to_the_page_it_started_from(live):
    w = live
    b, rid = w.start(next_path="/p/abc/issues")
    r = w.acs(b, w.idp.response(w.org, irt=rid, email="bob@example.com"))
    assert r.status_code == 303 and r.headers["location"] == "/p/abc/issues"


def test_sign_in_is_audited(live):
    w = live
    w.login()
    with w.app.state.sessions() as db:
        acts = [e.action for e in db.scalars(select(m.AuditEvent).where(
            m.AuditEvent.org_id == w.org))]
    assert "auth.sign_in" in acts


def test_the_attribute_wins_over_a_name_id_that_is_not_an_email(live):
    w = live
    b, rid = w.start()
    xml = w.idp.response(w.org, irt=rid, email="carol@example.com", nameid="u-1234")
    assert w.acs(b, xml).status_code == 303
    assert w.user_orgs("carol@example.com")


def test_two_different_email_values_are_refused(live):
    w = live
    b, rid = w.start()
    xml = w.idp.response(w.org, irt=rid, email="x@example.com",
                         attrs={"email": ["bob@example.com", "alice@example.com"]})
    assert refused(w.acs(b, xml))
    assert w.sso_sessions() == 0


# ----------------------------------------------------------------- who joins

def test_an_email_outside_the_verified_domains_is_refused(live):
    w = live
    _b, r = w.login(email="eve@elsewhere.test")
    assert refused(r) and w.user_orgs("eve@elsewhere.test") is None


def test_without_just_in_time_a_stranger_needs_an_invite(live):
    w = live
    w.save(jit="")
    _b, r = w.login(email="dave@example.com")
    assert refused(r) and w.user_orgs("dave@example.com") is None


def test_a_member_still_signs_in_without_just_in_time_and_a_removed_one_does_not(live):
    w = live
    w.login(email="dave@example.com")                 # joins while just-in-time is on
    w.save(jit="")
    _b, r = w.login(email="dave@example.com")
    assert r.status_code == 303
    with w.app.state.sessions() as db:
        uid = db.scalar(select(m.User.id).where(m.User.email == "dave@example.com"))
        db.query(m.Membership).filter(m.Membership.user_id == uid).delete()
        db.commit()
    _b, r = w.login(email="dave@example.com")
    assert refused(r)
    assert w.user_orgs("dave@example.com") == {}


def test_new_accounts_get_the_chosen_role(live):
    w = live
    w.save(default_role="viewer")
    w.login(email="vera@example.com")
    assert w.user_orgs("vera@example.com") == {w.org: "viewer"}


def test_a_disabled_workspace_refuses_sign_in(live):
    w = live
    w.owner.post(w.page + "/state", {"action": "disable"}, form_page=w.page)
    b = Browser(w.app)
    assert refused(w.acs(b, w.idp.response(w.org, irt="x")))
    assert w.owner.c.get(f"/sso/saml/{w.org}/start").status_code == 404


def test_one_active_method_per_workspace(live):
    w = live
    with w.app.state.sessions() as db:
        db.add(m.SsoConnection(org_id=w.org, issuer="https://i.example.test", client_id="c",
                               last_test_ok=True))
        db.commit()
    page = f"/orgs/{w.org}/security"
    r = w.owner.post(page + "/sso/state", {"action": "enable"}, form_page=page)
    assert r.status_code == 400
    w.owner.post(w.page + "/state", {"action": "disable"}, form_page=w.page)
    with w.app.state.sessions() as db:
        db.get(m.SsoConnection, w.org).enabled = True
        db.commit()
    r = w.owner.post(w.page + "/state", {"action": "enable"}, form_page=w.page)
    assert r.status_code == 400


def test_required_sign_on_sends_the_domain_to_saml_but_not_the_owner(live):
    w = live
    assert w.owner.post(w.page + "/state", {"action": "enforce"},
                        form_page=w.page).status_code == 303
    b = Browser(w.app)
    r = b.post("/login", {"email": "bob@example.com", "password": PW}, form_page="/login")
    assert r.status_code == 303 and r.headers["location"].startswith("/sso")
    r = b.post("/sso", {"email": "bob@example.com"}, form_page="/sso")
    assert r.status_code == 303 and r.headers["location"].startswith(w.idp.sso)
    b2 = Browser(w.app)
    r = b2.post("/login", {"email": "alice@example.com", "password": PW}, form_page="/login")
    assert r.status_code == 303 and not r.headers["location"].startswith("/sso")


# --------------------------------------------------------- signature checks

def test_an_unsigned_assertion_is_refused(live):
    w = live
    _b, r = w.login(sign="none")
    assert refused(r) and w.sso_sessions() == 0


def test_a_signed_response_alone_is_not_enough(live):
    w = live
    _b, r = w.login(sign="response")
    assert refused(r) and w.sso_sessions() == 0


def test_signed_response_and_assertion_both_are_accepted(live):
    w = live
    _b, r = w.login(sign="both")
    assert r.status_code == 303


def test_a_signature_by_another_key_is_refused(live):
    w = live
    _b, r = w.login(idp=Idp(entity=w.idp.entity))
    assert refused(r) and w.sso_sessions() == 0


def test_a_tampered_assertion_is_refused(live):
    w = live
    _b, r = w.login(email="bob@example.com",
                    mutate=lambda x: x.replace("bob@example.com", "alice@example.com"))
    assert refused(r) and w.sso_sessions() == 0


def test_weak_algorithms_are_refused(live):
    from onelogin.saml2.constants import OneLogin_Saml2_Constants as C
    w = live
    _b, r = w.login(sig_alg=C.RSA_SHA1, digest=C.SHA1)
    assert refused(r)
    _b, r = w.login(sig_alg=C.RSA_SHA256, digest=C.SHA1)
    assert refused(r)
    _b, r = w.login(sig_alg=C.RSA_SHA256, digest=C.SHA256)
    assert r.status_code == 303


def test_a_failure_status_is_refused(live):
    w = live
    b, rid = w.start()
    xml = w.idp.response(w.org, irt=rid, status="Requester")
    assert refused(w.acs(b, xml))


# ---------------------------------------------- audience, recipient, window

def test_wrong_audience_is_refused(live):
    w = live
    _b, r = w.login(audience="https://other.example.test/sp")
    assert refused(r) and w.sso_sessions() == 0


def test_an_assertion_for_another_workspace_audience_is_refused(live):
    w = live
    _b, r = w.login(audience=sp_entity("f" * 32))
    assert refused(r)


def test_wrong_recipient_is_refused(live):
    w = live
    _b, r = w.login(recipient=f"{BASE}/sso/saml/{'f' * 32}/acs")
    assert refused(r)


def test_wrong_destination_is_refused(live):
    w = live
    b, rid = w.start()
    xml = w.idp.response(w.org, irt=rid, destination=f"{BASE}/elsewhere")
    assert refused(w.acs(b, xml))


def test_an_expired_assertion_is_refused_and_small_skew_is_allowed(live):
    w = live
    _b, r = w.login(not_before=-900, not_after=-300, confirm_after=300)   # conditions over
    assert refused(r)
    _b, r = w.login(not_before=-900, not_after=300, confirm_after=-30)    # confirmation over
    assert refused(r)
    _b, r = w.login(not_before=-900, not_after=-30, confirm_after=300)    # inside the skew
    assert r.status_code == 303


def test_an_assertion_not_yet_valid_is_refused_and_small_skew_is_allowed(live):
    w = live
    _b, r = w.login(not_before=300, not_after=900)
    assert refused(r)
    _b, r = w.login(not_before=30, not_after=900)
    assert r.status_code == 303


# --------------------------------------------------------- InResponseTo etc.

def test_a_response_for_a_sign_in_started_in_another_browser_is_refused(live):
    w = live
    _victim, rid = w.start()
    stranger = Browser(w.app)                               # no cookie, never started one
    xml = w.idp.response(w.org, irt=rid, email="bob@example.com")
    assert refused(w.acs(stranger, xml))
    assert w.sso_sessions() == 0


def test_a_browser_with_its_own_sign_in_cannot_use_anothers_response(live):
    w = live
    victim, rid = w.start()
    stranger, _own = w.start()                              # a valid cookie, another request
    xml = w.idp.response(w.org, irt=rid, email="bob@example.com")
    assert refused(w.acs(stranger, xml))
    assert w.sso_sessions() == 0
    assert w.acs(victim, xml).status_code == 303            # the victim's own browser still works


def test_a_response_to_another_request_is_refused(live):
    w = live
    b, _rid = w.start()
    assert refused(w.acs(b, w.idp.response(w.org, irt="_not_ours")))


def test_a_started_sign_in_is_used_once(live):
    w = live
    b, rid = w.start()
    assert w.acs(b, w.idp.response(w.org, irt=rid, email="bob@example.com")).status_code == 303
    again = w.idp.response(w.org, irt=rid, email="bob@example.com")
    assert refused(w.acs(b, again))


def test_sign_on_started_by_the_provider_is_off_unless_the_owner_turns_it_on(live):
    w = live
    b = Browser(w.app)
    assert refused(w.acs(b, w.idp.response(w.org, irt=None, email="bob@example.com")))
    w.save(idp_initiated="1")
    assert w.acs(Browser(w.app), w.idp.response(
        w.org, irt=None, email="bob@example.com")).status_code == 303


@pytest.mark.parametrize("relay,expected", [
    ("/p/abc/issues", "/p/abc/issues"),
    ("https://evil.example.test/x", "/"),
    ("//evil.example.test/x", "/"),
    ("/\\evil.example.test", "/"),
    ("javascript:alert(1)", "/"),
    ("", "/"),
])
def test_relay_state_only_leads_to_our_own_pages(live, relay, expected):
    w = live
    w.save(idp_initiated="1")
    r = w.acs(Browser(w.app), w.idp.response(w.org, irt=None, email="bob@example.com"), relay)
    assert r.status_code == 303 and r.headers["location"] == expected


def test_relay_state_is_ignored_when_the_sign_in_started_here(live):
    w = live
    b, rid = w.start(next_path="/p/mine")
    r = w.acs(b, w.idp.response(w.org, irt=rid), "https://evil.example.test/")
    assert r.headers["location"] == "/p/mine"


# ------------------------------------------------------------------- replay

def test_an_assertion_is_accepted_once_even_after_a_restart_and_on_two_servers(tmp_path):
    path = tmp_path / "app.sqlite3"
    url = f"sqlite:///{path}"
    w1 = World(make_app(tmp_path, url))
    w1.turn_on()
    w1.save(idp_initiated="1")
    xml = w1.idp.response(w1.org, irt=None, email="bob@example.com")
    assert w1.acs(Browser(w1.app), xml).status_code == 303
    assert refused(w1.acs(Browser(w1.app), xml))              # the same server
    app2 = make_app(tmp_path, url)                             # a restart, or a second server
    w1.app = app2
    assert refused(w1.acs(Browser(app2), xml))
    fresh = w1.idp.response(w1.org, irt=None, email="bob@example.com")
    assert w1.acs(Browser(app2), fresh).status_code == 303


def test_remember_assertion_keys_on_the_workspace_and_expires(w):
    with w.app.state.sessions() as db:
        saml.remember_assertion(db, w.org, "_x", int(time.time()) + 60)
        with pytest.raises(saml.SamlError):
            saml.remember_assertion(db, w.org, "_x", int(time.time()) + 60)
        db.query(saml.SamlAssertionSeen).update({"expires_at": m.utcnow() - dt.timedelta(hours=1)})
        db.commit()
        saml.remember_assertion(db, w.org, "_y", int(time.time()) + 60)   # purges the old row
        assert db.scalar(select(func.count()).select_from(saml.SamlAssertionSeen)) == 1


# ---------------------------------------------------------- wrapping attacks

def _tree(xml):
    return etree.fromstring(xml.encode())


def _sig(el):
    return el.find("{http://www.w3.org/2000/09/xmldsig#}Signature")


def _forge(w, build):
    """Post a forgery built from a response the provider signed for mallory."""
    b, rid = w.start()
    root = _tree(w.idp.response(w.org, irt=rid, email="mallory@example.com"))
    build(root)
    r = w.acs(b, etree.tostring(root))
    assert refused(r), r.status_code
    assert w.sso_sessions() == 0
    assert w.user_orgs("alice@example.com") == {w.org: "owner"}


def _evil_copy(root, email="alice@example.com"):
    import copy
    good = root.find("saml:Assertion", SAML_NS)
    evil = copy.deepcopy(good)
    evil.remove(_sig(evil))
    evil.set("ID", "_evil")
    for el in evil.iter("{%s}AttributeValue" % SAML_NS["saml"], "{%s}NameID" % SAML_NS["saml"]):
        el.text = email
    return good, evil


def test_wrapping_signed_assertion_moved_into_extensions(live):
    def build(root):
        good, evil = _evil_copy(root)
        ext = etree.SubElement(root, "{%s}Extensions" % SAML_NS["samlp"])
        root.remove(good)
        ext.append(good)
        root.append(evil)
    _forge(live, build)


def test_wrapping_second_unsigned_assertion_first(live):
    def build(root):
        good, evil = _evil_copy(root)
        good.addprevious(evil)
    _forge(live, build)


def test_wrapping_second_unsigned_assertion_after(live):
    def build(root):
        good, evil = _evil_copy(root)
        good.addnext(evil)
    _forge(live, build)


def test_wrapping_evil_assertion_inside_the_signed_one(live):
    def build(root):
        good, evil = _evil_copy(root)
        good.append(evil)
    _forge(live, build)


def test_wrapping_signature_copied_into_an_unsigned_assertion(live):
    import copy

    def build(root):
        good, evil = _evil_copy(root)
        evil.insert(1, copy.deepcopy(_sig(good)))
        root.replace(good, evil)
    _forge(live, build)


# ----------------------------------------------- comments and hostile XML

def test_a_comment_in_the_name_id_does_not_shorten_it(live):
    w = live
    b, rid = w.start()
    xml = w.idp.response(w.org, irt=rid, email="alice@example.com.evil.test",
                         attrs={}, nameid="alice@example.com.evil.test")
    forged = xml.replace("alice@example.com.evil.test", "alice@example.com<!---->.evil.test")
    assert "alice@example.com<!---->.evil.test" in forged
    r = w.acs(b, forged)
    assert refused(r)                                   # .evil.test is no verified domain
    assert w.sso_sessions() == 0
    assert w.user_orgs("alice@example.com") == {w.org: "owner"}


def test_a_comment_in_the_email_attribute_does_not_shorten_it(live):
    w = live
    b, rid = w.start()
    xml = w.idp.response(w.org, irt=rid, email="alice@example.com.evil.test", nameid="u-1")
    forged = xml.replace("alice@example.com.evil.test", "alice@example.com<!---->.evil.test")
    assert "<!---->" in forged
    assert refused(w.acs(b, forged))
    assert w.sso_sessions() == 0
    assert w.user_orgs("alice@example.com") == {w.org: "owner"}


def test_external_entities_are_refused_and_nothing_is_read(live):
    w = live
    b, rid = w.start()
    xml = w.idp.response(w.org, irt=rid, email="bob@example.com")
    evil = ('<?xml version="1.0"?><!DOCTYPE samlp:Response [<!ENTITY xxe SYSTEM '
            '"file:///etc/passwd">]>' + xml.replace("bob@example.com", "&xxe;"))
    r = w.acs(b, evil)
    assert refused(r) and "root:" not in r.text


def test_an_entity_bomb_is_refused_before_parsing(live, monkeypatch):
    w = live
    b, rid = w.start()
    bomb = ('<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY a "aaaaaaaaaa">'
            '<!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;"><!ENTITY c "&b;&b;&b;&b;&b;&b;&b;&b;">'
            ']><samlp:Response xmlns:samlp="urn:oasis:names:tc:SAML:2.0:protocol">&c;'
            "</samlp:Response>")

    def no_parser(*args, **kwargs):
        pytest.fail("entity declaration reached the XML parser")

    monkeypatch.setattr(etree, "XMLPullParser", no_parser)
    with pytest.raises(saml.SamlError, match="DTD or an entity"):
        saml.check_xml(bomb.encode())
    assert refused(w.acs(b, bomb))


def test_deeply_nested_and_huge_xml_is_refused(live):
    w = live
    b, rid = w.start()
    assert refused(w.acs(b, "<a>" * 5000 + "</a>" * 5000))
    b, rid = w.start()
    assert refused(w.acs(b, "<a>" + "b" * 400_000 + "</a>"))
    r = b.c.post(f"/sso/saml/{w.org}/acs", data={"SAMLResponse": "A" * 900_000})
    assert refused(r)
    assert w.sso_sessions() == 0


def test_garbage_is_refused_without_an_error_page(live):
    w = live
    for junk in ("", "!!!notbase64", b64("<not-saml/>"), b64("plain text")):
        r = w.owner.c.post(f"/sso/saml/{w.org}/acs", data={"SAMLResponse": junk})
        assert refused(r)


@pytest.mark.parametrize("data", [
    b"<a>" * 41 + b"</a>" * 41,                                  # deeper than the limit
    b"<a>" + b"<b/>" * (saml.MAX_ELEMENTS + 1) + b"</a>",        # too many elements
    b"<a>" + b"x" * saml.MAX_XML_BYTES + b"</a>",                # too large
    b'<!DOCTYPE a [<!ENTITY e "x">]><a>&e;</a>',
    b"<!doctype a><a/>",
    # UTF-7 hides the DTD from a search of the bytes
    b'<?xml version="1.0" encoding="UTF-7"?>+ADwAIQ-DOCTYPE a +AFs-+ADwAIQ-ENTITY e "x"+AD4AXQA+-+ADw-a+AD4AJg-e;+ADw-/a+AD4-',
    b'<?xml version="1.0" encoding="UTF-7"?><a/>',
    b'<?xml version="1.0" encoding="ISO-2022-JP"?><a/>',
    "<a>é</a>".encode("utf-16"),
    b"<a>\x00</a>",
    b"\xff\xfe<a/>",
    b"",
    b"<a>",
])
def test_the_xml_limits_refuse_these(data):
    with pytest.raises(saml.SamlError):
        saml.check_xml(data)


@pytest.mark.parametrize("data", [
    b"<a/>", b'<?xml version="1.0"?><a/>', b'<?xml version="1.0" encoding="utf-8"?><a/>',
    b'<?xml version="1.0" encoding="US-ASCII"?><a/>', "<a>é</a>".encode("utf-8"), b"\xef\xbb\xbf<a/>"])
def test_ordinary_xml_passes_the_limits(data):
    saml.check_xml(data)


def test_many_certificate_headings_are_refused_at_once():
    with pytest.raises(saml.SamlError, match="Enter one to"):
        saml.normalize_certs("-----BEGIN CERTIFICATE-----" * 1480)


def test_a_posted_response_goes_through_the_limits_first():
    with pytest.raises(saml.SamlError):
        saml.decode_response(b64(b"<a>" * 41 + b"</a>" * 41))
    with pytest.raises(saml.SamlError):
        saml.decode_response("A" * (saml.MAX_RESPONSE_B64 + 1))
    assert saml.decode_response(b64(b"<a/>")) == b"<a/>"


def test_the_xml_limits_let_a_normal_document_through():
    saml.check_xml(b"<a>" * 30 + b"</a>" * 30)
    saml.check_xml("<a>é</a>".encode("utf-8"))


# --------------------------------------------------------- certificate change

def _swap(live, days):
    w = live
    new = Idp(entity=w.idp.entity, sso=w.idp.sso)
    w.save(idp=new, overlap_days=str(days))
    return w, new


def test_a_certificate_change_keeps_the_old_one_for_the_overlap(live):
    old = live.idp
    w, new = _swap(live, 7)
    with w.app.state.sessions() as db:
        c = db.get(saml.SamlConnection, w.org)
        assert c.enabled and c.last_test_ok          # a certificate change keeps sign-on running
        assert len(saml.active_certs(c)) == 2
    assert w.login(idp=old)[1].status_code == 303     # still signed with the old key
    assert w.login(idp=new)[1].status_code == 303     # and the new one
    assert refused(w.login(idp=Idp(entity=w.idp.entity))[1])


def test_the_old_certificate_stops_working_when_the_overlap_ends(live):
    old = live.idp
    w, new = _swap(live, 7)
    with w.app.state.sessions() as db:
        db.get(saml.SamlConnection, w.org).old_until = m.utcnow() - dt.timedelta(minutes=1)
        db.commit()
    assert refused(w.login(idp=old)[1])
    assert w.login(idp=new)[1].status_code == 303


@pytest.mark.parametrize("how", ["again", "button"])
def test_an_overlap_can_be_ended_before_its_date(live, how):
    w, old = live, live.idp
    new = Idp(entity=old.entity, sso=old.sso)
    w.save(idp=new, overlap_days="7")
    assert w.login(idp=old)[1].status_code == 303
    w.save(idp=new, certificate="", default_role="viewer")     # another setting: no change
    assert w.login(idp=old)[1].status_code == 303 and w.sso_sessions() == 2
    if how == "again":
        w.save(idp=new)
    else:
        assert "Stop accepting it now" in w.owner.c.get(w.page).text
        w.owner.post(w.page + "/state", {"action": "end_old_certificate"}, form_page=w.page)
    assert w.sso_sessions() == 0 and refused(w.login(idp=old)[1])
    assert w.login(idp=new)[1].status_code == 303
    assert "Stop accepting it now" not in w.owner.c.get(w.page).text


def test_no_overlap_means_the_old_certificate_ends_at_once(live):
    old = live.idp
    w, new = _swap(live, 0)
    assert refused(w.login(idp=old)[1])
    assert w.login(idp=new)[1].status_code == 303


def test_metadata_with_two_certificates_accepts_either(live):
    w = live
    second = Idp(entity=w.idp.entity, sso=w.idp.sso)
    r = w.owner.post(w.page, {"metadata": w.idp.metadata(w.idp.cert, second.cert),
                              "default_role": "member", "jit": "1"}, form_page=w.page)
    assert r.status_code == 303
    assert w.login(idp=second)[1].status_code == 303
    assert w.login(idp=w.idp)[1].status_code == 303


# ------------------------------------------------------- one org, one provider

def test_another_workspaces_provider_cannot_sign_in_this_workspace(tmp_path):
    w = World(make_app(tmp_path))
    w.turn_on()
    other_owner = Browser(w.app)
    other_owner.post("/signup", {"email": "olga@other.test", "password": PW,
                                 "org_name": "Other"}, form_page="/signup")
    with w.app.state.sessions() as db:
        org_b = db.scalar(select(m.Org.id).where(m.Org.name == "Other"))
        db.add(m.SsoDomain(org_id=org_b, domain="other.test", token="t", verified_at=m.utcnow(),
                           verified_domain="other.test"))
        db.commit()
    idp_b = Idp(entity="https://idp-b.example.test/meta", sso="https://idp-b.example.test/sso")
    page_b = f"/orgs/{org_b}/security/saml"
    other_owner.post(page_b, {"entity_id": idp_b.entity, "sso_url": idp_b.sso,
                              "certificate": idp_b.cert, "default_role": "member"},
                     form_page=page_b)
    # the other provider answers at this workspace's address, for an address on its domain
    b, rid = w.start()
    assert refused(w.acs(b, idp_b.response(w.org, irt=rid, email="alice@example.com")))
    # and again naming this workspace's provider as issuer: still the wrong key
    b, rid = w.start()
    assert refused(w.acs(b, idp_b.response(w.org, irt=rid, email="bob@example.com",
                                           issuer=w.idp.entity)))
    # this workspace's provider, at the other workspace's address
    r = other_owner.post(page_b + "/test", form_page=page_b)
    rid_b = request_id_of(r.headers["location"])
    xml = w.idp.response(org_b, irt=rid_b, email="olga@other.test")
    r = other_owner.c.post(f"/sso/saml/{org_b}/acs", data={"SAMLResponse": b64(xml)})
    assert "test-failed" in r.headers["location"]
    assert w.sso_sessions() == 0
    assert w.user_orgs("bob@example.com") is None
