"""hotato.llm: the local LLM seam over an OpenAI-compatible endpoint."""

from __future__ import annotations

import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from hotato import llm


class _Fake(BaseHTTPRequestHandler):
    reply = '{"ok": true}'
    seen: list = []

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
            self._send(200, {"object": "list", "data": [{"id": "local-7b"}, {"id": "other"}]})
        else:
            self._send(404, {"error": "no"})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        req = json.loads(self.rfile.read(n))
        type(self).seen.append((self.path, req, self.headers.get("Authorization")))
        if req["messages"][-1]["content"] == "boom":
            self._send(500, {"error": "model crashed"})
            return
        self._send(200, {"model": req["model"], "usage": {"total_tokens": 3},
                         "choices": [{"message": {"role": "assistant", "content": type(self).reply},
                                      "finish_reason": "stop"}]})


@pytest.fixture
def server(monkeypatch, tmp_path):
    monkeypatch.setenv("HOTATO_HOME", str(tmp_path))
    for k in (llm.URL_ENV, llm.MODEL_ENV, llm.TIMEOUT_ENV, llm.KEY_ENV, llm.ALLOW_REMOTE_ENV):
        monkeypatch.delenv(k, raising=False)
    _Fake.seen = []
    _Fake.reply = '{"ok": true}'
    srv = HTTPServer(("127.0.0.1", 0), _Fake)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}/v1"
    srv.shutdown()
    srv.server_close()


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def test_chat_against_a_local_server(server, monkeypatch):
    monkeypatch.setenv(llm.URL_ENV, server)
    c = llm.client()
    assert c.models() == ["local-7b", "other"]
    assert c.model() == "local-7b"  # first listed when none configured
    r = c.chat([{"role": "user", "content": "hi"}])
    assert r.text == '{"ok": true}' and r.model == "local-7b" and r.finish_reason == "stop"
    path, req, auth = _Fake.seen[-1]
    assert path == "/v1/chat/completions"
    assert req["temperature"] == 0.0 and req["seed"] == 0 and req["stream"] is False
    assert auth is None
    assert c.chat_json([{"role": "user", "content": "x"}]) == {"ok": True}
    assert _Fake.seen[-1][1]["response_format"] == {"type": "json_object"}


def test_config_precedence(server, monkeypatch, tmp_path):
    (tmp_path / "llm.json").write_text(json.dumps({"url": server, "model": "from-file",
                                                   "timeout": 5}))
    cfg = llm.config()
    assert (cfg.url, cfg.model, cfg.timeout) == (server, "from-file", 5.0)
    monkeypatch.setenv(llm.MODEL_ENV, "from-env")
    assert llm.config().model == "from-env"
    assert llm.config(model="from-arg").model == "from-arg"
    monkeypatch.setenv(llm.KEY_ENV, "k")
    c = llm.client()
    assert c.complete("hi", system="be terse") == '{"ok": true}'
    _, req, auth = _Fake.seen[-1]
    assert req["model"] == "from-env" and auth == "Bearer k"
    assert req["messages"][0] == {"role": "system", "content": "be terse"}


def test_fenced_json_reply(server, monkeypatch):
    monkeypatch.setenv(llm.URL_ENV, server)
    _Fake.reply = '```json\n{"a": 1}\n```'
    assert llm.client().chat_json([{"role": "user", "content": "x"}]) == {"a": 1}
    _Fake.reply = "not json"
    with pytest.raises(llm.LLMError, match="not JSON"):
        llm.client().chat_json([{"role": "user", "content": "x"}])


def test_http_error_is_an_llm_error(server, monkeypatch):
    monkeypatch.setenv(llm.URL_ENV, server)
    with pytest.raises(llm.LLMError, match="HTTP 500"):
        llm.complete("boom")


