"""Console connections for the added voice platforms: each probe is one cheap
authenticated read on a fixed host with the right auth header; multi-value keys
split in a fixed order and fail with the expected shape (never the value); the
settings page lists the platforms and stores and tests their keys. Offline."""

from __future__ import annotations

import base64
import json
import re

import pytest

from hotato.cloud import connections as cx
from tests import _platform_http as h

AWS_KEY = "AKIDEXAMPLE:sekret:eu-west-2:inst-9"

# provider -> (stored key, URL prefix probed, (header, expected value or None=present))
CASES = {
    "elevenlabs": ("el-k", "https://api.elevenlabs.io/v1/convai/conversations?",
                   ("xi-api-key", "el-k")),
    "bland": ("bl-k", "https://api.bland.ai/v1/calls", ("authorization", "bl-k")),
    "telnyx": ("tx-k", "https://api.telnyx.com/v2/recordings?", ("Authorization", "Bearer tx-k")),
    "ultravox": ("uv-k", "https://api.ultravox.ai/api/calls?", ("X-API-Key", "uv-k")),
    "vocode": ("vc-k", "https://api.vocode.dev/v1/calls/list?", ("Authorization", "Bearer vc-k")),
    "daily": ("dy-k", "https://api.daily.co/v1/recordings?", ("Authorization", "Bearer dy-k")),
    "plivo": ("MA1:ptok", "https://api.plivo.com/v1/Account/MA1/Recording/?",
              ("Authorization", "Basic " + base64.b64encode(b"MA1:ptok").decode())),
    "genesys": ("cid:csec@api.mypurecloud.de", "https://login.mypurecloud.de/oauth/token",
                ("Authorization", "Basic " + base64.b64encode(b"cid:csec").decode())),
    "amazon-connect": (AWS_KEY, "https://connect.eu-west-2.amazonaws.com/search-contacts",
                       ("Authorization", None)),
    "kore": ("proj-1:kk", "https://agents.kore.ai/api/public/analytics/projects/proj-1/"
             "conversation-history?", ("x-api-key", "kk")),
}


def test_every_platform_has_name_hint_and_probe():
    for p in CASES:
        assert p in cx.PROVIDERS and p in cx.KEY_HINTS and p in cx._PLATFORM_PROBES
    assert set(cx._PLATFORM_PROBES) == set(CASES)
    # the original three are untouched
    assert cx.KEY_HINTS["twilio"] == "ACCOUNT_SID:AUTH_TOKEN" and cx.PROVIDERS["vapi"] == "Vapi"


@pytest.mark.parametrize("provider", sorted(CASES))
def test_probe_request_shape(monkeypatch, provider):
    key, prefix, (hdr, want) = CASES[provider]
    seen = []
    h.install(monkeypatch, {"https://": {"ok": True}}, seen)
    ok, detail = cx.probe(provider, key)
    assert ok and detail == f"{cx.PROVIDERS[provider]} answered HTTP 200"
    assert len(seen) == 1
    req = seen[0]
    assert req.full_url.startswith(prefix), req.full_url
    got = h.header(req, hdr)
    assert got is not None and (want is None or got == want)
    assert h.header(req, "User-Agent") == "hotato-cloud"
    assert key not in detail


def test_amazon_connect_probe_is_signed_search(monkeypatch):
    seen = []
    h.install(monkeypatch, {"https://": {"Contacts": []}}, seen)
    assert cx.probe("amazon-connect", AWS_KEY)[0]
    req = seen[0]
    assert req.get_method() == "POST"
    auth = h.header(req, "Authorization")
    assert auth.startswith("AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/")
    assert "/eu-west-2/connect/aws4_request" in auth and "sekret" not in auth
    body = json.loads(req.data)
    assert body["InstanceId"] == "inst-9" and body["MaxResults"] == 1
    assert body["TimeRange"]["Type"] == "INITIATION_TIMESTAMP"


def test_genesys_probe_rejects_foreign_host():
    ok, detail = cx.probe("genesys", "cid:csec@api.evil.example.com")
    assert not ok and "GENESYS_API_HOST" in detail


@pytest.mark.parametrize("code,phrase", [(401, "rejected the key (HTTP 401)"),
                                         (403, "rejected the key (HTTP 403)"),
                                         (500, "answered HTTP 500")])
def test_probe_http_errors(monkeypatch, code, phrase):
    h.install(monkeypatch, {"https://": h.http_error("https://api.daily.co", code)})
    ok, detail = cx.probe("daily", "dy-k")
    assert not ok and detail == f"Daily / Pipecat Cloud {phrase}"


