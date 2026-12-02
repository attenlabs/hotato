"""The open judge: an open-weights model on the user's own machine scores every
judged rubric, over native Ollama or any OpenAI-compatible server, with no
third-party API and no other network call.

Everything here runs against a FAKE local HTTP server (stdlib
``ThreadingHTTPServer`` on 127.0.0.1) that speaks both API shapes, so the real
shipped HTTP clients are exercised end to end without a model.
"""
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from hotato import cli
from hotato import rubric as R

# =========================================================================
# Fake local judge server (both API shapes)
# =========================================================================


def _verdict(v="pass", rationale="the agent thanked the caller", turn=0,
             quote="thank you so much"):
    return json.dumps({"verdict": v, "rationale": rationale,
                       "citations": [{"turn": turn, "quote": quote}]})


class FakeJudgeServer:
    """Serves ``/api/chat`` + ``/api/tags`` (native Ollama) and
    ``/v1/chat/completions`` (OpenAI-compatible). Replies come from a queue of
    content strings (the last one repeats); every request body is recorded."""

    def __init__(self, replies, *, digest="sha256:aaaa", delay=0.0,
                 fingerprint="fp_local_1", served_model=None, redirect_to=None,
                 missing_model=False):
        self.redirect_to = redirect_to
        self.missing_model = missing_model
        self.replies = list(replies)
        self.digest = digest
        self.delay = delay
        self.fingerprint = fingerprint
        self.served_model = served_model
        self.requests = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):  # keep test output clean
                pass

            def _send(self, obj):
                body = json.dumps(obj).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _redirect(self):
                self.send_response(302)
                self.send_header("Location", outer.redirect_to + self.path)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_GET(self):
                if outer.redirect_to:
                    return self._redirect()
                if self.path == "/api/tags":
                    self._send({"models": [{"name": "judge-model:4b",
                                            "model": "judge-model:4b",
                                            "digest": outer.digest}]})
                else:
                    self.send_error(404)

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                payload = json.loads(self.rfile.read(n) or b"{}")
                outer.requests.append({"path": self.path, "body": payload})
                if outer.redirect_to:
                    return self._redirect()
                if outer.missing_model and self.path == "/api/chat":
                    body = json.dumps({"error": "model not found"}).encode()
                    self.send_response(404)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if outer.delay:
                    time.sleep(outer.delay)
                idx = min(len(outer.requests) - 1, len(outer.replies) - 1)
                content = outer.replies[idx]
                if self.path == "/api/chat":
                    self._send({"model": payload.get("model"),
                                "message": {"role": "assistant", "content": content},
                                "done": True})
                elif self.path == "/v1/chat/completions":
                    env = {"id": "c1", "object": "chat.completion",
                           "model": outer.served_model or payload.get("model"),
                           "choices": [{"index": 0, "finish_reason": "stop",
                                        "message": {"role": "assistant",
                                                    "content": content}}]}
                    if outer.fingerprint:
                        env["system_fingerprint"] = outer.fingerprint
                    self._send(env)
                else:
                    self.send_error(404)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self._t = threading.Thread(target=self.httpd.serve_forever,
                                   kwargs={"poll_interval": 0.05}, daemon=True)

    def __enter__(self):
        self._t.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()

    @property
    def ollama_url(self):
        return f"http://127.0.0.1:{self.port}"

    @property
    def openai_url(self):
        return f"http://127.0.0.1:{self.port}/v1"


def _judge(shape, srv, **kw):
    if shape == "ollama":
        return R.OllamaJudge(model="judge-model:4b", endpoint=srv.ollama_url, **kw)
    return R.OpenAICompatJudge("judge-model-4b", srv.openai_url, **kw)


def _rubric(rid="polite"):
    return {"id": rid, "kind": "judge_rubric", "criterion": "was the agent polite?",
            "evidence": ["transcript"],
            "evaluation": {"repetitions": 1, "confidence_required": 0.5}}


_TX = [{"role": "caller", "text": "my order is late"},
       {"role": "agent", "text": "thank you so much for waiting, it ships today"}]


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch, tmp_path):
    for k in (R.JUDGE_ENV, R.ENDPOINT_ENV, R.MODEL_ENV, R.JUDGE_EGRESS_ENV,
              "HOTATO_JUDGE_PROVIDER"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))


SHAPES = ["ollama", "openai-compat"]


# =========================================================================
# One-value judge syntax
# =========================================================================

