"""Second factor for password and email-link sign-ins: TOTP (RFC 6238) with
single-use recovery codes.

A sign-in that proved the password (or the emailed link) ends in
``after_first_factor``. When the account has MFA on, or one of its workspaces
requires it (OrgAuthPolicy.require_mfa) and it has none yet, no session is
opened: an MfaChallenge row is (only its hash), a cookie carries the raw token
and /login/mfa asks for the code (or enrols the account first). A Session row
therefore always means a fully signed-in account. SSO sign-ins leave the
second factor to the IdP.
"""

from __future__ import annotations

import datetime as dt
import time
from typing import Optional

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from sqlalchemy.orm import Session as DbSession

from . import audit
from . import db as m
from .deps import (
    PASSWORD_METHODS,
    SESSION_COOKIE,
    client_ip,
    csrf_guard,
    get_cookie,
    get_db,
    keep_only_the_mailbox,
    note_attempt,
    password_holds,
    policy_limits,
    redirect,
    refuse_without_sso,
    render,
    safe_next,
    set_cookie,
    start_session,
    throttled,
)
from .security import (
    new_secret_token,
    recovery_codes,
    recovery_hash,
    sha256_hex,
    totp_match,
    totp_new_secret,
    totp_uri,
)

router = APIRouter()
CHALLENGE_COOKIE = "hotato_mfa"
CHALLENGE_MINUTES = 10
CHALLENGE_TRIES = 5


def enabled(db: DbSession, user_id: str) -> Optional[m.UserMfa]:
    row = db.get(m.UserMfa, user_id)
    return row if row is not None and row.enabled_at is not None else None


def required(db: DbSession, user_id: str) -> bool:
    return policy_limits(db, user_id)[2]


def check_code(request: Request, db: DbSession, row: m.UserMfa, code: str) -> str:
    """"totp", "recovery" or "" when the code is wrong. A TOTP step is used once;
    a recovery code is removed when used. Commits on success."""
    secret = request.app.state.vault.decrypt(row.secret_enc)
    step = totp_match(secret, code, time.time(), after_step=row.last_step or 0)
    if step is not None:
        row.last_step = step
        db.commit()
        return "totp"
    h = recovery_hash(code)
    left = list(row.recovery or [])
    if len("".join(ch for ch in code if ch.isalnum())) == 10 and h in left:
        left.remove(h)
        row.recovery = left
        db.commit()
        return "recovery"
    return ""


def new_recovery(row: m.UserMfa) -> list:
    codes = recovery_codes()
    row.recovery = [recovery_hash(c) for c in codes]
    return codes


def after_first_factor(request: Request, db: DbSession, user: m.User, nxt: str,
                       method: str = "password", checked: Optional[str] = None):
    """Open the session, or send the browser to /login/mfa first. ``checked``: the
    password hash the sign-in verified (deps.password_holds)."""
    refuse_without_sso(db, user.email, safe_next(nxt))
    has = enabled(db, user.id)
    if method == "email" and has is None and user.mailbox_proved_at is None:
        # emailauth.link_use left the account as it was for its second factor, and the
        # factor was turned off since: what it does at a first proof is due now.
        keep_only_the_mailbox(db, user)
    if has is None and not required(db, user.id):
        resp = redirect(safe_next(nxt))
        start_session(request, db, user, resp, method=method, checked=checked)
        return resp
    checked = (checked or user.pw_hash) if method in PASSWORD_METHODS else None
    if checked and not password_holds(db, user, checked):
        db.rollback()
        return redirect("/login")
    raw = new_secret_token()
    db.query(m.MfaChallenge).filter(m.MfaChallenge.expires_at < m.utcnow()).delete()
    enrol = None
    if has is None:
        enrol = request.app.state.vault.encrypt(totp_new_secret())
    db.add(m.MfaChallenge(id_hash=sha256_hex(raw), user_id=user.id, method=method[:12],
                          next_path=safe_next(nxt)[:500], enrol_secret_enc=enrol,
                          checked=sha256_hex(checked) if checked else None,
                          expires_at=m.utcnow() + dt.timedelta(minutes=CHALLENGE_MINUTES)))
    db.commit()
    resp = redirect("/login/mfa")
    set_cookie(request, resp, CHALLENGE_COOKIE, raw, max_age=CHALLENGE_MINUTES * 60)
    return resp


def _challenge(request: Request, db: DbSession) -> Optional[m.MfaChallenge]:
    raw = get_cookie(request, CHALLENGE_COOKIE)
    if not raw or len(raw) > 200:
        return None
    row = db.get(m.MfaChallenge, sha256_hex(raw))
    if row is None or row.expires_at <= m.utcnow() or row.attempts >= CHALLENGE_TRIES:
        return None
    return row


