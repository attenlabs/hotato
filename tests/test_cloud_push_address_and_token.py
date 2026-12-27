"""`hotato cloud push`: an address that holds a user name or password is refused
before any name lookup or request; the masking function masks the token only; a
token that ends in a line break is stripped and a token with a control character
inside gets its own error line. Every key and password is made up; every server
is on 127.0.0.1."""

import argparse
import contextlib
import json
import socket
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from hotato import cloud_cli

TOKEN = "abc123secret"
USER = "USER-9012-made-up"
PASSWORD = "PASSWORD-5678-made-up"


@pytest.fixture(autouse=True)
def asked(monkeypatch):
    """No proxy. Every name lookup and every connection is recorded; only this
    machine is answered, so nothing in this file leaves it."""
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    monkeypatch.setenv("NO_PROXY", "*")
    real_lookup, real_connect, seen = socket.getaddrinfo, socket.create_connection, []

    def lookup(host, *a, **k):
        seen.append(("lookup", host))
        if host not in ("127.0.0.1", "localhost", "::1"):
            raise socket.gaierror(-2, "Name or service not known")
        return real_lookup(host, *a, **k)

    def connect(address, *a, **k):
        seen.append(("connect", address[0]))
        return real_connect(address, *a, **k)

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.setattr(socket, "create_connection", connect)
    return seen


@pytest.fixture
def run_file(tmp_path):
    path = tmp_path / "run.json"
    path.write_text(json.dumps({"schema": cloud_cli.TESTRUN}))
    return str(path)


def _push(url, token, run_file, capsys, allow_insecure=True):
    """Run the real command; return (exit code, everything a terminal would show)."""
    args = argparse.Namespace(url=url, project="p", token=token, path=run_file,
                              allow_insecure=allow_insecure)
    try:
        rc, crash = cloud_cli._cmd_push(args), ""
    except Exception:  # an uncaught error ends as a traceback on the terminal
        rc, crash = 1, traceback.format_exc()
    shown = capsys.readouterr()
    return rc, shown.out + shown.err + crash


class _Recorder(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        self.server.seen.append(self.headers.get("Authorization"))
        self.send_response(201)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *a):
        pass


@contextlib.contextmanager
def _server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Recorder)
    srv.seen = []
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield srv
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(5)


# ------------------------------ 1: no user name or password in the address

@pytest.mark.parametrize("address", [
    f"http://{USER}:{PASSWORD}@127.0.0.1:9",      # a password, with a port
    f"http://{USER}:{PASSWORD}@127.0.0.1",        # a password, without a port
    f"http://{USER}:{PASSWORD}@[::1]",            # IPv6 in brackets, without a port
    f"http://{USER}:{PASSWORD}@[::1]:9/team",     # IPv6 in brackets, with a port
    f"http://{PASSWORD}@127.0.0.1:9",             # the secret as the user name only
    f"http://:{PASSWORD}@localhost:9",            # no user name
    f"https://{USER}:{PASSWORD}@hotato.example.com:8443/team",
])
def test_push_refuses_a_user_name_or_password_before_any_lookup(address, run_file, capsys, asked):
    rc, text = _push(address, TOKEN, run_file, capsys)
    assert asked == []  # no name lookup and no connection
    assert USER not in text and PASSWORD not in text and TOKEN not in text
    assert rc == 2
    assert text == ('error: --url must not hold a user name or password, so an "@" is '
                    "refused anywhere in it; the token goes in --token, and an \"@\" that "
                    "belongs to the path is written %40\n")


@pytest.mark.parametrize("address", ["[::1]", "[::1]:9", "127.0.0.1:8080",
                                     "hotato.example.com:8443"])
def test_push_takes_an_ipv6_address_in_brackets_and_a_host_with_a_port(address, run_file):
    lines, sent = [], []

    def poster(url, token, body):
        sent.append((url, token))
        return 201, "{}"

    rc = cloud_cli.push(run_file, f"https://{address}", "p", TOKEN, out=lines.append,
                        poster=poster)
    assert rc == 0, lines
    assert sent == [(f"https://{address}/api/v1/projects/p/testruns", TOKEN)]


