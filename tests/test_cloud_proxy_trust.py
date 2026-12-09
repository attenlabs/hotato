"""hotato cloud behind an edge proxy (a Cloudflare Worker in front of Cloud Run):
form posts from the public origin, the client address from CF-Connecting-IP only
with the proxy's shared secret, and the first account of a closed install."""

from __future__ import annotations

import re

import pytest

for _mod in ("fastapi", "sqlalchemy", "jinja2", "argon2", "cryptography", "httpx", "multipart"):
    pytest.importorskip(_mod)

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import func, select  # noqa: E402

from hotato.cloud import db as m  # noqa: E402
from hotato.cloud.app import create_app  # noqa: E402
from hotato.cloud.config import Settings  # noqa: E402
from hotato.cloud.security import client_address  # noqa: E402

SECRET = "test-secret-test-secret-test-secret"
ADMIN = "admin-token-admin-token-admin"
PROXY = "proxy-secret-proxy-secret-proxy"
PW = "correct horse battery"
CSRF_RE = re.compile(r'name="csrf_token" value="([0-9a-f]+)"')
RUN = "http://hotato-abc123-uc.a.run.app"


def make_app(**kw):
    kw.setdefault("allow_signup", True)
    return create_app(Settings.from_env(secret=SECRET, database_url="sqlite://", **kw))


def client(app, base="http://testserver"):
    return TestClient(app, base_url=base, follow_redirects=False)


def csrf(c, path="/login", **kw):
    return CSRF_RE.search(c.get(path, **kw).text).group(1)


def users(app) -> int:
    with app.state.sessions() as db:
        return db.scalar(select(func.count()).select_from(m.User))


def signup(c, email="a@example.com", headers=None, **extra):
    data = {"email": email, "password": PW, "org_name": "Acme", "csrf_token": csrf(c)}
    data.update(extra)
    return c.post("/signup", data=data, headers=headers or {})


# ------------------------------------------------------ 1. Origin vs public URL

def test_origin_matching_public_url_accepted_behind_proxy():
    app = make_app(public_url="https://app.hotato.dev/")
    c = client(app, RUN)   # Host is the run.app name, as Cloud Run sees it
    r = signup(c, headers={"Origin": "https://app.hotato.dev"})
    assert r.status_code == 303, r.text


def test_origin_still_checked_against_host_without_public_url():
    c = client(make_app(), RUN)
    assert signup(c, headers={"Origin": "https://app.hotato.dev"}).status_code == 403
    assert signup(c, headers={"Origin": RUN}).status_code == 303


@pytest.mark.parametrize("origin", [
    "https://evil.example",
    "http://app.hotato.dev",            # scheme differs
    "https://app.hotato.dev:8443",      # port differs
    "https://x.app.hotato.dev",         # no wildcard subdomains
    "https://app.hotato.dev.evil.example",
])
def test_other_origins_refused_with_public_url(origin):
    c = client(make_app(public_url="https://app.hotato.dev"), RUN)
    r = signup(c, headers={"Origin": origin})
    assert r.status_code == 403 and "cross-origin" in r.text


# ------------------------------------------- 2. CF-Connecting-IP with the secret

class _St:
    def __init__(self, proxy_secret="", trust_proxy=False):
        self.proxy_secret, self.trust_proxy = proxy_secret, trust_proxy


def _hdr(d):
    return lambda name: d.get(name, "")


def test_cf_connecting_ip_needs_the_secret():
    h = {"cf-connecting-ip": "203.0.113.7", "x-forwarded-for": "203.0.113.7, 172.70.1.1"}
    assert client_address(_St(PROXY), _hdr(h), "10.0.0.1") == "10.0.0.1"
    assert client_address(_St(PROXY, True), _hdr(h), "10.0.0.1") == "172.70.1.1"
    bad = dict(h, **{"x-hotato-proxy-secret": PROXY + "x"})
    assert client_address(_St(PROXY), _hdr(bad), "10.0.0.1") == "10.0.0.1"
    good = dict(h, **{"x-hotato-proxy-secret": PROXY})
    assert client_address(_St(PROXY), _hdr(good), "10.0.0.1") == "203.0.113.7"
    assert client_address(_St(PROXY, True), _hdr(good), "10.0.0.1") == "203.0.113.7"


def test_cf_connecting_ip_ignored_when_no_secret_configured():
    h = {"cf-connecting-ip": "203.0.113.7", "x-hotato-proxy-secret": ""}
    assert client_address(_St(""), _hdr(h), "10.0.0.1") == "10.0.0.1"


def test_hotato_client_ip_first_with_the_secret():
    h = {"x-hotato-client-ip": "203.0.113.9", "cf-connecting-ip": "172.70.1.1"}
    assert client_address(_St(PROXY), _hdr(h), "10.0.0.1") == "10.0.0.1"
    h["x-hotato-proxy-secret"] = PROXY
    assert client_address(_St(PROXY), _hdr(h), "10.0.0.1") == "203.0.113.9"
    h["x-hotato-client-ip"] = "garbage"           # not an address: CF-Connecting-IP
    assert client_address(_St(PROXY), _hdr(h), "10.0.0.1") == "172.70.1.1"
    h["x-hotato-proxy-secret"] = "nope"
    assert client_address(_St(PROXY), _hdr(h), "10.0.0.1") == "10.0.0.1"


