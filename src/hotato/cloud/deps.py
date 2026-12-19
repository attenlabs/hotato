"""Request-scoped helpers: db session, current user, tenant-checked lookups,
CSRF, throttling, rendering."""

from __future__ import annotations

import datetime as dt
import json
import time
from typing import Optional
from urllib.parse import urlparse

from fastapi import Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from markupsafe import Markup
from sqlalchemy import select, text
from sqlalchemy.orm import Session as DbSession

from . import db as m
from .security import client_address, new_secret_token, sha256_hex

SESSION_COOKIE = "hotato_session"
ANON_COOKIE = "hotato_anon"
DEMO_COOKIE = "hotato_demo"
# The one account a demo session acts as: a viewer of the demo org only, with a
# password hash no password matches, so nobody signs in as it. ".invalid" is a
# reserved name: no mail ever reaches it.
DEMO_EMAIL = "demo@hotato.invalid"
SAFE_METHODS = ("GET", "HEAD", "OPTIONS")
SSO_METHODS = ("sso", "saml")   # Session.method of single sign-on: OpenID Connect, SAML
SAML_SESSION = dt.timedelta(hours=24)   # SAML has no re-check, so its sessions are short
ADDRESS_LIMIT = (20, 15)        # failed sign-ins from one address, in this many minutes
DEMO_READ_ONLY = ("This is the read-only demo workspace, so nothing here can be changed. "
                  "Sign in for a workspace of your own.")
ROLES = ("owner", "member", "viewer", "auditor")
RUN_ROLES = ("owner", "member")
AUDIT_ROLES = ("owner", "auditor")      # read the workspace audit log
PROJECT_ROLES = ("none", "viewer", "member", "auditor")   # per-project overrides
# What an API token may do. ingest: send calls, test runs, transcripts, traces
# and webhooks; read: GET the project's rules; audit:read: read the audit log of
# the token's workspace (/api/v1/orgs/<id>/audit).
TOKEN_SCOPES = ("ingest", "read", "audit:read")
TOUCH_SECONDS = 60


class LoginRedirect(Exception):
    def __init__(self, nxt: str):
        self.next = nxt


class SsoRequired(Exception):
    """This person signs in through their workspace's single sign-on only
    (app.py answers with a redirect to /sso)."""

    def __init__(self, email: str, nxt: str = "/"):
        self.email, self.next = email, nxt


def get_db(request: Request):
    s = request.app.state.sessions()
    try:
        yield s
    finally:
        s.close()


def client_ip(request: Request) -> str:
    return client_address(request.app.state.settings, request.headers.get,
                          request.client.host if request.client else "unknown")


def is_https(request: Request) -> bool:
    st = request.app.state.settings
    if st.secure_cookies is not None:
        return st.secure_cookies
    if st.trust_proxy and request.headers.get("x-forwarded-proto", "").lower() == "https":
        return True
    return request.url.scheme == "https"


def set_cookie(request: Request, resp, name: str, value: str, *, max_age: Optional[int] = None):
    """Set a cookie whose value is sealed with the server's key (Fernet, derived
    from the app secret), so no token travels or sits in the browser's cookie
    jar as plain text. Read it back with ``get_cookie``."""
    sealed = request.app.state.vault.encrypt(value)
    resp.set_cookie(name, sealed, max_age=max_age, httponly=True, samesite="lax",
                    secure=is_https(request), path="/")


def get_cookie(request: Request, name: str, default: str = "") -> str:
    """The value ``set_cookie`` sealed, or ``default`` when the cookie is absent, was
    not sealed by this server or has been altered."""
    blob = request.cookies.get(name)
    if not blob or len(blob) > 2048:
        return default
    try:
        return request.app.state.vault.decrypt(blob)
    except ValueError:
        return default


# --------------------------------------------------------------------- demo

def is_demo(request: Request) -> bool:
    """A demo session: a valid signed demo cookie on a server with a demo org."""
    st = request.app.state
    if not st.settings.demo_org:
        return False
    return st.vault.demo_ok(get_cookie(request, DEMO_COOKIE), time.time())


