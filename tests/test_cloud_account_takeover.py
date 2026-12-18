"""hotato cloud: an account somebody opened on another person's address gives them
nothing once that address joins a workspace by single sign-on or through the
directory, and the API tokens of a person who leaves stop working. No network."""

from __future__ import annotations

import pytest

for _mod in ("fastapi", "sqlalchemy", "jinja2", "argon2", "cryptography", "httpx", "multipart"):
    pytest.importorskip(_mod)

from sqlalchemy import select  # noqa: E402

from hotato.cloud import db as m  # noqa: E402
from tests.test_cloud_app import PW, Browser, auth, make_token  # noqa: E402
from tests.test_cloud_enterprise import (  # noqa: E402
    idp,  # noqa: F401 - a fixture
    join,
    setup_sso,
    sso_login,
)
from tests.test_cloud_identity import enable_mfa  # noqa: E402
from tests.test_cloud_sso_required import (  # noqa: E402
    SCIM_PATCH,
    alice,  # noqa: F401 - a fixture
    app,  # noqa: F401 - a fixture
    scim,
    signed_in,
)

BOB = "bob@acme.test"


def opens(b, pid):
    return b.c.get(f"/p/{pid}/").status_code == 200


def password_login(the_app, email):
    b = Browser(the_app)
    b.post("/login", {"email": email, "password": PW})
    return b


def provision(owner, h, email, **body):
    return owner.c.post("/scim/v2/Users", headers=h, json={
        "schemas": ["urn:ietf:params:scim:schemas:core:2.0:User"], "userName": email, **body})


def test_an_outsiders_account_is_worth_nothing_after_the_first_single_sign_on(app, alice, idp):  # noqa: F811
    setup_sso(app, alice, idp)
    outsider = Browser(app)
    outsider.signup(BOB, "Evil")
    enable_mfa(app, outsider, BOB)
    assert not opens(outsider, alice.pid)
    bob, r = sso_login(app, idp, BOB)
    assert r.status_code == 303 and opens(bob, alice.pid)
    assert not signed_in(outsider) and not opens(outsider, alice.pid)
    assert not signed_in(password_login(app, BOB))
    with app.state.sessions() as db:
        u = db.scalar(select(m.User).where(m.User.email == BOB))
        assert db.get(m.UserMfa, u.id) is None
    assert opens(sso_login(app, idp, BOB)[0], alice.pid)      # and the next time
    assert opens(bob, alice.pid)                              # without ending the first


@pytest.mark.parametrize("active", [True, False])
def test_an_outsiders_account_is_worth_nothing_once_the_directory_names_it(app, alice, idp, active):  # noqa: F811
    setup_sso(app, alice, idp)
    outsider, h = Browser(app), scim(app, alice)
    outsider.signup(BOB, "Evil")
    r = provision(alice, h, BOB, active=active)
    assert r.status_code == 201
    if not active:
        assert alice.c.patch(f"/scim/v2/Users/{r.json()['id']}", headers=h, json={
            "schemas": [SCIM_PATCH],
            "Operations": [{"op": "replace", "value": {"active": True}}]}).status_code == 200
    assert not opens(outsider, alice.pid) and not signed_in(outsider)
    assert not signed_in(password_login(app, BOB))
    assert opens(sso_login(app, idp, BOB)[0], alice.pid)


def test_a_member_keeps_the_password_at_the_first_single_sign_on(app, alice, idp):  # noqa: F811
    setup_sso(app, alice, idp)
    join(app, alice, BOB)
    assert sso_login(app, idp, BOB)[1].status_code == 303
    assert opens(password_login(app, BOB), alice.pid)
    assert sso_login(app, idp, "alice@acme.test", sub="alice-sub")[1].status_code == 303
    assert opens(password_login(app, "alice@acme.test"), alice.pid)


def test_a_member_the_directory_takes_over_keeps_the_password(app, alice, idp):  # noqa: F811
    setup_sso(app, alice, idp)
    join(app, alice, BOB)
    assert provision(alice, scim(app, alice), BOB).status_code == 201
    assert opens(password_login(app, BOB), alice.pid)


def _works(b, pid, tok):
    return b.c.get(f"/api/v1/projects/{pid}/testset", headers=auth(tok)).status_code


