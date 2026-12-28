"""One rule for an address and a key, in every command that sends a key: an
address that can name one host to a reader and another to the library is refused
before any lookup or request. Every key is made up; every server is on 127.0.0.1."""

import argparse
import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from hotato import cli, errors

KEY = "test-token-not-a-key"
WORDS = "made-up-words"
REFUSED = "refusing to send the key"


class _Recorder(BaseHTTPRequestHandler):
    def _take(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.server.seen.append(self.path)
        self.send_response(404)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")

    do_GET = do_POST = _take

    def log_message(self, *a):
        pass


@pytest.fixture
def server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Recorder)
    srv.seen = []
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield srv
    srv.shutdown()
    srv.server_close()
    thread.join(5)


@pytest.fixture(autouse=True)
def asked(monkeypatch, tmp_path):
    """No proxy, an empty home, and a record of every connection. Nothing but
    this machine is ever looked up."""
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)
    real_lookup, real_connect, seen = socket.getaddrinfo, socket.create_connection, []

    def lookup(host, *a, **k):
        if host not in ("127.0.0.1", "localhost", "::1"):
            seen.append(("lookup", host))
            raise socket.gaierror(-2, "Name or service not known")
        return real_lookup(host, *a, **k)

    def connect(address, *a, **k):
        seen.append(("connect", address[0]))
        return real_connect(address, *a, **k)

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.setattr(socket, "create_connection", connect)
    return seen


def _address(server, scheme="http"):
    """Reads as this machine's server, with words and an "@" in the path: the
    form in which a password with a "/" hands its first part over as the host."""
    return f"{scheme}://127.0.0.1:{server.server_port}/{WORDS}@other.example"


def _refused(text, server, asked):
    assert REFUSED in text, text
    assert WORDS not in text and KEY not in text, text
    assert server.seen == [] and asked == []


def _run(argv, capsys):
    try:
        rc = cli.main(argv)
    except SystemExit as exc:
        rc = exc.code
    shown = capsys.readouterr()
    return rc, shown.out + shown.err


def test_connect_millis(server, asked, capsys):
    rc, text = _run(["connect", "millis", "--api-key", KEY, "--base-url", _address(server)], capsys)
    assert rc == 2, text
    _refused(text, server, asked)


def test_connect_kore(server, asked, capsys, monkeypatch):
    monkeypatch.setenv("KORE_PROJECT_ID", "project-made-up")
    rc, text = _run(["connect", "kore", "--api-key", KEY, "--base-url", _address(server)], capsys)
    assert rc == 2, text
    _refused(text, server, asked)


def test_scan_from_a_stack(server, asked, capsys, monkeypatch):
    monkeypatch.setenv("GENESYS_CLIENT_ID", "client-made-up")
    monkeypatch.setenv("GENESYS_CLIENT_SECRET", KEY)
    monkeypatch.setenv("GENESYS_API_HOST", _address(server, "https"))
    rc, text = _run(["scan", "--from", "genesys", "--since", "7d", "--dir", "calls",
                     "--allow-mono"], capsys)
    assert rc == 2, text
    _refused(text, server, asked)


def test_import_from_a_vendor_api(server, asked, capsys, monkeypatch):
    monkeypatch.setenv("VAPI_API_KEY", KEY)
    rc, text = _run(["import", "vapi", "--api", "--base-url", _address(server),
                     "--out", "got"], capsys)
    assert rc == 2, text
    _refused(text, server, asked)


def test_judge_run(server, asked, capsys, monkeypatch, tmp_path):
    monkeypatch.setenv("HOTATO_JUDGE_API_KEY", KEY)
    transcript = tmp_path / "t.json"
    transcript.write_text(json.dumps(
        {"segments": [{"role": "agent", "text": "hello", "start": 0.0, "end": 1.0}]}))
    rc, text = _run(["judge", "run", "--pack", "task-completion", "--transcript",
                     str(transcript), "--judge", f"openai-compat:{_address(server)}#m",
                     "--no-cache", "--no-store", "--gate"], capsys)
    assert rc == 2, text
    _refused(text, server, asked)


