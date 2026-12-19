"""Request ids, structured logs and error reporting.

- Every request gets an id: the caller's ``X-Request-ID`` when it is a short
  token (letters, digits, ``.``, ``_``, ``:``, ``-``; at most 128), else a new
  one. The response carries it back in ``X-Request-ID`` and every log record
  made while serving the request carries it as ``request_id``.
- With ``HOTATO_CLOUD_LOG_FORMAT=json`` each record is one JSON object a line
  with the fields Cloud Logging reads (``severity``, ``message``, ``time``,
  ``logging.googleapis.com/trace`` from Cloud Run's ``X-Cloud-Trace-Context``
  when ``GOOGLE_CLOUD_PROJECT`` is set). A record with an exception also
  carries the Error Reporting event type and ``serviceContext``, so Cloud Error
  Reporting groups it with no client library.
- An exception no route handled is logged once at ERROR with its traceback,
  and the caller gets a 500 that names the request id, so a report can be
  matched to the log line.
"""

from __future__ import annotations

import contextvars
import datetime as dt
import json
import logging
import os
import re
import sys
import traceback
import uuid
from typing import Optional

REQUEST_ID: contextvars.ContextVar[str] = contextvars.ContextVar("hotato_request_id", default="")
TRACE: contextvars.ContextVar[str] = contextvars.ContextVar("hotato_trace", default="")
HEADER = "X-Request-ID"
_VALID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
ERROR_EVENT = ("type.googleapis.com/google.devtools.clouderrorreporting.v1beta1."
               "ReportedErrorEvent")
SEVERITY = {"DEBUG": "DEBUG", "INFO": "INFO", "WARNING": "WARNING", "ERROR": "ERROR",
            "CRITICAL": "CRITICAL"}
log = logging.getLogger("hotato.cloud.request")


def request_id_from(header: Optional[str]) -> str:
    """The caller's id when it is safe to echo and log, else a new one."""
    raw = (header or "").strip()
    return raw if _VALID.match(raw) else uuid.uuid4().hex


def trace_from(header: Optional[str], project: Optional[str] = None) -> str:
    """Cloud Logging's trace name from ``X-Cloud-Trace-Context`` (TRACE/SPAN;o=1)."""
    project = project if project is not None else os.environ.get("GOOGLE_CLOUD_PROJECT", "")
    tid = (header or "").split("/", 1)[0].strip()
    if not project or not re.fullmatch(r"[0-9a-fA-F]{1,64}", tid):
        return ""
    return f"projects/{project}/traces/{tid}"


class ContextFilter(logging.Filter):
    """Stamps each record with the current request id and trace."""

    def filter(self, record: logging.LogRecord) -> bool:
        if not getattr(record, "request_id", None):
            record.request_id = REQUEST_ID.get()
        if not getattr(record, "trace", None):
            record.trace = TRACE.get()
        return True


class JsonFormatter(logging.Formatter):
    """One JSON object a line, in the shape Cloud Logging and Error Reporting read."""

    def __init__(self, service: str = ""):
        super().__init__()
        self.service = service or os.environ.get("K_SERVICE") or os.environ.get(
            "CLOUD_RUN_JOB") or "hotato-cloud"
        self.version = os.environ.get("K_REVISION", "")

    def format(self, record: logging.LogRecord) -> str:
        msg = record.getMessage()
        out = {
            "severity": SEVERITY.get(record.levelname, "DEFAULT"),
            "time": dt.datetime.fromtimestamp(record.created, dt.timezone.utc)
            .isoformat().replace("+00:00", "Z"),
            "logger": record.name,
        }
        if record.exc_info:
            msg = msg + "\n" + "".join(traceback.format_exception(*record.exc_info))
            out["@type"] = ERROR_EVENT
            ctx = {"service": self.service}
            if self.version:
                ctx["version"] = self.version
            out["serviceContext"] = ctx
        out["message"] = msg
        rid = getattr(record, "request_id", "")
        if rid:
            out["request_id"] = rid
        trace = getattr(record, "trace", "")
        if trace:
            out["logging.googleapis.com/trace"] = trace
        for k in ("method", "path", "status"):
            v = getattr(record, k, None)
            if v is not None:
                out[k] = v
        return json.dumps(out, default=str)


_INSTALLED = {"json": False}


def configure_logging(settings) -> None:
    """Structured logs on the root logger when ``settings.log_format`` is json;
    always the request-id filter. Idempotent."""
    root = logging.getLogger()
    if getattr(settings, "log_format", "text") == "json" and not _INSTALLED["json"]:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(JsonFormatter())
        handler.addFilter(ContextFilter())
        for h in list(root.handlers):
            root.removeHandler(h)
        root.addHandler(handler)
        if root.level == logging.NOTSET or root.level > logging.INFO:
            root.setLevel(logging.INFO)
        _INSTALLED["json"] = True
    for h in root.handlers:
        if not any(isinstance(f, ContextFilter) for f in h.filters):
            h.addFilter(ContextFilter())


def install(app) -> None:
    """The request-id middleware: register it last, so it is the outermost
    and every response (a 429, a 500) carries the id."""
    from fastapi import Request
    from fastapi.responses import HTMLResponse, JSONResponse

    from .security import redact_token_query

    @app.middleware("http")
    async def request_id(request: Request, call_next):
        path = redact_token_query(request.url.path)
        rid = request_id_from(request.headers.get(HEADER))
        tok = REQUEST_ID.set(rid)
        ttok = TRACE.set(trace_from(request.headers.get("x-cloud-trace-context")))
        try:
            try:
                resp = await call_next(request)
            except Exception:  # noqa: BLE001 - logged for Error Reporting, answered as a 500
                log.exception("unhandled error on %s %s", request.method, path,
                              extra={"method": request.method, "path": path,
                                     "status": 500})
                if request.url.path.startswith("/api/") or "json" in request.headers.get(
                        "accept", ""):
                    resp = JSONResponse({"ok": False, "error": "internal error",
                                         "request_id": rid}, status_code=500)
                else:
                    resp = HTMLResponse(
                        "<!doctype html><title>Server error</title><h1>Something went wrong"
                        "</h1><p>The error was logged. Reference: <code>" + rid +
                        "</code></p>", status_code=500)
                resp.headers["Cache-Control"] = "no-store"
                resp.headers["Content-Security-Policy"] = "default-src 'none'"
                resp.headers["X-Content-Type-Options"] = "nosniff"
            else:
                if resp.status_code >= 500:
                    log.warning("%s %s answered %d", request.method, path,
                                resp.status_code,
                                extra={"method": request.method, "path": path,
                                       "status": resp.status_code})
            resp.headers[HEADER] = rid
            return resp
        finally:
            TRACE.reset(ttok)
            REQUEST_ID.reset(tok)