def test_cf_connecting_ip_must_be_an_address():
    h = {"cf-connecting-ip": "not-an-ip", "x-hotato-proxy-secret": PROXY}
    assert client_address(_St(PROXY), _hdr(h), "10.0.0.1") == "10.0.0.1"
    h["cf-connecting-ip"] = "2001:db8::1"
    assert client_address(_St(PROXY), _hdr(h), "10.0.0.1") == "2001:db8::1"


def test_short_proxy_secret_is_off():
    assert Settings.from_env(secret=SECRET, proxy_secret="short").proxy_secret == ""
    assert Settings.from_env(secret=SECRET, proxy_secret=PROXY).proxy_secret == PROXY


def test_rate_limit_counts_the_client_not_the_proxy():
    app = make_app(proxy_secret=PROXY, rate_limit_per_min=1, rate_limit_burst=1)
    c = client(app)

    def get(ip, secret=PROXY):
        return c.get("/login", headers={"X-Hotato-Client-IP": ip, "CF-Connecting-IP": "172.70.1.1",
                                        "X-Hotato-Proxy-Secret": secret})

    assert get("203.0.113.1").status_code == 200
    assert get("203.0.113.2").status_code == 200      # a second client, own bucket
    assert get("203.0.113.1").status_code == 429
    # without the secret the header is ignored: the peer's one bucket
    assert get("198.51.100.1", "wrong").status_code == 200
    assert get("198.51.100.2", "wrong").status_code == 429


# --------------------------------------------- 3. first account, closed install

def test_closed_install_first_account_needs_admin_token():
    app = make_app(allow_signup=False, admin_token=ADMIN)
    c = client(app)
    page = c.get("/signup").text
    assert 'name="token"' in page
    r = signup(c)
    assert r.status_code == 403 and "needs the admin token" in r.text
    r = signup(c, token="wrong-token-wrong-token-wrong")
    assert r.status_code == 403 and users(app) == 0
    assert signup(c, token=ADMIN).status_code == 303
    assert users(app) == 1
    # then closed as before
    assert signup(client(app), "b@example.com", token=ADMIN).status_code == 403


def test_signup_page_never_takes_token_from_query():
    app = make_app(allow_signup=False, admin_token=ADMIN)
    assert ADMIN not in client(app).get(f"/signup?token={ADMIN}").text


@pytest.mark.parametrize("local_bind", [None, False])
def test_closed_install_without_token_fails_closed(local_bind):
    app = make_app(allow_signup=False)
    if local_bind is not None:      # False: `hotato cloud serve --host 0.0.0.0`
        app.state.local_bind = local_bind   # None: any other entrypoint
    c = client(app)
    page = c.get("/signup").text
    assert "hotato cloud admin create-user" in page and "HOTATO_CLOUD_ADMIN_TOKEN" in page
    assert signup(c).status_code == 403 and users(app) == 0


def test_dev_flag_opens_first_account():
    app = make_app(allow_signup=False, open_first_signup=True)
    assert signup(client(app)).status_code == 303


def test_loopback_serve_without_token_keeps_first_account_open():
    app = make_app(allow_signup=False)
    app.state.local_bind = True     # `hotato cloud serve` on 127.0.0.1 (the default)
    assert signup(client(app)).status_code == 303


def test_admin_token_beats_loopback_and_dev_flag():
    app = make_app(allow_signup=False, admin_token=ADMIN, open_first_signup=True)
    app.state.local_bind = True
    assert signup(client(app)).status_code == 403
    assert signup(client(app), token=ADMIN).status_code == 303


def test_open_signup_ignores_the_admin_token():
    app = make_app(allow_signup=True, admin_token=ADMIN)
    assert 'name="token"' not in client(app).get("/signup").text
    assert signup(client(app)).status_code == 303


def test_email_link_cannot_claim_token_gated_first_account(tmp_path):
    app = make_app(allow_signup=False, admin_token=ADMIN, mail_outbox=str(tmp_path),
                   public_url="http://testserver")
    c = client(app)
    r = c.post("/signup/email", data={"email": "a@example.com", "org_name": "A",
                                      "csrf_token": csrf(c, "/signup")})
    assert r.status_code in (403, 404)
    assert not list(tmp_path.iterdir())


def test_serve_marks_local_bind(monkeypatch):
    import uvicorn

    from hotato.cloud import cli
    seen = {}
    monkeypatch.setenv("HOTATO_CLOUD_SECRET", SECRET)
    monkeypatch.setenv("DATABASE_URL", "sqlite://")
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: seen.update(app=app, host=kw["host"]))
    assert cli.serve("0.0.0.0", 8080) == 0 and seen["app"].state.local_bind is False
    assert cli.serve("127.0.0.1", 8080) == 0 and seen["app"].state.local_bind is True
