"""Single sign-on over OpenID Connect, set up by a workspace owner, self-serve.

Works with any IdP that publishes OIDC discovery (``<issuer>/.well-known/
openid-configuration``): Google Workspace (issuer ``https://accounts.google.com``),
Okta (``https://<org>.okta.com`` or a custom authorization server), Microsoft
Entra ID (``https://login.microsoftonline.com/<tenant id>/v2.0``; a tenant id,
not ``common``), Auth0, Keycloak, Dex and others. The authorization code flow
with PKCE (S256) and a nonce, over the httpx hotato already uses; the ID token
is checked with joserfc (BSD-3, the JOSE library behind Authlib) against the
IdP's published keys (issuer, audience, expiry, nonce, signature).

The owner, under Security:

1. adds the workspace's email domain and proves it with a DNS TXT record
   ``_hotato-challenge.<domain>`` = ``hotato-domain-verification=<token>``;
2. registers hotato as an app in the IdP with the redirect URI shown
   (``<public url>/sso/callback``) and enters the issuer, client id and secret;
3. runs "Test sign-in" (it signs nobody in and shows what the IdP sent), then
   turns SSO on, and optionally "Require SSO".

Who can sign in: an SSO sign-in counts only for an email on one of the
workspace's verified domains (the same trust as a mailbox link: the domain
owner controls those mailboxes), the IdP must not say ``email_verified: false``,
and for Google the hosted-domain claim ``hd`` must match. A first sign-in opens
the account and joins the workspace as the default role (just-in-time), when
that is on; otherwise the person needs an invite first. A person the directory
deactivated over SCIM is refused until it activates them again. With "Require
SSO", an account whose email is on a verified domain gets a session from this
workspace's SSO only (``enforced_org``, asked by ``deps.start_session`` for every
new session and by ``deps.session_row`` for every open one); the password,
email-link, sign-up, invite and second-factor routes ask first, so they change
nothing before sending the person to /sso. The workspace's owners keep the
password form as a break-glass. API tokens belong to a project, not to a
sign-in: they work until they expire or are revoked.

Needs ``pip install 'hotato[sso]'`` (joserfc and dnspython). Without it the
Security page says what to install and the SSO routes answer 404.
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import logging
import re
import secrets
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote, urlencode, urlsplit

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session as DbSession

from . import audit
from . import db as m
from .deps import (
    client_ip,
    csrf_guard,
    get_cookie,
    get_db,
    hold_org,
    keep_only_the_mailbox,
    redirect,
    redirect_to_idp,
    render,
    safe_next,
    session_user,
    set_cookie,
    start_session,
)
from .security import ODD_EMAIL, odd_local_part, sha256_hex

log = logging.getLogger(__name__)
router = APIRouter()

STATE_COOKIE = "hotato_sso"
STATE_MINUTES = 10
NO_PASSWORD = "!sso"           # an account opened by SSO has no password to match
SCOPES = "openid email profile"
SAFE_ALGS = ("RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384",
             "ES512", "EdDSA")
DISCOVERY_TTL = 3600
LEEWAY_S = 60
TXT_PREFIX = "_hotato-challenge."
TXT_VALUE = "hotato-domain-verification="
GOOGLE_ISSUERS = ("https://accounts.google.com", "accounts.google.com")
_DOMAIN = re.compile(r"^(?=.{4,253}$)(?!-)[a-z0-9-]{1,63}(?<!-)(\.(?!-)[a-z0-9-]{1,63}(?<!-))+$")


class SsoError(ValueError):
    """A step of SSO failed; the message is safe to show."""


def available() -> bool:
    try:
        import joserfc  # noqa: F401
    except ImportError:
        return False
    return True


def missing_message() -> str:
    return "Single sign-on needs the sso extra on this server: pip install 'hotato[sso]'."


# --------------------------------------------------------------- http + discovery

def _transport(state) -> Any:
    """Tests set ``app.state.sso_transport`` (an httpx transport); None = network."""
    return getattr(state, "sso_transport", None)


def _http(state):
    import httpx
    return httpx.Client(transport=_transport(state), timeout=10.0, follow_redirects=False)


_CACHE: Dict[Tuple[str, str], Tuple[float, Any]] = {}
_CACHE_LOCK = threading.Lock()


def _cached(kind: str, url: str, fetch: Callable[[], Any], fresh: bool = False):
    key = (kind, url)
    now = time.monotonic()
    with _CACHE_LOCK:
        hit = _CACHE.get(key)
        if hit and not fresh and now - hit[0] < DISCOVERY_TTL:
            return hit[1]
    val = fetch()
    with _CACHE_LOCK:
        _CACHE[key] = (now, val)
    return val


def clear_cache() -> None:
    with _CACHE_LOCK:
        _CACHE.clear()


def normalize_issuer(raw: str) -> str:
    return (raw or "").strip().rstrip("/")


def check_issuer(issuer: str, *, private_ok: bool) -> str:
    """An issuer URL the server will fetch: https (http only where private
    targets are allowed, for a local IdP), a host, no credentials, query or
    fragment; on a hosted install not loopback or private."""
    from .monitoring import public_url_ok
    issuer = normalize_issuer(issuer)
    try:
        p = urlsplit(issuer)
    except ValueError:
        raise SsoError("The issuer URL is malformed.") from None
    if p.scheme not in ("https", "http") or not p.hostname or len(issuer) > 500:
        raise SsoError("The issuer must be a URL such as https://login.example.com.")
    if p.username or p.password or p.query or p.fragment:
        raise SsoError("The issuer URL must not carry credentials, a query or a fragment.")
    if not private_ok:
        if p.scheme != "https":
            raise SsoError("The issuer must use https.")
        if not public_url_ok(issuer):
            raise SsoError("This server does not connect to loopback or private-network hosts.")
    return issuer


def _get_json(state, url: str, what: str) -> Any:
    import httpx
    try:
        with _http(state) as c:
            r = c.get(url, headers={"Accept": "application/json"})
    except httpx.HTTPError as exc:
        raise SsoError(f"Could not reach the {what}: {type(exc).__name__}.") from None
    if r.status_code != 200:
        raise SsoError(f"The {what} answered HTTP {r.status_code}.")
    try:
        return r.json()
    except ValueError:
        raise SsoError(f"The {what} is not JSON.") from None


def discover(state, issuer: str, fresh: bool = False) -> Dict[str, Any]:
    """The issuer's discovery document, checked: its ``issuer`` must be the one
    configured, and it must name the endpoints the code flow needs."""
    issuer = normalize_issuer(issuer)
    url = issuer + "/.well-known/openid-configuration"

    def fetch():
        doc = _get_json(state, url, "discovery document")
        if not isinstance(doc, dict):
            raise SsoError("The discovery document is not an object.")
        if normalize_issuer(str(doc.get("issuer", ""))) != issuer:
            raise SsoError(f"The discovery document names issuer {doc.get('issuer')!r}, "
                           f"not {issuer!r}. Use the issuer it names (Entra: a tenant id, "
                           "not 'common').")
        for key in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
            if not str(doc.get(key, "")).startswith(("https://", "http://")):
                raise SsoError(f"The discovery document has no {key}.")
        return doc

    return _cached("discovery", url, fetch, fresh)


def _keyset(state, jwks_uri: str, fresh: bool = False):
    from joserfc.jwk import KeySet

    def fetch():
        data = _get_json(state, jwks_uri, "IdP signing keys")
        try:
            return KeySet.import_key_set(data)
        except Exception:  # noqa: BLE001
            raise SsoError("The IdP signing keys could not be read.") from None

    return _cached("jwks", jwks_uri, fetch, fresh)


def _algs(doc: Dict[str, Any]) -> List[str]:
    offered = doc.get("id_token_signing_alg_values_supported") or ["RS256"]
    algs = [a for a in offered if a in SAFE_ALGS]
    if not algs:
        raise SsoError("The IdP signs ID tokens only with algorithms hotato does not accept.")
    return algs


def _auth_method(doc: Dict[str, Any]) -> str:
    offered = doc.get("token_endpoint_auth_methods_supported") or ["client_secret_basic"]
    return "client_secret_basic" if "client_secret_basic" in offered else "client_secret_post"


def _challenge(verifier: str) -> str:
    """PKCE S256 (RFC 7636)."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def authorize_url(doc: Dict[str, Any], conn: m.SsoConnection, redirect_to: str, state: str,
                  nonce: str, verifier: str, login_hint: str = "") -> str:
    scope = SCOPES
    if conn.recheck_minutes and "offline_access" in (doc.get("scopes_supported") or []):
        scope += " offline_access"   # a refresh token, so re-checks need no new sign-in
    params = {"response_type": "code", "client_id": conn.client_id,
              "redirect_uri": redirect_to, "scope": scope, "state": state, "nonce": nonce,
              "code_challenge": _challenge(verifier), "code_challenge_method": "S256"}
    if login_hint:
        params["login_hint"] = login_hint[:320]
    endpoint = doc["authorization_endpoint"]
    return endpoint + ("&" if "?" in endpoint else "?") + urlencode(params)


