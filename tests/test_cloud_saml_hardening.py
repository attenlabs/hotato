"""SAML sign-on after a hostile review: another spelling of a person's address, the
certificate change, how long a session lasts, what an anonymous caller can write,
what the audit log says, and one sign-on method per workspace. Same harness as
test_cloud_saml.py; no network."""

from __future__ import annotations

import datetime as dt
import re

import pytest

for _mod in ("fastapi", "sqlalchemy", "jinja2", "argon2", "cryptography", "httpx", "multipart",
             "onelogin.saml2", "xmlsec", "lxml"):
    pytest.importorskip(_mod)

from sqlalchemy import func, select  # noqa: E402

from hotato.cloud import db as m  # noqa: E402
from hotato.cloud import saml  # noqa: E402
from tests.saml_idp import C, Idp, U, stamp  # noqa: E402
from tests.test_cloud_saml import Browser, World, make_app, refused  # noqa: E402

ODD = ["ｃarol@example.com",            # a full-width c
       "Karl@example.com",             # the Kelvin sign: lower() makes it a plain k
       "carol​@example.com",           # a zero-width space
       "ca­rol@example.com"]           # a soft hyphen


@pytest.fixture()
def w(tmp_path):
    w = World(make_app(tmp_path))
    w.turn_on()
    return w


def signed_in(b):
    return b.c.get("/account").status_code == 200


def state(w, action):
    return w.owner.post(w.page + "/state", {"action": action}, form_page=w.page)


def count(w, model):
    with w.app.state.sessions() as db:
        return db.scalar(select(func.count()).select_from(model))


def deactivated(w, email):
    """The person has an account; the directory then turned it off (the rows SCIM leaves)."""
    assert w.login(email)[1].status_code == 303
    with w.app.state.sessions() as db:
        u = db.scalar(select(m.User).where(m.User.email == email))
        db.query(m.Membership).filter(m.Membership.user_id == u.id).delete()
        db.add(m.ScimUser(org_id=w.org, user_id=u.id, user_name=email, active=False))
        db.commit()


# ------------------------------------------------ 1. another spelling of a person

@pytest.mark.parametrize("email", ODD, ids=["full-width", "kelvin", "zero-width", "soft-hyphen"])
def test_an_unusual_spelling_of_a_deactivated_person_is_refused(w, email):
    for plain in ("carol@example.com", "karl@example.com"):
        deactivated(w, plain)
    users = count(w, m.User)
    b, r = w.login(email, nameid="a-new-name-id")
    assert r.status_code == 403 and not signed_in(b)
    assert "before the @" in r.text and "unusual" in r.text
    assert count(w, m.User) == users


def test_an_unusual_spelling_never_opens_another_persons_account(w):
    """karl's own account is active; the Kelvin-sign address is not him."""
    assert w.login("karl@example.com")[1].status_code == 303
    b, r = w.login("Karl@example.com", nameid="someone-else")
    assert r.status_code == 403 and not signed_in(b)


def test_plain_case_is_still_the_same_person(w):
    assert w.login("carol@example.com")[1].status_code == 303
    b, r = w.login("CAROL@Example.com")
    assert r.status_code == 303 and signed_in(b)
    assert w.user_orgs("carol@example.com") == {w.org: "member"}


# ------------------------------------------------------- 2. replacing the certificate

def test_a_replaced_certificate_stops_at_once_by_default(w):
    old, new = w.idp, Idp(entity=w.idp.entity, sso=w.idp.sso)
    b, _r = w.login()
    assert signed_in(b)
    r = w.save(idp=new)                             # no number of days sent
    assert r.headers["location"].endswith("notice=cert")
    assert refused(w.login("eve@example.com", idp=old)[1])
    assert w.login("dan@example.com", idp=new)[1].status_code == 303
    assert not signed_in(b)                         # opened under the old certificate
    html = w.owner.c.get(w.page).text
    assert 'name="overlap_days" type="number" min="0" max="30" value="0"' in html
    assert "planned change" in html


