"""ElevenLabs Agents pull: conversation list paging and agent filter, the
call-record mapping (transcript + metadata), MP3 naming, and the record file
``pull`` writes beside each audio file. Fully offline: ``urllib.request.urlopen``
is replaced by a URL-substring router, so nothing reaches ElevenLabs."""

import io
import json
import os
import urllib.error
import urllib.request
from urllib.parse import parse_qs, urlparse

import pytest

from hotato import capture as cap
from hotato import cli
from hotato._engine.audio import write_wav
from hotato.integrations import call_record as cr
from hotato.integrations import elevenlabs as el


class _Resp:
    def __init__(self, data):
        self._data = data

    def read(self, size=-1):
        return self._data if size is None or size < 0 else self._data[:size]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _install(monkeypatch, route, seen):
    """``route(url) -> bytes | Exception``; every request is appended to seen."""

    def fake_urlopen(req, timeout=None):
        seen.append(req)
        payload = route(req.full_url)
        if isinstance(payload, Exception):
            raise payload
        return _Resp(payload)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)


def _http(code):
    return urllib.error.HTTPError("https://x.test", code, "err", None,
                                  io.BytesIO(b"nope"))


def _q(url):
    return {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("HOTATO_HOME", str(tmp_path / "home"))
    for var in ("ELEVENLABS_API_KEY", "ELEVENLABS_AGENT_ID", "HOTATO_ALLOW_MONO"):
        monkeypatch.delenv(var, raising=False)


CONVERSATION = {
    "conversation_id": "conv_1",
    "agent_id": "agent_A",
    "status": "done",
    "transcript": [
        {"role": "agent", "message": "Hi, how can I help?", "time_in_call_secs": 0},
        {"role": "user", "message": "I need a refund", "time_in_call_secs": 3.5},
        {"role": "agent", "message": None, "time_in_call_secs": 5,
         "tool_calls": [{"tool_name": "lookup_order", "request_id": "tc_1"}]},
        {"role": "agent", "message": "Done, refunded.", "time_in_call_secs": 7.25},
    ],
    "metadata": {"start_time_unix_secs": 1_780_000_000, "call_duration_secs": 42,
                 "termination_reason": "end_call tool"},
    "analysis": {"call_successful": "success"},
}


# --- list: pagination + agent filter ----------------------------------------

def test_list_follows_next_cursor_and_filters_by_agent(monkeypatch):
    pages = {
        None: {"conversations": [{"conversation_id": "c1", "agent_id": "agent_A",
                                  "start_time_unix_secs": 1_780_000_100}],
               "has_more": True, "next_cursor": "cur2"},
        "cur2": {"conversations": [{"conversation_id": "c2", "agent_id": "agent_A",
                                    "start_time_unix_secs": 1_780_000_000}],
                 "has_more": False, "next_cursor": None},
    }
    seen = []
    _install(monkeypatch, lambda url: json.dumps(pages[_q(url).get("cursor")]).encode(),
             seen)
    items = cap.list_calls("elevenlabs", {"api_key": "k", "agent_id": "agent_A"},
                           limit=50)
    assert [it["id"] for it in items] == ["c1", "c2"]
    assert len(seen) == 2
    assert all(_q(r.full_url)["agent_id"] == "agent_A" for r in seen)
    assert _q(seen[1].full_url)["cursor"] == "cur2"
    assert seen[0].get_header("Xi-api-key") == "k"


def test_list_without_agent_sends_no_agent_filter_and_stops_at_limit(monkeypatch):
    page = {"conversations": [{"conversation_id": f"c{i}"} for i in range(3)],
            "has_more": True, "next_cursor": "more"}
    seen = []
    _install(monkeypatch, lambda url: json.dumps(page).encode(), seen)
    items = cap.list_calls("elevenlabs", {"api_key": "k"}, limit=3)
    assert len(items) == 3
    assert len(seen) == 1  # the limit was reached on page one
    assert "agent_id" not in _q(seen[0].full_url)
    assert _q(seen[0].full_url)["page_size"] == "3"


# --- the call record --------------------------------------------------------

def test_conversation_maps_to_call_record():
    rec = el.conversation_to_call_record(CONVERSATION, audio_path="/x/a.mp3")
    assert rec["schema"] == cr.CALL_RECORD_SCHEMA == "hotato.call-record.v1"
    assert rec["stack"] == "elevenlabs"
    assert rec["call_id"] == "conv_1" and rec["agent_id"] == "agent_A"
    assert rec["status"] == "done"
    assert rec["authority"] == "provider_reported"
    assert rec["started_at"] == "2026-05-28T20:26:40Z"
    assert rec["duration_sec"] == 42
    assert rec["audio"] == {"path": "/x/a.mp3", "channels": "mono",
                            "caller_channel": None, "agent_channel": None}
    segs = rec["transcript"]["segments"]
    assert [(s["role"], s["text"], s["start"]) for s in segs] == [
        ("agent", "Hi, how can I help?", 0),
        ("caller", "I need a refund", 3.5),
        ("agent", "Done, refunded.", 7.25),
    ]
    assert all(s["end"] is None for s in segs)
    assert rec["tool_calls"] == [{"name": "lookup_order", "t_sec": 5, "id": "tc_1"}]
    assert rec["provider"] == {"termination_reason": "end_call tool",
                               "call_successful": "success"}


def test_conversation_without_id_is_refused():
    with pytest.raises(ValueError, match="conversation_id"):
        el.conversation_to_call_record({"transcript": []})
    with pytest.raises(ValueError):
        el.conversation_to_call_record(["not", "an", "object"])


def test_record_path_sits_beside_the_audio():
    assert cr.record_path_for("/calls/elevenlabs__c1.mp3") == "/calls/elevenlabs__c1.call.json"


# --- audio naming -----------------------------------------------------------

MP3_BYTES = b"ID3\x04\x00\x00\x00\x00\x00\x00" + b"\xff\xfb\x90\x00" * 64


def test_mp3_audio_is_renamed_to_mp3(tmp_path, monkeypatch):
    _install(monkeypatch, lambda url: MP3_BYTES, [])
    out = cap.capture_elevenlabs(conversation_id="c1", api_key="k",
                                 out_path=str(tmp_path / "c1.wav"))
    assert out == str(tmp_path / "c1.mp3")
    assert (tmp_path / "c1.mp3").read_bytes() == MP3_BYTES
    assert not (tmp_path / "c1.wav").exists()


def test_wav_audio_keeps_its_name(tmp_path, monkeypatch):
    p = tmp_path / "m.wav"
    write_wav(str(p), 8000, [[0.0] * 800])
    wav = p.read_bytes()
    _install(monkeypatch, lambda url: wav, [])
    out = cap.capture_elevenlabs(conversation_id="c1", api_key="k",
                                 out_path=str(tmp_path / "c1.wav"))
    assert out == str(tmp_path / "c1.wav")


def test_conversation_id_is_path_quoted(tmp_path, monkeypatch):
    seen = []
    _install(monkeypatch, lambda url: MP3_BYTES, seen)
    cap.capture_elevenlabs(conversation_id="a/../b", api_key="k",
                           out_path=str(tmp_path / "o.wav"))
    assert "/conversations/a%2F..%2Fb/audio" in seen[0].full_url


# --- pull writes the record file --------------------------------------------

def _pull_routes(details_error=None):
    def route(url):
        path = urlparse(url).path
        if path.endswith("/v1/convai/conversations"):
            return json.dumps({"conversations": [
                {"conversation_id": "conv_1", "agent_id": "agent_A"}],
                "has_more": False}).encode()
        if path.endswith("/conv_1/audio"):
            return MP3_BYTES
        if path.endswith("/conversations/conv_1"):
            return details_error or json.dumps(CONVERSATION).encode()
        raise AssertionError(f"unexpected URL fetched offline: {url}")
    return route


def test_cli_pull_writes_audio_and_call_record(tmp_path, monkeypatch, capsys):
    seen = []
    _install(monkeypatch, _pull_routes(), seen)
    out_dir = tmp_path / "calls"
    rc = cli.main(["pull", "--stack", "elevenlabs", "--api-key", "k",
                   "--agent-id", "agent_A", "--allow-mono",
                   "--out", str(out_dir), "--format", "json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    entry = payload["pulled"][0]
    assert entry["path"].endswith(".mp3") and os.path.exists(entry["path"])
    record = json.loads(open(entry["record"], encoding="utf-8").read())
    assert record["call_id"] == "conv_1"
    assert record["audio"]["path"] == entry["path"]
    assert record["transcript"]["segments"][1]["text"] == "I need a refund"
    assert _q(seen[0].full_url)["agent_id"] == "agent_A"


def test_pull_keeps_the_audio_when_the_record_fetch_fails(tmp_path, monkeypatch):
    _install(monkeypatch, _pull_routes(details_error=_http(500)), [])
    result = cap.pull("elevenlabs", {"api_key": "k"}, out_dir=str(tmp_path / "d"),
                      allow_mono=True)
    entry = result["pulled"][0]
    assert os.path.exists(entry["path"])
    assert "record" not in entry
    assert entry["record_error"]


def test_connect_elevenlabs_401_is_refused_and_not_stored(monkeypatch, capsys):
    from hotato import connections

    _install(monkeypatch, lambda url: _http(401), [])
    rc = cli.main(["connect", "elevenlabs", "--api-key", "bad"])
    assert rc == 2
    assert not os.path.exists(connections.connections_path())