def test_push_reaches_a_host_with_a_port(run_file, capsys, asked):
    with _server() as srv:
        rc, text = _push(f"http://127.0.0.1:{srv.server_port}", TOKEN, run_file, capsys)
        assert srv.seen == [f"Bearer {TOKEN}"]
    assert rc == 0 and "pushed 1 artifact(s)" in text
    assert ("connect", "127.0.0.1") in asked


def test_push_asks_for_an_ipv6_address_without_its_brackets(run_file, capsys, monkeypatch):
    tried = []

    def refuse(address, *a, **k):
        tried.append(address)
        raise ConnectionRefusedError(111, "Connection refused")

    monkeypatch.setattr(socket, "create_connection", refuse)
    rc, text = _push("http://[::1]:9", TOKEN, run_file, capsys)
    assert tried == [("::1", 9)]  # the request was tried, with the right host and port
    assert rc == 2 and "Connection refused" in text and "must not hold" not in text


# ------------------------------------------- 2: the token only is masked

@pytest.mark.parametrize("address", ["http://u:2@127.0.0.1:1", "http://e@127.0.0.1:1",
                                     "http://127.0.0.1:1"])
def test_an_error_line_stays_whole_and_the_token_is_masked(address, monkeypatch, capsys):
    def fail(*a, **k):
        raise OSError(f"[Errno -2] Name or service not known ({TOKEN})")

    monkeypatch.setattr(cloud_cli, "push", fail)
    args = argparse.Namespace(url=address, project="p", token=TOKEN, path=".",
                              allow_insecure=False)
    assert cloud_cli._cmd_push(args) == 2
    printed = capsys.readouterr().err
    assert "[Errno -2] Name or service not known (<redacted>)" in printed
    assert TOKEN not in printed


def test_the_masking_function_takes_the_token_only():
    line = f"[Errno -2] Name or service not known; said {TOKEN}"
    assert cloud_cli._scrub(line, TOKEN) == (
        "[Errno -2] Name or service not known; said <redacted>")


# ------------------------------------------ 3: a token with a line break

@pytest.mark.parametrize("ending", ["\n", "\r\n", " \n"])
def test_a_token_that_ends_in_a_line_break_is_stripped(ending, run_file, capsys):
    with _server() as srv:
        rc, text = _push(f"http://127.0.0.1:{srv.server_port}", TOKEN + ending, run_file,
                         capsys)
        assert srv.seen == [f"Bearer {TOKEN}"]
    assert rc == 0 and "pushed 1 artifact(s)" in text and TOKEN not in text


@pytest.mark.parametrize("token", ["abc123\nsecret", "abc123\r\nsecret", "abc\x00123secret",
                                   "abc123\x7fsecret"])
def test_a_token_with_a_control_character_inside_gets_its_own_line(token, run_file, capsys,
                                                                   asked):
    with _server() as srv:
        rc, text = _push(f"http://127.0.0.1:{srv.server_port}", token, run_file, capsys)
        assert srv.seen == []
    assert asked == []  # nothing was sent
    assert rc == 2
    assert "the token holds a line break or control character" in text
    assert "address is not valid" not in text
    assert "abc" not in text and "123" not in text and "secret" not in text


def test_the_address_wording_stays_for_an_address_the_http_library_refuses(run_file, capsys,
                                                                           asked):
    rc, text = _push("http://127.0.0.1:notaport", TOKEN, run_file, capsys)
    assert rc == 2 and "the address is not valid" in text and asked == []


def test_an_error_that_is_not_an_address_error_does_not_blame_the_address(run_file, capsys,
                                                                          asked):
    # a character that no request line can carry
    rc, text = _push("http://127.0.0.1:9/\u20ac", TOKEN, run_file, capsys)
    assert rc == 2 and asked == []
    assert "address is not valid" not in text and "Traceback" not in text
    assert TOKEN not in text and "\u20ac" not in text