def exchange_code(state, conn: m.SsoConnection, doc: Dict[str, Any], redirect_to: str,
                  code: str, verifier: str) -> Dict[str, Any]:
    """Trade the code at the token endpoint (RFC 6749 4.1.3, with PKCE)."""
    import httpx
    secret = state.vault.decrypt(conn.client_secret_enc) if conn.client_secret_enc else ""
    form = {"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_to,
            "code_verifier": verifier}
    headers = {"Accept": "application/json"}
    if _auth_method(doc) == "client_secret_basic":
        pair = f"{quote(conn.client_id, safe='')}:{quote(secret, safe='')}"
        headers["Authorization"] = "Basic " + base64.b64encode(pair.encode()).decode()
    else:
        form.update(client_id=conn.client_id, client_secret=secret)
    try:
        with _http(state) as http:
            r = http.post(doc["token_endpoint"], data=form, headers=headers)
    except httpx.HTTPError as exc:
        raise SsoError(f"The IdP could not be reached ({type(exc).__name__}).") from None
    try:
        body = r.json()
    except ValueError:
        body = None
    if r.status_code != 200 or not isinstance(body, dict):
        err = body.get("error") if isinstance(body, dict) else None
        raise SsoError(f"The IdP refused the sign-in code ({err or r.status_code}).")
    return body