def test_parse_judge_spec_forms():
    assert R.parse_judge_spec("ollama:qwen3:4b-instruct-2507-q4_K_M") == {
        "provider": "ollama", "model": "qwen3:4b-instruct-2507-q4_K_M",
        "endpoint": None}
    assert R.parse_judge_spec("ollama") == {"provider": "ollama", "model": None,
                                            "endpoint": None}
    assert R.parse_judge_spec("ollama:http://127.0.0.1:11500#m:1b") == {
        "provider": "ollama", "model": "m:1b", "endpoint": "http://127.0.0.1:11500"}
    assert R.parse_judge_spec(
        "openai-compat:http://localhost:8000/v1#Qwen/Qwen3-4B-Instruct-2507") == {
        "provider": "openai-compat", "model": "Qwen/Qwen3-4B-Instruct-2507",
        "endpoint": "http://localhost:8000/v1"}


@pytest.mark.parametrize("bad", [
    "openai-compat:http://localhost:8000/v1",      # no model
    "openai-compat:localhost:8000#m",              # no scheme
    "ollama:http://localhost:11434",               # url form without model
    "llamafile:whatever",                          # unknown kind
    "",
])
def test_parse_judge_spec_rejects_bad_values(bad):
    with pytest.raises(ValueError):
        R.parse_judge_spec(bad)


def test_non_local_openai_compat_needs_egress_opt_in():
    with pytest.raises(R.EgressRefused):
        R.OpenAICompatJudge("m", "http://gpu-box.example.com:8000/v1")
    j = R.OpenAICompatJudge("m", "http://gpu-box.example.com:8000/v1",
                            egress_opt_in=True)
    assert j.provider == "openai-compat"
    assert R.OpenAICompatJudge("m", "http://localhost:8000/v1").provider == "openai-compat"


def test_default_model_is_documented_with_its_licence():
    assert R.DEFAULT_JUDGE_MODEL == "qwen3:4b-instruct-2507-q4_K_M"
    assert R.DEFAULT_JUDGE_HF_MODEL == "Qwen/Qwen3-4B-Instruct-2507"
    assert R.DEFAULT_JUDGE_MODEL_LICENSE == "Apache-2.0"


# =========================================================================
# Both API shapes end to end: request shape + provenance
# =========================================================================

def test_openai_compat_request_and_provenance(tmp_path):
    with FakeJudgeServer([_verdict()], served_model="judge-model-4b-q4") as srv:
        res = R.evaluate_rubric(_rubric(), transcript=_TX, judge=_judge("openai-compat", srv),
                                cache=R.VerdictCache(str(tmp_path / "c")))
    assert res["status"] == "PASS"
    body = srv.requests[0]["body"]
    assert srv.requests[0]["path"] == "/v1/chat/completions"
    assert body["temperature"] == 0 and body["seed"] == R.JUDGE_SEED
    assert body["response_format"]["type"] == "json_schema"
    assert body["response_format"]["json_schema"]["strict"] is True
    assert body["response_format"]["json_schema"]["schema"] == R.VERDICT_JSON_SCHEMA
    j = res["judge"]
    assert j["provider"] == "openai-compat" and j["model"] == "judge-model-4b"
    assert j["seed"] == R.JUDGE_SEED
    assert j["prompt_sha256"] == R.prompt_sha256()
    assert j["response_schema_sha256"] == R.response_schema_sha256()
    assert j["system_fingerprint"] == "fp_local_1"
    assert j["served_model"] == "judge-model-4b-q4"
    assert j["model_digest"] is None      # the API reports no weights digest


def test_native_ollama_request_and_provenance(tmp_path):
    with FakeJudgeServer([_verdict("fail", "no thanks given")],
                         digest="sha256:feed") as srv:
        res = R.evaluate_rubric(_rubric(), transcript=_TX, judge=_judge("ollama", srv))
    assert res["status"] == "FAIL"
    chat = [r for r in srv.requests if r["path"] == "/api/chat"][0]["body"]
    assert chat["format"] == R.VERDICT_JSON_SCHEMA
    assert chat["options"] == {"temperature": 0, "seed": R.JUDGE_SEED}
    assert chat["stream"] is False
    j = res["judge"]
    assert j["provider"] == "ollama" and j["model_digest"] == "sha256:feed"
    assert j["seed"] == R.JUDGE_SEED
    assert j["response_schema_sha256"] == R.response_schema_sha256()