def refuse_demo_writes(request: Request) -> None:
    """THE read-only gate of the demo, installed once on the whole app (app.py),
    so it runs ahead of every route, page and API alike, present and future: a
    demo session may read (GET, HEAD, OPTIONS) and nothing else. Every write,
    every usage count and every provider call sits behind a POST, so a demo
    session reaches none of them."""
    if request.method.upper() not in SAFE_METHODS and is_demo(request):
        raise HTTPException(403, DEMO_READ_ONLY)


def end_demo(request: Request, resp) -> None:
    """Sign-in and signup pages end a demo session (the "Start free" path)."""
    if DEMO_COOKIE in request.cookies:
        resp.delete_cookie(DEMO_COOKIE, path="/")


# ------------------------------------------------------------------ session

def current_user(request: Request, db: DbSession = Depends(get_db)) -> Optional[m.User]:
    if is_demo(request):
        from .demo import resolve_org, viewer
        return viewer(db, resolve_org(db, request.app.state.settings.demo_org))
    return session_user(request, db)


def session_user(request: Request, db: DbSession) -> Optional[m.User]:
    """The signed-in account behind the session cookie, ignoring any demo session."""
    row = session_row(request, db)
    return db.get(m.User, row.user_id) if row is not None else None


def policy_limits(db: DbSession, user_id: str):
    """(idle minutes, max session hours, MFA required) for an account: the
    strictest over the workspaces it belongs to (None = no limit)."""
    rows = db.execute(select(m.OrgAuthPolicy, m.Membership.role)
                      .join(m.Membership, m.Membership.org_id == m.OrgAuthPolicy.org_id)
                      .where(m.Membership.user_id == user_id)).all()
    idle = [p.idle_minutes for p, _ in rows if p.idle_minutes]
    hours = [p.max_session_hours for p, _ in rows if p.max_session_hours]
    mfa = any(p.require_mfa == "all" or (p.require_mfa == "owners" and role == "owner")
              for p, role in rows)
    return (min(idle) if idle else None, min(hours) if hours else None, mfa)


def session_row(request: Request, db: DbSession) -> Optional[m.Session]:
    """The live Session row of the cookie, or None. Ends (deletes) a session that
    is past its idle timeout or maximum lifetime, that lacks a second factor a
    workspace now requires, whose SSO sign-in the IdP no longer accepts, that came
    from SAML a day ago or from a workspace where SAML is now off, or that
    did not come from the SSO its person's workspace requires (so a session older
    than the rule ends at its next request). Checked once per request."""
    cached = getattr(request.state, "hotato_session", False)
    if cached is not False:
        return cached
    raw = get_cookie(request, SESSION_COOKIE)
    row = db.get(m.Session, sha256_hex(raw)) if raw else None
    now = m.utcnow()
    if row is not None:
        idle, hours, mfa_req = policy_limits(db, row.user_id)
        seen = row.last_seen_at or row.created_at
        dead = (row.expires_at <= now
                or (hours and row.created_at + dt.timedelta(hours=hours) <= now)
                or (idle and seen + dt.timedelta(minutes=idle) <= now)
                or (mfa_req and not row.mfa and row.method not in SSO_METHODS))
        if not dead and row.method == "sso":
            from . import oidc
            dead = not row.sso_org_id or not oidc.recheck_session(request, db, row, now)
        if not dead and row.method == "saml":
            from . import saml
            dead = (row.created_at + SAML_SESSION <= now
                    or not saml.active_here(db, row.sso_org_id or ""))
        if not dead:
            person = db.get(m.User, row.user_id)
            if person is not None and needs_sso(
                    db, person.email, row.sso_org_id if row.method in SSO_METHODS else None):
                dead, request.state.sso_email = True, person.email
        if dead:
            db.delete(row)
            db.commit()
            row = None
        elif row.last_seen_at is None or (now - row.last_seen_at).total_seconds() > TOUCH_SECONDS:
            row.last_seen_at = now
            db.commit()
    request.state.hotato_session = row
    return row