@pytest.mark.parametrize("how", ["scim off", "scim delete", "removed", "account deleted"])
def test_the_api_tokens_of_a_person_who_leaves_stop(app, alice, idp, how):  # noqa: F811
    setup_sso(app, alice, idp)
    bob = join(app, alice, BOB, role="owner")
    his, hers = make_token(bob, alice.pid, "his"), make_token(alice, alice.pid, "hers")
    api = Browser(app)
    h = scim(app, alice)
    sid = provision(alice, h, BOB).json()["id"]
    assert _works(api, alice.pid, his) == _works(api, alice.pid, hers) == 200
    if how == "scim off":
        alice.c.patch(f"/scim/v2/Users/{sid}", headers=h, json={
            "schemas": [SCIM_PATCH],
            "Operations": [{"op": "replace", "value": {"active": False}}]})
    elif how == "scim delete":
        assert alice.c.delete(f"/scim/v2/Users/{sid}", headers=h).status_code == 204
    elif how == "removed":
        with app.state.sessions() as db:
            uid = db.scalar(select(m.User.id).where(m.User.email == BOB))
        assert alice.post(f"/p/{alice.pid}/settings/members/{uid}/remove", {},
                          form_page=f"/p/{alice.pid}/settings").status_code == 303
    else:
        assert bob.post("/account/delete", {"confirm": BOB, "password": PW},
                        form_page="/account").status_code in (200, 303)
    assert _works(api, alice.pid, his) == 401
    assert _works(api, alice.pid, hers) == 200


@pytest.mark.parametrize("email", ['"alice"@acme.test', "alice@acme.test,mallory@acme.test",
                                   "alice@acme.test@acme.test", "<script>@acme.test"])
def test_an_address_that_is_not_a_plain_one_is_refused(app, alice, idp, email):  # noqa: F811
    from hotato.cloud import oidc
    setup_sso(app, alice, idp)
    with pytest.raises(oidc.SsoError):
        oidc.claimed_email({"email": email}, idp.issuer)
    assert provision(alice, scim(app, alice), email).status_code == 400


@pytest.mark.parametrize("email", ["o'brien@acme.test", "a.b+c-d_e@acme.test", "zoë@acme.test"])
def test_an_ordinary_address_still_gets_in(app, alice, idp, email):  # noqa: F811
    setup_sso(app, alice, idp)
    assert provision(alice, scim(app, alice), email).status_code == 201


def _link_sign_in(the_app, email):
    from hotato.cloud import emailauth
    with the_app.state.sessions() as db:
        raw = emailauth.issue(db, email, "login")
    b = Browser(the_app)
    assert b.c.get(f"/auth/email?t={raw}").status_code == 200
    b.post("/auth/email", {"t": raw}, form_page=f"/auth/email?t={raw}")
    return b


def test_an_outsiders_account_is_worth_nothing_once_the_mailbox_is_proved(app, alice, idp):  # noqa: F811
    from tests.test_cloud_enterprise import invite
    setup_sso(app, alice, idp)
    outsider = Browser(app)
    outsider.signup(BOB, "Evil")
    link = invite(alice, "member", BOB)
    real = _link_sign_in(app, BOB)          # the owner of the mailbox
    assert signed_in(real)
    assert real.post(link, {}, form_page=link).status_code == 303 and opens(real, alice.pid)
    assert not signed_in(outsider) and not opens(outsider, alice.pid)
    assert not signed_in(password_login(app, BOB))
    again = _link_sign_in(app, BOB)         # and the next link changes nothing
    assert signed_in(again) and signed_in(real)


def test_the_tokens_of_an_owner_who_is_demoted_stop(app, alice, idp):  # noqa: F811
    from tests.test_cloud_identity import make_token as scoped_token
    setup_sso(app, alice, idp)
    bob = join(app, alice, BOB, role="owner")
    his = scoped_token(bob, scopes=("ingest", "read", "audit:read"))
    hers = make_token(alice, alice.pid, "hers")
    api, url = Browser(app), f"/api/v1/orgs/{alice.org}/audit"
    assert api.c.get(url, headers=auth(his)).status_code == 200
    with app.state.sessions() as db:
        uid = db.scalar(select(m.User.id).where(m.User.email == BOB))
    settings = f"/p/{alice.pid}/settings"
    assert alice.post(f"{settings}/members/{uid}/role", {"role": "owner"},
                      form_page=settings).status_code in (200, 303)
    assert api.c.get(url, headers=auth(his)).status_code == 200      # still an owner
    assert alice.post(f"{settings}/members/{uid}/role", {"role": "viewer"},
                      form_page=settings).status_code in (200, 303)
    assert api.c.get(url, headers=auth(his)).status_code == 401
    assert _works(api, alice.pid, his) == 401 and _works(api, alice.pid, hers) == 200


def test_a_password_login_in_flight_loses_to_the_reset(app, alice, idp, monkeypatch):  # noqa: F811
    import threading

    from hotato.cloud import web
    setup_sso(app, alice, idp)
    outsider = Browser(app)
    outsider.signup(BOB, "Evil")
    outsider.post("/logout", {}, form_page="/")
    real_verify, inside, go = web.verify_password, threading.Event(), threading.Event()

    def slow(h, pw):
        ok = real_verify(h, pw)
        inside.set()
        assert go.wait(120), "hang guard: resume password operation"
        return ok
    monkeypatch.setattr(web, "verify_password", slow)
    res = {}
    t = threading.Thread(target=lambda: res.update(r=outsider.post(
        "/login", {"email": BOB, "password": PW})))
    t.start()
    try:
        assert inside.wait(120), "hang guard: enter password operation"
        assert sso_login(app, idp, BOB)[1].status_code == 303    # the real person, meanwhile
    finally:
        go.set()
        t.join(120)
        assert not t.is_alive(), "hang guard: password operation did not finish"
    assert res["r"].status_code == 401
    assert not signed_in(outsider) and not opens(outsider, alice.pid)


