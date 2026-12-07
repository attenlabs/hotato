"""The ``hotato serve`` HTTP server: a threaded, token-authenticated local web
app over the fleet registry + conversation artifacts (GOAL §6).

Stdlib only -- ``http.server.ThreadingHTTPServer`` + ``sqlite3`` -- no framework
dependency. Design points:

* **Default bind 127.0.0.1.** The server binds loopback unless the operator
  explicitly passes ``--host``; a non-loopback bind prints a prominent warning
  (it exposes the workspace to the local network).
* **Bearer-token auth on every request.** Constant-time compared. A browser
  bootstraps a session from the printed ``/?token=…`` URL (server mints an
  HttpOnly cookie, then redirects to strip the secret from the address bar);
  agents/API clients send ``Authorization: Bearer``. Every request is checked;
  an unauthenticated request gets 401 and is never routed.
* **Append-only audit.** Every request (authenticated or not) appends one JSONL
  line -- who (token/session prefix), what (method + path, token stripped from
  the query), when, and the response status. It is the ONLY file the server
  itself writes.
* **Zero egress.** The server only binds a listening socket; it never opens an
  outbound connection and imports nothing that phones home. Evidence stays local.
* **Reads everywhere, two write routes.** Each GET opens its own
  :class:`Registry` connection (the registry is single-thread per connection)
  and only ``SELECT``s. The write routes are ``POST /calls/<id>/pin``
  (:mod:`hotato.serve.pin`), which delegates to the EXISTING fleet
  label/contract machinery, and ``POST /review/<id>/label``
  (:mod:`hotato.serve.review`), which writes one human review label as one
  JSON file under the workspace state dir. Both are CSRF-fenced (same-origin
  check on cookie auth) and audit-logged, and refuse -- with their reason,
  HTTP 4xx, nothing written -- on invalid input.

Every view has a ``?format=json`` machine mirror built from the SAME model dict
the HTML renderer formats, so the two can never diverge.
"""
from __future__ import annotations

import hashlib
import http.cookies
import json
import os
import re
import sys
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional, Tuple
from urllib.parse import (
    parse_qs,
    parse_qsl,
    quote,
    unquote,
    urlencode,
    urlsplit,
    urlunsplit,
)

from ..errors import open_regular
from ..fleet.registry import DEFAULT_HOME, Registry
from . import data as _data
from . import local_results as _local
from . import render as _render
from .security import (
    AuditLog,
    SessionStore,
    constant_time_eq,
    resolve_token,
    token_prefix,
)

__all__ = ["ServeContext", "build_server", "run_serve"]

_LOOPBACK = {"127.0.0.1", "::1", "localhost", ""}
# Cap the drill-to-evidence raw endpoint so a stray large blob is not streamed
# through the text viewer; the digests the UI links (manifest/transcript/trace)
# are small JSON/text. Audio is stored separately and never linked here.
_EVIDENCE_MAX_BYTES = 5 * 1024 * 1024
_HEX64 = re.compile(r"^[0-9a-f]{64}$")
# The one write route (R9): pin a scored candidate moment to a contract.
_PIN_PATH = re.compile(r"^/calls/(.+)/pin$")
# The review-queue write route (W2.6a): one human pass/fail label per POST.
_REVIEW_LABEL_PATH = re.compile(r"^/review/(.+)/label$")


def _safe_dirname(workspace: str) -> str:
    """A filesystem-safe state-dir name for a workspace id. The id itself is used
    verbatim in parameterized SQL (safe), but as a directory component it must
    not enable traversal, so anything outside ``[A-Za-z0-9._-]`` is replaced and
    ``.``/``..``/empty collapse to ``default``."""
    name = re.sub(r"[^A-Za-z0-9._-]", "_", workspace or "")
    if name in ("", ".", ".."):
        return "default"
    return name


# =========================================================================
# server context (shared, thread-safe; per-request state opens fresh)
# =========================================================================

