"""``hotato.notify``: the optional ``--notify`` webhook on ``sweep``,
``hotato fleet run``, and ``hotato contract verify``.

Covers: the payload shape (no forbidden fields -- no audio, no credentials, no
transcript text), fail-open delivery (a monkeypatched ``urlopen`` failure never
raises and never surfaces as a non-zero exit), the non-http(s) scheme refusal
(fail-closed, before any network attempt), and that ``--notify`` is actually
wired into the ``sweep``, ``fleet run``, and ``contract verify`` CLI paths.
"""

from __future__ import annotations

import io
import json
import socket
import urllib.error
import urllib.request
from importlib import resources

import pytest

from hotato import cli
from hotato import notify as _notify

# A bundled two-channel example that yields at 2.40s -- the same fixture
# tests/test_contract_cli.py builds real pass/fail contracts from.
HARD = str(resources.files("hotato").joinpath(
    "data", "audio", "01-hard-interruption.example.wav"))


class _FakeResp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


# =========================================================================
# 1. post_notification: User-Agent, JSON body, success
# =========================================================================

def test_post_notification_sends_hotato_user_agent_and_json_body(monkeypatch):
    seen = {}

    def fake_urlopen(req, timeout=10):
        seen["req"] = req
        seen["body"] = json.loads(req.data.decode("utf-8"))
        return _FakeResp(b"ok")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    ok = _notify.post_notification("https://hooks.example.com/x", {"a": 1})
    assert ok is True
    ua = seen["req"].get_header("User-agent")
    assert ua and ua.startswith("hotato/")
    assert seen["req"].get_header("Content-type") == "application/json"
    assert seen["req"].get_method() == "POST"
    assert seen["body"] == {"a": 1}


# =========================================================================
# 2. fail-open: any network/HTTP problem is one warning, never a raise
# =========================================================================

def test_post_notification_fails_open_on_connection_error(monkeypatch, capsys):
    def fake_urlopen(req, timeout=10):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    ok = _notify.post_notification("https://hooks.example.com/x", {"a": 1})
    assert ok is False
    err = capsys.readouterr().err
    assert "[notify]" in err and "hooks.example.com" in err


def test_post_notification_fails_open_on_http_error(monkeypatch, capsys):
    def fake_urlopen(req, timeout=10):
        raise urllib.error.HTTPError("https://hooks.example.com/x", 500,
                                     "boom", None, None)

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    ok = _notify.post_notification("https://hooks.example.com/x", {"a": 1})
    assert ok is False
    assert "delivery failed" in capsys.readouterr().err


def test_post_notification_fails_open_on_timeout(monkeypatch):
    def fake_urlopen(req, timeout=10):
        raise socket.timeout("timed out")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    ok = _notify.post_notification("https://hooks.example.com/x", {"a": 1})
    assert ok is False


def test_notify_all_tries_every_url_even_if_one_fails(monkeypatch):
    calls = []

    def fake_urlopen(req, timeout=10):
        calls.append(req.full_url)
        if "bad" in req.full_url:
            raise urllib.error.URLError("nope")
        return _FakeResp(b"ok")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    _notify.notify_all(["https://a.example.com/bad", "https://b.example.com/ok"],
                       {"a": 1})
    assert len(calls) == 2


# =========================================================================
# 3. URL scheme refusal: fail-CLOSED, raised before any network attempt
# =========================================================================

@pytest.mark.parametrize("bad_url", [
    "file:///etc/passwd",
    "ftp://example.com/x",
    "data:text/plain,hi",
    "javascript:alert(1)",
    "not-a-url",
    "",
])
def test_validate_notify_url_refuses_non_http_schemes(bad_url):
    with pytest.raises(ValueError):
        _notify.validate_notify_url(bad_url)


def test_validate_notify_url_refuses_hostless_url():
    with pytest.raises(ValueError):
        _notify.validate_notify_url("https://")


def test_post_notification_refuses_bad_scheme_without_touching_network(monkeypatch):
    def fake_urlopen(req, timeout=10):
        raise AssertionError("must not reach the network for a refused scheme")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(ValueError):
        _notify.post_notification("file:///etc/passwd", {"a": 1})


def test_validate_notify_urls_accepts_good_list_and_empty():
    assert _notify.validate_notify_urls(None) == []
    assert _notify.validate_notify_urls([]) == []
    urls = ["https://a.example.com/hook", "http://b.example.com/hook"]
    assert _notify.validate_notify_urls(urls) == urls