def test_rescore_names_the_judge_change(tmp_path):
    """A re-score (--no-cache) against a verdict cached under different weights
    says which judge field changed, not only that the verdict moved."""
    cache = R.VerdictCache(str(tmp_path / "c"))
    with FakeJudgeServer([_verdict()], digest="sha256:old") as srv:
        R.evaluate_rubric(_rubric(), transcript=_TX, judge=_judge("ollama", srv),
                          cache=cache)
    with FakeJudgeServer([_verdict()], digest="sha256:new") as srv:
        res = R.evaluate_rubric(_rubric(), transcript=_TX, judge=_judge("ollama", srv),
                                cache=cache, no_cache=True)
    drift = res["judge"]["drift"]
    assert drift["judge_changed"] == {
        "model_digest": {"cached": "sha256:old", "fresh": "sha256:new"}}
    assert drift["cached_status"] == drift["fresh_status"] == "PASS"


# =========================================================================
# Bad JSON -> one repair -> clear failure; server down; timeout
# =========================================================================

@pytest.mark.parametrize("shape", SHAPES)
def test_bad_json_is_repaired_once(shape):
    with FakeJudgeServer(["not json at all", _verdict()]) as srv:
        res = R.evaluate_rubric(_rubric(), transcript=_TX, judge=_judge(shape, srv))
    posts = [r for r in srv.requests if r["path"] != "/api/tags"]
    assert res["status"] == "PASS"
    assert len(posts) == 2
    assert "NOT a valid JSON verdict" in posts[1]["body"]["messages"][-1]["content"]


@pytest.mark.parametrize("shape", SHAPES)
@pytest.mark.parametrize("bad", [
    "not json at all",
    'Sure! {"verdict": "pass", "rationale": "x", "citations": []}',  # prose around it
    '{"verdict": "yes", "rationale": "x", "citations": []}',          # not in the enum
    '{"verdict": "pass", "rationale": "x", "citations": [], "score": 9}',  # extra key
    '{"verdict": "pass"}',                                            # missing keys
])
def test_bad_json_twice_is_a_clear_error(shape, bad):
    with FakeJudgeServer([bad]) as srv:
        res = R.evaluate_rubric(_rubric(), transcript=_TX, judge=_judge(shape, srv))
    posts = [r for r in srv.requests if r["path"] != "/api/tags"]
    assert len(posts) == 2                      # the first try + exactly one repair
    assert res["status"] == "ERROR"
    assert "after a repair retry" in res["rationale"]
    assert res["judge"]["votes"] == []


def test_schema_violation_reasons():
    assert R.schema_violation(json.loads(_verdict())) is None
    assert "unexpected key" in R.schema_violation(
        {"verdict": "pass", "rationale": "", "citations": [], "x": 1})
    assert "citation 0" in R.schema_violation(
        {"verdict": "pass", "rationale": "", "citations": [{"turn": "1", "quote": "q"}]})


def _closed_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.mark.parametrize("shape", SHAPES)
def test_server_down_is_a_clear_error(shape):
    port = _closed_port()
    if shape == "ollama":
        judge = R.OllamaJudge(model="m", endpoint=f"http://127.0.0.1:{port}")
    else:
        judge = R.OpenAICompatJudge("m", f"http://127.0.0.1:{port}/v1")
    res = R.evaluate_rubric(_rubric(), transcript=_TX, judge=judge)
    assert res["status"] == "ERROR"
    assert "unreachable" in res["rationale"]
    assert str(port) in res["rationale"]


@pytest.mark.parametrize("shape", SHAPES)
def test_timeout_is_honoured(shape):
    with FakeJudgeServer([_verdict()], delay=2.0) as srv:
        t0 = time.monotonic()
        res = R.evaluate_rubric(_rubric(), transcript=_TX,
                                judge=_judge(shape, srv, timeout=0.3))
        elapsed = time.monotonic() - t0
    assert res["status"] == "ERROR"
    assert "timed out" in res["rationale"]
    assert elapsed < 1.9          # gave up well before the 2 s reply


# =========================================================================
# CLI: --judge, $HOTATO_JUDGE, and the offline guarantee
# =========================================================================

def _files(tmp_path):
    rf = tmp_path / "rubrics.json"
    rf.write_text(json.dumps({"version": 1, "rubrics": [_rubric()]}), encoding="utf-8")
    tf = tmp_path / "t.json"
    tf.write_text(json.dumps(_TX), encoding="utf-8")
    return str(rf), str(tf)


def test_cli_judge_flag_openai_compat(tmp_path, capsys):
    rf, tf = _files(tmp_path)
    with FakeJudgeServer([_verdict()]) as srv:
        code = cli.main(["rubric", "run", "--rubrics", rf, "--transcript", tf,
                         "--judge", f"openai-compat:{srv.openai_url}#judge-model-4b",
                         "--no-store", "--format", "json"])
    env = json.loads(capsys.readouterr().out)
    assert code == 0
    r = env["results"][0]
    assert r["status"] == "PASS" and r["judge"]["provider"] == "openai-compat"


