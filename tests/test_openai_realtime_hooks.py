"""Realtime live hooks: OpenAI/xAI, Gemini Live and Deepgram messages -> a
two-channel session on one timeline, playback flush on interruption, transcript
and tool calls in the call record, offline replay of a JSONL log."""

import array
import base64
import json
import math
import os
import sys

import pytest

from hotato import realtime_hooks as rh

RATE = 8000


def tone(seconds, rate=RATE, amp=8000, freq=440.0):
    a = array.array("h", (int(amp * math.sin(2 * math.pi * freq * i / rate))
                          for i in range(int(seconds * rate))))
    if sys.byteorder == "big":
        a.byteswap()
    return a.tobytes()


def b64(raw):
    return base64.b64encode(raw).decode()


def openai_log():
    """Caller speaks 0-1 s; agent audio (2 s) arrives in one burst at 1.3 s;
    the caller barges in at 2.5 s, so playback stops there."""
    lines = [{"dir": "server", "t_sec": 0.0,
              "event": {"type": "session.created", "session": {"id": "sess_1"}}},
             {"dir": "client", "t_sec": 0.0,
              "event": {"type": "session.update", "session": {"audio": {
                  "input": {"format": {"type": "audio/pcm", "rate": RATE}},
                  "output": {"format": {"type": "audio/pcm", "rate": RATE}}}}}}]
    for i in range(10):
        lines.append({"dir": "client", "t_sec": i / 10,
                      "event": {"type": "input_audio_buffer.append", "audio": b64(tone(0.1))}})
    lines += [
        {"dir": "server", "t_sec": 0.1, "event": {"type": "input_audio_buffer.speech_started",
                                                  "item_id": "u1", "audio_start_ms": 100}},
        {"dir": "server", "t_sec": 1.1, "event": {
            "type": "conversation.item.input_audio_transcription.completed",
            "item_id": "u1", "transcript": "cancel my order"}},
    ]
    for _ in range(4):
        lines.append({"dir": "server", "t_sec": 1.3, "event": {
            "type": "response.output_audio.delta", "item_id": "a1",
            "delta": b64(tone(0.5, freq=300.0))}})
    lines += [
        {"dir": "server", "t_sec": 1.4, "event": {
            "type": "response.function_call_arguments.done", "name": "cancel_order",
            "call_id": "call_9", "arguments": "{\"order\": \"secret-123\"}"}},
        {"dir": "server", "t_sec": 1.5, "event": {
            "type": "response.output_audio_transcript.done", "item_id": "a1",
            "transcript": "Your order is cancelled."}},
        {"dir": "server", "t_sec": 2.5, "event": {"type": "input_audio_buffer.speech_started",
                                                  "item_id": "u2"}},
    ]
    for i in range(5):
        lines.append({"dir": "client", "t_sec": 2.5 + i / 10,
                      "event": {"type": "input_audio_buffer.append", "audio": b64(tone(0.1))}})
    return lines


def test_unknown_protocol():
    with pytest.raises(ValueError, match="openai-realtime"):
        rh.RealtimeRecorder("nope")


def test_openai_queue_flush_and_record(tmp_path):
    rec = rh.replay("openai-realtime", [json.dumps(x) for x in openai_log()],
                    out_dir=str(tmp_path), label="s1", sample_rate=RATE)
    assert rec.report is not None and rec.run_dir == str(tmp_path / "s1")
    # agent queued from 1.3 s, flushed at the 2.5 s barge-in
    assert rec._agent.end_sec == pytest.approx(2.5, abs=0.01)
    assert rec._caller.end_sec == pytest.approx(3.0, abs=0.01)
    for name in ("session.wav", "events.jsonl", "session.call.json", "turn-taking.json",
                 "summary.txt"):
        assert os.path.exists(os.path.join(rec.run_dir, name)), name
    call = json.load(open(os.path.join(rec.run_dir, "session.call.json")))
    assert call["call_id"] == "sess_1" and call["audio"]["channels"] == "dual"
    assert [(s["role"], s["text"], s["start"]) for s in call["transcript"]["segments"]] == [
        ("caller", "cancel my order", 0.1), ("agent", "Your order is cancelled.", 1.3)]
    assert call["tool_calls"] == [{"name": "cancel_order", "t_sec": 1.4, "id": "call_9"}]
    raw = open(os.path.join(rec.run_dir, "events.jsonl")).read()
    assert "secret-123" not in raw and "agent_playback_flushed" in raw


def test_truncate_cuts_at_played_position():
    rec = rh.RealtimeRecorder("xai-realtime", sample_rate=RATE)
    rec.server_event({"type": "response.audio.delta", "item_id": "a1",
                      "delta": b64(tone(2.0, rate=24000))}, t_sec=1.0)
    rec.client_event({"type": "conversation.item.truncate", "item_id": "a1",
                      "audio_end_ms": 600}, t_sec=1.7)
    assert rec._agent.end_sec == pytest.approx(1.6, abs=0.01)
    assert rec.events[-1]["event"] == "agent_item_truncated"


