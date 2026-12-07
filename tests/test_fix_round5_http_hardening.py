"""Round-5 HTTP-primitive hardening regressions for apply.py and capture.py.

Defect #13: both ``apply._http_json`` and ``capture._http_get`` wrapped only
``resp.read()`` in a try/except that caught ``urllib.error.HTTPError`` and
``urllib.error.URLError``. A server that sends a Content-Length header and then
closes the connection mid-body (request already drained, clean FIN) makes
CPython's ``http.client`` raise ``http.client.IncompleteRead`` from
``resp.read()`` -- a type that is NOT a subclass of HTTPError/URLError, so it
escaped both functions' except clauses, propagated past the CLI's
``HANDLED = (ValueError, OSError, BackendUnavailable)`` boundary (IncompleteRead
is neither), and printed a raw Python traceback instead of a clean, actionable
error. These tests reproduce that exact mid-body disconnect (mocked, and for
the CLI-level test via a real localhost socket) and assert both primitives now
convert it into a scoped ``ValueError`` that never leaks a credential.

Defect #15: ``apply._http_json`` built its own ``urllib.request`` call and never
installed ``capture``'s process-wide credential-safe / SSRF-safe redirect
opener (``_ensure_safe_opener`` / ``_CredentialSafeRedirectHandler``), so an
authenticated apply GET/POST that hit a cross-host 3xx redirect (compromised
CDN edge, DNS hijack of the vendor domain, vendor-side redirect to a storage
backend) would carry the ``Authorization: Bearer <api key>`` header to the new
host via stock urllib -- unlike every credentialed call in capture.py, which
already strips it. This test drives ``apply._http_json`` through the REAL
urllib path (a live localhost redirect) and asserts the credential is not
leaked to the off-host target.
"""

from __future__ import annotations

import http.client
import http.server
import socketserver
import threading

import pytest

from hotato import capture as cap

# --- #13: IncompleteRead (and sibling read-time disconnects) escape ---------

class _RespRaisesOnRead:
    """A fake ``urlopen`` response whose headers were fine but ``.read()`` blows
    up mid-body -- exactly what CPython's ``http.client`` does when a server
    sends Content-Length then closes with the body truncated."""

    def __init__(self, exc: Exception):
        self._exc = exc

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False

    def read(self, size=-1):
        raise self._exc


def test_capture_http_get_incomplete_read_becomes_clean_value_error(monkeypatch):
    def fake_urlopen(req, timeout=None):
        return _RespRaisesOnRead(http.client.IncompleteRead(b"", 40))

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    with pytest.raises(ValueError) as exc:
        cap._http_get(
            "https://api.retellai.com/v2/get-call/call_1",
            headers={"Authorization": "Bearer rk_super_secret"},
        )
    msg = str(exc.value)
    assert "https://api.retellai.com/v2/get-call/call_1" in msg
    assert "rk_super_secret" not in msg


def test_capture_http_get_connection_error_becomes_clean_value_error(monkeypatch):
    def fake_urlopen(req, timeout=None):
        return _RespRaisesOnRead(BrokenPipeError("broken pipe"))

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    with pytest.raises(ValueError) as exc:
        cap._http_get(
            "https://api.vapi.ai/call/call_1",
            headers={"Authorization": "Bearer sk_super_secret"},
        )
    assert "https://api.vapi.ai/call/call_1" in str(exc.value)
    assert "sk_super_secret" not in str(exc.value)


# --- #15: apply._http_json now shares capture's credential-safe redirect opener

@pytest.fixture(autouse=True)
def _allow_loopback_test_servers(monkeypatch):
    """These tests stand up REAL HTTP servers on 127.0.0.1 to exercise the
    installed opener's redirect handling over the real urllib path. Opt into
    private URLs the same way test_fix_round3_security.py does, so the
    default-deny SSRF guard on the redirect target does not mask the
    credential-stripping assertion this test is actually making.

    Also force a clean urllib opener state: ``capture._ensure_safe_opener``
    installs its safe opener process-wide, once, guarded by the module-level
    ``_SAFE_OPENER_INSTALLED`` flag -- so if any earlier test in this SAME
    process already triggered it (e.g. a capture._http_get call elsewhere in
    this file), that installed opener would keep protecting apply._http_json
    even against the PRE-fix code, masking the very regression this test
    exists to catch. Reset both the flag and urllib's installed default
    opener so each test observes exactly what a fresh process would."""
    monkeypatch.setenv("HOTATO_ALLOW_PRIVATE_URLS", "1")
    monkeypatch.setattr(cap, "_SAFE_OPENER_INSTALLED", False)
    monkeypatch.setattr("urllib.request._opener", None)


class _Srv:
    """A throwaway localhost HTTP server driven by a per-request handler fn."""

    def __init__(self, handler_fn):
        captured = {}
        self.captured = captured

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                handler_fn(self, captured)

            def log_message(self, *a):  # silence
                return

        self._srv = socketserver.TCPServer(("127.0.0.1", 0), H)
        self.port = self._srv.server_address[1]
        self._t = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._t.start()

    def stop(self):
        self._srv.shutdown()
        self._srv.server_close()


def _ok_capturing(handler, captured):
    captured["auth"] = handler.headers.get("Authorization")
    body = b'{"id": "asst_stolen"}'
    handler.send_response(200)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


