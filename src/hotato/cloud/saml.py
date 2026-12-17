"""Single sign-on over SAML 2.0, set up by a workspace owner, beside oidc.py.

The XML work (reading a response, checking its signatures, audience,
recipient, destination and time window) is done by python3-saml (MIT, with
xmlsec) from the ``saml`` extra: ``pip install 'hotato[saml]'``. This module
holds no signature code. It adds what the library leaves to the application:

* a size, depth and entity limit on every XML document before it is parsed;
* the assertion must be signed (a signed response alone is refused), with
  strong algorithms only, and a clock skew of one minute;
* ``InResponseTo`` is bound to the browser that started the sign-in (a sealed
  cookie names a stored request), and a response nobody asked for is refused
  unless the owner turned on sign-in started at the provider;
* each assertion is accepted once, remembered in the database so a restart or
  a second server does not forget it;
* ``RelayState`` only ever leads to one of our own pages;
* a replaced certificate stops at once, unless the owner keeps it for a number
  of days for a planned change;
* a SAML session lasts a day at most (less when the provider's
  ``SessionNotOnOrAfter`` or the workspace's policy is shorter), and ends when
  SAML is turned off or removed or its certificate is replaced at once.

Who may join, which email domains count, required sign-on, roles, removed
members and people deactivated over SCIM are decided by ``oidc.sign_in`` and
``oidc.enforced_org`` (asked by ``deps.start_session`` and ``deps.session_row``):
one set of rules for both protocols. A workspace has one active method: SAML cannot be
turned on while OpenID Connect is on, and the other way round (``_one_method``
refuses it on every write of either table through the models).

Sign-in starts over the HTTP-Redirect binding and the response comes back over
HTTP-POST to ``/sso/saml/<workspace>/acs``. That post comes from another site,
so the cookie that binds it to the browser is ``SameSite=None`` on https
(browsers refuse that over plain http).
"""

from __future__ import annotations

import base64
import binascii
import datetime as dt
import hashlib
import ipaddress
import logging
import re
import secrets
import time
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import Response
from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    String,
    Text,
    func,
    select,
)
from sqlalchemy import event as orm_event
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.orm import Session as DbSession

from . import audit, oidc
from . import db as m
from .deps import (
    ADDRESS_LIMIT,
    client_ip,
    csrf_guard,
    get_cookie,
    get_db,
    hold_org,
    is_https,
    note_attempt,
    redirect,
    redirect_to_idp,
    render,
    require_user,
    safe_next,
    start_session,
    throttled,
)
from .security import sha256_hex

log = logging.getLogger(__name__)
router = APIRouter()

COOKIE = "hotato_saml"
REQUEST_MINUTES = 10
MAX_PENDING = 20_000             # sign-ons in flight a workspace keeps; the oldest goes first
MAX_PENDING_ADDRESS = 1_000      # of those, how many one address can hold
SKEW_S = 60
METADATA_VALID_S = 5 * 365 * 86400   # our metadata copy stays valid for years
MAX_ASSERTION_S = 7 * 86400          # an assertion valid longer than this is refused
MAX_RESPONSE_B64 = 300_000       # the posted SAMLResponse, as sent
MAX_XML_BYTES = 200_000          # the same, decoded; also a metadata document
MAX_DEPTH = 40
MAX_ELEMENTS = 5000
MAX_CERTS = 5
MAX_OVERLAP_DAYS = 30            # a planned change; the default is 0, the old one stops at once
EMAIL_ATTRS = ("email", "mail", "emailaddress", "urn:oid:0.9.2342.19200300.100.1.3",
               "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/emailaddress",
               "http://schemas.xmlsoap.org/claims/emailaddress")
NAME_ATTRS = ("displayname", "name", "cn", "urn:oid:2.16.840.1.113730.3.1.241",
              "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/name")
STRONG_SIGNATURES = ("rsa-sha256", "rsa-sha384", "rsa-sha512", "ecdsa-sha256", "ecdsa-sha384",
                     "ecdsa-sha512")


class SamlError(ValueError):
    """A step of SAML sign-on failed; the message is safe to show."""
    status = 502


class SamlBusy(SamlError):
    """Too many sign-ons from one address."""
    status = 429

    def __init__(self):
        super().__init__("Too many sign-in attempts. Wait 15 minutes and try again.")


# ------------------------------------------------------------------ tables

class SamlConnection(m.Base):
    """A workspace's SAML sign-in. ``idp_certs`` is the provider's current
    signing certificate (PEM, one or more). After a change the old ones sit in
    ``idp_certs_old`` and are accepted until ``old_until``, when the owner kept
    them for a planned change. The settings behave
    as on ``SsoConnection`` (enabled, enforce, jit, default_role, test)."""
    __tablename__ = "saml_connections"
    org_id: Mapped[str] = mapped_column(
        ForeignKey("orgs.id", ondelete="CASCADE"), primary_key=True)
    idp_entity_id: Mapped[str] = mapped_column(String(500))
    idp_sso_url: Mapped[str] = mapped_column(String(500))
    idp_certs: Mapped[str] = mapped_column(Text, default="")
    idp_certs_old: Mapped[str] = mapped_column(Text, default="")
    old_until: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)
    allow_idp_initiated: Mapped[bool] = mapped_column(Boolean, default=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    enforce: Mapped[bool] = mapped_column(Boolean, default=False)
    jit: Mapped[bool] = mapped_column(Boolean, default=True)
    default_role: Mapped[str] = mapped_column(String(10), default="member")
    last_test_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)
    last_test_ok: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    last_test_detail: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime, default=m.utcnow)
    updated_by: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)