def _page(request: Request, db: DbSession, ch: m.MfaChallenge, status: int = 200,
          error: Optional[str] = None):
    user = db.get(m.User, ch.user_id)
    enrol = None
    if ch.enrol_secret_enc:
        secret = request.app.state.vault.decrypt(ch.enrol_secret_enc)
        enrol = {"secret": secret, "uri": totp_uri(secret, user.email if user else "")}
    return render(request, "login_mfa.html", status, enrol=enrol, error=error)


@router.get("/login/mfa")
def mfa_page(request: Request, db: DbSession = Depends(get_db)):
    ch = _challenge(request, db)
    if ch is None:
        return redirect("/login")
    return _page(request, db, ch)


@router.post("/login/mfa", dependencies=[Depends(csrf_guard)])
def mfa_submit(request: Request, code: str = Form(""), db: DbSession = Depends(get_db)):
    ch = _challenge(request, db)
    if ch is None:
        return redirect("/login")
    user = db.get(m.User, ch.user_id)
    if user is not None:   # SSO may have become required since the first factor
        refuse_without_sso(db, user.email, safe_next(ch.next_path))
    key = f"mfa:{ch.user_id}"
    if user is None or throttled(db, key, 10, 15):
        return _page(request, db, ch, 429, "Too many codes tried. Wait 15 minutes and sign in again.")
    checked = user.pw_hash if ch.method in PASSWORD_METHODS else None
    if checked and sha256_hex(checked) != ch.checked:   # reset since the password was checked
        db.delete(ch)
        db.commit()
        return redirect("/login")
    codes = None
    if ch.enrol_secret_enc:
        secret = request.app.state.vault.decrypt(ch.enrol_secret_enc)
        step = totp_match(secret, code, time.time())
        ok = step is not None
        if ok:
            if checked and not password_holds(db, user, checked):
                db.rollback()
                return redirect("/login")
            row = db.get(m.UserMfa, user.id) or m.UserMfa(user_id=user.id, secret_enc="")
            row.secret_enc, row.enabled_at = ch.enrol_secret_enc, m.utcnow()
            row.last_step = step
            db.add(row)
            codes = new_recovery(row)
            db.commit()
    else:
        row = enabled(db, user.id)
        ok = bool(row is not None and check_code(request, db, row, code))
    if not ok:
        ch.attempts += 1
        db.commit()
        note_attempt(db, key)
        audit.record(db, audit.user_org_ids(db, user.id), "auth.sign_in_failed",
                     actor_kind="anonymous", actor_id=user.id, actor_label=user.email,
                     target={"method": "mfa", "reason": "bad_code"}, status=401,
                     ip=client_ip(request), user_agent=request.headers.get("user-agent", ""))
        return _page(request, db, ch, 401, "That code is wrong or was already used.")
    nxt, method = ch.next_path, ch.method
    if method == "email" and user.mailbox_proved_at is None:
        user.mailbox_proved_at = m.utcnow()   # the link and the account's own second factor
    db.delete(ch)
    db.commit()
    if codes:
        resp = render(request, "mfa_codes.html", codes=codes, next=safe_next(nxt), enrolled=True)
    else:
        resp = redirect(safe_next(nxt))
    start_session(request, db, user, resp, method=method, checked=checked, mfa=True)
    resp.delete_cookie(CHALLENGE_COOKIE, path="/")
    if codes:
        audit.record(db, audit.user_org_ids(db, user.id), "account.mfa_enabled",
                     actor_kind="user", actor_id=user.id, actor_label=user.email,
                     ip=client_ip(request), user_agent=request.headers.get("user-agent", ""))
    return resp


# ------------------------------------------------------- account MFA settings

def current_session_hash(request: Request) -> str:
    raw = get_cookie(request, SESSION_COOKIE)
    return sha256_hex(raw) if raw else ""


def setup(request: Request, db: DbSession, user: m.User) -> dict:
    """Start (or restart) enrolment: a new secret waits for its first code."""
    if enabled(db, user.id) is not None:
        raise HTTPException(409, "MFA is already on. Turn it off first to change the app.")
    secret = totp_new_secret()
    row = db.get(m.UserMfa, user.id) or m.UserMfa(user_id=user.id, secret_enc="")
    row.secret_enc, row.enabled_at, row.recovery, row.last_step = (
        request.app.state.vault.encrypt(secret), None, [], 0)
    db.add(row)
    db.commit()
    return {"secret": secret, "uri": totp_uri(secret, user.email)}


def confirm(request: Request, db: DbSession, user: m.User, code: str) -> Optional[list]:
    """Turn MFA on with the first code; the recovery codes, or None if wrong.
    The current session counts as having passed the second factor."""
    row = db.get(m.UserMfa, user.id)
    if row is None or row.enabled_at is not None:
        return None
    step = totp_match(request.app.state.vault.decrypt(row.secret_enc), code, time.time())
    if step is None:
        return None
    row.enabled_at, row.last_step = m.utcnow(), step
    codes = new_recovery(row)
    s = db.get(m.Session, current_session_hash(request))
    if s is not None:
        s.mfa = True
    db.commit()
    return codes