def end_sessions(db: DbSession, user_id: str, *, keep: Optional[str] = None) -> int:
    """End sessions and pending challenges in the caller's transaction."""
    q = db.query(m.Session).filter(m.Session.user_id == user_id)
    if keep:
        q = q.filter(m.Session.id_hash != keep)
    n = q.delete(synchronize_session=False)
    db.query(m.MfaChallenge).filter(m.MfaChallenge.user_id == user_id).delete(
        synchronize_session=False)
    return n


def revoke_sessions(db: DbSession, user_id: str, *, keep: Optional[str] = None) -> int:
    """End every session of an account (but ``keep``, an id hash). Commits."""
    n = end_sessions(db, user_id, keep=keep)
    db.commit()
    return n


def rotate_session(request: Request, db: DbSession, user_id: str, *, mfa=None) -> tuple:
    """Commit a credential change with a fresh session id, preserving SSO and
    the original deadline. If sign-out won the race, roll everything back."""
    old = sha256_hex(get_cookie(request, SESSION_COOKIE))
    raw, now = new_secret_token(), m.utcnow()
    digest = sha256_hex(raw)
    changes = {"id_hash": digest}
    if mfa is not None:
        changes["mfa"] = mfa
    n = db.query(m.Session).filter(
        m.Session.id_hash == old, m.Session.user_id == user_id, m.Session.expires_at > now
    ).update(changes, synchronize_session=False)
    if not n:
        db.rollback()
        raise LoginRedirect("/account")
    row = db.get(m.Session, digest)
    revoke_sessions(db, user_id, keep=digest)
    request.state.hotato_session = row
    request.state.rotated_session = raw  # forms rendered in this response
    return raw, int((row.expires_at - now).total_seconds())


def _bounded(db: DbSession) -> None:
    """No wait for a row lock lasts for ever: after 15 s it is an error."""
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SET LOCAL lock_timeout = '15s'"))


def hold_org(db: DbSession, org_id: str) -> None:
    """Lock the workspace's row until the caller commits. Whatever gives or takes a
    membership or a role, or turns the workspace's sign-on off, starts here and reads
    the roles afterwards, so two such changes happen one after the other. Always
    before hold_user, never after it: the other order can deadlock. A write, since
    SQLite has no row locks; it changes nothing."""
    _bounded(db)
    db.query(m.Org).filter(m.Org.id == org_id).update(
        {"name": m.Org.name}, synchronize_session=False)


def hold_user(db: DbSession, user_id: str) -> None:
    """Lock this person's row until the caller commits. Whatever gives somebody a way
    in (a token, an invitation) and whatever takes it away (a reset, a removal, a
    change of role) starts here, so one waits for the other and then sees what it
    did. A write, like hold_org."""
    _bounded(db)
    db.query(m.User).filter(m.User.id == user_id).update(
        {"email": m.User.email}, synchronize_session=False)


def keep_only_the_mailbox(db: DbSession, user: m.User, *, proved: bool = True) -> dict:
    """Take every earlier way in off an account (with the caller's commit), and
    what was made with it that still lets somebody in: its API tokens and its
    unused invitations. Memberships stay. Returns what it removed, by kind.

    For an account whose mailbox was never proved when the owner of the address
    first shows up: a workspace's directory or single sign-on names it, or a link
    sent to it is opened. Sign-up does not prove who owns a mailbox, so whoever
    opened the account may be somebody else. What is left is what the owner of
    the address has: the workspace's sign-on, or a link by email. ``proved``
    False (the operator's reset-user) leaves the account's proof as it was."""
    now = m.utcnow()
    # Take the row's lock, then read it again: a password written a moment ago goes too.
    hold_user(db, user.id)
    db.refresh(user)
    out = {"password": not user.pw_hash.startswith("!")}
    if out["password"]:
        user.pw_hash = "!sso"           # oidc.NO_PASSWORD: no password matches it
        user.password_changed_at = now
    if proved:
        user.mailbox_proved_at = now
    for name, table in (("sessions", m.Session), ("challenges", m.MfaChallenge),
                        ("second factor", m.UserMfa), ("sign-on links", m.SsoIdentity)):
        out[name] = db.query(table).filter(table.user_id == user.id).delete()
    out["api tokens"] = db.query(m.ApiToken).filter(
        m.ApiToken.created_by == user.id, m.ApiToken.revoked_at.is_(None)
    ).update({"revoked_at": now}, synchronize_session=False)
    out["invitations"] = db.query(m.Invite).filter(
        m.Invite.created_by == user.id, m.Invite.used_at.is_(None)
    ).delete()
    db.flush()
    return out