def redirect_uri(request: Request) -> str:
    base = request.app.state.settings.public_url or str(request.base_url).rstrip("/")
    return base + "/sso/callback"


def validate_id_token(state, doc: Dict[str, Any], id_token: str, client_id: str,
                      nonce: str, now: Optional[int] = None) -> Dict[str, Any]:
    """The ID token's claims after its signature and claims check out."""
    from joserfc import jwt
    from joserfc.errors import JoseError

    def _decode(keys):
        return jwt.decode(id_token, keys, algorithms=_algs(doc))

    try:
        try:
            tok = _decode(_keyset(state, doc["jwks_uri"]))
        except JoseError:
            tok = _decode(_keyset(state, doc["jwks_uri"], fresh=True))  # keys rotated
    except JoseError as exc:
        raise SsoError(f"The ID token's signature does not check out ({exc.error}).") from None
    except ValueError:
        raise SsoError("The ID token is malformed.") from None
    claims = dict(tok.claims)
    reg = jwt.JWTClaimsRegistry(
        now=now, leeway=LEEWAY_S,
        iss={"essential": True, "value": doc["issuer"]},
        sub={"essential": True},
        exp={"essential": True},
        nonce={"essential": True, "value": nonce})
    try:
        reg.validate(claims)
    except JoseError as exc:
        raise SsoError(f"The ID token was refused: {exc.error} "
                       f"{getattr(exc, 'claim', '') or ''}".strip() + ".") from None
    aud = claims.get("aud")
    auds = aud if isinstance(aud, list) else [aud]
    if client_id not in auds:
        raise SsoError("The ID token was issued for another client.")
    if len(auds) > 1 and claims.get("azp") not in (None, client_id):
        raise SsoError("The ID token was issued for another client (azp).")
    return claims


def claimed_email(claims: Dict[str, Any], issuer: str) -> str:
    """The verified email the claims name, lower-cased, or SsoError."""
    email = claims.get("email")
    if not email:   # Entra puts the sign-in name here when the email claim is not set up
        for key in ("preferred_username", "upn"):
            v = claims.get(key)
            if isinstance(v, str) and "@" in v:
                email = v
                break
    if not isinstance(email, str) or "@" not in email:
        raise SsoError("The IdP sent no email address. Add the email claim to the app.")
    ev = claims.get("email_verified")
    if ev is False or (isinstance(ev, str) and ev.lower() == "false"):
        raise SsoError("The IdP says this email address is not verified.")
    if odd_local_part(email):   # never a second account, never somebody else's
        raise SsoError(ODD_EMAIL)
    email = email.strip().lower()[:320]
    if normalize_issuer(issuer) in GOOGLE_ISSUERS:
        if str(claims.get("hd", "")).lower() != email.rsplit("@", 1)[1]:
            raise SsoError("This Google account is not managed by the domain of its email.")
    return email