def test_no_endpoint_says_how_to_start_one(monkeypatch, tmp_path):
    monkeypatch.setenv("HOTATO_HOME", str(tmp_path))
    monkeypatch.setenv(llm.URL_ENV, f"http://127.0.0.1:{_free_port()}/v1")
    with pytest.raises(llm.LLMUnavailable, match="ollama serve"):
        llm.complete("hi")
    assert llm.client().available() is False
    # handled by the CLI's error contract (exit 2, one line)
    from hotato import errors
    assert isinstance(llm.LLMUnavailable("x"), errors.HANDLED)
    assert isinstance(llm.LLMError("x"), errors.HANDLED)


def test_probe_finds_the_default_ports(monkeypatch, tmp_path, server):
    monkeypatch.setenv("HOTATO_HOME", str(tmp_path))
    dead = f"http://127.0.0.1:{_free_port()}/v1"
    monkeypatch.setattr(llm, "DEFAULT_ENDPOINTS", (dead, server))
    assert llm.client().endpoint() == server
    monkeypatch.setattr(llm, "DEFAULT_ENDPOINTS", (dead,))
    with pytest.raises(llm.LLMUnavailable, match="no local model server found"):
        llm.client().endpoint()


def test_remote_endpoints_are_refused_unless_allowed(monkeypatch, tmp_path):
    monkeypatch.setenv("HOTATO_HOME", str(tmp_path))
    monkeypatch.delenv(llm.ALLOW_REMOTE_ENV, raising=False)
    for url in ("https://api.example.com/v1", "http://8.8.8.8/v1"):
        with pytest.raises(ValueError, match="local models only"):
            llm.client(url=url)
    for url in ("http://localhost:11434/v1", "http://192.168.1.9:8080/v1", "http://box.local/v1",
                "http://[::1]:8080/v1"):
        assert llm.client(url=url).cfg.url == url
    monkeypatch.setenv(llm.ALLOW_REMOTE_ENV, "1")
    assert llm.client(url="https://gpu.example.com/v1").cfg.allow_remote
    with pytest.raises(ValueError, match="http"):
        llm.client(url="file:///etc/passwd")


def test_bad_timeout(monkeypatch, tmp_path):
    monkeypatch.setenv("HOTATO_HOME", str(tmp_path))
    monkeypatch.setenv(llm.TIMEOUT_ENV, "soon")
    with pytest.raises(ValueError, match="timeout"):
        llm.config()


def test_timeout_is_passed_through(monkeypatch, tmp_path):
    monkeypatch.setenv("HOTATO_HOME", str(tmp_path))
    seen = {}

    class R:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode()

    def opener(req, timeout):
        seen["timeout"] = timeout
        return R()

    c = llm.client(url="http://127.0.0.1:9/v1", model="m", timeout=7, opener=opener)
    assert c.complete("hi") == "ok" and seen["timeout"] == 7.0


class _Redirect(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        self.send_response(302)
        self.send_header("Location", "http://198.51.100.7/stolen")
        self.end_headers()

    do_POST = do_GET


def test_a_redirect_is_refused(monkeypatch, tmp_path):
    monkeypatch.setenv("HOTATO_HOME", str(tmp_path))
    srv = HTTPServer(("127.0.0.1", 0), _Redirect)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        c = llm.client(url=f"http://127.0.0.1:{srv.server_address[1]}/v1", api_key="KEY")
        with pytest.raises(llm.LLMError, match="redirect"):
            c.models()
    finally:
        srv.shutdown()
        srv.server_close()


def test_a_proxy_setting_is_not_used_for_a_local_endpoint(server, monkeypatch):
    # a listener that would receive the prompt if the proxy were used
    trap = socket.socket()
    trap.bind(("127.0.0.1", 0))
    trap.listen(1)
    trap.setblocking(False)
    proxy = f"http://127.0.0.1:{trap.getsockname()[1]}"
    for k in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy"):
        monkeypatch.setenv(k, proxy)
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    import urllib.request
    monkeypatch.setattr(urllib.request, "_opener", None)  # urlopen caches its proxy setup
    try:
        assert llm.client(url=server, model="m", timeout=120).complete("SECRET") == '{"ok": true}'
        with pytest.raises(BlockingIOError):
            trap.accept()
    finally:
        trap.close()
