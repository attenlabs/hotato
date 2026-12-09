"""Daily / Pipecat Cloud pull: recordings list, access-link download (M4A
named by content), raw-tracks refusal, WebVTT transcript record. Offline."""

import json
from urllib.parse import urlparse

import pytest

from hotato import capture as cap
from hotato import daily_pull as dp
from tests import _platform_http as h

M4A = b"\x00\x00\x00\x20ftypM4A \x00\x00\x00\x00" + b"\x00" * 64
VTT = (b"WEBVTT\n\n1\n00:00:01.000 --> 00:00:02.500\n<v Agent>Hello there</v>\n\n"
       b"00:00:03.000 --> 00:00:04.250\n<v Caller>Hi\nI need help</v>\n\n")


def test_list_pages_with_starting_after(monkeypatch):
    seen = []
    h.install(monkeypatch, {
        "starting_after=r2": {"total_count": 3, "data": [{"id": "r3", "start_ts": 1700000000}]},
        "/recordings?limit": {"total_count": 3, "data": [
            {"id": "r1", "start_ts": 1700000200, "room_name": "bot-room"},
            {"id": "r2", "start_ts": 1700000100}]},
    }, seen)
    items = cap.list_calls("daily", {"api_key": "dk"}, limit=3)
    assert [i["id"] for i in items] == ["r1", "r2", "r3"]
    assert items[0]["agent_id"] == "bot-room"
    assert all(h.header(r, "Authorization") == "Bearer dk" for r in seen)


def test_fetch_downloads_presigned_without_key_and_names_m4a(monkeypatch, tmp_path):
    seen = []
    h.install(monkeypatch, {
        "/recordings/r1/access-link": {"download_link": "https://cdn.example.com/r1.mp4?sig=1",
                                       "expires": 1700003600},
        "/recordings/r1": {"id": "r1", "room_name": "bot-room", "duration": 33,
                           "status": "finished", "start_ts": 1700000000, "tracks": None,
                           "mtgSessionId": "mtg-1"},
        "cdn.example.com/r1.mp4": M4A,
        "/transcript?mtgSessionId=mtg-1": {"data": [{"transcriptId": "t1", "status": "t_finished",
                                                     "isVttAvailable": True}]},
        "/transcript/t1/access-link": {"transcriptId": "t1",
                                       "link": "https://cdn.example.com/t1.vtt"},
        "cdn.example.com/t1.vtt": VTT,
    }, seen)
    res = cap.pull("daily", {"api_key": "dk"}, out_dir=str(tmp_path), ids=["r1"],
                   allow_mono=True)
    entry = res["pulled"][0]
    assert entry["path"].endswith(".m4a")
    cdn = [r for r in seen if urlparse(r.full_url).hostname == "cdn.example.com"]
    assert cdn and all(h.header(r, "Authorization") is None for r in cdn)
    rec = json.load(open(entry["record"]))
    assert rec["agent_id"] == "bot-room" and rec["duration_sec"] == 33.0
    assert rec["transcript"]["segments"] == [
        {"role": None, "text": "Hello there", "start": 1.0, "end": 2.5},
        {"role": None, "text": "Hi I need help", "start": 3.0, "end": 4.25}]


def test_raw_tracks_recording_refused_with_reason(monkeypatch, tmp_path):
    h.install(monkeypatch, {"/recordings/r9": {"id": "r9", "tracks": [
        {"size": 10, "type": "audio", "s3key": "a.webm"}]}})
    with pytest.raises(ValueError, match="raw-tracks"):
        dp.fetch("r9", {"api_key": "dk"}, str(tmp_path / "x.wav"))


def test_parse_vtt_hours_and_tags():
    segs = dp.parse_vtt("WEBVTT\n\n01:00:00.500 --> 01:00:01.000\n<b>hey</b>\n")
    assert segs == [{"role": None, "text": "hey", "start": 3600.5, "end": 3601.0}]
