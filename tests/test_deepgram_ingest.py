"""Deepgram Voice Agent import: the agent's own event log -> call record, the
two-channel WAV from one stereo file or two mono files, and ``hotato ingest
--stack deepgram`` end to end. Fully offline: Deepgram keeps no call history,
so nothing here (or in the code under test) makes a network call."""

import json
import urllib.request
from importlib import resources

import pytest

from hotato import cli
from hotato._engine.audio import read_wav, write_wav
from hotato.integrations import deepgram as dg

STEREO = str(resources.files("hotato").joinpath(
    "data", "audio", "01-hard-interruption.example.wav"))

EVENTS = [
    {"t_sec": 0.0, "message": {"type": "Welcome", "request_id": "req-123"}},
    {"t_sec": 0.1, "message": {"type": "SettingsApplied"}},
    {"t_sec": 1.0, "message": {"type": "UserStartedSpeaking"}},
    {"t_sec": 2.5, "message": {"type": "ConversationText", "role": "user",
                               "content": "Where is my order?"}},
    {"t_sec": 2.6, "message": {"type": "FunctionCallRequest", "functions": [
        {"id": "fc_1", "name": "lookup_order", "arguments": "{}"}]}},
    {"t_sec": 3.0, "message": {"type": "AgentStartedSpeaking", "total_latency": 0.45,
                               "tts_latency": 0.1, "ttt_latency": 0.35}},
    {"t_sec": 3.1, "message": {"type": "ConversationText", "role": "assistant",
                               "content": "It ships tomorrow."}},
    {"t_sec": 4.2, "message": {"type": "AgentAudioDone"}},
    {"t_sec": 4.5, "message": {"type": "Warning", "code": "W1",
                               "description": "slow"}},
]


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def refuse(*a, **k):  # pragma: no cover - reached only on a regression
        raise AssertionError("the Deepgram import must not touch the network")

    monkeypatch.setattr(urllib.request, "urlopen", refuse)


def _jsonl(tmp_path, entries, name="events.jsonl"):
    p = tmp_path / name
    p.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")
    return str(p)


# --- event log parsing ------------------------------------------------------

def test_jsonl_array_and_events_object_load_the_same(tmp_path):
    a, da = dg.load_event_log(_jsonl(tmp_path, EVENTS))
    arr = tmp_path / "events.json"
    arr.write_text(json.dumps(EVENTS), encoding="utf-8")
    b, _ = dg.load_event_log(str(arr))
    obj = tmp_path / "events.obj.json"
    obj.write_text(json.dumps({"events": EVENTS}), encoding="utf-8")
    c, _ = dg.load_event_log(str(obj))
    assert a == b == c == EVENTS
    assert da.startswith("sha256:") and len(da) == len("sha256:") + 64


def test_bad_lines_are_refused_with_their_line_number(tmp_path):
    p = tmp_path / "bad.jsonl"
    p.write_text('{"type": "Welcome"}\nnot json\n', encoding="utf-8")
    with pytest.raises(ValueError, match="line 2"):
        dg.load_event_log(str(p))
    q = tmp_path / "scalar.json"
    q.write_text("[1, 2]", encoding="utf-8")
    with pytest.raises(ValueError, match="entry 1"):
        dg.load_event_log(str(q))
    e = tmp_path / "empty.jsonl"
    e.write_text("  \n", encoding="utf-8")
    with pytest.raises(ValueError, match="empty"):
        dg.load_event_log(str(e))


def test_events_map_to_a_call_record(tmp_path):
    entries, digest = dg.load_event_log(_jsonl(tmp_path, EVENTS))
    rec = dg.call_record_from_events(entries, digest=digest)
    assert rec["schema"] == "hotato.call-record.v1"
    assert rec["stack"] == "deepgram"
    assert rec["call_id"] == "req-123"
    assert rec["authority"] == "client_event_log"
    assert rec["duration_sec"] == 4.5
    assert [(s["role"], s["text"], s["start"]) for s in rec["transcript"]["segments"]] == [
        ("caller", "Where is my order?", 2.5),
        ("agent", "It ships tomorrow.", 3.1),
    ]
    assert rec["tool_calls"] == [{"name": "lookup_order", "t_sec": 2.6, "id": "fc_1"}]
    assert rec["timing"]["user_started_speaking_sec"] == [1.0]
    assert rec["timing"]["agent_started_speaking"] == [
        {"t_sec": 3.0, "total_latency": 0.45, "tts_latency": 0.1, "ttt_latency": 0.35}]
    assert rec["timing"]["agent_audio_done_sec"] == [4.2]
    assert rec["provider"]["warnings"] == [{"t_sec": 4.5, "code": "W1",
                                            "description": "slow"}]
    assert "errors" not in rec["provider"]
    assert rec["provider"]["event_log_sha256"] == digest
    assert rec["provider"]["message_counts"]["ConversationText"] == 2