# --------------------------------------------------------------- domains

def normalize_domain(raw: str) -> str:
    d = (raw or "").strip().lower().rstrip(".")
    if d.startswith("@"):
        d = d[1:]
    try:
        d = d.encode("idna").decode("ascii")
    except UnicodeError:
        raise SsoError("That is not a domain name.") from None
    if not _DOMAIN.match(d):
        raise SsoError("Enter a domain such as example.com.")
    return d


def email_domain(email: str) -> str:
    """The domain of an address in the form verified domains are kept in, so
    another spelling of a domain (case, a final dot, Unicode) is that domain."""
    dom = email.rsplit("@", 1)[-1].strip().lower()
    try:
        return normalize_domain(dom)
    except SsoError:
        return dom


def dns_txt(name: str) -> List[str]:
    """The TXT strings published at ``name`` (dnspython, from the sso extra)."""
    try:
        import dns.exception
        import dns.resolver
    except ImportError:
        raise SsoError("Domain checks need dnspython: pip install 'hotato[sso]'.") from None
    try:
        answers = dns.resolver.resolve(name, "TXT", lifetime=8.0)
    except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
        return []
    except dns.exception.DNSException as exc:
        raise SsoError(f"The DNS lookup failed: {type(exc).__name__}.") from None
    return [b"".join(r.strings).decode("utf-8", "replace") for r in answers]


def verify_domain(state, db: DbSession, row: m.SsoDomain) -> None:
    if row.verified_at is not None:
        return
    resolver = getattr(state, "txt_resolver", None) or dns_txt
    found = resolver(TXT_PREFIX + row.domain)
    if TXT_VALUE + row.token not in [s.strip().strip('"') for s in found]:
        raise SsoError(f"No TXT record {TXT_VALUE}{row.token} at {TXT_PREFIX}{row.domain} yet. "
                       "DNS changes can take a few minutes to show.")
    row.verified_at, row.verified_domain = m.utcnow(), row.domain
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise SsoError("Another workspace has already verified this domain.") from None


def verified_domains(db: DbSession, org_id: str) -> List[str]:
    return sorted(db.scalars(select(m.SsoDomain.verified_domain).where(
        m.SsoDomain.org_id == org_id, m.SsoDomain.verified_domain.is_not(None))))


def domain_org(db: DbSession, email: str) -> Optional[str]:
    """The workspace whose verified domain the email is on, under any spelling
    of the domain. OpenID Connect and SAML both look a workspace up here."""
    if "@" not in (email or ""):
        return None
    return db.scalar(select(m.SsoDomain.org_id).where(
        m.SsoDomain.verified_domain == email_domain(email)))


def conn_for_email(db: DbSession, email: str) -> Optional[m.SsoConnection]:
    """The OpenID Connect settings of the workspace the email's domain belongs to."""
    org_id = domain_org(db, email)
    return db.get(m.SsoConnection, org_id) if org_id is not None else None


# --------------------------------------------------------------- flow

def begin(request: Request, db: DbSession, conn: m.SsoConnection, *, next_path: str = "/",
          login_hint: str = "", test_by: Optional[str] = None):
    """Store the state, nonce and PKCE verifier; redirect to the IdP."""
    st = request.app.state
    doc = discover(st, conn.issuer)
    raw_state = secrets.token_urlsafe(32)
    nonce = secrets.token_urlsafe(24)
    verifier = secrets.token_urlsafe(64)
    db.query(m.SsoLoginState).filter(m.SsoLoginState.expires_at < m.utcnow()).delete()
    db.add(m.SsoLoginState(state_hash=sha256_hex(raw_state), org_id=conn.org_id, nonce=nonce,
                           code_verifier=verifier, next_path=safe_next(next_path)[:500],
                           test_by=test_by,
                           expires_at=m.utcnow() + dt.timedelta(minutes=STATE_MINUTES)))
    db.commit()
    url = authorize_url(doc, conn, redirect_uri(request), raw_state, nonce, verifier,
                        login_hint)
    resp = redirect_to_idp(url)
    set_cookie(request, resp, STATE_COOKIE, raw_state, max_age=STATE_MINUTES * 60)
    return resp


