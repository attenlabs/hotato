"""Sign-up and sign-in by emailed link: no password needed.

On /signup a visitor gives an email and an organisation name; on /login an email.
The app emails a one-time link (valid LINK_MINUTES). Opening it shows a confirm
button (a POST, so a mail scanner that fetches the link cannot use it up); the
POST opens the account, with its organisation on Free when plans are on, or signs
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
import os
from email.message import EmailMessage
from typing import Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from sqlalchemy import select, update
from sqlalchemy.orm import Session as DbSession

from .. import monitor as _mon
from . import db as m
from .deps import (
    client_ip,
    csrf_guard,
    get_db,
    note_attempt,
    redirect,
    render,
    safe_next,
    start_session,
    throttled,
)
from .security import new_secret_token, sha256_hex

router = APIRouter()

LINK_MINUTES = 30
# A password hash no argon2 verify accepts: an account opened by email link has no
# password until its owner sets one, so the password form can never sign it in.
NO_PASSWORD = "!email-link"
PER_IP = (10, 60)      # link requests per client address per window (minutes)
PER_EMAIL = (3, 60)    # links per email address per window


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
    n = db.execute(update(m.EmailLink).where(m.EmailLink.id == row.id,
                                             m.EmailLink.used_at.is_(None))
                   .values(used_at=m.utcnow())).rowcount
    db.flush()
    return n == 1


def valid(db: DbSession, raw: str) -> Optional[m.EmailLink]:
    """The unused, unexpired link this token names, else None."""
    if not raw or len(raw) > 200:
        return None
    row = db.scalar(select(m.EmailLink).where(m.EmailLink.token_hash == sha256_hex(raw)))
    if row is None or row.used_at is not None or row.expires_at <= m.utcnow():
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
    if throttled(db, ip_key, *PER_IP) or throttled(db, em_key, *PER_EMAIL):
        raise HTTPException(429, "Too many email links requested. Wait an hour and try again.")
    note_attempt(db, ip_key)
    note_attempt(db, em_key)
    user = db.scalar(select(m.User).where(m.User.email == email))
    if user is not None:
        purpose, subject = "login", "Your hotato sign-in link"
    elif purpose == "signup":
        subject = "Confirm your email to open your hotato workspace"
    else:
        return _sent_page(request, email)  # no account: nothing to send, same answer
    raw = issue(db, email, purpose, org_name, next_path)
    url = f"{_base_url(request)}/auth/email?t={quote(raw)}"
    # a fixed text: nothing the requester typed goes into mail to someone else's address
    what = "open your hotato workspace" if purpose == "signup" else "sign in to hotato"
    body = (f"Open this link to {what}:\n\n{url}\n\n"
            f"It works once, for {LINK_MINUTES} minutes. If you did not ask for it, "
            "ignore this email: nothing happens without the link.\n")
    if not send(st, email, subject, body):
        raise HTTPException(503, "The email could not be sent. Try again in a few minutes.")
    return _sent_page(request, email)


def _need_links(request: Request) -> None:
    if not links_ready(request.app.state.settings):
        raise HTTPException(404, "sign-in by email link is not set up on this server")


@router.post("/signup/email", dependencies=[Depends(csrf_guard)])
def signup_email(request: Request, email: str = Form(""), org_name: str = Form(""),
                 db: DbSession = Depends(get_db)):
    from . import web
    _need_links(request)
    if not web.signup_open(request, db):
        raise HTTPException(403, "signup is closed")
    email, org_name = email.strip().lower()[:320], org_name.strip()[:200]
    if not web._email_ok(email):
        return web.signup_page(request, db, 400, error="Enter a valid email address.")
    if not org_name:
        return web.signup_page(request, db, 400, error="Name your organisation.")
    return _request_link(request, db, email, "signup", org_name=org_name)


@router.post("/login/email", dependencies=[Depends(csrf_guard)])
def login_email(request: Request, email: str = Form(""), next: str = Form("/"),
                db: DbSession = Depends(get_db)):
    from . import web
    _need_links(request)
    email = email.strip().lower()[:320]
    if not web._email_ok(email):
        return render(request, "login.html", 400, next=safe_next(next),
                      error="Enter a valid email address.")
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
    if not claim(db, row):  # one use, whatever happens next; a racing second use loses
        db.rollback()
        return render(request, "error.html", 400, status=400,
                      message="This link was already used. Ask for a new one on the sign-in page.")
    user = db.scalar(select(m.User).where(m.User.email == row.email))
    target = row.next_path or "/"
    if user is None:
        if row.purpose != "signup" or not web.signup_open(request, db):
            db.commit()
            raise HTTPException(403, "signup is closed")
        user = m.User(email=row.email, pw_hash=NO_PASSWORD)
        db.add(user)
        db.flush()
        _org, proj = web.open_self_serve_org(request, db, user, row.org_name or row.email)
        target = f"/p/{proj.id}/"
    resp = redirect(safe_next(target))
    start_session(request, db, user, resp)  # commits the account, the link's use and the session
    return resp
