"""Sign-up and sign-in by emailed link: no password needed.

On /signup a visitor gives an email and an organisation name; on /login an email.
The app emails a one-time link (valid LINK_MINUTES). Opening it shows a confirm
button (a POST, so a mail scanner that fetches the link cannot use it up); the
POST opens the account, with its organisation, or signs
the account in.

Nothing reveals whether an email has an account: every request answers with the
same "check your email" page. A sign-up request for an email that already has an
account gets a sign-in link instead.

Mail goes through the SMTP relay (``HOTATO_SMTP_*``, always STARTTLS), or into
``HOTATO_CLOUD_MAIL_OUTBOX`` (one ``.eml`` file per message) for local runs and
tests. The relay also needs ``HOTATO_CLOUD_PUBLIC_URL``. Without these the email
forms are hidden and the request routes answer 404.
"""

from __future__ import annotations

import datetime as dt
import hmac
import json
import logging
import os
from email.message import EmailMessage
from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from sqlalchemy import func, select, text, update
from sqlalchemy.orm import Session as DbSession
from starlette.background import BackgroundTask

from .. import monitor as _mon
from . import db as m
from .deps import (
    client_ip,
    csrf_guard,
    get_db,
    keep_only_the_mailbox,
    refuse_without_sso,
    render,
    safe_next,
)
from .security import ODD_EMAIL, new_secret_token, odd_local_part, sha256_hex

router = APIRouter()

LINK_MINUTES = 30
# A password hash no argon2 verify accepts: an account opened by email link has no
# password until its owner sets one, so the password form can never sign it in.
NO_PASSWORD = "!email-link"
PER_IP = (10, 60)      # link requests per client address per window (minutes)
PER_EMAIL = (3, 60)    # links per email address per window
# Every link request counts here too; the whole server sends at most
# settings.link_max_per_hour (HOTATO_CLOUD_LINK_MAX_PER_HOUR) an hour.
GLOBAL_KEY = "link-all"
CAP_ALERT_KEY = "link-cap-alerted"   # one alert per hour while the cap holds
_LOCK_ID = 0x686F7461746F            # pg advisory lock id of the link limiter

log = logging.getLogger(__name__)


def _alert(kind: str, detail: str) -> None:
    """The hosted alert contract (autopilot RUNBOOK): one JSON line on stdout with
    hotato_alert at WARNING or above, which Cloud Logging reads as jsonPayload."""
    print(json.dumps({"hotato_alert": kind, "severity": "ERROR", "detail": detail}), flush=True)
    log.error("%s: %s", kind, detail)


def _since(db: DbSession, key: str, minutes: int) -> int:
    since = m.utcnow() - dt.timedelta(minutes=minutes)
    return db.scalar(select(func.count()).select_from(m.LoginAttempt).where(
        m.LoginAttempt.key == key, m.LoginAttempt.at > since)) or 0


def admit(db: DbSession, settings, ip_key: str, em_key: str) -> str:
    """Check and record one link request against the per-address, per-email and
    server-wide limits in a single transaction: "ok", "throttled" or "cap".

    The rows go in first and are counted after, under a lock (a Postgres advisory
    lock; on SQLite the first INSERT takes the database write lock), so two racing
    requests can never both take the last slot. A refused request records nothing."""
    db.commit()  # end any read transaction the route opened, so the lock starts clean
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _LOCK_ID})
    for key in (ip_key, em_key, GLOBAL_KEY):
        db.add(m.LoginAttempt(key=key))
    db.flush()
    verdict = "ok"
    if _since(db, ip_key, PER_IP[1]) > PER_IP[0] or _since(db, em_key, PER_EMAIL[1]) > PER_EMAIL[0]:
        verdict = "throttled"
    elif _since(db, GLOBAL_KEY, 60) > settings.link_max_per_hour:
        verdict = "cap"
    if verdict == "ok":
        db.query(m.LoginAttempt).filter(
            m.LoginAttempt.at < m.utcnow() - dt.timedelta(days=2)).delete()
        db.commit()
        return verdict
    db.rollback()
    if verdict == "cap":
        if db.get_bind().dialect.name == "postgresql":
            db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _LOCK_ID})
        first = _since(db, CAP_ALERT_KEY, 60) == 0
        if first:
            db.add(m.LoginAttempt(key=CAP_ALERT_KEY))
        db.commit()
        if first:
            _alert("link_email_cap", f"sign-in link emails reached the cap of "
                   f"{settings.link_max_per_hour} an hour; further requests send nothing "
                   "until the hour rolls over (HOTATO_CLOUD_LINK_MAX_PER_HOUR)")
    return verdict