def _state(the_app, email):
    with the_app.state.sessions() as db:
        user = db.scalar(select(m.User).where(m.User.email == email))
        return {"password": not user.pw_hash.startswith("!"),
                "proved": user.mailbox_proved_at is not None,
                "second factor": db.get(m.UserMfa, user.id) is not None}


def _link(the_app, email, b=None):
    from hotato.cloud import emailauth
    with the_app.state.sessions() as db:
        raw = emailauth.issue(db, email, "login")
    b = b or Browser(the_app)
    b.c.get(f"/auth/email?t={raw}")
    return b, b.post("/auth/email", {"t": raw}, form_page=f"/auth/email?t={raw}")


@pytest.mark.parametrize("email", ["carol@elsewhere.test", BOB])
def test_an_honest_person_who_uses_a_link_keeps_password_and_second_factor(app, alice, idp, email):  # noqa: F811
    """With a second factor the first link takes nothing away and still asks for
    it; the mailbox counts as proved only once the factor passes."""
    setup_sso(app, alice, idp)
    if email == BOB:
        person = join(app, alice, BOB)
    else:
        person = Browser(app)
        person.signup(email, "Carol")
    _secret, codes = enable_mfa(app, person, email)
    b, r = _link(app, email)
    assert r.status_code == 303 and r.headers["location"].startswith("/login/mfa")
    assert not signed_in(b)
    assert _state(app, email) == {"password": True, "proved": False, "second factor": True}
    assert signed_in(person)
    r = b.post("/login/mfa", {"code": codes[0]}, form_page="/login/mfa")
    assert r.status_code == 303 and signed_in(b)
    assert _state(app, email) == {"password": True, "proved": True, "second factor": True}
    assert signed_in(password_login(app, email)) is False      # the factor is asked there too
    assert signed_in(person)


def test_a_link_without_a_second_factor_is_a_password_reset(app, alice):  # noqa: F811
    """No verified domain anywhere: the first link removes the password set before
    it, ends every other session, says so, and a new password can be set."""
    carol = Browser(app)
    carol.pid = carol.signup("carol@elsewhere.test", "Carol")
    tok = make_token(carol, carol.pid, "t")
    b, r = _link(app, "carol@elsewhere.test")
    assert r.status_code == 303 and r.headers["location"] == "/account?notice=password-removed"
    page = b.c.get(r.headers["location"]).text
    assert "old password was removed" in page and "Set a password" in page
    assert _state(app, "carol@elsewhere.test") == {"password": False, "proved": True,
                                                   "second factor": False}
    assert not signed_in(carol) and not signed_in(password_login(app, "carol@elsewhere.test"))
    assert _works(Browser(app), carol.pid, tok) == 401
    assert opens(b, carol.pid)                      # the workspace stays the account's
    assert b.post("/account/password/set", {"new": "a brand new horse"},
                  form_page="/account").status_code == 303
    again = Browser(app)
    assert again.post("/login", {"email": "carol@elsewhere.test",
                                 "password": "a brand new horse"}).status_code == 303
    assert signed_in(again) and signed_in(b)


def test_an_outsiders_second_factor_keeps_the_real_person_out_and_gives_nothing(app, alice, idp):  # noqa: F811
    """Review 4, C: the outsider set a second factor. The link asks for it, so the
    real person cannot pass, and nothing counts as proved; the operator's
    reset-user is the way out (test_cloud_admin_commands)."""
    outsider = Browser(app)
    outsider.signup(BOB, "Evil")
    enable_mfa(app, outsider, BOB)
    b, r = _link(app, BOB)
    assert r.headers["location"].startswith("/login/mfa") and not signed_in(b)
    setup_sso(app, alice, idp)
    b, r = _link(app, BOB)
    assert r.headers["location"].startswith("/login/mfa") and not signed_in(b)
    assert _state(app, BOB)["proved"] is False
    bob, r = sso_login(app, idp, BOB)            # the company's sign-on still resets it
    assert r.status_code == 303 and opens(bob, alice.pid) and not signed_in(outsider)
    assert _state(app, BOB) == {"password": False, "proved": True, "second factor": False}


def test_review_4_a_no_verified_domain(app, alice):  # noqa: F811
    from tests.test_cloud_enterprise import invite
    outsider = Browser(app)
    outsider.signup(BOB, "Evil")
    inv = invite(alice, "member", BOB)
    real, r = _link(app, BOB)
    assert signed_in(real)
    assert real.post(inv, {}, form_page=inv).status_code == 303 and opens(real, alice.pid)
    assert not opens(outsider, alice.pid)
    assert not opens(password_login(app, BOB), alice.pid)