def test_cli_env_judge_ollama(tmp_path, capsys, monkeypatch):
    rf, tf = _files(tmp_path)
    with FakeJudgeServer([_verdict()]) as srv:
        monkeypatch.setenv(R.JUDGE_ENV, f"ollama:{srv.ollama_url}#judge-model:4b")
        code = cli.main(["rubric", "run", "--rubrics", rf, "--transcript", tf,
                         "--no-store", "--format", "json"])
    r = json.loads(capsys.readouterr().out)["results"][0]
    assert code == 0 and r["judge"]["provider"] == "ollama"
    assert r["judge"]["model"] == "judge-model:4b"
    assert r["judge"]["model_digest"] == "sha256:aaaa"


def test_cli_judge_flag_with_part_flags_is_refused(tmp_path):
    rf, tf = _files(tmp_path)
    code = cli.main(["rubric", "run", "--rubrics", rf, "--transcript", tf,
                     "--judge", "ollama:m", "--judge-model", "other"])
    assert code == 2


def test_cli_remote_openai_compat_refused_without_opt_in(tmp_path):
    rf, tf = _files(tmp_path)
    code = cli.main(["rubric", "run", "--rubrics", rf, "--transcript", tf,
                     "--judge", "openai-compat:https://api.example.com/v1#m"])
    assert code == 2


class NonLocalSocket(AssertionError):
    pass


_LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost"}


def _guard_sockets(monkeypatch, attempts):
    """Fail on any socket connection (or DNS lookup) that is not loopback."""
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex
    real_getaddrinfo = socket.getaddrinfo

    def _check(sock, address):
        if sock.family == getattr(socket, "AF_UNIX", None):  # absent on Windows
            return
        host = address[0] if isinstance(address, tuple) else address
        if host not in _LOCAL_HOSTS:
            attempts.append(address)
            raise NonLocalSocket(f"non-local socket during a judged run: {address!r}")

    def connect(sock, address):
        _check(sock, address)
        return real_connect(sock, address)

    def connect_ex(sock, address):
        _check(sock, address)
        return real_connect_ex(sock, address)

    def getaddrinfo(host, *a, **k):
        if host not in _LOCAL_HOSTS and host is not None:
            attempts.append(("dns", host))
            raise NonLocalSocket(f"non-local name lookup during a judged run: {host!r}")
        return real_getaddrinfo(host, *a, **k)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)


@pytest.mark.parametrize("shape", SHAPES)
def test_open_judge_run_makes_no_non_local_network_call(tmp_path, capsys, monkeypatch, shape):
    """With an open judge configured, scoring touches nothing but the local
    judge server: every socket connect and name lookup is checked, and an
    ambient HTTP proxy (which does not exempt localhost) is skipped."""
    import urllib.request

    from hotato import capture
    # Let the run install its process-wide opener under the proxy variables
    # below (as a real first network call would), and restore the previous
    # opener afterwards so no proxied opener leaks into other tests.
    capture._ensure_safe_opener()
    monkeypatch.setattr(capture, "_SAFE_OPENER_INSTALLED", False)
    monkeypatch.setattr(urllib.request, "_opener", None)
    rf, tf = _files(tmp_path)
    attempts = []
    with FakeJudgeServer([_verdict()]) as srv:
        spec = (f"openai-compat:{srv.openai_url}#judge-model-4b" if shape == "openai-compat"
                else f"ollama:{srv.ollama_url}#judge-model:4b")
        for var in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy"):
            monkeypatch.setenv(var, "http://proxy.example.net:3128")
        for var in ("NO_PROXY", "no_proxy", "HOTATO_NO_PROXY"):
            monkeypatch.delenv(var, raising=False)
        _guard_sockets(monkeypatch, attempts)
        # the guard itself works: a non-local connect is caught
        with pytest.raises(NonLocalSocket):
            socket.create_connection(("203.0.113.7", 80), timeout=0.1)
        attempts.clear()
        code = cli.main(["rubric", "run", "--rubrics", rf, "--transcript", tf,
                         "--pack", "empathy", "--judge", spec,
                         "--cache-dir", str(tmp_path / "cache"), "--format", "json"])
    env = json.loads(capsys.readouterr().out)
    assert attempts == []
    assert code == 0
    assert [r["status"] for r in env["results"]] == ["PASS", "PASS"]
    assert all(r["judge"]["provider"] == shape for r in env["results"])
    assert srv.requests, "the local judge server was used"


