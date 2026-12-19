"""Password hashing, at-rest encryption, API tokens, CSRF, login throttling."""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import re
import secrets
import unicodedata

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from cryptography.fernet import Fernet, InvalidToken

_hasher = PasswordHasher()
# A real hash to verify against when the account does not exist, so a login for
# an unknown email costs the same as one for a known email.
_DUMMY_HASH = _hasher.hash("hotato-dummy-password")

LOGIN_MIN_CHARS = 10
TOKEN_PREFIX = "hto_"


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(stored: str | None, password: str) -> bool:
    # Link-only, directory and reset accounts have a marker, not an Argon2
    # hash. Give them the same work as a missing account, never a match.
    usable = bool(stored and not stored.startswith("!"))
    try:
        return _hasher.verify(stored if usable else _DUMMY_HASH, password) and usable
    except (VerificationError, InvalidHashError):
        return False


def _derive(secret: str, purpose: str) -> bytes:
    return hmac.new(secret.encode(), purpose.encode(), hashlib.sha256).digest()


class Vault:
    """Fernet encryption of connection secrets, key derived from the app secret."""

    def __init__(self, secret: str):
        self._f = Fernet(base64.urlsafe_b64encode(_derive(secret, "hotato-cloud/fernet")))
        self._csrf_key = _derive(secret, "hotato-cloud/csrf")
        self._demo_key = _derive(secret, "hotato-cloud/demo")
        # Keys the audit-log pseudonyms (audit.pseudonymise): stable per server.
        self.audit_key = _derive(secret, "hotato-cloud/audit-pseudonym")

    def encrypt(self, plaintext: str) -> str:
        return self._f.encrypt(plaintext.encode()).decode()

    def decrypt(self, blob: str) -> str:
        try:
            return self._f.decrypt(blob.encode()).decode()
        except InvalidToken as exc:
            raise ValueError("stored secret cannot be decrypted with the current "
                             "HOTATO_CLOUD_SECRET") from exc

    def csrf_token(self, binding: str) -> str:
        return hmac.new(self._csrf_key, binding.encode(), hashlib.sha256).hexdigest()

    def csrf_ok(self, binding: str, supplied: str) -> bool:
        return bool(binding and supplied) and supplied.isascii() and hmac.compare_digest(
            self.csrf_token(binding), supplied)

    def demo_token(self, expires_at: int) -> str:
        """A signed, stateless demo-session token valid until ``expires_at`` (epoch
        seconds): no row per visitor, so opening the demo writes nothing."""
        mac = hmac.new(self._demo_key, str(int(expires_at)).encode(), hashlib.sha256).hexdigest()
        return f"{int(expires_at)}.{mac}"

    def demo_ok(self, token: str, now: float) -> bool:
        stamp, _, mac = (token or "").partition(".")
        if not (stamp.isascii() and stamp.isdigit()) or len(stamp) > 12 or int(stamp) <= now:
            return False
        return token.isascii() and hmac.compare_digest(self.demo_token(int(stamp)), token)


CHECKOUT_REF_SIG_LEN = 32


def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


_LINK_SECRET = re.compile(r"((?:^|[?&])(?:token|t)=|/invite/)[^/?&#\s\"']+", re.I)


def redact_token_query(text: str) -> str:
    """Strip email links, invitations and legacy webhook secrets from log text."""
    return _LINK_SECRET.sub(r"\1[redacted]", text)


def new_secret_token(prefix: str = "") -> str:
    return prefix + secrets.token_urlsafe(32)


def new_id() -> str:
    return secrets.token_hex(12)


# ------------------------------------------------------------ password policy
# Offline checks every password gets (sign-up, invite, password change). The
# list holds common passwords long enough to pass the length rule; the online
# breached-password check (pwned_count) is opt-in (HOTATO_CLOUD_PWNED_CHECK).

LOGIN_MAX_CHARS = 1024
COMMON_PASSWORDS = frozenset("""
1234567890 12345678910 123456789a 0987654321 1q2w3e4r5t 1qaz2wsx3edc qwertyuiop
qwertyuiop1 asdfghjkl1 zxcvbnm123 password12 password123 password1234 password1!
passw0rd12 p@ssw0rd123 iloveyou12 iloveyou123 sunshine12 princess12 football12
baseball12 starwars12 qwerty1234 qwerty12345 qwerty123456 abc1234567 abcdefghij
abcdefg123 letmein123 welcome123 welcome1234 changeme123 administrator admin12345
admin123456 trustno1234 monkey12345 dragon12345 superman12 batman1234 michael123
whatever12 1111111111 0000000000 1234512345 1122334455 9876543210 a1b2c3d4e5
q1w2e3r4t5 zaq12wsx3 zaq1zaq1zaq1 1qazxsw23edc qazwsxedc123 password01 summer2024
summer2025 summer2026 winter2024 winter2025 winter2026 spring2025 autumn2025
hotato12345 hotatohotato correcthorse correcthorsebatterystaple
""".split())