def _take_state(db: DbSession, raw: str) -> Optional[m.SsoLoginState]:
    """The pending sign-in this state names, removed so it works once."""
    if not raw or len(raw) > 200:
        return None
    row = db.get(m.SsoLoginState, sha256_hex(raw))
    if row is None:
        return None
    n = db.query(m.SsoLoginState).filter(m.SsoLoginState.state_hash == row.state_hash).delete()
    db.commit()
    if n != 1 or row.expires_at <= m.utcnow():
        return None
    return row


def finish(request: Request, db: DbSession, row: m.SsoLoginState, code: str
           ) -> Tuple[m.SsoConnection, Dict[str, Any]]:
    """Exchange the code and check the ID token: (connection, claims)."""
    st = request.app.state
    conn = db.get(m.SsoConnection, row.org_id)
    if conn is None:
        raise SsoError("SSO is no longer set up for this workspace.")
    doc = discover(st, conn.issuer)
    token = exchange_code(st, conn, doc, redirect_uri(request), code, row.code_verifier)
    id_token = token.get("id_token")
    rt = token.get("refresh_token")
    request.state.sso_refresh = rt if isinstance(rt, str) and len(rt) < 4000 else None
    if not id_token:
        raise SsoError("The IdP sent no ID token. Is the openid scope allowed for the app?")
    return conn, validate_id_token(st, doc, id_token, conn.client_id, row.nonce)


def unchanged(db: DbSession, conn: Any) -> bool:
    """True while the workspace's sign-on is on and is as this sign-in found it."""
    if not isinstance(conn, m.SsoConnection):
        return conn.unchanged()         # saml.as_oidc_conn
    c = m.SsoConnection
    now = db.execute(select(c.issuer, c.client_id, c.jit, c.default_role, c.enabled).where(
        c.org_id == conn.org_id)).first()
    return now is not None and tuple(now) == (conn.issuer, conn.client_id, conn.jit,
                                              conn.default_role, True)


def sign_in(request: Request, db: DbSession, conn: m.SsoConnection,
            claims: Dict[str, Any]) -> m.User:
    """The account the claims name, joined to the workspace; SsoError when the
    workspace's rules refuse it. ``conn`` is the connection as it was when the
    sign-in began. From here to the commit the workspace is held, so nobody is
    removed, switched off by the directory or left without this sign-on meanwhile."""
    if not conn.enabled:
        raise SsoError("SSO is turned off for this workspace.")
    hold_org(db, conn.org_id)
    if not unchanged(db, conn):     # the provider may have taken its time
        raise SsoError("Single sign-on was changed while you signed in. Start again.")
    email = claimed_email(claims, conn.issuer)
    dom = email_domain(email)
    # The address in the one spelling accounts are kept under, so another spelling
    # of the domain finds the same account (and its SCIM state), never a second one.
    email = f"{email.rsplit('@', 1)[0]}@{dom}"
    ours = verified_domains(db, conn.org_id)
    if dom not in ours:
        raise SsoError(f"{dom} is not a verified domain of this workspace.")
    issuer, sub = normalize_issuer(conn.issuer), str(claims["sub"])[:255]
    ident = db.scalar(select(m.SsoIdentity).where(m.SsoIdentity.org_id == conn.org_id,
                                                  m.SsoIdentity.issuer == issuer,
                                                  m.SsoIdentity.subject == sub))
    user = db.get(m.User, ident.user_id) if ident else None
    if user is not None and email_domain(user.email) not in ours:
        # Linked while that account's domain was this workspace's. It is not any more, so this
        # provider has no say over the account; the sign-on is for the address it names now.
        db.delete(ident)
        db.flush()
        ident = user = None
    if user is None:
        user = db.scalar(select(m.User).where(m.User.email == email))
    if user is not None and db.scalar(select(m.ScimUser.id).where(
            m.ScimUser.org_id == conn.org_id, m.ScimUser.user_id == user.id,
            m.ScimUser.active.is_(False))) is not None:
        raise SsoError("This account was deactivated by your organisation's directory. Ask "
                       "whoever manages it to activate the account again.")
    member = user is not None and db.scalar(select(m.Membership).where(
        m.Membership.org_id == conn.org_id, m.Membership.user_id == user.id)) is not None
    if not member:
        if not conn.jit:
            raise SsoError("You have no access to this workspace yet. Ask an owner for an invite.")
    if user is None:
        user = m.User(email=email, pw_hash=NO_PASSWORD, mailbox_proved_at=m.utcnow())
        db.add(user)
        db.flush()
    elif not member and user.mailbox_proved_at is None:
        # An account nobody in this workspace let in, and whose mailbox nobody ever
        # proved: whoever opened it never had to own the address. The person the
        # provider names gets it alone. A proved account keeps what its owner set.
        keep_only_the_mailbox(db, user)
        ident = None            # its sign-on links went too; this one is made anew
    if not member:
        role = conn.default_role if conn.default_role in ("member", "viewer") else "member"
        db.add(m.Membership(org_id=conn.org_id, user_id=user.id, role=role))
    if ident is None:
        ident = m.SsoIdentity(org_id=conn.org_id, issuer=issuer, subject=sub,
                              user_id=user.id, email=email)
        db.add(ident)
    ident.email, ident.last_login_at = email, m.utcnow()
    db.flush()
    return user


