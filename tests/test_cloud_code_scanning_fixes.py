"""Behaviour behind the code-scanning fixes in the console: sealed cookies, same-origin
redirects, a fixed error body, string-based email checks and no secret in output."""

from __future__ import annotations

import logging

import pytest

for _mod in ("fastapi", "sqlalchemy", "jinja2", "argon2", "cryptography", "httpx", "multipart"):
    pytest.importorskip(_mod)

from hotato.cloud import deps, scim  # noqa: E402
from tests.test_cloud_app import PW, Browser, auth, make_app, make_event, make_token  # noqa: E402


@pytest.fixture()
def app():
    return make_app()


# ------------------------------------------------------------ sealed cookies

def test_session_cookie_is_sealed_and_still_signs_in(app):
    b = Browser(app)
    pid = b.signup("seal@example.com")
    sealed = b.c.cookies.get(deps.SESSION_COOKIE)
    assert sealed and sealed.startswith("gAAAA")           # a Fernet token, not the bare id
    assert b.page(f"/p/{pid}/calls").status_code == 200


def test_unsealed_or_altered_cookie_is_signed_out(app):
    b = Browser(app)
    pid = b.signup("seal2@example.com")
    assert b.page(f"/p/{pid}/calls").status_code == 200
    sealed = b.c.cookies.get(deps.SESSION_COOKIE)
    for bad in ("not-a-token", sealed[:-4] + "AAAA", sealed + "x", "x" * 5000):
        other = Browser(app)
        other.c.cookies.set(deps.SESSION_COOKIE, bad)
        r = other.page(f"/p/{pid}/calls")
        assert r.status_code == 303 and "/login" in r.headers["location"], bad


def test_get_cookie_returns_default_for_garbage(app):
    class Req:
        def __init__(self, cookies):
            self.cookies = cookies
            self.app = app

    assert deps.get_cookie(Req({}), "x") == ""
    assert deps.get_cookie(Req({"x": "junk"}), "x", "d") == "d"
    sealed = app.state.vault.encrypt("v")
    assert deps.get_cookie(Req({"x": sealed}), "x") == "v"


# --------------------------------------------------------------- redirects

@pytest.mark.parametrize("url", ["/", "/p/abc/calls", "/login?next=%2F", "/a#b"])
def test_local_paths_are_allowed(url):
    assert deps.is_local_path(url)
    assert deps.redirect(url).headers["location"] == url


@pytest.mark.parametrize("url", ["", "//evil.example", "/\\evil.example", "https://evil.example",
                                 "evil.example", "/a\\b", "/a\nb", "javascript:alert(1)"])
def test_other_targets_go_home(url):
    assert not deps.is_local_path(url)
    assert deps.redirect(url).headers["location"] == "/"
    assert deps.safe_next(url) == "/"


# --------------------------------------------------------- fixed error body

def test_rejected_artifact_body_is_fixed_and_the_reason_is_logged(app, caplog):
    b = Browser(app)
    pid = b.signup("api@example.com")
    tok = make_token(b, pid)
    caplog.set_level(logging.WARNING, logger="hotato.cloud")
    ev = make_event()
    ev["stack"] = 12345
    r = b.c.post(f"/api/v1/projects/{pid}/events", json=[ev], headers=auth(tok))
    assert r.status_code == 422
    body = r.json()
    assert body["error"] == "invalid_artifact"
    assert "stack" not in body["detail"] and "Traceback" not in r.text
    assert any("rejected an artifact" in rec.getMessage() and "stack" in rec.getMessage()
               for rec in caplog.records)


# ------------------------------------------------------------- SCIM emails

@pytest.mark.parametrize("value", ["a@b.co", "first.last@sub.example.com", "x@y..z", "a@bb.c"])
def test_scim_email_accepts(value):
    assert scim._is_email(value)


@pytest.mark.parametrize("value", ["", "a", "a@b", "@b.co", "a@@b.co", "a@b@c.co", "a b@c.co",
                                   "a@b .co", "a@.co", "a@co.", "a@b.co\n", "a" * 400 + "@b.co"])
def test_scim_email_rejects(value):
    assert not scim._is_email(value)


def test_scim_email_check_is_linear_on_hostile_input():
    class LengthOnly(str):
        checks = 0

        def __len__(self):
            self.checks += 1
            return super().__len__()

        def scan(self, *args):
            pytest.fail("overlong address scanned instead of rejected at the length cap")

        __iter__ = __getitem__ = split = __contains__ = scan

    for text in ("!@!" + ".!" * 200000, "a@" + "!." * 100000):
        value = LengthOnly(text)
        assert scim._is_email(value) is False
        assert 1 <= value.checks <= 2  # truth test and explicit length cap


# ---------------------------------------------------------- no secret printed

def test_create_user_refuses_a_weak_password_without_echoing_it(app, capsys, monkeypatch):
    from hotato.cloud import cli
    monkeypatch.setattr(cli, "create_app", lambda: app, raising=False)
    monkeypatch.setenv("HOTATO_CLOUD_SECRET", "test-secret-test-secret-test-secret")
    monkeypatch.setenv("DATABASE_URL", "sqlite://")
    import hotato.cloud.app as appmod
    monkeypatch.setattr(appmod, "create_app", lambda *a, **k: app)
    assert cli.create_user("w@example.com", "Org", "short") == 2
    err = capsys.readouterr()
    assert "at least" in err.err and "short" not in err.err.replace("shortest", "")
    assert cli.create_user("w@example.com", "Org", PW) == 0
    assert PW not in capsys.readouterr().out