def test_simulated_test_judge_runs_at_temperature_zero_with_seed():
    """``hotato test run <cases>``: the judge LLM is built at temperature 0 with
    the fixed seed; ``openai-compat`` names any OpenAI-compatible server."""
    from hotato import sim_test as ST
    with FakeJudgeServer(['{"verdicts": []}']) as srv:
        judge = ST.make_llm("openai-compat", "judge-model-4b", srv.openai_url,
                            env={}, temperature=0.0, seed=R.JUDGE_SEED)
        caller = ST.make_llm("openai-compat", "judge-model-4b", srv.openai_url, env={})
        judge.chat("s", [{"role": "user", "content": "u"}])
        caller.chat("s", [{"role": "user", "content": "u"}])
    j_body, c_body = srv.requests[0]["body"], srv.requests[1]["body"]
    assert j_body["temperature"] == 0.0 and j_body["seed"] == R.JUDGE_SEED
    assert c_body["temperature"] == 0.2 and "seed" not in c_body


@pytest.mark.parametrize("value", ["0", "-1"])
def test_cli_non_positive_judge_timeout_is_refused(tmp_path, value):
    rf, tf = _files(tmp_path)
    code = cli.main(["rubric", "run", "--rubrics", rf, "--transcript", tf,
                     "--judge", "ollama:m", "--judge-timeout", value])
    assert code == 2


def test_simulated_test_judge_honours_the_timeout():
    from hotato import sim_test as ST
    with FakeJudgeServer(['{"verdicts": []}'], delay=2.0) as srv:
        judge = ST.make_llm("openai-compat", "m", srv.openai_url, env={},
                            temperature=0.0, seed=R.JUDGE_SEED, timeout=0.3)
        t0 = time.monotonic()
        with pytest.raises(ST.SimError, match="timed out"):
            judge.chat("s", [{"role": "user", "content": "u"}])
        assert time.monotonic() - t0 < 1.9


@pytest.mark.parametrize("shape", SHAPES)
def test_redirect_to_another_host_is_refused_with_no_outbound_connection(monkeypatch, shape):
    attempts = []
    with FakeJudgeServer([_verdict()],
                         redirect_to="http://judge-elsewhere.example.net:8000") as srv:
        _guard_sockets(monkeypatch, attempts)
        res = R.evaluate_rubric(_rubric(), transcript=_TX, judge=_judge(shape, srv))
    assert attempts == []                       # no lookup, no connect off-box
    assert res["status"] == "ERROR"
    assert "redirected to" in res["rationale"]
    assert "judge-elsewhere.example.net" in res["rationale"]
    assert "--judge-egress-opt-in" in res["rationale"]


def test_redirect_guard_allows_the_configured_host_or_the_opt_in():
    guard = R._judge_redirect_guard("http://127.0.0.1:8000/v1/chat/completions",
                                    allow_other_host=False)
    guard("http://127.0.0.1:8000/v1/chat/completions/")     # same host: followed
    with pytest.raises(R.JudgeError, match="redirected to"):
        guard("http://203.0.113.9/v1/chat/completions")
    R._judge_redirect_guard("http://127.0.0.1:8000/v1", allow_other_host=True)(
        "http://203.0.113.9/v1")                            # opted in: followed


def test_missing_default_model_names_the_pull_command():
    with FakeJudgeServer([_verdict()], missing_model=True) as srv:
        res = R.evaluate_rubric(_rubric(), transcript=_TX,
                                judge=R.OllamaJudge(endpoint=srv.ollama_url))
    assert res["status"] == "ERROR"
    assert "ollama pull qwen3:4b-instruct-2507-q4_K_M" in res["rationale"]
    assert "'qwen3:4b-instruct-2507-q4_K_M' is not in Ollama" in res["rationale"]


def test_env_judge_overriding_a_pinned_model_prints_one_notice(monkeypatch, capsys):
    rub = _rubric()
    rub["evaluation"]["model"] = "pinned-model:1b"
    with FakeJudgeServer([_verdict()]) as srv:
        monkeypatch.setenv(R.JUDGE_ENV, f"ollama:{srv.ollama_url}#judge-model:4b")
        res = R.evaluate_rubric(rub, transcript=_TX)
    err = capsys.readouterr().err
    assert res["judge"]["model"] == "judge-model:4b"     # the override holds
    notices = [ln for ln in err.splitlines() if ln.startswith("notice:")]
    assert len(notices) == 1
    assert "judge-model:4b" in notices[0] and "pinned-model:1b" in notices[0]