def revoke_tokens_of(db: DbSession, org_id: str, user_id: str) -> int:
    """Revoke the API tokens this person made in the workspace's projects, since they
    have seen them, and delete their unused invitations to it, since the links
    would let them back in (with the caller's commit). Unused invitations to the
    workspace that name their address go too, whoever sent them: an owner can send a
    new one. Only owners make either, so this runs when somebody leaves or stops
    being an owner."""
    hold_user(db, user_id)
    db.query(m.Invite).filter(
        m.Invite.org_id == org_id, m.Invite.used_at.is_(None),
        m.Invite.email.in_(select(m.User.email).where(m.User.id == user_id))
    ).delete(synchronize_session=False)
    db.query(m.Invite).filter(m.Invite.org_id == org_id, m.Invite.created_by == user_id,
                              m.Invite.used_at.is_(None)).delete(synchronize_session=False)
    return db.query(m.ApiToken).filter(
        m.ApiToken.created_by == user_id, m.ApiToken.revoked_at.is_(None),
        m.ApiToken.project_id.in_(select(m.Project.id).where(m.Project.org_id == org_id))
    ).update({"revoked_at": m.utcnow()}, synchronize_session=False)


def still_owner(request: Request, db: DbSession, org_id: str, user_id: str) -> None:
    """Refuse (403) when this person stopped being an owner, or the session ended,
    since the request began. Call it after adding a token or an invitation and
    before the commit: a removal or reset either waits for that commit and takes the
    new row too, or came first and is seen here."""
    hold_user(db, user_id)
    _owner_or_403(request, db, org_id, user_id)


def owner_now(request: Request, db: DbSession, org_id: str, user_id: str) -> None:
    """The same for a change to somebody's membership or role: call it first, before
    anything about the members is read. It holds the workspace until the commit."""
    hold_org(db, org_id)
    _owner_or_403(request, db, org_id, user_id)


def _owner_or_403(request: Request, db: DbSession, org_id: str, user_id: str) -> None:
    raw = get_cookie(request, SESSION_COOKIE)
    role = db.scalar(select(m.Membership.role).where(
        m.Membership.org_id == org_id, m.Membership.user_id == user_id))
    if role != "owner" or not raw or db.scalar(select(m.Session.id_hash).where(
            m.Session.id_hash == sha256_hex(raw))) is None:
        db.rollback()
        raise HTTPException(403, "only an organisation owner can do this")


def require_user(request: Request, user: Optional[m.User] = Depends(current_user)) -> m.User:
    if user is None:
        nxt = request.url.path + (("?" + request.url.query) if request.url.query else "")
        if getattr(request.state, "sso_email", ""):   # session_row ended it for this
            raise SsoRequired(request.state.sso_email,
                              nxt if request.method in SAFE_METHODS else "/")
        raise LoginRedirect(nxt)
    return user


def needs_sso(db: DbSession, email: str, sso_org_id: Optional[str] = None) -> bool:
    """True when a workspace requires its own SSO for this email and the sign-in
    is not from it (``sso_org_id``: the workspace whose SSO it came from)."""
    from .oidc import enforced_org
    org_id = enforced_org(db, email)
    return org_id is not None and org_id != sso_org_id


def refuse_without_sso(db: DbSession, email: str, nxt: str = "/") -> None:
    """Send a person who must use SSO there. A route that signs someone in calls
    this with the email it acts on before it creates, uses up or changes
    anything; ``start_session`` refuses the session whether it does or not."""
    if needs_sso(db, email):
        raise SsoRequired(email, nxt)


PASSWORD_METHODS = ("password", "invite")   # sign-ins that rest on the account's password