def links_ready(settings) -> bool:
    """True when the app can deliver a link: an outbox directory (local runs), or an SMTP
    relay plus HOTATO_CLOUD_PUBLIC_URL (links are never built from a request's Host header,
    which a caller could forge to aim a victim's link at another server)."""
    if settings.mail_outbox:
        return True
    if not settings.public_url:
        return False
    try:
        return _mon.SmtpSettings.from_env().configured
    except ValueError:
        return False


def _base_url(request: Request) -> str:
    """HOTATO_CLOUD_PUBLIC_URL; only a local outbox run falls back to the request's address."""
    return request.app.state.settings.public_url or str(request.base_url).rstrip("/")


def send(settings, to: str, subject: str, body: str) -> bool:
    """Deliver one plain-text message; False when it could not be handed over."""
    if settings.mail_outbox:
        os.makedirs(settings.mail_outbox, exist_ok=True)
        msg = EmailMessage()
        msg["To"], msg["Subject"] = to, subject
        msg["From"] = "hotato <no-reply@localhost>"
        msg.set_content(body)
        stamp = m.utcnow().strftime("%Y%m%dT%H%M%S%f")
        path = os.path.join(settings.mail_outbox, f"{stamp}-{sha256_hex(to)[:12]}.eml")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(msg.as_string())
        return True
    try:
        smtp = _mon.SmtpSettings.from_env()
    except ValueError:
        return False
    return _mon.send_email(smtp, [to], subject, body)


def issue(db: DbSession, email: str, purpose: str, org_name: str = "",
          next_path: str = "/") -> str:
    """Store a new link for ``email`` and return its raw token (only its hash is kept)."""
    raw = new_secret_token()
    db.add(m.EmailLink(token_hash=sha256_hex(raw), email=email, purpose=purpose,
                       org_name=org_name[:200], next_path=safe_next(next_path)[:500],
                       expires_at=m.utcnow() + dt.timedelta(minutes=LINK_MINUTES)))
    db.commit()
    return raw


def claim(db: DbSession, row: m.EmailLink) -> bool:
    """Mark the link used, atomically: True for exactly one of two racing requests."""
    now = m.utcnow()
    n = db.execute(update(m.EmailLink).where(m.EmailLink.id == row.id,
                                             m.EmailLink.email == row.email,
                                             m.EmailLink.token_hash == row.token_hash,
                                             m.EmailLink.expires_at > now,
                                             m.EmailLink.used_at.is_(None))
                   .values(used_at=now)).rowcount
    db.flush()
    return n == 1


def valid(db: DbSession, raw: str) -> Optional[m.EmailLink]:
    """The unused, unexpired link this token names, else None."""
    if not raw or len(raw) > 200:
        return None
    digest = sha256_hex(raw)
    row = db.scalar(select(m.EmailLink).where(m.EmailLink.token_hash == digest))
    if (row is None or not hmac.compare_digest(row.token_hash, digest)
            or row.used_at is not None or row.expires_at <= m.utcnow()):
        return None
    return row


def _sent_page(request: Request, email: str):
    return render(request, "link_sent.html", email=email, minutes=LINK_MINUTES)


def _request_link(request: Request, db: DbSession, email: str, purpose: str,
                  org_name: str = "", next_path: str = "/"):
    """Throttle, then email a link when there is someone to send it to. The answer
    is the same page whether or not the email has an account."""
    st = request.app.state.settings
    ip_key = f"link-ip:{client_ip(request)}"
    em_key = "link-em:" + sha256_hex(email)[:40]
    verdict = admit(db, st, ip_key, em_key)
    if verdict == "throttled":
        raise HTTPException(429, "Too many email links requested. Wait an hour and try again.")
    if verdict == "cap":
        return _sent_page(request, email)  # same answer; the alert went to the operator
    # Neither the account lookup nor SMTP latency belongs on the response path.
    response = _sent_page(request, email)
    response.background = BackgroundTask(_deliver_link, request.app.state.sessions, st,
                                         _base_url(request), email, purpose, org_name, next_path)
    return response


def _deliver_link(sessions, st, base_url, email, purpose, org_name, next_path):
    with sessions() as db:
        if db.scalar(select(m.User.id).where(m.User.email == email)) is not None:
            purpose, subject = "login", "Your hotato sign-in link"
        elif purpose == "signup":
            subject = "Confirm your email to open your hotato workspace"
        else:
            return
        raw = issue(db, email, purpose, org_name, next_path)
    url = f"{base_url}/auth/email?t={quote(raw)}"
    # a fixed text: nothing the requester typed goes into mail to someone else's address
    what = "open your hotato workspace" if purpose == "signup" else "sign in to hotato"
    body = (f"Open this link to {what}:\n\n{url}\n\n"
            f"It works once, for {LINK_MINUTES} minutes. If you did not ask for it, "
            "ignore this email: nothing happens without the link.\n")
    if not send(st, email, subject, body):
        # same answer as a sent link: a 503 here would tell an asker this email has an account
        log.error("sign-in link email could not be handed to the relay (%s link)", purpose)