ODD_EMAIL = ("The part of this email address before the @ has a character in an unusual or "
             "invisible form, such as a full-width letter, or one that plain addresses do not "
             "have, such as a comma. Write it in plain characters.")
_NOT_PLAIN = frozenset('"(),:;<>[\\]@')      # only a quoted or a second address has these
# Characters a page shows as nothing, outside the categories Cf and Cc: Unicode's
# Default_Ignorable_Code_Point ranges, and the blank Braille pattern.
_UNSEEN = ((0x034F, 0x034F), (0x115F, 0x1160), (0x17B4, 0x17B5), (0x180B, 0x180F),
           (0x2065, 0x2065), (0x2800, 0x2800), (0x3164, 0x3164), (0xFE00, 0xFE0F),
           (0xFFA0, 0xFFA0), (0xFFF0, 0xFFF8), (0xE0000, 0xE0FFF))


def odd_local_part(email: str) -> bool:
    """True when the part before the @ is another spelling of an address: it
    changes under Unicode NFKC (a full-width letter, a Kelvin sign), or holds an
    invisible character, a space or a character only a quoted address can have. Ask it of the address as received: lower-casing alone
    turns some of these into a plain letter. Such an address is refused, never
    read as the plain one, which may be another person's."""
    local = (email or "").strip().rpartition("@")[0]
    return (unicodedata.normalize("NFKC", local) != local
            or any(c in _NOT_PLAIN or c.isspace() or unicodedata.category(c) in ("Cf", "Cc")
                   or any(lo <= ord(c) <= hi for lo, hi in _UNSEEN) for c in local))


def new_login_refusal(password: str, email: str = "") -> str | None:
    """Why a new password is refused, or None. Never says more than needed."""
    pw = password or ""
    if len(pw) < LOGIN_MIN_CHARS:
        return f"Use a password of at least {LOGIN_MIN_CHARS} characters."
    if len(pw) > LOGIN_MAX_CHARS:
        return f"Use a password of at most {LOGIN_MAX_CHARS} characters."
    low = pw.lower()
    if low in COMMON_PASSWORDS or len(set(low)) < 4:
        return "That password is too common. Pick another."
    local = (email or "").lower().split("@", 1)[0]
    if local and len(local) >= 4 and local in low:
        return "Do not use your email address in the password."
    return None


PWNED_RANGE_URL = "https://api.pwnedpasswords.com/range/"


def pwned_count(password: str, transport=None, timeout: float = 4.0) -> int | None:
    """How often the password appears in the Have I Been Pwned corpus, by the
    k-anonymity range API: only the first 5 hex characters of its SHA-1 leave
    the server, with padding on. None when the check could not run (fail open)."""
    import httpx
    # The range API is defined over SHA-1 prefixes; this digest only picks a bucket
    # and is not how any password is stored (hash_password does that).
    digest = hashlib.sha1(password.encode(), usedforsecurity=False).hexdigest().upper()
    head, tail = digest[:5], digest[5:]
    try:
        with httpx.Client(transport=transport, timeout=timeout) as http:
            r = http.get(PWNED_RANGE_URL + head, headers={"Add-Padding": "true",
                                                         "User-Agent": "hotato-cloud"})
        if r.status_code != 200:
            return None
        for line in r.text.splitlines():
            suffix, _, n = line.strip().partition(":")
            if suffix.upper() == tail:
                return int(n or 0)
        return 0
    except (httpx.HTTPError, ValueError):
        return None


# -------------------------------------------------------------- TOTP (RFC 6238)

TOTP_STEP = 30
TOTP_DIGITS = 6
TOTP_WINDOW = 1          # one step either side, for clock drift
RECOVERY_CODES = 10


def totp_new_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode().rstrip("=")


def _b32(secret: str) -> bytes:
    s = secret.strip().replace(" ", "").upper()
    return base64.b32decode(s + "=" * (-len(s) % 8))


def totp_at(secret: str, step: int) -> str:
    mac = hmac.new(_b32(secret), step.to_bytes(8, "big"), hashlib.sha1).digest()
    off = mac[-1] & 0x0F
    code = (int.from_bytes(mac[off:off + 4], "big") & 0x7FFFFFFF) % (10 ** TOTP_DIGITS)
    return str(code).zfill(TOTP_DIGITS)