def test_absolute_timestamps_become_relative_and_unstamped_lines_stay_null():
    entries = [
        {"type": "Welcome", "request_id": "r", "timestamp": "2026-11-30T12:00:00Z"},
        {"type": "ConversationText", "role": "user", "content": "hi",
         "timestamp": "2026-11-30T12:00:02.500Z"},
        {"type": "ConversationText", "role": "assistant", "content": "hello"},
    ]
    rec = dg.call_record_from_events(entries)
    starts = [s["start"] for s in rec["transcript"]["segments"]]
    assert starts == [2.5, None]


def test_a_log_without_messages_is_refused_and_id_falls_back_to_digest():
    with pytest.raises(ValueError, match="no Deepgram Voice Agent messages"):
        dg.call_record_from_events([{"t_sec": 1, "note": "x"}])
    rec = dg.call_record_from_events([{"type": "SettingsApplied"}],
                                     digest="sha256:" + "ab" * 32)
    assert rec["call_id"] == "deepgram-" + "ab" * 8


# --- two-channel WAV --------------------------------------------------------

def test_two_mono_files_are_interleaved_caller_first(tmp_path):
    caller, agent = tmp_path / "c.wav", tmp_path / "a.wav"
    write_wav(str(caller), 8000, [[0.5] * 800])
    write_wav(str(agent), 8000, [[-0.5] * 400])
    out = dg.two_channel_wav(dest=str(tmp_path / "o.wav"), caller=str(caller),
                             agent=str(agent))
    sig = read_wav(out)
    assert sig.num_channels == 2 and sig.sample_rate == 8000
    assert len(sig.channels[0]) == len(sig.channels[1]) == 800
    assert sig.channels[0][0] > 0 > sig.channels[1][0]
    assert sig.channels[1][-1] == 0.0  # the shorter agent track is padded


def test_wav_shapes_that_cannot_be_scored_are_refused(tmp_path):
    mono = tmp_path / "m.wav"
    write_wav(str(mono), 8000, [[0.0] * 80])
    other_rate = tmp_path / "r.wav"
    write_wav(str(other_rate), 16000, [[0.0] * 80])
    dest = str(tmp_path / "o.wav")
    with pytest.raises(ValueError, match="not a 2-channel"):
        dg.two_channel_wav(dest=dest, stereo=str(mono))
    with pytest.raises(ValueError, match="Hz"):
        dg.two_channel_wav(dest=dest, caller=str(mono), agent=str(other_rate))
    with pytest.raises(ValueError, match="not both"):
        dg.two_channel_wav(dest=dest, stereo=STEREO, caller=str(mono))
    with pytest.raises(ValueError, match="needs the session audio"):
        dg.two_channel_wav(dest=dest, caller=str(mono))
    with pytest.raises(ValueError, match="channels"):
        dg.two_channel_wav(dest=dest, caller=STEREO, agent=str(mono))


# --- hotato ingest --stack deepgram -----------------------------------------

def test_cli_ingest_deepgram_keeps_wav_and_record(tmp_path, capsys):
    events = _jsonl(tmp_path, EVENTS)
    keep = tmp_path / "kept"
    rc = cli.main(["ingest", "--stack", "deepgram", "--event", events,
                   "--stereo", STEREO, "--keep", str(keep), "--format", "json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["call_record"]["call_id"] == "req-123"
    wav = keep / "deepgram__req-123.wav"
    record = keep / "deepgram__req-123.call.json"
    assert read_wav(str(wav)).num_channels == 2
    doc = json.loads(record.read_text(encoding="utf-8"))
    assert doc["audio"] == {"path": str(wav), "channels": "dual",
                            "caller_channel": 0, "agent_channel": 1}
    assert doc["transcript"]["segments"][0]["text"] == "Where is my order?"


def test_cli_ingest_deepgram_refuses_call_ids_and_a_missing_log(tmp_path, capsys):
    rc = cli.main(["ingest", "--stack", "deepgram", "--call-id", "x",
                   "--stereo", STEREO])
    assert rc == 2
    assert "no call ids" in capsys.readouterr().err
    rc = cli.main(["ingest", "--stack", "deepgram", "--stereo", STEREO])
    assert rc == 2
    assert "--event" in capsys.readouterr().err


def test_local_audio_flags_are_deepgram_only(tmp_path, capsys):
    rc = cli.main(["ingest", "--stack", "vapi", "--call-id", "x",
                   "--stereo", STEREO])
    assert rc == 2
    assert "deepgram only" in capsys.readouterr().err


def test_a_failed_import_leaves_no_temp_wav(tmp_path, monkeypatch):
    import tempfile

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    mono = tmp_path / "m.wav"
    write_wav(str(mono), 8000, [[0.0] * 80])
    events = _jsonl(tmp_path, EVENTS)
    with pytest.raises(ValueError, match="not a 2-channel"):
        dg.import_session(events, stereo=str(mono))
    assert not list(tmp_path.glob("hotato-deepgram-*"))
