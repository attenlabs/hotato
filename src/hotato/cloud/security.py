"""Password hashing, at-rest encryption, API tokens, CSRF, login throttling."""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from cryptography.fernet import Fernet, InvalidToken

_hasher = PasswordHasher()
# A real hash to verify against when the account does not exist, so a login for
# an unknown email costs the same as one for a known email.
_DUMMY_HASH = _hasher.hash("hotato-dummy-password")

MIN_PASSWORD_LEN = 10
TOKEN_PREFIX = "hto_"


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(stored: str | None, password: str) -> bool:
    try:
        return _hasher.verify(stored or _DUMMY_HASH, password) and stored is not None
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
        return bool(binding) and hmac.compare_digest(self.csrf_token(binding), supplied or "")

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


def checkout_ref_sig(secret: str, org_id: str) -> str:
    """The signature half of a checkout reference: the first 32 hex characters of
    HMAC-SHA256(app secret, "checkout-ref:" + org id)."""
    return hmac.new(secret.encode(), f"checkout-ref:{org_id}".encode(),
                    hashlib.sha256).hexdigest()[:CHECKOUT_REF_SIG_LEN]


def checkout_ref(secret: str, org_id: str) -> str:
    """``<org id>_<sig>``: the client_reference_id the Upgrade link carries. A buyer
    can edit it in the Payment Link URL, so the billing webhook passes it back and
    the operator API only acts on a reference this app signed for that org.
    Stripe's alphabet ([A-Za-z0-9_-], up to 200 characters) holds it."""
    return f"{org_id}_{checkout_ref_sig(secret, org_id)}"


def checkout_ref_ok(secret: str, org_id: str, ref) -> bool:
    """True when ``ref`` is the signed checkout reference of ``org_id``: the part
    before the final "_" is the org id and the last 32 characters its signature."""
    if not isinstance(ref, str) or not ref.isascii() or not org_id:
        return False
    head, sep, sig = ref.rpartition("_")
    if not sep or len(sig) != CHECKOUT_REF_SIG_LEN:
        return False
    return (hmac.compare_digest(head.encode(), org_id.encode())
            & hmac.compare_digest(sig, checkout_ref_sig(secret, org_id)))


def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def new_secret_token(prefix: str = "") -> str:
    return prefix + secrets.token_urlsafe(32)


def new_id() -> str:
    return secrets.token_hex(12)