def password_holds(db: DbSession, user: m.User, checked: str) -> bool:
    """True while ``checked``, the hash a sign-in verified a moment ago, is still the
    account's. Writes it back to itself on purpose: the write keeps a reset
    (keep_only_the_mailbox) out until the caller commits, on SQLite too, which has no
    row locks. False: the reset came first, and the caller must roll back."""
    return not checked.startswith("!") and db.query(m.User).filter(
        m.User.id == user.id, m.User.pw_hash == checked
    ).update({"pw_hash": checked}, synchronize_session=False) == 1


def start_session(request: Request, db: DbSession, user: m.User, resp, *,
                  method: str = "password", checked: Optional[str] = None,
                  mfa: bool = False, sso_org_id: Optional[str] = None,
                  sso_refresh_enc: Optional[str] = None,
                  until: Optional[dt.datetime] = None) -> None:
    """Sign ``user`` in: the one place a session is made. SsoRequired, and no
    session, when a workspace requires its own SSO and this is not it. The
    session ends at the earliest of the server's and the workspace's limits,
    a day for SAML, and ``until``. ``checked``: the password hash the sign-in
    verified; a password changed or removed since then refuses the session."""
    if needs_sso(db, user.email, sso_org_id if method in SSO_METHODS else None):
        raise SsoRequired(user.email)
    if method in PASSWORD_METHODS and not password_holds(db, user, checked or user.pw_hash):
        db.rollback()
        raise HTTPException(401, "This account's password was changed or removed a moment ago. "
                                 "Sign in again.")
    old = get_cookie(request, SESSION_COOKIE)
    if old:
        prev = db.get(m.Session, sha256_hex(old))
        if prev is not None:
            db.delete(prev)
    raw = new_secret_token()
    days = request.app.state.settings.session_days
    life = dt.timedelta(days=days)
    _idle, hours, _mfa = policy_limits(db, user.id)
    if hours:
        life = min(life, dt.timedelta(hours=hours))
    now = m.utcnow()
    if method == "saml":
        life = min(life, SAML_SESSION)
    if until is not None:
        life = max(min(life, until - now), dt.timedelta(0))
    db.add(m.Session(id_hash=sha256_hex(raw), user_id=user.id, expires_at=now + life,
                     created_at=now, last_seen_at=now, ip=client_ip(request),
                     user_agent=request.headers.get("user-agent", "")[:200],
                     method=method[:12], mfa=mfa, sso_org_id=sso_org_id,
                     sso_checked_at=now if sso_org_id else None,
                     sso_refresh_enc=sso_refresh_enc))
    db.commit()
    request.state.hotato_session = False   # the cookie changes with this response
    set_cookie(request, resp, SESSION_COOKIE, raw, max_age=int(life.total_seconds()))


def safe_next(nxt: Optional[str]) -> str:
    # Check the path before parsing: malformed authorities can raise ValueError.
    return nxt if nxt and is_local_path(nxt) else "/"


# --------------------------------------------------------------------- CSRF

def csrf_binding(request: Request) -> str:
    return (getattr(request.state, "rotated_session", "") or get_cookie(request, SESSION_COOKIE)
            or get_cookie(request, ANON_COOKIE))


def _origin_of(url: str) -> str:
    p = urlparse(url)
    return f"{p.scheme}://{p.netloc}".lower() if p.scheme and p.netloc else ""


def same_origin(request: Request, origin: str) -> bool:
    """A form post's Origin names this server: the Host it was sent to (local and
    self-hosted use), or exactly the origin of HOTATO_CLOUD_PUBLIC_URL (behind an
    edge proxy, where Host is the upstream's own name). No wildcards."""
    scheme = request.url.scheme
    if (request.app.state.settings.trust_proxy
            and request.headers.get("x-forwarded-proto", "").lower() == "https"):
        scheme = "https"
    origin = origin.strip().lower()
    if origin == f"{scheme}://{request.headers.get('host', '')}".lower():
        return True
    public = _origin_of(request.app.state.settings.public_url)
    return bool(public) and origin == public