def test_late_deltas_of_interrupted_item_are_dropped():
    rec = rh.RealtimeRecorder("openai-realtime", sample_rate=RATE)
    rec.server_event({"type": "response.output_audio.delta", "item_id": "a1",
                      "delta": b64(tone(1.0, rate=24000))}, t_sec=1.0)
    rec.server_event({"type": "input_audio_buffer.speech_started", "item_id": "u2"}, t_sec=1.5)
    rec.server_event({"type": "response.output_audio.delta", "item_id": "a1",
                      "delta": b64(tone(1.0, rate=24000))}, t_sec=1.6)  # in flight
    assert rec._agent.end_sec == pytest.approx(1.5, abs=0.01)
    rec.server_event({"type": "response.output_audio.delta", "item_id": "a2",
                      "delta": b64(tone(0.5, rate=24000))}, t_sec=3.0)  # the next answer
    assert rec._agent.end_sec == pytest.approx(3.5, abs=0.01)


def test_truncated_item_late_deltas_dropped():
    rec = rh.RealtimeRecorder("openai-realtime", sample_rate=RATE)
    rec.server_event({"type": "response.audio.delta", "item_id": "a1",
                      "delta": b64(tone(1.0, rate=24000))}, t_sec=0.0)
    rec.client_event({"type": "conversation.item.truncate", "item_id": "a1",
                      "audio_end_ms": 400}, t_sec=0.4)
    rec.server_event({"type": "response.audio.delta", "item_id": "a1",
                      "delta": b64(tone(1.0, rate=24000))}, t_sec=0.5)
    assert rec._agent.end_sec == pytest.approx(0.4, abs=0.01)


def _ulaw_encode(sample):
    """Reference G.711 u-law encoder (ITU), for the decode round trip."""
    sign = 0x80 if sample < 0 else 0
    s = min(abs(sample), 32635) + 0x84
    exp = 7
    while exp > 0 and not s & (0x4000 >> (7 - exp)):
        exp -= 1
    mant = (s >> (exp + 3)) & 0x0F
    return ~(sign | (exp << 4) | mant) & 0xFF