# ---------------------- 4: an "@" anywhere in the address, not in its host only

HOST = "hotato.example.com"


@pytest.mark.parametrize("address", [
    f"http://aa:4321/{PASSWORD}@{HOST}",          # a slash in the password
    f"http://aa:4321?{PASSWORD}@{HOST}",          # a question mark
    f"http://aa:4321#{PASSWORD}@{HOST}",          # a hash
    f"http://aa:/{PASSWORD}@{HOST}",              # the slash is its first character
    f"http://{USER}/{PASSWORD}@{HOST}",           # no colon before the slash
    f"https://aa:4321/{PASSWORD}@{HOST}:8443/team",
    f"https://{HOST}/team/{PASSWORD}@x",          # an "@" later in the path
    f"aa:4321/{PASSWORD}@{HOST}",                 # no http:// in front
    f"http://{USER}:{PASSWORD}\uff20{HOST}",      # the full-width form of the sign
    f"http://aa:4321/{PASSWORD}\ufe6b{HOST}",     # the small form of the sign
])
def test_push_refuses_an_at_sign_anywhere_in_the_address(address, run_file, capsys, asked):
    rc, text = _push(address, TOKEN, run_file, capsys)
    assert asked == []  # no name lookup and no connection
    assert PASSWORD not in text and USER not in text and "4321" not in text
    assert TOKEN not in text and "Traceback" not in text
    assert rc == 2 and "--url must not hold a user name or password" in text


@pytest.mark.parametrize("rest", ["/{}@x", "?{}@x", "#{}@x", "/a/b?c={}@x"])
def test_push_sends_nothing_to_the_first_part_of_such_an_address(rest, run_file, capsys, asked):
    with _server() as srv:
        address = f"http://127.0.0.1:{srv.server_port}" + rest.format(PASSWORD)
        rc, text = _push(address, TOKEN, run_file, capsys)
        assert srv.seen == []  # neither the request nor the token arrived
    assert asked == [] and rc == 2
    assert PASSWORD not in text and TOKEN not in text


def test_an_at_sign_in_the_path_is_refused_with_the_way_to_write_it(run_file, capsys, asked):
    with _server() as srv:
        base = f"http://127.0.0.1:{srv.server_port}"
        rc, text = _push(base + "/@team", TOKEN, run_file, capsys)
        assert rc == 2 and asked == [] and srv.seen == []
        assert 'an "@" that belongs to the path is written %40' in text
        rc, text = _push(base + "/%40team", TOKEN, run_file, capsys)  # as the line says
        assert rc == 0 and "pushed 1 artifact(s)" in text
        assert srv.seen == [f"Bearer {TOKEN}"]


# ------------------------------------------------------ 5: a token that is too short

@pytest.mark.parametrize("token", ["e", "or", "err", "refused"])
def test_a_token_that_is_too_short_is_refused_before_any_request(token, run_file, capsys, asked):
    with _server() as srv:
        rc, text = _push(f"http://127.0.0.1:{srv.server_port}", token, run_file, capsys)
        assert srv.seen == []
    assert asked == [] and rc == 2
    assert text == ("error: the token is too short: a token has at least 8 characters "
                    "(see --token and HOTATO_CLOUD_TOKEN)\n")


def test_a_token_of_the_least_length_is_sent(run_file, capsys):
    with _server() as srv:
        rc, _ = _push(f"http://127.0.0.1:{srv.server_port}", "abcd1234", run_file, capsys)
        assert srv.seen == ["Bearer abcd1234"]
    assert rc == 0


# ------------------------------------- 6: every line-break character in a token

@pytest.mark.parametrize("mark", ["\x85", "\u2028", "\u2029", "\x0b", "\x0c", "\x1c", "\x1d",
                                  "\x1e", "\x80", "\x9f"])
