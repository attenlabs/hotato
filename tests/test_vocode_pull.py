"""Vocode pull: list pages, MP3 recording download, transcript record. Offline."""

import json

import pytest

from hotato import capture as cap
from hotato import vocode_pull as vc
from tests import _platform_http as h

MP3 = b"ID3\x03\x00\x00\x00\x00\x00\x00" + b"\x00" * 64


def test_list_pages_until_has_more_false(monkeypatch):
    seen = []
    h.install(monkeypatch, {
        "page=1": {"items": [{"id": "v1", "start_time": "2026-11-30T09:00:00Z"}],
                   "page": 1, "size": 1, "has_more": True, "total": 2},
        "page=2": {"items": [{"id": "v2", "start_time": "2026-11-29T09:00:00Z"}],
                   "page": 2, "size": 1, "has_more": False, "total": 2},
    }, seen)
    items = cap.list_calls("vocode", {"api_key": "vk"}, limit=5)
    assert [i["id"] for i in items] == ["v1", "v2"]
    assert all(h.header(r, "Authorization") == "Bearer vk" for r in seen)
    # one page size for every page, so page 2 is rows 6-10, not a re-read
    assert all("size=5" in r.full_url for r in seen)


def test_list_over_one_page_keeps_size_and_trims(monkeypatch):
    seen = []

    def page(n):
        return {"items": [{"id": f"v{n}-{i}"} for i in range(100)], "has_more": True}

    h.install(monkeypatch, {"page=1&": page(1), "page=2&": page(2)}, seen)
    items = cap.list_calls("vocode", {"api_key": "vk"}, limit=150)
    assert len(items) == 150 and len({i["id"] for i in items}) == 150
    assert all("size=100" in r.full_url for r in seen) and len(seen) == 2


def test_fetch_names_mp3_and_writes_record(monkeypatch, tmp_path):
    h.install(monkeypatch, {
        "/v1/calls/recording?id=v1": MP3,
        "/v1/calls?id=v1": {"id": "v1", "status": "ended", "transcript": "BOT: hi\nHUMAN: hello",
                            "start_time": "2026-11-30T09:00:00Z",
                            "end_time": "2026-11-30T09:00:42Z", "recording_available": True},
    })
    res = cap.pull("vocode", {"api_key": "vk"}, out_dir=str(tmp_path), ids=["v1"],
                   allow_mono=True)
    entry = res["pulled"][0]
    assert entry["path"].endswith(".mp3")
    rec = json.load(open(entry["record"]))
    assert rec["status"] == "ended" and rec["duration_sec"] == 42.0
    assert rec["transcript"]["segments"] == [
        {"role": None, "text": "BOT: hi\nHUMAN: hello", "start": None, "end": None}]


def test_record_requires_id():
    with pytest.raises(ValueError):
        vc.to_call_record({"status": "ended"})


def test_bad_list_payload(monkeypatch):
    h.install(monkeypatch, {"api.vocode.dev": [1, 2]})
    with pytest.raises(ValueError, match="items"):
        cap.list_calls("vocode", {"api_key": "k"}, limit=1)