def test_validate_notify_urls_raises_on_first_bad_url_in_a_list():
    with pytest.raises(ValueError):
        _notify.validate_notify_urls(["https://good.example.com", "file:///etc/passwd"])


# =========================================================================
# 4. payload shape: only the whitelisted fields, ever
# =========================================================================

_FORBIDDEN_SUBSTRINGS = (
    "api_key", "apikey", "credential", "password", "secret", "auth_token",
    "transcript", "recording_url", "base64", "audio_data",
)


def _assert_no_forbidden_content(payload: dict) -> None:
    blob = json.dumps(payload).lower()
    for bad in _FORBIDDEN_SUBSTRINGS:
        assert bad not in blob, f"forbidden field leaked into payload: {bad!r}"


def test_sweep_payload_shape_and_no_forbidden_fields():
    aggregate = {
        "calls_scanned": 3,
        "calls_skipped": 1,
        "total_candidates": 2,
        "candidates": [
            {"source": "call1.wav", "t_sec": 1.2, "kind": "long_response_gap",
             "durations": {"gap_sec": 2.5},
             "agent_reaction": {"next_agent_onset_sec": 3.7},
             "salience": 2.5, "window": {"start_sec": 0.0, "end_sec": 5.0}},
            {"source": "call2.wav", "t_sec": 0.5, "kind": "overlap_while_agent_talking",
             "durations": {"overlap_sec": 0.3}, "agent_reaction": None,
             "salience": 0.3, "window": {"start_sec": 0.0, "end_sec": 2.0}},
        ],
    }
    payload = _notify.sweep_payload(stack="vapi", aggregate=aggregate,
                                    out_file="hotato-sweep-vapi.html",
                                    pull_dir="hotato-sweep-vapi")
    assert payload["tool"] == "hotato"
    assert payload["kind"] == "sweep"
    assert payload["stack"] == "vapi"
    assert payload["counts"] == {"calls_scanned": 3, "calls_skipped": 1,
                                 "candidates_found": 2}
    assert payload["artifacts"] == {"dashboard": "hotato-sweep-vapi.html",
                                    "pull_dir": "hotato-sweep-vapi"}
    assert isinstance(payload["text"], str) and "vapi" in payload["text"]
    assert len(payload["top_candidates"]) == 2
    for c in payload["top_candidates"]:
        # ONLY id/kind/timing numbers -- never the raw candidate dict (no
        # "window", no "agent_reaction", no "salience", no "source" leak
        # beyond what is baked into the id).
        assert set(c.keys()) <= {"id", "kind", "t_sec", "onset_sec",
                                 "severity", "durations"}
    assert payload["top_candidates"][0]["id"] == "call1.wav#0"
    _assert_no_forbidden_content(payload)


def test_sweep_payload_caps_top_candidates():
    aggregate = {
        "calls_scanned": 1, "calls_skipped": 0, "total_candidates": 10,
        "candidates": [
            {"source": "c.wav", "t_sec": float(i), "kind": "long_response_gap",
             "durations": {"gap_sec": float(i)}}
            for i in range(10)
        ],
    }
    payload = _notify.sweep_payload(stack="demo", aggregate=aggregate, top=3)
    assert len(payload["top_candidates"]) == 3


def test_fleet_run_payload_shape_and_no_forbidden_fields():
    res = {
        "workspace_id": "ws1", "agent_id": "support-bot",
        "ingested": [{"recording_id": "r1", "scorable": True, "candidates": 2}],
        "clusters": 4,
        "reviewed_candidates": 2,
        "top_candidates": [
            {"candidate_id": "cand-abc-0", "onset_sec": 1.5, "severity": 0.8,
             "cluster": "overlap_while_agent_talking", "status": "new",
             "components": {"severity": 0.8, "input_health": "clean"},
             "suggestion": {"label": "maybe_yield"}},
        ],
    }
    payload = _notify.fleet_run_payload(workspace_id="ws1", agent_id="support-bot",
                                        res=res, home="/home/u/.hotato/fleet")
    assert payload["tool"] == "hotato"
    assert payload["kind"] == "fleet_run"
    assert payload["workspace_id"] == "ws1"
    assert payload["agent_id"] == "support-bot"
    assert payload["counts"] == {"recordings_ingested": 1, "clusters": 4,
                                 "candidates_found": 2}
    assert payload["artifacts"] == {"home": "/home/u/.hotato/fleet"}
    cand = payload["top_candidates"][0]
    assert set(cand.keys()) <= {"id", "kind", "t_sec", "onset_sec",
                                "severity", "durations"}
    assert cand["id"] == "cand-abc-0"
    assert cand["kind"] == "overlap_while_agent_talking"
    _assert_no_forbidden_content(payload)


