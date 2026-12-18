"""Request rate limiting, per API token or per client address.

``HOTATO_CLOUD_RATE_LIMIT_PER_MIN`` requests a minute (default 240, 0 = off),
with bursts of up to ``HOTATO_CLOUD_RATE_LIMIT_BURST`` (default: the same
figure). A request that names an API token (``Authorization: Bearer ...``, or
``?token=`` while HOTATO_CLOUD_QUERY_TOKENS is on) counts against that token
(project and SCIM tokens alike, scoped or not), whichever address it comes from; any
other request counts against the client address (``deps.client_ip``, which
reads X-Forwarded-For only behind a trusted proxy). Past the limit the answer
is HTTP 429 with ``Retry-After`` (whole seconds): JSON under ``/api/`` and for
callers that accept JSON, plain text otherwise.

The count is a token bucket held in the server process, so each instance of a
scaled-out service counts on its own: the limit a caller sees is per instance.
``/healthz``, ``/health`` and ``/static/`` are never limited. Tokens are kept only as a
truncated SHA-256, never in the clear. A request with a token is also charged
to its address at :data:`ADDRESS_FACTOR` times the limit, so sending a new
made-up token with every request does not escape the limit.
"""

from __future__ import annotations

import hashlib
import math
import threading
import time
from collections import OrderedDict
from typing import Optional, Tuple

EXEMPT_PREFIXES = ("/static/",)
EXEMPT_PATHS = ("/healthz", "/health")
MAX_KEYS = 20000
ADDRESS_FACTOR = 4   # an address's cap across all the tokens it sends


class Buckets:
    """Token buckets by key: ``rate`` per minute, ``burst`` deep. Least
    recently seen keys are dropped past :data:`MAX_KEYS`."""

    def __init__(self, per_min: int, burst: int = 0, clock=time.monotonic,
                 max_keys: int = MAX_KEYS):
        self.rate = per_min / 60.0
        self.burst = float(burst or per_min)
        self.clock, self.max_keys = clock, max_keys
        self.state: "OrderedDict[str, Tuple[float, float]]" = OrderedDict()
        self.lock = threading.Lock()

    def take(self, key: str) -> Optional[int]:
        """Spend one request for ``key``. None when allowed; else the whole
        seconds until the next one is."""
        now = self.clock()
        with self.lock:
            tokens, last = self.state.pop(key, (self.burst, now))
            tokens = min(self.burst, tokens + (now - last) * self.rate)
            if tokens >= 1.0:
                self.state[key] = (tokens - 1.0, now)
                allowed = True
            else:
                self.state[key] = (tokens, now)
                allowed = False
            while len(self.state) > self.max_keys:
                self.state.popitem(last=False)
        if allowed:
            return None
        return max(1, math.ceil((1.0 - tokens) / self.rate))


def _token(request, query_tokens: bool = True) -> str:
    """The API token the request presents the way the app accepts one: a
    bearer header, or ``?token=`` only while HOTATO_CLOUD_QUERY_TOKENS is on
    (deps.py refuses it otherwise, so it must not buy a token's bucket)."""
    auth = request.headers.get("authorization", "")
    if auth[:7].lower() == "bearer " and auth[7:].strip():
        return auth[7:].strip()
    return request.query_params.get("token", "") if query_tokens else ""


def key_for(request, query_tokens: bool = True) -> str:
    from .deps import client_ip

    tok = _token(request, query_tokens)
    if tok:
        return "t:" + hashlib.sha256(tok.encode("utf-8", "replace")).hexdigest()[:32]
    return "ip:" + client_ip(request)


def address_key(request) -> str:
    from .deps import client_ip
    return "ip:" + client_ip(request)


def install(app, settings) -> Optional[Buckets]:
    """Register the limiter (before the security-header middleware, so a 429
    carries those headers too). Returns the buckets, or None when off."""
    if settings.rate_limit_per_min <= 0:
        return None
    from fastapi import Request
    from fastapi.responses import JSONResponse, PlainTextResponse

    buckets = Buckets(settings.rate_limit_per_min, settings.rate_limit_burst)
    per_addr = Buckets(settings.rate_limit_per_min * ADDRESS_FACTOR,
                       (settings.rate_limit_burst or settings.rate_limit_per_min) * ADDRESS_FACTOR)
    app.state.rate_limit = buckets
    query_tokens = bool(getattr(settings, "query_tokens", False))

    def rate_limit(request: Request):
        path = request.url.path
        if path in EXEMPT_PATHS or path.startswith(EXEMPT_PREFIXES):
            return None
        key = key_for(request, query_tokens)
        wait = buckets.take(key)
        if wait is None and key.startswith("t:"):
            wait = per_addr.take(address_key(request))
        if wait is None:
            return None
        headers = {"Retry-After": str(wait)}
        msg = f"Too many requests. Try again in {wait} s."
        if path.startswith("/api/") or "json" in request.headers.get("accept", ""):
            return JSONResponse({"ok": False, "error": "rate_limited", "message": msg,
                                 "retry_after_s": wait}, status_code=429, headers=headers)
        return PlainTextResponse(msg, status_code=429, headers=headers)

    # Pass receive through unchanged. BaseHTTPMiddleware would wrap a 413
    # raised while reading a chunk in a task group, hiding it from the route.
    def middleware(app):
        async def limited(scope, receive, send):
            if scope["type"] == "http":
                refusal = rate_limit(Request(scope))
                if refusal is not None:
                    return await refusal(scope, receive, send)
            return await app(scope, receive, send)
        return limited

    app.add_middleware(middleware)
    return buckets