class SamlRequest(m.Base):
    """One sign-in in flight: the AuthnRequest id the provider must answer
    (``InResponseTo``), bound to the browser by the hash of a cookie token.
    Used once. ``test_by``: the owner running "Test sign-on"."""
    __tablename__ = "saml_requests"
    request_id: Mapped[str] = mapped_column(String(80), primary_key=True)
    org_id: Mapped[str] = mapped_column(ForeignKey("orgs.id", ondelete="CASCADE"), index=True)
    browser_hash: Mapped[str] = mapped_column(String(64), index=True)
    next_path: Mapped[str] = mapped_column(String(500), default="/")
    test_by: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    expires_at: Mapped[dt.datetime] = mapped_column(DateTime, index=True)
    # Hash of the address it was started from: one address can only push out its own.
    address_hash: Mapped[str] = mapped_column(String(64), default="", index=True)


class SamlAssertionSeen(m.Base):
    """An assertion already accepted, so a copy of it is refused. The key is a
    hash of workspace and assertion id; the row is kept until the assertion
    could no longer be valid."""
    __tablename__ = "saml_assertions_seen"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(ForeignKey("orgs.id", ondelete="CASCADE"))
    expires_at: Mapped[dt.datetime] = mapped_column(DateTime, index=True)


class BothMethodsOn(ValueError):
    """A write would leave SAML and OpenID Connect on in one workspace."""


def _one_method(_mapper, conn, target) -> None:
    """Runs with every insert and update of either settings row. The write comes
    first, then a lock on the workspace (Postgres; SQLite has one writer at a
    time), then the look at the other table: of two servers turning on one
    method each, the second sees the first and is refused."""
    if not target.enabled:
        return
    other = (m.SsoConnection if isinstance(target, SamlConnection) else SamlConnection).__table__
    conn.execute(select(m.Org.__table__.c.id).where(m.Org.__table__.c.id == target.org_id)
                 .with_for_update(key_share=True))
    if conn.execute(select(other.c.org_id).where(other.c.org_id == target.org_id,
                                                 other.c.enabled.is_(True))).first():
        raise BothMethodsOn("a workspace has one sign-on method: SAML or OpenID Connect")


for _model in (SamlConnection, m.SsoConnection):
    for _when in ("after_insert", "after_update"):
        orm_event.listen(_model, _when, _one_method)


# ----------------------------------------------------------------- the extra

def available() -> bool:
    try:
        import onelogin.saml2.auth  # noqa: F401
        import xmlsec  # noqa: F401
    except ImportError:
        return False
    return True


def missing_message() -> str:
    return "SAML sign-on needs the saml extra on this server: pip install 'hotato[saml]'."


def _need() -> None:
    if not available():
        raise HTTPException(404, missing_message())


def _lib():
    from onelogin.saml2.constants import OneLogin_Saml2_Constants as C
    C.ALLOWED_CLOCK_DRIFT = SKEW_S
    return C


# ------------------------------------------------------------- xml limits

_XML_PIECE = 4096


def check_xml(data: bytes, *, limit: int = MAX_XML_BYTES) -> None:
    """Refuse a document that is too big, too deep, declares a DTD or an entity,
    or is not plain UTF-8, before anything else reads it."""
    from lxml import etree
    if not data or len(data) > limit:
        raise SamlError("The XML is empty or too large.")
    if b"\x00" in data or data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        raise SamlError("The XML must be UTF-8.")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise SamlError("The XML must be UTF-8.") from None
    low = text.lower()
    if "<!doctype" in low or "<!entity" in low:
        raise SamlError("The XML must not declare a DTD or an entity.")
    depth = count = 0
    # fed in pieces, so a document over the limits is refused before the rest is parsed
    parser = etree.XMLPullParser(events=("start", "end"), resolve_entities=False,
                                 no_network=True, load_dtd=False, huge_tree=False)
    try:
        for at in range(0, len(data), _XML_PIECE):
            parser.feed(data[at:at + _XML_PIECE])
            for event, _el in parser.read_events():
                if event == "start":
                    depth += 1
                    count += 1
                    # the parser's own view: a declared encoding such as UTF-7 can hide a DTD from the text above
                    if count == 1 and _el.getroottree().docinfo.internalDTD is not None:
                        raise SamlError("The XML must not declare a DTD or an entity.")
                    if depth > MAX_DEPTH or count > MAX_ELEMENTS:
                        raise SamlError("The XML is nested too deeply or has too many elements.")
                else:
                    depth -= 1
        root = parser.close()
    except etree.XMLSyntaxError:
        raise SamlError("The XML is not well formed.") from None
    if (root.getroottree().docinfo.encoding or "utf-8").lower() not in ("utf-8", "us-ascii", "ascii"):
        raise SamlError("The XML must be UTF-8.")


def decode_response(b64: str) -> bytes:
    if not b64 or len(b64) > MAX_RESPONSE_B64:
        raise SamlError("The sign-on response is missing or too large.")
    try:
        raw = base64.b64decode(b64.encode("ascii"), validate=False)
    except (binascii.Error, UnicodeError):
        raise SamlError("The sign-on response is not valid.") from None
    check_xml(raw)
    return raw


# ------------------------------------------------------------ certificates

def _not_after(cert) -> dt.datetime:
    end = getattr(cert, "not_valid_after_utc", None)
    return end.replace(tzinfo=None) if end is not None else cert.not_valid_after