def test_a_token_with_any_line_break_character_inside_is_refused(mark, run_file, capsys, asked):
    with _server() as srv:
        rc, text = _push(f"http://127.0.0.1:{srv.server_port}", f"abc123{mark}secret", run_file,
                         capsys)
        assert srv.seen == []
    assert asked == [] and rc == 2
    assert "the token holds a line break or control character" in text
    assert "abc123" not in text and "secret" not in text


@pytest.mark.parametrize("ending", ["\x85", "\u2028", "\u2029"])
def test_a_line_break_character_at_the_end_of_a_token_is_stripped(ending, run_file, capsys):
    with _server() as srv:
        rc, _ = _push(f"http://127.0.0.1:{srv.server_port}", TOKEN + ending, run_file, capsys)
        assert srv.seen == [f"Bearer {TOKEN}"]
    assert rc == 0


# ------------------------------------- 7: an "@" written with a "%" in the host part

@pytest.mark.parametrize("address", [
    f"http://{USER}:{PASSWORD}%40{HOST}:8080",      # %40 is turned back into "@"
    f"http://{USER}%3A{PASSWORD}%40{HOST}",         # the colon written so too
    f"http://{PASSWORD}%40{HOST}",                  # the secret only
    f"http://{USER}:{PASSWORD}%2540{HOST}",         # the "%" itself written %25
    f"http://{USER}%3A{PASSWORD}%2540{HOST}",
    f"http://{USER}%3A{PASSWORD}%EF%BC%A0{HOST}",   # the full-width sign
    f"http://{USER}%3A\n{PASSWORD}%40{HOST}",       # a line break inside
    f"ht\ttp://{USER}%3A{PASSWORD}%40{HOST}",       # a tab inside
    f"http://{PASSWORD}\uff0540{HOST}",             # the full-width form of "%"
    f"http://{PASSWORD}\ufe6a40{HOST}",             # the small form of "%"
    f"http://[fe80::1%25{PASSWORD}%40{HOST}]",      # inside the brackets of an IPv6 address
    f"http://[::1]%40{PASSWORD}",
])
def test_push_refuses_a_percent_sign_in_the_host_part(address, run_file, capsys, asked):
    rc, text = _push(address, TOKEN, run_file, capsys)
    assert asked == []  # no name lookup and no connection
    assert PASSWORD.lower() not in text.lower() and USER.lower() not in text.lower()
    assert TOKEN not in text and "Traceback" not in text
    assert rc == 2


def test_push_says_why_a_percent_sign_in_the_host_part_is_refused(run_file, capsys):
    _, text = _push(f"http://{USER}:{PASSWORD}%40{HOST}:8080", TOKEN, run_file, capsys)
    assert text == ('error: --url must not hold a "%" in its host part, because %40 there '
                    'is an "@" and what stands before it a user name or password; the '
                    "token goes in --token (the zone of an IPv6 "
        "address is written %25, as in [fe80::1%25eth0])\n")


def test_push_keeps_the_zone_of_an_ipv6_address(run_file, capsys, monkeypatch):
    tried = []

    def refuse(address, *a, **k):
        tried.append(address)
        raise ConnectionRefusedError(111, "Connection refused")

    monkeypatch.setattr(socket, "create_connection", refuse)
    rc, text = _push("http://[fe80::1%25eth0]:9", TOKEN, run_file, capsys)
    assert tried == [("fe80::1%eth0", 9)]  # %25 is the "%" in front of the zone
    assert rc == 2 and "Connection refused" in text


# ------------------ 8: "localhost:" in front of another host is not this machine

@pytest.mark.parametrize("address", [
    "http://localhost:.evil.example:80/",
    "http://127.0.0.1:.evil.example:80/",
    "http://localhost:80:.evil.example:80/",
    "http://localhost:.evil.example",
])
def test_push_does_not_take_another_host_for_this_machine(address, run_file, capsys, asked):
    rc, text = _push(address, TOKEN, run_file, capsys, allow_insecure=False)
    assert asked == []  # no name lookup and no connection
    assert rc == 2 and "the address is not valid" in text
    assert "evil" not in text and TOKEN not in text


