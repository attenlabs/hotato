"""``hotato contract verify --replay --agent TARGET`` (docs/REPLAY.md).

The promise under test: a pinned contract stays red while the agent under
test still fails the pinned moment, and turns green once the agent is fixed,
because replay runs the contract's caller channel against the CURRENT agent
and scores the NEW recording. The frozen re-score stays the default.
"""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import math
import os
import shlex
import shutil
import socket
import struct
import sys
import threading
import wave

import pytest

from hotato import cli
from hotato import prove as _prove
from hotato import replay as _replay

HERE = os.path.dirname(os.path.abspath(__file__))
FAKE_AGENT = os.path.join(HERE, "_replay_fake_agent.py")
ROOT = os.path.dirname(HERE)


def _write_stereo(path, caller_segments, agent_segments, *, duration_sec=6.0, sr=16000):
    n = int(duration_sec * sr)

    def _on(segments, t):
        return any(start <= t < end for start, end in segments)

    frames = bytearray()
    for i in range(n):
        t = i / sr
        c = int(0.35 * 32767 * math.sin(2 * math.pi * 220.0 * i / sr)) if _on(caller_segments, t) else 0
        a = int(0.35 * 32767 * math.sin(2 * math.pi * 330.0 * i / sr)) if _on(agent_segments, t) else 0
        frames += struct.pack("<hh", c, a)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(bytes(frames))
    return str(path)


@pytest.fixture(scope="module")
def pinned(tmp_path_factory):
    """A pinned incident: the caller barges in at 2.0 s and the agent talks
    over them to 5.5 s. Labelled yield, so the frozen contract is red."""
    d = tmp_path_factory.mktemp("pinned")
    wav = _write_stereo(d / "incident.wav", [(2.0, 4.0)], [(0.3, 5.5)])
    out = d / "contracts"
    rc = cli.main(["contract", "create", "--stereo", wav, "--id", "barge-001",
                   "--onset", "2.0", "--expect", "yield", "--out", str(out)])
    assert rc == 0
    return out


def _agent(mode):
    return f"cmd:{sys.executable} {FAKE_AGENT} {mode}"


def _verify_json(capsys, *argv):
    rc = cli.main(["contract", "verify", *argv, "--format", "json"])
    doc = json.loads(capsys.readouterr().out)
    return rc, doc


# --- target parsing ------------------------------------------------------------

def test_parse_target_accepts_cmd_and_loopback_ws():
    t = _replay.parse_target(_agent("--fixed"))
    assert t["kind"] == "cmd" and t["argv"][1] == FAKE_AGENT
    w = _replay.parse_target("ws://127.0.0.1:9/replay?token=s3cret")
    assert w["kind"] == "ws" and "s3cret" not in w["display"]
    assert len(w["endpoint_sha256"]) == 64


@pytest.mark.parametrize("spec, match", [
    ("", "replay target"),
    ("cmd:", "needs a command"),
    ("cmd:no-such-agent-binary-xyz --replay", "not found"),
    ("sip:agent@example.com", "not a replay target"),
    ("https://agent.example.com", "not a replay target"),
    ("ws://agent.example.com/replay", "replay-allow-remote"),
    ("ws://user:pw@127.0.0.1:9/", "credentials"),
])
def test_parse_target_refuses(spec, match):
    with pytest.raises(ValueError, match=match):
        _replay.parse_target(spec)


def test_remote_target_needs_opt_in_and_wss():
    with pytest.raises(ValueError, match="wss://"):
        _replay.parse_target("ws://agent.example.com/r", allow_remote=True)
    t = _replay.parse_target("wss://agent.example.com/r", allow_remote=True)
    assert t["allow_remote"] is True


def test_default_seed_is_stable_and_per_contract():
    assert _replay.default_seed("a") == _replay.default_seed("a")
    assert _replay.default_seed("a") != _replay.default_seed("b")


# --- CLI usage errors (exit 2, nothing run) --------------------------------------