def test_review_4_b_domain_verified_after_the_first_link(app, alice, idp):  # noqa: F811
    from tests.test_cloud_enterprise import invite
    outsider = Browser(app)
    outsider.signup(BOB, "Evil")
    _link(app, BOB)
    setup_sso(app, alice, idp)
    inv = invite(alice, "member", BOB)
    real2, _r = _link(app, BOB)
    assert real2.post(inv, {}, form_page=inv).status_code == 303
    assert not opens(password_login(app, BOB), alice.pid) and not opens(outsider, alice.pid)
    assert _state(app, BOB) == {"password": False, "proved": True, "second factor": False}


def test_review_4_d_an_invitation_used_by_an_outsider(app, alice, idp):  # noqa: F811
    from tests.test_cloud_enterprise import invite
    setup_sso(app, alice, idp)
    inv = invite(alice, "member", BOB)
    outsider = Browser(app)
    assert outsider.post(inv, {"email": BOB, "password": PW}, form_page=inv).status_code == 303
    real, r = _link(app, BOB)
    assert signed_in(real) and opens(real, alice.pid)
    assert not signed_in(outsider) and not opens(password_login(app, BOB), alice.pid)


def test_review_4_f_an_honest_owner_keeps_both_after_a_company_verifies_the_domain(app, alice, idp):  # noqa: F811
    setup_sso(app, alice, idp)
    carol = Browser(app)
    carol.signup("carol@acme.test", "CarolCo")
    _secret, codes = enable_mfa(app, carol, "carol@acme.test")
    b, r = _link(app, "carol@acme.test")
    assert r.headers["location"].startswith("/login/mfa") and not signed_in(b)
    assert b.post("/login/mfa", {"code": codes[0]}, form_page="/login/mfa").status_code == 303
    assert _state(app, "carol@acme.test") == {"password": True, "proved": True,
                                              "second factor": True}
    assert signed_in(carol)


def test_review_3_a_mailbox_alone_does_not_pass_the_owners_second_factor(app, alice):  # noqa: F811
    enable_mfa(app, alice, "alice@acme.test")
    b, r = _link(app, "alice@acme.test")
    assert r.headers["location"].startswith("/login/mfa") and not signed_in(b)
    assert _state(app, "alice@acme.test") == {"password": True, "proved": False,
                                              "second factor": True}
    assert signed_in(alice)


def test_what_the_outsider_made_with_the_account_stops_at_the_reset(app, alice, idp):  # noqa: F811
    """The outsider's own workspace stays with the account, but the API token and
    the owner invitation they made there let nobody in once the reset runs."""
    from tests.test_cloud_enterprise import invite
    setup_sso(app, alice, idp)
    evil = Browser(app)
    evil.pid = evil.signup(BOB, "Acme Workspace")
    tok = make_token(evil, evil.pid, "t")
    link = invite(evil, "owner", "evil2@evil.test")
    api = Browser(app)
    assert _works(api, evil.pid, tok) == 200
    bob, r = sso_login(app, idp, BOB)
    assert r.status_code == 303
    assert _works(api, evil.pid, tok) == 401
    fresh = Browser(app)
    assert fresh.c.get(link).status_code == 200 and "Invite not valid" in fresh.c.get(link).text
    with app.state.sessions() as db:
        assert db.scalar(select(m.Invite)) is None


def test_a_proved_account_keeps_its_second_factor_at_another_workspaces_sign_on(app, alice, idp):  # noqa: F811
    from hotato.cloud import emailauth
    setup_sso(app, alice, idp)
    with app.state.sessions() as db:
        raw = emailauth.issue(db, BOB, "signup", org_name="Bob's own")
    me = Browser(app)
    me.c.get(f"/auth/email?t={raw}")
    assert me.post("/auth/email", {"t": raw}, form_page=f"/auth/email?t={raw}").status_code == 303
    assert signed_in(me)
    enable_mfa(app, me, BOB)
    bob, r = sso_login(app, idp, BOB)            # alice's workspace names him first
    assert r.status_code == 303 and opens(bob, alice.pid)
    with app.state.sessions() as db:
        u = db.scalar(select(m.User).where(m.User.email == BOB))
        assert db.get(m.UserMfa, u.id) is not None
    assert signed_in(me)


def test_an_account_made_by_sign_on_or_the_directory_counts_as_proved(app, alice, idp):  # noqa: F811
    setup_sso(app, alice, idp)
    sso_login(app, idp, BOB)
    provision(alice, scim(app, alice), "dan@acme.test")
    with app.state.sessions() as db:
        assert all(u.mailbox_proved_at is not None for u in db.scalars(
            select(m.User).where(m.User.email.in_((BOB, "dan@acme.test")))))