def totp_match(secret: str, code: str, now: float, after_step: int = 0) -> int | None:
    """The time step ``code`` matches within the window, or None. A step at or
    before ``after_step`` (the last one used) never matches: no replay."""
    code = "".join(ch for ch in (code or "") if ch.isdigit())
    if len(code) != TOTP_DIGITS:
        return None
    cur = int(now // TOTP_STEP)
    for step in range(cur - TOTP_WINDOW, cur + TOTP_WINDOW + 1):
        if step > after_step and hmac.compare_digest(totp_at(secret, step), code):
            return step
    return None


def totp_uri(secret: str, account: str, issuer: str = "hotato") -> str:
    from urllib.parse import quote
    return (f"otpauth://totp/{quote(issuer)}:{quote(account)}?secret={secret}"
            f"&issuer={quote(issuer)}&algorithm=SHA1&digits={TOTP_DIGITS}&period={TOTP_STEP}")


def recovery_codes(n: int = RECOVERY_CODES) -> list:
    out = []
    for _ in range(n):
        raw = secrets.token_hex(5)
        out.append(f"{raw[:5]}-{raw[5:]}")
    return out


def recovery_hash(code: str) -> str:
    return sha256_hex("".join(ch for ch in (code or "").lower() if ch.isalnum()))


# ------------------------------------------------------------ webhook signing

from ..notify import SIGNATURE_HEADER  # noqa: E402,F401  (one name for sender and docs)


def sign_webhook(body: bytes, secrets_: list, now: float) -> str:
    """``t=<unix seconds>,v1=<hex>[,v1=<hex>]``: HMAC-SHA256 of
    ``"<t>." + body`` under each secret (two while a rotated secret overlaps)."""
    from ..notify import signature_header
    return signature_header(body, secrets_, now)


def verify_webhook(body: bytes, header: str, secret: str, now: float,
                   tolerance: int = 300) -> bool:
    """The receiver's check (documented in docs/CLOUD.md)."""
    parts = [p.split("=", 1) for p in (header or "").split(",") if "=" in p]
    t = next((v for k, v in parts if k.strip() == "t"), "")
    if not t.isdigit() or abs(now - int(t)) > tolerance:
        return False
    want = hmac.new(secret.encode(), t.encode() + b"." + body, hashlib.sha256).hexdigest()
    return any(k.strip() == "v1" and hmac.compare_digest(v.strip(), want) for k, v in parts)


def retell_signature_ok(body: bytes, header: str, api_key: str, now: float,
                        tolerance_ms: int = 300_000) -> bool:
    """Retell's ``X-Retell-Signature: v=<unix ms>,d=<hex>``: HMAC-SHA256 under
    the API key of the raw body followed by the timestamp, within 5 minutes."""
    import re as _re
    mt = _re.fullmatch(r"v=(\d{1,16}),d=([0-9a-fA-F]{64})", (header or "").strip())
    if not mt or not api_key:
        return False
    ts = int(mt.group(1))
    if abs(now * 1000 - ts) > tolerance_ms:
        return False
    want = hmac.new(api_key.encode(), body + mt.group(1).encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(want, mt.group(2).lower())


def client_address(settings, header, peer: str) -> str:
    """The client address a request counts as. ``header(name)`` reads a request
    header (lowercase name, "" when absent); ``peer`` is the socket's address.

    1. The edge proxy's shared secret (HOTATO_CLOUD_PROXY_SECRET) in
       X-Hotato-Proxy-Secret, compared in constant time: X-Hotato-Client-IP (the
       proxy's own copy of the visitor's address; Cloudflare may overwrite
       CF-Connecting-IP on a Worker's fetch), else CF-Connecting-IP, whichever
       first is an IP address. Neither is trusted without the secret.
    2. HOTATO_CLOUD_TRUST_PROXY: the last X-Forwarded-For entry.
    3. The socket's peer address."""
    want = settings.proxy_secret
    if want:
        sent = header("x-hotato-proxy-secret") or ""
        if hmac.compare_digest(sent.encode("utf-8", "replace"), want.encode()):
            for name in ("x-hotato-client-ip", "cf-connecting-ip"):
                try:
                    return str(ipaddress.ip_address((header(name) or "").strip()))[:45]
                except ValueError:
                    continue
    if settings.trust_proxy:
        fwd = header("x-forwarded-for") or ""
        if fwd:
            return fwd.split(",")[-1].strip()[:45]
    return (peer or "unknown")[:45]
