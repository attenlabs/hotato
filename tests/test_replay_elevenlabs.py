"""``--agent elevenlabs:<agentId>`` (docs/REPLAY.md, "ElevenLabs Agents (hosted)").

Everything runs against a stand-in on 127.0.0.1: an HTTP server for the signed-URL
request and a WebSocket server that plays a scripted agent in the documented
message shapes. No request leaves this machine and no key is real.

The stand-in is driven by the caller's frame count (one ``user_audio_chunk`` is
one 20 ms step), never by the wall clock, so a slow runner does not move it.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import socket
import struct
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from hotato import cli
from hotato import replay as _replay
from hotato import replay_elevenlabs as _el
from hotato import replay_hosted as _hosted
from hotato import websocket_transport as _ws

from ._hang import guarded
from ._one import only
from .test_replay_vapi import (
    ASSISTANT,
    SR,
    FakeVapi,
    _failure_clock,
    _recv_frame,
    _send_frame,
    _write_pin,
)

AGENT = "agent_0123456789abcdef"
KEY = "xi-test-key-not-real"
_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
TOKEN = "signed-token-not-real"


@pytest.fixture(scope="module")
def pinned(tmp_path_factory):
    d = tmp_path_factory.mktemp("pinned-el")
    wav = _write_pin(d / "incident.wav")
    out = d / "contracts"
    assert cli.main(["contract", "create", "--stereo", wav, "--id", "barge-el-001",
                     "--onset", "0.8", "--expect", "yield", "--out", str(out)]) == 0
    return out


# --- independent codecs (not hotato's) --------------------------------------------------

def _ulaw_enc(s):
    s = max(-32635, min(32635, s))
    sign = 0x80 if s < 0 else 0
    s = abs(s) + 0x84
    exp = 7
    while exp > 0 and not s & (0x80 << exp):
        exp -= 1
    return ~(sign | (exp << 4) | ((s >> (exp + 3)) & 0x0F)) & 0xFF


def _ulaw_dec(u):
    u = ~u & 0xFF
    t = (((u & 0x0F) << 3) + 0x84) << ((u & 0x70) >> 4)
    return (0x84 - t) if u & 0x80 else (t - 0x84)


def _tone(start, n, rate):
    return [int(0.35 * 32767 * math.sin(2 * math.pi * 330.0 * (start + i) / rate)) for i in range(n)]


def _encode(samples, fmt):
    if fmt.startswith("ulaw"):
        return bytes(_ulaw_enc(s) for s in samples)
    return struct.pack(f"<{len(samples)}h", *samples)


def _decode(raw, fmt):
    if fmt.startswith("ulaw"):
        return [_ulaw_dec(b) for b in raw]
    return list(struct.unpack(f"<{len(raw) // 2}h", raw))


def _rate(fmt):
    return int(fmt.split("_")[1])


class FakeEleven:
    """mode: fixed (yields when the caller speaks, sends an interruption),
    buggy (never yields), burst (the whole sentence at once, then an
    interruption), late (an interruption followed by stale audio with ids below
    it), reuse (an interruption followed by audio that reuses its id), greeting
    (five chunks right after the metadata, then never yields), queued (a
    queue_status and nothing else), mute (connects, sends no audio), drop (closes 0.3 s in),
    nometa (connects and says nothing),
    ping (pings at step 5 and records the pong)."""

    def __init__(self, mode, *, out_fmt="pcm_16000", in_fmt="pcm_16000", http_status=200):
        self.mode, self.out_fmt, self.in_fmt = mode, out_fmt, in_fmt
        self.http_status = http_status
        self.requests = []     # (path, query agent_id, xi-api-key)
        self.status_gets = 0
        self.pongs = []
        self.first_messages = []   # the type (or "audio") of what the caller sent, in order
        self.close_seen = threading.Event()
        self.closed = 0
        self.received = bytearray()   # the caller's audio as pcm16 at the input rate
        self.chunks = 0
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(4)
        self.ws_port = self.sock.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _json(self, code, doc):
                raw = json.dumps(doc).encode()
                self.send_response(code)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                if self.path.startswith("/v1/convai/conversations/"):
                    fake.status_gets += 1
                    return self._json(200, {"status": "failed", "metadata": {
                        "termination_reason": "stand-in-test"}})
                fake.requests.append((self.path, self.headers.get("xi-api-key")))
                if fake.http_status != 200:
                    return self._json(fake.http_status, {"detail": {"message": "Unknown agent"}})
                self._json(200, {"signed_url": f"ws://127.0.0.1:{fake.ws_port}"
                                               f"/v1/convai/conversation?agent_id={AGENT}&token={TOKEN}"})

        self.http = HTTPServer(("127.0.0.1", 0), H)
        self.base = f"http://127.0.0.1:{self.http.server_address[1]}"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    talks = staticmethod(FakeVapi.talks)

    def close(self):
        self.http.shutdown()
        self.sock.close()

    def _accept(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._session, args=(conn,), daemon=True).start()

    def _session(self, conn):
        try:
            head = b""
            while b"\r\n\r\n" not in head:
                part = conn.recv(4096)
                if not part:
                    return
                head += part
            key = [ln.split(b":", 1)[1].strip() for ln in head.split(b"\r\n")
                   if ln.lower().startswith(b"sec-websocket-key")][0]
            acc = base64.b64encode(hashlib.sha1(key + _GUID.encode()).digest())
            conn.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                         b"Connection: Upgrade\r\nSec-WebSocket-Accept: " + acc + b"\r\n\r\n")
            self._talk(conn)
        except (ConnectionError, OSError):
            pass
        finally:
            conn.close()

    def _talk(self, conn):
        orate = _rate(self.out_fmt)
        per = orate // 50  # one 20 ms agent chunk
        st = {"heard": 0, "yielded": False, "k": 0, "id": 0, "sent": 0}

        def send(doc):
            _send_frame(conn, 0x1, json.dumps(doc).encode())

        def audio(samples, eid=None):
            if eid is None:
                st["id"] += 1
                eid = st["id"]
            send({"type": "audio", "audio_event": {
                "audio_base_64": base64.b64encode(_encode(samples, self.out_fmt)).decode(),
                "event_id": eid}})

        def chunk(j):
            return _tone(j * per, per, orate)

        def speak(k):
            if self.mode == "burst" and k == 10:
                for j in range(80):
                    audio(chunk(j))
            elif self.mode in ("fixed", "buggy", "late", "ping", "reuse", "greeting") \
                    and self.talks(k, st["yielded"]):
                audio(chunk(k - 10))

        # Do not pipeline metadata with the upgrade: wait for the client hello.
        op, data = _recv_frame(conn)
        if op != 0x1:
            return
        self.first_messages.append(json.loads(data).get("type"))
        if self.mode == "queued":
            send({"type": "queue_status", "queue_status_event": {"status": "waiting"}})
        if self.mode not in ("nometa", "queued"):
            send({"type": "conversation_initiation_metadata", "conversation_initiation_metadata_event": {
                "conversation_id": "conv_0000aaaabbbb",
                "agent_output_audio_format": self.out_fmt,
                "user_input_audio_format": self.in_fmt}})
        if self.mode == "greeting":
            for j in range(5):
                audio(chunk(j))
        while True:
            op, data = _recv_frame(conn)
            if op == 0x8:
                self.closed += 1
                self.close_seen.set()
                return
            if op != 0x1:
                continue
            doc = json.loads(data)
            if doc.get("type") == "pong":
                self.pongs.append(doc)
                continue
            self.first_messages.append(doc.get("type") or ("audio" if "user_audio_chunk" in doc else "?"))
            if "user_audio_chunk" not in doc:
                continue
            pcm = _decode(base64.b64decode(doc["user_audio_chunk"]), self.in_fmt)
            self.chunks += 1
            self.received += struct.pack(f"<{len(pcm)}h", *pcm)
            if self.mode == "drop" and st["k"] == 15:
                return
            speak(st["k"])
            if self.mode == "ping" and st["k"] == 5:
                send({"type": "ping", "ping_event": {"event_id": 77, "ping_ms": 10}})
            st["k"] += 1
            rms = math.sqrt(sum(x * x for x in pcm) / max(1, len(pcm)))
            st["heard"] = st["heard"] + 1 if rms > 1000 else 0
            if self.mode in ("fixed", "burst", "late", "ping", "reuse") and st["heard"] >= 3 \
                    and not st["yielded"]:
                st["yielded"] = True
                cut = st["id"]
                send({"type": "interruption", "interruption_event": {"event_id": cut}})
                if self.mode == "late":
                    for stale in range(cut - 2, cut):  # ids below the interruption
                        audio(chunk(stale), eid=stale)
                if self.mode == "reuse":
                    for j in range(25):  # the reply reuses the interruption's id
                        audio(chunk(j), eid=cut)


@pytest.fixture
def el_env(monkeypatch, tmp_path):
    monkeypatch.setenv("ELEVENLABS_API_KEY", KEY)
    monkeypatch.setenv("HOTATO_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("HOTATO_ELEVENLABS_REGION", raising=False)
    monkeypatch.setattr(_el, "_MAX_LATE_SEC", 30.0)  # a busy test machine is not under test
    made = []

    def start(mode, **kw):
        fake = FakeEleven(mode, **kw)
        made.append(fake)
        monkeypatch.setenv("HOTATO_ELEVENLABS_API_BASE", fake.base)
        return fake

    yield start
    for f in made:
        f.close()


def _assert_closed(fake):
    assert fake.close_seen.wait(120), "hang guard: no ElevenLabs close frame"
    assert fake.closed == 1


def _verify(pinned, tmp_path, *extra):
    return cli.main(["contract", "verify", str(pinned), "--replay", "--agent", f"elevenlabs:{AGENT}",
                     "--replay-out", str(tmp_path / "out"), "--format", "json", *extra])


def _result(capsys):
    return json.loads(capsys.readouterr().out)


# --- the full flow --------------------------------------------------------------------------

def test_fixed_agent_goes_green_and_records_provenance(pinned, tmp_path, el_env, capsys):
    fake = el_env("fixed")
    assert _verify(pinned, tmp_path) == 0
    doc = _result(capsys)
    rec = doc["results"][0]["replay"]
    assert rec["provider"] == "elevenlabs" and rec["transport"] == "elevenlabs.websocket"
    assert rec["elevenlabs_conversation_id"] == "conv_0000aaaabbbb" and rec["agent_id"] == AGENT
    assert rec["caller_side"] == "pinned_recording" and rec["agent_audio_changed"] is True
    assert rec["interruptions"] == 1
    assert "conversation_initiation_metadata" in [e["type"] for e in rec["events"]]
    assert doc["replay"]["target_kind"] == "elevenlabs" and doc["replay"]["pace"] == "realtime"
    # the documented request, with the key in xi-api-key only
    assert fake.requests == [(f"/v1/convai/conversation/get-signed-url?agent_id={AGENT}", KEY)]
    _assert_closed(fake)  # the conversation was ended by closing the socket
    assert len(fake.received) == 2 * SR * 2  # the whole 2.0 s pin, 16 kHz s16le
    dumped = json.dumps(doc)
    assert KEY not in dumped and TOKEN not in dumped


def test_the_new_recording_keeps_the_pinned_caller_and_a_fresh_agent(pinned, tmp_path, el_env, capsys):
    el_env("fixed")
    assert _verify(pinned, tmp_path) == 0
    rec = _result(capsys)["results"][0]["replay"]
    src = _replay.read_caller_channel(str(pinned / "barge-el-001.hotato" / "audio" / "event.wav"))
    out = _replay.read_caller_channel(str(tmp_path / "out" / "barge-el-001.wav"))
    assert out["caller"] == src["caller"]
    assert rec["caller_pcm_sha256"] == hashlib.sha256(src["caller"]).hexdigest()
    ag = struct.unpack(f"<{len(out['agent']) // 2}h", out["agent"])
    loud = [i for i, x in enumerate(ag) if abs(x) > 3000]
    assert 0.15 * SR <= loud[0] <= 0.45 * SR
    assert loud[-1] < 1.2 * SR


def test_buggy_agent_stays_red(pinned, tmp_path, el_env, capsys):
    el_env("buggy")
    assert _verify(pinned, tmp_path) == 1
    assert _result(capsys)["results"][0]["passed"] is False


def test_an_interruption_drops_audio_the_server_sent_ahead(pinned, tmp_path, el_env, capsys):
    el_env("burst")
    assert _verify(pinned, tmp_path) == 0
    assert _result(capsys)["results"][0]["replay"]["interruptions"] == 1


def test_audio_below_the_interruption_id_is_dropped_when_it_arrives_late(
        pinned, tmp_path, el_env, capsys):
    el_env("late")
    assert _verify(pinned, tmp_path) == 0
    rec = _result(capsys)["results"][0]["replay"]
    assert rec["audio_dropped_by_event_id"] == 2
    out = _replay.read_caller_channel(str(tmp_path / "out" / "barge-el-001.wav"))
    ag = struct.unpack(f"<{len(out['agent']) // 2}h", out["agent"])
    assert max(abs(x) for x in ag[int(1.1 * SR):]) < 100  # nothing after the yield


def test_a_reply_that_reuses_the_interruption_id_is_kept_and_recorded(
        pinned, tmp_path, el_env, capsys):
    """ElevenLabs' published client plays audio whose id equals the interruption's."""
    el_env("reuse")
    _verify(pinned, tmp_path)
    rec = _result(capsys)["results"][0]["replay"]
    assert rec["audio_dropped_by_event_id"] == 0
    out = _replay.read_caller_channel(str(tmp_path / "out" / "barge-el-001.wav"))
    ag = struct.unpack(f"<{len(out['agent']) // 2}h", out["agent"])
    assert max(abs(x) for x in ag[int(1.0 * SR):int(1.3 * SR)]) > 3000  # the reply is in the recording


def test_a_socket_that_dies_as_it_opens_is_one_unscorable_contract(
        pinned, tmp_path, el_env, capsys, monkeypatch, full_errors):
    """The first message is sent before any audio: its failure must not abort the run."""
    el_env("mute")
    real = _ws.WebSocketClient.send_text

    def broken(self, text):
        if "conversation_initiation_client_data" in text:
            raise BrokenPipeError(32, "Broken pipe")
        return real(self, text)

    monkeypatch.setattr(_ws.WebSocketClient, "send_text", broken)
    assert _verify(pinned, tmp_path) == 1
    r = _result(capsys)["results"][0]
    assert r["passed"] is False and r["scorable"] is False
    assert "failed as it opened" in full_errors[0]


def test_a_ping_is_answered_with_its_own_event_id(pinned, tmp_path, el_env, capsys):
    fake = el_env("ping")
    assert _verify(pinned, tmp_path) == 0
    assert fake.pongs == [{"type": "pong", "event_id": 77}]
    assert _result(capsys)["results"][0]["replay"]["pings_answered"] == 1


# --- agent audio formats ----------------------------------------------------------------------

@pytest.mark.parametrize("out_fmt,in_fmt", [
    ("pcm_24000", "pcm_16000"), ("pcm_22050", "pcm_44100"), ("ulaw_8000", "ulaw_8000"),
    ("pcm_8000", "pcm_48000")])
def test_other_documented_formats_are_handled(pinned, tmp_path, el_env, capsys, out_fmt, in_fmt):
    fake = el_env("fixed", out_fmt=out_fmt, in_fmt=in_fmt)
    assert _verify(pinned, tmp_path) == 0
    rec = _result(capsys)["results"][0]["replay"]
    assert rec["audio_format"]["format"] == out_fmt and rec["caller_input_format"] == in_fmt
    assert rec["audio_format"]["sample_rate"] == _rate(out_fmt)
    # the caller is sent in the agent's input format: the whole 2.0 s at that rate
    assert len(fake.received) == 2 * _rate(in_fmt) * 2
    out = _replay.read_caller_channel(str(tmp_path / "out" / "barge-el-001.wav"))
    ag = struct.unpack(f"<{len(out['agent']) // 2}h", out["agent"])
    assert max(abs(x) for x in ag) > 3000  # the agent's tone survived the format


@pytest.mark.parametrize("bad", ["mp3_44100", "pcm_96000", "alaw_8000"])
def test_an_unknown_agent_format_is_refused_with_its_name(pinned, tmp_path, el_env, capsys, bad, full_errors):
    fake = el_env("fixed", out_fmt=bad)
    assert _verify(pinned, tmp_path) == 1
    r = _result(capsys)["results"][0]
    assert r["scorable"] is False and bad in full_errors[0]
    assert "does not handle" in full_errors[0] or "not handle" in full_errors[0]
    _assert_closed(fake)  # the conversation is still ended


# --- one budget for the whole run -----------------------------------------------------------

def _ab(pinned, tmp_path, cap, a, b):
    return cli.main(["ab", "--contracts", str(pinned), "--agent-a", a, "--agent-b", b,
                     "--replay-allow-remote", "--variants", "1", "--replay-max-calls", str(cap),
                     "--out", str(tmp_path / "ab")])


def test_prove_cap_covers_pinned_calls_and_variants_together(pinned, tmp_path, el_env, capsys):
    fake = el_env("fixed")
    rc = cli.main(["prove", "--contracts", str(pinned), "--replay-agent", f"elevenlabs:{AGENT}",
                   "--replay-allow-remote", "--replay-out", str(tmp_path / "r"),
                   "--variants", "1", "--replay-max-calls", "1", "--out", str(tmp_path / "proof")])
    assert rc == 2 and fake.requests == []
    assert "would place 2 ElevenLabs calls" in capsys.readouterr().err


def test_ab_places_exactly_the_calls_it_states(pinned, tmp_path, el_env, capsys):
    fake = el_env("fixed")
    spec = f"elevenlabs:{AGENT}"
    assert _ab(pinned, tmp_path, 4, spec, spec) in (0, 1)
    err = capsys.readouterr().err
    assert len(fake.requests) == 4
    assert "places 4 ElevenLabs calls" in err and err.count("this run places") == 1


def test_an_ab_mixing_both_vendors_counts_every_call_under_one_cap(
        pinned, tmp_path, el_env, monkeypatch, capsys):
    el = el_env("fixed")
    vapi = FakeVapi("fixed")
    try:
        monkeypatch.setenv("VAPI_API_KEY", "vapi-key-not-real")
        monkeypatch.setenv("HOTATO_VAPI_API_BASE", vapi.base)
        from hotato import replay_vapi as _vapi
        monkeypatch.setattr(_vapi, "_MAX_LATE_SEC", 30.0)
        a, b = f"vapi:{ASSISTANT}", f"elevenlabs:{AGENT}"
        # 1 contract x (1 pinned + 1 variant) x 2 agents = 4 calls: a cap of 3 refuses, before any call
        assert _ab(pinned, tmp_path, 3, a, b) == 2
        err = capsys.readouterr().err
        assert "would place 4 Vapi and ElevenLabs calls" in err
        assert vapi.calls == [] and el.requests == []
        # a cap of 4 allows it, and exactly the stated number of calls is placed
        assert _ab(pinned, tmp_path, 4, a, b) in (0, 1)
        err = capsys.readouterr().err
        assert "places 4 Vapi and ElevenLabs calls" in err and err.count("this run places") == 1
        assert len(vapi.calls) == 2 and len(el.requests) == 2
    finally:
        vapi.close()


def test_call_count_is_printed_before_the_call(pinned, tmp_path, el_env, capsys):
    el_env("fixed")
    assert _verify(pinned, tmp_path) == 0
    assert "this run places 1 ElevenLabs call (cap 20, --replay-max-calls)" in capsys.readouterr().err


def test_cap_refuses_before_any_call(pinned, tmp_path, el_env, capsys):
    import shutil
    fake = el_env("fixed")
    both = tmp_path / "two"
    both.mkdir()
    src = pinned / "barge-el-001.hotato"
    shutil.copytree(src, both / "a.hotato")
    shutil.copytree(src, both / "b.hotato")
    rc = cli.main(["contract", "verify", str(both), "--replay", "--agent", f"elevenlabs:{AGENT}",
                   "--replay-max-calls", "1", "--replay-out", str(tmp_path / "o")])
    assert rc == 2
    assert "would place 2 ElevenLabs calls, more than --replay-max-calls 1" in capsys.readouterr().err
    assert fake.requests == []


def test_budget_names_vendors_once_and_marks_paid_for_either():
    lines = []
    live_v = {"kind": "vapi", "paid_calls": True}
    local_e = {"kind": "elevenlabs", "paid_calls": False}
    _hosted.check_call_budget(local_e, 2, None, echo=lines.append, kinds=["elevenlabs", "vapi", "vapi"],
                              paid=any(t["paid_calls"] for t in (live_v, local_e)))
    assert lines == ["hotato: this run places 2 paid ElevenLabs and Vapi calls (cap 20, --replay-max-calls)"]


# --- refusals before any request -----------------------------------------------------------------

def test_refused_without_allow_remote_before_any_request(pinned, tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("HOTATO_ELEVENLABS_API_BASE", raising=False)
    monkeypatch.setenv("ELEVENLABS_API_KEY", KEY)
    rc = cli.main(["contract", "verify", str(pinned), "--replay", "--agent", f"elevenlabs:{AGENT}",
                   "--replay-out", str(tmp_path / "o")])
    assert rc == 2
    assert "--replay-allow-remote" in capsys.readouterr().err


def test_missing_key_is_one_clear_line(tmp_path, monkeypatch):
    monkeypatch.delenv("ELEVENLABS_API_KEY", raising=False)
    monkeypatch.setenv("HOTATO_HOME", str(tmp_path / "empty"))
    with pytest.raises(ValueError, match="no ElevenLabs API key") as e:
        _replay.parse_target(f"elevenlabs:{AGENT}", allow_remote=True)
    assert "\n" not in str(e.value)


def test_key_from_stored_connection(tmp_path, monkeypatch):
    from hotato import connections
    monkeypatch.delenv("ELEVENLABS_API_KEY", raising=False)
    monkeypatch.delenv("HOTATO_ELEVENLABS_API_BASE", raising=False)
    monkeypatch.setenv("HOTATO_HOME", str(tmp_path / "h"))
    connections.save("elevenlabs", {"api_key": "stored-key-not-real"})
    t = _replay.parse_target(f"elevenlabs:{AGENT}", allow_remote=True)
    assert t["kind"] == "elevenlabs" and t["api_base"] == "https://api.elevenlabs.io"
    assert "stored-key" not in json.dumps(t)


@pytest.mark.parametrize("bad", ["elevenlabs:", "elevenlabs:short", "elevenlabs:has space-in-it",
                                 "elevenlabs:../../etc/passwd"])
def test_bad_agent_id(bad, monkeypatch):
    monkeypatch.setenv("ELEVENLABS_API_KEY", "k")
    with pytest.raises(ValueError, match="agent id"):
        _replay.parse_target(bad, allow_remote=True)


def test_base_override_is_loopback_only(monkeypatch):
    monkeypatch.setenv("ELEVENLABS_API_KEY", "k")
    for evil in ("https://evil.example.com", "http://127.0.0.1.example.com"):
        monkeypatch.setenv("HOTATO_ELEVENLABS_API_BASE", evil)
        with pytest.raises(ValueError, match="local test servers only"):
            _replay.parse_target(f"elevenlabs:{AGENT}", allow_remote=True)


def test_live_target_is_remote_and_paid_and_regions_are_only_the_documented_ones(monkeypatch):
    monkeypatch.setenv("ELEVENLABS_API_KEY", "k")
    monkeypatch.delenv("HOTATO_ELEVENLABS_API_BASE", raising=False)
    t = _replay.parse_target(f"elevenlabs:{AGENT}", allow_remote=True)
    assert t["allow_remote"] and t["paid_calls"] and t["api_base"] == "https://api.elevenlabs.io"
    monkeypatch.setenv("HOTATO_ELEVENLABS_REGION", "eu")
    t = _replay.parse_target(f"elevenlabs:{AGENT}", allow_remote=True)
    assert t["api_base"] == "https://api.eu.residency.elevenlabs.io"
    monkeypatch.setenv("HOTATO_ELEVENLABS_REGION", "evil.example.com")
    with pytest.raises(ValueError, match="regions ElevenLabs documents"):
        _replay.parse_target(f"elevenlabs:{AGENT}", allow_remote=True)


def test_socket_url_must_stay_on_the_api_host():
    base = "https://api.elevenlabs.io"
    good = "wss://api.elevenlabs.io/v1/convai/conversation?agent_id=a&token=t"
    for bad in ("wss://evil.example.com/v1/convai/conversation?token=t",
                "ws://api.elevenlabs.io/v1/convai/conversation?token=t",
                "wss://api.elevenlabs.io:8443/v1/convai/conversation?token=t",
                "wss://api.elevenlabs.io/elsewhere?token=t",
                "wss://user:pw@api.elevenlabs.io/v1/convai/conversation"):
        with pytest.raises(_replay.ReplayError, match="ElevenLabs returned a socket URL") as e:
            _el._check_socket_url(bad, base, False)
        assert "token=t" not in str(e.value)
    assert _el._check_socket_url(good, base, False) == good


def test_mcp_treats_an_elevenlabs_target_as_remote():
    from hotato import mcp_tools
    assert not mcp_tools.is_loopback_url(mcp_tools._hosts_in("url", f"elevenlabs:{AGENT}")[0])


def test_redirects_are_never_followed():
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(1)
    hits = []

    def serve():
        c, _ = srv.accept()
        hits.append(c.recv(4096))
        c.sendall(b"HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1:1/x\r\nContent-Length: 0\r\n\r\n")
        c.close()

    threading.Thread(target=serve, daemon=True).start()
    with pytest.raises(_replay.ReplayError, match="redirect"):
        _el._http_json("GET", f"http://127.0.0.1:{srv.getsockname()[1]}/v1/x", KEY, None, 5)
    srv.close()
    assert len(hits) == 1


# --- errors become a not-scorable result, never a hang or a pass --------------------------------------

def test_http_error_from_the_signed_url_request(pinned, tmp_path, el_env, capsys, full_errors):
    el_env("fixed", http_status=401)
    assert _verify(pinned, tmp_path) == 1
    r = _result(capsys)["results"][0]
    assert r["passed"] is False and r["scorable"] is False
    assert "HTTP 401" in full_errors[0] and "Unknown agent" in full_errors[0]


def test_socket_drop_mid_call(pinned, tmp_path, el_env, capsys, monkeypatch, full_errors):
    waits = _failure_clock(monkeypatch, _el, drop=True)
    fake = el_env("drop")
    assert guarded(_verify, pinned, tmp_path) == 1
    assert len(waits) == 16
    assert fake.chunks == 16
    r = _result(capsys)["results"][0]
    assert r["scorable"] is False
    assert "before the caller audio ended" in full_errors[0] \
        or "mid-call" in full_errors[0]
    assert "stand-in-test" in full_errors[0]  # ElevenLabs' own record, looked up once
    assert fake.status_gets == 1
    assert TOKEN not in json.dumps(r) + full_errors[0] and KEY not in json.dumps(r) + full_errors[0]


def _expire_metadata(monkeypatch, *, queued=False):
    # First clock read starts the metadata window. Advance past its end
    # only after the queue event, when present, reached the real reader.
    seen = threading.Event()
    note = _hosted.CallSession.note
    now = 1000.0
    started = False

    def record(session, kind):
        note(session, kind)
        if kind == "queue_status":
            seen.set()

    def clock():
        nonlocal started, now
        if started:
            if queued:
                assert seen.wait(120), "hang guard: no queue notification"
            now = 2000.0
        started = True
        return now

    def connect(url, **kwargs):
        return _ws.connect(url, clock=lambda: now, **kwargs)

    monkeypatch.setattr(_hosted.CallSession, "note", record)
    monkeypatch.setattr(_el, "_ws_connect", connect)
    monkeypatch.setattr(_el, "_clock", clock)


def test_a_silent_socket_is_not_a_hang_and_is_ended(pinned, tmp_path, el_env, capsys, monkeypatch, full_errors):
    fake = el_env("nometa")
    _expire_metadata(monkeypatch)
    assert guarded(_verify, pinned, tmp_path) == 1
    r = _result(capsys)["results"][0]
    assert r["scorable"] is False and "no conversation_initiation_metadata" in full_errors[0]
    _assert_closed(fake)


def test_a_stall_on_this_side_is_not_scored(pinned, tmp_path, el_env, capsys, monkeypatch, full_errors):
    el_env("fixed")
    monkeypatch.setattr(_el, "_MAX_LATE_SEC", 0.25)
    waits = _failure_clock(monkeypatch, _el, drop=False)
    assert _verify(pinned, tmp_path) == 1
    r = _result(capsys)["results"][0]
    assert r["passed"] is False and r["scorable"] is False
    assert len(waits) == 20
    assert "behind real time" in full_errors[0]


def test_no_agent_audio_is_not_a_pass(pinned, tmp_path, el_env, capsys, full_errors):
    fake = el_env("mute")
    assert _verify(pinned, tmp_path) == 1
    r = _result(capsys)["results"][0]
    assert r["scorable"] is False and "no audio" in full_errors[0]
    _assert_closed(fake)


def test_unreachable_api_is_not_a_hang(pinned, tmp_path, monkeypatch, capsys, full_errors):
    monkeypatch.setenv("ELEVENLABS_API_KEY", "k")
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    monkeypatch.setenv("HOTATO_ELEVENLABS_API_BASE", f"http://127.0.0.1:{port}")
    assert _verify(pinned, tmp_path) == 1
    assert "could not reach ElevenLabs" in full_errors[0]


# --- speakerphone echo ----------------------------------------------------------------------------

def _rms(pcm):
    xs = struct.unpack(f"<{len(pcm) // 2}h", bytes(pcm))
    return math.sqrt(sum(x * x for x in xs) / max(1, len(xs)))


@pytest.mark.parametrize("in_fmt", ["pcm_16000", "pcm_24000"])
def test_echo_really_reaches_the_agent_and_the_recording(pinned, tmp_path, el_env, in_fmt):
    """The stand-in talks from 0.2 s; the pinned caller is silent until later. What
    it receives in that gap can only be the agent's own echo."""
    from pathlib import Path

    from hotato import contract
    fake = el_env("buggy", in_fmt=in_fmt)
    bundle = Path(only(contract.discover_bundles(str(pinned))))
    doc = json.loads((bundle / "contract.json").read_text())
    audio = str(bundle / doc["bundle"]["paths"]["audio"])
    irate = _rate(in_fmt)
    quiet_until = int((doc["event"]["onset_sec"] - 0.1) * irate) * 2
    start = int(0.5 * irate) * 2
    target = _replay.parse_target(f"elevenlabs:{AGENT}", allow_remote=True)

    def call(name, echo):
        fake.received = bytearray()
        out = str(tmp_path / name)
        receipt = _replay.replay_call(audio, target, out_wav=out, contract_id="c",
                                      expect="yield", echo=echo)
        return receipt, bytes(fake.received), _replay.read_caller_channel(out)["caller"]

    plain, heard_plain, rec_plain = call("plain.wav", None)
    receipt, heard, rec = call("echo.wav", {"delay_ms": 100, "atten_db": -12})
    assert "echo" not in plain
    assert receipt["echo"] == {"delay_ms": 100, "atten_db": -12}
    assert _rms(heard_plain[start:quiet_until]) < 100 < 1000 < _rms(heard[start:quiet_until])
    assert _rms(rec[int(0.5 * SR) * 2:int(0.7 * SR) * 2]) > 1000 > 100 > _rms(rec_plain[int(0.5 * SR) * 2:int(0.7 * SR) * 2])