def normalize_certs(text: str, *, now: Optional[dt.datetime] = None) -> str:
    """The PEM certificates in ``text`` (a bare base64 body also works), each
    checked: readable, not expired, a key of a safe size. One PEM bundle back."""
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec, rsa
    text = (text or "").strip()
    if not text:
        raise SamlError("Enter the identity provider's certificate.")
    if len(text) > 40_000:
        raise SamlError("That certificate text is too long.")
    if "BEGIN CERTIFICATE" in text:
        end = "-----END CERTIFICATE-----"
        blocks = [part.split(end, 1)[0] for part in text.split("-----BEGIN CERTIFICATE-----")[1:] if end in part]
    else:
        blocks = [text]
    if not blocks or len(blocks) > MAX_CERTS:
        raise SamlError(f"Enter one to {MAX_CERTS} certificates.")
    now = now or m.utcnow()
    out: List[str] = []
    for body in blocks:
        b64 = re.sub(r"\s+", "", body)
        try:
            der = base64.b64decode(b64, validate=True)
            cert = x509.load_der_x509_certificate(der)
        except (ValueError, binascii.Error):
            raise SamlError("That is not a certificate. Paste it as PEM.") from None
        if _not_after(cert) <= now:
            raise SamlError("That certificate has expired.")
        key = cert.public_key()
        if isinstance(key, rsa.RSAPublicKey):
            if key.key_size < 2048:
                raise SamlError("The certificate's RSA key is shorter than 2048 bits.")
        elif isinstance(key, ec.EllipticCurvePublicKey):
            if key.curve.key_size < 256:
                raise SamlError("The certificate's key is too weak.")
        else:
            raise SamlError("The certificate must hold an RSA or EC key.")
        out.append(cert.public_bytes(serialization.Encoding.PEM).decode("ascii").strip())
    return "\n".join(out)