def _test_summary(claims: Dict[str, Any]) -> Dict[str, Any]:
    keep = ("iss", "sub", "aud", "email", "email_verified", "name", "preferred_username", "hd")
    return {k: claims[k] for k in keep if k in claims}


def _audit(request: Request, db: DbSession, org_ids, action: str, user=None, **target):
    audit.record(db, org_ids, action, actor_kind="user" if user else "anonymous",
                 actor_id=user.id if user else None,
                 actor_label=user.email if user else str(target.get("email", "")),
                 target=target, ip=client_ip(request),
                 user_agent=request.headers.get("user-agent", ""))


def _need(request: Request) -> None:
    from . import saml
    if not (available() or saml.available()):
        raise HTTPException(404, missing_message())


def _fail(request: Request, msg: str, status: int = 400):
    return render(request, "sso.html", status, error=msg, email="", next="/")


# --------------------------------------------------------------- routes

@router.get("/sso")
def sso_page(request: Request, email: str = "", next: str = "/"):
    _need(request)
    return render(request, "sso.html", email=email[:320], next=safe_next(next), error=None)


@router.post("/sso", dependencies=[Depends(csrf_guard)])
def sso_lookup(request: Request, email: str = Form(""), next: str = Form("/"),
               db: DbSession = Depends(get_db)):
    _need(request)
    email = email.strip().lower()[:320]
    from . import saml
    via_saml = saml.lookup(db, email)
    if via_saml is not None and not saml.available():
        return render(request, "sso.html", 503, email=email, next=safe_next(next),
                      error="Single sign-on is unavailable on this server right now. "
                            "Ask your administrator.")
    if via_saml is not None:
        try:
            return saml.begin(request, db, via_saml, next_path=next)
        except saml.SamlError as exc:
            return render(request, "sso.html", exc.status, email=email, next=safe_next(next),
                          error=str(exc))
    conn = conn_for_email(db, email)
    if conn is None or not conn.enabled or not available():
        dom = email.rsplit("@", 1)[1] if "@" in email else email
        return render(request, "sso.html", 404, email=email, next=safe_next(next),
                      error=f"Single sign-on is not set up for {dom or 'that address'}. "
                            "Sign in with your email or password instead.")
    try:
        return begin(request, db, conn, next_path=next, login_hint=email)
    except SsoError as exc:
        return render(request, "sso.html", 502, email=email, next=safe_next(next),
                      error=str(exc))


@router.get("/sso/start/{org_id}")
def sso_start(org_id: str, request: Request, next: str = "/", login_hint: str = "",
              db: DbSession = Depends(get_db)):
    """A stable sign-in link per workspace (for an IdP app tile or a bookmark)."""
    _need(request)
    from . import saml
    if saml.active_here(db, org_id):
        return redirect(f"/sso/saml/{quote(org_id)}/start?" + urlencode({"next": next}))
    conn = db.get(m.SsoConnection, org_id)
    if conn is None or not conn.enabled or not available():
        raise HTTPException(404, "single sign-on is not set up for this workspace")
    try:
        return begin(request, db, conn, next_path=next, login_hint=login_hint)
    except SsoError as exc:
        return _fail(request, str(exc), 502)