def csrf_guard(request: Request, csrf_token: str = Form("")) -> None:
    origin = request.headers.get("origin")
    if origin is not None and not same_origin(request, origin):
        raise HTTPException(403, "cross-origin form post refused: behind a TLS proxy, set "
                                 "HOTATO_CLOUD_PUBLIC_URL or HOTATO_CLOUD_TRUST_PROXY")
    if not request.app.state.vault.csrf_ok(csrf_binding(request), csrf_token):
        raise HTTPException(403, "CSRF check failed: reload the page and try again")


# ----------------------------------------------------------------- throttle

def throttled(db: DbSession, key: str, limit: int, minutes: int) -> bool:
    since = m.utcnow() - dt.timedelta(minutes=minutes)
    return db.scalar(select(m.LoginAttempt.id).where(
        m.LoginAttempt.key == key, m.LoginAttempt.at > since).offset(limit - 1).limit(1)) is not None


def note_attempt(db: DbSession, key: str) -> None:
    db.add(m.LoginAttempt(key=key))
    old = m.utcnow() - dt.timedelta(days=2)
    expired = select(m.LoginAttempt.id).where(m.LoginAttempt.at < old).limit(100)
    db.query(m.LoginAttempt).filter(m.LoginAttempt.id.in_(expired)).delete(synchronize_session=False)
    db.commit()


# ------------------------------------------------------------ tenant access

class ProjectCtx:
    def __init__(self, project: m.Project, org: m.Org, role: str):
        self.project, self.org, self.role = project, org, role

    @property
    def is_owner(self) -> bool:
        return self.role == "owner"

    @property
    def can_run(self) -> bool:
        """Owners and members start work (a console test run); viewers only read."""
        return self.role in RUN_ROLES


def project_ctx(pid: str, request: Request, user: m.User = Depends(require_user),
                db: DbSession = Depends(get_db)) -> ProjectCtx:
    """The ONLY way a page reaches a project: the row must be reachable through
    one of the caller's memberships, else 404 (never 403, so ids do not leak).
    A per-project role (ProjectRole) overrides a non-owner's workspace role;
    ``none`` hides the project like any other that is not yours."""
    row = db.execute(
        select(m.Project, m.Org, m.Membership.role)
        .join(m.Org, m.Org.id == m.Project.org_id)
        .join(m.Membership, m.Membership.org_id == m.Org.id)
        .where(m.Project.id == pid, m.Membership.user_id == user.id)).first()
    if row is None:
        raise HTTPException(404, "not found")
    project, org, role = row
    role = effective_role(db, project.id, user.id, role)
    if role == "none":
        raise HTTPException(404, "not found")
    ensure_not_deleting(org, project)
    return ProjectCtx(project, org, role)


def effective_role(db: DbSession, project_id: str, user_id: str, org_role: str) -> str:
    if org_role == "owner":
        return org_role
    pr = db.scalar(select(m.ProjectRole.role).where(m.ProjectRole.project_id == project_id,
                                                    m.ProjectRole.user_id == user_id))
    return pr or org_role


def ensure_not_deleting(org: Optional[m.Org], project: Optional[m.Project] = None) -> None:
    """A workspace or project an owner asked to delete answers 423 until the
    daily job removes it; an owner cancels on the workspace Security page."""
    for row, what in ((org, "workspace"), (project, "project")):
        if row is not None and row.delete_after is not None:
            raise HTTPException(423, f"This {what} is scheduled for deletion on "
                                     f"{row.delete_after:%Y-%m-%d %H:%M} UTC. A workspace "
                                     "owner can cancel that on the Security page.")


def owner_ctx(ctx: ProjectCtx = Depends(project_ctx)) -> ProjectCtx:
    if not ctx.is_owner:
        raise HTTPException(403, "only an organisation owner can do this")
    return ctx


def member_ctx(ctx: ProjectCtx = Depends(project_ctx)) -> ProjectCtx:
    if not ctx.can_run:
        raise HTTPException(403, "a viewer can read this project but not start runs")
    return ctx