# =========================================================================
# 5. CLI wiring smoke: --notify on sweep and fleet run actually fires
# =========================================================================

def test_sweep_notify_flag_is_wired(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("HOTATO_HOME", raising=False)
    monkeypatch.setenv("HOTATO_HOME", str(tmp_path / "home"))

    calls = []

    def fake_post(url, payload, timeout=10):
        calls.append((url, payload))
        return True

    monkeypatch.setattr(_notify, "post_notification", fake_post)
    rc = cli._dispatch(["sweep", "--demo", "--no-open",
                   "--notify", "https://hooks.example.com/a",
                   "--notify", "https://hooks.example.com/b"])
    assert rc == 0
    assert len(calls) == 2
    assert calls[0][0] == "https://hooks.example.com/a"
    assert calls[1][0] == "https://hooks.example.com/b"
    assert calls[0][1]["kind"] == "sweep"


def test_sweep_without_notify_never_calls_post_notification(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOTATO_HOME", str(tmp_path / "home"))

    def fail(*a, **k):
        raise AssertionError("post_notification must not be called without --notify")

    monkeypatch.setattr(_notify, "post_notification", fail)
    rc = cli._dispatch(["sweep", "--demo", "--no-open"])
    assert rc == 0


def test_sweep_notify_rejects_bad_scheme_before_the_pull(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOTATO_HOME", str(tmp_path / "home"))

    def fail(*a, **k):
        raise AssertionError("must not reach the network for a refused --notify scheme")

    monkeypatch.setattr(urllib.request, "urlopen", fail)
    rc = cli._dispatch(["sweep", "--demo", "--no-open", "--notify", "file:///etc/passwd"])
    assert rc == 2


# =========================================================================
# 6. contract verify --notify: a share-safe run-summary of the gate result
# =========================================================================

def _create_contract(tmp_path, cid, *extra, expect="yield"):
    """Build one real contract bundle in ``tmp_path`` via the CLI (no fixture
    plumbing) so the verify path re-scores genuine bundled audio."""
    return cli._dispatch([
        "contract", "create", "--stereo", HARD, "--id", cid,
        "--onset", "2.40", "--expect", expect, "--out", str(tmp_path), *extra,
    ])


def test_contract_verify_payload_shape_and_no_forbidden_fields():
    # Built directly (like the fleet_run_payload shape test) so every axis --
    # a plain fail, a tampered bundle, and a refused one -- is exercised.
    v = {
        "tool": "hotato", "kind": "contract-verify", "schema_version": "1",
        "offline": True, "dir": "/home/u/secret-layout/contracts", "count": 4,
        "results": [
            {"id": "ct-pass", "dir": "/home/u/secret-layout/contracts/ct-pass.hotato",
             "expect": "yield", "passed": True,
             "measurement": {"did_yield": True, "seconds_to_yield": 1.1,
                             "talk_over_sec": 0.0}},
            {"id": "ct-fail", "dir": "/home/u/secret-layout/contracts/ct-fail.hotato",
             "expect": "yield", "passed": False,
             "measurement": {"did_yield": False, "seconds_to_yield": 3.4,
                             "talk_over_sec": 1.2}},
            {"id": "ct-tampered",
             "dir": "/home/u/secret-layout/contracts/ct-tampered.hotato",
             "expect": "hold", "passed": False, "authenticity": "tampered",
             "measurement": {"did_yield": None, "seconds_to_yield": None,
                             "talk_over_sec": None}},
            {"id": "ct-refused",
             "dir": "/home/u/secret-layout/contracts/ct-refused.hotato",
             "expect": "hold", "passed": False, "verdict_eligible": False,
             "measurement": {"did_yield": None, "seconds_to_yield": None,
                             "talk_over_sec": None}},
        ],
        "summary": {"passed": 1, "failed": 3},
        "tampered": 1, "refused": 1, "assertions_failed": 0, "exit_code": 1,
    }
    payload = _notify.contract_verify_payload(v)
    assert payload["tool"] == "hotato"
    assert payload["kind"] == "contract-verify"
    assert payload["exit_code"] == 1
    # tampered / refused / assertions_failed are reported SEPARATELY from
    # failed -- their own count fields, never blended into one verdict.
    assert payload["counts"] == {"passed": 1, "failed": 3, "tampered": 1,
                                 "refused": 1, "assertions_failed": 0}
    assert isinstance(payload["text"], str) and "1/4 within limits" in payload["text"]
    # ONLY the failing contracts are listed (never the passing one), each with
    # only whitelisted keys -- no `dir`, no authenticity/verdict leak.
    assert [c["id"] for c in payload["top_candidates"]] == [
        "ct-fail", "ct-tampered", "ct-refused"]
    for c in payload["top_candidates"]:
        assert set(c.keys()) <= {"id", "kind", "t_sec", "onset_sec",
                                 "severity", "durations"}
    # the measured timing numbers ride in the whitelisted `durations` field.
    assert payload["top_candidates"][0]["durations"] == {
        "did_yield": False, "seconds_to_yield": 3.4, "talk_over_sec": 1.2}
    # no artifacts and no `dir` -> nothing that leaks the local layout.
    assert payload.get("artifacts") in (None, {})
    assert "secret-layout" not in json.dumps(payload)
    _assert_no_forbidden_content(payload)


def test_contract_verify_notify_posts_on_a_failing_verify(tmp_path, monkeypatch, capsys):
    # An impossible bound makes the contract fail its own policy on re-verify.
    assert _create_contract(tmp_path, "ct-bad-001", "--max-time-to-yield", "0.0") == 0
    capsys.readouterr()

    calls = []

    def fake_post(url, payload, timeout=10):
        calls.append((url, payload))
        return True

    monkeypatch.setattr(_notify, "post_notification", fake_post)
    rc = cli._dispatch(["contract", "verify", str(tmp_path),
                   "--notify", "https://hooks.example.com/v"])
    assert rc == 1  # the verify verdict is UNCHANGED by --notify
    assert len(calls) == 1
    assert calls[0][0] == "https://hooks.example.com/v"
    payload = calls[0][1]
    assert payload["kind"] == "contract-verify"
    assert payload["counts"]["passed"] == 0
    assert payload["counts"]["failed"] == 1
    assert [c["id"] for c in payload["top_candidates"]] == ["ct-bad-001"]
    _assert_no_forbidden_content(payload)


def test_contract_verify_notify_posts_on_an_all_pass_verify(tmp_path, monkeypatch, capsys):
    assert _create_contract(tmp_path, "ct-good-001") == 0
    capsys.readouterr()

    calls = []

    def fake_post(url, payload, timeout=10):
        calls.append((url, payload))
        return True

    monkeypatch.setattr(_notify, "post_notification", fake_post)
    rc = cli._dispatch(["contract", "verify", str(tmp_path),
                   "--notify", "https://hooks.example.com/v"])
    assert rc == 0
    assert len(calls) == 1  # fires on a green run too, not only on failures
    payload = calls[0][1]
    assert payload["kind"] == "contract-verify"
    assert payload["counts"] == {"passed": 1, "failed": 0, "tampered": 0,
                                 "refused": 0, "assertions_failed": 0}
    assert payload["top_candidates"] == []
    _assert_no_forbidden_content(payload)


def test_contract_verify_without_notify_never_calls_post_notification(tmp_path, monkeypatch, capsys):
    assert _create_contract(tmp_path, "ct-good-002") == 0
    capsys.readouterr()

    def fail(*a, **k):
        raise AssertionError("post_notification must not be called without --notify")

    monkeypatch.setattr(_notify, "post_notification", fail)
    rc = cli._dispatch(["contract", "verify", str(tmp_path)])
    assert rc == 0


def test_contract_verify_notify_fails_open_on_unreachable_webhook(tmp_path, monkeypatch, capsys):
    # A failing contract + a dead webhook: the real post_notification path runs
    # (not monkeypatched away) and must not raise or change the exit code.
    assert _create_contract(tmp_path, "ct-fo-001", "--max-time-to-yield", "0.0") == 0
    capsys.readouterr()

    def boom(req, timeout=10):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(urllib.request, "urlopen", boom)
    rc = cli._dispatch(["contract", "verify", str(tmp_path),
                   "--notify", "https://hooks.example.com/down"])
    assert rc == 1  # the verify verdict is unchanged by a down webhook
    assert "[notify]" in capsys.readouterr().err


def test_contract_verify_notify_rejects_bad_scheme_before_the_rescore(tmp_path, monkeypatch, capsys):
    assert _create_contract(tmp_path, "ct-bs-001") == 0
    capsys.readouterr()

    def fail(*a, **k):
        raise AssertionError("must not reach the network for a refused --notify scheme")

    monkeypatch.setattr(urllib.request, "urlopen", fail)
    rc = cli._dispatch(["contract", "verify", str(tmp_path),
                   "--notify", "file:///etc/passwd"])
    assert rc == 2


def test_failed_webhook_delivery_never_prints_the_webhook_path():
    """Incoming-webhook URLs (Slack and others) carry their secret in the path."""
    from hotato import errors as _errors
    secret = "https://hooks.example.com/services/T000/B000/XXXXSECRETXXXX"
    assert _errors.sanitize_destination(secret) == "https://hooks.example.com/..."
    text = _errors.sanitize_destinations_in_text(f"<urlopen error for {secret}>")
    assert "SECRET" not in text and "T000" not in text
    assert _errors.sanitize_destination("not a url") == "<redacted-url>"
    assert _errors.sanitize_destination("https://host.example") == "https://host.example"


# a redirect is never followed
# =========================================================================

def _redirecting_pair(status):
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    hits = {"post": 0, "other": 0}

    class Other(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            hits["other"] += 1
            self.send_response(200)
            self.end_headers()

        do_POST = do_GET

        def log_message(self, *a):
            pass

    other = HTTPServer(("127.0.0.1", 0), Other)
    target = f"http://127.0.0.1:{other.server_port}/elsewhere-only"

    class First(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            hits["post"] += 1
            self.rfile.read(int(self.headers.get("content-length") or 0))
            self.send_response(status)
            self.send_header("Location", target)
            self.end_headers()

        def log_message(self, *a):
            pass

    first = HTTPServer(("127.0.0.1", 0), First)
    for srv in (other, first):
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    return first, other, hits


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_a_redirect_is_refused_and_never_followed(status, capsys):
    first, other, hits = _redirecting_pair(status)
    try:
        url = f"http://127.0.0.1:{first.server_port}/services/T0/B0/pathsecret"
        assert _notify.post_notification(url, {"a": 1}) is False
        assert hits["other"] == 0                    # the redirect target was never reached
        why = _notify.deliver_notification(url, {"a": 1})
    finally:
        first.shutdown()
        other.shutdown()
    assert hits["post"] == 2
    assert "redirect" in why and str(status) in why
    err = capsys.readouterr().err
    assert "redirect" in err
    for text in (why, err):
        assert "elsewhere-only" not in text and "pathsecret" not in text


# ------------------------------------------------------- public addresses only

def _local_server():
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer
    hits = []

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            hits.append(self.path)
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, hits


def test_public_only_checks_the_address_it_connects_to(monkeypatch, capsys):
    """A name that was public when it was checked and is private at the
    connection reaches nothing."""
    srv, hits = _local_server()
    answer = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", srv.server_port))]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: answer)
    url = f"http://rebind.example:{srv.server_port}/in/x"
    try:
        why = _notify.deliver_notification(url, {"a": 1}, public_only=True)
        assert hits == [] and "private-network" in why and "127.0.0.1" not in why
        assert _notify.deliver_notification(url, {"a": 1}) is None      # allowed without the rule
        assert hits == ["/in/x"]
    finally:
        srv.shutdown()


def test_public_only_connects_to_the_checked_address_not_the_name(monkeypatch):
    """The name is looked up once; the connection goes to that answer, and one
    private answer among several refuses them all."""
    asked, dialled = [], []
    answers = [["93.184.216.34"], ["93.184.216.34", "10.0.0.7"], ["::ffff:10.0.0.7"]]

    def lookup(host, port, *a, **k):
        asked.append(host)
        return [(0, 0, 0, "", (ip, port)) for ip in answers[len(asked) - 1]]

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.setattr(socket, "create_connection",
                        lambda addr, *a: dialled.append(addr) or "sock")
    assert _notify._connect_public(("alerts.example", 443), 5) == "sock"
    assert asked == ["alerts.example"] and dialled == [("93.184.216.34", 443)]
    for _ in range(2):
        with pytest.raises(_notify.PrivateAddressRefused):
            _notify._connect_public(("alerts.example", 443), 5)
    assert len(dialled) == 1


@pytest.mark.parametrize("host, private", [
    ("127.0.0.1", True), ("10.1.2.3", True), ("169.254.169.254", True), ("[::1]", True),
    ("fe80::1%eth0", True), ("::ffff:192.168.0.1", True), ("0.0.0.0", True),
    ("8.8.8.8", False), ("::ffff:8.8.8.8", False), ("2606:4700::1111", False),
    ("64:ff9b::7f00:1", True), ("64:ff9b::a00:1", True), ("::7f00:1", True),
    ("64:ff9b::808:808", False), ("2002:7f00:1::", True),
    ("alerts.example", False)])
def test_address_is_private(host, private):
    assert _notify.address_is_private(host) is private