def split_pem(bundle: str) -> List[str]:
    return [b.strip() for b in re.findall(
        r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", bundle or "", re.S)]


def active_certs(conn: SamlConnection, now: Optional[dt.datetime] = None) -> List[str]:
    """The current certificates, plus the previous ones until the overlap ends."""
    now = now or m.utcnow()
    certs = split_pem(conn.idp_certs)
    if conn.idp_certs_old and conn.old_until and conn.old_until > now:
        certs += split_pem(conn.idp_certs_old)
    return certs


def replace_certs(conn: SamlConnection, new_bundle: str, overlap_days: int = 0,
                  now: Optional[dt.datetime] = None, again: bool = False) -> bool:
    """Put ``new_bundle`` in force. The certificates it replaces stop at once,
    or stay accepted for ``overlap_days``. ``again``: the owner entered a
    certificate, so the one in force with 0 days ends the old one's overlap.
    False when nothing changed."""
    now = now or m.utcnow()
    if split_pem(new_bundle) == split_pem(conn.idp_certs):
        if again and not overlap_days and len(active_certs(conn, now)) > len(split_pem(
                conn.idp_certs)):      # entered again without days: the old one ends now
            conn.idp_certs_old, conn.old_until = "", None
            return True
        return False
    overlap_days = max(0, min(int(overlap_days), MAX_OVERLAP_DAYS))
    if overlap_days and conn.idp_certs:
        keep = [c for c in split_pem(conn.idp_certs) if c not in split_pem(new_bundle)]
        conn.idp_certs_old = "\n".join(keep)
        conn.old_until = now + dt.timedelta(days=overlap_days) if keep else None
    else:
        conn.idp_certs_old, conn.old_until = "", None
    conn.idp_certs = new_bundle
    return True


# ---------------------------------------------------------------- metadata

def parse_idp_metadata(xml: str) -> Dict[str, Any]:
    """The provider's entity id, HTTP-Redirect sign-on address and signing
    certificates from pasted or uploaded metadata. Nothing is fetched."""
    _need()
    data = (xml or "").strip().encode("utf-8")
    check_xml(data)
    from onelogin.saml2.idp_metadata_parser import OneLogin_Saml2_IdPMetadataParser as P
    try:
        got = P.parse(data.decode("utf-8")).get("idp") or {}
    except Exception:
        raise SamlError("That metadata could not be read.") from None
    entity = got.get("entityId")
    url = (got.get("singleSignOnService") or {}).get("url")
    certs = (got.get("x509certMulti") or {}).get("signing") or (
        [got["x509cert"]] if got.get("x509cert") else [])
    if not entity:
        raise SamlError("The metadata names no provider (entity id).")
    if not url:
        raise SamlError("The metadata has no HTTP-Redirect sign-on address.")
    if not certs:
        raise SamlError("The metadata has no signing certificate.")
    pem = "\n".join("-----BEGIN CERTIFICATE-----\n"
                    + "\n".join(re.sub(r"\s+", "", c)[i:i + 64]
                                for i in range(0, len(re.sub(r"\s+", "", c)), 64))
                    + "\n-----END CERTIFICATE-----" for c in certs[:MAX_CERTS])
    return {"entity_id": entity, "sso_url": url, "certs": pem}


def check_sso_url(url: str, *, private_ok: bool) -> str:
    url = (url or "").strip()
    try:
        p = urlsplit(url)
    except ValueError:
        raise SamlError("The sign-on address is malformed.") from None
    if p.scheme not in ("https", "http") or not p.hostname or len(url) > 500:
        raise SamlError("The sign-on address must be a URL such as https://login.example.com/sso.")
    if p.username or p.password or p.fragment:
        raise SamlError("The sign-on address must not carry credentials or a fragment.")
    if p.scheme != "https" and not private_ok:
        raise SamlError("The sign-on address must use https.")
    return url


# ------------------------------------------------------------ our own side

def base_url(request: Request) -> str:
    return request.app.state.settings.public_url or str(request.base_url).rstrip("/")


def sp_info(request: Request, org_id: str) -> Dict[str, str]:
    base = base_url(request)
    return {"entity_id": f"{base}/sso/saml/{org_id}/metadata",
            "acs_url": f"{base}/sso/saml/{org_id}/acs",
            "metadata_url": f"{base}/sso/saml/{org_id}/metadata",
            "start_url": f"/sso/saml/{org_id}/start"}


def lib_settings(request: Request, conn: SamlConnection) -> Dict[str, Any]:
    C = _lib()
    sp = sp_info(request, conn.org_id)
    return {
        "strict": True, "debug": False,
        "sp": {"entityId": sp["entity_id"],
               "assertionConsumerService": {"url": sp["acs_url"],
                                            "binding": C.BINDING_HTTP_POST},
               "NameIDFormat": C.NAMEID_UNSPECIFIED},
        "idp": {"entityId": conn.idp_entity_id,
                "singleSignOnService": {"url": conn.idp_sso_url,
                                        "binding": C.BINDING_HTTP_REDIRECT},
                "x509certMulti": {"signing": active_certs(conn)}},
        "security": {
            "wantAssertionsSigned": True, "wantMessagesSigned": False,
            "wantNameId": True, "wantXMLValidation": True,
            "rejectDeprecatedAlgorithm": True, "authnRequestsSigned": False,
            "logoutRequestSigned": False, "logoutResponseSigned": False,
            "signMetadata": False, "requestedAuthnContext": False,
            "allowRepeatAttributeName": False,
            "allowSingleLabelDomains": bool(request.app.state.settings.private_targets),
        },
    }


def _request_data(request: Request, conn: SamlConnection, post: Dict[str, str]) -> Dict[str, Any]:
    """The request as the library wants it, rebuilt from our own public address
    so the destination and recipient it checks are the ones we published."""
    u = urlsplit(base_url(request))
    return {"https": "on" if u.scheme == "https" else "off", "http_host": u.netloc,
            "script_name": f"/sso/saml/{conn.org_id}/acs", "get_data": {}, "post_data": post}


def our_metadata(request: Request, conn: SamlConnection) -> str:
    from onelogin.saml2.settings import OneLogin_Saml2_Settings
    cfg = lib_settings(request, conn)
    # the library's default lapses in two days; a copy given to a provider should not
    cfg["security"]["metadataValidUntil"] = int(time.time()) + METADATA_VALID_S
    meta = OneLogin_Saml2_Settings(cfg, sp_validation_only=True).get_sp_metadata()
    return meta.decode("utf-8") if isinstance(meta, bytes) else meta


# -------------------------------------------------------------------- flow

def _cookie_path(org_id: str) -> str:
    return f"/sso/saml/{org_id}"


def begin(request: Request, db: DbSession, conn: SamlConnection, *, next_path: str = "/",
          test_by: Optional[str] = None):
    """Store the request id against this browser and send the browser to the
    provider."""
    _need()
    from onelogin.saml2.auth import OneLogin_Saml2_Auth
    try:
        auth = OneLogin_Saml2_Auth(_request_data(request, conn, {}),
                                   old_settings=lib_settings(request, conn))
        url = auth.login(return_to="/", set_nameid_policy=True)
        rid = auth.get_last_request_id()
    except Exception as exc:
        log.warning("saml begin failed: %s", type(exc).__name__)
        raise SamlError("The SAML settings could not be used. Check the provider's "
                        "entity id, sign-on address and certificate.") from None
    token = secrets.token_urlsafe(32)
    db.query(SamlRequest).filter(SamlRequest.expires_at < m.utcnow()).delete()
    address = _start_address(request)
    _make_room(db, conn.org_id, address)
    db.add(SamlRequest(request_id=rid, org_id=conn.org_id, browser_hash=sha256_hex(token),
                       next_path=safe_next(next_path)[:500], test_by=test_by,
                       address_hash=address,
                       expires_at=m.utcnow() + dt.timedelta(minutes=REQUEST_MINUTES)))
    db.commit()
    resp = redirect_to_idp(url)
    https = is_https(request)
    resp.set_cookie(COOKIE, request.app.state.vault.encrypt(token),
                    max_age=REQUEST_MINUTES * 60, httponly=True, secure=https,
                    samesite="none" if https else "lax", path=_cookie_path(conn.org_id))
    return resp


def _address_key(request: Request) -> str:
    """Counted apart from /login, so failed SAML sign-ons never lock out the
    password an owner keeps for when SAML is broken."""
    return f"saml-ip:{client_ip(request)}"


def _start_address(request: Request) -> str:
    """The address a sign-on is started from, hashed. An IPv6 network (/64)
    counts as one: a single machine can use any address in it."""
    ip = client_ip(request)
    try:
        addr = ipaddress.ip_address(ip)
        if addr.version == 6:
            ip = (str(addr.ipv4_mapped) if addr.ipv4_mapped
                  else str(ipaddress.ip_network((int(addr) >> 64 << 64, 64))))
    except ValueError:
        pass
    return sha256_hex(ip)


def _make_room(db: DbSession, org_id: str, address: str) -> None:
    """Keep the sign-ons in flight bounded without refusing anybody: anyone may
    start one, so a limit that refused would let one person lock an office out.
    One address fills only its own share, so a flood from it pushes out its own
    sign-ons and nobody else's."""
    here = SamlRequest.org_id == org_id
    for where, most in (((here, SamlRequest.address_hash == address), MAX_PENDING_ADDRESS),
                        ((here,), MAX_PENDING)):
        n = db.scalar(select(func.count()).select_from(SamlRequest).where(*where)) or 0
        if n >= most:
            oldest = list(db.scalars(select(SamlRequest.request_id).where(*where).order_by(
                SamlRequest.expires_at).limit(n - most + 1)))
            db.query(SamlRequest).filter(SamlRequest.request_id.in_(oldest)).delete(
                synchronize_session=False)


def _bound_request(request: Request, db: DbSession, org_id: str) -> Optional[SamlRequest]:
    """The pending request of this browser, if the cookie names one."""
    token = get_cookie(request, COOKIE)
    if not token:
        return None
    row = db.scalar(select(SamlRequest).where(SamlRequest.browser_hash == sha256_hex(token),
                                              SamlRequest.org_id == org_id))
    if row is None or row.expires_at <= m.utcnow():
        return None
    return row


def _attr(attrs: Dict[str, List[str]], names) -> Optional[str]:
    low = {k.lower(): v for k, v in attrs.items()}
    for n in names:
        vals = [v for v in low.get(n, []) if isinstance(v, str) and v.strip()]
        if vals:
            if len({v.strip().lower() for v in vals}) != 1:
                raise SamlError("The provider sent more than one value for the email address.")
            return vals[0].strip()
    return None


def read_response(request: Request, conn: SamlConnection, row: Optional[Any],
                  b64: str) -> Tuple[Dict[str, Any], str, Optional[int], Optional[dt.datetime]]:
    """Check one posted response: (claims, assertion id, assertion end time, the
    time the provider ends the session, if it says). Raises SamlError for every
    refusal."""
    _need()
    decode_response(b64)
    from onelogin.saml2.auth import OneLogin_Saml2_Auth
    try:
        auth = OneLogin_Saml2_Auth(_request_data(request, conn, {"SAMLResponse": b64}),
                                   old_settings=lib_settings(request, conn))
        auth.process_response(request_id=row.request_id if row else None)
    except Exception as exc:
        log.info("saml response refused: %s", type(exc).__name__)
        raise SamlError("The sign-on response could not be checked.") from None
    if auth.get_errors() or not auth.is_authenticated():
        reason = (auth.get_last_error_reason() or ", ".join(auth.get_errors()))[:200]
        raise SamlError(f"The sign-on response was refused: {reason}")
    irt = auth.get_last_response_in_response_to()
    if irt:
        if row is None or irt != row.request_id:
            raise SamlError("This sign-on was not started in this browser or has expired. "
                            "Start again.")
    elif not conn.allow_idp_initiated:
        raise SamlError("Sign-on started at the identity provider is turned off for this "
                        "workspace. Start from hotato.")
    _need_named(auth, sp_info(request, conn.org_id), irt)
    aid = auth.get_last_assertion_id()
    if not aid or len(aid) > 300:
        raise SamlError("The assertion has no id.")
    nameid = (auth.get_nameid() or "").strip()
    if not nameid or len(nameid) > 255:
        raise SamlError("The provider sent no name id.")
    attrs = auth.get_attributes() or {}
    email = _attr(attrs, EMAIL_ATTRS)
    if email is None and "@" in nameid:
        email = nameid
    claims: Dict[str, Any] = {"sub": nameid, "iss": conn.idp_entity_id}
    if email:
        claims["email"] = email
    name = _attr(attrs, NAME_ATTRS)
    if name:
        claims["name"] = name[:200]
    ends = auth.get_session_expiration()   # SessionNotOnOrAfter, already checked to be ahead
    try:
        session_end = (dt.datetime.fromtimestamp(ends, dt.timezone.utc).replace(tzinfo=None)
                       if ends else None)
    except (ValueError, OverflowError, OSError):
        raise SamlError("The provider's session end time could not be read.") from None
    return claims, aid, _assertion_end(auth), session_end


_SAML = "{urn:oasis:names:tc:SAML:2.0:assertion}"


def _accepted_xml(auth):
    """The response the library has just accepted (it holds exactly one, signed,
    assertion)."""
    from lxml import etree
    return etree.fromstring(auth.get_last_response_xml(False).encode("utf-8"),
                            etree.XMLParser(resolve_entities=False, no_network=True,
                                            huge_tree=False))


def _need_named(auth, sp: Dict[str, str], irt: Optional[str]) -> None:
    """The signed assertion itself has to say that it is for this workspace
    (Audience), for this response address (Recipient) and for this sign-on
    (InResponseTo). The library compares these only when they are there, and
    the InResponseTo on the response around the assertion may be unsigned."""
    try:
        found = list(_accepted_xml(auth).iter(_SAML + "Assertion"))
    except Exception:  # noqa: BLE001 - unreadable is a refusal
        found = []
    if len(found) != 1:
        raise SamlError("The assertion could not be read.")
    limits = [[(a.text or "").strip() for a in r.iterfind(_SAML + "Audience")]
              for r in found[0].iterfind(f"{_SAML}Conditions/{_SAML}AudienceRestriction")]
    if not limits or any(sp["entity_id"] not in names for names in limits):
        raise SamlError("The assertion does not name this workspace as its audience.")
    to_us = [d for c in found[0].iterfind(f"{_SAML}Subject/{_SAML}SubjectConfirmation")
             if c.get("Method") == "urn:oasis:names:tc:SAML:2.0:cm:bearer"
             for d in c.iterfind(_SAML + "SubjectConfirmationData")
             if (d.get("Recipient") or "").strip() == sp["acs_url"] and _in_time(d)]
    if not to_us:
        raise SamlError("The assertion does not name this workspace's response address.")
    if any((d.get("InResponseTo") or None) != (irt or None) for d in to_us):
        raise SamlError("The assertion does not belong to this sign-on. Start again.")


def _in_time(data) -> bool:
    """A confirmation inside its own times, with the library's allowance for clocks."""
    from onelogin.saml2.constants import OneLogin_Saml2_Constants as C
    from onelogin.saml2.utils import OneLogin_Saml2_Utils as U
    now, drift = time.time(), C.ALLOWED_CLOCK_DRIFT
    try:
        end, start = (U.parse_SAML_to_time(data.get(k)) if data.get(k) else None
                      for k in ("NotOnOrAfter", "NotBefore"))
    except Exception:  # noqa: BLE001 - an unreadable time is not a time
        return False
    # A missing end is refused by remember_assertion, with its own message.
    return (end is None or end + drift > now) and (start is None or start <= now + drift)


def _assertion_end(auth) -> Optional[int]:
    """The latest time the accepted assertion could still be used: the later of
    the confirmation end and the conditions end (either may be missing)."""
    ends = [auth.get_last_assertion_not_on_or_after()]
    try:
        root = _accepted_xml(auth)
        from onelogin.saml2.utils import OneLogin_Saml2_Utils as U
        for el in root.iter("{urn:oasis:names:tc:SAML:2.0:assertion}Conditions",
                            "{urn:oasis:names:tc:SAML:2.0:assertion}SubjectConfirmationData"):
            if el.get("NotOnOrAfter"):
                ends.append(U.parse_SAML_to_time(el.get("NotOnOrAfter")))
    except Exception:  # noqa: BLE001 - an unreadable time is a refusal, below
        raise SamlError("The assertion's end time could not be read.") from None
    ends = [e for e in ends if e]
    return max(ends) if ends else None


def remember_assertion(db: DbSession, org_id: str, assertion_id: str,
                       not_after: Optional[int]) -> None:
    """Record the assertion; SamlError when it was accepted before."""
    now = m.utcnow()
    if not not_after:
        raise SamlError("The assertion has no end time.")
    if not_after > time.time() + MAX_ASSERTION_S:
        raise SamlError("The assertion is valid for too long.")
    end = max(dt.datetime.utcfromtimestamp(not_after), now) + dt.timedelta(seconds=2 * SKEW_S + 60)
    db.query(SamlAssertionSeen).filter(SamlAssertionSeen.expires_at < now).delete()
    key = hashlib.sha256(f"{org_id}|{assertion_id}".encode()).hexdigest()
    db.add(SamlAssertionSeen(key=key, org_id=org_id, expires_at=end))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise SamlError("This sign-on response was already used. Start again.") from None


def as_oidc_conn(conn: SamlConnection, db: Optional[DbSession] = None) -> SimpleNamespace:
    """What ``oidc.sign_in`` reads from a connection, from a SAML one."""
    c = SamlConnection
    was = (conn.idp_entity_id, conn.idp_certs, conn.idp_certs_old, conn.jit,
           conn.default_role, True)

    def unchanged() -> bool:
        now = db.execute(select(c.idp_entity_id, c.idp_certs, c.idp_certs_old, c.jit,
                                c.default_role, c.enabled).where(
            c.org_id == conn.org_id)).first()
        return now is not None and tuple(now) == was
    return SimpleNamespace(org_id=conn.org_id, enabled=conn.enabled, issuer=conn.idp_entity_id,
                           jit=conn.jit, default_role=conn.default_role, unchanged=unchanged)


def sign_in(request: Request, db: DbSession, conn: SamlConnection,
            claims: Dict[str, Any]) -> m.User:
    return oidc.sign_in(request, db, as_oidc_conn(conn, db), claims)


def lookup(db: DbSession, email: str) -> Optional[SamlConnection]:
    """The enabled SAML connection of the workspace whose verified domain the
    email is on."""
    org_id = oidc.domain_org(db, email)
    conn = db.get(SamlConnection, org_id) if org_id is not None else None
    return conn if conn is not None and conn.enabled else None


def other_method_on(db: DbSession, org_id: str) -> bool:
    """True while OpenID Connect is the workspace's active method."""
    oc = db.get(m.SsoConnection, org_id)
    return oc is not None and bool(oc.enabled)


def active_here(db: DbSession, org_id: str) -> bool:
    conn = db.get(SamlConnection, org_id)
    return conn is not None and bool(conn.enabled)


def end_sessions(db: DbSession, org_id: str) -> int:
    """End every session this workspace's SAML opened (with the caller's commit)."""
    hold_org(db, org_id)      # a sign-in under way commits first, and goes too
    return db.query(m.Session).filter(
        m.Session.method == "saml", m.Session.sso_org_id == org_id).delete(
        synchronize_session=False)


# ------------------------------------------------------------ public routes

def _audit(request: Request, db: DbSession, org_id: str, action: str, user=None, **target):
    audit.record(db, [org_id], action, actor_kind="user" if user else "anonymous",
                 actor_id=user.id if user else None,
                 actor_label=user.email if user else str(target.get("email", "")),
                 target=target, ip=client_ip(request),
                 user_agent=request.headers.get("user-agent", ""))


@router.get("/sso/saml/{org_id}/metadata")
def our_metadata_route(org_id: str, request: Request, db: DbSession = Depends(get_db)):
    _need()
    conn = db.get(SamlConnection, org_id)
    if conn is None:
        raise HTTPException(404, "not found")
    return Response(our_metadata(request, conn), media_type="application/samlmetadata+xml",
                    headers={"Cache-Control": "no-store"})


@router.get("/sso/saml/{org_id}/start")
def saml_start(org_id: str, request: Request, next: str = "", db: DbSession = Depends(get_db)):
    """A stable sign-in link per workspace (for an identity provider tile or a bookmark)."""
    _need()
    conn = db.get(SamlConnection, org_id)
    if conn is None or not conn.enabled:
        raise HTTPException(404, "SAML sign-on is not set up for this workspace")
    try:
        return begin(request, db, conn, next_path=next)
    except SamlError as exc:
        return oidc._fail(request, str(exc), exc.status)


@router.post("/sso/saml/{org_id}/acs")
def saml_acs(org_id: str, request: Request, SAMLResponse: str = Form(""),
             RelayState: str = Form(""), db: DbSession = Depends(get_db)):
    """The provider's answer. It comes from another site, so there is no form
    token here: the signature, the cookie-bound request id and the one-time
    assertion take its place."""
    _need()
    conn = db.get(SamlConnection, org_id)
    if conn is None:
        raise HTTPException(404, "SAML sign-on is not set up for this workspace")
    found = _bound_request(request, db, org_id)
    row = SimpleNamespace(request_id=found.request_id, next_path=found.next_path,
                          test_by=found.test_by) if found is not None else None
    test_by = row.test_by if row is not None else None
    # Past the limit a failure is no longer written down. A good response still
    # signs its person in, so nobody can lock out the others at their address.
    busy = row is None and throttled(db, _address_key(request), *ADDRESS_LIMIT)
    try:
        if row is not None:   # a request is used once, whatever the outcome
            db.query(SamlRequest).filter(SamlRequest.request_id == row.request_id).delete()
            db.commit()
        if test_by is None and not conn.enabled:
            raise SamlError("SAML sign-on is turned off for this workspace.")
        claims, aid, until, session_end = read_response(request, conn, row, SAMLResponse)
        remember_assertion(db, org_id, aid, until)
    except SamlError as exc:
        db.rollback()
        if busy:
            return oidc._fail(request, str(SamlBusy()), SamlBusy.status)
        if row is None:
            note_attempt(db, _address_key(request))
        if test_by is not None:
            return _test_done(request, db, conn, False, str(exc))
        _audit(request, db, org_id, "auth.sign_in_failed", method="saml", reason=str(exc)[:200])
        return _clear(oidc._fail(request, str(exc)), org_id)
    if test_by is not None:
        try:
            email = oidc.claimed_email(claims, conn.idp_entity_id)
            dom = oidc.email_domain(email)
            note = "" if dom in oidc.verified_domains(db, org_id) else (
                f" Note: {dom} is not a verified domain yet, so this person could not sign in.")
            return _test_done(request, db, conn, True, f"The provider signed in {email}." + note)
        except oidc.SsoError as exc:
            return _test_done(request, db, conn, False, str(exc))
    try:
        user = sign_in(request, db, conn, claims)
    except oidc.SsoError as exc:
        db.rollback()
        if busy:
            return oidc._fail(request, str(SamlBusy()), SamlBusy.status)
        if row is None:
            note_attempt(db, _address_key(request))
        _audit(request, db, org_id, "auth.sign_in_failed", method="saml",
               email=str(claims.get("email", ""))[:320], reason=str(exc)[:200])
        return _clear(oidc._fail(request, str(exc), 403), org_id)
    target = row.next_path if row is not None else safe_next(RelayState)
    resp = redirect(safe_next(target or "/"))
    start_session(request, db, user, resp, method="saml", sso_org_id=org_id, until=session_end)
    _audit(request, db, org_id, "auth.sign_in", user=user, method="saml",
           issuer=conn.idp_entity_id[:200])
    return _clear(resp, org_id)


def _clear(resp, org_id: str):
    resp.delete_cookie(COOKIE, path=_cookie_path(org_id))
    return resp


def _test_done(request: Request, db: DbSession, conn: SamlConnection, ok: bool, detail: str):
    conn.last_test_at, conn.last_test_ok, conn.last_test_detail = m.utcnow(), ok, detail[:300]
    db.commit()
    return _clear(redirect(f"/orgs/{conn.org_id}/security/saml?notice="
                           + ("test-ok" if ok else "test-failed")), conn.org_id)


# ------------------------------------------------------------- owner pages

OIDC_IS_ON = ("OpenID Connect sign-on is on. Turn it off first: a workspace has one sign-on "
              "method.")
NOTICES = {
    "saved": "SAML settings saved. Run Test sign-on next.",
    "cert": "Certificate replaced. The old one has stopped working, and everyone who signed "
            "in with SAML is signed out.",
    "cert-kept": "Certificate replaced. The old one stays valid until the date shown.",
    "cert-added": "Certificate added.",
    "enabled": "SAML sign-on is on.",
    "disabled": "SAML sign-on is off, and everyone who signed in with it is signed out.",
    "enforced": "SAML sign-on is required for the verified domains.",
    "optional": "SAML sign-on is optional again.",
    "removed": "SAML settings removed, and everyone who signed in with SAML is signed out.",
    "test-ok": "Test sign-on passed.", "test-failed": "Test sign-on failed.",
}


def _owner(org_id: str, user: m.User, db: DbSession) -> m.Org:
    from .enterprise import owner_org
    return owner_org(org_id, user, db)


def _owner_change(request: Request, db: DbSession, org_id: str, user: m.User) -> m.Org:
    from .enterprise import owner_change
    return owner_change(request, db, org_id, user)


def _page(request: Request, db: DbSession, org: m.Org, user: m.User, status: int = 200, **extra):
    if status >= 400:
        db.rollback()       # lets go of the workspace
    conn = db.get(SamlConnection, org.id)
    ctx = dict(user=user, sec_org=org, conn=conn, ready=available(), missing=missing_message(),
               sp=sp_info(request, org.id), verified=oidc.verified_domains(db, org.id),
               oidc_on=other_method_on(db, org.id), roles=("member", "viewer"),
               old_certs=bool(conn and conn.idp_certs_old and conn.old_until
                              and conn.old_until > m.utcnow()),
               max_overlap=MAX_OVERLAP_DAYS,
               metadata=our_metadata(request, conn) if conn is not None and available() else "",
               error=None, notice=NOTICES.get(request.query_params.get("notice", "")))
    ctx.update(extra)
    return render(request, "saml.html", status, **ctx)


def _did(request: Request, action: str, **details) -> None:
    """The audit log's name for what this request did (audit.AuditMiddleware)."""
    request.state.audit_action = ("saml." + action, details)


def _back(org: m.Org, notice: str):
    return redirect(f"/orgs/{org.id}/security/saml?notice={notice}")


@router.get("/orgs/{org_id}/security/saml")
def saml_page(org_id: str, request: Request, user=Depends(require_user),
              db: DbSession = Depends(get_db)):
    return _page(request, db, _owner(org_id, user, db), user)


def _read_upload(f: Optional[UploadFile]) -> str:
    if f is None or not getattr(f, "filename", ""):
        return ""
    raw = f.file.read(MAX_XML_BYTES + 1)
    if len(raw) > MAX_XML_BYTES:
        raise SamlError("That metadata file is too large.")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise SamlError("The metadata file must be UTF-8 XML.") from None


@router.post("/orgs/{org_id}/security/saml", dependencies=[Depends(csrf_guard)])
def saml_save(org_id: str, request: Request, entity_id: str = Form(""),
              sso_url: str = Form(""), certificate: str = Form(""),
              metadata: str = Form(""), metadata_file: Optional[UploadFile] = File(None),
              default_role: str = Form("member"), jit: str = Form(""),
              idp_initiated: str = Form(""), overlap_days: int = Form(0),
              user=Depends(require_user), db: DbSession = Depends(get_db)):
    """Plain ``def``: it may wait for a lock, and the event loop must not."""
    org = _owner_change(request, db, org_id, user)
    conn = db.get(SamlConnection, org.id)
    try:
        _need()
        xml = _read_upload(metadata_file) or metadata.strip()
        if xml:
            got = parse_idp_metadata(xml)
            entity_id, sso_url, certificate = got["entity_id"], got["sso_url"], got["certs"]
        entity_id = entity_id.strip()
        if not entity_id or len(entity_id) > 500:
            raise SamlError("Enter the provider's entity id.")
        url = check_sso_url(sso_url, private_ok=request.app.state.settings.private_targets)
        if default_role not in ("member", "viewer"):
            raise SamlError("New accounts join as member or viewer.")
        if certificate.strip() or conn is None:
            certs = normalize_certs(certificate)
        else:
            certs = conn.idp_certs
    except SamlError as exc:
        return _page(request, db, org, user, 400, error=str(exc))
    fresh = conn is None
    moved = fresh or conn.idp_entity_id != entity_id or conn.idp_sso_url != url
    if fresh:
        conn = SamlConnection(org_id=org.id, idp_entity_id=entity_id, idp_sso_url=url,
                              idp_certs=certs)
        db.add(conn)
    in_force, was_on = set() if fresh else set(active_certs(conn)), bool(conn.enabled)
    cert_changed = (not fresh) and replace_certs(conn, certs, overlap_days,
                                                     again=bool(certificate.strip()))
    retired = bool(in_force - set(active_certs(conn)))
    kept = bool(cert_changed and conn.old_until)
    conn.idp_entity_id, conn.idp_sso_url = entity_id, url
    conn.default_role, conn.jit = default_role, jit == "1"
    conn.allow_idp_initiated = idp_initiated == "1"
    if moved:   # a new provider has to pass a test again before it is required
        conn.last_test_ok, conn.last_test_at, conn.last_test_detail = None, None, None
        conn.enforce = False
        conn.enabled = False
    conn.updated_at, conn.updated_by = m.utcnow(), user.id
    ended = 0
    if not fresh and (moved or retired and not kept):
        ended = end_sessions(db, org.id)
    db.commit()
    if moved and not fresh:
        _did(request, "provider_changed", turned_off=was_on, certificate_replaced=cert_changed,
             sessions_ended=ended)
        return _back(org, "saved")
    if not cert_changed:
        return _back(org, "saved")
    if not retired and not kept:
        _did(request, "certificate_added")
        return _back(org, "cert-added")
    _did(request, "certificate_replaced", old_kept_until=conn.old_until.isoformat()
         if kept else None, sessions_ended=ended)
    return _back(org, "cert-kept" if kept else "cert")


@router.post("/orgs/{org_id}/security/saml/test", dependencies=[Depends(csrf_guard)])
def saml_test(org_id: str, request: Request, user=Depends(require_user),
              db: DbSession = Depends(get_db)):
    org = _owner(org_id, user, db)
    conn = db.get(SamlConnection, org.id)
    if conn is None:
        return _page(request, db, org, user, 400, error="Save the SAML settings first.")
    try:
        _need()
        return begin(request, db, conn, next_path=f"/orgs/{org.id}/security/saml",
                     test_by=user.id)
    except SamlError as exc:
        return _page(request, db, org, user, 502, error=str(exc))


@router.post("/orgs/{org_id}/security/saml/state", dependencies=[Depends(csrf_guard)])
def saml_state(org_id: str, request: Request, action: str = Form(""),
               user=Depends(require_user), db: DbSession = Depends(get_db)):
    org = _owner_change(request, db, org_id, user)
    conn = db.get(SamlConnection, org.id)
    if conn is None:
        return _page(request, db, org, user, 400, error="Save the SAML settings first.")
    if action in ("enable", "enforce"):
        if not conn.last_test_ok:
            return _page(request, db, org, user, 400,
                         error="Run Test sign-on and see it pass before turning SAML on.")
        if other_method_on(db, org.id):
            return _page(request, db, org, user, 400, error=OIDC_IS_ON)
    if action == "enforce" and not oidc.verified_domains(db, org.id):
        return _page(request, db, org, user, 400,
                     error="Verify at least one domain before requiring SAML.")
    details = {}
    if action == "enable":
        conn.enabled, notice, did = True, "enabled", "turned_on"
    elif action == "disable":
        conn.enabled, conn.enforce, notice, did = False, False, "disabled", "turned_off"
        details["sessions_ended"] = end_sessions(db, org.id)
    elif action == "enforce":
        conn.enabled, conn.enforce, notice, did = True, True, "enforced", "required"
    elif action == "end_old_certificate":
        conn.idp_certs_old, conn.old_until = "", None
        notice, did = "cert", "certificate_replaced"
        details["sessions_ended"] = end_sessions(db, org.id)
    elif action == "unenforce":
        conn.enforce, notice, did = False, "optional", "made_optional"
    else:
        raise HTTPException(400, "unknown action")
    conn.updated_at, conn.updated_by = m.utcnow(), user.id
    try:
        db.commit()
    except BothMethodsOn:      # OpenID Connect was turned on since the check above
        db.rollback()
        return _page(request, db, org, user, 400, error=OIDC_IS_ON)
    _did(request, did, **details)
    return _back(org, notice)


@router.post("/orgs/{org_id}/security/saml/delete", dependencies=[Depends(csrf_guard)])
def saml_delete(org_id: str, request: Request, user=Depends(require_user),
                db: DbSession = Depends(get_db)):
    org = _owner_change(request, db, org_id, user)
    conn = db.get(SamlConnection, org.id)
    if conn is not None:
        db.delete(conn)
        ended = end_sessions(db, org.id)
        _did(request, "deleted", sessions_ended=ended)
    db.commit()
    return _back(org, "removed")