def test_a_planned_change_keeps_the_old_certificate_and_the_sessions(w):
    old, new = w.idp, Idp(entity=w.idp.entity, sso=w.idp.sso)
    b, _r = w.login()
    r = w.save(idp=new, overlap_days="3")
    assert r.headers["location"].endswith("notice=cert-kept")
    assert signed_in(b)
    assert w.login("dan@example.com", idp=old)[1].status_code == 303


def test_adding_a_second_certificate_signs_nobody_out(w):
    second = Idp(entity=w.idp.entity, sso=w.idp.sso)
    b, _r = w.login()
    w.save(certificate=w.idp.cert + "\n" + second.cert)
    assert signed_in(b)
    w.save(certificate=second.cert)                 # and dropping the first one does
    assert not signed_in(b)


# ------------------------------------------------------------- 3. how long it lasts

@pytest.mark.parametrize("how", ["disable", "delete", "another provider"])
def test_turning_saml_off_ends_the_sessions_it_opened(w, how):
    b, _r = w.login()
    assert signed_in(b) and signed_in(w.owner)
    if how == "disable":
        state(w, "disable")
        state(w, "enable")                          # turning it on again brings none back
    elif how == "delete":
        w.owner.post(w.page + "/delete", {}, form_page=w.page)
    else:
        w.save(idp=Idp(entity="https://other.example.test/meta"))
    assert w.sso_sessions() == 0
    assert not signed_in(b)
    assert signed_in(w.owner)                       # a password session is not SAML's


def test_a_session_made_while_saml_was_being_turned_off_is_not_kept(w):
    b, _r = w.login()
    with w.app.state.sessions() as db:              # off, with the session row still there
        db.get(saml.SamlConnection, w.org).enabled = False
        db.commit()
    assert not signed_in(b)


def _session(w):
    with w.app.state.sessions() as db:
        s = db.scalar(select(m.Session).where(m.Session.method == "saml"))
        return s.expires_at - s.created_at


def _cookie_age(r):
    import re
    return max(int(n) for n in re.findall(r"[Mm]ax-[Aa]ge=(\d+)", ";".join(
        v for k, v in r.headers.multi_items() if k == "set-cookie" and "hotato_saml" not in v)))


def test_a_saml_session_lasts_a_day(w):
    b, r = w.login()
    assert _session(w) == dt.timedelta(hours=24)
    assert _cookie_age(r) == 24 * 3600
    with w.app.state.sessions() as db:              # one that was given longer ends too
        s = db.scalar(select(m.Session).where(m.Session.method == "saml"))
        s.created_at = s.created_at - dt.timedelta(hours=24, minutes=1)
        s.expires_at = m.utcnow() + dt.timedelta(days=29)
        db.commit()
    assert not signed_in(b)


def _login_until(w, offset_s):
    """Sign in with the provider's SessionNotOnOrAfter ``offset_s`` from now."""
    b, rid = w.start()
    plain = w.idp.assertion(w.org, irt=rid, sign=False)
    from onelogin.saml2.constants import OneLogin_Saml2_Constants as C
    from onelogin.saml2.utils import OneLogin_Saml2_Utils as U
    plain = plain.replace('SessionIndex="_s1"',
                          f'SessionIndex="_s1" SessionNotOnOrAfter="{stamp(offset_s)}"')
    signed = U.add_sign(plain, w.idp.key, w.idp.cert, False, C.RSA_SHA256, C.SHA256).decode()
    return b, w.acs(b, w.idp.response(w.org, irt=rid, assertion=signed))


def test_the_providers_session_end_is_kept_when_it_is_sooner(w):
    b, r = _login_until(w, 1800)
    assert r.status_code == 303 and signed_in(b)
    assert dt.timedelta(minutes=29) < _session(w) <= dt.timedelta(minutes=30)


def test_the_providers_session_end_never_makes_it_longer(w):
    assert _login_until(w, 30 * 86400)[1].status_code == 303
    assert _session(w) == dt.timedelta(hours=24)


def test_a_session_the_provider_already_ended_is_refused(w):
    b, r = _login_until(w, -120)
    assert refused(r) and not signed_in(b)