def _need_links(request: Request) -> None:
    if not links_ready(request.app.state.settings):
        raise HTTPException(404, "sign-in by email link is not set up on this server")


@router.post("/signup/email", dependencies=[Depends(csrf_guard)])
def signup_email(request: Request, email: str = Form(""), org_name: str = Form(""),
                 db: DbSession = Depends(get_db)):
    from . import web
    _need_links(request)
    if not web.link_signup_open(request, db):
        raise HTTPException(403, "signup is closed")
    odd = odd_local_part(email)
    email, org_name = email.strip().lower()[:320], org_name.strip()[:200]
    refuse_without_sso(db, email)
    if not web._email_ok(email):
        return web.signup_page(request, db, 400, error="Enter a valid email address.")
    if odd:
        return web.signup_page(request, db, 400, error=ODD_EMAIL)
    if not org_name:
        return web.signup_page(request, db, 400, error="Name your organisation.")
    return _request_link(request, db, email, "signup", org_name=org_name)


@router.post("/login/email", dependencies=[Depends(csrf_guard)])
def login_email(request: Request, email: str = Form(""), next: str = Form("/"),
                db: DbSession = Depends(get_db)):
    from . import web
    _need_links(request)
    email = email.strip().lower()[:320]
    refuse_without_sso(db, email, safe_next(next))
    if not web._email_ok(email):
        return render(request, "login.html", 400, next=safe_next(next),
                      error="Enter a valid email address.", **web._login_landing(request, db))
    return _request_link(request, db, email, "login", next_path=next)


@router.get("/auth/email")
def link_page(request: Request, t: str = "", db: DbSession = Depends(get_db)):
    row = valid(db, t)
    if row is None:
        return render(request, "error.html", 400, status=400,
                      message="This link has expired or was already used. "
                              "Ask for a new one on the sign-in page.")
    return render(request, "link_confirm.html", token=t, link=row)


@router.post("/auth/email", dependencies=[Depends(csrf_guard)])
def link_use(request: Request, t: str = Form(""), db: DbSession = Depends(get_db)):
    from . import web
    row = valid(db, t)
    if row is None:
        return render(request, "error.html", 400, status=400,
                      message="This link has expired or was already used. "
                              "Ask for a new one on the sign-in page.")
    refuse_without_sso(db, row.email, safe_next(row.next_path))   # before the link is used up
    if not claim(db, row):  # one use, whatever happens next; a racing second use loses
        db.rollback()
        return render(request, "error.html", 400, status=400,
                      message="This link was already used. Ask for a new one on the sign-in page.")
    user = db.scalar(select(m.User).where(m.User.email == row.email))
    target = row.next_path or "/"
    if user is None:
        if row.purpose != "signup" or not web.link_signup_open(request, db):
            db.commit()
            raise HTTPException(403, "signup is closed")
        user = m.User(email=row.email, pw_hash=NO_PASSWORD)
        db.add(user)
        db.flush()
        _org, proj = web.open_self_serve_org(request, db, user, row.org_name or row.email)
        target = f"/p/{proj.id}/"
    else:
        proj = None
    from . import mfa
    if user.mailbox_proved_at is None and mfa.enabled(db, user.id) is None:
        # The first proof that this person owns the address. Whoever set the
        # account's password may have been somebody else, and the server cannot tell
        # them from a forgetful owner: the password, every other session and sign-on
        # link, and the tokens and invitations made with the account go, as at a
        # password reset. The person is told, and can set a new password.
        if not user.pw_hash.startswith("!"):
            keep_only_the_mailbox(db, user)
            target = "/account?notice=password-removed"
        user.mailbox_proved_at = user.mailbox_proved_at or m.utcnow()
    # With a second factor nothing is removed, the factor is still asked for, and
    # the mailbox counts as proved only once it passes (mfa.mfa_submit).
    db.commit()  # the account and the link's use, whatever the second factor does
    if proj is not None:  # the demo's failing calls, so the new project has one to pin
        from . import samples
        samples.seed_new_project(request.app.state.settings, db, proj.id)
    return mfa.after_first_factor(request, db, user, target, method="email")