@pytest.mark.parametrize("argv, match", [
    (["--agent", "cmd:true"], "only applies with --replay"),
    (["--replay-seed", "3"], "only applies with --replay"),
    (["--replay"], "needs --agent"),
    (["--replay", "--agent", "sip:x"], "not a replay target"),
    (["--replay", "--agent", "cmd:true", "--replay-timeout", "0"], "positive"),
])
def test_usage_errors_exit_2(pinned, capsys, argv, match):
    rc = cli.main(["contract", "verify", str(pinned), *argv])
    assert rc == 2
    assert match in capsys.readouterr().err


# --- red -> green over a local agent process -------------------------------------

def test_frozen_default_stays_red_whatever_the_agent(pinned, capsys):
    rc, doc = _verify_json(capsys, str(pinned))
    assert rc == 1
    assert "lane" not in doc  # the frozen-lane JSON is unchanged
    assert "replay" not in doc["results"][0]


def test_replay_red_while_buggy_green_once_fixed(pinned, tmp_path, capsys):
    out = tmp_path / "replay"
    rc, doc = _verify_json(capsys, str(pinned), "--replay", "--agent",
                           _agent("--buggy"), "--replay-out", str(out))
    assert rc == 1
    r = doc["results"][0]
    assert doc["lane"] == "replay"
    assert r["scorable"] and not r["passed"]
    assert r["measurement"]["did_yield"] is False

    rc, doc = _verify_json(capsys, str(pinned), "--replay", "--agent",
                           _agent("--fixed"), "--replay-out", str(out))
    assert rc == 0
    r = doc["results"][0]
    assert r["passed"] and r["measurement"]["did_yield"] is True
    assert r["authenticity"] != "tampered"
    rp = r["replay"]
    assert rp["schema"] == "hotato.replay.v1"
    assert rp["target_kind"] == "cmd" and rp["frame_ms"] == 20
    assert rp["agent_audio_changed"] is True
    assert rp["seed"] == _replay.default_seed("barge-001")
    rec = out / "barge-001.wav"
    assert rec.is_file()
    # The caller channel of the new call is the pinned caller channel, byte
    # for byte; only the agent channel is new.
    pinned_audio = _replay.read_caller_channel(
        str(pinned / "barge-001.hotato" / "audio" / "event.wav"))
    fresh = _replay.read_caller_channel(str(rec))
    assert fresh["caller"] == pinned_audio["caller"]
    assert fresh["agent"] != pinned_audio["agent"]
    assert hashlib.sha256(fresh["caller"]).hexdigest() == rp["caller_pcm_sha256"]

    # The frozen lane is untouched by any of this: still red.
    rc, _ = _verify_json(capsys, str(pinned))
    assert rc == 1


def test_replay_is_deterministic(pinned, tmp_path, capsys):
    digests = []
    for i in range(2):
        out = tmp_path / f"r{i}"
        rc, doc = _verify_json(capsys, str(pinned), "--replay", "--agent",
                               _agent("--fixed"), "--replay-out", str(out))
        assert rc == 0
        digests.append(hashlib.sha256((out / "barge-001.wav").read_bytes()).hexdigest())
    assert digests[0] == digests[1]


def test_text_render_says_what_was_replayed(pinned, tmp_path, capsys):
    rc = cli.main(["contract", "verify", str(pinned), "--replay", "--agent",
                   _agent("--buggy"), "--replay-out", str(tmp_path)])
    text = capsys.readouterr().out
    assert rc == 1
    assert "[FAIL] barge-001" in text
    assert "Replayed against cmd:" in text
    assert "re-measures stored evidence" not in text
    assert "turns green when the replayed call passes" in text