def test_the_workspaces_shorter_policy_wins(w):
    with w.app.state.sessions() as db:
        db.add(m.OrgAuthPolicy(org_id=w.org, max_session_hours=8))
        db.commit()
    with w.app.state.sessions() as db:              # bob is a member already, so it applies
        u = m.User(email="bob@example.com", pw_hash="!sso")
        db.add(u)
        db.flush()
        db.add(m.Membership(org_id=w.org, user_id=u.id, role="member"))
        db.commit()
    w.login()
    assert _session(w) == dt.timedelta(hours=8)


def test_the_page_says_how_long_a_session_lasts(w):
    html = w.owner.c.get(w.page).text
    assert "24 hours" in html and "signs out everyone" in html


# ------------------------------------------------- 4. what an anonymous caller can write

def test_one_person_cannot_lock_an_office_out(w):
    """Everybody behind one address shares it: what one of them does there must not
    keep the others from starting, or from finishing, a sign-on."""
    for _ in range(40):
        assert Browser(w.app).c.get(f"/sso/saml/{w.org}/start").status_code == 303
        w.acs(Browser(w.app), "<a/>")
    r = Browser(w.app).post("/sso", {"email": "bob@example.com"}, form_page="/sso")
    assert r.status_code == 303 and r.headers["location"].startswith(w.idp.sso)
    assert w.login("bob@example.com")[1].status_code == 303


def test_a_good_response_from_the_provider_gets_in_past_the_limit(w):
    w.save(idp_initiated="1")
    for _ in range(40):
        last = w.acs(Browser(w.app), "<a/>")
    assert last.status_code == 429 and "15 minutes" in last.text
    b = Browser(w.app)
    r = w.acs(b, w.idp.response(w.org, irt=None, email="bob@example.com"))
    assert r.status_code == 303 and signed_in(b)


def test_the_sign_ons_in_flight_are_bounded_and_the_oldest_goes_first(w, monkeypatch):
    monkeypatch.setattr(saml, "MAX_PENDING", 5)
    b, rid = w.start()
    for _ in range(4):
        w.start()
    assert count(w, saml.SamlRequest) == 5
    late, late_rid = w.start()
    assert count(w, saml.SamlRequest) == 5
    assert refused(w.acs(b, w.idp.response(w.org, irt=rid, email="bob@example.com")))
    assert w.acs(late, w.idp.response(w.org, irt=late_rid,
                                      email="bob@example.com")).status_code == 303


def test_a_flood_from_one_address_pushes_out_only_its_own(w, monkeypatch):
    monkeypatch.setattr(saml, "MAX_PENDING_ADDRESS", 3)
    here = ["198.51.100.7"]
    monkeypatch.setattr(saml, "client_ip", lambda request: here[0])
    b, rid = w.start()
    here[0] = "203.0.113.9"
    for _ in range(12):
        w.start()
    assert count(w, saml.SamlRequest) == 4
    assert w.acs(b, w.idp.response(w.org, irt=rid, email="bob@example.com")).status_code == 303


def test_one_ipv6_network_is_one_address(w, monkeypatch):
    monkeypatch.setattr(saml, "MAX_PENDING_ADDRESS", 3)
    here = [""]
    monkeypatch.setattr(saml, "client_ip", lambda request: here[0])
    for i in range(8):
        here[0] = f"2001:db8:1:2::{i:x}"
        w.start()
    assert count(w, saml.SamlRequest) == 3
    here[0] = "2001:db8:1:3::1"
    w.start()
    assert count(w, saml.SamlRequest) == 4


# ------------------------------------- what the signed assertion has to say itself

def _resigned(w, change, *, irt, outer=True):
    """A response whose assertion was changed before the provider signed it."""
    raw = w.idp.assertion(w.org, irt=irt, sign=False)
    new = change(raw)
    assert new != raw
    signed = U.add_sign(new, w.idp.key, w.idp.cert, False, C.RSA_SHA256, C.SHA256).decode()
    return w.idp.response(w.org, irt=irt if outer else None, assertion=signed)


