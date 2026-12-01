"""Dialogflow CX pull: conversations list (regional host, create_time filter),
conversation -> call record, GCS audio export lookup, u-law decode. Offline."""

import array
import json
import sys
import wave

import pytest

from hotato import capture as cap
from hotato import dialogflow_cx_pull as dfx
from tests import _platform_http as h

AGENT = "projects/p1/locations/europe-west2/agents/a1"
CREDS = {"access_token": "ya29", "agent": AGENT, "audio_bucket": "my-export"}
CONV = {
    "name": f"{AGENT}/conversations/cv-1", "type": "AUDIO", "languageCode": "en",
    "startTime": "2026-11-30T10:00:00Z", "duration": "42.5s",
    "interactions": [
        {"createTime": "2026-11-30T10:00:05Z", "requestUtterances": "change my booking",
         "responseUtterances": "Sure, which date?"},
        {"createTime": "2026-11-30T10:00:01Z", "responseUtterances": "Hello"},
    ]}


def test_ulaw_decode_matches_g711():
    pcm = array.array("h")
    pcm.frombytes(dfx._ulaw_to_pcm16(bytes([0xFF, 0x7F, 0x00, 0x80])))
    if sys.byteorder == "big":
        pcm.byteswap()
    assert list(pcm) == [0, 0, -32124, 32124]


def test_regional_host_and_agent_validation():
    assert dfx.api_base(CREDS) == "https://europe-west2-dialogflow.googleapis.com/v3beta1"
    glob = dict(CREDS, agent="projects/p/locations/global/agents/a")
    assert dfx.api_base(glob) == "https://dialogflow.googleapis.com/v3beta1"
    with pytest.raises(ValueError, match="DIALOGFLOW_AGENT"):
        dfx.agent_name({"agent": "projects/p/agents/a"})


def test_list_pages_and_filters(monkeypatch):
    seen = []
    pages = ("seq", [
        {"conversations": [{"name": f"{AGENT}/conversations/c2",
                            "startTime": "2026-11-30T10:00:00Z"}], "nextPageToken": "T2"},
        {"conversations": [{"name": f"{AGENT}/conversations/c1",
                            "startTime": "2026-11-29T10:00:00Z"}]},
    ])
    h.install(monkeypatch, {"/conversations?": pages}, seen)
    items = cap.list_calls("dialogflow-cx", CREDS, since=1764000000.0, limit=5)
    assert [i["id"] for i in items] == ["c2", "c1"]
    assert "create_time" in seen[0].full_url and "pageToken=T2" in seen[1].full_url
    assert h.header(seen[0], "Authorization") == "Bearer ya29"


def test_call_record_orders_turns():
    rec = dfx.to_call_record(CONV)
    assert rec["call_id"] == "cv-1" and rec["duration_sec"] == 42.5
    assert [(s["role"], s["text"], s["start"]) for s in rec["transcript"]["segments"]] == [
        ("agent", "Hello", 1.0), ("caller", "change my booking", 5.0),
        ("agent", "Sure, which date?", 5.0)]


def test_pull_decodes_mulaw_export(monkeypatch, tmp_path):
    seen = []
    h.install(monkeypatch, {
        "/b/my-export/o?": {"items": [{"name": "cv-1/notes.txt"},
                                      {"name": "cv-1/recording_1.mulaw"}]},
        "/o/cv-1%2Frecording_1.mulaw?alt=media": bytes([0xFF, 0x80] * 800),
        "/conversations/cv-1": CONV,
    }, seen)
    res = cap.pull("dialogflow-cx", CREDS, out_dir=str(tmp_path / "o"), ids=["cv-1"],
                   allow_mono=True)
    assert res["pulled"] and not res["skipped"]
    with wave.open(res["pulled"][0]["path"]) as w:
        assert (w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()) == \
            (1, 2, 8000, 1600)
    assert "prefix=cv-1%2F" in [r for r in seen if "/b/my-export/o?" in r.full_url][0].full_url
    rec = json.load(open(res["pulled"][0]["record"]))
    assert len(rec["transcript"]["segments"]) == 3


def test_no_export_is_clear(monkeypatch, tmp_path):
    h.install(monkeypatch, {"/b/my-export/o?": {"items": [{"name": "cv-1/a.ogg"}]}})
    with pytest.raises(ValueError, match="OGG"):
        dfx.fetch("cv-1", CREDS, str(tmp_path / "x.wav"))
    with pytest.raises(ValueError, match="DIALOGFLOW_AUDIO_BUCKET"):
        dfx.fetch("cv-1", dict(CREDS, audio_bucket=""), str(tmp_path / "x.wav"))