class ServeContext:
    """Immutable-ish shared state for the running server. Everything mutable
    inside it (the session store, the audit log) is independently thread-safe;
    per-request database/store handles are opened fresh in the handler thread
    because a registry connection is single-thread."""

    def __init__(self, *, home: str, workspace: str, store_root: str, token: str,
                 state_dir: str, audit: AuditLog, sessions: SessionStore,
                 bind_host: str, production_db: Optional[str] = None,
                 monitor_store: Optional[str] = None,
                 results_dir: Optional[str] = None) -> None:
        self.home = home
        self.workspace = workspace
        self.store_root = store_root
        self.token = token
        self.state_dir = state_dir
        self.audit = audit
        self.sessions = sessions
        self.bind_host = bind_host
        self.production_db = production_db
        self.monitor_store = monitor_store
        # The folder whose hotato-output/ and contracts/ the "Your results"
        # view reads (where check, scan and pin wrote); the cwd by default.
        self.results_dir = os.path.abspath(results_dir or os.getcwd())

    def open_registry(self) -> Registry:
        """A fresh registry connection for this request's thread. Read-only in
        practice: only ``SELECT``s run; the open re-asserts the (idempotent)
        schema, writing no workspace data."""
        return Registry(home=self.home)

    def open_store(self):
        """The content-addressed artifact store, or ``None`` if this workspace
        has no store yet. Only opened when it already exists (guarded on the
        ``blobs`` dir) so a read-only view never creates store directories."""
        from ..fleet.store import ArtifactStore
        if not os.path.isdir(os.path.join(self.store_root, "blobs")):
            return None
        return ArtifactStore(self.store_root)

    def read_production_evidence(self):
        """Read the optional, separate production DB through its mode=ro adapter.

        No production row is imported into the fleet registry.  Opening the
        writer ``ProductionStore`` here would violate the server's read-only
        contract because that constructor creates/migrates schema; the bridge
        uses a fresh SQLite read-only connection for each request instead.
        """
        if self.production_db is None:
            return None
        from .production_bridge import read_production_snapshot

        return read_production_snapshot(self.production_db)

    @property
    def labels_dir(self) -> str:
        """Where this workspace's review labels live (one JSON file each),
        beside the audit log and outside the derived score sidecar."""
        from ..review_labels import default_labels_dir

        return default_labels_dir(self.state_dir)

    def authenticate(self, headers, query) -> Tuple[bool, str, Optional[str], str]:
        """Authenticate a request. Returns ``(ok, who, set_cookie, via)`` where
        ``who`` is a non-reversible prefix for the audit log, ``set_cookie`` is a
        Set-Cookie value to emit (only when a session was just minted), and
        ``via`` is one of ``bearer|cookie|query|none``.

        Order: ``Authorization: Bearer`` header, then a valid session cookie,
        then a ``?token=`` query (which mints a session). Every token comparison
        is constant-time."""
        authz = headers.get("Authorization", "") or ""
        if authz[:7].lower() == "bearer ":
            tok = authz[7:].strip()
            if constant_time_eq(tok, self.token):
                return True, token_prefix(tok), None, "bearer"
        sid = _cookie_value(headers.get("Cookie", ""), "hotato_session")
        if sid and self.sessions.valid(sid):
            return True, "sess:" + sid[:8] + "…", None, "cookie"
        qtok = (query.get("token") or [None])[0]
        if qtok and constant_time_eq(qtok, self.token):
            new_sid = self.sessions.mint()
            cookie = ("hotato_session=%s; HttpOnly; SameSite=Strict; Path=/"
                      % new_sid)
            return True, token_prefix(qtok), cookie, "query"
        return False, "-", None, "none"


def _cookie_value(header: str, name: str) -> Optional[str]:
    if not header:
        return None
    try:
        jar = http.cookies.SimpleCookie()
        jar.load(header)
    except http.cookies.CookieError:
        return None
    morsel = jar.get(name)
    return morsel.value if morsel else None


def _strip_token_qs(raw_query: str) -> str:
    """A query string with any ``token`` parameter removed, for the audit log and
    the post-login redirect (the bearer secret must never be recorded or kept in
    the address bar).

    The key is percent-DECODED before matching, exactly as authentication decodes
    it (``parse_qs``), so a bearer token smuggled under a percent-encoded key
    spelling (``%74oken=...``) is stripped rather than silently logged/echoed. The
    kept pairs are re-encoded canonically from their decoded form, so the output
    can never re-expose an encoded ``token`` key."""
    if not raw_query:
        return ""
    kept = [
        (key, value)
        for key, value in parse_qsl(raw_query, keep_blank_values=True)
        if key != "token"
    ]
    return urlencode(kept)


def _q(query, name) -> Optional[str]:
    v = (query.get(name) or [None])[0]
    v = v.strip() if isinstance(v, str) else v
    return v or None


def _json_bytes(obj) -> bytes:
    return (json.dumps(obj, indent=2, sort_keys=True, default=str) + "\n").encode("utf-8")


# =========================================================================
# request handler
# =========================================================================