@pytest.mark.parametrize("what,message", [
    (r"<saml:AudienceRestriction>.*?</saml:AudienceRestriction>", "audience"),
    (r'Recipient="[^"]*"', "response address"),
    (r' InResponseTo="[^"]*"', "belong to this sign-on"),
])
def test_an_assertion_that_leaves_out_who_it_is_for_is_refused(w, what, message):
    b, rid = w.start()
    r = w.acs(b, _resigned(w, lambda x: re.sub(what, "", x), irt=rid))
    assert refused(r) and message in r.text and not signed_in(b)


_CONFIRM = r"(<saml:SubjectConfirmation .*?</saml:SubjectConfirmation>)"
_BARE = ('<saml:SubjectConfirmation Method="urn:oasis:names:tc:SAML:2.0:cm:bearer">'
         '<saml:SubjectConfirmationData NotOnOrAfter="%s"/></saml:SubjectConfirmation>')


@pytest.mark.parametrize("change", [
    lambda c: re.sub(r'NotOnOrAfter="[^"]*"', 'NotOnOrAfter="%s"' % stamp(-4000), c),
    lambda c: c.replace("cm:bearer", "cm:sender-vouches"),
    lambda c: c + re.sub(r'InResponseTo="[^"]*"', 'InResponseTo="_other"', c),
], ids=["expired", "other-method", "another-sign-on-too"])
def test_a_second_confirmation_does_not_stand_in_for_the_right_one(w, change):
    b, rid = w.start()
    xml = _resigned(w, lambda x: re.sub(
        _CONFIRM, lambda m: _BARE % stamp(300) + change(m[1]), x), irt=rid)
    assert refused(w.acs(b, xml)) and not signed_in(b)


@pytest.mark.parametrize("names_us", [True, False])
def test_every_audience_restriction_has_to_name_us(w, names_us):
    b, rid = w.start()

    def more(xml):
        ours = re.search(r"<saml:Audience>.*?</saml:Audience>", xml)[0] if names_us else ""
        return xml.replace("</saml:Conditions>", (
            "<saml:AudienceRestriction><saml:Audience>https://other.example.test"
            "</saml:Audience>" + ours + "</saml:AudienceRestriction></saml:Conditions>"))
    w.acs(b, _resigned(w, more, irt=rid))
    assert signed_in(b) is names_us


def test_an_answer_to_another_sign_on_cannot_pass_as_started_at_the_provider(w):
    """The InResponseTo of the response is unsigned and can be taken away; the
    signed one inside still says whose sign-on it answers."""
    w.save(idp_initiated="1")
    _, rid = w.start()
    b = Browser(w.app)
    xml = w.idp.response(w.org, irt=None, assertion=w.idp.assertion(w.org, irt=rid))
    assert refused(w.acs(b, xml)) and not signed_in(b)


def test_anonymous_responses_are_limited_per_address(w):
    before, c = count(w, m.AuditEvent), Browser(w.app)
    codes = [w.acs(c, "<a/>").status_code for _ in range(40)]
    assert codes[:20] == [400] * 20 and set(codes[20:]) == {429}
    assert count(w, m.AuditEvent) - before == 20


def test_people_who_get_in_do_not_use_up_the_limit(w):
    """An office behind one address: more people than the limit, one after another."""
    for i in range(25):
        assert w.login(f"p{i}@example.com")[1].status_code == 303, i


def test_the_limit_leaves_the_owners_password_alone(w):
    for _ in range(40):
        w.acs(Browser(w.app), "<a/>")
    from tests.test_cloud_saml import PW
    b = Browser(w.app)
    b.post("/login", {"email": "alice@example.com", "password": PW}, form_page="/login")
    assert signed_in(b)


def test_a_new_start_deletes_the_expired_ones(w):
    for _ in range(3):
        w.start()
    with w.app.state.sessions() as db:
        db.query(saml.SamlRequest).update({"expires_at": m.utcnow() - dt.timedelta(minutes=1)})
        db.commit()
    w.start()
    assert count(w, saml.SamlRequest) == 1