def test_agent_that_dies_mid_call_is_red_not_a_usage_error(pinned, tmp_path, capsys, full_errors):
    rc, doc = _verify_json(capsys, str(pinned), "--replay", "--agent",
                           _agent("--crash"), "--replay-out", str(tmp_path))
    assert rc == 1
    r = doc["results"][0]
    assert not r["passed"] and not r["scorable"]
    assert r["not_scorable_reason"].startswith("replay failed:")
    assert "fake agent crashed" in full_errors[0]


def test_agent_that_exits_before_reading_explains_itself(pinned, tmp_path, capsys, monkeypatch, full_errors):
    """The write hits a broken pipe before the exit is noticed; the reason
    must still carry the agent's own stderr."""
    settled = []
    settle = _replay._PipeAgent._settle

    def observed(agent):
        settled.append(True)
        settle(agent)

    monkeypatch.setattr(_replay._PipeAgent, "_settle", observed)
    rc, doc = _verify_json(capsys, str(pinned), "--replay", "--agent",
                           _agent("--die-early"), "--replay-out", str(tmp_path))
    assert rc == 1
    assert doc["results"][0]["not_scorable_reason"].startswith("replay failed:")
    reason = full_errors[0]
    assert settled and "stopped reading audio" in reason
    assert "fake agent died early" in reason


def test_replay_never_passes_a_swapped_stimulus(pinned, tmp_path, capsys):
    bundle = tmp_path / "c" / "barge-001.hotato"
    shutil.copytree(pinned / "barge-001.hotato", bundle)
    # Replace the pinned caller with a quieter one: the bundle no longer
    # matches its signed source, so even a fixed agent cannot pass it.
    _write_stereo(bundle / "audio" / "event.wav", [(2.0, 2.05)], [(0.3, 5.5)])
    rc, doc = _verify_json(capsys, str(bundle), "--replay", "--agent",
                           _agent("--fixed"), "--replay-out", str(tmp_path / "r"))
    assert rc == 1
    assert doc["results"][0]["authenticity"] == "tampered"


def test_prove_contracts_lane_in_replay_mode(pinned, tmp_path):
    from hotato import replay as rp
    opts = {"target": rp.parse_target(_agent("--fixed")),
            "out_dir": str(tmp_path / "r"), "seed": None, "frame_ms": 20,
            "pace": "lockstep", "timeout": 10.0}
    proof = _prove.run_prove(contracts=str(pinned), replay=opts)
    assert proof["exit_code"] == 0
    assert proof["claim_scope"] == "test_suite"
    assert proof["lanes"][0]["mode"] == "replay"
    frozen = _prove.run_prove(contracts=str(pinned))
    assert frozen["exit_code"] != 0 and frozen["claim_scope"] == "captured_evidence"
    with pytest.raises(ValueError, match="only accompanies --contracts"):
        _prove.run_prove(suite=None, replay=opts, gauntlet=True)