def test_probe_unreachable(monkeypatch):
    import urllib.error
    h.install(monkeypatch, {"https://": urllib.error.URLError("down")})
    assert cx.probe("kore", "p:k") == (False, "could not reach Kore.ai")


@pytest.mark.parametrize("provider,bad,shape", [
    ("plivo", "only-id", "AUTH_ID:AUTH_TOKEN"),
    ("plivo", ":tok", "AUTH_ID:AUTH_TOKEN"),
    ("genesys", "cid@api.mypurecloud.com", "CLIENT_ID:CLIENT_SECRET"),
    ("amazon-connect", "a:b:c", "ACCESS_KEY_ID:SECRET_ACCESS_KEY:REGION:INSTANCE_ID"),
    ("amazon-connect", "a:b::d", "ACCESS_KEY_ID:SECRET_ACCESS_KEY:REGION:INSTANCE_ID"),
    ("kore", "SECRETVALUE", "PROJECT_ID:API_KEY"),
    ("ultravox", "   ", "paste the API key"),
])
def test_split_key_errors_name_shape_not_value(provider, bad, shape):
    with pytest.raises(ValueError) as exc:
        cx.split_key(provider, bad)
    assert shape in str(exc.value)
    if bad.strip(":"):
        assert bad not in str(exc.value)
    ok, detail = cx.probe(provider, bad)  # a malformed key never reaches the network
    assert not ok and shape in detail


def test_split_key_fields():
    assert cx.split_key("genesys", "a:b") == {"client_id": "a", "client_secret": "b"}
    assert cx.split_key("genesys", "a:b@api.usw2.pure.cloud")["base_url"] == "api.usw2.pure.cloud"
    # an "@" inside the secret is part of the secret, not a host suffix
    assert cx.split_key("genesys", "a:p@ss") == {"client_id": "a", "client_secret": "p@ss"}
    assert cx.split_key("genesys", "a:p@ss@api.mypurecloud.ie") == {
        "client_id": "a", "client_secret": "p@ss", "base_url": "api.mypurecloud.ie"}


def test_genesys_secret_with_at_never_in_error(monkeypatch):
    seen = []
    h.install(monkeypatch, {"https://": {"access_token": "AT"}}, seen)
    ok, detail = cx.probe("genesys", "cid:top@secret.example")
    assert "top@secret" not in detail and "secret.example" not in detail
    assert seen[0].full_url.startswith("https://login.mypurecloud.com/")
    assert cx.split_key("amazon-connect", AWS_KEY) == {
        "access_key_id": "AKIDEXAMPLE", "secret_access_key": "sekret", "region": "eu-west-2",
        "instance_id": "inst-9"}
    assert cx.split_key("plivo", "id:to:ken") == {"auth_id": "id", "auth_token": "to:ken"}
    assert cx.split_key("bland", " k ") == {"api_key": "k"}


# ----------------------------------------------------------- settings page

def _cloud():
    for mod in ("fastapi", "sqlalchemy", "jinja2", "argon2", "cryptography", "httpx",
                "multipart"):
        pytest.importorskip(mod)
    from tests.test_cloud_app import Browser, make_app
    return Browser, make_app


def test_settings_lists_platforms_and_tests_a_multi_value_key():
    Browser, make_app = _cloud()
    seen = {}

    def fake_probe(provider, key):
        seen[provider] = key
        return True, f"{cx.PROVIDERS[provider]} answered HTTP 200"

    app = make_app(probe=fake_probe)
    b = Browser(app)
    pid = b.signup("plat@example.com")
    p = f"/p/{pid}"
    page = b.page(f"{p}/settings").text
    for p_id in CASES:
        assert re.search(rf'value="{re.escape(p_id)}"', page), p_id
    assert "Amazon Connect" in page and "PROJECT_ID:API_KEY" in page
    assert b.post(f"{p}/settings/connections",
                  {"provider": "amazon-connect", "api_key": AWS_KEY},
                  form_page=f"{p}/settings").status_code == 303
    page = b.page(f"{p}/settings").text
    assert "sekret" not in page
    assert b.post(f"{p}/settings/connections/amazon-connect/test",
                  form_page=f"{p}/settings").status_code == 303
    assert seen == {"amazon-connect": AWS_KEY}
    assert "sekret" not in b.page(f"{p}/settings").text