# ------------------------------------------------------------------ 5. the audit log

def _audited(w):
    with w.app.state.sessions() as db:
        return [(e.action, e.target) for e in db.scalars(select(m.AuditEvent).where(
            m.AuditEvent.org_id == w.org, m.AuditEvent.action.startswith("saml."))
            .order_by(m.AuditEvent.seq))]


def test_the_audit_log_says_which_change_it_was(w):
    w.login()
    start = len(_audited(w))
    state(w, "enforce")
    state(w, "unenforce")
    w.save(idp=Idp(entity=w.idp.entity, sso=w.idp.sso), overlap_days="3")
    w.save(idp=Idp(entity=w.idp.entity, sso=w.idp.sso))
    state(w, "disable")
    state(w, "enable")
    w.owner.post(w.page + "/delete", {}, form_page=w.page)
    rows = _audited(w)[start:]
    assert [a for a, _t in rows] == [
        "saml.required", "saml.made_optional", "saml.certificate_replaced",
        "saml.certificate_replaced", "saml.turned_off", "saml.turned_on", "saml.deleted"]
    assert all(t["org_id"] == w.org for _a, t in rows)
    assert rows[2][1]["old_kept_until"] and rows[2][1]["sessions_ended"] == 0
    assert rows[3][1]["old_kept_until"] is None and rows[3][1]["sessions_ended"] == 1


def test_moving_to_another_provider_is_named(w):
    w.save(idp=Idp(entity="https://other.example.test/meta"))
    action, target = _audited(w)[-1]
    assert action == "saml.provider_changed"
    assert target["turned_off"] is True and target["certificate_replaced"] is True


def test_a_refused_change_is_not_logged_as_done(w):
    with w.app.state.sessions() as db:
        db.query(m.SsoDomain).delete()
        db.commit()
    n = len(_audited(w))
    assert state(w, "enforce").status_code == 400
    assert len(_audited(w)) == n


# ------------------------------------------------------- one method, in the database

def _oidc_row(w, **kw):
    return m.SsoConnection(org_id=w.org, issuer="https://i.example.test", client_id="c", **kw)


def test_the_database_layer_refuses_both_methods_on(w):
    with w.app.state.sessions() as db:              # a new row, on
        db.add(_oidc_row(w, enabled=True))
        with pytest.raises(saml.BothMethodsOn):
            db.commit()
        db.rollback()
        db.add(_oidc_row(w, enabled=False))         # off is fine
        db.commit()
        db.get(m.SsoConnection, w.org).enabled = True      # then turned on
        with pytest.raises(saml.BothMethodsOn):
            db.commit()
        db.rollback()
        db.get(saml.SamlConnection, w.org).enabled = False
        db.commit()
        db.get(m.SsoConnection, w.org).enabled = True      # alone, it may
        db.commit()
        db.get(saml.SamlConnection, w.org).enabled = True  # and SAML may not join it
        with pytest.raises(saml.BothMethodsOn):
            db.commit()


@pytest.mark.parametrize("first", ["saml", "oidc"])
def test_a_page_that_missed_the_other_method_says_so(w, monkeypatch, first):
    """Two owners at once: the form's own check saw nothing, the database layer does."""
    with w.app.state.sessions() as db:
        db.get(saml.SamlConnection, w.org).enabled = first == "saml"
        db.commit()
        db.add(_oidc_row(w, enabled=first == "oidc", last_test_ok=True))
        db.commit()
    monkeypatch.setattr(saml, "other_method_on", lambda *_a: False)
    if first == "oidc":
        r = state(w, "enable")
        assert r.status_code == 400 and "OpenID Connect sign-on is on" in r.text
        return
    from hotato.cloud import oidc
    if not oidc.available():
        pytest.skip("needs the sso extra")
    monkeypatch.setattr(saml, "active_here", lambda *_a: False)
    page = f"/orgs/{w.org}/security"
    r = w.owner.post(page + "/sso/state", {"action": "enable"}, form_page=page)
    assert r.status_code == 400 and "SAML sign-on is on" in r.text