class _Handler(BaseHTTPRequestHandler):
    # Minimal server banner: do not leak the Python version (threat-model hygiene)
    server_version = "hotato-serve"
    sys_version = ""

    # We keep our own append-only audit; silence the default stderr access log.
    def log_message(self, fmt, *args):  # noqa: A003 - matches base signature
        return

    def do_GET(self):  # noqa: N802 - http.server dispatch name
        ctx: ServeContext = self.server.context  # type: ignore[attr-defined]
        parsed = urlsplit(self.path)
        path = parsed.path
        query = parse_qs(parsed.query, keep_blank_values=True)
        fmt = ((query.get("format") or ["text"])[0] or "text").lower()
        remote = self.client_address[0] if self.client_address else ""
        clean_qs = _strip_token_qs(parsed.query)

        if path == "/favicon.ico":
            self._send(204, b"", "image/x-icon")
            return
        if path == "/robots.txt":
            self._send(200, b"User-agent: *\nDisallow: /\n", "text/plain; charset=utf-8")
            return

        ok, who, cookie, via = ctx.authenticate(self.headers, query)
        if not ok:
            # Courtesy landing page for the workspace HOME opened in a browser
            # without a token: a clean, on-brand page that explains how to get in,
            # served 200 so a new user never hits a bare 401 wall. It shares no
            # workspace data and reveals no token. EVERY other path (and any
            # ?format=json) stays token-gated with a 401 below. A client that
            # explicitly presented a bearer credential (right or wrong) is an API
            # auth attempt, so it gets an honest 401, never the landing.
            presented_bearer = (self.headers.get("Authorization", "") or ""
                                )[:7].lower() == "bearer "
            if path == "/" and fmt != "json" and not presented_bearer:
                ctx.audit.record(who="-", method=self.command, path=path,
                                 query=clean_qs, status=200, remote=remote)
                self._send(200, _render.render_landing_html(
                    workspace=ctx.workspace, host_display=self._display_host()
                ).encode("utf-8"), "text/html; charset=utf-8")
                return
            ctx.audit.record(who="-", method=self.command, path=path,
                             query=clean_qs, status=401, remote=remote)
            if fmt == "json":
                self._send(401, _json_bytes({
                    "error": "unauthenticated",
                    "hint": "send Authorization: Bearer <token> or open /?token=<token>",
                }), "application/json; charset=utf-8", {"WWW-Authenticate": "Bearer"})
            else:
                self._send(401, _render.render_401_html(
                    host_display=self._display_host()).encode("utf-8"),
                    "text/html; charset=utf-8", {"WWW-Authenticate": "Bearer"})
            return

        extra = {}
        if cookie:
            extra["Set-Cookie"] = cookie

        # A token-in-URL browser navigation: set the cookie and redirect to the
        # same path with the token stripped, so the secret leaves the address bar.
        if via == "query" and fmt != "json":
            location = urlunsplit(("", "", path, clean_qs, ""))
            ctx.audit.record(who=who, method=self.command, path=path,
                             query=clean_qs, status=302, remote=remote)
            self._send(302, b"", "text/html; charset=utf-8",
                       dict(extra, Location=location or "/"))
            return

        try:
            status, body, ctype, rextra = self._route(ctx, path, query, fmt)
        except Exception as exc:  # never leak a stack trace to the client
            status, body, ctype, rextra = self._server_error(exc, fmt)
        extra.update(rextra or {})
        ctx.audit.record(who=who, method=self.command, path=path,
                         query=clean_qs, status=status, remote=remote)
        self._send(status, body, ctype, extra)

    def do_POST(self):  # noqa: N802 - http.server dispatch name
        """The server's write routes: ``POST /calls/<subject>/pin`` (R9) and
        ``POST /review/<subject>/label`` (W2.6a).

        Auth is the same bearer/cookie check every GET runs -- an
        unauthenticated POST is a 401 and is never routed (no courtesy landing
        on a write). On top of it sits a CSRF fence for the browser path: the
        session cookie is already ``SameSite=Strict``, and a cookie-
        authenticated POST must ALSO present a same-origin ``Origin`` (or
        ``Referer``) header matching the request's own ``Host`` -- a forged
        cross-site form carries a foreign or absent Origin and is refused 403
        before any handler runs. A request that authenticates by presenting
        the bearer secret itself (header or ``?token=``) needs no origin
        check: a cross-site attacker cannot set an ``Authorization`` header or
        know the token. Every attempt -- accepted or refused -- lands in the
        same append-only audit log as every read."""
        ctx: ServeContext = self.server.context  # type: ignore[attr-defined]
        parsed = urlsplit(self.path)
        path = parsed.path
        query = parse_qs(parsed.query, keep_blank_values=True)
        fmt = ((query.get("format") or ["text"])[0] or "text").lower()
        remote = self.client_address[0] if self.client_address else ""
        clean_qs = _strip_token_qs(parsed.query)

        ok, who, cookie, via = ctx.authenticate(self.headers, query)
        if not ok:
            ctx.audit.record(who="-", method=self.command, path=path,
                             query=clean_qs, status=401, remote=remote)
            if fmt == "json":
                self._send(401, _json_bytes({
                    "error": "unauthenticated",
                    "hint": "send Authorization: Bearer <token>",
                }), "application/json; charset=utf-8",
                    {"WWW-Authenticate": "Bearer"})
            else:
                self._send(401, _render.render_401_html(
                    host_display=self._display_host()).encode("utf-8"),
                    "text/html; charset=utf-8", {"WWW-Authenticate": "Bearer"})
            return
        extra = {}
        if cookie:
            extra["Set-Cookie"] = cookie

        if via == "cookie" and not self._post_same_origin():
            status, body, ctype, rextra = self._write_refused(
                ctx, fmt, 403, "Write refused", "/calls",
                "cross-origin write refused: this POST authenticated with a "
                "session cookie but carried no same-origin Origin/Referer "
                "header. Use the workspace page's own form, or send "
                "Authorization: Bearer <token>.")
        else:
            try:
                status, body, ctype, rextra = self._route_post(ctx, path, fmt)
            except Exception as exc:  # never leak a stack trace to the client
                status, body, ctype, rextra = self._server_error(exc, fmt)
        extra.update(rextra or {})
        ctx.audit.record(who=who, method=self.command, path=path,
                         query=clean_qs, status=status, remote=remote)
        self._send(status, body, ctype, extra)

    def _post_same_origin(self) -> bool:
        """True when the POST's ``Origin`` (or, absent that, ``Referer``)
        names this server itself. The comparison is host:port against the
        request's own ``Host`` header -- the value the browser used to reach
        us -- so the check holds on any bind address without configuration.
        Absent both headers the answer is ``False`` (fail closed)."""
        host = (self.headers.get("Host") or "").strip().lower()
        if not host:
            return False
        origin = (self.headers.get("Origin") or "").strip()
        if origin:
            return urlsplit(origin).netloc.lower() == host
        referer = (self.headers.get("Referer") or "").strip()
        if referer:
            return urlsplit(referer).netloc.lower() == host
        return False

    def _route_post(self, ctx, path, fmt):
        review = _REVIEW_LABEL_PATH.match(path)
        if review:
            return self._post_review_label(ctx, unquote(review.group(1)), fmt)
        match = _PIN_PATH.match(path)
        if not match:
            return self._not_found(ctx, fmt, "No such write route: " + path)
        subject = unquote(match.group(1))
        from .pin import PinRefused, pin_candidate
        try:
            form = self._read_form()
        except ValueError as exc:
            return self._pin_refused(ctx, fmt, 400, str(exc))
        try:
            result = pin_candidate(
                home=ctx.home, workspace=ctx.workspace,
                production_db=ctx.production_db, subject=subject,
                candidate=form.get("candidate"), expect=form.get("expect"),
                evidence_sha256=form.get("evidence_sha256"),
                rationale=form.get("rationale"),
                reviewer=form.get("reviewer"))
        except PinRefused as refusal:
            return self._pin_refused(ctx, fmt, refusal.status, refusal.reason)
        if fmt == "json":
            return 200, _json_bytes(result), "application/json; charset=utf-8", {}
        doc = _render.page("Pinned to contract", "/calls",
                           _render.render_pin_result(result),
                           workspace=ctx.workspace)
        return 200, doc.encode("utf-8"), "text/html; charset=utf-8", {}

    def _post_review_label(self, ctx, subject, fmt):
        """Record one human review label (W2.6a). Every field comes from the
        form the person submitted; a refusal writes nothing."""
        from .review import ReviewRefused, record_label
        try:
            form = self._read_form()
        except ValueError as exc:
            return self._write_refused(ctx, fmt, 400, "Label refused",
                                       "/review", str(exc))
        try:
            result = record_label(
                workspace=ctx.workspace, production_db=ctx.production_db,
                labels_dir=ctx.labels_dir, subject=subject,
                rubric=form.get("rubric"), label=form.get("label"),
                reviewer=form.get("reviewer"),
                evidence_sha256=form.get("evidence_sha256"),
                note=form.get("note"))
        except ReviewRefused as refusal:
            return self._write_refused(ctx, fmt, refusal.status,
                                       "Label refused", "/review",
                                       refusal.reason)
        if fmt == "json":
            return 200, _json_bytes(result), "application/json; charset=utf-8", {}
        doc = _render.page("Label recorded", "/review",
                           _render.render_review_label_result(result),
                           workspace=ctx.workspace)
        return 200, doc.encode("utf-8"), "text/html; charset=utf-8", {}

    def _read_form(self, limit: int = 64 * 1024) -> dict:
        """The POST body as a flat form dict. Only
        ``application/x-www-form-urlencoded`` is accepted (the plain-HTML form
        and the fetch enhancement both send it), the size is bounded, and a
        malformed body raises ``ValueError`` (-> 400)."""
        ctype = (self.headers.get("Content-Type") or "").split(";", 1)[0]
        if ctype.strip().lower() != "application/x-www-form-urlencoded":
            raise ValueError(
                "the form posts application/x-www-form-urlencoded; got "
                + repr(ctype or None))
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError:
            raise ValueError("Content-Length must be an integer") from None
        if not 0 <= length <= limit:
            raise ValueError("request body must be 0..%d bytes" % limit)
        raw = self.rfile.read(length).decode("utf-8", "replace")
        return {key: values[0]
                for key, values in parse_qs(raw, keep_blank_values=True).items()}

    def _write_refused(self, ctx, fmt, status, title, active, reason):
        """A refused write on any route: the status + reason, nothing
        written."""
        if fmt == "json":
            return status, _json_bytes({"error": title.lower(),
                                        "message": reason}), \
                "application/json; charset=utf-8", {}
        doc = _render.page(title, active,
                           _render.render_write_refused(title, reason),
                           workspace=ctx.workspace)
        return status, doc.encode("utf-8"), "text/html; charset=utf-8", {}

    def _pin_refused(self, ctx, fmt, status, reason):
        """A refused pin: the status + reason, and NO artifact exists. One
        shape for both surfaces, mirroring the CLI's refuse-with-reason exit."""
        if fmt == "json":
            return status, _json_bytes({"error": "pin refused",
                                        "message": reason}), \
                "application/json; charset=utf-8", {}
        doc = _render.page("Pin refused", "/calls",
                           _render.render_pin_refused(reason),
                           workspace=ctx.workspace)
        return status, doc.encode("utf-8"), "text/html; charset=utf-8", {}

    # -- routing ----------------------------------------------------------

    def _route(self, ctx, path, query, fmt):
        if path == "/":
            return self._view(ctx, "readiness", query, fmt)
        if path == "/local":
            return self._local_results(ctx, fmt)
        if path.startswith("/local/report/"):
            return self._local_report(ctx, unquote(path[len("/local/report/"):]), fmt)
        if path == "/scenarios":
            return self._view(ctx, "matrix", query, fmt)
        if path == "/clusters":
            return self._view(ctx, "clusters", query, fmt)
        if path in ("/health", "/production"):
            return self._view(ctx, "health", query, fmt)
        if path == "/calls":
            return self._calls_feed(ctx, query, fmt)
        if path == "/trends":
            return self._trends(ctx, query, fmt)
        if path == "/review":
            return self._review_queue(ctx, query, fmt)
        if path == "/alerts":
            return self._alerts(ctx, query, fmt)
        if path == "/monitor":
            return self._monitor_trends(ctx, query, fmt)
        if path.startswith("/calls/"):
            subject = unquote(path.split("/", 2)[2]) if path.count("/") >= 2 else ""
            return self._call_detail(ctx, subject, fmt)
        if path == "/records":
            return self._records_list(ctx, fmt)
        if path.startswith("/records/"):
            rid = unquote(path.split("/", 2)[2]) if path.count("/") >= 2 else ""
            return self._record_detail(ctx, rid, fmt)
        if path.startswith("/conversation/") or path.startswith("/conversations/"):
            cid = unquote(path.split("/", 2)[2]) if path.count("/") >= 2 else ""
            return self._inspector(ctx, cid, fmt)
        if path.startswith("/evidence/"):
            return self._evidence(ctx, path.split("/", 2)[2] if path.count("/") >= 2 else "")
        return self._not_found(ctx, fmt, "No such page: " + path)

    def _view(self, ctx, name, query, fmt):
        reg = ctx.open_registry()
        try:
            ws = ctx.workspace
            if name == "readiness":
                model = _data.build_release_readiness(reg, ws)
                title, active = "Release readiness", "/"
                html = _render.render_release_readiness(model)
            elif name == "matrix":
                model = _data.build_scenario_matrix(
                    reg, ws, agent=_q(query, "agent"), release=_q(query, "release"),
                    suite=_q(query, "suite"), status=_q(query, "status"))
                title, active = "Scenario matrix", "/scenarios"
                html = _render.render_scenario_matrix(model)
            elif name == "clusters":
                model = _data.build_failure_clusters(
                    reg, ws, dimension=_q(query, "dimension"), kind=_q(query, "kind"))
                title, active = "Failure clusters", "/clusters"
                html = _render.render_failure_clusters(model)
            else:  # health
                model = _data.build_production_health(
                    reg,
                    ws,
                    production_evidence=ctx.read_production_evidence(),
                )
                title, active = "Suite health", "/health"
                html = _render.render_production_health(model)
        finally:
            reg.close()
        if fmt == "json":
            return 200, _json_bytes(model), "application/json; charset=utf-8", {}
        doc = _render.page(title, active, html, workspace=ctx.workspace)
        return 200, doc.encode("utf-8"), "text/html; charset=utf-8", {}

    def _local_results(self, ctx, fmt):
        """What check / scan / pin wrote under the results folder: read fresh
        from the files on every request, nothing imported or written."""
        model = _local.build_local_results(ctx.results_dir)
        if fmt == "json":
            return 200, _json_bytes(model), "application/json; charset=utf-8", {}
        doc = _render.page("Your results", "/local",
                           _render.render_local_results(model),
                           workspace=ctx.workspace)
        return 200, doc.encode("utf-8"), "text/html; charset=utf-8", {}

    def _local_report(self, ctx, name, fmt):
        """A self-contained HTML report check or scan wrote in hotato-output/.
        Only the exact report file names resolve (see local_results.report_path)."""
        path = _local.report_path(ctx.results_dir, name)
        if path is None:
            return self._not_found(ctx, fmt, "No such report: %r" % name)
        try:
            with open_regular(path, "rb") as fh:
                body = fh.read()
        except (OSError, ValueError):
            return self._not_found(ctx, fmt, "No such report: %r" % name)
        return 200, body, "text/html; charset=utf-8", {}

    def _inspector(self, ctx, conversation_id, fmt):
        reg = ctx.open_registry()
        try:
            store = ctx.open_store()
            model = _data.build_conversation_inspector(
                reg, ctx.workspace, conversation_id, store=store)
        finally:
            reg.close()
        if model is None:
            return self._not_found(
                ctx, fmt, "No conversation %r in workspace %r." % (
                    conversation_id, ctx.workspace),
                extra_json={"conversation_id": conversation_id})
        if fmt == "json":
            return 200, _json_bytes(model), "application/json; charset=utf-8", {}
        doc = _render.page("Conversation", "conversation",
                           _render.render_conversation_inspector(model),
                           workspace=ctx.workspace)
        return 200, doc.encode("utf-8"), "text/html; charset=utf-8", {}

    def _calls_feed(self, ctx, query, fmt):
        """The console call feed (R5) with its trends strip (R8) and the cheap
        content hash the polling refresh revalidates against (R7): the model's
        canonical JSON bytes are hashed into an ETag; a request presenting the
        same ``If-None-Match`` gets a body-less 304, so the every-few-seconds
        poll costs one bounded read and no transfer while nothing changed. A
        malformed filter/cursor/limit is a 400, never a silently dropped
        filter."""
        reg = ctx.open_registry()
        try:
            model = _data.build_calls_feed(
                ctx.workspace, ctx.production_db, reg=reg,
                state=_q(query, "state"), scorability=_q(query, "scorability"),
                since=_q(query, "since"), until=_q(query, "until"),
                cursor=_q(query, "cursor"), limit=_q(query, "limit"))
        except ValueError as exc:
            return self._bad_request(ctx, fmt, str(exc))
        finally:
            reg.close()
        body = _json_bytes(model)
        etag = '"%s"' % hashlib.sha256(body).hexdigest()[:32]
        if self.headers.get("If-None-Match") == etag:
            return 304, b"", "text/plain; charset=utf-8", {"ETag": etag}
        if fmt == "json":
            return 200, body, "application/json; charset=utf-8", {"ETag": etag}
        doc = _render.page("Calls", "/calls",
                           _render.render_calls_feed(model, etag=etag),
                           workspace=ctx.workspace)
        return 200, doc.encode("utf-8"), "text/html; charset=utf-8", {"ETag": etag}

    def _trends(self, ctx, query, fmt):
        """Per-day tiles over the console sidecar (W2.5a): calls scored and
        incidents by type. A day with no score record reads "no data" (null
        in the JSON mirror), never 0. A malformed ``days``/``end`` is a 400."""
        try:
            model = _data.build_console_trends(
                ctx.workspace, ctx.production_db, days=_q(query, "days"),
                end=_q(query, "end"))
        except ValueError as exc:
            return self._bad_request(ctx, fmt, str(exc))
        if fmt == "json":
            return 200, _json_bytes(model), "application/json; charset=utf-8", {}
        doc = _render.page("Trends", "/trends",
                           _render.render_console_trends(model),
                           workspace=ctx.workspace)
        return 200, doc.encode("utf-8"), "text/html; charset=utf-8", {}

    def _alerts(self, ctx, query, fmt):
        """Every stored alert transition, newest first (W2.5c): the
        production evidence database's alert transitions and the monitor
        store's alert log, each in its own section. Reading never writes."""
        try:
            model = _data.build_alerts_view(
                ctx.workspace, ctx.production_db, ctx.monitor_store,
                limit=_q(query, "limit"))
        except ValueError as exc:
            return self._bad_request(ctx, fmt, str(exc))
        if fmt == "json":
            return 200, _json_bytes(model), "application/json; charset=utf-8", {}
        doc = _render.page("Alerts", "/alerts", _render.render_alerts(model),
                           workspace=ctx.workspace)
        return 200, doc.encode("utf-8"), "text/html; charset=utf-8", {}

    def _monitor_trends(self, ctx, query, fmt):
        """Per-day tiles and drift status over the ``hotato monitor`` store
        (``--monitor-store``). A day with no monitored call reads no data;
        a malformed ``days``/``end`` is a 400."""
        try:
            model = _data.build_monitor_view(
                ctx.workspace, ctx.monitor_store, days=_q(query, "days"),
                end=_q(query, "end"), agent=_q(query, "agent"))
        except ValueError as exc:
            return self._bad_request(ctx, fmt, str(exc))
        if fmt == "json":
            return 200, _json_bytes(model), "application/json; charset=utf-8", {}
        doc = _render.page("Monitor", "/monitor",
                           _render.render_monitor_trends(model),
                           workspace=ctx.workspace)
        return 200, doc.encode("utf-8"), "text/html; charset=utf-8", {}

    def _review_queue(self, ctx, query, fmt):
        """The human review queue (W2.6a): flagged calls with their labels.
        Reading it never writes a label."""
        try:
            model = _data.build_review_queue(
                ctx.workspace, ctx.production_db, ctx.labels_dir,
                limit=_q(query, "limit"))
        except ValueError as exc:
            return self._bad_request(ctx, fmt, str(exc))
        if fmt == "json":
            return 200, _json_bytes(model), "application/json; charset=utf-8", {}
        doc = _render.page("Review", "/review",
                           _render.render_review_queue(model),
                           workspace=ctx.workspace)
        return 200, doc.encode("utf-8"), "text/html; charset=utf-8", {}

    def _call_detail(self, ctx, subject, fmt):
        """One call's derived record (R6). The JSON mirror returns the same
        model the HTML renders; an unknown subject (or a console that is not
        wired) is a 404, and an unusable sidecar (schema mismatch) is a 400
        carrying the rebuild instruction -- fail closed, never render wrong
        derived data."""
        try:
            model = _data.build_call_detail(ctx.workspace, ctx.production_db,
                                            subject)
        except ValueError as exc:
            return self._bad_request(ctx, fmt, str(exc))
        if model is None:
            return self._not_found(
                ctx, fmt, "No scored call %r in the console sidecar." % subject,
                extra_json={"subject": subject})
        if fmt == "json":
            return 200, _json_bytes(model), "application/json; charset=utf-8", {}
        doc = _render.page("Call", "/calls",
                           _render.render_call_detail(model),
                           workspace=ctx.workspace)
        return 200, doc.encode("utf-8"), "text/html; charset=utf-8", {}

    def _bad_request(self, ctx, fmt, message):
        if fmt == "json":
            return 400, _json_bytes({"error": "bad request", "message": message}), \
                "application/json; charset=utf-8", {}
        doc = _render.page("Bad request", "/calls",
                           _render.render_400(message), workspace=ctx.workspace)
        return 400, doc.encode("utf-8"), "text/html; charset=utf-8", {}

    def _records_list(self, ctx, fmt):
        """The read-only Failure Record index. Reads ``<home>/records`` fresh
        (never writes it); an absent/empty directory renders an explicit empty
        state, never a fabricated record."""
        model = _data.build_records_list(ctx.home, ctx.workspace)
        if fmt == "json":
            return 200, _json_bytes(model), "application/json; charset=utf-8", {}
        doc = _render.page("Failure records", "/records",
                           _render.render_records_list(model),
                           workspace=ctx.workspace)
        return 200, doc.encode("utf-8"), "text/html; charset=utf-8", {}

    def _record_detail(self, ctx, record_id, fmt):
        """One Failure Record by its URL-safe id. The id is validated and
        contained to the records root (traversal/symlink escape refused) in the
        data layer; an unknown/unsafe/invalid id renders a 404. The JSON mirror
        returns the canonical ``hotato.failure-record.v1`` -- the exact object the
        HTML view renders, so the two can never diverge."""
        record = _data.build_record_detail(ctx.home, record_id)
        if record is None:
            return self._not_found(
                ctx, fmt, "No such failure record: %r" % record_id,
                extra_json={"record_id": record_id})
        if fmt == "json":
            return 200, _json_bytes(record), "application/json; charset=utf-8", {}
        doc = _render.page("Failure record", "/records",
                           _render.render_record_detail(record),
                           workspace=ctx.workspace)
        return 200, doc.encode("utf-8"), "text/html; charset=utf-8", {}

    def _evidence(self, ctx, digest):
        """Serve a raw evidence blob by digest (drill-to-evidence). The
        content-addressed store is a SHARED blob pool keyed by digest, so blob
        presence is NOT authority: the read is refused unless ``digest`` is
        reachable from a LIVE registry ROOT scoped to THIS workspace (named by a
        workspace-scoped reference-edge row, or declared by a rooted manifest's
        own artifacts). CAS lineage is never consulted -- a foreign-rooted or
        orphaned blob 404s. Authorized blobs are served ``text/plain`` with
        ``nosniff`` so a crafted blob can never execute in the browser."""
        if not _HEX64.match(digest or ""):
            return 400, _json_bytes({"error": "a 64-hex sha256 digest is required"}), \
                "application/json; charset=utf-8", {}
        store = ctx.open_store()
        authorized = False
        if store is not None:
            reg = ctx.open_registry()
            try:
                authorized = _data.evidence_digest_authorized(
                    reg, ctx.workspace, store, digest)
            finally:
                reg.close()
        # Refuse (404) both an unreachable digest and an authorized-but-absent
        # one, with one indistinguishable message: never confirm a blob the caller
        # is not entitled to, and never fabricate one it is.
        if store is None or not authorized or not store.has(digest):
            return 404, _json_bytes({"error": "no such artifact in this workspace",
                                     "digest": digest}), \
                "application/json; charset=utf-8", {}
        path = store.path_for(digest)
        try:
            size = os.path.getsize(path)
        except OSError:
            size = 0
        if size > _EVIDENCE_MAX_BYTES:
            return 413, _json_bytes({
                "error": "artifact too large to view here",
                "digest": digest, "bytes": size,
                "hint": "large/binary evidence is not streamed through the viewer"}), \
                "application/json; charset=utf-8", {}
        # Verified read at the serving boundary: re-hash the stored bytes and
        # refuse (500) if they do not match the requested digest. ``has()`` above
        # only proves a file EXISTS at the address; a blob poisoned out-of-band
        # (or bit-rotted) must never be streamed to a viewer as authentic
        # evidence. Fail closed rather than serve mismatched bytes.
        from ..fleet.store import BlobIntegrityError
        try:
            data = store.get_bytes(digest, verify=True)
        except BlobIntegrityError:
            return 500, _json_bytes({
                "error": "artifact failed integrity verification",
                "digest": digest}), \
                "application/json; charset=utf-8", {}
        return 200, data, "text/plain; charset=utf-8", {
            "Content-Disposition": "inline; filename=\"%s.txt\"" % digest[:16]}

    def _not_found(self, ctx, fmt, message, extra_json=None):
        if fmt == "json":
            payload = {"error": "not found", "message": message}
            if extra_json:
                payload.update(extra_json)
            return 404, _json_bytes(payload), "application/json; charset=utf-8", {}
        doc = _render.page("Not found", "not-found",
                           _render.render_404(message), workspace=ctx.workspace)
        return 404, doc.encode("utf-8"), "text/html; charset=utf-8", {}

    def _server_error(self, exc, fmt):
        msg = "internal error while rendering this view"
        if fmt == "json":
            return 500, _json_bytes({"error": msg}), "application/json; charset=utf-8", {}
        html = ('<h2 class="vh">Something went wrong</h2>'
                '<div class="notice">%s.</div>' % msg)
        try:
            doc = _render.page("Error", "error", html, workspace="?")
        except Exception:
            doc = "<!doctype html><h1>500</h1>"
        return 500, doc.encode("utf-8"), "text/html; charset=utf-8", {}

    # -- helpers ----------------------------------------------------------

    def _display_host(self) -> str:
        """A loopback-safe ``host:port`` to echo into the unauthenticated pages.
        Derived from the server's own bind address (never a client-supplied Host
        header), so a wildcard bind shows a usable ``127.0.0.1`` link."""
        ctx: ServeContext = self.server.context  # type: ignore[attr-defined]
        port = self.server.server_address[1]
        host = ctx.bind_host
        disp = "127.0.0.1" if host in ("", "0.0.0.0", "::") else host
        return "%s:%d" % (disp, port)

    # -- response ---------------------------------------------------------

    def _send(self, code, body, content_type, extra_headers=None):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD" and body:
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass


class _WorkspaceServer(ThreadingHTTPServer):
    daemon_threads = True         # a request thread never blocks shutdown
    allow_reuse_address = True    # fast restart on the same port

    def __init__(self, address, handler, context: ServeContext):
        super().__init__(address, handler)
        self.context = context


def build_server(context: ServeContext, host: str, port: int) -> _WorkspaceServer:
    """Bind and return the threaded workspace server. Raises ``OSError`` (a
    HANDLED usage error -> exit 2) if the address/port is unavailable."""
    try:
        return _WorkspaceServer((host, port), _Handler, context)
    except OSError as exc:
        raise OSError("could not bind %s:%d (%s)" % (host, port, exc)) from exc


# =========================================================================
# CLI entry point
# =========================================================================

def run_serve(*, workspace: str, host: str = "127.0.0.1", port: int = 8321,
              registry: Optional[str] = None, token: Optional[str] = None,
              token_file: Optional[str] = None, open_browser: bool = True,
              production_db: Optional[str] = None,
              score_production: bool = False,
              landing: str = "/",
              monitor_store: Optional[str] = None,
              results_dir: Optional[str] = None) -> int:
    """Start the workspace server and serve until interrupted. Returns 0 on a
    clean shutdown. Raises ``ValueError``/``OSError`` (HANDLED -> exit 2) on a bad
    registry, an unusable token, or an unavailable port.

    On start, unless ``open_browser`` is false (or the environment says not to;
    see :func:`_maybe_open_browser`), the default browser is pointed at the
    tokenised URL so the first thing a new user sees is a working workspace, not
    an auth wall. ``landing`` is the path that tokenised URL opens (every view
    stays reachable either way): ``hotato console`` lands on ``/calls``."""
    home = os.path.abspath(os.path.expanduser(registry)) if registry else DEFAULT_HOME

    # Validate the registry opens (schema-version gate); read-only thereafter.
    Registry(home=home).close()

    resolved_production_db = None
    if production_db is not None:
        # Validate before binding or printing a success banner.  The snapshot is
        # discarded; requests reopen mode=ro so the page reflects current state.
        from .production_bridge import read_production_snapshot

        snapshot = read_production_snapshot(production_db)
        resolved_production_db = snapshot["source"]["path"]

    if score_production and resolved_production_db is None:
        raise ValueError(
            "--score-production needs --production-db (the evidence database "
            "the scoring worker reads)"
        )

    resolved_monitor_store = None
    if monitor_store is not None:
        resolved_monitor_store = os.path.abspath(os.path.expanduser(monitor_store))
        if not os.path.isdir(os.path.join(resolved_monitor_store, "events")):
            raise ValueError(
                f"--monitor-store {monitor_store!r} is not a monitor store (no "
                "events/ folder); point it at the directory hotato monitor run "
                "writes")

    state_dir = os.path.join(home, "serve", _safe_dirname(workspace))
    os.makedirs(state_dir, mode=0o700, exist_ok=True)

    tok, source, generated = resolve_token(state_dir, token=token, token_file=token_file)
    audit = AuditLog(os.path.join(state_dir, "audit.jsonl"))
    ctx = ServeContext(
        home=home, workspace=workspace, store_root=_data.store_root_for(home),
        token=tok, state_dir=state_dir, audit=audit, sessions=SessionStore(),
        bind_host=host, production_db=resolved_production_db,
        monitor_store=resolved_monitor_store,
        results_dir=results_dir,
    )
    server = build_server(ctx, host, port)

    # Optional score-on-arrival: a background worker (never a second server;
    # the bind and auth above are unchanged) reads the evidence db mode=ro and
    # writes derived score records to the console sidecar beside it.
    score_worker = None
    score_store = None
    if score_production:
        from ..console_store import ConsoleStore
        from ..console_worker import ConsoleScoreWorker, default_console_path

        score_store = ConsoleStore(default_console_path(resolved_production_db))
        score_worker = ConsoleScoreWorker(resolved_production_db, score_store)

    if not landing.startswith("/"):
        raise ValueError("landing must be an absolute path like '/calls'")

    display_host = "127.0.0.1" if host in ("", "0.0.0.0", "::") else host
    # The one line that carries the secret: the tokenised URL a browser can open
    # directly. It is printed once (below) and never written to the audit log.
    url = "http://%s:%d%s?token=%s" % (display_host, port, landing,
                                       quote(tok, safe=""))

    _print_banner(ctx, host, port, source=source, generated=generated,
                  state_dir=state_dir, url=url, display_host=display_host)
    if score_store is not None:
        print("  scoring:   %s   (derived sidecar, rebuildable from the "
              "evidence db with --rebuild-scores; completed sessions are "
              "scored one at a time in the background)"
              % score_store.path, file=sys.stderr)

    # The listening socket is already bound; a browser opened now queues onto the
    # accept backlog and is served the moment `serve_forever` runs.
    if _maybe_open_browser(url, enabled=open_browser):
        print("  browser:   opening http://%s:%d in your default browser."
              % (display_host, port), file=sys.stderr)  # no token on this line
    else:
        print("  browser:   auto-open off. Open the link above to get in.",
              file=sys.stderr)
    print("  stop:      press Ctrl-C", file=sys.stderr)
    sys.stderr.flush()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nhotato ui: shutting down.", file=sys.stderr)
    finally:
        server.server_close()
        if score_worker is not None:
            try:
                score_worker.close()
            finally:
                score_store.close()
    return 0


