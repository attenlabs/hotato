"""hotato cloud: a workspace whose email domain is gone has no say over the accounts
on that domain any more, neither by single sign-on nor through the directory. No network."""

from __future__ import annotations

import pytest

for _mod in ("fastapi", "sqlalchemy", "jinja2", "argon2", "cryptography", "httpx", "multipart"):
    pytest.importorskip(_mod)

from sqlalchemy import select  # noqa: E402

from hotato.cloud import db as m  # noqa: E402
from tests.test_cloud_account_takeover import opens, password_login, provision  # noqa: E402
from tests.test_cloud_app import Browser  # noqa: E402
from tests.test_cloud_enterprise import idp, sec, setup_sso, sso_login  # noqa: E402,F401
from tests.test_cloud_sso_required import SCIM_PATCH, alice, app, scim, signed_in  # noqa: E402,F401

BOB, SECOND = "bob@acme.test", "acme-two.test"


def verify(app, owner, domain):  # noqa: F811
    assert sec(owner, "/domains", {"domain": domain}).status_code == 303
    did = domain_id(app, owner, domain)
    with app.state.sessions() as db:
        token = db.get(m.SsoDomain, did).token
    app.state.txt_records[f"_hotato-challenge.{domain}"] = [f"hotato-domain-verification={token}"]
    assert sec(owner, f"/domains/{did}/verify").status_code == 303


def domain_id(app, owner, domain):  # noqa: F811
    with app.state.sessions() as db:
        return db.scalar(select(m.SsoDomain.id).where(m.SsoDomain.org_id == owner.org,
                                                      m.SsoDomain.domain == domain))


def remove(app, owner, domain):  # noqa: F811
    assert sec(owner, f"/domains/{domain_id(app, owner, domain)}/delete").status_code == 303


@pytest.fixture()
def beta(app, alice, idp):  # noqa: F811
    """Another workspace, which Bob owns too, and which gets his domain later."""
    setup_sso(app, alice, idp)
    verify(app, alice, SECOND)
    b = Browser(app)
    b.pid = b.signup("zoe@beta.test", "Beta")
    with app.state.sessions() as db:
        b.org = db.get(m.Project, b.pid).org_id
    return b


def bob_owns(app, beta):  # noqa: F811
    with app.state.sessions() as db:
        uid = db.scalar(select(m.User.id).where(m.User.email == BOB))
        db.add(m.Membership(org_id=beta.org, user_id=uid, role="owner"))
        db.commit()
    return uid


def test_an_old_link_opens_nothing_after_the_domain_moved(app, alice, idp, beta):  # noqa: F811
    bob, r = sso_login(app, idp, BOB)
    assert r.status_code == 303
    uid = bob_owns(app, beta)
    assert opens(bob, beta.pid)
    remove(app, alice, "acme.test")
    verify(app, beta, "acme.test")
    other, r = sso_login(app, idp, "x@" + SECOND, sub=BOB + "-sub")
    assert not opens(other, beta.pid)
    assert r.status_code == 303 and opens(other, alice.pid)      # an account of its own
    with app.state.sessions() as db:
        assert db.get(m.User, uid).email == BOB
        assert db.scalar(select(m.SsoIdentity.user_id)) != uid


def test_an_old_link_is_not_followed_even_if_it_is_still_there(app, alice, idp, beta):  # noqa: F811
    assert sso_login(app, idp, BOB)[1].status_code == 303
    bob_owns(app, beta)
    with app.state.sessions() as db:         # a domain that went before links were cleared
        db.delete(db.get(m.SsoDomain, domain_id(app, alice, "acme.test")))
        db.commit()
    other, r = sso_login(app, idp, "x@" + SECOND, sub=BOB + "-sub")
    assert r.status_code == 303 and not opens(other, beta.pid)
    assert opens(sso_login(app, idp, "x@" + SECOND, sub=BOB + "-sub")[0], alice.pid)


def test_the_sessions_of_a_removed_domain_end_and_no_others(app, alice, idp, beta):  # noqa: F811
    bob = sso_login(app, idp, BOB)[0]
    eve = sso_login(app, idp, "eve@" + SECOND)[0]
    bob_owns(app, beta)
    remove(app, alice, "acme.test")
    assert not signed_in(bob) and not opens(bob, beta.pid)
    assert signed_in(eve) and opens(eve, alice.pid)
    assert signed_in(alice)                                      # by password


@pytest.mark.parametrize("body", [
    {"op": "replace", "value": {"userName": "x@" + SECOND}},
    {"op": "replace", "path": "userName", "value": "x@" + SECOND}])
