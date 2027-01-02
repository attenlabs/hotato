"""Plivo pull: Recording list (20 per page, add_time filter), recording download
with Basic auth kept on Plivo's API origin only. Offline."""

import base64

import pytest

from hotato import capture as cap
from tests import _platform_http as h

CREDS = {"auth_id": "MAXXXX", "auth_token": "tok"}
BASIC = "Basic " + base64.b64encode(b"MAXXXX:tok").decode()


def test_list_pages_by_offset_and_filters_add_time(monkeypatch):
    seen = []
    page1 = {"meta": {"limit": 20, "offset": 0, "total_count": 21, "next": "/next"},
             "objects": [{"recording_id": f"r{i}", "add_time": "2026-11-30 10:00:00"}
                         for i in range(20)]}
    page2 = {"meta": {"limit": 20, "offset": 20, "total_count": 21, "next": None},
             "objects": [{"recording_id": "r20", "add_time": "2026-11-29 10:00:00+00:00"}]}
    h.install(monkeypatch, {"offset=20": page2, "offset=0": page1}, seen)
    items = cap.list_calls("plivo", CREDS, since=1.0, limit=30)
    assert len(items) == 21 and items[-1]["id"] == "r20"
    assert "/v1/Account/MAXXXX/Recording/" in seen[0].full_url
    assert "add_time__gte=" in seen[0].full_url and "limit=20" in seen[0].full_url
    assert all(h.header(r, "Authorization") == BASIC for r in seen)


def test_fetch_keeps_credentials_off_other_hosts(monkeypatch, tmp_path):
    seen = []
    wav = h.wav_bytes(tmp_path, channels=2)
    h.install(monkeypatch, {
        "/Recording/r1/": {"recording_id": "r1", "recording_format": "wav",
                           "recording_url": "https://media.plivo.example/r1.wav"},
        "media.plivo.example/r1.wav": wav,
    }, seen)
    res = cap.pull("plivo", CREDS, out_dir=str(tmp_path / "o"), ids=["r1"], allow_mono=True)
    assert res["pulled"] and res["pulled"][0]["path"].endswith(".wav")
    media = [r for r in seen if "media.plivo.example" in r.full_url]
    assert media and h.header(media[0], "Authorization") is None
    assert "record" not in res["pulled"][0]


def test_missing_creds_message(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("PLIVO_AUTH_ID", raising=False)
    monkeypatch.delenv("PLIVO_AUTH_TOKEN", raising=False)
    with pytest.raises(ValueError) as exc:
        cap.resolve_creds("plivo")
    msg = str(exc.value)
    assert "PLIVO_AUTH_ID" in msg and "PLIVO_AUTH_TOKEN" in msg and "hotato connect plivo" in msg
    assert "--auth-id" not in msg  # no such CLI flag: name the env var only