def test_push_over_plain_http_still_reaches_this_machine(run_file, capsys):
    with _server() as srv:
        rc, _ = _push(f"http://localhost:{srv.server_port}/", TOKEN, run_file, capsys,
                      allow_insecure=False)
        assert srv.seen == [f"Bearer {TOKEN}"]
    assert rc == 0


# ------------------------------------------- 9: a port that is no port number

@pytest.mark.parametrize("address", [
    f"http://{USER}:{PASSWORD}:8080",  # no "@": the password is where the port belongs
    f"https://{USER}:{PASSWORD}:8443/team",
    f"http://{HOST}:99999",
    f"http://{HOST}:65536/team",
    f"http://{HOST}:-1",
])
def test_push_refuses_a_port_that_is_no_port_number(address, run_file, capsys, asked):
    rc, text = _push(address, TOKEN, run_file, capsys)
    assert asked == []  # no name lookup and no connection
    assert rc == 2 and "the address is not valid; check the host and port" in text
    assert PASSWORD not in text and USER not in text and TOKEN not in text


# ---------------------------------------------- 10: a secret in the path

@pytest.mark.parametrize("path", [f"/{PASSWORD}%40{HOST}", f"/{TOKEN}", f"/team/{PASSWORD}/",
                                  "/%61bc123secret"])  # the last one is the token, encoded
def test_push_does_not_print_the_path_of_a_server_it_cannot_reach(path, run_file, capsys):
    rc, text = _push(f"http://aa:4321{path}", TOKEN, run_file, capsys)
    assert rc == 2
    assert PASSWORD not in text and TOKEN not in text and path not in text
    assert "error: could not reach http://aa:4321/...: " in text  # host and port stay