def test_an_upgrade_counts_only_accounts_without_a_password_as_proved(tmp_path):
    """A database from before the column: an account opened with no password (by
    sign-on, the directory or a link) is marked proved; a password account is not."""
    import sqlite3

    from hotato.cloud.app import create_app
    from hotato.cloud.config import Settings
    from tests.test_cloud_app import SECRET

    url = f"sqlite:///{tmp_path / 'old.db'}"

    def start():
        return create_app(Settings.from_env(secret=SECRET, database_url=url, allow_signup=True,
                                            verify_email=False,
                                            artifact_dir=str(tmp_path / "art")))
    first = start()
    Browser(first).signup("pw@acme.test", "Acme")
    with first.state.sessions() as db:
        db.add(m.User(email="sso@acme.test", pw_hash="!sso"))
        db.add(m.User(email="link@acme.test", pw_hash="!email-link"))
        db.commit()
    first.state.engine.dispose()
    con = sqlite3.connect(tmp_path / "old.db")
    con.execute("ALTER TABLE users DROP COLUMN mailbox_proved_at")
    con.commit()
    con.close()
    again = start()
    with again.state.sessions() as db:
        proved = {u.email: u.mailbox_proved_at is not None for u in db.scalars(select(m.User))}
    assert proved == {"pw@acme.test": False, "sso@acme.test": True, "link@acme.test": True}
    assert signed_in(password_login(again, "pw@acme.test"))


def test_an_account_opened_by_link_can_set_a_password(app, alice):  # noqa: F811
    """"!email-link" is a no-password marker as "!sso" is: the account page offers
    "Set a password", which needs the signed-in session and no current password."""
    from hotato.cloud import emailauth
    with app.state.sessions() as db:
        raw = emailauth.issue(db, "dora@elsewhere.test", "signup", org_name="Dora")
    dora = Browser(app)
    dora.c.get(f"/auth/email?t={raw}")
    dora.post("/auth/email", {"t": raw}, form_page=f"/auth/email?t={raw}")
    other, _r = _link(app, "dora@elsewhere.test")
    with app.state.sessions() as db:
        assert db.scalar(select(m.User.pw_hash).where(
            m.User.email == "dora@elsewhere.test")) == emailauth.NO_PASSWORD
    page = dora.c.get("/account").text
    assert "/account/password/set" in page and 'name="current"' not in page
    r = dora.post("/account/password/set", {"new": "short"}, form_page="/account")
    assert r.status_code == 400
    r = dora.post("/account/password/set", {"new": "a brand new horse"}, form_page="/account")
    assert r.status_code == 303 and r.headers["location"] == "/account?notice=password-set"
    assert signed_in(dora) and not signed_in(other)
    b = Browser(app)
    assert b.post("/login", {"email": "dora@elsewhere.test",
                             "password": "a brand new horse"}).status_code == 303
    r = dora.post("/account/password/set", {"new": "yet another horse"}, form_page="/account")
    assert r.status_code == 400                 # a password exists now: change it instead
    assert alice.post("/account/password/set", {"new": "yet another horse"},
                      form_page="/account").status_code == 400


def test_an_invitation_opens_only_the_address_it_names(app, alice):  # noqa: F811
    """Review 2 L4, review 4 D: whoever holds an invitation cannot open an account
    on somebody else's address with it, nor join with another account."""
    from tests.test_cloud_enterprise import invite
    p = f"/p/{alice.pid}"
    r = alice.post(f"{p}/settings/invites", {"role": "owner"}, form_page=f"{p}/settings")
    assert r.status_code == 400 and "only that address" in r.text
    link = invite(alice, "owner", "Carol@Example.com ")
    page = Browser(app).c.get(link).text
    assert "carol@example.com" in page
    holder = Browser(app)
    r = holder.post(link, {"email": BOB, "password": PW}, form_page=link)
    assert r.status_code == 400 and "another email address" in r.text
    other = Browser(app)
    other.signup("dan@else.test", "Dan")
    r = other.post(link, {}, form_page=link)
    assert r.status_code == 403 and not opens(other, alice.pid)
    with app.state.sessions() as db:
        assert db.scalar(select(m.Invite)).used_at is None
        assert db.scalar(select(m.User).where(m.User.email == BOB)) is None
    carol = Browser(app)
    r = carol.post(link, {"email": " CAROL@example.com", "password": PW}, form_page=link)
    assert r.status_code == 303 and opens(carol, alice.pid)


def test_an_invitation_from_before_the_address_rule_no_longer_works(app, alice):  # noqa: F811
    from tests.test_cloud_enterprise import invite
    link = invite(alice, "member", "carol@example.com")
    with app.state.sessions() as db:
        db.scalar(select(m.Invite)).email = None
        db.commit()
    b = Browser(app)
    assert "Invite not valid" in b.c.get(link).text
    assert b.c.post(link, data={"email": "carol@example.com", "password": PW,
                                "csrf_token": b.csrf("/login")}).status_code == 404


