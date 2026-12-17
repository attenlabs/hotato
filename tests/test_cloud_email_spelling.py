"""An email address whose part before the @ is another spelling of a plain one (a
full-width letter, a Kelvin sign, an invisible character) is refused wherever an
account starts, and never read as the plain address. Single sign-on over SAML is
covered in test_cloud_saml_hardening.py."""

from __future__ import annotations

import re

import pytest

for _mod in ("fastapi", "sqlalchemy", "jinja2", "argon2", "cryptography", "httpx", "multipart"):
    pytest.importorskip(_mod)

from sqlalchemy import func, select  # noqa: E402

from hotato.cloud import db as m  # noqa: E402
from hotato.cloud import scim  # noqa: E402
from tests import test_cloud_emailauth as links  # noqa: E402
from tests.test_cloud_app import PW, Browser, make_app  # noqa: E402
from tests.test_cloud_enterprise import idp, setup_sso, sso_login  # noqa: E402,F401
from tests.test_cloud_identity import owner  # noqa: E402

ODD = {"full-width": "ｋarl@acme.test", "kelvin": "Karl@acme.test",
       "zero-width": "ka​rl@acme.test", "soft-hyphen": "ka­rl@acme.test"}
PLAIN = ["karl@acme.test", "KARL@acme.test", "karl+x@acme.test", "o'neil@acme.test",
         "josé@acme.test", "иван@acme.test"]
odd = pytest.mark.parametrize("email", list(ODD.values()), ids=list(ODD))


@pytest.fixture()
def app():
    return make_app()


def users(app):
    with app.state.sessions() as db:
        return db.scalar(select(func.count()).select_from(m.User))


def named(text):
    return "before the @" in text and "unusual" in text


@odd
def test_sign_up_refuses_it(app, email):
    r = Browser(app).post("/signup", {"email": email, "password": PW, "org_name": "Org"},
                          form_page="/signup")
    assert r.status_code == 400 and named(r.text) and users(app) == 0


@odd
def test_an_invitation_refuses_it_and_stays_open(app, email):
    b = owner(app)
    p = f"/p/{b.pid}"
    r = b.post(f"{p}/settings/invites", {"role": "member", "email": "karl@acme.test"},
               form_page=f"{p}/settings")
    link = re.search(r"(/invite/[A-Za-z0-9_\-]+)", r.text).group(1)
    guest = Browser(app)
    r = guest.post(link, {"email": email, "password": PW}, form_page=link)
    assert r.status_code == 400 and named(r.text) and users(app) == 1
    r = guest.post(link, {"email": "karl@acme.test", "password": PW}, form_page=link)
    assert r.status_code == 303


@odd
def test_sign_up_by_emailed_link_refuses_it(tmp_path, email):
    out = str(tmp_path / "outbox")
    app = links.make_app(out)
    links.first_owner(app)
    n = len(links.mails(out))
    r = links.Browser(app).post("/signup/email", {"email": email, "org_name": "Org"}, "/signup")
    assert r.status_code == 400 and named(r.text) and len(links.mails(out)) == n


@odd
def test_openid_connect_refuses_it(app, idp, email):  # noqa: F811
    alice = owner(app)
    setup_sso(app, alice, idp)
    assert sso_login(app, idp, "karl@acme.test")[1].status_code == 303
    n = users(app)
    b, r = sso_login(app, idp, "karl@acme.test", sub="somebody-else", email=email)
    assert r.status_code == 403 and named(r.text) and users(app) == n
    assert b.c.get("/account").status_code != 200


@odd
def test_a_scim_user_name_refuses_it(email):
    for body in ({"userName": email}, {"userName": "k1", "emails": [{"value": email}]}):
        with pytest.raises(scim.ScimError) as e:
            scim._email_of(body)
        assert "before the @" in str(e.value.detail)


def test_a_scim_user_who_already_has_such_a_name_can_still_be_changed():
    """So the directory can still deactivate somebody from before this rule."""
    old = ODD["full-width"]
    assert scim._email_of({"userName": old}, old) == old


def test_a_scim_search_for_a_kelvin_sign_does_not_find_the_plain_name(app):
    b = owner(app)
    with app.state.sessions() as db:
        uid = db.scalar(select(m.User.id))
        db.add(m.ScimUser(org_id=b.org, user_id=uid, user_name="karl@acme.test", active=True))
        db.commit()

        def found(name):
            return len(list(db.scalars(select(m.ScimUser).where(scim._named(name)))))
        assert found("KARL@acme.test") == 1
        assert found(ODD["kelvin"]) == 0


def test_create_user_refuses_it(app, capsys, monkeypatch):
    import hotato.cloud.app as appmod
    from hotato.cloud import cli
    monkeypatch.setattr(appmod, "create_app", lambda *a, **k: app)
    assert cli.create_user(ODD["kelvin"], "Org", PW) == 2
    assert "before the @" in capsys.readouterr().err and users(app) == 0


@pytest.mark.parametrize("email", PLAIN)
def test_ordinary_addresses_are_still_accepted(app, email):
    r = Browser(app).post("/signup", {"email": email, "password": PW, "org_name": "Org"},
                          form_page="/signup")
    assert r.status_code == 303 and users(app) == 1
    assert scim._email_of({"userName": email}) == email.lower()