@router.get("/sso/callback")
def sso_callback(request: Request, code: str = "", state: str = "", error: str = "",
                 error_description: str = "", db: DbSession = Depends(get_db)):
    _need(request)
    cookie = get_cookie(request, STATE_COOKIE)
    if not state or not secrets.compare_digest(cookie.encode(), state.encode()):
        return _fail(request, "This sign-in was started in another browser or has expired. "
                              "Start again.")
    row = _take_state(db, state)
    if row is None:
        return _fail(request, "This sign-in has expired or was already used. Start again.")
    org_ids = [row.org_id]
    if error:
        msg = f"The IdP stopped the sign-in: {error_description or error}"[:300]
        if row.test_by is None:
            _audit(request, db, org_ids, "auth.sign_in_failed", method="sso", reason=error[:80])
        return _done(request, _fail(request, msg))
    try:
        conn, claims = finish(request, db, row, code)
    except SsoError as exc:
        if row.test_by is not None:
            return _done(request, _test_result(request, db, row, False, str(exc), {}))
        _audit(request, db, org_ids, "auth.sign_in_failed", method="sso", reason=str(exc)[:200])
        return _done(request, _fail(request, str(exc)))
    if row.test_by is not None:
        try:
            email = claimed_email(claims, conn.issuer)
            dom = email_domain(email)
            note = "" if dom in verified_domains(db, conn.org_id) else (
                f" Note: {dom} is not a verified domain yet, so this person could not sign in.")
            return _done(request, _test_result(request, db, row, True,
                                               f"The IdP signed in {email}." + note, claims))
        except SsoError as exc:
            return _done(request, _test_result(request, db, row, False, str(exc), claims))
    try:
        user = sign_in(request, db, conn, claims)
    except SsoError as exc:
        db.rollback()
        _audit(request, db, org_ids, "auth.sign_in_failed", method="sso",
               email=str(claims.get("email", ""))[:320], reason=str(exc)[:200])
        return _done(request, _fail(request, str(exc), 403))
    target = row.next_path or "/"
    resp = redirect(safe_next(target))
    rt = getattr(request.state, "sso_refresh", None)
    start_session(request, db, user, resp, method="sso", sso_org_id=conn.org_id,
                  sso_refresh_enc=request.app.state.vault.encrypt(rt)
                  if rt and conn.recheck_minutes else None)  # commits account, membership, link
    _audit(request, db, audit.user_org_ids(db, user.id), "auth.sign_in", user=user,
           method="sso", issuer=normalize_issuer(conn.issuer))
    return _done(request, resp)


def _done(request: Request, resp):
    resp.delete_cookie(STATE_COOKIE, path="/")
    return resp


def _test_result(request: Request, db: DbSession, row: m.SsoLoginState, ok: bool,
                 detail: str, claims: Dict[str, Any]):
    user = session_user(request, db)
    if user is None or user.id != row.test_by:
        return _fail(request, "Sign in as the owner who started the test, then run it again.",
                     403)
    conn = db.get(m.SsoConnection, row.org_id)
    if conn is not None:
        conn.last_test_at, conn.last_test_ok = m.utcnow(), ok
        conn.last_test_detail = detail[:300]
        db.commit()
    _audit(request, db, [row.org_id], "sso.test", user=user, ok=ok)
    return render(request, "sso_test.html", user=user, ok=ok, detail=detail,
                  claims=json.dumps(_test_summary(claims), indent=2, sort_keys=True),
                  org_id=row.org_id)


# --------------------------------------------------------------- re-check