def _cli(app, monkeypatch):  # noqa: F811
    import hotato.cloud.app as appmod
    from hotato.cloud import cli
    monkeypatch.setattr(appmod, "create_app", lambda *a, **k: app)
    return cli


def test_the_operator_can_reset_an_account(app, alice, idp, monkeypatch, capsys):  # noqa: F811
    """The way out when a squatter's second factor keeps the real person out."""
    cli = _cli(app, monkeypatch)
    setup_sso(app, alice, idp)
    outsider = Browser(app)
    outsider.pid = outsider.signup(BOB, "Evil")
    tok = make_token(outsider, outsider.pid, "t")
    enable_mfa(app, outsider, BOB)
    assert cli.reset_user("nobody@acme.test") == 2
    assert cli.reset_user(" Bob@Acme.test") == 0
    out = capsys.readouterr().out
    assert "password" in out and "second factor" in out and "api tokens (1)" in out
    assert "'Evil' as owner" in out
    assert not signed_in(outsider) and not signed_in(password_login(app, BOB))
    assert _works(Browser(app), outsider.pid, tok) == 401
    real, _r = _link(app, BOB)
    assert signed_in(real)
    with app.state.sessions() as db:
        assert db.scalar(select(m.AuditEvent).where(
            m.AuditEvent.action == "account.reset_by_operator")) is not None


def test_reset_can_set_a_password(app, alice, monkeypatch, capsys):  # noqa: F811
    cli = _cli(app, monkeypatch)
    Browser(app).signup(BOB, "Bob")
    assert cli.reset_user(BOB, set_password=True, password="short") == 2
    assert signed_in(password_login(app, BOB))          # a refusal changes nothing
    assert cli.reset_user(BOB, set_password=True, password="a brand new horse") == 0
    assert "brand new" not in capsys.readouterr().out
    assert not signed_in(password_login(app, BOB))
    b = Browser(app)
    b.post("/login", {"email": BOB, "password": "a brand new horse"})
    assert signed_in(b)


def test_check_accounts_lists_the_old_takeover_and_unowned_tokens(app, alice, idp, monkeypatch, capsys):  # noqa: F811
    from hotato.cloud import db as mm
    cli = _cli(app, monkeypatch)
    assert cli.check_accounts() == 0 and "nothing to look at" in capsys.readouterr().out
    setup_sso(app, alice, idp)
    scim(app, alice)
    sso_login(app, idp, BOB)
    gail = join(app, alice, "gail@else.test")
    make_token(alice, alice.pid, "old")
    assert signed_in(gail) and cli.check_accounts() == 0   # ordinary people are not listed
    capsys.readouterr()
    with app.state.sessions() as db:       # what a takeover on 2.6.0 left behind
        bob = db.scalar(select(mm.User).where(mm.User.email == BOB))
        bob.pw_hash, bob.mailbox_proved_at = "$argon2id$x", None
        gone = db.scalar(select(mm.User.id).where(mm.User.email == "gail@else.test"))
        db.scalar(select(mm.ApiToken).where(mm.ApiToken.name == "old")).created_by = None
        db.scalar(select(mm.ScimToken)).created_by = gone
        db.add(mm.EmailLink(token_hash="x", email="gail@else.test", purpose="login",
                            expires_at=mm.utcnow(), used_at=mm.utcnow()))
        db.commit()
        before = [(u.email, u.pw_hash) for u in db.scalars(select(mm.User))]
    assert cli.check_accounts() == 1
    out = capsys.readouterr().out
    assert BOB in out and "gail@else.test  opened" in out and "its maker is not recorded" in out
    assert "gail@else.test is no longer an owner" in out and "4 to look at" in out
    assert "alice@" not in out
    with app.state.sessions() as db:
        assert [(u.email, u.pw_hash) for u in db.scalars(select(mm.User))] == before
    assert "Its maker is no longer an owner" in alice.c.get(f"/orgs/{alice.org}/security").text


def test_open_sign_up_proves_the_address_when_mail_works(tmp_path, monkeypatch, caplog):
    from hotato.cloud.app import create_app
    from hotato.cloud.config import Settings
    from tests.test_cloud_app import SECRET
    for var in ("HOTATO_CLOUD_VERIFY_EMAIL", "HOTATO_SMTP_HOST", "HOTATO_SMTP_FROM"):
        monkeypatch.delenv(var, raising=False)

    def s(**kw):
        return Settings.from_env(secret=SECRET, database_url="sqlite://",
                                 artifact_dir=str(tmp_path / "a"), **kw)
    box = str(tmp_path / "outbox")
    assert s(allow_signup=True, mail_outbox=box).verify_email
    assert not s(allow_signup=True).verify_email
    assert not s(allow_signup=False, mail_outbox=box).verify_email
    create_app(s(allow_signup=True, mail_outbox=box))
    create_app(s(allow_signup=False))
    assert "nobody proves" not in caplog.text
    monkeypatch.setenv("HOTATO_CLOUD_VERIFY_EMAIL", "false")
    assert not s(allow_signup=True, mail_outbox=box).verify_email
    create_app(s(allow_signup=True, mail_outbox=box))
    assert "nobody proves the address" in caplog.text


