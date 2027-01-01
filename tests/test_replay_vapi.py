"""``--agent vapi:<assistantId>`` (docs/REPLAY.md, "Vapi (hosted)").

Everything runs against a fake Vapi on 127.0.0.1: an HTTP server for
``POST /call`` and ``GET /call/<id>`` and a WebSocket server that plays a
scripted assistant. No request ever leaves this machine and no key is real.

The promise under test is the same as for every other target: an assistant
that keeps talking over the caller stays red, one that yields goes green, and
a call that could not be completed is a not-scorable failure, never a pass.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import socket
import struct
import threading
import wave
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from hotato import cli
from hotato import replay as _replay
from hotato import replay_hosted as _hosted
from hotato import replay_vapi as _vapi
from hotato import websocket_transport as _ws

from ._hang import guarded
from ._one import only

SR = 16000
FRAME = SR // 50  # 20 ms
_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
ASSISTANT = "11111111-2222-3333-4444-555555555555"


# --- the pinned incident: caller barges in at 0.8 s, pinned agent talks over to 1.8 s ------

def _write_pin(path, *, sr=SR):
    frames = bytearray()
    for i in range(int(2.0 * sr)):
        t = i / sr
        c = int(0.35 * 32767 * math.sin(2 * math.pi * 220.0 * t)) if 0.8 <= t < 1.6 else 0
        a = int(0.35 * 32767 * math.sin(2 * math.pi * 330.0 * t)) if 0.2 <= t < 1.8 else 0
        frames += struct.pack("<hh", c, a)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(bytes(frames))
    return str(path)


@pytest.fixture(scope="module")
def pinned(tmp_path_factory):
    d = tmp_path_factory.mktemp("pinned-vapi")
    wav = _write_pin(d / "incident.wav")
    out = d / "contracts"
    assert cli.main(["contract", "create", "--stereo", wav, "--id", "barge-vapi-001",
                     "--onset", "0.8", "--expect", "yield", "--out", str(out)]) == 0
    return out


# --- a fake Vapi ------------------------------------------------------------------------------

def _recv_exact(conn, n):
    buf = b""
    while len(buf) < n:
        chunk = conn.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("closed")
        buf += chunk
    return buf


def _recv_frame(conn):
    b1, b2 = _recv_exact(conn, 2)
    length = b2 & 0x7F
    if length == 126:
        length = struct.unpack("!H", _recv_exact(conn, 2))[0]
    elif length == 127:
        length = struct.unpack("!Q", _recv_exact(conn, 8))[0]
    mask = _recv_exact(conn, 4) if b2 & 0x80 else b"\0\0\0\0"
    data = bytearray(_recv_exact(conn, length))
    for i in range(len(data)):
        data[i] ^= mask[i % 4]
    return b1 & 0x0F, bytes(data)


def _send_frame(conn, opcode, payload):
    n = len(payload)
    head = (struct.pack("!BB", 0x80 | opcode, n) if n < 126
            else struct.pack("!BBH", 0x80 | opcode, 126, n))
    conn.sendall(head + payload)


def _tone(start_sample, n):
    return struct.pack(f"<{n}h", *(int(0.35 * 32767 * math.sin(2 * math.pi * 330.0 * (start_sample + i) / SR))
                                   for i in range(n)))


class FakeVapi:
    """mode: fixed (yields when the caller speaks, says user-interrupted),
    buggy (never yields), burst (sends its whole sentence at once, then
    user-interrupted when the caller speaks), mute (connects, sends nothing),
    drop (closes the socket 0.3 s in)."""

    def __init__(self, mode, *, http_status=200):
        self.mode = mode
        self.http_status = http_status
        self.calls = []        # POST /call bodies
        self.auth = []
        self.hangups = []
        self.hangup_seen = threading.Event()
        self.received_bytes = 0
        self.received = bytearray()
        self.status_gets = 0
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

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["content-length"])))
                fake.calls.append(body)
                fake.auth.append(self.headers.get("authorization"))
                if fake.http_status != 200:
                    return self._json(fake.http_status, {"message": "Invalid assistantId"})
                self._json(201, {"id": "call-0000-aaaa-bbbb-cccc", "type": "vapi.websocketCall",
                                 "status": "queued",
                                 "transport": {"websocketCallUrl":
                                               f"ws://127.0.0.1:{fake.ws_port}/call-0000/transport"}})

            def do_GET(self):
                fake.status_gets += 1
                self._json(200, {"id": "call-0000-aaaa-bbbb-cccc", "status": "ended",
                                 "endedReason": "pipeline-error-test"})

        self.http = HTTPServer(("127.0.0.1", 0), H)
        self.base = f"http://127.0.0.1:{self.http.server_address[1]}"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    @staticmethod
    def talks(k, yielded):
        """Does the fixed or buggy assistant send sound at caller frame ``k``?"""
        return 10 <= k < 90 and not yielded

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
        lock = threading.Lock()
        state = {"heard": 0, "yielded": False, "frames": 0}

        def speak(k):
            """Agent speech 0.2 s..1.8 s of the call, on the caller's own frame
            count, so a slow machine does not move it."""
            if self.mode == "burst" and k == 10:
                for j in range(80):  # the whole sentence in one go
                    _send_frame(conn, 0x2, _tone(j * FRAME, FRAME))
            elif self.mode in ("fixed", "buggy") and self.talks(k, state["yielded"]):
                _send_frame(conn, 0x2, _tone((k - 10) * FRAME, FRAME))

        while True:
            op, data = _recv_frame(conn)
            if op == 0x8:
                return
            if op == 0x1:
                self.hangups.append(json.loads(data))
                self.hangup_seen.set()
                continue
            if op != 0x2:
                continue
            # A caller frame proves the handshake has been consumed.
            if not state["frames"] and self.mode != "drop":
                _send_frame(conn, 0x1, json.dumps({"type": "call-started"}).encode())
            self.received_bytes += len(data)
            self.received += data
            if self.mode == "drop" and state["frames"] == 15:
                return
            with lock:
                speak(state["frames"])
            state["frames"] += 1
            pcm = struct.unpack(f"<{len(data) // 2}h", data)
            rms = math.sqrt(sum(x * x for x in pcm) / max(1, len(pcm)))
            state["heard"] = state["heard"] + 1 if rms > 1000 else 0
            if self.mode in ("fixed", "burst") and state["heard"] >= 3 and not state["yielded"]:
                state["yielded"] = True
                with lock:
                    _send_frame(conn, 0x1, json.dumps(
                        {"message": {"type": "user-interrupted", "turnId": 1}}).encode())


@pytest.fixture
def vapi_env(monkeypatch, tmp_path):
    monkeypatch.setenv("VAPI_API_KEY", "test-key-not-real")
    monkeypatch.setenv("HOTATO_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(_vapi, "_MAX_LATE_SEC", 30.0)  # a busy test machine is not under test
    made = []

    def start(mode, **kw):
        fake = FakeVapi(mode, **kw)
        made.append(fake)
        monkeypatch.setenv("HOTATO_VAPI_API_BASE", fake.base)
        return fake

    yield start
    for f in made:
        f.close()


def _verify(pinned, tmp_path, *extra):
    return cli.main(["contract", "verify", str(pinned), "--replay", "--agent", f"vapi:{ASSISTANT}",
                     "--replay-out", str(tmp_path / "out"), "--format", "json", *extra])


def _result(capsys):
    return json.loads(capsys.readouterr().out)


# --- the full flow ------------------------------------------------------------------------------

def test_fixed_assistant_goes_green_and_records_provenance(pinned, tmp_path, vapi_env, capsys):
    fake = vapi_env("fixed")
    assert _verify(pinned, tmp_path) == 0
    doc = _result(capsys)
    rec = doc["results"][0]["replay"]
    assert rec["provider"] == "vapi" and rec["transport"] == "vapi.websocket"
    assert rec["vapi_call_id"] == "call-0000-aaaa-bbbb-cccc"
    assert rec["caller_side"] == "pinned_recording" and rec["assistant_id"] == ASSISTANT
    assert rec["agent_audio_changed"] is True and rec["interruptions"] == 1
    assert "call-started" in [e["type"] for e in rec["events"]]
    assert doc["replay"]["target_kind"] == "vapi" and doc["replay"]["pace"] == "realtime"
    # the request is exactly the documented one, with the bearer key
    assert fake.calls == [{"assistantId": ASSISTANT, "transport": {
        "provider": "vapi.websocket",
        "audioFormat": {"format": "pcm_s16le", "container": "raw", "sampleRate": 16000}}}]
    assert fake.auth == ["Bearer test-key-not-real"]
    assert fake.hangup_seen.wait(120), "hang guard: no Vapi end-call frame"
    assert fake.hangups == [{"type": "end-call"}]
    assert fake.received_bytes == 2 * SR * 2  # the whole 2.0 s pin, 16 kHz s16le
    assert "test-key-not-real" not in json.dumps(doc)


def test_the_new_recording_keeps_the_pinned_caller_and_a_fresh_agent(pinned, tmp_path, vapi_env, capsys):
    vapi_env("fixed")
    assert _verify(pinned, tmp_path) == 0
    rec = _result(capsys)["results"][0]["replay"]
    src = _replay.read_caller_channel(str(pinned / "barge-vapi-001.hotato" / "audio" / "event.wav"))
    out = _replay.read_caller_channel(str(tmp_path / "out" / "barge-vapi-001.wav"))
    assert out["caller"] == src["caller"]
    assert rec["caller_pcm_sha256"] == hashlib.sha256(src["caller"]).hexdigest()
    # agent speech starts near 0.2 s on the shared clock and is gone shortly after the barge-in at 0.8 s
    ag = struct.unpack(f"<{len(out['agent']) // 2}h", out["agent"])
    loud = [i for i, x in enumerate(ag) if abs(x) > 3000]
    assert 0.15 * SR <= loud[0] <= 0.45 * SR
    assert loud[-1] < 1.2 * SR


def test_buggy_assistant_stays_red(pinned, tmp_path, vapi_env, capsys):
    vapi_env("buggy")
    assert _verify(pinned, tmp_path) == 1
    assert _result(capsys)["results"][0]["passed"] is False


def test_user_interrupted_drops_audio_the_server_sent_ahead(pinned, tmp_path, vapi_env, capsys):
    """The server dumps its whole sentence at once. Played out at real time and
    dropped on user-interrupted, the caller still hears it stop: green."""
    vapi_env("burst")
    assert _verify(pinned, tmp_path) == 0
    rec = _result(capsys)["results"][0]["replay"]
    assert rec["interruptions"] == 1


def test_a_lower_pin_rate_is_resampled_both_ways(tmp_path, vapi_env, capsys):
    vapi_env("fixed")
    wav = _write_pin(tmp_path / "p8k.wav", sr=8000)
    out = tmp_path / "c8"
    assert cli.main(["contract", "create", "--stereo", wav, "--id", "pin-8k-001", "--onset", "0.8",
                     "--expect", "yield", "--out", str(out)]) == 0
    capsys.readouterr()
    assert _verify(out, tmp_path) == 0
    rec = _result(capsys)["results"][0]["replay"]
    assert rec["sample_rate"] == 8000 and rec["audio_format"]["sample_rate"] == 16000


def test_variants_replay_through_vapi_too(pinned, tmp_path, vapi_env, capsys):
    fake = vapi_env("fixed")
    rc = cli.main(["prove", "--contracts", str(pinned), "--replay-agent", f"vapi:{ASSISTANT}",
                   "--replay-allow-remote", "--replay-out", str(tmp_path / "r"),
                   "--variants", "1", "--out", str(tmp_path / "proof")])
    assert rc in (0, 1)
    assert len(fake.calls) == 2  # the pinned call and one variant
    err = capsys.readouterr().err
    assert "places 2 Vapi calls" in err and err.count("this run places") == 1


# --- one budget for the whole run -------------------------------------------------

def test_prove_cap_covers_pinned_calls_and_variants_together(pinned, tmp_path, vapi_env, capsys):
    fake = vapi_env("fixed")
    rc = cli.main(["prove", "--contracts", str(pinned), "--replay-agent", f"vapi:{ASSISTANT}",
                   "--replay-allow-remote", "--replay-out", str(tmp_path / "r"),
                   "--variants", "1", "--replay-max-calls", "1", "--out", str(tmp_path / "proof")])
    assert rc == 2 and fake.calls == []
    assert "would place 2 Vapi calls" in capsys.readouterr().err


def _ab(pinned, tmp_path, cap):
    return cli.main(["ab", "--contracts", str(pinned), "--agent-a", f"vapi:{ASSISTANT}",
                     "--agent-b", f"vapi:{ASSISTANT}", "--replay-allow-remote", "--variants", "1",
                     "--replay-max-calls", str(cap), "--out", str(tmp_path / "ab")])


def test_ab_cap_covers_both_agents(pinned, tmp_path, vapi_env, capsys):
    fake = vapi_env("fixed")
    assert _ab(pinned, tmp_path, 3) == 2
    assert fake.calls == []
    assert "would place 4 Vapi calls" in capsys.readouterr().err


def test_ab_places_exactly_the_calls_it_states(pinned, tmp_path, vapi_env, capsys):
    fake = vapi_env("fixed")
    assert _ab(pinned, tmp_path, 4) in (0, 1)
    err = capsys.readouterr().err
    assert len(fake.calls) == 4
    assert "places 4 Vapi calls" in err and err.count("this run places") == 1


# --- speakerphone echo ------------------------------------------------------------

def _rms(pcm):
    xs = struct.unpack(f"<{len(pcm) // 2}h", bytes(pcm))
    return math.sqrt(sum(x * x for x in xs) / max(1, len(xs)))


def test_echo_really_reaches_the_assistant_and_the_recording(pinned, tmp_path, vapi_env):
    """The fake talks from 0.2 s; the pinned caller is silent until later. What
    the server receives in that gap can only be the assistant's own echo."""
    fake = vapi_env("buggy")
    bundle = only(_contract_dirs(pinned))
    doc = json.loads((bundle / "contract.json").read_text())
    audio = str(bundle / doc["bundle"]["paths"]["audio"])
    quiet_until = int((doc["event"]["onset_sec"] - 0.1) * SR) * 2
    start = int(0.5 * SR) * 2
    assert quiet_until > start
    target = _replay.parse_target(f"vapi:{ASSISTANT}", allow_remote=True)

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
    assert _rms(rec_plain[start:quiet_until]) < 100 < 1000 < _rms(rec[start:quiet_until])
    assert heard[start:quiet_until] == rec[start:quiet_until]


