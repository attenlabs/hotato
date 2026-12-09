"""Genesys Cloud pull: client-credentials token, analytics conversation query,
recording mediaUri download, region host allowlist. Offline."""

import base64
import json
from urllib.parse import urlparse

import pytest

from hotato import capture as cap
from hotato import genesys_pull as gp
from tests import _platform_http as h

CREDS = {"client_id": "cid", "client_secret": "csec", "base_url": "https://api.mypurecloud.ie"}


@pytest.fixture(autouse=True)
def _no_token_cache():
    gp._TOKENS.clear()
    yield
    gp._TOKENS.clear()


def test_token_then_query(monkeypatch):
    seen = []
    h.install(monkeypatch, {
        "login.mypurecloud.ie/oauth/token": {"access_token": "AT", "expires_in": 3600},
        "/api/v2/analytics/conversations/details/query": {"conversations": [
            {"conversationId": "g1", "conversationStart": "2026-11-30T10:00:00.000Z"},
            {"conversationId": "g2", "conversationStart": "2026-11-30T09:00:00.000Z"}]},
    }, seen)
    items = cap.list_calls("genesys", CREDS, limit=10)
    assert [i["id"] for i in items] == ["g1", "g2"]
    tok, query = seen[0], seen[1]
    assert h.header(tok, "Authorization") == "Basic " + base64.b64encode(b"cid:csec").decode()
    assert tok.data == b"grant_type=client_credentials"
    body = json.loads(query.data)
    assert body["paging"] == {"pageSize": 10, "pageNumber": 1} and "/" in body["interval"]
    assert body["orderBy"] == "conversationStart"
    assert h.header(query, "Authorization") == "Bearer AT"
    # token is cached across calls
    cap.list_calls("genesys", CREDS, limit=1)
    assert sum("oauth/token" in r.full_url for r in seen) == 1


def test_pages_keep_one_page_size(monkeypatch):
    seen = []

    def page(n):
        return {"conversations": [{"conversationId": f"g{n}-{i}"} for i in range(100)]}

    h.install(monkeypatch, {"oauth/token": {"access_token": "AT"},
                            "/details/query": ("seq", [page(1), page(2)])}, seen)
    items = cap.list_calls("genesys", CREDS, limit=150)
    assert len(items) == 150 and len({i["id"] for i in items}) == 150
    bodies = [json.loads(r.data) for r in seen if "/details/query" in r.full_url]
    assert [b["paging"] for b in bodies] == [{"pageSize": 100, "pageNumber": 1},
                                             {"pageSize": 100, "pageNumber": 2}]


def test_changed_secret_gets_new_token(monkeypatch):
    seen = []
    h.install(monkeypatch, {"oauth/token": {"access_token": "AT"},
                            "/details/query": {"conversations": []}}, seen)
    cap.list_calls("genesys", CREDS, limit=1)
    cap.list_calls("genesys", dict(CREDS, client_secret="rotated"), limit=1)
    assert sum("oauth/token" in r.full_url for r in seen) == 2


def test_fetch_media_uri(monkeypatch, tmp_path):
    seen = []
    wav = h.wav_bytes(tmp_path, channels=2)
    h.install(monkeypatch, {
        "oauth/token": {"access_token": "AT"},
        "/api/v2/conversations/g1/recordings": [
            {"id": "s1", "media": "screen", "mediaUris": {"0": {"mediaUri": "https://x/screen"}}},
            {"id": "a1", "media": "audio", "fileState": "AVAILABLE",
             "mediaUris": {"0": {"mediaUri": "https://media.example.com/a1.wav"}}}],
        "media.example.com/a1.wav": wav,
    }, seen)
    res = cap.pull("genesys", CREDS, out_dir=str(tmp_path / "o"), ids=["g1"], allow_mono=True)
    assert res["pulled"] and not res["skipped"]
    rec_req = [r for r in seen if "/recordings" in r.full_url][0]
    assert "formatId=WAV" in rec_req.full_url
    media = [r for r in seen if urlparse(r.full_url).hostname == "media.example.com"][0]
    assert h.header(media, "Authorization") is None


def test_pending_recording_is_skip_with_reason(monkeypatch, tmp_path):
    h.install(monkeypatch, {
        "oauth/token": {"access_token": "AT"},
        "/recordings": [{"id": "a1", "media": "audio", "fileState": "UPLOADING"}],
    })
    res = cap.pull("genesys", CREDS, out_dir=str(tmp_path), ids=["g1"], allow_mono=True)
    assert not res["pulled"] and "UPLOADING" in res["skipped"][0]["reason"]


@pytest.mark.parametrize("host", ["https://evil.example.com", "http://api.mypurecloud.com",
                                  "https://login.mypurecloud.com",
                                  "https://api.mypurecloud.com.evil.io",
                                  "https://api.mypurecloud.com:8443"])
def test_host_allowlist(host):
    with pytest.raises(ValueError, match="GENESYS_API_HOST"):
        gp.api_host({"base_url": host})


def test_host_default_and_bare():
    assert gp.api_host({}) == "https://api.mypurecloud.com"
    assert gp.api_host({"base_url": "api.usw2.pure.cloud"}) == "https://api.usw2.pure.cloud"
