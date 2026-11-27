"""Stripe webhook signatures, stdlib only (the scheme in Stripe's docs: HMAC-SHA256 of
"<timestamp>.<raw body>" with the endpoint secret, hex, in the v1 entries of the
Stripe-Signature header; reject timestamps outside the tolerance)."""
import hashlib
import hmac
import json
import time

TOLERANCE_S = 300


class SignatureError(ValueError):
    pass


def _expected(secret, t, payload):
    return hmac.new(secret.encode(), f"{t}.".encode() + payload, hashlib.sha256).hexdigest()


def sign(payload, secret, t=None):
    """Header value for a payload (tests and local replays)."""
    t = int(time.time()) if t is None else int(t)
    return f"t={t},v1={_expected(secret, t, payload)}"


def verify(payload, header, secrets, tolerance=TOLERANCE_S, now=None):
    """-> parsed event. secrets: one or more endpoint secrets (rotation). Raises SignatureError."""
    if isinstance(secrets, str):
        secrets = [s for s in secrets.split(",") if s.strip()]
    if not secrets:
        raise SignatureError("no webhook secret configured")
    t, sigs = None, []
    for part in (header or "").split(","):
        k, _, v = part.strip().partition("=")
        if k == "t":
            t = v
        elif k == "v1":
            sigs.append(v)
    if not t or not t.isdigit() or not sigs:
        raise SignatureError("malformed Stripe-Signature header")
    if abs((now or time.time()) - int(t)) > tolerance:
        raise SignatureError("timestamp outside the tolerance")
    ok = any(hmac.compare_digest(_expected(s.strip(), t, payload), v)
             for s in secrets for v in sigs)
    if not ok:
        raise SignatureError("no matching v1 signature")
    try:
        return json.loads(payload)
    except ValueError as exc:
        raise SignatureError("body is not JSON") from exc