def _maybe_open_browser(url: str, *, enabled: bool) -> bool:
    """Dispatch the default browser to ``url`` once, returning ``True`` if an open
    was started. It is skipped (returns ``False``) when disabled by ``--no-open``,
    when stdout is not a TTY (so CI and piped/headless runs never spawn one), when
    ``$CI`` or ``$HOTATO_NO_BROWSER`` is set, or when no usable browser is
    registered. The open runs on a daemon thread so a browser that runs in the
    foreground can never block the serve loop or delay shutdown."""
    if not enabled:
        return False
    if os.environ.get("HOTATO_NO_BROWSER"):
        return False
    if os.environ.get("CI"):
        return False
    if not (hasattr(sys.stdout, "isatty") and sys.stdout.isatty()):
        return False
    try:
        webbrowser.get()  # raises webbrowser.Error when nothing is registered
    except Exception:
        return False

    def _open() -> None:
        try:
            webbrowser.open(url, new=2, autoraise=True)
        except Exception:
            pass

    threading.Thread(target=_open, name="hotato-serve-open", daemon=True).start()
    return True


def _print_banner(ctx, host, port, *, source, generated, state_dir, url,
                  display_host):
    base = "http://%s:%d" % (display_host, port)
    out = sys.stderr
    bar = "  " + "-" * 60
    print("", file=out)
    print("  hotato workspace  ·  %r  ·  self-hosted" % ctx.workspace,
          file=out)
    print(bar, file=out)
    print("  Open this in your browser:", file=out)
    print("    %s" % url, file=out)
    print(bar, file=out)
    print("  listening: %s" % base, file=out)
    print("  results:   %s   (what check, scan and pin wrote here: the "
          "Your results view)" % ctx.results_dir, file=out)
    print("  registry:  %s" % ctx.home, file=out)
    if ctx.production_db:
        print("  production evidence: %s   (separate SQLite source, mode=ro; "
              "not imported into fleet)" % ctx.production_db, file=out)
    if ctx.monitor_store:
        print("  monitor store: %s   (read-only: /monitor trends, /alerts)"
              % ctx.monitor_store, file=out)
    if host not in _LOOPBACK:
        print("  WARNING:   bound to %s (not loopback). This workspace is "
              "reachable from your network. Token auth still applies; stop the "
              "server if this was unintended." % host, file=out)
    if generated:
        print("  token:     %s   (generated, stored 0600 at %s)"
              % (ctx.token, os.path.join(state_dir, "token")), file=out)
    else:
        print("  token:     %s   (%s)" % (ctx.token, source), file=out)
    print("  audit log: %s   (append-only)"
          % os.path.join(state_dir, "audit.jsonl"), file=out)
    print("  writes:    two routes -- pin-to-contract (POST /calls/<id>/pin) "
          "and review labels (POST /review/<id>/label, one JSON file each "
          "under %s); both CSRF-fenced and audited; every view reads with "
          "SELECTs. No telemetry, no external calls." % ctx.labels_dir,
          file=out)
    out.flush()