def _contract_dirs(pinned):
    from pathlib import Path

    from hotato import contract
    return [Path(p) for p in contract.discover_bundles(str(pinned))]


def test_echo_is_refused_before_any_run_where_it_cannot_apply(pinned, tmp_path, capsys, monkeypatch):
    from hotato import prove
    target = {"kind": "livekit", "display": "livekit:x"}
    with pytest.raises(ValueError, match="speakerphone_echo"):
        prove.run_prove(contracts=str(pinned), replay={"target": target, "out_dir": str(tmp_path)},
                        variants=1, noise=["speakerphone_echo"])


# --- refusals before any request ------------------------------------------------------------------

def test_refused_without_allow_remote_before_any_request(pinned, tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("HOTATO_VAPI_API_BASE", raising=False)
    monkeypatch.setenv("VAPI_API_KEY", "test-key-not-real")
    rc = cli.main(["contract", "verify", str(pinned), "--replay", "--agent", f"vapi:{ASSISTANT}",
                   "--replay-out", str(tmp_path / "o")])
    assert rc == 2
    assert "--replay-allow-remote" in capsys.readouterr().err


def test_missing_key_is_one_clear_line(tmp_path, monkeypatch):
    monkeypatch.delenv("VAPI_API_KEY", raising=False)
    monkeypatch.setenv("HOTATO_HOME", str(tmp_path / "empty"))
    with pytest.raises(ValueError, match="no Vapi API key") as e:
        _replay.parse_target(f"vapi:{ASSISTANT}", allow_remote=True)
    assert "\n" not in str(e.value)


def test_key_from_stored_connection(tmp_path, monkeypatch):
    from hotato import connections
    monkeypatch.delenv("VAPI_API_KEY", raising=False)
    monkeypatch.setenv("HOTATO_HOME", str(tmp_path / "h"))
    connections.save("vapi", {"api_key": "stored-key-not-real"})
    t = _replay.parse_target(f"vapi:{ASSISTANT}", allow_remote=True)
    assert t["kind"] == "vapi" and t["api_base"] == "https://api.vapi.ai" and t["allow_remote"]
    assert "stored-key" not in json.dumps(t)


@pytest.mark.parametrize("bad", ["vapi:", "vapi:short", "vapi:has space-in-it", "vapi:../../etc/passwd"])
def test_bad_assistant_id(bad, monkeypatch):
    monkeypatch.setenv("VAPI_API_KEY", "k")
    with pytest.raises(ValueError, match="assistant id"):
        _replay.parse_target(bad, allow_remote=True)


def test_base_override_is_loopback_only(monkeypatch):
    monkeypatch.setenv("VAPI_API_KEY", "k")
    monkeypatch.setenv("HOTATO_VAPI_API_BASE", "https://evil.example.com")
    with pytest.raises(ValueError, match="local test servers only"):
        _replay.parse_target(f"vapi:{ASSISTANT}", allow_remote=True)
    monkeypatch.setenv("HOTATO_VAPI_API_BASE", "http://127.0.0.1.example.com")
    with pytest.raises(ValueError, match="local test servers only"):
        _replay.parse_target(f"vapi:{ASSISTANT}", allow_remote=True)


def test_live_target_is_remote_and_paid(monkeypatch):
    monkeypatch.setenv("VAPI_API_KEY", "k")
    monkeypatch.delenv("HOTATO_VAPI_API_BASE", raising=False)
    t = _replay.parse_target(f"vapi:{ASSISTANT}", allow_remote=True)
    assert t["allow_remote"] and t["paid_calls"] and t["api_base"] == "https://api.vapi.ai"


def test_socket_url_must_stay_on_the_api_host():
    with pytest.raises(_replay.ReplayError, match="off its API host"):
        _vapi._check_socket_url("wss://evil.example.com/x/transport", "https://api.vapi.ai", False)
    with pytest.raises(_replay.ReplayError, match="off its API host"):
        _vapi._check_socket_url("ws://api.vapi.ai/x/transport", "https://api.vapi.ai", False)
    assert _vapi._check_socket_url("wss://api.vapi.ai/x/transport", "https://api.vapi.ai", False)


def test_mcp_treats_a_vapi_target_as_remote():
    from hotato import mcp_tools
    assert not mcp_tools.is_loopback_url(mcp_tools._hosts_in("url", f"vapi:{ASSISTANT}")[0])


# --- errors become a not-scorable result, never a hang or a pass -----------------------------------

def test_http_error_from_create(pinned, tmp_path, vapi_env, capsys, full_errors):
    vapi_env("fixed", http_status=401)
    assert _verify(pinned, tmp_path) == 1
    r = _result(capsys)["results"][0]
    assert r["passed"] is False and r["scorable"] is False
    assert "HTTP 401" in full_errors[0] and "Invalid assistantId" in full_errors[0]


def _failure_clock(monkeypatch, vendor, *, drop):
    """Advance by caller frames. Deliver the disconnect between frames 16 and
    17, or make the caller miss its deadline on the twentieth pacing step."""
    now = 1000.0
    waits = []
    disconnected = threading.Event()
    read = _hosted.CallSession._reader

    def reader(session):
        read(session)
        disconnected.set()

    def advance(seconds):
        nonlocal now
        waits.append(seconds)
        now += seconds
        if drop and len(waits) == 16:
            assert disconnected.wait(120), "hang guard: reader did not observe socket drop"
        elif not drop and len(waits) == 20:
            now += 0.6

    # Session shutdown uses the same absolute deadline as the WebSocket.
    def connect(url, **kwargs):
        return _ws.connect(url, clock=lambda: now, **kwargs)

    monkeypatch.setattr(_hosted.CallSession, "_reader", reader)
    monkeypatch.setattr(vendor, "_ws_connect", connect)
    monkeypatch.setattr(vendor, "_clock", lambda: now)
    monkeypatch.setattr(vendor, "_sleep", advance)
    return waits


def test_socket_drop_mid_call(pinned, tmp_path, vapi_env, capsys, monkeypatch, full_errors):
    waits = _failure_clock(monkeypatch, _vapi, drop=True)
    fake = vapi_env("drop")
    assert guarded(_verify, pinned, tmp_path) == 1
    assert len(waits) == 16
    assert fake.received_bytes == 16 * FRAME * 2
    r = _result(capsys)["results"][0]
    assert r["scorable"] is False
    assert "before the caller audio ended" in full_errors[0] or "mid-call" in full_errors[0]
    assert "pipeline-error-test" in full_errors[0]  # Vapi's own endedReason, looked up once
    assert fake.status_gets == 1


def test_a_stall_on_this_side_is_not_scored(pinned, tmp_path, vapi_env, capsys, monkeypatch, full_errors):
    """A timing tool must not report its own delay as the assistant's."""
    vapi_env("fixed")
    monkeypatch.setattr(_vapi, "_MAX_LATE_SEC", 0.25)
    waits = _failure_clock(monkeypatch, _vapi, drop=False)
    assert _verify(pinned, tmp_path) == 1
    r = _result(capsys)["results"][0]
    assert r["passed"] is False and r["scorable"] is False
    assert len(waits) == 20
    assert "behind real time" in full_errors[0]


def test_no_agent_audio_is_not_a_pass(pinned, tmp_path, vapi_env, capsys, full_errors):
    vapi_env("mute")
    assert _verify(pinned, tmp_path) == 1
    r = _result(capsys)["results"][0]
    assert r["scorable"] is False and "no audio" in full_errors[0]


def test_unreachable_api_is_not_a_hang(pinned, tmp_path, monkeypatch, capsys, full_errors):
    monkeypatch.setenv("VAPI_API_KEY", "k")
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    monkeypatch.setenv("HOTATO_VAPI_API_BASE", f"http://127.0.0.1:{port}")
    assert _verify(pinned, tmp_path) == 1
    assert "could not reach Vapi" in full_errors[0]


# --- the cost guard -----------------------------------------------------------------------------------

def test_call_count_is_printed_before_the_call(pinned, tmp_path, vapi_env, capsys):
    vapi_env("fixed")
    assert _verify(pinned, tmp_path) == 0
    err = capsys.readouterr().err
    assert "this run places 1 Vapi call (cap 20, --replay-max-calls)" in err


def test_cap_refuses_before_any_call(pinned, tmp_path, vapi_env, capsys):
    fake = vapi_env("fixed")
    # two contracts, cap of one
    import shutil
    both = tmp_path / "two"
    both.mkdir()
    src = pinned / "barge-vapi-001.hotato"
    shutil.copytree(src, both / "a.hotato")
    shutil.copytree(src, both / "b.hotato")
    rc = cli.main(["contract", "verify", str(both), "--replay", "--agent", f"vapi:{ASSISTANT}",
                   "--replay-max-calls", "1", "--replay-out", str(tmp_path / "o")])
    assert rc == 2
    assert "would place 2 Vapi calls, more than --replay-max-calls 1" in capsys.readouterr().err
    assert fake.calls == []


def test_max_calls_needs_replay(pinned, capsys):
    assert cli.main(["contract", "verify", str(pinned), "--replay-max-calls", "3"]) == 2
    assert cli.main(["contract", "verify", str(pinned), "--replay", "--agent", "demo",
                     "--replay-max-calls", "0"]) == 2


def test_other_targets_print_no_count(pinned, tmp_path, capsys):
    assert cli.main(["contract", "verify", str(pinned), "--replay", "--agent", "demo",
                     "--replay-out", str(tmp_path / "o")]) == 0
    assert "Vapi call" not in capsys.readouterr().err