def test_the_directory_cannot_rename_an_account_on_a_domain_that_is_gone(app, alice, idp, beta, body):  # noqa: F811
    h = scim(app, alice)
    sid = provision(alice, h, BOB).json()["id"]
    uid = bob_owns(app, beta)
    remove(app, alice, "acme.test")
    r = alice.c.patch(f"/scim/v2/Users/{sid}", headers=h,
                      json={"schemas": [SCIM_PATCH], "Operations": [body]})
    assert r.status_code == 400
    r = alice.c.put(f"/scim/v2/Users/{sid}", headers=h, json={"userName": "x@" + SECOND})
    assert r.status_code == 400
    with app.state.sessions() as db:
        assert db.get(m.User, uid).email == BOB


def test_a_new_address_on_another_domain_of_the_workspace_keeps_the_account(app, alice, idp, beta):  # noqa: F811
    assert sso_login(app, idp, BOB)[1].status_code == 303
    uid = bob_owns(app, beta)
    again, r = sso_login(app, idp, "bob@" + SECOND, sub=BOB + "-sub")
    assert r.status_code == 303 and opens(again, beta.pid)
    h = scim(app, alice)
    sid = provision(alice, h, BOB).json()["id"]
    assert alice.c.put(f"/scim/v2/Users/{sid}", headers=h,
                       json={"userName": "bob@" + SECOND}).status_code == 200
    with app.state.sessions() as db:
        assert db.get(m.User, uid).email == "bob@" + SECOND


def patch(owner, h, sid, **value):
    return owner.c.patch(f"/scim/v2/Users/{sid}", headers=h, json={
        "schemas": [SCIM_PATCH], "Operations": [{"op": "replace", "value": value}]})


def member(app, org, uid):  # noqa: F811
    with app.state.sessions() as db:
        return db.scalar(select(m.Membership).where(m.Membership.org_id == org,
                                                    m.Membership.user_id == uid)) is not None


def moved(app, alice, beta, idp, active=True):  # noqa: F811
    """Bob, named by Alice's directory, with the domain at Beta now: (its headers, his id there,
    his account, his browser, signed in through Beta)."""
    h = scim(app, alice)
    sid = provision(alice, h, BOB, active=active).json()["id"]
    uid = bob_owns(app, beta)
    remove(app, alice, "acme.test")
    verify(app, beta, "acme.test")
    with app.state.sessions() as db:
        db.get(m.User, uid).pw_hash = db.scalar(select(m.User.pw_hash).where(
            m.User.email == "zoe@beta.test"))
        db.get(m.User, uid).mailbox_proved_at = None
        db.commit()
    return h, sid, uid, password_login(app, BOB)


@pytest.mark.parametrize("how", ["patch", "put", "delete"])
def test_the_old_directory_takes_a_person_out_of_its_own_workspace_only(app, alice, idp, beta, how):  # noqa: F811
    h, sid, uid, bob = moved(app, alice, beta, idp)
    assert opens(bob, beta.pid) and opens(bob, alice.pid)
    url = f"/scim/v2/Users/{sid}"
    r = (patch(alice, h, sid, active=False) if how == "patch" else
         alice.c.put(url, headers=h, json={"userName": BOB, "active": False}) if how == "put" else
         alice.c.delete(url, headers=h))
    assert r.status_code in (200, 204)
    assert not member(app, alice.org, uid) and not opens(bob, alice.pid)
    assert opens(bob, beta.pid) and opens(password_login(app, BOB), beta.pid)


def test_the_old_directory_cannot_activate_the_account_again(app, alice, idp, beta):  # noqa: F811
    h, sid, uid, bob = moved(app, alice, beta, idp, active=False)
    assert patch(alice, h, sid, active=True).status_code == 400
    assert alice.c.put(f"/scim/v2/Users/{sid}", headers=h,
                       json={"userName": BOB, "active": True}).status_code == 400
    assert not member(app, alice.org, uid)
    assert opens(bob, beta.pid) and opens(password_login(app, BOB), beta.pid)


def test_the_domain_comes_back_but_the_account_has_moved_on(app, alice, idp, beta):  # noqa: F811
    h, sid, uid, bob = moved(app, alice, beta, idp, active=False)
    with app.state.sessions() as db:
        db.get(m.User, uid).email = "bob@beta.test"
        db.commit()
    remove(app, beta, "acme.test")
    verify(app, alice, "acme.test")
    assert patch(alice, h, sid, active=True).status_code == 400
    assert "bob@beta.test" not in alice.c.get(f"/scim/v2/Users/{sid}", headers=h).text
    assert not member(app, alice.org, uid) and opens(bob, beta.pid)


def test_a_session_by_saml_ends_with_the_domain(app, alice, idp, beta):  # noqa: F811
    bob = sso_login(app, idp, BOB)[0]
    with app.state.sessions() as db:
        uid = db.scalar(select(m.User.id).where(m.User.email == BOB))
        for s in db.scalars(select(m.Session).where(m.Session.user_id == uid)):
            s.method = "saml"
        db.commit()
    remove(app, alice, "acme.test")
    assert not signed_in(bob)
    with app.state.sessions() as db:
        assert db.scalar(select(m.Session).where(m.Session.user_id == uid)) is None
