"""Kore.ai pull: conversation history deduplicated by session, mixed recording
file fetched without the key, transcript turns -> call record. Offline."""

import json

import pytest

from hotato import capture as cap
from hotato import kore_pull as kp
from tests import _platform_http as h

CREDS = {"api_key": "kk", "project_id": "proj-1"}


def test_list_dedupes_sessions_and_pages(monkeypatch):
    seen = []
    pages = ("seq", [
        {"messages": [{"sessionId": "s1", "createdAt": "2026-11-30T10:00:05Z"},
                      {"sessionId": "s1", "createdAt": "2026-11-30T10:00:00Z"},
                      {"sessionId": "s2", "createdAt": "2026-11-30T09:00:00Z"}],
         "hasMore": True, "nextCursor": "C2"},
        {"messages": [{"sessionId": "s3", "createdAt": "2026-11-29T09:00:00Z"}],
         "hasMore": False},
    ])
    h.install(monkeypatch, {"/conversation-history?": pages}, seen)
    items = cap.list_calls("kore", CREDS, limit=10)
    assert [i["id"] for i in items] == ["s1", "s2", "s3"]
    assert items[0]["created"] == cap._as_epoch("2026-11-30T10:00:00Z")
    assert "channel=voice" in seen[0].full_url and "cursor=C2" in seen[1].full_url
    assert all(h.header(r, "x-api-key") == "kk" and h.header(r, "Authorization") is None
               for r in seen)


def test_pick_file_prefers_mixed():
    doc = {"data": {"recordings": [{"files": [
        {"channel": "caller", "url": "https://m/c"}, {"channel": "mixed", "url": "https://m/x"}]}]}}
    assert kp.pick_file(doc)["url"] == "https://m/x"
    with pytest.raises(ValueError, match="no downloadable"):
        kp.pick_file({"data": {"recordings": [{"files": [{"url": ""}]}]}})


def test_pull_file_without_key_and_record(monkeypatch, tmp_path):
    seen = []
    h.install(monkeypatch, {
        "/sessions/s1/recordings": {"data": {"recordings": [{"files": [
            {"channel": "mixed", "url": "https://media.kore.example/f.wav?tok=1"}]}]}},
        "media.kore.example/f.wav": h.wav_bytes(tmp_path, channels=1),
        "/sessions/s1/transcript": {"data": {"turns": [
            {"role": "assistant", "timestamp": "2026-11-30T10:00:00Z", "content": "Hi"},
            {"role": "user", "timestamp": "2026-11-30T10:00:03.5Z", "content": "Refund"},
            {"role": "system", "timestamp": "2026-11-30T10:00:04Z", "content": "x"}],
            "hasMore": False}},
    }, seen)
    res = cap.pull("kore", CREDS, out_dir=str(tmp_path / "o"), ids=["s1"], allow_mono=True)
    assert res["pulled"] and not res["skipped"]
    media = [r for r in seen if "media.kore.example" in r.full_url][0]
    assert h.header(media, "x-api-key") is None
    rec = json.load(open(res["pulled"][0]["record"]))
    assert [(s["role"], s["start"]) for s in rec["transcript"]["segments"]] == [
        ("agent", 0.0), ("caller", 3.5)]


@pytest.mark.parametrize("base", ["http://agents.kore.ai", "https://agents.kore.ai/api",
                                  "ftp://x"])
def test_base_must_be_https_host(base):
    with pytest.raises(ValueError, match="KORE_BASE_URL"):
        kp._base({"base_url": base})


def test_project_required():
    with pytest.raises(ValueError, match="KORE_PROJECT_ID"):
        kp._project({})