def refresh_grant(state, conn: m.SsoConnection, doc: Dict[str, Any],
                  refresh_token: str) -> Tuple[str, Optional[str]]:
    """One refresh-token grant: ("ok", new refresh token or None), ("refused",
    None) when the IdP says no (the person was disabled, the grant revoked), or
    ("unreachable", None)."""
    import httpx
    secret = state.vault.decrypt(conn.client_secret_enc) if conn.client_secret_enc else ""
    form = {"grant_type": "refresh_token", "refresh_token": refresh_token}
    headers = {"Accept": "application/json"}
    if _auth_method(doc) == "client_secret_basic":
        pair = f"{quote(conn.client_id, safe='')}:{quote(secret, safe='')}"
        headers["Authorization"] = "Basic " + base64.b64encode(pair.encode()).decode()
    else:
        form.update(client_id=conn.client_id, client_secret=secret)
    try:
        with _http(state) as http:
            r = http.post(doc["token_endpoint"], data=form, headers=headers)
    except httpx.HTTPError:
        return "unreachable", None
    if r.status_code >= 500:
        return "unreachable", None
    if r.status_code != 200:
        return "refused", None
    try:
        body = r.json()
    except ValueError:
        return "unreachable", None
    new = body.get("refresh_token") if isinstance(body, dict) else None
    return "ok", new if isinstance(new, str) else None


def end_sessions(db: DbSession, org_id: str) -> int:
    """End every session this workspace's OpenID Connect opened (with the caller's
    commit), so none is left to come back to life when a sign-on is turned on again."""
    hold_org(db, org_id)      # a sign-in under way commits first, and goes too
    return db.query(m.Session).filter(
        m.Session.method == "sso", m.Session.sso_org_id == org_id).delete(
        synchronize_session=False)


def forget_domain(db: DbSession, org_id: str, domain: str) -> None:
    """A domain leaves the workspace: end the sessions its sign-on opened for accounts on
    that domain and drop their links (with the caller's commit)."""
    hold_org(db, org_id)      # a sign-in under way commits first, and goes too
    for model, where in ((m.Session, m.Session.sso_org_id == org_id),
                         (m.SsoIdentity, m.SsoIdentity.org_id == org_id)):
        for row, email in db.execute(select(model, m.User.email).join(
                m.User, m.User.id == model.user_id).where(where)).all():
            if email_domain(email) == domain:
                db.delete(row)


def recheck_session(request: Request, db: DbSession, row: m.Session, now: dt.datetime) -> bool:
    """Keep an SSO session only while the IdP still accepts it. Every
    ``recheck_minutes`` (the workspace's setting; blank = never) the stored
    refresh token is traded at the IdP: a refusal ends the session; with no
    refresh token the person signs in through the IdP again (usually without a
    prompt while their IdP session lasts). An IdP that cannot be reached is
    given until twice the interval. SSO turned off or removed ends it at once."""
    conn = db.get(m.SsoConnection, row.sso_org_id)
    if conn is None or not conn.enabled:    # whatever the interval is
        return False
    if not conn.recheck_minutes:
        return True
    last = row.sso_checked_at or row.created_at
    age = (now - last).total_seconds() / 60
    if age < conn.recheck_minutes:
        return True
    if not row.sso_refresh_enc or not available():
        return False
    st = request.app.state
    try:
        doc = discover(st, conn.issuer)
        outcome, new = refresh_grant(st, conn, doc, st.vault.decrypt(row.sso_refresh_enc))
    except (SsoError, ValueError):
        outcome, new = "unreachable", None
    if outcome == "ok":
        row.sso_checked_at = now
        if new:
            row.sso_refresh_enc = st.vault.encrypt(new)
        db.commit()
        return True
    if outcome == "refused":
        return False
    return age < 2 * conn.recheck_minutes


# --------------------------------------------------------------- enforcement

def enforced_org(db: DbSession, email: str) -> Optional[str]:
    """The workspace that requires SSO for this email, unless the email belongs
    to one of that workspace's owners (break-glass). The one place the rule is
    decided, for OpenID Connect and SAML alike: callers pass the email the app
    itself uses, never one read from the request a second time."""
    from . import saml
    org_id = domain_org(db, email)
    if org_id is None:
        return None
    if not any(c is not None and c.enabled and c.enforce
               for c in (db.get(m.SsoConnection, org_id), db.get(saml.SamlConnection, org_id))):
        return None
    owner = db.scalar(select(m.Membership).join(m.User, m.User.id == m.Membership.user_id)
                      .where(m.Membership.org_id == org_id, m.Membership.role == "owner",
                             m.User.email == email))
    return None if owner is not None else org_id


def sign_in_link(org_id: str) -> str:
    return "/sso/start/" + quote(org_id)