@pytest.mark.parametrize("recheck", [None, 60])
@pytest.mark.parametrize("how", ["state", "delete"])
def test_single_sign_on_sessions_end_when_it_is_turned_off_or_removed(app, alice, idp, how, recheck):  # noqa: F811
    setup_sso(app, alice, idp)
    with app.state.sessions() as db:
        db.get(m.SsoConnection, alice.org).recheck_minutes = recheck
        db.commit()
    bob, _r = sso_login(app, idp, BOB)
    assert opens(bob, alice.pid)
    page = f"/orgs/{alice.org}/security"
    r = alice.post(f"{page}/sso/{how}", {"action": "disable"}, form_page=page)
    assert r.status_code == 303
    assert not signed_in(bob) and opens(alice, alice.pid)


def test_an_invitation_is_used_up_once_even_at_the_same_moment(app, alice, monkeypatch):  # noqa: F811
    """Two requests that both read it as open: the second changes nothing."""
    from hotato.cloud import web
    from tests.test_cloud_enterprise import invite
    link = invite(alice, "member", BOB)
    real = web._claim_invite

    def late(db, inv):
        assert real(db, inv)        # the other request got there first
        return real(db, inv)
    monkeypatch.setattr(web, "_claim_invite", late)
    b = Browser(app)
    assert b.post(link, {"email": BOB, "password": PW}, form_page=link).status_code == 404
    with app.state.sessions() as db:
        assert db.scalar(select(m.User).where(m.User.email == BOB)) is None


@pytest.mark.parametrize("by", ["sign-on", "operator"])
def test_a_password_change_in_flight_loses_to_the_reset(app, alice, idp, monkeypatch, capsys, by):  # noqa: F811
    """The old password was right when the request began; the reset came before it wrote."""
    import threading

    from hotato.cloud import account
    setup_sso(app, alice, idp)
    outsider = Browser(app)
    outsider.signup(BOB, "Evil")
    real_hash, inside, go = account.hash_password, threading.Event(), threading.Event()

    def slow(pw):
        inside.set()
        assert go.wait(120), "hang guard: resume password operation"
        return real_hash(pw)
    monkeypatch.setattr(account, "hash_password", slow)
    res = {}
    t = threading.Thread(target=lambda: res.update(r=outsider.post(
        "/account/password", {"current": PW, "new": PW + "-2"}, form_page="/account")))
    t.start()
    try:
        assert inside.wait(120), "hang guard: enter password operation"
        if by == "sign-on":
            assert sso_login(app, idp, BOB)[1].status_code == 303
        else:
            assert _cli(app, monkeypatch).reset_user(BOB) == 0
    finally:
        go.set()
        t.join(120)
        assert not t.is_alive(), "hang guard: password operation did not finish"
    assert res["r"].status_code == 303 and "/login" in res["r"].headers["location"]
    assert not signed_in(outsider)
    with app.state.sessions() as db:
        assert db.scalar(select(m.User.pw_hash).where(m.User.email == BOB)).startswith("!")


def test_moving_single_sign_on_to_another_provider_ends_its_sessions(app, alice, idp):  # noqa: F811
    from tests.test_cloud_enterprise import CLIENT_ID, CLIENT_SECRET
    setup_sso(app, alice, idp)
    bob, _r = sso_login(app, idp, BOB)
    page = f"/orgs/{alice.org}/security"
    form = {"issuer": idp.issuer + "/", "client_id": CLIENT_ID, "client_secret": CLIENT_SECRET,
            "default_role": "member", "jit": "1"}
    assert alice.post(f"{page}/sso", form, form_page=page).status_code == 303
    assert opens(bob, alice.pid)               # a new secret at the same provider ends nothing
    with app.state.sessions() as db:
        db.get(m.SsoConnection, alice.org).issuer = "https://old.example"
        db.commit()
    assert alice.post(f"{page}/sso", form, form_page=page).status_code == 303
    assert not signed_in(bob) and opens(alice, alice.pid)
    with app.state.sessions() as db:           # off until a test at the new one passes
        conn = db.get(m.SsoConnection, alice.org)
        assert not conn.enabled and not conn.last_test_ok


@pytest.mark.parametrize("how", ["state", "delete"])
def test_a_single_sign_on_session_not_used_meanwhile_stays_ended(app, alice, idp, how):  # noqa: F811
    setup_sso(app, alice, idp)
    bob, _r = sso_login(app, idp, BOB)
    page = f"/orgs/{alice.org}/security"
    assert alice.post(f"{page}/sso/{how}", {"action": "disable"}, form_page=page).status_code == 303
    if how == "delete":
        setup_sso_again = {"issuer": idp.issuer, "client_id": "hotato-client"}
        with app.state.sessions() as db:
            db.add(m.SsoConnection(org_id=alice.org, enabled=True, last_test_ok=True,
                                   **setup_sso_again))
            db.commit()
    else:
        assert alice.post(f"{page}/sso/state", {"action": "enable"}, form_page=page).status_code == 303
    assert not signed_in(bob)


