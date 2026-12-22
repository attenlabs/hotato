"""`hotato load`: the registered command, end to end on local transports only."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import struct
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from hotato import cli

_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_OPS = ("send_text", "send_audio", "receive", "send_dtmf", "wait", "silence",
        "impairment", "observe_transfer", "hangup")


def _read_exact(conn, n):
    out = b""
    while len(out) < n:
        chunk = conn.recv(n - len(out))
        if not chunk:
            raise EOFError
        out += chunk
    return out


def _recv_frame(conn):
    b1, b2 = _read_exact(conn, 2)
    length = b2 & 0x7F
    if length == 126:
        (length,) = struct.unpack("!H", _read_exact(conn, 2))
    elif length == 127:
        (length,) = struct.unpack("!Q", _read_exact(conn, 8))
    mask = _read_exact(conn, 4)
    data = bytes(b ^ mask[i % 4] for i, b in enumerate(_read_exact(conn, length)))
    return b1 & 0x0F, data


def _send_text(conn, value):
    data = json.dumps(value).encode()
    if len(data) < 126:
        head = bytes([0x81, len(data)])
    else:
        head = bytes([0x81, 126]) + struct.pack("!H", len(data))
    conn.sendall(head + data)


class Sidecar:
    """A loopback caller sidecar that accepts every command."""

    def __init__(self):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(32)
        self.url = f"ws://127.0.0.1:{self.sock.getsockname()[1]}/"
        self.connections = 0
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.connections += 1
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn):
        with conn:
            try:
                data = b""
                while b"\r\n\r\n" not in data:
                    data += conn.recv(4096)
                headers = {}
                for line in data.decode("latin-1").split("\r\n")[1:]:
                    if ":" in line:
                        k, v = line.split(":", 1)
                        headers[k.lower()] = v.strip()
                accept = base64.b64encode(hashlib.sha1(
                    (headers["sec-websocket-key"] + _GUID).encode()).digest()).decode()
                conn.sendall((
                    "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                    f"Connection: Upgrade\r\nSec-WebSocket-Accept: {accept}\r\n"
                    f"Sec-WebSocket-Protocol: {headers['sec-websocket-protocol']}\r\n\r\n"
                ).encode())
                while True:
                    opcode, payload = _recv_frame(conn)
                    if opcode == 8:
                        return
                    if opcode != 1:
                        continue
                    msg = json.loads(payload)
                    schema = "hotato.caller-session.v1"
                    if msg["type"] == "hello":
                        _send_text(conn, {
                            "schema": schema, "type": "ready", "nonce": msg["nonce"],
                            "capabilities": {op: "SUPPORTED" for op in _OPS},
                            "adapter": {"name": "test-sidecar", "version": "1"},
                        })
                    elif msg["type"] == "command":
                        _send_text(conn, {
                            "schema": schema, "type": "command_result",
                            "sequence": msg["sequence"], "command": msg["command"],
                            "status": "completed", "receipt": {},
                        })
            except (EOFError, OSError):
                return

    def close(self):
        self.sock.close()


def _run(capsys, *argv):
    rc = cli.main(list(argv))
    out = capsys.readouterr()
    return rc, out.out, out.err


def _telephony_plan(tmp_path, **slos):
    plan = {
        "schema": "hotato.load-plan.v2", "id": "cli-smoke",
        "call": {"schema": "hotato.telephony-call.v1", "id": "base",
                 "provider": "local", "to": "local:test"},
        "stages": [
            {"name": "warm", "phase": "warmup", "model": "closed", "concurrency": 2, "calls": 4},
            {"name": "ramp", "phase": "ramp", "model": "closed", "concurrency": 4, "calls": 8},
        ],
        "safety": {"max_calls": 50},
        "slos": slos or {"min_lifecycle_completion_rate": 0.9},
    }
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(plan))
    return str(path)


def test_load_is_listed_and_not_retired(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["load", "--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "telephony" in out and "caller" in out
    with pytest.raises(SystemExit):
        cli.main(["--help-all"])
    top = capsys.readouterr().out
    assert "load" in top
    rc, out, err = _run(capsys, "load", "telephony", "verify", "/nonexistent-dir")
    assert "no longer part of" not in (out + err)


def test_telephony_run_reports_concurrency_percentiles_and_verifies(tmp_path, capsys):
    plan = _telephony_plan(tmp_path)
    out_dir = tmp_path / "pkg"
    rc, out, _ = _run(capsys, "load", "telephony", "run", plan, "--out", str(out_dir))
    assert rc == 0
    doc = json.loads(out)
    assert doc["verification"]["ok"] is True
    m = doc["summary"]["metrics"]
    assert m["scheduled"] == m["started"] == 12
    assert m["lifecycle_completion_rate"] == 1.0
    assert m["dropped_start_rate"] == 0.0
    for key in ("p50", "p95", "max"):
        assert m["terminal_seconds"][key] is not None
    assert [s["name"] for s in doc["summary"]["stages"]] == ["warm", "ramp"]
    rc, out, _ = _run(capsys, "load", "telephony", "verify", str(out_dir), "--format", "text")
    assert rc == 0 and out.startswith("VERIFIED")


def test_telephony_slo_failure_exits_1(tmp_path, capsys):
    # A completion-rate floor above 1.0 fails on every OS. A tiny p95 limit did not: Windows' coarse
    # monotonic clock can time a local call at exactly 0 s, which passes any limit >= 0.
    plan = _telephony_plan(tmp_path, min_lifecycle_completion_rate=1.01)
    rc, out, _ = _run(capsys, "load", "telephony", "run", plan, "--out", str(tmp_path / "p"))
    assert rc == 1
    assert json.loads(out)["summary"]["status"] == "FAIL"


def test_tampered_package_is_refused(tmp_path, capsys):
    plan = _telephony_plan(tmp_path)
    out_dir = tmp_path / "pkg"
    _run(capsys, "load", "telephony", "run", plan, "--out", str(out_dir))
    summary = out_dir / "summary.json"
    summary.write_text(summary.read_text().replace('"PASS"', '"FAIL"', 1))
    rc, out, _ = _run(capsys, "load", "telephony", "verify", str(out_dir), "--format", "text")
    assert rc == 2 and out.startswith("REFUSED")


def test_bad_plan_is_a_clean_refusal(tmp_path, capsys):
    bad = tmp_path / "bad.json"
    bad.write_text('{"schema": "nope"}')
    rc, out, err = _run(capsys, "load", "telephony", "run", str(bad), "--out", str(tmp_path / "o"))
    assert rc == 2
    assert "Traceback" not in err


def test_caller_load_over_a_websocket_sidecar(tmp_path, capsys):
    sidecar = Sidecar()
    try:
        plan = {
            "schema": "hotato.caller-load-plan.v1", "id": "cli-caller",
            "caller_plan": {
                "schema": "hotato.caller-plan.v1", "id": "hang", "mode": "scripted",
                "start": "bye",
                "nodes": [{"id": "bye", "type": "hangup", "reason": "scenario_complete"}],
                "limits": {"max_duration_ms": 5000, "max_cost_microusd": 0},
            },
            "stages": [
                {"id": "ramp", "model": "closed", "concurrency": 3, "calls": 6},
            ],
            "slos": {"min_completion_rate": 0.9, "max_p95_duration_ms": 5000, "max_dropped_start_rate": 0.0}, "safety": {},
        }
        path = tmp_path / "caller-plan.json"
        path.write_text(json.dumps(plan))
        out_dir = tmp_path / "caller-pkg"
        # In its own process, as a user runs it. `load` forks a worker per call,
        # and a fork taken while the sidecar's threads hold a lock can hang.
        src = str(Path(__file__).resolve().parents[1] / "src")
        run = subprocess.run(
            [sys.executable, "-m", "hotato", "load", "caller", "run", str(path),
             "--out", str(out_dir), "--target-ws", sidecar.url],
            capture_output=True, text=True, timeout=120,
            env=dict(os.environ, PYTHONPATH=os.pathsep.join(
                filter(None, [src, os.environ.get("PYTHONPATH")]))),
        )
        assert run.returncode in (0, 1), (run.stdout, run.stderr)
        doc = json.loads(run.stdout)
        assert doc["verification"]["ok"] is True
        metrics = doc["result"]["metrics"]
        assert metrics["started"] == 6
        assert metrics["caller_status"]["hung_up"] == 6, metrics
        assert sidecar.connections == 6
        rc, out, _ = _run(capsys, "load", "caller", "verify", str(out_dir), "--format", "text")
        assert rc == 0 and out.startswith("VERIFIED")
    finally:
        sidecar.close()


def test_caller_load_refuses_a_remote_endpoint_without_allow_remote(tmp_path, capsys):
    plan = tmp_path / "p.json"
    plan.write_text("{}")
    rc, _, err = _run(capsys, "load", "caller", "run", str(plan), "--out", str(tmp_path / "o"),
                      "--target-ws", "wss://agent.example.com/ws")
    assert rc == 2
    assert "Traceback" not in err


def test_caller_load_refuses_a_remote_target_up_front(tmp_path, capsys):
    # a valid plan, so the refusal comes from the target and not the plan:
    # nothing is scheduled and no package is written
    plan = {
        "schema": "hotato.caller-load-plan.v1", "id": "cli-remote",
        "caller_plan": {
            "schema": "hotato.caller-plan.v1", "id": "hang", "mode": "scripted",
            "start": "bye",
            "nodes": [{"id": "bye", "type": "hangup", "reason": "scenario_complete"}],
            "limits": {"max_duration_ms": 5000, "max_cost_microusd": 0},
        },
        "stages": [{"id": "ramp", "model": "closed", "concurrency": 2, "calls": 2}],
        "slos": {"min_completion_rate": 0.9}, "safety": {},
    }
    path = tmp_path / "caller-plan.json"
    path.write_text(json.dumps(plan))
    out_dir = tmp_path / "pkg"
    rc, out, err = _run(capsys, "load", "caller", "run", str(path), "--out", str(out_dir),
                        "--target-ws", "wss://192.0.2.10/ws?token=s3cret")
    assert rc == 2, (out, err)
    assert not out_dir.exists()
    doc = json.loads(out)
    assert doc["ok"] is False and "--allow-remote" in doc["message"]
    assert "s3cret" not in out + err
    rc, out, err = _run(capsys, "load", "caller", "run", str(path), "--out", str(out_dir),
                        "--target-ws", "ws://192.0.2.10/ws", "--format", "text")
    assert rc == 2 and not out_dir.exists()
    assert err.startswith("error: --target-ws ws://192.0.2.10/ws is not a loopback address")