def test_prove_rejects_critical_talk_over_after_stop(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    wav = _write_stereo(tmp_path / "incident.wav", [(2, 4.5)], [(0.3, 5.5)])
    assert cli.main(["contract", "create", "--stereo", wav, "--id", "resume",
                     "--onset", "2", "--expect", "yield", "--out", "contracts"]) == 0
    # At 20 ms per frame: stop at 2 s, start again at 2.70 s.
    agent = tmp_path / "agent.py"
    agent.write_text("""import math, os, struct, sys
n = int(os.environ['HOTATO_REPLAY_FRAME_BYTES'])
tone = b''.join(struct.pack('<h', int(9000 * math.sin(math.pi * i / 16))) for i in range(n // 2))
i = 0
while sys.stdin.buffer.read(n):
    sys.stdout.buffer.write(tone if 15 <= i < 100 or 135 <= i < 275 else bytes(n))
    sys.stdout.buffer.flush()
    i += 1
""")
    target = "cmd:" + shlex.join([sys.executable, str(agent)])
    capsys.readouterr()
    rc = cli.main(["prove", "--contracts", "contracts", "--replay-agent", target,
                   "--replay-out", "replay", "--format", "json"])
    lane = json.loads(capsys.readouterr().out)["lanes"][0]
    assert lane["measurement"]["did_yield"]
    assert cli.main(["check", "replay/resume.wav", "--fail-on", "critical"]) == 1
    assert rc == 1 and lane["verdict"] == "fail"


def test_prove_cli_replay_agent(pinned, tmp_path, capsys):
    rc = cli.main(["prove", "--contracts", str(pinned), "--replay-agent",
                   _agent("--buggy"), "--replay-out", str(tmp_path / "r"),
                   "--out", str(tmp_path / "proof")])
    assert rc != 0
    rc = cli.main(["prove", "--contracts", str(pinned), "--replay-agent",
                   _agent("--fixed"), "--replay-out", str(tmp_path / "r"),
                   "--out", str(tmp_path / "proof")])
    assert rc == 0
    capsys.readouterr()


# --- the same over a hotato.replay.v1 WebSocket bridge ----------------------------

_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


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
    opcode = b1 & 0x0F
    length = b2 & 0x7F
    if length == 126:
        length = struct.unpack("!H", _recv_exact(conn, 2))[0]
    elif length == 127:
        length = struct.unpack("!Q", _recv_exact(conn, 8))[0]
    mask = _recv_exact(conn, 4) if b2 & 0x80 else b"\0\0\0\0"
    data = bytearray(_recv_exact(conn, length))
    for i in range(len(data)):
        data[i] ^= mask[i % 4]
    return opcode, bytes(data)


def _send_frame(conn, opcode, payload):
    n = len(payload)
    if n < 126:
        head = struct.pack("!BB", 0x80 | opcode, n)
    elif n < 65536:
        head = struct.pack("!BBH", 0x80 | opcode, 126, n)
    else:
        head = struct.pack("!BBQ", 0x80 | opcode, 127, n)
    conn.sendall(head + payload)


class _BridgeServer:
    """A loopback hotato.replay.v1 bridge wrapping the same fake agent logic."""

    def __init__(self, mode, agent=None):
        self.mode, self.agent = mode, agent  # agent.step(frame, rate) replaces the mode
        self.hellos = []
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(4)
        self.port = self.sock.getsockname()[1]
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            try:
                self._session(conn)
            except (ConnectionError, OSError):
                pass
            finally:
                conn.close()

    def _session(self, conn):
        head = b""
        while b"\r\n\r\n" not in head:
            head += conn.recv(4096)
        headers = {}
        for line in head.decode().split("\r\n")[1:]:
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        accept = base64.b64encode(hashlib.sha1(
            (headers["sec-websocket-key"] + _GUID).encode()).digest()).decode()
        conn.sendall((
            "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Accept: {accept}\r\n"
            "Sec-WebSocket-Protocol: hotato.replay.v1\r\n\r\n").encode())
        _, hello = _recv_frame(conn)
        hello = json.loads(hello)
        self.hellos.append(hello)
        _send_frame(conn, 0x1, json.dumps({"schema": "hotato.replay.v1",
                                           "type": "ready"}).encode())
        rate, fb = hello["sample_rate"], hello["frame_bytes"]
        n = fb // 2
        heard, yielded, t0 = 0, False, 0
        while True:
            op, data = _recv_frame(conn)
            if op == 0x8:
                _send_frame(conn, 0x8, data[:2])
                return
            if op == 0x1:
                continue  # {"type": "end"}
            if self.agent:
                _send_frame(conn, 0x2, self.agent.step(data, rate))
                continue
            caller = struct.unpack(f"<{n}h", data)
            rms = math.sqrt(sum(x * x for x in caller) / n)
            heard = heard + 1 if rms > 1000 else 0
            if self.mode == "fixed" and heard >= 3:
                yielded = True
            out = [0] * n
            if not yielded:
                for i in range(n):
                    t = (t0 + i) / rate
                    if 0.3 <= t < 5.5:
                        out[i] = int(0.35 * 32767 * math.sin(2 * math.pi * 330.0 * (t0 + i) / rate))
            t0 += n
            _send_frame(conn, 0x2, struct.pack(f"<{n}h", *out))

    def close(self):
        self.sock.close()


@pytest.mark.parametrize("mode, want_rc", [("buggy", 1), ("fixed", 0)])
def test_websocket_bridge_red_then_green(pinned, tmp_path, capsys, mode, want_rc):
    server = _BridgeServer(mode)
    try:
        rc, doc = _verify_json(
            capsys, str(pinned), "--replay", "--agent",
            f"ws://127.0.0.1:{server.port}/replay", "--replay-out", str(tmp_path),
            "--replay-seed", "7")
    finally:
        server.close()
    assert rc == want_rc
    assert doc["results"][0]["replay"]["target_kind"] == "ws"
    hello = server.hellos[0]
    assert hello["schema"] == "hotato.replay.v1" and hello["type"] == "hello"
    assert hello["seed"] == 7 and hello["contract_id"] == "barge-001"
    assert hello["encoding"] == "pcm16le" and hello["frame_ms"] == 20
    assert hello["onset_sec"] == pytest.approx(2.0)


def test_unreachable_bridge_is_red(pinned, tmp_path, capsys, full_errors):
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    rc, doc = _verify_json(capsys, str(pinned), "--replay", "--agent",
                           f"ws://127.0.0.1:{port}/replay", "--replay-out", str(tmp_path),
                           "--replay-timeout", "120")
    assert rc == 1
    assert "could not connect" in full_errors[0]


# --- the root Action passes the replay target through as argv -------------------

def _load_gate():
    spec = importlib.util.spec_from_file_location(
        "action_gate_replay", os.path.join(ROOT, "ci", "action", "gate.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_action_replay_agent_input(tmp_path, monkeypatch):
    gate = _load_gate()
    (tmp_path / "contracts").mkdir()
    monkeypatch.setenv("GITHUB_WORKSPACE", str(tmp_path))
    monkeypatch.setenv("HOTATO_ACTION_CONTRACTS", "contracts")
    monkeypatch.setenv("HOTATO_ACTION_REPLAY_AGENT", "cmd:python agent.py --replay")
    cfg = gate.validate_inputs()
    argv = gate.build_argv(cfg)
    i = argv.index("--agent")
    assert argv[i - 1] == "--replay"
    assert argv[i + 1] == "cmd:python agent.py --replay"
    assert "--replay-out" in argv

    monkeypatch.setenv("HOTATO_ACTION_REPLAY_AGENT", "sip:agent")
    with pytest.raises(gate.InputError, match="replay-agent"):
        gate.validate_inputs()
    monkeypatch.delenv("HOTATO_ACTION_CONTRACTS")
    (tmp_path / "s.json").write_text("{}")
    monkeypatch.setenv("HOTATO_ACTION_SUITE", "s.json")
    monkeypatch.setenv("HOTATO_ACTION_AGENT", "a")
    monkeypatch.setenv("HOTATO_ACTION_REPLAY_AGENT", "cmd:x")
    with pytest.raises(gate.InputError, match="input .suite. was removed"):
        gate.validate_inputs()


def test_loopback_lookalike_hostname_is_not_local():
    import pytest as _pytest

    from hotato.replay import parse_target
    assert parse_target("ws://127.0.0.1:9/x")["allow_remote"] is False
    assert parse_target("ws://[::1]:9/x")["allow_remote"] is False
    with _pytest.raises(ValueError):
        parse_target("ws://127.0.0.1.example.com/x")


def test_split_command_keeps_windows_backslashes(monkeypatch):
    from hotato import replay
    monkeypatch.setattr(replay.os, "name", "nt")
    assert replay._split_command(r'"C:\Py 3\python.exe" -u C:\a\agent.py') == [
        r"C:\Py 3\python.exe", "-u", r"C:\a\agent.py"]