def test_a_reactivated_person_gets_the_account_alone(app, alice, idp):  # noqa: F811
    """Provisioned and switched off before the upgrade, with an outsider's password."""
    setup_sso(app, alice, idp)
    outsider, h = Browser(app), scim(app, alice)
    outsider.signup(BOB, "Evil")
    with app.state.sessions() as db:
        uid = db.scalar(select(m.User.id).where(m.User.email == BOB))
        su = m.ScimUser(org_id=alice.org, user_id=uid, user_name=BOB, active=False)
        db.add(su)
        db.commit()
        sid = su.id
    assert alice.c.patch(f"/scim/v2/Users/{sid}", headers=h, json={
        "schemas": [SCIM_PATCH],
        "Operations": [{"op": "replace", "value": {"active": True}}]}).status_code == 200
    assert not signed_in(outsider) and not signed_in(password_login(app, BOB))
    assert opens(sso_login(app, idp, BOB)[0], alice.pid)


def test_a_person_removed_and_back_by_sign_on_gets_the_account_alone(app, alice, idp):  # noqa: F811
    """A takeover from before the upgrade: the sign-on link is there already."""
    setup_sso(app, alice, idp)
    outsider = Browser(app)
    outsider.signup(BOB, "Evil")
    with app.state.sessions() as db:
        uid = db.scalar(select(m.User.id).where(m.User.email == BOB))
        db.add(m.SsoIdentity(org_id=alice.org, issuer=idp.issuer, subject=BOB + "-sub",
                             user_id=uid, email=BOB))
        db.commit()
    bob, r = sso_login(app, idp, BOB)
    assert r.status_code == 303 and opens(bob, alice.pid)
    assert not signed_in(outsider) and not signed_in(password_login(app, BOB))
    assert opens(sso_login(app, idp, BOB)[0], alice.pid)      # and the next time


def test_a_login_in_flight_loses_to_a_reset_that_sets_a_password(app, alice, monkeypatch, capsys):  # noqa: F811
    from hotato.cloud import web
    outsider = Browser(app)
    outsider.signup(BOB, "Evil")
    outsider.post("/logout", {}, form_page="/")
    cli, real = _cli(app, monkeypatch), web.verify_password

    def slow(h, pw):
        ok = real(h, pw)
        assert cli.reset_user(BOB, set_password=True, password="a-brand-new-passphrase-9") == 0
        return ok
    monkeypatch.setattr(web, "verify_password", slow)
    assert outsider.post("/login", {"email": BOB, "password": PW}).status_code == 401
    assert not signed_in(outsider)


def test_the_admin_commands_never_mistake_a_failure_for_all_clear(app, monkeypatch, capsys, tmp_path):  # noqa: F811
    import getpass

    from hotato.cloud import cli
    from tests.test_cloud_app import SECRET
    monkeypatch.setenv("HOTATO_CLOUD_SECRET", SECRET)
    monkeypatch.setenv("HOTATO_CLOUD_ARTIFACT_DIR", str(tmp_path / "a"))
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/empty.sqlite3")
    assert cli.check_accounts() == 2           # a database nobody uses, not a clean one
    out = capsys.readouterr()
    assert "DATABASE_URL" in out.err and "nothing to look at" not in out.out
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path}/no/such/folder/x.sqlite3")
    assert cli.check_accounts() == 2 and cli.reset_user(BOB) == 2
    assert "DATABASE_URL" in capsys.readouterr().err
    _cli(app, monkeypatch)
    Browser(app).signup(BOB, "Bob")

    def no_terminal(_prompt):
        raise EOFError
    monkeypatch.setattr(getpass, "getpass", no_terminal)
    assert cli.reset_user(BOB, set_password=True) == 2
    assert "HOTATO_CLOUD_NEW_PASSWORD" in capsys.readouterr().err


def test_two_people_at_one_invitation_get_one_account_and_one_clear_page(app, alice, monkeypatch):  # noqa: F811
    from hotato.cloud import web
    from tests.test_cloud_enterprise import invite
    link = invite(alice, "member", BOB)
    first, second, real = Browser(app), Browser(app), web._claim_invite

    def meanwhile(db, inv):
        monkeypatch.setattr(web, "_claim_invite", real)
        r = first.post(link, {"email": BOB, "password": PW}, form_page=link)
        assert r.status_code == 303
        return real(db, inv)
    monkeypatch.setattr(web, "_claim_invite", meanwhile)
    r = second.post(link, {"email": BOB, "password": PW}, form_page=link)
    assert r.status_code == 404 and signed_in(first) and not signed_in(second)
