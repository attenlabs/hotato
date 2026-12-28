"""Three repairs: `cloud push` prints no password or token, sends its token to
no other address after a redirect, and `unpack --force` knows hotato's own
attestation.json. Every key and password is made up; every server is on 127.0.0.1."""

import argparse
import contextlib
import hashlib
import json
import socket
import threading
import traceback
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from hotato import attest, cloud_cli, contract

SECRET = "TESTKEY-1234-made-up"
PASSWORD = "PASSWORD-5678-made-up"


@pytest.fixture(autouse=True)
def _this_machine_only(monkeypatch):
    """No proxy and no name lookup: nothing in this file leaves the machine."""
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    monkeypatch.setenv("NO_PROXY", "*")
    real = socket.getaddrinfo

    def local(host, *a, **k):
        if host not in ("127.0.0.1", "localhost", "::1"):
            raise socket.gaierror(-2, "Name or service not known")
        return real(host, *a, **k)

    monkeypatch.setattr(socket, "getaddrinfo", local)


@pytest.fixture
def run_file(tmp_path):
    path = tmp_path / "run.json"
    path.write_text(json.dumps({"schema": cloud_cli.TESTRUN}))
    return str(path)


def _push(url, run_file, capsys, caplog):
    """Run the real command; return (exit code, everything a terminal or log would show)."""
    args = argparse.Namespace(url=url, project="p", token=SECRET, path=run_file,
                              allow_insecure=True)
    try:
        rc, crash = cloud_cli._cmd_push(args), ""
    except Exception:  # an uncaught error ends as a traceback on the terminal
        rc, crash = 1, traceback.format_exc()
    shown = capsys.readouterr()
    return rc, shown.out + shown.err + crash + caplog.text


# ---------------------------------------------------- 1: nothing secret printed

@pytest.mark.parametrize("address", [
    "127.0.0.1", "127.0.0.1/team/hotato", "127.0.0.1:9", "127.0.0.1:9/team/hotato",
    "[::1]", "[::1]:9/team/hotato",
])
def test_push_prints_no_password_with_or_without_a_port(address, run_file, capsys, caplog):
    rc, text = _push(f"http://u:{PASSWORD}@{address}", run_file, capsys, caplog)
    assert PASSWORD not in text and SECRET not in text
    assert rc == 2
    assert "must not hold a user name or password" in text  # refused before any request


def test_push_does_not_print_a_token_the_server_repeats(run_file):
    lines = []
    rc = cloud_cli.push(run_file, "http://127.0.0.1:9", "p", SECRET,
                        out=lines.append,
                        poster=lambda url, token, body: (500, f"bad request to {url} with {token}"))
    assert rc == 1
    assert SECRET not in "\n".join(lines)


# ------------------------------------------- 2: the token follows no redirect

class _Recorder(BaseHTTPRequestHandler):
    def _answer(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length).decode("utf-8", "replace") if length else ""
        self.server.seen.append((self.command, self.path, str(self.headers), body))
        code, location = self.server.answer
        self.send_response(code)
        if location:
            self.send_header("Location", location)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")

    do_GET = do_POST = do_PUT = _answer

    def log_message(self, *a):
        pass


@contextlib.contextmanager
def _server(code, location=None):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Recorder)
    srv.seen, srv.answer = [], (code, location)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield srv
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(5)


@pytest.mark.parametrize("code", [301, 302, 307, 308])
def test_push_does_not_send_the_token_to_another_server(code, run_file, capsys, caplog):
    with _server(201) as second:
        target = f"http://127.0.0.1:{second.server_port}/api/v1/projects/p/testruns?next=1"
        with _server(code, target) as first:
            rc, text = _push(f"http://127.0.0.1:{first.server_port}", run_file, capsys, caplog)
            assert SECRET in repr(first.seen)  # the push did reach the server the user gave
        # no header, address or body of the second server holds the token
        assert SECRET not in repr(second.seen)
        assert second.seen == []  # nothing at all is sent on
        assert rc == 2
        assert "redirect" in text and f"127.0.0.1:{second.server_port}" in text
        assert "--url" in text and SECRET not in text


@pytest.mark.parametrize("target", [
    "http://a.example/x",        # https, then http
    "https://a.example:8443/x",  # another port
    "https://b.example/x",       # another host
    "https://a.example/y",       # the same server: a POST sent on as a GET is no push
])
def test_push_request_is_never_sent_on(target):
    req = urllib.request.Request("https://a.example/x", data=b"{}", method="POST",
                                 headers={"Authorization": f"Bearer {SECRET}"})
    with pytest.raises(cloud_cli.RedirectRefused) as refused:
        cloud_cli._NoRedirect().redirect_request(req, None, 302, "Found", {}, target)
    assert SECRET not in str(refused.value)


# ------------------------- 3: --force knows hotato's own attestation.json

def _pack(path):
    body = b"made up"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("contract.json", "{}")
        zf.writestr("a.txt", body)
        zf.writestr(contract.MANIFEST_NAME, json.dumps({
            "contract.json": hashlib.sha256(b"{}").hexdigest(),
            "a.txt": hashlib.sha256(body).hexdigest()}))
    return str(path)


def test_force_unpack_replaces_a_folder_with_hotatos_own_attestation(tmp_path):
    pack = _pack(tmp_path / "p.hotato")
    out = tmp_path / "out"
    contract.unpack_contract(pack, str(out))
    (out / attest.ATTESTATION_NAME).write_text("{}")  # what `hotato contract attest` writes
    contract.unpack_contract(pack, str(out), force=True)
    assert sorted(p.name for p in out.iterdir()) == ["a.txt", "contract.json"]


def test_force_unpack_still_refuses_a_foreign_file_beside_the_attestation(tmp_path):
    pack = _pack(tmp_path / "p.hotato")
    out = tmp_path / "out"
    contract.unpack_contract(pack, str(out))
    (out / attest.ATTESTATION_NAME).write_text("{}")
    (out / "my-notes.txt").write_text("keep")
    with pytest.raises(ValueError, match="will not replace") as refused:
        contract.unpack_contract(pack, str(out), force=True)
    assert "my-notes.txt" in str(refused.value)
    assert attest.ATTESTATION_NAME not in str(refused.value)
    assert (out / "my-notes.txt").read_text() == "keep"
    assert (out / attest.ATTESTATION_NAME).exists()