def user_projects(db: DbSession, user: m.User):
    """(project, org, effective role) of every project the account can open."""
    rows = db.execute(
        select(m.Project, m.Org, m.Membership.role)
        .join(m.Org, m.Org.id == m.Project.org_id)
        .join(m.Membership, m.Membership.org_id == m.Org.id)
        .where(m.Membership.user_id == user.id)
        .order_by(m.Org.name, m.Project.name)).all()
    over = dict(db.execute(select(m.ProjectRole.project_id, m.ProjectRole.role)
                           .where(m.ProjectRole.user_id == user.id)).all())
    out = []
    for p, o, role in rows:
        eff = role if role == "owner" else over.get(p.id, role)
        if eff != "none":
            out.append((p, o, eff))
    return out


def bearer(request: Request) -> str:
    auth = request.headers.get("authorization", "")
    return auth[7:].strip() if auth.lower().startswith("bearer ") else ""


def check_token(request: Request, db: DbSession, raw: str, scope: str) -> m.ApiToken:
    """The live API token ``raw`` names, holding ``scope``; 401/403 otherwise.
    Records when and from where it was last used (at most once a minute)."""
    if not raw:
        raise HTTPException(401, "missing bearer token", headers={"WWW-Authenticate": "Bearer"})
    tok = db.scalar(select(m.ApiToken).where(
        m.ApiToken.token_hash == sha256_hex(raw), m.ApiToken.revoked_at.is_(None)))
    now = m.utcnow()
    if tok is None or (tok.expires_at is not None and tok.expires_at <= now):
        raise HTTPException(401, "invalid, expired or revoked token",
                            headers={"WWW-Authenticate": "Bearer"})
    if scope not in token_scopes(tok):
        raise HTTPException(403, f"this token lacks the {scope} scope")
    ip = client_ip(request)
    if (tok.last_used_at is None or now - tok.last_used_at > dt.timedelta(minutes=1)
            or tok.last_used_ip != ip):
        tok.last_used_at, tok.last_used_ip = now, ip
        db.commit()
    return tok


def token_scopes(tok: m.ApiToken) -> tuple:
    return tuple(x for x in (tok.scopes or "").split(",") if x in TOKEN_SCOPES)


def token_project(request: Request, pid: str, db: DbSession, scope: str = "ingest") -> m.Project:
    """API auth: a bearer token is valid for exactly one project."""
    tok = check_token(request, db, bearer(request), scope)
    if tok.project_id != pid:
        raise HTTPException(404, "not found")
    project = db.get(m.Project, pid)
    if project is None:
        raise HTTPException(404, "not found")
    ensure_not_deleting(db.get(m.Org, project.org_id), project)
    return project


# ---------------------------------------------------------------- rendering

MIN_SPARK_POINTS = 3


def spark(values, width: int = 160, height: int = 36, label: str = "trend") -> Markup:
    """Inline SVG sparkline. Days without a value (None or NaN) are skipped and the
    line runs on through the days that have one: always a single path. Fewer than
    MIN_SPARK_POINTS points draw nothing."""
    pts = [(i, v) for i, v in enumerate(values)
           if v is not None and v == v and abs(v) != float("inf")]
    if len(pts) < MIN_SPARK_POINTS:
        return Markup("")
    lo, hi = min(v for _, v in pts), max(v for _, v in pts)
    span = (hi - lo) or 1.0
    pad = 3
    k = len(pts) - 1   # evenly spaced over the days that have data
    xy = [(f"{pad + (width - 2 * pad) * j / k:.1f}",
           f"{height - pad - (height - 2 * pad) * (v - lo) / span:.1f}")
          for j, (_, v) in enumerate(pts)]
    d = "M" + " L".join(f"{x} {y}" for x, y in xy)
    last = xy[-1]
    desc = f"{label}: from {pts[0][1]:.2f} to {pts[-1][1]:.2f}, range {lo:.2f} to {hi:.2f}"
    return Markup(
        f'<svg class="spark" viewBox="0 0 {width} {height}" width="{width}" height="{height}" '
        f'role="img" aria-label="{Markup.escape(desc)}">'
        f'<path fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round" '
        f'stroke-linecap="round" d="{d}"/>'
        f'<circle cx="{last[0]}" cy="{last[1]}" r="3" fill="currentColor"/></svg>')