def test_g711_formats_decoded_ga_and_legacy():
    assert list(rh._pcm16(rh._to_pcm16(bytes([0xFF, 0x00, 0x80]), "pcmu"))) == [0, -32124, 32124]
    assert rh._to_pcm16(b"\x01\x02", "pcm16") == b"\x01\x02"
    assert rh._ALAW[0xD5] == 8 and rh._ALAW[0x55] == -8 and rh._ALAW[0x2A] == -32256
    for s in (0, 100, -100, 1000, -5000, 30000):
        assert abs(rh._ULAW[_ulaw_encode(s)] - s) <= max(16, abs(s) // 16)

    ga = rh.RealtimeRecorder("openai-realtime", sample_rate=RATE)
    ga.client_event({"type": "session.update", "session": {"audio": {
        "input": {"format": {"type": "audio/pcmu"}},
        "output": {"format": {"type": "audio/pcma"}}}}}, t_sec=0.0)
    assert (ga.input_codec, ga.input_rate, ga.output_codec, ga.output_rate) == \
        ("pcmu", 8000, "pcma", 8000)
    ga.client_event({"type": "input_audio_buffer.append",
                     "audio": b64(bytes([0x80]) * 8000)}, t_sec=0.0)  # 1 s at 8 kHz
    assert ga._caller.end_sec == pytest.approx(1.0, abs=0.01)
    assert max(ga._caller.samples) == 32124

    legacy = rh.RealtimeRecorder("xai-realtime", sample_rate=RATE)
    legacy.server_event({"type": "session.created", "session": {
        "id": "s", "input_audio_format": "g711_ulaw", "output_audio_format": "pcm16"}},
        t_sec=0.0)
    assert (legacy.input_codec, legacy.input_rate) == ("pcmu", 8000)
    assert (legacy.output_codec, legacy.output_rate) == ("pcm16", 24000)


def test_exact_tap_is_not_queued():
    rec = rh.RealtimeRecorder("openai-realtime", sample_rate=RATE)
    rec.agent_audio(tone(1.0), RATE, t_sec=0.0)
    rec.agent_audio(tone(0.5), RATE, t_sec=0.2, queued=False)
    assert rec._agent.end_sec == pytest.approx(1.0, abs=0.01)
    rec.agent_audio(tone(0.5), RATE, t_sec=0.2)  # queued: after what is already there
    assert rec._agent.end_sec == pytest.approx(1.5, abs=0.01)


def test_gemini_live_rates_interrupt_and_fragments(tmp_path):
    lines = [{"dir": "client", "t_sec": i / 10, "event": {"realtimeInput": {"audio": {
        "data": b64(tone(0.1, rate=16000)), "mimeType": "audio/pcm;rate=16000"}}}}
        for i in range(8)]
    lines += [
        {"dir": "server", "t_sec": 0.3, "event": {"serverContent": {
            "inputTranscription": {"text": "what's "}}}},
        {"dir": "server", "t_sec": 0.6, "event": {"serverContent": {
            "inputTranscription": {"text": "the weather"}}}},
        {"dir": "server", "t_sec": 1.0, "event": {"serverContent": {"modelTurn": {"parts": [
            {"inlineData": {"mimeType": "audio/pcm;rate=24000",
                            "data": b64(tone(1.5, rate=24000, freq=300.0))}},
            {"inlineData": {"mimeType": "image/png", "data": b64(b"x" * 10)}}]},
            "outputTranscription": {"text": "Sunny "}}}},
        {"dir": "server", "t_sec": 1.1, "event": {"serverContent": {
            "outputTranscription": {"text": "today"}}}},
        {"dir": "server", "t_sec": 1.2, "event": {"toolCall": {"functionCalls": [
            {"name": "get_weather", "id": "fc1", "args": {"city": "x"}}]}}},
        {"dir": "server", "t_sec": 1.8, "event": {"serverContent": {"interrupted": True}}},
        {"dir": "server", "t_sec": 1.9, "event": {"serverContent": {"turnComplete": True}}},
    ]
    lines += [{"dir": "client", "t_sec": 1.8 + i / 10, "event": {"realtimeInput": {
        "mediaChunks": [{"data": b64(tone(0.1, rate=16000)), "mimeType": "audio/pcm;rate=16000"}]}}}
        for i in range(4)]
    rec = rh.replay("gemini-live", lines, out_dir=str(tmp_path), label="g", sample_rate=RATE)
    assert rec._agent.end_sec == pytest.approx(1.8, abs=0.01)
    segs = [(s["role"], s["text"], s["start"]) for s in rec.segments]
    assert segs == [("caller", "what's the weather", 0.3), ("agent", "Sunny today", 1.0)]
    assert rec.tool_calls[0]["name"] == "get_weather"
    assert all("_open" not in s for s in rec.segments)


def test_deepgram_binary_audio_and_events(tmp_path):
    lines = [
        {"dir": "client", "t_sec": 0.0, "event": {"type": "Settings", "audio": {
            "input": {"encoding": "linear16", "sample_rate": RATE},
            "output": {"encoding": "linear16", "sample_rate": RATE}}}},
        {"dir": "server", "t_sec": 0.0, "event": {"type": "Welcome", "request_id": "rq-1"}},
        {"dir": "client", "t_sec": 0.0, "audio_b64": b64(tone(1.0)), "sample_rate": RATE},
        {"dir": "server", "t_sec": 1.2, "event": {"type": "AgentStartedSpeaking",
                                                  "total_latency": 0.4}},
        {"dir": "server", "t_sec": 1.2, "audio_b64": b64(tone(1.0, freq=300.0))},
        {"dir": "server", "t_sec": 1.3, "event": {"type": "ConversationText",
                                                  "role": "assistant", "content": "Hello there"}},
        {"dir": "server", "t_sec": 1.4, "event": {"type": "FunctionCallRequest", "functions": [
            {"id": "f1", "name": "lookup", "arguments": "{}", "client_side": True}]}},
        {"dir": "server", "t_sec": 1.7, "event": {"type": "UserStartedSpeaking"}},
        {"dir": "client", "t_sec": 1.7, "audio_b64": b64(tone(0.5))},
    ]
    rec = rh.replay("deepgram", lines, out_dir=str(tmp_path), label="d", sample_rate=RATE)
    assert rec.session_id == "rq-1"
    assert rec._agent.end_sec == pytest.approx(1.7, abs=0.01)
    assert rec.segments == [{"role": "agent", "text": "Hello there", "start": 1.2, "end": None}]
    assert rec.tool_calls == [{"name": "lookup", "t_sec": 1.4, "id": "f1"}]


def test_no_agent_audio_raises_but_keeps_record(tmp_path):
    rec = rh.RealtimeRecorder("openai-realtime", out_dir=str(tmp_path), label="x",
                              sample_rate=RATE)
    rec.client_event({"type": "input_audio_buffer.append", "audio": b64(tone(0.5, rate=24000))},
                     t_sec=0.0)
    with pytest.raises(RuntimeError, match="no agent audio"):
        rec.finish()
    assert os.path.exists(tmp_path / "x" / "session.call.json")
    with pytest.raises(RuntimeError):
        rec.finish()  # the first error, again


def test_include_content_false_and_bad_messages(tmp_path):
    rec = rh.RealtimeRecorder("openai-realtime", sample_rate=RATE, include_content=False)
    rec.server_event("not json", t_sec=0.0)
    rec.server_event(b'["a list"]', t_sec=0.0)
    rec.server_event({"type": "response.audio_transcript.done", "transcript": "private"},
                     t_sec=0.5)
    assert rec.segments[0]["text"] is None
    assert "private" not in json.dumps(rec.events)


def test_max_events_counts_drops():
    rec = rh.RealtimeRecorder("deepgram", max_events=2)
    for i in range(5):
        rec.server_event({"type": "AgentAudioDone"}, t_sec=float(i))
    assert len(rec.events) == 2 and rec.dropped_events == 3
