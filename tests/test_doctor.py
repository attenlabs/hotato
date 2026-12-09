"""hotato doctor and hotato models: readiness checks and explicit pulls, against fake
local servers only (no real model, no network)."""

import contextlib
import io
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from hotato import cli, llm, setup_doctor
from hotato.commands import Command


def _cmd(name, requires=(), extra=None):
    return Command(name=name, help=name, configure=lambda p: None, run=lambda a: 0,
                   extra=extra, requires=requires)


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("HOTATO_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path / "hf"))
    for k in ("HOTATO_LLM_URL", "HOTATO_LLM_MODEL", "HOTATO_STORE", "HOTATO_LLM_ALLOW_REMOTE"):
        monkeypatch.delenv(k, raising=False)


def _no_server(monkeypatch):
    # port 9 (discard) is closed on loopback: nothing answers
    monkeypatch.setenv("HOTATO_LLM_URL", "http://127.0.0.1:9/v1")


class _Fake(BaseHTTPRequestHandler):
    ollama = True
    pulls = []

    def log_message(self, *a):
        pass

    def _send(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/v1/models":
            return self._send(200, {"data": [{"id": "qwen2.5:7b"}]})
        if self.path == "/api/version" and self.ollama:
            return self._send(200, {"version": "0.9.0"})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/api/pull" and self.ollama:
            type(self).pulls.append(body)
            return self._send(200, {"status": "success"})
        self._send(404, {"error": "not found"})


@pytest.fixture
def server(monkeypatch):
    def start(ollama=True):
        handler = type("H", (_Fake,), {"ollama": ollama, "pulls": []})
        srv = HTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        monkeypatch.setenv("HOTATO_LLM_URL", "http://127.0.0.1:%d/v1" % srv.server_port)
        started.append(srv)
        return handler
    started = []
    yield start
    for s in started:
        s.shutdown()
        s.server_close()


def _by_name(env):
    return {c["name"]: c for c in env["checks"]}


def test_no_model_server_is_reported_but_not_binding_without_for(monkeypatch):
    _no_server(monkeypatch)
    env = setup_doctor.run_checks(commands=[])
    assert env["schema"] == "hotato.doctor.v1" and env["ok"] is True
    m = _by_name(env)["local model"]
    assert m["status"] == "off" and m["fix"] == llm.HOW_TO_START


def test_for_a_model_command_makes_the_server_binding(monkeypatch):
    _no_server(monkeypatch)
    env = setup_doctor.run_checks(["judge"], commands=[_cmd("judge")])
    assert env["ok"] is False
    m = _by_name(env)["local model"]
    assert m["status"] == "missing" and "no answer from http://127.0.0.1:9/v1" in m["detail"]
    assert "not ready for judge" in setup_doctor.render_text(env)


def test_doctor_judge_needs_a_local_server_that_answers(monkeypatch, server):
    # HOTATO_LLM_MODEL set and nothing listening: not ready, never a promise
    _no_server(monkeypatch)
    monkeypatch.setenv("HOTATO_LLM_MODEL", "any")
    env = setup_doctor.run_checks(["judge"], commands=[_cmd("judge")])
    m = _by_name(env)["local model"]
    assert env["ok"] is False and m["status"] == "missing"
    assert "no answer from http://127.0.0.1:9/v1" in m["detail"] and m["fix"] == llm.HOW_TO_START
    assert cli.main(["doctor", "--for", "judge"]) == 1
    # the same name with a server that answers: ready, the configured name shown
    server()
    env = setup_doctor.run_checks(["judge"], commands=[_cmd("judge")])
    assert env["ok"] is True
    assert _by_name(env)["local model"]["detail"].startswith("any at http://127.0.0.1:")


def test_ready_when_the_server_answers(server):
    server()
    env = setup_doctor.run_checks(["judge"], commands=[_cmd("judge")])
    assert env["ok"] is True
    assert _by_name(env)["local model"]["detail"].startswith("qwen2.5:7b at http://127.0.0.1:")


def test_a_missing_extra_is_binding_only_for_the_named_command(monkeypatch):
    _no_server(monkeypatch)
    cmds = [_cmd("simulate", ("no_such_module_xyz",), "sim")]
    loose = setup_doctor.run_checks(commands=cmds)
    assert loose["ok"] and _by_name(loose)["hotato simulate"]["status"] == "off"
    strict = setup_doctor.run_checks(["simulate"], commands=cmds)
    row = _by_name(strict)["hotato simulate"]
    assert not strict["ok"] and row["status"] == "missing" and row["fix"] == "pip install 'hotato[sim]'"


def test_for_an_unknown_command_is_refused(monkeypatch):
    _no_server(monkeypatch)
    with pytest.raises(ValueError, match="no command named nope"):
        setup_doctor.run_checks(["nope"], commands=[])


def test_cached_weights_are_found(tmp_path):
    snap = tmp_path / "hf" / "models--hexgrad--Kokoro-82M" / "snapshots" / "abc"
    snap.mkdir(parents=True)
    assert setup_doctor.cached("hexgrad/Kokoro-82M") == str(snap.parent.parent)
    assert setup_doctor.cached("Systran/faster-whisper-small") is None


def _cli(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = cli.main(argv)
        except SystemExit as e:
            rc = e.code
    return rc, out.getvalue(), err.getvalue()


def test_doctor_cli_json_and_exit_codes(monkeypatch):
    _no_server(monkeypatch)
    rc, out, _ = _cli(["doctor", "--format", "json"])
    assert rc == 0 and json.loads(out)["schema"] == "hotato.doctor.v1"
    rc, _, err = _cli(["doctor", "--for", "nope"])
    assert rc == 2 and "no command named nope" in err


def test_models_pull_goes_to_the_local_ollama(server):
    h = server(ollama=True)
    rc, out, _ = _cli(["models", "pull", "qwen2.5:7b", "--format", "json"])
    assert rc == 0 and json.loads(out)["status"] == "success"
    assert h.pulls == [{"model": "qwen2.5:7b", "stream": False}]


def test_models_pull_refuses_a_server_that_is_not_ollama(server):
    server(ollama=False)
    rc, _, err = _cli(["models", "pull", "qwen2.5:7b"])
    assert rc == 2 and "is not an Ollama server" in err and "llama-server -m" in err


def test_models_pull_refuses_a_remote_server(monkeypatch):
    monkeypatch.setenv("HOTATO_LLM_URL", "http://93.184.216.34:11434/v1")
    rc, _, err = _cli(["models", "pull", "qwen2.5:7b"])
    assert rc == 2 and "local models only" in err


def test_models_pull_whisper_size_is_checked():
    with pytest.raises(ValueError, match="whisper size must be one of"):
        setup_doctor.pull("whisper:huge")


def test_models_list_without_a_server(monkeypatch, tmp_path):
    _no_server(monkeypatch)
    (tmp_path / "hf" / "models--Systran--faster-whisper-tiny" / "snapshots" / "x").mkdir(parents=True)
    rc, out, _ = _cli(["models", "list", "--format", "json"])
    data = json.loads(out)
    assert rc == 0 and data["server"] is None and "server_error" in data
    assert [m["model"] for m in data["cached"]] == ["Systran/faster-whisper-tiny"]


def test_doctor_reads_and_never_writes(monkeypatch, tmp_path):
    _no_server(monkeypatch)
    setup_doctor.run_checks(commands=[])
    assert not os.path.exists(tmp_path / "home")


def test_the_1x_form_with_a_recording_prints_the_retire_line(monkeypatch):
    _no_server(monkeypatch)
    rc, out, err = _cli(["doctor", "call.wav"])
    assert rc == 2 and out == ""
    assert "hotato doctor was removed in 2.0.0" in err and "check" in err
