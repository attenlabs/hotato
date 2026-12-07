"""hotato cloud, the sign-in page while sign-up is closed: no "Create an account",
no free-tier line; it says invite only and points to the CLI quickstart."""

from __future__ import annotations

import re

import pytest

for _mod in ("fastapi", "sqlalchemy", "jinja2", "argon2", "cryptography", "httpx", "multipart"):
    pytest.importorskip(_mod)

from fastapi.testclient import TestClient  # noqa: E402

from hotato.cloud import web  # noqa: E402
from hotato.cloud.app import create_app  # noqa: E402
from hotato.cloud.config import Settings  # noqa: E402

SECRET = "test-secret-test-secret-test-secret"
ADMIN = "admin-token-admin-token-admin"
PW = "correct horse battery"
CSRF_RE = re.compile(r'name="csrf_token" value="([0-9a-f]+)"')


def make_app(allow_signup):
    return create_app(Settings.from_env(secret=SECRET, database_url="sqlite://", admin_token=ADMIN,
                                        allow_signup=allow_signup, plans=True))


def first_account(app):
    """Open the server's first account (the admin token opens it on a closed install)."""
    c = TestClient(app, follow_redirects=False)
    csrf = CSRF_RE.search(c.get("/signup").text).group(1)
    r = c.post("/signup", data={"email": "owner@example.com", "password": PW, "org_name": "Acme",
                                "token": ADMIN, "csrf_token": csrf})
    assert r.status_code == 303, r.text


def _assert_invite_only(html):
    assert "Invite only" in html
    assert f'href="{web.CLI_QUICKSTART_URL}">CLI quickstart</a>' in html
    assert "Create an account" not in html
    assert 'href="/signup"' not in html
    assert "scored calls a month" not in html
    assert "Free:" not in html


def test_sign_in_page_is_invite_only_while_sign_up_is_closed():
    app = make_app(allow_signup=False)
    first_account(app)
    r = TestClient(app).get("/login")
    assert r.status_code == 200
    _assert_invite_only(r.text)


def test_a_failed_sign_in_keeps_the_invite_only_page():
    app = make_app(allow_signup=False)
    first_account(app)
    c = TestClient(app, follow_redirects=False)
    csrf = CSRF_RE.search(c.get("/login").text).group(1)
    r = c.post("/login", data={"email": "owner@example.com", "password": "wrong password",
                               "csrf_token": csrf})
    assert r.status_code == 401
    _assert_invite_only(r.text)


def test_sign_in_page_offers_an_account_and_the_free_tier_when_sign_up_is_open():
    app = make_app(allow_signup=True)
    html = TestClient(app).get("/login").text
    assert "Create an account" in html and 'href="/signup"' in html
    assert "scored calls a month" in html
    assert "Invite only" not in html


def test_a_closed_install_with_no_account_yet_still_links_its_first_sign_up():
    # the first account of a closed install opens with the admin token on /signup;
    # the sign-in page keeps the link until that account exists
    app = make_app(allow_signup=False)
    html = TestClient(app).get("/login").text
    assert 'href="/signup"' in html
    assert "scored calls a month" not in html