def test_push_does_not_print_the_path_after_a_redirect(run_file, capsys, monkeypatch):
    def moved(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.send_response(301)
        self.send_header("Location", f"https://{HOST}:8443{self.path}")
        self.send_header("Content-Length", "0")
        self.end_headers()

    monkeypatch.setattr(_Recorder, "do_POST", moved)
    with _server() as srv:
        rc, text = _push(f"http://127.0.0.1:{srv.server_port}/{PASSWORD}%40x", TOKEN, run_file,
                         capsys)
    assert rc == 2 and PASSWORD not in text and TOKEN not in text
    assert f"answered with a redirect to https://{HOST}:8443/...; " in text


# ------------------------- 11: a token with a character outside printable ASCII

@pytest.mark.parametrize("mark", ["\u00a0", "\u00ad", "\u00e9", "\u200b", "\u202e", "\uff41",
                                  "\u20ac", "\udcff"])
def test_a_token_with_a_character_outside_printable_ascii_is_refused(mark, run_file, capsys,
                                                                     asked):
    with _server() as srv:
        rc, text = _push(f"http://127.0.0.1:{srv.server_port}", f"abc123{mark}secret", run_file,
                         capsys)
        assert srv.seen == []
    assert asked == [] and rc == 2
    assert text == ("error: the token holds a character that no token has, such as a no-break "
                    "space, a soft hyphen or a letter with an accent; copy it again (see "
                    "--token and HOTATO_CLOUD_TOKEN)\n")


def test_a_token_of_every_printable_ascii_character_is_sent(run_file, capsys):
    token = "".join(map(chr, range(0x21, 0x7f)))
    with _server() as srv:
        rc, _ = _push(f"http://127.0.0.1:{srv.server_port}", token, run_file, capsys)
        assert srv.seen == [f"Bearer {token}"]
    assert rc == 0


# ---------------------------------------------- 12: a backslash in the host part

@pytest.mark.parametrize("sign", ["\\", "\uff3c", "\ufe68"])  # also full-width and small
@pytest.mark.parametrize("address", ["http://{}my-server.example",
                                     "http://aa{}my-server.example:9/team",
                                     "http://my-server.example{}team"])
def test_push_refuses_a_backslash_in_the_host_part(address, sign, run_file, capsys, asked):
    rc, text = _push(address.format(sign), TOKEN, run_file, capsys)
    assert asked == []  # no name lookup and no connection
    assert rc == 2
    assert text == ('error: --url must not hold a "\\" in its host part; write the address '
                    "with slashes, such as https://hotato.example.com\n")


# ------------------------ 13: what no check can see is said in the document

def test_the_guide_says_that_a_secret_without_an_at_sign_cannot_be_recognised():
    guide = Path(__file__).resolve().parent.parent / "docs" / "SELF-HOST.md"
    text = " ".join(guide.read_text(encoding="utf-8").split())
    section = text.split("## Push results to it")[1].split(" ## ")[0]
    assert "Never put a password or token in `--url`" in section
    assert ("Without an `@`, as in `https://SECRET/team`, `push` cannot tell a secret from a "
            "host name: it looks the name up and prints it in the error line.") in section


@pytest.mark.parametrize("url", [
    "http://[::1].other.example:80/",
    "http://[::1].other.example",
    "http://other.example[::1]:80/",
    "http://[::1]other.example/team",
    "http://[fe80::1%25eth0]x%40other.example/",
])
def test_text_outside_the_brackets_is_refused_before_any_lookup(
        url, run_file, capsys, asked, monkeypatch):
    # Python 3.12.0 reads such an address as this machine and looks the whole
    # name up; newer releases refuse it inside urlsplit. Both must end alike.
    monkeypatch.setattr(cloud_cli.urllib.parse, "urlparse",
                        _lenient_urlparse(cloud_cli.urllib.parse.urlparse))
    rc, shown = _push(url, TOKEN, run_file, capsys, allow_insecure=False)
    assert rc == 2 and asked == [], shown
    assert "not valid" in shown or '"%"' in shown, shown
    assert TOKEN not in shown


def _lenient_urlparse(real):
    """urlparse as Python 3.12.0 has it: text outside the brackets is kept."""
    def parse(url, *a, **k):
        scheme, _, rest = url.partition("://")
        netloc = rest.split("/", 1)[0]
        if "[" not in netloc:
            return real(url, *a, **k)
        host = netloc.partition("[")[2].partition("]")[0]
        return argparse.Namespace(scheme=scheme, netloc=netloc, hostname=host, port=None)
    return parse


@contextlib.contextmanager
def _raw_server(answer):
    """A service that is no web server: it sends ``answer`` with the request in it."""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)

    def serve():
        conn, _ = listener.accept()
        with conn:
            got = conn.recv(65536)
            conn.sendall(answer.replace(b"ECHO", got.replace(b"\r\n", b" ")))

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield listener.getsockname()[1]
    finally:
        listener.close()
        thread.join(5)


@pytest.mark.parametrize("answer", [
    b"SSH-2.0-test ECHO\r\n",
    b"HTTP/9.9 200 ECHO\r\n\r\n",
    b"HTTP/1.1 200 OK\r\nContent-Length: 500\r\n\r\ncut",
    b"HTTP/1.1 200 OK\r\n" + b"X-A: 1\r\n" * 150 + b"\r\n",
])
def test_an_answer_that_is_not_http_is_one_error_line(answer, run_file, capsys):
    with _raw_server(answer) as port:
        rc, shown = _push(f"http://127.0.0.1:{port}/made-up-path-words", TOKEN, run_file, capsys)
    assert rc == 2, shown
    assert "Traceback" not in shown and len(shown.strip().splitlines()) == 1, shown
    assert TOKEN not in shown and "made-up-path-words" not in shown, shown


def test_a_request_to_this_machine_uses_no_proxy(run_file, capsys, monkeypatch):
    with _server() as here, _server() as proxy:
        monkeypatch.delenv("NO_PROXY")
        monkeypatch.setenv("http_proxy", f"http://127.0.0.1:{proxy.server_port}")
        rc, shown = _push(f"http://localhost:{here.server_port}", TOKEN, run_file, capsys,
                          allow_insecure=False)
    assert rc == 0, shown
    assert proxy.seen == [] and here.seen == [f"Bearer {TOKEN}"]