def spark_bars(values, width: int = 160, height: int = 36, label: str = "per day") -> Markup:
    """Inline SVG bar sparkline for counts: a day with none has no bar. Fewer than
    MIN_SPARK_POINTS days with calls draw nothing."""
    vals = [v if isinstance(v, (int, float)) and v == v else 0 for v in values]
    if sum(1 for v in vals if v) < MIN_SPARK_POINTS:
        return Markup("")
    hi = max(vals)
    n = len(vals)
    slot = width / n
    bars = "".join(
        f'<rect x="{i * slot + 1:.1f}" y="{height - (height - 2) * v / hi:.1f}" '
        f'width="{max(1.0, slot - 2):.1f}" height="{(height - 2) * v / hi:.1f}" rx="1" '
        f'fill="currentColor"/>' for i, v in enumerate(vals) if v)
    desc = f"{label}: {sum(vals)} in {n} days, at most {hi} in a day"
    return Markup(
        f'<svg class="spark" viewBox="0 0 {width} {height}" width="{width}" height="{height}" '
        f'role="img" aria-label="{Markup.escape(desc)}">{bars}</svg>')


def timeline_svg(tl) -> Markup:
    """The two-track caller/agent timeline of a call: labelled talk-over and
    silence bands, onset and yield markers, a legend (``turns.timeline_svg``;
    presentation attributes only, so it passes the CSP)."""
    from .turns import timeline_svg as _draw
    return _draw(tl)


def fmt_ts(t) -> str:
    return t.strftime("%Y-%m-%d %H:%M") + " UTC" if t else "-"


def fmt_pct(x) -> str:
    return "-" if x is None else f"{x * 100:.0f}%"


def fmt_num(x, nd=2) -> str:
    return "-" if x is None else f"{x:.{nd}f}"


def fmt_dur(s) -> str:
    if s is None:
        return "-"
    s = int(round(s))
    return f"{s // 60}m {s % 60:02d}s" if s >= 60 else f"{s}s"


def safe_href(url: Optional[str]) -> Optional[str]:
    if url and urlparse(url).scheme in ("http", "https"):
        return url
    return None


def render(request: Request, name: str, status_code: int = 200, **ctx) -> HTMLResponse:
    st = request.app.state
    binding = csrf_binding(request)
    fresh_anon = None
    if not binding:
        fresh_anon = new_secret_token()
        binding = fresh_anon
    ctx.setdefault("user", None)
    ctx["csrf"] = st.vault.csrf_token(binding)
    ctx["request"] = request
    html = st.templates.get_template(name).render(**ctx)
    resp = HTMLResponse(html, status_code=status_code)
    if fresh_anon:
        set_cookie(request, resp, ANON_COOKIE, fresh_anon, max_age=86400)
    return resp


def is_local_path(url: str) -> bool:
    """True for a same-origin path: one leading "/" that is not "//" or "/\\", with
    no backslash or control character anywhere (a browser reads those as a host)."""
    if not url or url[0] != "/" or url[:2] in ("//", "/\\"):
        return False
    return not any(ch == "\\" or ord(ch) < 32 or ord(ch) == 127 for ch in url)


def redirect(url: str, status: int = 303) -> RedirectResponse:
    """Redirect within this site. Anything but a same-origin path goes home."""
    target = url.replace("\\", "")
    if is_local_path(url) and not urlparse(target).netloc and not urlparse(target).scheme:
        return RedirectResponse(target, status_code=status)
    return RedirectResponse("/", status_code=status)


def redirect_to_idp(url: str, status: int = 303) -> RedirectResponse:
    """Redirect to the identity provider's authorisation endpoint, an https URL the
    server built from the workspace's own SSO settings, never from a request value."""
    from urllib.parse import urlsplit
    if urlsplit(url).scheme not in ("https", "http"):
        raise ValueError("the authorisation endpoint is not an http(s) URL")
    return RedirectResponse(url, status_code=status)


def pretty_json(v) -> str:
    return json.dumps(v, indent=2, ensure_ascii=False)