def test_improve_and_doctor_local_model(server, asked, monkeypatch):
    from hotato import llm

    monkeypatch.setenv("HOTATO_LLM_URL", _address(server))
    monkeypatch.setenv("HOTATO_LLM_API_KEY", KEY)
    with pytest.raises(ValueError) as caught:
        llm.client().chat_json([{"role": "user", "content": "hi"}])
    _refused(str(caught.value), server, asked)


def test_judge_assert_state_lookup(server, asked, monkeypatch):
    from hotato.state_adapter import HttpStateAdapter

    monkeypatch.setenv("STATE_KEY", KEY)
    with pytest.raises(ValueError) as caught:
        HttpStateAdapter(
            base_url=_address(server), allow_http=True,
            resources={"order": {"path_template": "/orders"}},
            auth={"type": "bearer", "token_env": "STATE_KEY"}).query("order")
    _refused(str(caught.value), server, asked)


@pytest.mark.parametrize("remote_allowed", [False, True])
def test_load_caller_run(server, asked, remote_allowed):
    from hotato.commands import load
    from hotato.websocket_transport import connect

    with pytest.raises(ValueError) as caught:
        load._refuse_remote_target(argparse.Namespace(
            allow_remote=remote_allowed, target_ws=_address(server, "ws"),
            header_env=["Authorization=WS_KEY"]))
        connect(_address(server, "ws"), headers={"Authorization": f"Bearer {KEY}"})
    _refused(str(caught.value), server, asked)


def test_prove_replay_agent(server, asked):
    from hotato import replay_hosted

    with pytest.raises(ValueError) as caught:
        replay_hosted.http_json("Vapi", "GET", _address(server),
                                {"authorization": f"Bearer {KEY}"}, None, 5.0)
    _refused(str(caught.value), server, asked)


def test_inspect_config(server, asked):
    from hotato import inspectcfg

    with pytest.raises(ValueError) as caught:
        inspectcfg._http_get_json(_address(server), headers={"Authorization": f"Bearer {KEY}"})
    _refused(str(caught.value), server, asked)


def test_telephony_and_livekit(server, asked):
    from hotato import livekit_session, telephony

    for call in (
            lambda: telephony.UrllibTransport().request(
                "GET", _address(server, "https"),
                headers={"Authorization": f"Bearer {KEY}"}, body=b"", timeout=5.0),
            lambda: livekit_session._validate_url(_address(server, "ws"), True)):
        with pytest.raises(ValueError) as caught:
            call()
        _refused(str(caught.value), server, asked)


@pytest.mark.parametrize("bad", ["\n", "\r\n", "\x85", "\u00a0"])
def test_a_key_that_no_request_can_carry_is_refused_and_not_printed(server, asked, bad):
    from hotato import capture

    with pytest.raises(ValueError) as caught:
        capture._http_get_json(f"http://127.0.0.1:{server.server_port}/a",
                               headers={"Authorization": f"Bearer {KEY}{bad}tail"})
    _refused(str(caught.value), server, asked)


@pytest.mark.parametrize("url", [
    "http://[::1].other.example/", "http://first.example%40other.example/",
    "http://first.example\\other.example/", "http://localhost:.other.example/",
    "https://name:pw@other.example/",
])
def test_the_one_rule(url):
    with pytest.raises(ValueError, match=REFUSED):
        errors.check_key_address(url)


@pytest.mark.parametrize("url", [
    "https://api.vapi.ai/a?b=x%40y", "http://[::1]:8080/v1", "wss://[fe80::1%25eth0]:8/x",
    "http://m\u00fcnchen.example./p%40q", "http://localhost:11434/v1",
])
def test_the_one_rule_keeps_good_addresses(url):
    errors.check_key_address(url)


def test_a_request_without_a_key_is_not_judged():
    errors.check_key_request("https://a.example/x@y", {"Accept": "*/*", "User-Agent": "h"})


@pytest.mark.parametrize("netloc", [
    "[::1].other.example:80", "other.example[::1]:80", "[::1]other.example",
    "[fe80::1%25eth0]x%40other.example",
])
def test_the_one_rule_on_a_python_that_keeps_text_outside_the_brackets(netloc, monkeypatch):
    # Python 3.12.0; newer releases refuse such an address inside urlsplit.
    monkeypatch.setattr("urllib.parse.urlsplit",
                        lambda url: argparse.Namespace(netloc=netloc, port=None))
    assert errors.address_fault(f"http://{netloc}/") is not None
