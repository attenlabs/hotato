"""Browser pages. Every route that touches a project goes through
``deps.project_ctx`` (membership-checked); every POST carries ``csrf_guard``."""

from __future__ import annotations

import datetime as dt
import hmac
import json
import logging
import math
import os
import re
import time
from typing import Optional
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, Response
from fastapi.routing import APIRoute
from sqlalchemy import func, select
from sqlalchemy.orm import Session as DbSession

from . import agents as agents_mod
from . import (
    bounds,
    callview,
    comments,
    connections,
    dashboards,
    jobs,
    monitoring,
    queries,
    repeats,
    schemas,
    simrun,
    testset,
    timing,
    turns,
    upload,
)
from . import db as m
from . import rules as rules_mod
from .account import check_new_password
from .api import _json_body, read_limited
from .deps import (
    ADDRESS_LIMIT,
    ANON_COOKIE,
    PROJECT_ROLES,
    ROLES,
    SESSION_COOKIE,
    TOKEN_SCOPES,
    ProjectCtx,
    bearer,
    check_token,
    client_ip,
    csrf_guard,
    current_user,
    end_demo,
    ensure_not_deleting,
    get_cookie,
    get_db,
    hold_org,
    member_ctx,
    note_attempt,
    owner_ctx,
    owner_now,
    pretty_json,
    project_ctx,
    redirect,
    refuse_without_sso,
    render,
    require_user,
    revoke_sessions,
    revoke_tokens_of,
    rotate_session,
    safe_next,
    session_user,
    set_cookie,
    start_session,
    still_owner,
    throttled,
    token_scopes,
    user_projects,
)
from .security import (
    ODD_EMAIL,
    TOKEN_PREFIX,
    hash_password,
    new_secret_token,
    odd_local_part,
    redact_token_query,
    retell_signature_ok,
    sha256_hex,
    verify_password,
)

router = APIRouter()
_EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,255}\.[^@\s]{2,}$")

EXAMPLE_RULES = [{
    "id": "barge-in-spike",
    "when": {"incident_type": "barge_in", "severity_at_least": "high"},
    "window": {"calls": 20, "min_hits": 3},
    "channels": ["slack"],
    "cooldown_min": 60,
}, {
    "id": "low-score",
    "when": {"metric": "score", "op": "<", "value": 0.5},
    "window": None,
    "channels": ["webhook"],
    "cooldown_min": 30,
}]


# ------------------------------------------------------------- static + health

@router.get("/health")  # Cloud Run reserves /healthz on run.app; external checks use this
@router.get("/healthz")
def healthz(db: DbSession = Depends(get_db)):
    db.execute(select(1))
    return {"ok": True}


_FAVICON = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
            '<rect width="32" height="32" rx="9" fill="#ff5a1f"/></svg>')


@router.get("/favicon.ico", include_in_schema=False)
@router.get("/favicon.svg", include_in_schema=False)
def favicon():
    """The logo square, so a browser's automatic /favicon.ico request is not a 404."""
    return Response(_FAVICON, media_type="image/svg+xml",
                    headers={"Cache-Control": "public, max-age=86400"})


@router.get("/static/hotato.css")
def css(request: Request):
    return PlainTextResponse(request.app.state.css, media_type="text/css",
                             headers={"Cache-Control": "public, max-age=3600"})


@router.get("/static/app.js")
def js(request: Request):
    return PlainTextResponse(request.app.state.js, media_type="application/javascript",
                             headers={"Cache-Control": "public, max-age=3600"})


# ----------------------------------------------------------------- accounts

def _email_ok(email: str) -> bool:
    return bool(_EMAIL.match(email))


def _users_exist(db: DbSession) -> bool:
    return (db.scalar(select(func.count()).select_from(m.User)) or 0) > 0


def _landing(request: Request) -> dict:
    """What the sign-in and sign-up pages say about hotato."""
    return {"free_calls": None}


#: Where the sign-in page sends visitors while sign-up is closed: the CLI's first run.
CLI_QUICKSTART_URL = "https://github.com/attenlabs/hotato#quickstart"


def _login_landing(request: Request, db: DbSession) -> dict:
    """The sign-in page's landing context. While sign-up is closed
    (HOTATO_CLOUD_ALLOW_SIGNUP off, and not a fresh install opening its first
    account) the page offers no account and no free tier: it says invite only
    and points to the CLI quickstart."""
    invite_only = not signup_open(request, db)
    ctx = _landing(request)
    if not request.app.state.settings.allow_signup:
        ctx["free_calls"] = None  # no free tier to offer while sign-up is closed
    return dict(ctx, invite_only=invite_only, cli_quickstart_url=CLI_QUICKSTART_URL)


@router.get("/login")
def login_form(request: Request, next: str = "/", db: DbSession = Depends(get_db)):
    if session_user(request, db):
        resp = redirect(safe_next(next))
    else:
        resp = render(request, "login.html", next=safe_next(next), error=None, **_login_landing(request, db))
    end_demo(request, resp)
    return resp


@router.post("/login", dependencies=[Depends(csrf_guard)])
def login(request: Request, email: str = Form(""), password: str = Form(""),
          next: str = Form("/"), db: DbSession = Depends(get_db)):
    email = email.strip().lower()[:320]
    request.state.sign_in_email = email   # the audit log names a failed sign-in by it
    refuse_without_sso(db, email, safe_next(next))   # before the password is looked at
    ip_key, em_key = f"login-ip:{client_ip(request)}", "login-em:" + sha256_hex(email)[:40]
    if throttled(db, ip_key, *ADDRESS_LIMIT) or throttled(db, em_key, 8, 15):
        return render(request, "login.html", 429, **_login_landing(request, db), next=safe_next(next),
                      error="Too many sign-in attempts. Wait 15 minutes and try again.")
    u = db.scalar(select(m.User).where(m.User.email == email))
    now = m.utcnow()
    checked = u.pw_hash if u else None
    ok = verify_password(checked, password)
    locked = u is not None and u.locked_until is not None and u.locked_until > now
    if locked and ok:
        note_attempt(db, ip_key)
        return render(request, "login.html", 429, **_login_landing(request, db), next=safe_next(next),
                      error="Too many sign-in attempts. Wait a few minutes and try again.")
    if not (u and ok):
        note_attempt(db, ip_key)
        note_attempt(db, em_key)
        if u is not None and not locked:
            lock_after_failure(u, now)
            db.commit()
        return render(request, "login.html", 401, **_login_landing(request, db), next=safe_next(next),
                      error="Email or password is wrong.")
    u.failed_logins, u.locked_until = 0, None
    db.commit()
    from . import mfa
    return mfa.after_first_factor(request, db, u, next, method="password", checked=checked)


LOCK_AFTER = 5          # consecutive wrong passwords before an account lock
LOCK_MAX_MINUTES = 60


def lock_after_failure(u: m.User, now: dt.datetime) -> None:
    """Backoff per account: from the 5th consecutive wrong password the account
    locks for 1, 2, 4 ... minutes, at most an hour; a right password resets it.
    The per-address and per-email throttles above still apply."""
    u.failed_logins = (u.failed_logins or 0) + 1
    if u.failed_logins >= LOCK_AFTER:
        minutes = min(2 ** (u.failed_logins - LOCK_AFTER), LOCK_MAX_MINUTES)
        u.locked_until = now + dt.timedelta(minutes=minutes)


@router.post("/logout", dependencies=[Depends(csrf_guard)])
def logout(request: Request, db: DbSession = Depends(get_db)):
    raw = get_cookie(request, SESSION_COOKIE)
    if raw:
        row = db.get(m.Session, sha256_hex(raw))
        if row:
            db.delete(row)
            db.commit()
    resp = redirect("/login")
    resp.delete_cookie(SESSION_COOKIE, path="/")
    resp.delete_cookie(ANON_COOKIE, path="/")
    return resp


def _create_account(db: DbSession, email: str, password: str):
    u = m.User(email=email, pw_hash=hash_password(password))
    db.add(u)
    db.flush()
    return u


def create_org_with_project(db: DbSession, user: m.User, org_name: str, project_name="Default"):
    org = m.Org(name=org_name)
    db.add(org)
    db.flush()
    db.add(m.Membership(org_id=org.id, user_id=user.id, role="owner"))
    proj = m.Project(org_id=org.id, name=project_name)
    db.add(proj)
    db.flush()
    return org, proj


FIRST_TOKEN_ERROR = ("The first account on this server needs the admin token "
                     "(HOTATO_CLOUD_ADMIN_TOKEN). Paste it below.")


def first_account_rule(request: Request) -> str:
    """How a closed install (HOTATO_CLOUD_ALLOW_SIGNUP off) with no users opens its
    first account. Anyone who can reach /signup could otherwise claim the server.

    - ``token``: an admin token is set (HOTATO_CLOUD_ADMIN_TOKEN); the sign-up
      form must carry it in its ``token`` field (POST only, never the URL).
    - ``open``: no admin token, and the server is explicitly local:
      ``hotato cloud serve`` on a loopback address, or HOTATO_CLOUD_OPEN_FIRST_SIGNUP
      (``open_first_signup``) on. The first visitor creates it.
    - ``closed``: anything else, including any entrypoint other than ``serve``
      (fails closed): use ``hotato cloud admin create-user``."""
    st = request.app.state.settings
    if st.admin_token:
        return "token"
    if getattr(request.app.state, "local_bind", False) or st.open_first_signup:
        return "open"
    return "closed"


def signup_open(request: Request, db: DbSession) -> bool:
    if request.app.state.settings.allow_signup:
        return True
    return not _users_exist(db) and first_account_rule(request) != "closed"


def link_signup_open(request: Request, db: DbSession) -> bool:
    """Sign-up by emailed link: never the token-gated first account of a closed
    install (that one goes through the password form with the token)."""
    if request.app.state.settings.allow_signup:
        return True
    return not _users_exist(db) and first_account_rule(request) == "open"


def first_token_ok(request: Request, db: DbSession, token: str) -> bool:
    """True unless this sign-up is a closed install's first account that needs the
    admin token and ``token`` does not match it (constant-time)."""
    st = request.app.state.settings
    if st.allow_signup or _users_exist(db) or first_account_rule(request) != "token":
        return True
    return hmac.compare_digest((token or "").strip().encode("utf-8", "replace"),
                               st.admin_token.encode())


def password_signup_open(request: Request, db: DbSession) -> bool:
    """The password form opens an account unless self-serve sign-up must prove the
    mailbox first (HOTATO_CLOUD_VERIFY_EMAIL): then only the first account uses it."""
    return not (request.app.state.settings.verify_email and _users_exist(db))


def open_self_serve_org(request: Request, db: DbSession, user: m.User, org_name: str):
    """The new account's organisation and Default project."""
    return create_org_with_project(db, user, org_name)


def signup_page(request: Request, db: DbSession, status: int = 200, **extra):
    from . import emailauth
    st = request.app.state.settings
    first = not _users_exist(db)
    ctx = dict(open=signup_open(request, db), error=None, first=first,
               email_links=emailauth.links_ready(st),
               password_form=password_signup_open(request, db),
               need_token=first and not st.allow_signup and first_account_rule(request) == "token",
               **_landing(request))
    ctx.update(extra)
    return render(request, "signup.html", status, **ctx)


@router.get("/signup")
def signup_form(request: Request, db: DbSession = Depends(get_db)):
    resp = signup_page(request, db)
    end_demo(request, resp)
    return resp


@router.post("/signup", dependencies=[Depends(csrf_guard)])
def signup(request: Request, email: str = Form(""), password: str = Form(""),
           org_name: str = Form(""), token: str = Form(""), db: DbSession = Depends(get_db)):
    if not signup_open(request, db):
        raise HTTPException(403, "signup is closed")
    if not password_signup_open(request, db):
        raise HTTPException(403, "sign up with the emailed link: enter your email on /signup")
    key, odd = f"signup:{client_ip(request)}", odd_local_part(email)
    email, org_name = email.strip().lower()[:320], org_name.strip()[:200]
    refuse_without_sso(db, email)
    err = None
    if throttled(db, key, 10, 60):
        return signup_page(request, db, 429, error="Too many sign-ups from this address. Try again later.")
    elif not first_token_ok(request, db, token):
        note_attempt(db, key)
        return signup_page(request, db, 403, error=FIRST_TOKEN_ERROR)
    elif not _email_ok(email):
        err = "Enter a valid email address."
    elif odd:
        err = ODD_EMAIL
    elif (pw_err := check_new_password(request, password, email)):
        err = pw_err
    elif not org_name:
        err = "Name your organisation."
    elif db.scalar(select(m.User).where(m.User.email == email)):
        err = "That email already has an account. Sign in instead."
    if err:
        note_attempt(db, key)
        return signup_page(request, db, 400, error=err)
    note_attempt(db, key)
    u = _create_account(db, email, password)
    org, proj = open_self_serve_org(request, db, u, org_name)
    resp = redirect(f"/p/{proj.id}/")
    start_session(request, db, u, resp)
    return resp


def _invite(db: DbSession, token: str) -> Optional[m.Invite]:
    """The open invitation this token names. One made before invitations named
    their address (no ``email``) is not valid any more: anyone holding it could
    have opened an account on any address with it."""
    digest = sha256_hex(token)
    inv = db.scalar(select(m.Invite).where(m.Invite.token_hash == digest))
    if (inv is None or not hmac.compare_digest(inv.token_hash, digest) or not inv.email
            or inv.used_at is not None or inv.expires_at <= m.utcnow()):
        return None
    return inv


def _claim_invite(db: DbSession, inv: m.Invite) -> bool:
    """Use the invitation up, in the same transaction as the membership it gives.
    False when somebody else did so since it was read, or it has expired."""
    now = m.utcnow()
    return db.query(m.Invite).filter(
        m.Invite.id == inv.id, m.Invite.email == inv.email, m.Invite.token_hash == inv.token_hash,
        m.Invite.used_at.is_(None), m.Invite.expires_at > now
    ).update({m.Invite.used_at: now}, synchronize_session=False) == 1


INVITE_OTHER = ("This invitation is for another email address. Ask the owner who sent it "
                "for one to your own address.")


@router.get("/invite/{token}")
def invite_page(token: str, request: Request, db: DbSession = Depends(get_db)):
    inv = _invite(db, token)
    org = db.get(m.Org, inv.org_id) if inv else None
    resp = render(request, "invite.html", user=session_user(request, db), invite=inv, org=org,
                  error=None, token=token)
    end_demo(request, resp)
    return resp


@router.post("/invite/{token}", dependencies=[Depends(csrf_guard)])
def invite_accept(token: str, request: Request, email: str = Form(""), password: str = Form(""),
                  db: DbSession = Depends(get_db), user=Depends(current_user)):
    inv = _invite(db, token)
    if inv is None:
        raise HTTPException(404, "this invite link is invalid, used or expired")
    org = db.get(m.Org, inv.org_id)
    new_account = user is None
    if user is not None and user.email != inv.email:
        return render(request, "invite.html", 403, user=user, invite=inv, org=org,
                      error=INVITE_OTHER, token=token)
    if user is None:
        key, odd = f"invite:{client_ip(request)}", odd_local_part(email)
        email = email.strip().lower()[:320]
        refuse_without_sso(db, email)   # before the account is made or the invite used
        err = None
        if throttled(db, key, 10, 60):
            err = "Too many attempts. Try again later."
        elif not _email_ok(email):
            err = "Enter a valid email address."
        elif odd:
            err = ODD_EMAIL
        elif email != inv.email:
            err = INVITE_OTHER
        elif (pw_err := check_new_password(request, password, email)):
            err = pw_err
        elif db.scalar(select(m.User).where(m.User.email == email)):
            # Do the same password work as account creation.
            hash_password(password)
            err = "Could not join with these details. Sign in, then open this link again."
        if err:
            note_attempt(db, key)
            return render(request, "invite.html", 400, user=None, invite=inv, org=org,
                          error=err, token=token)
    hold_org(db, inv.org_id)
    if not _claim_invite(db, inv):  # first, so a second request makes no account
        db.rollback()
        raise HTTPException(404, "this invite link is invalid, used or expired")
    if user is None:
        user = _create_account(db, email, password)
    joining = not db.scalar(select(m.Membership).where(m.Membership.org_id == inv.org_id,
                                                      m.Membership.user_id == user.id))
    if joining:
        db.add(m.Membership(org_id=inv.org_id, user_id=user.id, role=inv.role))
    if joining and not new_account:
        raw, age = rotate_session(request, db, user.id)
    else:
        db.commit()
    first = db.scalar(select(m.Project).where(m.Project.org_id == inv.org_id)
                      .order_by(m.Project.created_at))
    target = f"/p/{first.id}/" if first else "/"
    if new_account:
        from . import mfa
        return mfa.after_first_factor(request, db, user, target, method="invite")
    resp = redirect(target)
    if joining:
        set_cookie(request, resp, SESSION_COOKIE, raw, max_age=age)
    return resp


# --------------------------------------------------------------- home + projects

@router.get("/")
def home(request: Request, user=Depends(require_user), db: DbSession = Depends(get_db)):
    rows = user_projects(db, user)
    if len(rows) == 1 and rows[0][2] != "owner":
        return redirect(f"/p/{rows[0][0].id}/")
    orgs = {}
    for p, o, role in rows:
        orgs.setdefault(o.id, {"org": o, "role": role, "projects": []})["projects"].append(p)
    for mem, o in db.execute(select(m.Membership, m.Org).join(m.Org, m.Org.id == m.Membership.org_id)
                             .where(m.Membership.user_id == user.id)):
        orgs.setdefault(o.id, {"org": o, "role": mem.role, "projects": []})
    return render(request, "home.html", user=user, orgs=list(orgs.values()), projects=rows,
                  error=None)


@router.post("/orgs/{org_id}/projects", dependencies=[Depends(csrf_guard)])
def create_project(org_id: str, name: str = Form(""), user=Depends(require_user),
                   db: DbSession = Depends(get_db)):
    mem = db.scalar(select(m.Membership).where(m.Membership.org_id == org_id,
                                               m.Membership.user_id == user.id))
    if mem is None:
        raise HTTPException(404, "not found")
    if mem.role != "owner":
        raise HTTPException(403, "only an organisation owner can do this")
    name = name.strip()[:200]
    if not name:
        raise HTTPException(400, "name the project")
    p = m.Project(org_id=org_id, name=name)
    db.add(p)
    db.commit()
    return redirect(f"/p/{p.id}/onboarding")


class AgentNamer:
    """``agent_name(id)`` for the templates: the agent's name from its platform
    (read once, on first use, from the app's cached agent lists), else the id
    itself, else a dash for a call with no agent id."""

    def __init__(self, request, db, ctx):
        self.request, self.db, self.ctx, self.names = request, db, ctx, None

    def __call__(self, agent_id) -> str:
        if not agent_id:
            return "-"
        if self.names is None:
            self.names = _agent_names(self.request, self.db, self.ctx)[0]
        return self.names.get(agent_id) or agent_id


def _base(request, ctx: ProjectCtx, user, db, section, **extra):
    return dict(user=user, ctx=ctx, project=ctx.project, org=ctx.org, section=section,
                projects=user_projects(db, user), agent_name=AgentNamer(request, db, ctx),
                **extra)


# ------------------------------------------------------------------- overview

@router.get("/p/{pid}/")
def overview(request: Request, ctx: ProjectCtx = Depends(project_ctx),
             user=Depends(require_user), db: DbSession = Depends(get_db)):
    first = None if request.query_params.get("overview") else dashboards.home_path(db, ctx.project.id)
    if first:    # an owner chose a dashboard as the project's first page
        return redirect(first)
    callview.check_window(db, ctx.project.id, {}, request.app.state.settings.max_scan_rows)
    ov = queries.overview(db, ctx.project.id)
    n_samples = sample_calls(db, ctx)
    # the sample calls are the demo's, not the customer's: they never stand in
    # for a first call of their own
    own_calls = max(0, (ov["total_calls"] or 0) - n_samples)
    if _needs_setup(request, db, ctx, ov, own_calls):
        return render(request, "onboarding.html", **_onboarding_ctx(request, ctx, user, db))
    return render(request, "overview.html", **_base(request, ctx, user, db, "overview", ov=ov,
                                                    n_samples=n_samples, own_calls=own_calls))


# ---------------------------------------------------------------------- calls

def _float_or_none(v: str) -> Optional[float]:
    try:
        f = float(v) if v.strip() else None
    except ValueError:
        return None
    return f if f is None or math.isfinite(f) else None


CALL_FILTER_KEYS = ("agent", "since", "incident_type", "only_incidents", "score_below", "q",
                    "verdict", "tag", "date_from", "date_to", "metric", "metric_op",
                    "metric_value")


def call_filters(agent: str = "", since: str = "7d", incident_type: str = "",
                 only_incidents: str = "", score_below: str = "", q: str = "",
                 verdict: str = "", tag: str = "", date_from: str = "", date_to: str = "",
                 metric: str = "", metric_op: str = ">", metric_value: str = "") -> dict:
    """The calls list's filters, as the list page, its CSV download and the
    bulk actions all read them: ``(search keywords, metric filter, page values)``."""
    verdict = verdict if verdict in callview.VERDICTS else ""
    mf = callview.metric_filter(metric, metric_op, metric_value)
    f = dict(agent=agent, since=since, incident_type=incident_type, only_incidents=only_incidents,
             score_below=score_below, q=q[:200], verdict=verdict, tag=tag, date_from=date_from,
             date_to=date_to, metric=mf[0] if mf else "", metric_op=mf[1] if mf else "",
             metric_value=metric_value.strip()[:30] if mf else "")
    keys = dict(q=q, agent=agent, verdict=verdict, incident_type=incident_type, tag=tag,
                since=since, date_from=date_from, date_to=date_to,
                only_incidents=bool(only_incidents), score_below=_float_or_none(score_below))
    return {"f": f, "keys": keys, "metric_f": mf}


@router.get("/p/{pid}/calls")
def calls(request: Request, page: int = 1, cf: dict = Depends(call_filters),
          ctx: ProjectCtx = Depends(project_ctx), user=Depends(require_user),
          db: DbSession = Depends(get_db)):
    page = max(1, min(page, 10000))
    f = cf["f"]
    callview.check_window(db, ctx.project.id, cf["keys"], request.app.state.settings.max_scan_rows)
    rows, total = callview.search_calls(db, ctx.project.id, page=page, metric_f=cf["metric_f"],
                                        **cf["keys"])
    return render(request, "calls.html", **_base(
        request, ctx, user, db, "calls", rows=rows, total=total, page=page, f=f,
        pages=max(1, -(-total // queries.PAGE)), agents=queries.call_filters(db, ctx.project.id),
        since_options=list(queries.SINCE), qs=urlencode({k: v for k, v in f.items() if v}),
        metrics=callview.metric_options(db, ctx.project.id),
        metric_columns=callview.list_columns(), metric_ops=tuple(callview.METRIC_OPS),
        csv_limit=min(callview.CSV_LIMIT, request.app.state.settings.max_export_rows),
        tags_all=comments.project_tags(db, ctx.project.id),
        tags=comments.call_tags(db, ctx.project.id, [r.id for r in rows]),
        verdict_of=callview.verdict, chips_of=callview.metric_chips,
        notice=request.query_params.get("notice", "")[:300],
        n_samples=sample_calls(db, ctx)))


@router.get("/p/{pid}/calls/export.csv")
def calls_csv(request: Request, cf: dict = Depends(call_filters),
              ctx: ProjectCtx = Depends(project_ctx), db: DbSession = Depends(get_db)):
    """The calls the list's filters match, all of them (not one page), as a CSV
    file. Cells that could run as a spreadsheet formula are quoted as text."""
    import csv
    import io
    import tempfile

    from . import export

    settings = request.app.state.settings
    pid = ctx.project.id
    callview.check_window(db, pid, cf["keys"], settings.max_scan_rows)
    limit = min(callview.CSV_LIMIT, settings.max_export_rows)
    names = _agent_names(request, db, ctx)[0]
    # Spool so even late overflows return 413, not a successful partial CSV.
    out = tempfile.SpooledTemporaryFile(max_size=1024 * 1024)
    budget = bounds.Budget(settings)
    n = 0
    try:
        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\r\n")

        def emit(row):
            buf.seek(0)
            buf.truncate()
            writer.writerow(row)
            data = buf.getvalue().encode("utf-8")
            budget.charge(size=len(data))
            out.write(data)

        emit(callview.CSV_HEAD)
        for rows in callview.csv_batches(db, pid, cf["keys"], cf["metric_f"], limit):
            tags = comments.call_tags(db, pid, [c.id for c in rows])
            for c in rows:
                emit(callview.csv_row(c, tags.get(c.id, []), names.get(c.agent_id or "", ""),
                                      connections.stack_label(c.stack)))
                n += 1
        out.seek(0)
    except BaseException:
        out.close()
        raise
    return export.Download(out, media_type="text/csv; charset=utf-8", headers={
        "Content-Disposition": 'attachment; filename="calls.csv"',
        "Cache-Control": "private, no-store", "X-Rows": str(n), "X-Cut": "0"})


@router.get("/p/{pid}/calls/{call_pk}")
def call_detail(call_pk: str, request: Request, ctx: ProjectCtx = Depends(project_ctx),
                user=Depends(require_user), db: DbSession = Depends(get_db)):
    return _call_page(request, ctx, user, db, _call(db, ctx, call_pk))


def _call(db, ctx, call_pk) -> m.Call:
    c = db.scalar(select(m.Call).where(m.Call.id == call_pk, m.Call.project_id == ctx.project.id))
    if c is None:
        raise HTTPException(404, "not found")
    return c


@router.get("/p/{pid}/calls/{call_pk}/audio")
def call_audio(call_pk: str, request: Request, ctx: ProjectCtx = Depends(project_ctx),
               db: DbSession = Depends(get_db)):
    path = simrun.audio_file(request.app.state.settings, _call(db, ctx, call_pk).audio_path)
    if path is None:
        raise HTTPException(404, "no recording for this call")
    return FileResponse(path, media_type="audio/wav", headers={"Cache-Control": "private, no-store"})


# ---------------------------------------------------------------------- tests

@router.get("/p/{pid}/tests")
def tests(request: Request, page: int = 1, ctx: ProjectCtx = Depends(project_ctx),
          user=Depends(require_user), db: DbSession = Depends(get_db)):
    page = max(1, min(page, 10000))
    q = select(m.TestRun).where(m.TestRun.project_id == ctx.project.id)
    total = db.scalar(select(func.count()).select_from(q.subquery())) or 0
    rows = db.scalars(q.order_by(m.TestRun.started_at.desc()).offset((page - 1) * 50).limit(50)).all()
    sims = {s.test_run_pk: s for s in db.scalars(select(m.SimRun).where(
        m.SimRun.test_run_pk.in_([r.id for r in rows])))} if rows else {}
    # Use one snapshot for both counts, including while a run is still in progress.
    judged = {}
    if sims:
        sc = m.SimCase
        judged = {pk: (passed, total) for pk, passed, total in db.execute(
            select(sc.test_run_pk, func.count().filter(sc.status == "passed"), func.count())
            .where(sc.test_run_pk.in_(sims), sc.status.in_(simrun.CASE_JUDGED))
            .group_by(sc.test_run_pk))}
    return render(request, "tests.html", **_base(
        request, ctx, user, db, "tests", rows=rows, page=page, pages=max(1, -(-total // 50)),
        sims=sims, judged=judged, skipped=jobs.recent(db, ctx.project.id, jobs.SCHEDULE, "skipped")
        if page == 1 else []))


def _run(db, ctx, run_pk) -> m.TestRun:
    r = db.scalar(select(m.TestRun).where(m.TestRun.id == run_pk,
                                          m.TestRun.project_id == ctx.project.id))
    if r is None:
        raise HTTPException(404, "not found")
    return r


@router.get("/p/{pid}/tests/{run_pk}")
def test_run(run_pk: str, request: Request, ctx: ProjectCtx = Depends(project_ctx),
             user=Depends(require_user), db: DbSession = Depends(get_db)):
    r = _run(db, ctx, run_pk)
    cases = db.scalars(select(m.TestCaseRow).where(
        m.TestCaseRow.test_run_pk == r.id, m.TestCaseRow.project_id == ctx.project.id)
        .order_by(m.TestCaseRow.name)).all()
    sim = db.get(m.SimRun, r.id)
    sim_cases = {}
    if sim is not None:
        sim_cases = {s.test_case_pk: s for s in db.scalars(select(m.SimCase).where(
            m.SimCase.test_run_pk == r.id))}
        order = {pk: s.seq for pk, s in sim_cases.items()}
        cases = sorted(cases, key=lambda c: order.get(c.id, 0))
    reasons = {c.id: turns.reason(_verdicts(c)) for c in cases}
    statuses = [s.status for s in sim_cases.values()]
    rep_tests = repeats.tests_of_run(db, r, settings=request.app.state.settings)
    return render(request, "testrun.html", **_base(
        request, ctx, user, db, "tests", run=r, cases=cases, sim=sim, sim_cases=sim_cases,
        rep_tests=rep_tests, rep_summary=repeats.summary(rep_tests),
        reasons=reasons, n_judged=sum(1 for s in statuses if s in simrun.CASE_JUDGED),
        n_completed=statuses.count("completed"),
        run_evals=run_eval_summary(db, ctx, cases, sim_cases)))


def _verdicts(case: m.TestCaseRow) -> list:
    runs = case.runs if isinstance(case.runs, list) else []
    return [v for r in runs if isinstance(r, dict) for v in (r.get("verdicts") or [])]


@router.get("/p/{pid}/tests/{run_pk}/cases/{case_pk}")
def test_case(run_pk: str, case_pk: str, request: Request, ctx: ProjectCtx = Depends(project_ctx),
              user=Depends(require_user), db: DbSession = Depends(get_db)):
    return _case_page(request, ctx, user, db, run_pk, case_pk)


def _case_row(db, ctx, run_pk, case_pk):
    r = _run(db, ctx, run_pk)
    c = db.scalar(select(m.TestCaseRow).where(
        m.TestCaseRow.id == case_pk, m.TestCaseRow.test_run_pk == r.id,
        m.TestCaseRow.project_id == ctx.project.id))
    if c is None:
        raise HTTPException(404, "not found")
    return r, c


def _case_page(request, ctx, user, db, run_pk, case_pk, status=200, **extra):
    r, c = _case_row(db, ctx, run_pk, case_pk)
    sc = db.get(m.SimCase, c.id)
    has_audio = bool(sc and simrun.audio_file(request.app.state.settings, sc.audio_path))
    tl = sc.timeline if sc is not None and isinstance(sc.timeline, dict) else {}
    pin = tl.get("pin") or {}
    selected = turns.timeline_pin(tl) if has_audio else None
    pin_cmd = turns.pin_commands(pin.get("ref"), pin.get("expect"),
                                 onset=selected["at_s"]) if selected else None
    pinned = testset.item_for_case(db, r, c)
    extra.setdefault("testset_error", None)
    return render(request, "case.html", status, **_base(
        request, ctx, user, db, "tests", run=r, case=c, sim_case=sc, has_audio=has_audio,
        reason=turns.reason(_verdicts(c)), pin_cmd=pin_cmd,
        incidents=tl.get("incidents") or [], summary=turns.recording_summary(tl),
        can_pin=bool(selected and ctx.can_run), pinned=pinned,
        pinned_href=testset.source_href(pinned) if pinned else None,
        pinned_cmd=testset.verify_command(pinned) if pinned else None,
        pinned_bundle=bool(pinned and testset.bundle_dir(request.app.state.settings, pinned)),
        panel=eval_panel(db, ctx, "case", c.id, evaluators.for_case(db, ctx.project.id, c, sc)),
        **extra))


# --------------------------------------------------------------------- alerts

def _rules_row(db, ctx):
    return db.get(m.ProjectRules, ctx.project.id)


def _monitor_conns(db, project_id):
    """The saved connections a monitor can pull from: [(provider, label)]."""
    have = set(db.scalars(select(m.Connection.provider).where(
        m.Connection.project_id == project_id,
        m.Connection.provider.in_(monitoring.PROVIDERS))))
    return [(p, connections.PROVIDERS[p]) for p in monitoring.PROVIDERS if p in have]


def _alerts_ctx(request, ctx, user, db, **extra):
    row = _rules_row(db, ctx)
    mon = db.get(m.ProjectMonitor, ctx.project.id)
    saved = monitoring.load_destinations(request.app.state.vault, mon) if mon else {}
    st = mon.state if mon is not None and isinstance(mon.state, dict) else {}
    c = _base(
        request, ctx, user, db, "alerts", text=pretty_json(row.rules if row else []),
        rules=row.rules if row else [], error=None, saved=request.query_params.get("saved"),
        default_rules=([(r["id"], monitor_describe(r)) for r in _mon_defaults()]
                       if row is None else []),
        example=pretty_json(EXAMPLE_RULES), base_url=str(request.base_url).rstrip("/"),
        mon=mon, mon_notes=st.get("notes") or [], schedules=schemas.SCHEDULE_LABELS,
        mon_conns=_monitor_conns(db, ctx.project.id), monitor_error=None,
        monitor_saved=request.query_params.get("monitor_saved"),
        dest_fields=schemas.DESTINATION_FIELDS, dest_set={k: bool(saved.get(k)) for k, _ in
                                                         schemas.DESTINATION_FIELDS},
        email_to=", ".join(saved.get("email_to") or []), smtp_ready=monitoring.smtp_ready(),
        dest_error=None, dest_saved=request.query_params.get("dest_saved"),
        webhook_signed=bool(saved.get("webhook_secret")), new_webhook_secret=None,
        channels=schemas.CHANNELS)
    c.update(rule_form_ctx())
    names, choices = _agent_names(request, db, ctx)
    c.update(agent_choices=choices, rule_rows=[
        (r, rules_mod.sentence(r, metric_label, names, when_only=True),
         ", ".join(rules_mod.agent_label(a, names) for a in r.get("agents") or []) or "every agent")
        for r in c["rules"]])
    kind = (extra.get("rule_v") or {}).get("kind") or request.query_params.get("kind") or "metric"
    c["rule_kind"] = kind if kind in ("metric", "incident", "trend") else "metric"
    bounds.check_rows(db, select(m.Call.ts).where(m.Call.project_id == ctx.project.id),
                      request.app.state.settings.max_scan_rows, "alert history")
    c.update(_alert_history_ctx(db, ctx, mon), tested=request.query_params.get("tested"))
    c.update(extra)
    return c


# ---- alerts: history, fired count, test alert, metric names (field E, gap 10/17)

FAULT_NAMES = timing.FAULT_NAMES
METRIC_LABELS = {
    "score": "Call score", "incident_count": "Faults found", "critical_count": "Critical faults",
    "warning_count": "Warning faults", "duration_s": "Call length (s)",
    "dead_air_s": "Longest dead air (s)", "latency_gap_s": "Longest slow reply or dead air (s)",
    "talk_over_s": "Longest talk-over (s)",
    # the timing metrics (cloud/timing.py, spec "Shared design decisions"); a rule can pick
    # one once the core monitor evaluates it (monitor.METRICS lists it)
    "reply_p50_s": "Reply time P50 (s)", "reply_p95_s": "Reply time P95 (s)",
    "reply_max_s": "Slowest reply (s)", "talk_over_rate": "Talk-over per call minute (s)",
}
TEST_ALERT_KEEP = 5
HISTORY_ROWS = 30


def _mon_defaults() -> list:
    from .. import monitor as _mon
    return _mon.default_rules()


def monitor_describe(rule: dict) -> str:
    from .. import monitor as _mon
    return _mon._describe_hit(rule, {})


def metric_label(name: str) -> str:
    return METRIC_LABELS.get(name, name.replace("_", " "))


def read_alert_history(db, project_id: str, limit: int = HISTORY_ROWS):
    """(history rows, fired total) for a project: the ONE place the alert page
    reads what monitoring recorded. Today that is each call's ``alerts_fired`` rule
    ids (no delivery status, no resolves). When builder A's monitoring.alert_log() /
    alerts_fired() (AlertEvent rows with a delivered flag and FIRING/RESOLVED) is
    merged, replace this function's body with those reads; the template needs only
    the keys below ("state" and "delivered" are shown when present)."""
    rows = db.execute(select(m.Call.id, m.Call.call_id, m.Call.agent_id, m.Call.stack,
                             m.Call.scored_at, m.Call.alerts_fired)
                      .where(m.Call.project_id == project_id)
                      .order_by(m.Call.scored_at.desc()).execution_options(yield_per=100))
    history, total = [], 0
    for pk, call_id, agent, stack, at, fired in rows:
        rules = [str(r) for r in (fired if isinstance(fired, list) else [])]
        total += len(rules)
        for rid in rules:
            if len(history) < limit:
                history.append({"pk": pk, "call_id": call_id, "agent": agent, "stack": stack,
                                "at": at, "rule": rid, "state": "FIRING", "delivered": None})
    return history, total


def _alert_history_ctx(db, ctx, mon) -> dict:
    history, total = read_alert_history(db, ctx.project.id)
    st = mon.state if mon is not None and isinstance(mon.state, dict) else {}
    return {"history": history, "fired_total": total,
            "test_alerts": list(reversed(st.get("alert_tests") or [])),
            "metric_label": metric_label, "fault_names": FAULT_NAMES,
            "tested": None}


@router.post("/p/{pid}/alerts/test", dependencies=[Depends(csrf_guard)])
def alert_test(request: Request, ctx: ProjectCtx = Depends(owner_ctx),
               user=Depends(require_user), db: DbSession = Depends(get_db)):
    """Send one clearly marked test alert to every channel the project has saved
    (not PagerDuty, which pages a person), so a destination is proven before a
    real fault needs it. The outcome per channel is recorded on the page."""
    if throttled(db, f"alert-test:{ctx.project.id}", 6, 10):
        raise HTTPException(429, "Six test alerts in ten minutes is the most; wait a little.")
    note_attempt(db, f"alert-test:{ctx.project.id}")
    from .. import monitor as _mon
    row = _monitor_row(db, ctx.project.id)
    dest, _refused = monitoring.build_destinations(request.app.state.settings,
                                                   monitoring.load_destinations(
                                                       request.app.state.vault, row))
    channels = [c for c in schemas.CHANNELS if c != "pagerduty" and dest.configured(c)]
    rule = {"id": "test-alert", "when": {"metric": "score", "op": "<", "value": 50.0},
            "window": None, "channels": channels, "cooldown_min": 0.0}
    event = {"call_id": "test-call", "stack": "hotato", "agent_id": "Test agent", "score": 0.0,
             "started_at": None, "duration_s": 60.0, "alerts_fired": [], "scored_at": None,
             "incidents": [{"type": "talk-over", "severity": "critical", "at_s": 12.4,
                            "detail": "This is a test alert from hotato; no call was scored."}]}
    link = f"{_public_base(request)}/p/{ctx.project.id}/alerts"
    sent, failed = [], []
    for ch in channels:
        try:
            if ch == "webhook":   # the JSON webhook carries test:true and the marker in its text
                from .. import notify as _notify
                payload = _notify.build_payload(
                    kind="monitor-alert",
                    text="[TEST] hotato monitor: this is a test alert, no call was scored",
                    counts={"incidents": 1}, artifacts={"report": link}, rule_id=rule["id"],
                    call_id=event["call_id"], stack=event["stack"], agent_id=event["agent_id"],
                    score=event["score"], started_at=None, incidents=event["incidents"],
                    test=True)
                ok = dest.post(dest.webhook_url, payload, secrets=dest.webhook_secrets)
            else:
                ok = _mon._send_channel(dest, ch, rule, event, link, prefix="[TEST] ")
        except Exception:  # noqa: BLE001 - one broken channel never hides the others
            ok = False
        (sent if ok else failed).append(ch)
    st = dict(row.state) if isinstance(row.state, dict) else {}
    st["alert_tests"] = (list(st.get("alert_tests") or []) + [{
        "at": m.utcnow().strftime("%Y-%m-%d %H:%M UTC"), "sent": sent, "failed": failed,
        "none": not channels}])[-TEST_ALERT_KEEP:]
    row.state = json.loads(json.dumps(st))
    row.updated_at, row.updated_by = m.utcnow(), user.id
    db.commit()
    return redirect(f"/p/{ctx.project.id}/alerts?tested=1#history")


@router.get("/p/{pid}/alerts")
def alerts(request: Request, ctx: ProjectCtx = Depends(project_ctx),
           user=Depends(require_user), db: DbSession = Depends(get_db)):
    return render(request, "alerts.html", **_alerts_ctx(request, ctx, user, db))


@router.post("/p/{pid}/alerts", dependencies=[Depends(csrf_guard)])
def alerts_save(request: Request, rules_json: str = Form(""),
                ctx: ProjectCtx = Depends(member_ctx), user=Depends(require_user),
                db: DbSession = Depends(get_db)):
    err, rules = None, None
    if len(rules_json) > 200_000:
        err = "The rules are larger than 200 KB."
    else:
        try:
            rules = schemas.validate_rules(json.loads(rules_json or "[]"))
        except json.JSONDecodeError as exc:
            err = f"That is not valid JSON: {exc.msg} (line {exc.lineno})."
        except schemas.SchemaError as exc:
            err = str(exc)
    if err:
        return render(request, "alerts.html", 400, **_alerts_ctx(
            request, ctx, user, db, text=rules_json, rules=[], error=err, saved=None))
    row = _rules_row(db, ctx)
    if row is None:
        row = m.ProjectRules(project_id=ctx.project.id, rules=rules)
        db.add(row)
    row.rules, row.updated_at, row.updated_by = rules, m.utcnow(), user.id
    db.commit()
    return redirect(f"/p/{ctx.project.id}/alerts?saved=1")


def _revoke_webhook_tokens(db, vault, row: m.ProjectMonitor) -> None:
    """Revoke the platform webhook header tokens stored on a monitor row's state, so
    clearing that state never leaves a live token nobody can find."""
    st = row.state if isinstance(row.state, dict) else {}
    for enc in (st.get("webhook_tokens") or {}).values():
        try:
            raw = vault.decrypt(enc)
        except ValueError:
            continue
        for tok in db.scalars(select(m.ApiToken).where(
                m.ApiToken.project_id == row.project_id,
                m.ApiToken.token_hash == sha256_hex(raw), m.ApiToken.revoked_at.is_(None))):
            tok.revoked_at = m.utcnow()


def _monitor_row(db, project_id) -> m.ProjectMonitor:
    row = db.get(m.ProjectMonitor, project_id)
    if row is None:
        row = m.ProjectMonitor(project_id=project_id, schedule="off", state={})
        db.add(row)
    return row


@router.post("/p/{pid}/settings/monitor", dependencies=[Depends(csrf_guard)])
@router.post("/p/{pid}/alerts/monitor", dependencies=[Depends(csrf_guard)])
def monitor_save(request: Request, schedule: str = Form("off"), provider: str = Form(""),
                 ctx: ProjectCtx = Depends(owner_ctx), user=Depends(require_user),
                 db: DbSession = Depends(get_db)):
    """The project's scheduled monitor: how often it runs and which connection it
    pulls from. A new schedule is due at the next tick; a new connection starts
    from a fresh cursor."""
    conns = [p for p, _ in _monitor_conns(db, ctx.project.id)]
    provider = provider.strip()
    err = None
    if schedule not in schemas.MONITOR_SCHEDULES:
        err = "Pick a schedule from the list."
    elif provider and provider not in conns and not (provider == monitoring.ALL and conns):
        err = "Pick one of the saved connections."
    elif schedule != "off" and not provider and not conns:
        err = ("Save a voice platform key in Settings first; the monitor pulls calls "
               "from it.")
    if err:
        return render(request, "settings.html", 400, **_settings_ctx(
            request, ctx, user, db, monitor_error=err))
    row = _monitor_row(db, ctx.project.id)
    # no choice with several saved: the monitor pulls every one of them
    provider = provider or (conns[0] if len(conns) == 1 else
                            monitoring.ALL if conns else None)
    if provider != row.provider:
        _revoke_webhook_tokens(db, request.app.state.vault, row)  # the state below is wiped
        row.provider, row.cursor, row.state = provider, None, {}
        row.next_run_at = None
    if schedule != row.schedule:
        row.schedule, row.next_run_at = schedule, None
    row.updated_at, row.updated_by = m.utcnow(), user.id
    db.commit()
    return redirect(f"/p/{ctx.project.id}/settings?monitor_saved=1#monitor")


@router.post("/p/{pid}/alerts/destinations", dependencies=[Depends(csrf_guard)])
async def destinations_save(request: Request, ctx: ProjectCtx = Depends(owner_ctx),
                            user=Depends(require_user), db: DbSession = Depends(get_db)):
    """Where the project's alerts go. A secret field left blank keeps the saved
    value; its "remove" box clears it. Email recipients are replaced as typed."""
    form = await request.form()
    field = lambda k: str(form.get(k) or "").strip()  # noqa: E731
    row = _monitor_row(db, ctx.project.id)
    vault, settings = request.app.state.vault, request.app.state.settings
    merged = dict(monitoring.load_destinations(vault, row))
    for key, _ in schemas.DESTINATION_FIELDS:
        if field(f"clear_{key}"):
            merged.pop(key, None)
        elif field(key):
            merged[key] = field(key)
    merged["email_to"] = field("email_to")
    err = None
    try:
        dest = schemas.validate_destinations(merged)
    except schemas.SchemaError as exc:
        where, _, msg = str(exc).partition(": ")
        labels = dict(schemas.DESTINATION_FIELDS, email_to="Email recipients")
        err = f"{labels.get(where[2:], 'Destinations')}: {msg}."
    else:
        if not settings.private_targets:
            for key in monitoring.URL_KEYS:
                if dest.get(key) and not monitoring.public_url_ok(
                        dest[key], resolver=lambda _h, _p: []):
                    err = (f"{dict(schemas.DESTINATION_FIELDS)[key]}: this server does not "
                           "send to loopback or private-network hosts.")
    if err:
        db.rollback()
        return render(request, "alerts.html", 400, **_alerts_ctx(
            request, ctx, user, db, dest_error=err))
    for key in monitoring.SECRET_KEYS:      # the signing secret survives a save
        if dest.get("webhook_url") and merged.get(key):
            dest[key] = merged[key]
    new_secret = None
    if dest.get("webhook_url") and not dest.get("webhook_secret"):
        new_secret = monitoring.rotate_webhook_secret(dest)
    monitoring.save_destinations(vault, row, dest)
    row.updated_at, row.updated_by = m.utcnow(), user.id
    db.commit()
    if new_secret:
        return render(request, "alerts.html", **_alerts_ctx(
            request, ctx, user, db, new_webhook_secret=new_secret))
    return redirect(f"/p/{ctx.project.id}/alerts?dest_saved=1")


@router.post("/p/{pid}/alerts/destinations/webhook-secret", dependencies=[Depends(csrf_guard)])
def webhook_secret_rotate(request: Request, ctx: ProjectCtx = Depends(owner_ctx),
                          user=Depends(require_user), db: DbSession = Depends(get_db)):
    """A new signing secret for the JSON webhook, shown once. Deliveries carry
    a signature under both the new and the previous secret for a day."""
    row = _monitor_row(db, ctx.project.id)
    vault = request.app.state.vault
    saved = dict(monitoring.load_destinations(vault, row))
    if not saved.get("webhook_url"):
        raise HTTPException(409, "save a JSON webhook URL first")
    new_secret = monitoring.rotate_webhook_secret(saved)
    monitoring.save_destinations(vault, row, saved)
    row.updated_at, row.updated_by = m.utcnow(), user.id
    db.commit()
    return render(request, "alerts.html", **_alerts_ctx(
        request, ctx, user, db, new_webhook_secret=new_secret))


# ------------------------------------------------------------------- settings

def _settings_ctx(request, ctx, user, db, **extra):
    members = db.execute(select(m.Membership, m.User).join(m.User, m.User.id == m.Membership.user_id)
                         .where(m.Membership.org_id == ctx.org.id).order_by(m.User.email)).all()
    tokens = db.scalars(select(m.ApiToken).where(m.ApiToken.project_id == ctx.project.id)
                        .order_by(m.ApiToken.created_at.desc())).all()
    conns = {c.provider: c for c in db.scalars(select(m.Connection).where(
        m.Connection.project_id == ctx.project.id))}
    proles = dict(db.execute(select(m.ProjectRole.user_id, m.ProjectRole.role)
                             .where(m.ProjectRole.project_id == ctx.project.id)).all())
    return _base(request, ctx, user, db, "settings", members=members, tokens=tokens, conns=conns,
                 project_roles=proles, roles=ROLES, project_role_choices=PROJECT_ROLES,
                 token_scopes=TOKEN_SCOPES, token_expiry=TOKEN_EXPIRY_DAYS, now=m.utcnow(),
                 query_tokens=request.app.state.settings.query_tokens,
                 delete_grace_days=request.app.state.settings.delete_grace_days,
                 providers=connections.PROVIDERS, key_hints=connections.KEY_HINTS, base_url=str(request.base_url).rstrip("/"),
                 new_token=None, invite_link=None, invite_email=None, error=None,
                 **{**_monitor_settings(request, db, ctx), **extra})


@router.get("/p/{pid}/settings")
def settings(request: Request, ctx: ProjectCtx = Depends(project_ctx),
             user=Depends(require_user), db: DbSession = Depends(get_db)):
    return render(request, "settings.html", **_settings_ctx(request, ctx, user, db))


TOKEN_EXPIRY_DAYS = (30, 90, 365)   # the choices; blank = never expires
ROTATE_OVERLAP_HOURS = 24


def _new_token(request: Request, db: DbSession, ctx: ProjectCtx, name: str, scopes,
               expires_at, user_id):
    # Generate outside the workspace write lock. Admission and insertion still
    # share one locked transaction, including the caller's final owner check.
    raw = new_secret_token(TOKEN_PREFIX)
    bounds.issue_room(request, db, ctx)
    tok = m.ApiToken(project_id=ctx.project.id, name=(name.strip() or "token")[:100],
                     token_hash=sha256_hex(raw), hint=raw[:8], scopes=",".join(scopes),
                     expires_at=expires_at, created_by=user_id)
    db.add(tok)
    db.flush()
    return raw, tok


@router.post("/p/{pid}/settings/tokens", dependencies=[Depends(csrf_guard)])
async def token_create(request: Request, ctx: ProjectCtx = Depends(owner_ctx),
                       user=Depends(require_user), db: DbSession = Depends(get_db)):
    """A token with the scopes ticked (ingest and read when none are sent, as
    before scopes existed) and an optional expiry in days."""
    form = await request.form()
    scopes = [s for s in TOKEN_SCOPES if s in form.getlist("scope")] or ["ingest", "read"]
    days = str(form.get("expires_days") or "").strip()
    if days and (not days.isdigit() or int(days) not in TOKEN_EXPIRY_DAYS):
        raise HTTPException(400, "expires_days: 30, 90, 365 or blank")
    exp = m.utcnow() + dt.timedelta(days=int(days)) if days else None

    def make() -> str:      # in a thread, whole: the event loop must not wait for a lock
        raw, _tok = _new_token(request, db, ctx, str(form.get("name") or ""), scopes, exp,
                               user.id)
        still_owner(request, db, ctx.org.id, user.id)
        db.commit()
        return raw
    raw = await run_in_threadpool(make)
    c = _settings_ctx(request, ctx, user, db)
    c["new_token"] = raw
    return render(request, "settings.html", **c)


@router.post("/p/{pid}/settings/tokens/{tok_id}/rotate", dependencies=[Depends(csrf_guard)])
def token_rotate(tok_id: str, request: Request, ctx: ProjectCtx = Depends(owner_ctx),
                 user=Depends(require_user), db: DbSession = Depends(get_db)):
    """A new token with the same name, scopes and lifetime; the old one keeps
    working for ROTATE_OVERLAP_HOURS so senders can switch without a gap."""
    old = db.scalar(select(m.ApiToken).where(m.ApiToken.id == tok_id,
                                             m.ApiToken.project_id == ctx.project.id,
                                             m.ApiToken.revoked_at.is_(None)))
    now = m.utcnow()
    if old is None or (old.expires_at is not None and old.expires_at <= now):
        raise HTTPException(404, "not found")
    if old.rotated_to:
        raise HTTPException(409, "this token was already rotated; rotate its successor")
    life = (old.expires_at - old.created_at) if old.expires_at else None
    raw, new = _new_token(request, db, ctx, old.name, token_scopes(old),
                          now + life if life else None, user.id)
    overlap = now + dt.timedelta(hours=ROTATE_OVERLAP_HOURS)
    old.expires_at = min(old.expires_at, overlap) if old.expires_at else overlap
    old.rotated_to = new.id
    db.flush()
    still_owner(request, db, ctx.org.id, user.id)
    db.commit()
    c = _settings_ctx(request, ctx, user, db)
    c["new_token"] = raw
    return render(request, "settings.html", **c)


@router.post("/p/{pid}/settings/tokens/{tok_id}/revoke", dependencies=[Depends(csrf_guard)])
def token_revoke(tok_id: str, ctx: ProjectCtx = Depends(owner_ctx), db: DbSession = Depends(get_db)):
    t = db.scalar(select(m.ApiToken).where(m.ApiToken.id == tok_id,
                                           m.ApiToken.project_id == ctx.project.id))
    if t is None:
        raise HTTPException(404, "not found")
    t.revoked_at = t.revoked_at or m.utcnow()
    db.commit()
    return redirect(f"/p/{ctx.project.id}/settings")


# ---- connect: save a key only after the vendor accepts it (field E, gap 6/7)

class KeyRefused(Exception):
    """The key was not saved; ``args[0]`` is the sentence to show."""


def _enable_monitor(db: DbSession, ctx: ProjectCtx, user, provider: str) -> None:
    """The scheduled monitor goes ON for a newly connected platform (when nobody
    set one)."""
    mon = _monitor_row(db, ctx.project.id)
    if mon.schedule == "off" and mon.provider in (None, provider):
        mon.provider, mon.schedule, mon.next_run_at = provider, "hourly", None
        mon.updated_at, mon.updated_by = m.utcnow(), user.id


def connect_key(request: Request, ctx: ProjectCtx, user, db: DbSession, provider: str,
                api_key: str, first: Optional[dict] = None):
    """Test ``api_key`` against the platform through the app's connection test and
    save it only when the platform accepts it (KeyRefused otherwise: nothing is
    stored, so a rejected key never shows as saved). On success, a platform the
    monitor can pull from also gets the scheduled monitor ON (when nobody set one)
    and a backfill pull of its recent calls queued at once. Returns the pull job
    id or None. ``first`` is the first import's choice (``{"since", "agents"}``,
    see :func:`parse_first_import`): ``since`` of ``skip`` starts no pull and
    the monitor follows from now; ``{"hold": True}`` saves the key and starts
    nothing, so the page can offer the agents first."""
    if provider not in connections.PROVIDERS:
        raise HTTPException(400, "unknown provider")
    api_key = api_key.strip()
    if not api_key or len(api_key) > 500:
        raise KeyRefused(f"Paste the {connections.KEY_HINTS[provider]}.")
    if provider == "twilio":
        try:
            connections.twilio_pair(api_key)
        except ValueError as exc:
            text = str(exc)
            raise KeyRefused(f"{text[:1].upper()}{text[1:]}.") from None
    try:
        ok, detail = request.app.state.probe(provider, api_key)
    except ValueError as exc:
        ok, detail = False, str(exc)
    if not ok:
        text = (detail or "the platform did not accept the key")[:300]
        raise KeyRefused(f"{connections.PROVIDERS[provider]} did not accept this key, so it "
                         f"was not saved: {text}.")
    enc = request.app.state.vault.encrypt(api_key)
    row = db.scalar(select(m.Connection).where(m.Connection.project_id == ctx.project.id,
                                               m.Connection.provider == provider))
    if row is None:
        row = m.Connection(project_id=ctx.project.id, provider=provider, secret_enc=enc)
        db.add(row)
    row.secret_enc, row.last_test_at, row.last_test_ok = enc, m.utcnow(), True
    row.last_test_detail = (detail or "")[:300]
    job_id = None
    first = first or {}
    if provider in monitoring.PROVIDERS and not first.get("hold"):
        _enable_monitor(db, ctx, user, provider)
    if provider in monitoring.PROVIDERS and first.get("since") == "skip":
        mon = _monitor_row(db, ctx.project.id)
        if mon.provider in (None, provider) and mon.cursor is None:
            mon.provider, mon.cursor = provider, time.time()
    db.commit()
    if first.get("hold") or first.get("since") == "skip":
        return None
    if provider in monitoring.PROVIDERS and ctx.can_run:
        payload = {"provider": provider}
        if first.get("since"):
            payload.update(since=first["since"], agents=first.get("agents") or [])
        try:
            job, created = jobs.start(db, ctx.project.id, user.id, jobs.PULL, payload)
            if created:
                jobs.submit(request.app.state, job.id)
            job_id = job.id
        except jobs.RateLimited:
            job_id = None
    return job_id


@router.post("/p/{pid}/settings/connections", dependencies=[Depends(csrf_guard)])
async def connection_save(request: Request, provider: str = Form(""), api_key: str = Form(""),
                          ctx: ProjectCtx = Depends(owner_ctx), user=Depends(require_user),
                          db: DbSession = Depends(get_db)):
    try:
        first = parse_first_import(await request.form())
        job_id = connect_key(request, ctx, user, db, provider, api_key, first)
    except ValueError as exc:
        return render(request, "settings.html", 400, **_settings_ctx(
            request, ctx, user, db, key_error=str(exc), key_error_provider=provider))
    except KeyRefused as exc:
        return render(request, "settings.html", 400, **_settings_ctx(
            request, ctx, user, db, key_error=str(exc), key_error_provider=provider))
    if job_id:
        return redirect(f"/p/{ctx.project.id}/settings?{urlencode({'job': job_id})}#con")
    return redirect(f"/p/{ctx.project.id}/settings")


@router.post("/p/{pid}/settings/connections/{provider}/test", dependencies=[Depends(csrf_guard)])
def connection_test(provider: str, request: Request, ctx: ProjectCtx = Depends(owner_ctx),
                    db: DbSession = Depends(get_db)):
    row = db.scalar(select(m.Connection).where(m.Connection.project_id == ctx.project.id,
                                               m.Connection.provider == provider))
    if row is None:
        raise HTTPException(404, "not found")
    try:
        key = request.app.state.vault.decrypt(row.secret_enc)
        ok, detail = request.app.state.probe(provider, key)
    except ValueError as exc:
        ok, detail = False, str(exc)
    row.last_test_at, row.last_test_ok, row.last_test_detail = m.utcnow(), ok, detail[:300]
    db.commit()
    return redirect(f"/p/{ctx.project.id}/settings")


@router.post("/p/{pid}/settings/connections/{provider}/delete", dependencies=[Depends(csrf_guard)])
def connection_delete(provider: str, ctx: ProjectCtx = Depends(owner_ctx),
                      db: DbSession = Depends(get_db)):
    row = db.scalar(select(m.Connection).where(m.Connection.project_id == ctx.project.id,
                                               m.Connection.provider == provider))
    if row is not None:
        db.delete(row)
        db.commit()
    return redirect(f"/p/{ctx.project.id}/settings")


@router.post("/p/{pid}/settings/invites", dependencies=[Depends(csrf_guard)])
def invite_create(request: Request, role: str = Form("member"), email: str = Form(""),
                  ctx: ProjectCtx = Depends(owner_ctx),
                  user=Depends(require_user), db: DbSession = Depends(get_db)):
    if role not in ROLES:
        raise HTTPException(400, "role must be owner, member, viewer or auditor")
    odd, email = odd_local_part(email), email.strip().lower()[:320]
    if not _email_ok(email) or odd:
        c = _settings_ctx(request, ctx, user, db)
        c["error"] = ODD_EMAIL if odd else (
            "Enter the email address of the person you invite: only that address can "
            "accept the invitation.")
        return render(request, "settings.html", 400, **c)
    raw = new_secret_token()
    bounds.issue_room(request, db, ctx, invite=True)
    db.add(m.Invite(org_id=ctx.org.id, token_hash=sha256_hex(raw), role=role, created_by=user.id,
                    email=email, expires_at=m.utcnow() + dt.timedelta(days=7)))
    db.flush()
    still_owner(request, db, ctx.org.id, user.id)
    db.commit()
    c = _settings_ctx(request, ctx, user, db)
    c["invite_link"] = f"{c['base_url']}/invite/{raw}"
    c["invite_email"] = email
    return render(request, "settings.html", **c)


@router.post("/p/{pid}/settings/members/{member_user_id}/remove", dependencies=[Depends(csrf_guard)])
def member_remove(member_user_id: str, request: Request, ctx: ProjectCtx = Depends(owner_ctx),
                  user=Depends(require_user), db: DbSession = Depends(get_db)):
    owner_now(request, db, ctx.org.id, user.id)
    mem = db.scalar(select(m.Membership).where(
        m.Membership.org_id == ctx.org.id, m.Membership.user_id == member_user_id
    ).execution_options(populate_existing=True))
    if mem is None:
        db.rollback()
        raise HTTPException(404, "not found")
    owners = db.scalar(select(func.count()).select_from(m.Membership).where(
        m.Membership.org_id == ctx.org.id, m.Membership.role == "owner")) or 0
    if mem.role == "owner" and owners <= 1:
        db.commit()
        c = _settings_ctx(request, ctx, user, db)
        c["error"] = "An organisation needs at least one owner."
        return render(request, "settings.html", 400, **c)
    db.delete(mem)
    db.query(m.ProjectRole).filter(
        m.ProjectRole.user_id == member_user_id,
        m.ProjectRole.project_id.in_(select(m.Project.id).where(m.Project.org_id == ctx.org.id))
    ).delete(synchronize_session=False)
    revoke_tokens_of(db, ctx.org.id, member_user_id)
    revoke_sessions(db, member_user_id)
    return redirect(f"/p/{ctx.project.id}/settings" if member_user_id != user.id else "/login")


# ------------------------------------------------------- first run: onboarding

log = logging.getLogger(__name__)
SAMPLE_CATEGORIES = ("should_yield", "should_hold")  # one persona each: a yield and a hold
FIRST_CALLS = 10


def _conns(db, project_id) -> dict:
    return {c.provider: c for c in db.scalars(select(m.Connection).where(
        m.Connection.project_id == project_id).order_by(m.Connection.provider))}


def _needs_setup(request, db, ctx, ov, own_calls: int) -> bool:
    """A project with no connection, no calls of its own (sample calls do not
    count) and no test runs opens on the setup steps instead of the Overview
    (``?setup=skip`` shows the Overview)."""
    if own_calls or ov["latest_run"] or request.query_params.get("setup") == "skip":
        return False
    return not _conns(db, ctx.project.id)


def _agent_lister(request):
    """The platform agent lister, answered from the app's cache while fresh."""
    base = getattr(request.app.state, "agent_lister", None) or connections.list_agents
    cache = getattr(request.app.state, "agent_cache", None)
    return cache.lister(base) if cache is not None else base


def _monitor_settings(request, db, ctx) -> dict:
    """What the Settings > Connections monitor block and the pull buttons need."""
    mon = db.get(m.ProjectMonitor, ctx.project.id)
    st = mon.state if mon is not None and isinstance(mon.state, dict) else {}
    out = dict(mon=mon, mon_notes=st.get("notes") or [], schedules=schemas.SCHEDULE_LABELS,
               mon_conns=_monitor_conns(db, ctx.project.id), monitor_error=None,
               monitor_saved=request.query_params.get("monitor_saved"), pull_result=None,
               pull_provider=None, pull_providers=monitoring.PROVIDERS,
               ingest_providers=monitoring.WEBHOOK_PROVIDERS,
               agent_providers=tuple(connections.AGENT_LISTS),
               import_limit=monitoring.FIRST_IMPORT_LIMIT)
    out.update(_pull_view(request, db, ctx))
    return out


def sample_form(provider: str, agent_id: str) -> dict:
    """The Run test form a "Run a sample test" button submits: the form's
    defaults (one call per persona, the default max duration) against the
    picked agent, with the first should-yield and should-hold personas."""
    personas = simrun.personas()
    picked = [p for p in (next((x["id"] for x in personas if x["category"] == cat), None)
                          for cat in SAMPLE_CATEGORIES) if p]
    if not picked and personas:
        picked = [personas[0]["id"]]
    return {"target_kind": provider, "agent_id": agent_id.strip(), "count": "1",
            "max_duration_s": str(simrun.DEFAULT_DURATION_S), "personas": picked, "probes": []}


def _onboarding_ctx(request, ctx, user, db, provider: str = "", **extra) -> dict:
    conns = _conns(db, ctx.project.id)
    provider = provider or request.query_params.get("provider", "")
    if provider not in connections.PROVIDERS:
        provider = next(iter(conns), "")
    first_calls = db.scalars(select(m.Call).where(m.Call.project_id == ctx.project.id)
                             .order_by(m.Call.ts.desc()).limit(FIRST_CALLS)).all()
    # the sample test calls an agent on a platform the simulator dials (Vapi, Retell)
    sample_provider = provider if provider in conns and \
        simrun.TARGET_CONNECTION.get(provider) == provider else ""
    sample_agents, sample_note = [], None
    if sample_provider and not first_calls and ctx.can_run:
        try:
            key = request.app.state.vault.decrypt(conns[sample_provider].secret_enc)
            sample_agents = list(_agent_lister(request)(sample_provider, key) or [])
        except ValueError as exc:
            sample_note = str(exc)
    c = _base(request, ctx, user, db, "overview", conns=conns, provider=provider,
              providers=connections.PROVIDERS, key_hints=connections.KEY_HINTS,
              conn=conns.get(provider), first_calls=first_calls,
              step=3 if provider in conns else (2 if provider else 1),
              base_url=str(request.base_url).rstrip("/"),
              pull_providers=monitoring.PROVIDERS, ingest_providers=monitoring.WEBHOOK_PROVIDERS,
              sample_provider=sample_provider, sample_agents=sample_agents,
              sample_note=sample_note,
              demo_href="/demo" if request.app.state.settings.demo_org else None,
              key_error=None, pull_result=None, sample_error=None)
    c.update(_pull_view(request, db, ctx))
    c.update(_landing(request))
    c.update(_import_view(request, db, ctx, provider, conns, c.get("pull_job")))
    c.update(extra)
    return c


def _import_view(request, db, ctx, provider: str, conns: dict, pull_job) -> dict:
    """What step 3's first-import form needs. It shows while the connection has
    not imported yet (the monitor has no cursor for it, no pull is running) and
    the member may run pulls; the agents come from the platform's own list. It
    opens only when the owner asked to choose agents first (``?import_since=``)."""
    out = dict(import_open=False, import_agents=None, import_agents_note=None,
               import_since=request.query_params.get("import_since") or "7d",
               import_limit=monitoring.FIRST_IMPORT_LIMIT,
               agent_providers=tuple(connections.AGENT_LISTS),
               skipped=request.query_params.get("skipped") == "1")
    if provider not in conns or provider not in monitoring.PROVIDERS or not ctx.can_run \
            or request.query_params.get("import_since") is None:
        return out
    mon = db.get(m.ProjectMonitor, ctx.project.id)
    done = mon is not None and mon.cursor is not None and mon.provider == provider
    if done or pull_job is not None or out["skipped"]:
        return out
    out["import_open"], out["import_agents"] = True, []
    if provider in connections.AGENT_LISTS:
        try:
            key = request.app.state.vault.decrypt(conns[provider].secret_enc)
            out["import_agents"] = list(_agent_lister(request)(provider, key) or [])
        except ValueError as exc:
            out["import_agents_note"] = (f"The agent list could not be read ({exc}); "
                                         "the import takes every agent.")
    return out


@router.get("/p/{pid}/onboarding")
def onboarding(request: Request, ctx: ProjectCtx = Depends(project_ctx),
               user=Depends(require_user), db: DbSession = Depends(get_db)):
    return render(request, "onboarding.html", **_onboarding_ctx(request, ctx, user, db))


@router.post("/p/{pid}/onboarding/connection", dependencies=[Depends(csrf_guard)])
async def onboarding_connection(request: Request, provider: str = Form(""),
                                api_key: str = Form(""),
                                ctx: ProjectCtx = Depends(owner_ctx), user=Depends(require_user),
                                db: DbSession = Depends(get_db)):
    """Step 2: test the key against the platform and save it only when accepted;
    the backfill pull starts at once and the page follows it. The form may also
    say how far back that first import goes (``import_window``); nothing sent
    keeps today's 7 days."""
    if provider not in connections.PROVIDERS:
        raise HTTPException(400, "pick a platform")
    try:
        first = parse_first_import(await request.form())
    except ValueError as exc:
        return render(request, "onboarding.html", 400, **_onboarding_ctx(
            request, ctx, user, db, provider, key_error=str(exc)))
    try:
        job_id = connect_key(request, ctx, user, db, provider, api_key, first)
    except KeyRefused as exc:
        return render(request, "onboarding.html", 400, **_onboarding_ctx(
            request, ctx, user, db, provider, key_error=str(exc)))
    q = {"provider": provider, **({"job": job_id} if job_id else {})}
    if first and first.get("hold"):
        q["import_since"] = first.get("since") or ""
    return redirect(f"/p/{ctx.project.id}/onboarding?{urlencode(q)}#pull")


def parse_first_import(form) -> Optional[dict]:
    """The first-import choice of a connect form, or None when it sent none (the
    default: the newest calls of the last 7 days). ``import_window`` is 7d, 30d,
    90d, custom (with ``import_since``, YYYY-MM-DD) or skip; each ``import_agent``
    narrows the import to that agent; ``import_pick`` saves the key and waits
    for the agents to be chosen. Raises ValueError with the sentence to show."""
    if "import_window" not in form:
        return None
    since = monitoring.import_since(form.get("import_window", ""), form.get("import_since", ""))
    agents = []
    for a in form.getlist("import_agent") if hasattr(form, "getlist") else []:
        a = str(a).strip()
        if a and len(a) <= 200 and a not in agents:
            agents.append(a)
    if len(agents) > 200:
        raise ValueError("Pick up to 200 agents.")
    return {"since": since, "agents": [] if since == "skip" else agents,
            "hold": bool(form.get("import_pick")) and since != "skip"}


@router.post("/p/{pid}/onboarding/import", dependencies=[Depends(csrf_guard)])
async def onboarding_import(request: Request, provider: str = Form(""),
                            ctx: ProjectCtx = Depends(member_ctx), user=Depends(require_user),
                            db: DbSession = Depends(get_db)):
    """Start the first import of a saved connection with the window and agents
    the page chose (or skip it: the monitor then follows from now)."""
    if provider not in monitoring.PROVIDERS or provider not in _conns(db, ctx.project.id):
        raise HTTPException(404, "no saved connection for that platform")
    form = await request.form()
    try:
        first = parse_first_import(form) or {"since": "7d", "agents": []}
    except ValueError as exc:
        return render(request, "onboarding.html", 400, **_onboarding_ctx(
            request, ctx, user, db, provider, pull_error=str(exc)))
    if first["since"] == "skip":
        mon = _monitor_row(db, ctx.project.id)
        if mon.provider in (None, provider) and mon.cursor is None:
            mon.provider, mon.cursor = provider, time.time()
        _enable_monitor(db, ctx, user, provider)
        db.commit()
        return redirect(f"/p/{ctx.project.id}/onboarding?{urlencode({'provider': provider, 'skipped': '1'})}#pull")
    _enable_monitor(db, ctx, user, provider)
    db.commit()
    try:
        job, created = jobs.start(db, ctx.project.id, user.id, jobs.PULL, {
            "provider": provider, "since": first["since"], "agents": first["agents"]})
    except jobs.RateLimited as exc:
        return render(request, "onboarding.html", 429, **_onboarding_ctx(
            request, ctx, user, db, provider, pull_error=exc.message))
    if created:
        jobs.submit(request.app.state, job.id)
    params = {"provider": provider, "job": job.id, **({} if created else {"already": "1"})}
    return redirect(f"/p/{ctx.project.id}/onboarding?{urlencode(params)}#pull")


@router.post("/p/{pid}/onboarding/{provider}/test", dependencies=[Depends(csrf_guard)])
def onboarding_test(provider: str, request: Request, ctx: ProjectCtx = Depends(owner_ctx),
                    db: DbSession = Depends(get_db)):
    connection_test(provider, request, ctx=ctx, db=db)
    return redirect(f"/p/{ctx.project.id}/onboarding?provider={provider}#key")


@router.post("/p/{pid}/settings/connections/{provider}/pull", dependencies=[Depends(csrf_guard)])
def connection_pull(provider: str, request: Request, back: str = Form(""),
                    ctx: ProjectCtx = Depends(member_ctx), user=Depends(require_user),
                    db: DbSession = Depends(get_db)):
    """Pull calls now: the scheduled monitor's run, once, for one saved
    connection, as a background job (jobs.py). Returns at once to the page,
    which polls the job and shows what it stored. A pull already in flight
    for the project is shown instead of starting a second one."""
    if provider not in monitoring.PROVIDERS or provider not in _conns(db, ctx.project.id):
        raise HTTPException(404, "no saved connection for that platform")
    st = request.app.state
    try:
        job, created = jobs.start(db, ctx.project.id, user.id, jobs.PULL, {"provider": provider})
    except jobs.RateLimited as exc:
        if back == "settings":
            return render(request, "settings.html", 429, **_settings_ctx(
                request, ctx, user, db, pull_error=exc.message, pull_provider=provider))
        return render(request, "onboarding.html", 429, **_onboarding_ctx(
            request, ctx, user, db, provider, pull_error=exc.message))
    if created:
        jobs.submit(st, job.id)
    params = {"job": job.id}
    if not created:
        params["already"] = "1"
    if back == "settings":
        return redirect(f"/p/{ctx.project.id}/settings?{urlencode(params)}#monitor")
    params = {"provider": (job.payload or {}).get("provider") or provider, **params}
    return redirect(f"/p/{ctx.project.id}/onboarding?{urlencode(params)}#pull")


@router.post("/p/{pid}/onboarding/sample-run", dependencies=[Depends(csrf_guard)])
def onboarding_sample_run(request: Request, provider: str = Form(""), agent_id: str = Form(""),
                          ctx: ProjectCtx = Depends(member_ctx), user=Depends(require_user),
                          db: DbSession = Depends(get_db)):
    """Run a sample test: the Run test form's defaults against one agent."""
    st = request.app.state
    form = sample_form(provider, agent_id)
    try:
        spec = simrun.parse_form(form, lambda k: list(form.get(k) or []),
                                 saved=set(_conns(db, ctx.project.id)),
                                 private_ok=st.settings.private_targets)
    except simrun.FormError as exc:
        return render(request, "onboarding.html", 400, **_onboarding_ctx(
            request, ctx, user, db, provider, sample_error=str(exc)))
    bounds.active_room(st.settings, db, ctx.org.id)
    tr = simrun.create_run(db, ctx.project, user, spec)
    db.commit()
    st.executor.submit(st, tr.id)
    return redirect(f"/p/{ctx.project.id}/tests/{tr.id}")


# ---- connect: set up the platform's webhook for the user (field E, gap 7)

def _public_base(request: Request) -> str:
    st = request.app.state.settings
    return (st.public_url or str(request.base_url)).rstrip("/")


WEBHOOK_TOKEN_NAMES = {"vapi": "vapi webhook"}
WEBHOOK_REGISTER_LIMIT = (6, 10)     # runs per project per minutes


def _webhook_token(request, db, ctx, provider: str, user_id: str):
    """(raw token, ApiToken row, minted) for a platform's webhook header: the one
    stored for the project while it is still live, else a new one (kept encrypted
    on the monitor row so a re-run reuses it instead of minting another)."""
    project_id, vault = ctx.project.id, request.app.state.vault
    row = _monitor_row(db, project_id)
    st = dict(row.state) if isinstance(row.state, dict) else {}
    enc = (st.get("webhook_tokens") or {}).get(provider)
    if enc:
        try:
            raw = vault.decrypt(enc)
        except ValueError:
            raw = ""
        live = raw and db.scalar(select(m.ApiToken).where(
            m.ApiToken.project_id == project_id, m.ApiToken.token_hash == sha256_hex(raw),
            m.ApiToken.revoked_at.is_(None)))
        if live is not None and live:
            return raw, live, False
    raw, tok = _new_token(request, db, ctx, WEBHOOK_TOKEN_NAMES[provider], ["ingest"], None,
                          user_id)
    st["webhook_tokens"] = dict(st.get("webhook_tokens") or {}, **{provider: vault.encrypt(raw)})
    row.state = json.loads(json.dumps(st))
    return raw, tok, True


@router.post("/p/{pid}/settings/connections/{provider}/webhook/register",
             dependencies=[Depends(csrf_guard)])
def webhook_register(provider: str, request: Request, back: str = Form("onboarding"),
                     confirm_account: str = Form(""),
                     ctx: ProjectCtx = Depends(owner_ctx), user=Depends(require_user),
                     db: DbSession = Depends(get_db)):
    """"Set up the webhook for me": with the owner's click, point the platform's
    agents at this project's ingest URL through the platform's API. Vapi's
    organization server URL is read with the saved key: one that is set (or an
    assistant or phone-number URL) is never overwritten, and the page names what was
    left alone. Only when Vapi refuses the organization read, and for Retell (whose
    account-wide webhook has no API), the owner confirms none is set. Where the
    vendor cannot be asked (or this server is not reachable from the internet) the
    page shows the URL and header to copy. Vapi's header token is created once per
    project and reused by every re-run."""
    row = db.scalar(select(m.Connection).where(m.Connection.project_id == ctx.project.id,
                                               m.Connection.provider == provider))
    if row is None or provider not in connections.WEBHOOK_REGISTER:
        raise HTTPException(404, "no saved connection for that platform")
    n, minutes = WEBHOOK_REGISTER_LIMIT
    key_rl = f"webhook-register:{ctx.project.id}"
    if throttled(db, key_rl, n, minutes):
        raise HTTPException(429, f"{n} webhook set-ups in {minutes} minutes is the most; "
                                 "wait a little.")
    note_attempt(db, key_rl)
    base = _public_base(request)
    url = f"{base}/p/{ctx.project.id}/ingest/{provider}"
    label = connections.PROVIDERS[provider]
    result = {"provider": provider, "url": url, "updated": [], "skipped": [], "failed": [],
              "error": None, "needs_confirm": False}
    confirm_text = (f"{label} does not let hotato read its account-wide webhook URL. Confirm "
                    f"that none is set in {label}'s dashboard (it would stop receiving its "
                    "events), then set up again.")
    token_row, minted = None, False
    if provider == "retell" and not confirm_account:
        result.update(error=confirm_text, needs_confirm=True)
    elif not connections.public_webhook_base(base):
        result["error"] = ("This server's address is not reachable from the internet, so "
                           f"{label} cannot send calls here. "
                           "Use the URL below once the server has a public address.")
    else:
        try:
            token = None
            if provider in WEBHOOK_TOKEN_NAMES:  # Retell signs its calls; Vapi needs a header
                token, token_row, minted = _webhook_token(request, db, ctx, provider, user.id)
                db.flush()
                still_owner(request, db, ctx.org.id, user.id)
            db.commit()   # nothing stays locked while the platform answers
            key = request.app.state.vault.decrypt(row.secret_enc)
            registrar = getattr(request.app.state, "webhook_registrar", None) \
                or connections.register_webhook
            kw = {"org_confirmed": True} if confirm_account and provider == "vapi" else {}
            got = registrar(provider, key, url, token, **kw)
            result.update({k: list(got.get(k) or []) for k in ("updated", "skipped", "failed")})
            result["org_url_set"] = bool(got.get("org_url_set"))
        except connections.OrgUnreadable as exc:
            result.update(error=f"Vapi did not show the organization ({exc}). " + confirm_text,
                          needs_confirm=True)
        except ValueError as exc:
            result["error"] = str(exc)
        if token_row is not None and minted and not result["updated"]:
            token_row.revoked_at = m.utcnow()   # nothing uses it: drop it and forget it
            mrow = _monitor_row(db, ctx.project.id)
            db.refresh(mrow)                    # it may have changed during the call
            st = dict(mrow.state) if isinstance(mrow.state, dict) else {}
            st["webhook_tokens"] = {k: v for k, v in (st.get("webhook_tokens") or {}).items()
                                    if k != provider}
            mrow.state = json.loads(json.dumps(st))
    db.commit()
    if back == "settings":
        return render(request, "settings.html", **_settings_ctx(
            request, ctx, user, db, webhook_result=result))
    return render(request, "onboarding.html", **_onboarding_ctx(
        request, ctx, user, db, provider, webhook_result=result))


# ---- upload: recordings scored like any call (field E, gap 8)

def _upload_page(request, ctx, user, db, status=200, **extra):
    c = _base(request, ctx, user, db, "overview", results=None, upload_error=None,
              max_files=upload.MAX_FILES, max_mb=upload.MAX_BYTES // (1024 * 1024),
              extensions=upload.EXTENSIONS)
    c.update(extra)
    return render(request, "upload.html", status, **c)


@router.get("/p/{pid}/upload")
def upload_form(request: Request, ctx: ProjectCtx = Depends(project_ctx),
                user=Depends(require_user), db: DbSession = Depends(get_db)):
    return _upload_page(request, ctx, user, db)


class _CappedRequest(Request):
    """A request whose body stops at ``upload.MAX_BODY_BYTES`` (HTTP 413), counted
    as it streams, so an oversized upload never fills the disk."""

    async def stream(self):
        total = 0
        async for chunk in super().stream():
            total += len(chunk)
            if total > upload.MAX_BODY_BYTES:
                raise HTTPException(413, "the upload is larger than "
                                         f"{upload.MAX_BODY_BYTES // (1024 * 1024)} MB")
            yield chunk


class CappedUploadRoute(APIRoute):
    def get_route_handler(self):
        inner = super().get_route_handler()

        async def handler(request: Request):
            declared = request.headers.get("content-length", "")
            if declared and (len(declared) > 20 or not declared.isdecimal() or
                             int(declared) > upload.MAX_BODY_BYTES):
                raise HTTPException(413, "the upload is larger than "
                                         f"{upload.MAX_BODY_BYTES // (1024 * 1024)} MB")
            return await inner(_CappedRequest(request.scope, request.receive))
        return handler


def upload_recordings(request: Request, files: list[UploadFile] = File(default=[]),
                      ctx: ProjectCtx = Depends(member_ctx), user=Depends(require_user),
                      db: DbSession = Depends(get_db)):
    """Score each uploaded recording with the monitor's own engine. A call that
    cannot be read is named, not stored; the same file twice is one call."""
    import tempfile as _tf
    files = [f for f in files if f is not None and f.filename]
    if not files:
        return _upload_page(request, ctx, user, db, 400,
                            upload_error="Choose at least one recording.")
    if len(files) > upload.MAX_FILES:
        return _upload_page(request, ctx, user, db, 400, upload_error=(
            f"Upload at most {upload.MAX_FILES} recordings at a time."))
    results = []
    decoder = upload.Decoder(request.app.state.settings)
    for i, f in enumerate(files):
        with _tf.TemporaryDirectory(prefix="hotato-up-") as work:
            name = upload.safe_name(f.filename)
            if not upload.extension_ok(name):
                results.append({"name": name, "status": "unsupported", "pk": None})
                continue
            dest, size = os.path.join(work, f"{i}-{name}"), 0
            # open-ok: a path we just made inside our own temp folder
            with open(dest, "wb") as out:
                while True:
                    chunk = f.file.read(min(1 << 20, upload.MAX_BYTES - size + 1))
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > upload.MAX_BYTES:
                        break
                    out.write(chunk)
            if size > upload.MAX_BYTES:
                results.append({"name": name, "status": "too_big", "pk": None})
                continue
            got = upload.score_file(request.app.state, db, ctx.project, dest, name, decoder=decoder)
            results.append({"name": name, **got})
    return _upload_page(request, ctx, user, db, results=results)


router.add_api_route("/p/{pid}/upload", upload_recordings, methods=["POST"],
                     dependencies=[Depends(csrf_guard)], route_class_override=CappedUploadRoute)


@router.get("/p/{pid}/alerts/monitor")
def monitor_moved(ctx: ProjectCtx = Depends(project_ctx)):
    return redirect(f"/p/{ctx.project.id}/settings#monitor")


# ---------------------------------------------------------------------- agents

@router.get("/p/{pid}/agents")
def agents_page(request: Request, ctx: ProjectCtx = Depends(project_ctx),
                user=Depends(require_user), db: DbSession = Depends(get_db)):
    rows, notes = agents_mod.rows(db, request.app.state.vault, ctx.project.id,
                                  lister=_agent_lister(request))
    return render(request, "agents.html", **_base(
        request, ctx, user, db, "agents", rows=rows, notes=notes,
        has_conns=bool(_conns(db, ctx.project.id)),
        cache_min=int(agents_mod.AGENT_CACHE_S // 60),
        refreshed=request.query_params.get("refreshed") == "1"))


@router.get("/p/{pid}/agents/{stack}/{agent_ref:path}")
def agent_page(stack: str, agent_ref: str, request: Request,
               ctx: ProjectCtx = Depends(project_ctx), user=Depends(require_user),
               db: DbSession = Depends(get_db)):
    agent_id = None if agent_ref == agents_mod.NONE_REF else agent_ref
    calls = agents_mod.recent_calls(db, ctx.project.id, stack, agent_id)
    if not calls and stack not in _conns(db, ctx.project.id):
        raise HTTPException(404, "not found")
    s = agents_mod.stats(db, ctx.project.id, stack=stack, agent_id=agent_id, one=True)
    return render(request, "agent.html", **_base(
        request, ctx, user, db, "agents", stack=stack, agent_id=agent_id, calls=calls,
        platform=connections.stack_label(stack),
        stats=s.get((stack, agent_id)) or {"last_ts": None, "calls_7d": 0}))


# ------------------------------------------------------------ webhook receiver

def _ingest_project(request: Request, pid: str, db: DbSession,
                    provider: str = "", body: bytes = b"") -> m.Project:
    """The project of an end-of-call webhook. Accepted proofs:

    - a project API token with the ingest scope, as ``Authorization: Bearer``
      (the documented form) or ``X-Hotato-Token``;
    - for Retell, which cannot add headers, its own ``X-Retell-Signature``
      checked with the project's saved Retell key (no token needed);
    - ``?token=`` only where the server still allows it
      (HOTATO_CLOUD_QUERY_TOKENS, deprecated; the response says so).

    A Vapi connection with a saved server-URL secret also needs a matching
    ``X-Vapi-Secret``; a Retell request that carries a signature must pass it."""
    st = request.app.state
    raw = request.headers.get("x-hotato-token") or bearer(request)
    if not raw and request.query_params.get("token"):
        if not st.settings.query_tokens:
            raise HTTPException(401, "a token in the URL is no longer accepted: send it as "
                                     "'Authorization: Bearer <token>'")
        raw = request.query_params["token"]
        request.state.deprecated_query_token = True
    conn = None
    if provider:
        conn = db.scalar(select(m.Connection).where(m.Connection.project_id == pid,
                                                    m.Connection.provider == provider))
    sig = request.headers.get("x-retell-signature", "")
    if provider == "retell" and sig:
        key = ""
        if conn is not None:
            try:
                key = st.vault.decrypt(conn.secret_enc)
            except ValueError:
                key = ""
        if not retell_signature_ok(body, sig, key, time.time()):
            raise HTTPException(401, "the Retell signature does not match the saved Retell key")
        if not raw:
            project = db.get(m.Project, pid)
            if project is None:
                raise HTTPException(404, "not found")
            ensure_not_deleting(db.get(m.Org, project.org_id), project)
            return project
    if raw.strip():
        tok = check_token(request, db, raw.strip(), "ingest")
        project = db.get(m.Project, pid) if tok.project_id == pid else None
        if project is None:
            raise HTTPException(404, "not found")
        ensure_not_deleting(db.get(m.Org, project.org_id), project)
    else:
        raise HTTPException(401, "missing token: send a project API token as "
                                 "'Authorization: Bearer <token>'")
    if provider == "vapi" and conn is not None and conn.webhook_secret_enc:
        want = st.vault.decrypt(conn.webhook_secret_enc)
        got = request.headers.get("x-vapi-secret", "")
        if not hmac.compare_digest(want.encode(), got.encode()):
            raise HTTPException(401, "X-Vapi-Secret does not match the saved server URL secret")
    return project


@router.post("/p/{pid}/settings/connections/vapi/webhook-secret",
             dependencies=[Depends(csrf_guard)])
def vapi_webhook_secret(request: Request, secret: str = Form(""),
                        ctx: ProjectCtx = Depends(owner_ctx), db: DbSession = Depends(get_db)):
    """Vapi's server URL secret: once saved, the webhook must carry it in
    X-Vapi-Secret. Blank removes it."""
    row = db.scalar(select(m.Connection).where(m.Connection.project_id == ctx.project.id,
                                               m.Connection.provider == "vapi"))
    if row is None:
        raise HTTPException(404, "save the Vapi key first")
    secret = secret.strip()
    if len(secret) > 500:
        raise HTTPException(400, "the secret is longer than 500 characters")
    row.webhook_secret_enc = request.app.state.vault.encrypt(secret) if secret else None
    db.commit()
    return redirect(f"/p/{ctx.project.id}/settings")


@router.post("/p/{pid}/ingest/{provider}")
async def ingest_webhook(pid: str, provider: str, request: Request,
                         db: DbSession = Depends(get_db)):
    """A platform's end-of-call webhook (Vapi server messages, Retell call
    events). The call it names is queued as a background job (jobs.py) and
    scored by the same run as Pull calls now, with the project's saved key;
    a recording that is not ready yet is retried a bounded number of times.
    The same call sent again while it is queued is queued once. Other events
    are acknowledged."""
    try:
        if provider not in monitoring.WEBHOOK_PROVIDERS:
            raise HTTPException(404, "no webhook receiver for that platform")
        raw_body = await read_limited(request)
        project = _ingest_project(request, pid, db, provider, raw_body)
        body = await _json_body(request, raw_body)
        try:
            item = monitoring.webhook_item(provider, body)
        except monitoring.WebhookError as exc:
            raise HTTPException(422, str(exc)) from None
        if item is None:
            return JSONResponse({"ok": True, "queued": False}, headers=_deprecation(request))
        if provider not in _conns(db, project.id):
            raise HTTPException(409, f"save the {connections.PROVIDERS[provider]} key in "
                                     "Settings > Connections; the recording is fetched with it")
    except HTTPException as exc:
        return JSONResponse({"ok": False, "error": exc.detail}, status_code=exc.status_code)
    st = request.app.state
    slot = jobs.webhook_slot(project.id, str(item["id"]))
    if db.scalar(select(m.Job.id).where(m.Job.slot == slot)):
        return JSONResponse({"ok": True, "queued": True, "call_id": item["id"]}, status_code=202,
                            headers=_deprecation(request))
    try:
        await run_in_threadpool(bounds.active_room, st.settings, db, project.org_id, webhook=True)
    except HTTPException as exc:
        return JSONResponse({"ok": False, "error": exc.detail}, status_code=exc.status_code)
    job = jobs.enqueue_webhook(db, project.id, provider, item)
    if job is not None:
        jobs.submit(st, job.id)
    jobs.sweep(st)  # retries whose timer a restart dropped
    return JSONResponse({"ok": True, "queued": True, "call_id": item["id"]}, status_code=202,
                        headers=_deprecation(request))


def _deprecation(request: Request) -> dict:
    if getattr(request.state, "deprecated_query_token", False):
        return {"Deprecation": "true",
                "Warning": '299 - "?token= is deprecated: send Authorization: Bearer"'}
    return {}


# ------------------------------------------------- call page, review, test set

def writer_ctx(ctx: ProjectCtx = Depends(project_ctx)) -> ProjectCtx:
    """Owners and members comment, tag and pin; a viewer only reads."""
    if not ctx.can_run:
        raise HTTPException(403, "a viewer can read this project but not change it")
    return ctx


def _ensure_timing(db, c: m.Call, audio: Optional[str]) -> None:
    """Measure the reply times of a call that keeps its recording but carries
    no timing block (a call stored by 1.26.0 lost it when its speech timeline
    was kept), once, and store them (timing.ensure; the worker backfills the
    rest). A recording that cannot be measured is marked, never retried."""
    if not audio:
        return
    tl = c.timeline if isinstance(c.timeline, dict) else {}
    if timing.current(tl.get("timing")) or timing.failed(c):
        return
    try:
        timing.ensure(c, audio)
        db.commit()
    except Exception:  # noqa: BLE001 - the page shows the call without reply times
        db.rollback()
        log.exception("call %s: reply times not measured", c.id)


def _call_page(request, ctx, user, db, c: m.Call, status: int = 200, **extra):
    """The call page: header, audio, the two-channel waveform with incident
    markers, the turn timeline, transcript, metric verdicts, comments, tags."""
    settings = request.app.state.settings
    audio = simrun.audio_file(settings, c.audio_path)
    _ensure_timing(db, c, audio)
    tl = c.timeline if isinstance(c.timeline, dict) else None
    # a call is offered as a CI test when it carries a critical barge-in or
    # talk-over: the moment `hotato pin` turns into a yield contract
    target = turns.pin_target((tl or {}).get("incidents") or [], (tl or {}).get("onset"))
    critical = any(turns.is_pinnable(i) and i.get("severity") == "critical"
                   for i in c.incidents or [])
    pin_cmd = None
    if critical and audio and target and target.get("ref") \
            and target.get("severity") == "critical":
        pin_cmd = turns.pin_commands(target["ref"], "yield", filename=f"{c.call_id}.wav")
    elif critical and not tl:
        pin_cmd = turns.monitor_pin_command(c.call_id, c.report_path)
    n_warn = sum(1 for i in c.incidents or [] if i.get("severity") != "critical")
    pk = callview.peaks(audio)
    incidents = callview.incidents_for(c, tl)
    duration = callview.duration_of(c, tl, pk[2] if pk else None)
    pin_target = testset.pick_incident(incidents)
    pinned = [it for it in testset.items(db, ctx.project.id)
              if it.source_kind == "call" and it.source_pk == c.id]
    for key in ("comment_error", "tag_error", "testset_error", "draft"):
        extra.setdefault(key, None)
    extra.setdefault("trace", _otlp_view(db, c))
    return render(request, "call.html", status, **_base(
        request, ctx, user, db, "calls", call=c, has_audio=bool(audio), timeline=tl,
        pin_cmd=pin_cmd, n_warn=n_warn, summary=turns.recording_summary(tl),
        verdict=callview.verdict(c), evaluators=callview.evaluators(c, tl),
        incidents=incidents, duration=duration,
        wave=callview.waveform_svg(duration, pk, tl, incidents) if duration else None,
        geom=callview.timeline_geometry(), transcript=comments.transcript(db, c),
        comments=comments.list_comments(db, c),
        tags=comments.call_tags(db, ctx.project.id, [c.id])[c.id],
        can_write=ctx.can_run, can_pin=bool(audio and pin_target and ctx.can_run),
        pin_target=pin_target, pinned=pinned,
        pinned_at={round(it.onset_s, 2) for it in pinned},
        can_edit=lambda cm: comments.can_edit(cm, user),
        can_delete=lambda cm: comments.can_delete(cm, user, ctx.is_owner),
        panel=eval_panel(db, ctx, "call", c.id, evaluators.for_call(db, ctx.project.id, c)),
        notice=request.query_params.get("notice", "")[:300], **extra))


def _back(ctx, c, anchor=""):
    return redirect(f"/p/{ctx.project.id}/calls/{c.id}{anchor}")


def _tl(c: m.Call):
    return c.timeline if isinstance(c.timeline, dict) else None


@router.post("/p/{pid}/calls/{call_pk}/comments", dependencies=[Depends(csrf_guard)])
def comment_add(call_pk: str, request: Request, body: str = Form(""), at_s: str = Form(""),
                ctx: ProjectCtx = Depends(writer_ctx), user=Depends(require_user),
                db: DbSession = Depends(get_db)):
    c = _call(db, ctx, call_pk)
    try:
        at = comments.parse_at(at_s, callview.duration_of(c, _tl(c), None))
        comments.add_comment(db, c, user, body, at)
    except comments.ReviewError as exc:
        db.rollback()
        return _call_page(request, ctx, user, db, c, 400, comment_error=str(exc),
                          draft={"body": body[:comments.MAX_BODY], "at_s": at_s[:20]})
    db.commit()
    return _back(ctx, c, "#comments")


def _comment(db, ctx, call_pk, comment_id):
    c = _call(db, ctx, call_pk)
    row = comments.get_comment(db, c, comment_id)
    if row is None:
        raise HTTPException(404, "not found")
    return c, row


@router.post("/p/{pid}/calls/{call_pk}/comments/{comment_id}/edit",
             dependencies=[Depends(csrf_guard)])
def comment_edit(call_pk: str, comment_id: str, request: Request, body: str = Form(""),
                 at_s: str = Form(""), ctx: ProjectCtx = Depends(writer_ctx),
                 user=Depends(require_user), db: DbSession = Depends(get_db)):
    c, row = _comment(db, ctx, call_pk, comment_id)
    if not comments.can_edit(row, user):
        raise HTTPException(403, "only the author can edit a comment")
    try:
        at = comments.parse_at(at_s, callview.duration_of(c, _tl(c), None))
        comments.edit_comment(row, user, body, at)
    except comments.ReviewError as exc:
        db.rollback()
        return _call_page(request, ctx, user, db, c, 400, comment_error=str(exc))
    db.commit()
    return _back(ctx, c, "#comments")


@router.post("/p/{pid}/calls/{call_pk}/comments/{comment_id}/delete",
             dependencies=[Depends(csrf_guard)])
def comment_delete(call_pk: str, comment_id: str, ctx: ProjectCtx = Depends(writer_ctx),
                   user=Depends(require_user), db: DbSession = Depends(get_db)):
    c, row = _comment(db, ctx, call_pk, comment_id)
    if not comments.can_delete(row, user, ctx.is_owner):
        raise HTTPException(403, "only the author or an owner can delete a comment")
    db.delete(row)
    db.commit()
    return _back(ctx, c, "#comments")


@router.post("/p/{pid}/calls/{call_pk}/tags", dependencies=[Depends(csrf_guard)])
def tag_add(call_pk: str, request: Request, tag: str = Form(""),
            ctx: ProjectCtx = Depends(writer_ctx), user=Depends(require_user),
            db: DbSession = Depends(get_db)):
    c = _call(db, ctx, call_pk)
    try:
        comments.add_tag(db, c, tag)
    except comments.ReviewError as exc:
        db.rollback()
        return _call_page(request, ctx, user, db, c, 400, tag_error=str(exc))
    db.commit()
    return _back(ctx, c)


@router.post("/p/{pid}/calls/{call_pk}/tags/delete", dependencies=[Depends(csrf_guard)])
def tag_delete(call_pk: str, tag: str = Form(""), ctx: ProjectCtx = Depends(writer_ctx),
               db: DbSession = Depends(get_db)):
    c = _call(db, ctx, call_pk)
    comments.remove_tag(db, c, tag)
    db.commit()
    return _back(ctx, c)


def _testset_done(ctx, request, db, added: int, notes: list, user=None):
    """After pins: commit, start a re-measure of the set as a background job
    (a run under Tests) and open the test set, which polls it. A run already
    in flight, or the member's rate limit, adds a note instead; the pins are
    kept either way."""
    db.commit()
    params = {"added": str(added)}
    if added:
        job, created, err = _start_testset(request, db, ctx, user)
        if job is not None:
            params["job"] = job.id
        if err or (job is not None and not created):
            notes = [err or "A test-set run was already in progress; press Run test set when "
                     "it finishes to include the new contract."] + notes
    if notes:
        params["notice"] = notes[0][:300]
        params["skipped"] = str(len(notes))
    return redirect(f"/p/{ctx.project.id}/testset?" + urlencode(params))


def _pin_call(request, ctx, user, db, c: m.Call, expect="yield", at_s=None):
    incidents = callview.incidents_for(c, _tl(c))
    incident = testset.pick_incident(incidents, at_s)
    if incident is None and at_s is None:
        failed = sorted({i["fault"] for i in incidents if i["fault"]} - set(_PIN_FAULTS))
        if failed:
            raise testset.TestSetError(
                f"This call failed for {' and '.join(failed)}, not a talk-over or missed "
                "interruption; a contract pins one of those, so nothing was pinned.")
    return testset.add(request.app.state.settings, db, ctx.project, user, source_kind="call",
                       source_pk=c.id, label=c.call_id, audio_rel=c.audio_path,
                       incident=incident, expect=expect, agent_id=c.agent_id)


_PIN_FAULTS = (timing.TALK_OVER, timing.MISSED)   # the faults a contract can pin


@router.post("/p/{pid}/calls/{call_pk}/testset", dependencies=[Depends(csrf_guard)])
def call_to_testset(call_pk: str, request: Request, expect: str = Form("yield"),
                    at_s: str = Form(""), ctx: ProjectCtx = Depends(writer_ctx),
                    user=Depends(require_user), db: DbSession = Depends(get_db)):
    c = _call(db, ctx, call_pk)
    try:
        onset = _float_or_none(at_s)
        if at_s.strip() and onset is None:
            raise testset.TestSetError("Invalid incident time; no moment was pinned.")
        _item, created = _pin_call(request, ctx, user, db, c, expect, onset)
    except testset.TestSetError as exc:
        db.rollback()
        return _call_page(request, ctx, user, db, c, 400, testset_error=str(exc))
    notes = [] if created else ["This moment is already in the test set."]
    return _testset_done(ctx, request, db, int(created), notes, user)


@router.post("/p/{pid}/calls/testset", dependencies=[Depends(csrf_guard)])
async def calls_to_testset(request: Request, ctx: ProjectCtx = Depends(writer_ctx),
                           user=Depends(require_user), db: DbSession = Depends(get_db)):
    """Bulk "Add to test set" from the call list: each selected call's top
    barge-in or talk-over, expect yield. A call that cannot be pinned is
    skipped with its reason."""
    form = await request.form()
    pks = list(dict.fromkeys(str(v) for v in form.getlist("call")))[:100]
    if not pks:
        return redirect(f"/p/{ctx.project.id}/calls?" + urlencode(
            {"notice": "Select one or more calls first."}))
    added, notes = 0, []
    for pk in pks:
        c = db.scalar(select(m.Call).where(m.Call.id == pk, m.Call.project_id == ctx.project.id))
        if c is None:
            continue
        try:
            _item, created = _pin_call(request, ctx, user, db, c)
        except testset.TestSetError as exc:
            notes.append(f"{c.call_id}: {exc}")
            continue
        added += int(created)
        if not created:
            notes.append(f"{c.call_id}: already in the test set.")
    return _testset_done(ctx, request, db, added, notes, user)


def _bulk_back(ctx, form, notice: str):
    """Back to the list with the filters the bulk form was sent from."""
    from urllib.parse import parse_qsl
    keep = {k: v for k, v in parse_qsl(str(form.get("back_qs") or "")[:2000])
            if k in CALL_FILTER_KEYS}
    return redirect(f"/p/{ctx.project.id}/calls?" + urlencode({**keep, "notice": notice}))


def _bulk_calls(db, ctx, form) -> list:
    pks = list(dict.fromkeys(str(v) for v in form.getlist("call")))[:100]
    if not pks:
        return []
    return list(db.scalars(select(m.Call).where(m.Call.id.in_(pks),
                                                m.Call.project_id == ctx.project.id)))


@router.post("/p/{pid}/calls/tags", dependencies=[Depends(csrf_guard)])
async def calls_tag(request: Request, ctx: ProjectCtx = Depends(writer_ctx),
                    db: DbSession = Depends(get_db)):
    """Bulk: one tag on each selected call of this project."""
    form = await request.form()
    chosen = _bulk_calls(db, ctx, form)
    if not chosen:
        return _bulk_back(ctx, form, "Select one or more calls first.")
    try:
        tag = comments.normalise_tag(str(form.get("tag") or ""))
        for c in chosen:
            comments.add_tag(db, c, tag)
    except comments.ReviewError as exc:
        db.rollback()
        return _bulk_back(ctx, form, str(exc))
    db.commit()
    return _bulk_back(ctx, form, f"Tagged {len(chosen)} call{'s' * (len(chosen) != 1)} "
                                 f"\"{tag}\".")


@router.post("/p/{pid}/calls/review", dependencies=[Depends(csrf_guard)])
async def calls_to_review(request: Request, ctx: ProjectCtx = Depends(member_ctx),
                          user=Depends(require_user), db: DbSession = Depends(get_db)):
    """Bulk: send each selected call of this project to the review queue."""
    form = await request.form()
    chosen = _bulk_calls(db, ctx, form)
    if not chosen:
        return _bulk_back(ctx, form, "Select one or more calls first.")
    new = 0
    for c in chosen:
        _item, created = review.flag(db, ctx.project.id, "call", c.id,
                                     title=f"Call {c.call_id}", user_id=user.id)
        new += int(created)
    db.commit()
    return _bulk_back(ctx, form, f"Sent {len(chosen)} call{'s' * (len(chosen) != 1)} to review"
                                 f" ({new} new).")


@router.post("/p/{pid}/tests/{run_pk}/cases/{case_pk}/testset",
             dependencies=[Depends(csrf_guard)])
def case_to_testset(run_pk: str, case_pk: str, request: Request,
                    ctx: ProjectCtx = Depends(writer_ctx), user=Depends(require_user),
                    db: DbSession = Depends(get_db)):
    r, c = _case_row(db, ctx, run_pk, case_pk)
    sc = db.get(m.SimCase, c.id)
    tl = sc.timeline if sc is not None and isinstance(sc.timeline, dict) else {}
    pin = tl.get("pin") or {}
    incident = turns.timeline_pin(tl)
    try:
        _item, created = testset.add(
            request.app.state.settings, db, ctx.project, user, source_kind="case",
            source_pk=c.id, source_run_pk=r.id, label=c.name, incident=incident,
            audio_rel=sc.audio_path if sc is not None else None,
            expect=pin.get("expect") or "yield", agent_id=r.agent_id)
    except testset.TestSetError as exc:
        db.rollback()
        return _case_page(request, ctx, user, db, run_pk, case_pk, 400, testset_error=str(exc))
    notes = [] if created else ["This moment is already in the test set."]
    return _testset_done(ctx, request, db, int(created), notes, user)


@router.get("/p/{pid}/testset")
def testset_page(request: Request, ctx: ProjectCtx = Depends(project_ctx),
                 user=Depends(require_user), db: DbSession = Depends(get_db)):
    settings = request.app.state.settings
    rows = testset.items(db, ctx.project.id)
    runs = testset.latest_runs(db, ctx.project.id)
    set_runs = repeats.set_runs(db, ctx.project.id, settings=request.app.state.settings)
    last = {}
    if runs:
        last = {c.case_id: c for c in db.scalars(select(m.TestCaseRow).where(
            m.TestCaseRow.test_run_pk == runs[0].id))}
    qp = request.query_params
    added = qp.get("added", "")
    job = jobs.get(db, ctx.project.id, qp.get("job", "")) if qp.get("job") else None
    job = job if job is not None and job.kind == jobs.TESTSET else None
    ran = ((job.result or {}).get("run_pk") if job is not None and job.status == "done"
           else qp.get("run"))
    return render(request, "testset.html", **_base(
        request, ctx, user, db, "tests", items=rows, runs=runs, last=last,
        job=job, already=qp.get("already") == "1", keep_runs=testset.KEEP_RUNS,
        just_ran=next((r for r in runs if r.id == ran), None),
        added=int(added) if added.isdigit() else None,
        notice=qp.get("notice", "")[:300], href=testset.source_href,
        verify_cmd=testset.verify_command, repo_dir=testset.REPO_DIR,
        has_bundle={it.id: bool(testset.bundle_dir(settings, it)) for it in rows},
        expect_text=testset.EXPECT_TEXT, can_write=ctx.can_run,
        set_runs=set_runs, groups=repeats.groups(db, ctx.project.id),
        max_repeats=repeats.MAX_REPEATS, gone=gone_sources(db, ctx, rows)))


@router.post("/p/{pid}/testset/run", dependencies=[Depends(csrf_guard)])
def testset_run(request: Request, ctx: ProjectCtx = Depends(writer_ctx),
                user=Depends(require_user), db: DbSession = Depends(get_db)):
    """Run test set: re-measure every contract as a background job and open
    the test set, which polls it; a run already in flight is shown instead."""
    if not testset.items(db, ctx.project.id):
        return redirect(f"/p/{ctx.project.id}/testset")
    job, created, err = _start_testset(request, db, ctx, user)
    if err:
        return redirect(f"/p/{ctx.project.id}/testset?" + urlencode({"notice": err}))
    params = {"job": job.id}
    if not created:
        params["already"] = "1"
    return redirect(f"/p/{ctx.project.id}/testset?" + urlencode(params))


@router.post("/p/{pid}/testset/{item_id}/recheck", dependencies=[Depends(csrf_guard)])
def testset_recheck(item_id: str, request: Request, ctx: ProjectCtx = Depends(writer_ctx),
                    db: DbSession = Depends(get_db)):
    """Repair a known failure only if the restored bundle actually passes."""
    item = testset.get_item(db, ctx.project.id, item_id)
    if item is None:
        raise HTTPException(404, "not found")
    testset.ensure_kinds(db, ctx.project.id)  # the page also shows kinds from legacy runs
    baseline = db.get(testset.TestSetKind, item.id)
    if (baseline and baseline.kind == testset.KNOWN_FAILING
            and testset.measure_pin(request.app.state.settings, item) is True):
        baseline.kind = testset.EXPECTED_PASS
        baseline.recorded_at = m.utcnow()
        db.commit()
    return redirect(f"/p/{ctx.project.id}/testset")


@router.post("/p/{pid}/testset/{item_id}/delete", dependencies=[Depends(csrf_guard)])
def testset_remove(item_id: str, request: Request, ctx: ProjectCtx = Depends(writer_ctx),
                   db: DbSession = Depends(get_db)):
    item = testset.get_item(db, ctx.project.id, item_id)
    if item is None:
        raise HTTPException(404, "not found")
    testset.remove(request.app.state.settings, db, item)
    return redirect(f"/p/{ctx.project.id}/testset")


@router.get("/p/{pid}/testset/{item_id}/bundle.zip")
def testset_bundle(item_id: str, request: Request, ctx: ProjectCtx = Depends(project_ctx),
                   db: DbSession = Depends(get_db)):
    item = testset.get_item(db, ctx.project.id, item_id)
    from . import export
    settings = request.app.state.settings
    path = testset.bundle_dir(settings, item) if item else None
    if path is None:
        raise HTTPException(404, "not found")
    return export.archive(f"{item.contract_id}.hotato.zip", lambda zf: testset.write_bundle(
        zf, path, bounds.Budget(settings)))


# --------------------------------------------------------------- sample data
# Copies of the demo's failing calls in an owner's own project (samples.py).

from . import samples as samples_mod  # noqa: E402


def sample_calls(db, ctx: ProjectCtx) -> int:
    """How many sample calls the project holds (the Calls and Overview note)."""
    return samples_mod.count(db, ctx.project.id)


def gone_sources(db, ctx: ProjectCtx, items) -> set:
    """Ids of test-set items pinned from a call that no longer exists (a
    removed sample call): the test set shows their label without a link."""
    pks = {it.source_pk for it in items if it.source_kind == "call"}
    if not pks:
        return set()
    live = set(db.scalars(select(m.Call.id).where(m.Call.project_id == ctx.project.id,
                                                  m.Call.id.in_(pks))))
    return {it.id for it in items if it.source_kind == "call" and it.source_pk not in live}


@router.post("/p/{pid}/samples/delete", dependencies=[Depends(csrf_guard)])
def samples_remove(request: Request, ctx: ProjectCtx = Depends(owner_ctx),
                   db: DbSession = Depends(get_db)):
    """Remove sample data: the project's sample calls and their recordings."""
    n = samples_mod.remove(request.app.state.settings, db, ctx.project.id)
    note = f"Removed {n} sample call{'s' if n != 1 else ''}." if n else "No sample calls to remove."
    return redirect(f"/p/{ctx.project.id}/calls?" + urlencode({"notice": note}))


# ------------------------------------------------------------------ scenarios
# Scenarios, personas and red-team probes; their runs, schedule and YAML.

from sqlalchemy.exc import IntegrityError  # noqa: E402

from . import evaluators, review, scenario_files, simcases  # noqa: E402
from .deps import is_demo, member_ctx  # noqa: E402

SCENARIO_TABS = ("scenarios", "redteam", "personas", "import", "schedule")
TARGET_FIELDS = ("target_kind", "agent_id", "to_number", "from_number", "ws_url")


def _saved_providers(db, project_id) -> set:
    return set(db.scalars(select(m.Connection.provider).where(
        m.Connection.project_id == project_id)))


def _scenario_rows(db, project_id, kind=None, *, limit=2000):
    q = select(m.Scenario).where(m.Scenario.project_id == project_id)
    if kind:
        q = q.where(m.Scenario.kind == kind)
    bounds.check_rows(db, q.with_only_columns(m.Scenario.id), limit, f"more than {limit} scenarios")
    return db.scalars(q.order_by(m.Scenario.name).limit(limit).execution_options(yield_per=32))


def _scenario(db, ctx, sid) -> m.Scenario:
    s = db.scalar(select(m.Scenario).where(m.Scenario.id == sid,
                                           m.Scenario.project_id == ctx.project.id))
    if s is None:
        raise HTTPException(404, "not found")
    return s


def _target_values(src) -> dict:
    return {k: str(src.get(k) or "") for k in TARGET_FIELDS}


def _scenarios_ctx(request, ctx, user, db, tab, **extra):
    rows = list(_scenario_rows(db, ctx.project.id, limit=request.app.state.settings.max_scenarios))
    sched = db.get(m.ScenarioSchedule, ctx.project.id)
    left = None
    tv = _target_values(sched.target if sched is not None and sched.target else {})
    if sched is not None and sched.target:
        tv["target_kind"] = sched.target.get("kind", "")
        tv["ws_url"] = sched.target.get("url", "")
    c = _base(
        request, ctx, user, db, "scenarios", tab=tab, rows=rows,
        drafts={r.id: scenario_files.draft_reason(simcases.scenario_snapshot(r)) for r in rows},
        shown=[r for r in rows if r.kind == ("redteam" if tab == "redteam" else "scenario")],
        n_scenarios=sum(1 for r in rows if r.kind == "scenario"),
        n_redteam=sum(1 for r in rows if r.kind == "redteam"),
        personas=simcases.personas(), probe_groups=simcases.probes_by_category(),
        labels=simcases.CATEGORY_LABELS, kinds=simcases.TARGET_KINDS,
        needs=simcases.TARGET_CONNECTION, saved=_saved_providers(db, ctx.project.id),
        v=dict(tv, max_duration_s=str(sched.max_duration_s if sched else
                                      simcases.DEFAULT_DURATION_S),
               chosen=list(sched.scenario_ids or []) if sched else []),
        run_v={"target_kind": "", "max_duration_s": str(simcases.DEFAULT_DURATION_S),
               "chosen": [], "repeat": ""}, max_repeats=repeats.MAX_REPEATS,
        sched=sched, cadences=simrun.SCENARIO_CADENCES, min_dur=simcases.MIN_DURATION_S,
        max_dur=simcases.MAX_DURATION_S, max_cases=simcases.MAX_CASES,
        minutes_left=None if left is None else round(left / 60.0, 1),
        error=None, pending=None, notice=request.query_params.get("notice"),
        tool_lines=simcases.tool_lines)
    c.update(extra)
    return c


@router.get("/p/{pid}/scenarios")
def scenarios(request: Request, tab: str = "scenarios", ctx: ProjectCtx = Depends(project_ctx),
              user=Depends(require_user), db: DbSession = Depends(get_db)):
    tab = tab if tab in SCENARIO_TABS else "scenarios"
    return render(request, "scenarios.html", **_scenarios_ctx(request, ctx, user, db, tab))


def _editor(request, ctx, user, db, scenario, values, *, error=None, status=200):
    from .scenario_checks import judge_configured
    kind = values.get("kind") or "scenario"
    return render(request, "scenario.html", status, **_base(
        request, ctx, user, db, "scenarios", scenario=scenario, v=values, error=error,
        local_judge=judge_configured(),
        draft=scenario_files.draft_reason(simcases.scenario_snapshot(scenario)) if scenario else "",
        library=simcases.personas() if kind == "scenario" else simcases.probes(),
        labels=simcases.CATEGORY_LABELS, kinds=simcases.SCENARIO_KINDS,
        custom=simcases.CUSTOM, max_count=simcases.MAX_COUNT,
        max_lines=simcases.MAX_SCRIPT_LINES, saved=request.query_params.get("saved")))


def _form_values(spec) -> dict:
    """The editor's field values for scenario fields (a row or a spec dict)."""
    get = spec.get if isinstance(spec, dict) else (lambda k, d=None: getattr(spec, k, d))
    return {"kind": get("kind") or "scenario", "name": get("name") or "",
            "persona_ref": get("persona_ref") or simcases.CUSTOM,
            "persona": "" if get("persona_ref") else (get("persona") or ""),
            "goal": get("goal") or "",
            "success_criteria": "\n".join(get("success_criteria") or []),
            "forbidden": "\n".join(get("forbidden") or []),
            "expected_tool_calls": simcases.tool_lines(get("expected_tool_calls")),
            "max_turns": str(get("max_turns") or 12), "repeat": str(get("repeat") or 1),
            "variables": "\n".join(f"{k}={v}" for k, v in (get("variables") or {}).items())}


def _apply_spec(row: m.Scenario, spec: dict, user) -> None:
    for k in simcases.CASE_KEYS + ("kind", "persona_ref"):
        setattr(row, k, spec[k])
    row.updated_at, row.updated_by = m.utcnow(), user.id


def _name_taken(db, ctx, name, exclude=None) -> bool:
    q = select(m.Scenario.id).where(m.Scenario.project_id == ctx.project.id,
                                    m.Scenario.name == name)
    if exclude:
        q = q.where(m.Scenario.id != exclude)
    return db.scalar(q) is not None


@router.get("/p/{pid}/scenarios/new")
def scenario_new(request: Request, kind: str = "scenario", source: str = "",
                 ctx: ProjectCtx = Depends(member_ctx), user=Depends(require_user),
                 db: DbSession = Depends(get_db)):
    kind = kind if kind in simcases.SCENARIO_KINDS else "scenario"
    values = _form_values({"kind": kind, "max_turns": 12, "repeat": 1})
    if source:
        try:
            values = _form_values(simcases.library_spec(kind, source))
        except simcases.FormError as exc:
            raise HTTPException(404, str(exc))
    return _editor(request, ctx, user, db, None, values)


@router.post("/p/{pid}/scenarios/new", dependencies=[Depends(csrf_guard)])
async def scenario_create(request: Request, ctx: ProjectCtx = Depends(member_ctx),
                          user=Depends(require_user), db: DbSession = Depends(get_db)):
    form = await request.form()
    values = {k: str(form.get(k) or "") for k in _form_values({})}
    try:
        spec = simcases.parse_scenario_form(form)
        if _name_taken(db, ctx, spec["name"]):
            raise simcases.FormError("A scenario with that name exists; pick another name.")
    except simcases.FormError as exc:
        return _editor(request, ctx, user, db, None, values, error=str(exc), status=400)
    await run_in_threadpool(bounds.scenario_room, request, db, ctx, 1)
    row = m.Scenario(project_id=ctx.project.id)
    _apply_spec(row, spec, user)
    db.add(row)
    db.commit()
    return redirect(f"/p/{ctx.project.id}/scenarios/{row.id}?saved=1")


def _case_file_name(name: str) -> str:
    return (re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:80] or "scenario") + ".yaml"


@router.get("/p/{pid}/scenarios/export.zip")
def scenarios_export(request: Request, kind: str = "", ctx: ProjectCtx = Depends(project_ctx),
                     db: DbSession = Depends(get_db)):
    """One YAML case per scenario, under scenarios/ in the archive."""
    from . import export
    budget = bounds.Budget(request.app.state.settings)

    def write(z):
        used, next_number = set(), {}
        for s in _scenario_rows(db, ctx.project.id, kind or None, limit=budget.rows):
            fn = _case_file_name(s.name)
            stem, n = fn[:-5], next_number.get(fn, 2)
            while fn in used:
                fn, n = f"{stem}-{n}.yaml", n + 1
            next_number[f"{stem}.yaml"] = n
            used.add(fn)
            data = simcases.dump_yaml(simcases.scenario_snapshot(s)).encode("utf-8")
            budget.charge(rows=1, size=len(data))
            z.writestr(f"scenarios/{fn}", data)
    return export.archive("hotato-scenarios.zip", write)


@router.post("/p/{pid}/scenarios/import", dependencies=[Depends(csrf_guard)])
async def scenarios_import(request: Request, ctx: ProjectCtx = Depends(member_ctx),
                           user=Depends(require_user), db: DbSession = Depends(get_db)):
    form = await request.form()
    text = str(form.get("cases_text") or "")
    try:
        texts = [text] if text.strip() else []
        remaining = simcases.MAX_IMPORT_BYTES - len(text.encode("utf-8"))
        for picked in form.getlist("cases_file"):
            if not hasattr(picked, "read") or not getattr(picked, "filename", ""):
                continue
            if remaining < 0 or len(texts) >= 2 * simcases.MAX_IMPORT + 1:
                raise simcases.FormError("Choose up to 200 cases and 500 KB in total.")
            raw = await picked.read(remaining + 1)
            remaining -= len(raw)
            if remaining < 0:
                raise simcases.FormError("The selected files and text exceed 500 KB.")
            try:
                texts.append(raw.decode("utf-8-sig"))
            except UnicodeDecodeError:
                raise simcases.FormError("Use UTF-8 text for every file.") from None
        specs = simcases.parse_case_files(texts)
    except simcases.FormError as exc:
        return render(request, "scenarios.html", 400, **_scenarios_ctx(
            request, ctx, user, db, "import", error=str(exc), import_text=text[:simcases.MAX_IMPORT_BYTES]))
    await run_in_threadpool(bounds.scenario_room, request, db, ctx, len(specs))
    taken = set(db.scalars(select(m.Scenario.name).where(
        m.Scenario.project_id == ctx.project.id)))
    for spec in specs:
        name, n = spec["name"], 2
        while name in taken:
            name, n = f"{spec['name'][:190]} ({n})", n + 1
        taken.add(name)
        row = m.Scenario(project_id=ctx.project.id)
        _apply_spec(row, dict(spec, name=name), user)
        db.add(row)
    db.commit()
    return redirect(f"/p/{ctx.project.id}/scenarios?notice=imported-{len(specs)}")


def _run_target(request, db, ctx, form) -> dict:
    return simcases.parse_target(form, saved=_saved_providers(db, ctx.project.id),
                                 private_ok=request.app.state.settings.private_targets)


def _chosen(db, ctx, ids) -> list:
    if len(ids) > simcases.MAX_CASES:
        raise HTTPException(413, f"select at most {simcases.MAX_CASES} scenarios")
    ids = [i for i in dict.fromkeys(ids) if i]
    rows = db.scalars(select(m.Scenario).where(m.Scenario.project_id == ctx.project.id,
                                               m.Scenario.id.in_(ids))).all() if ids else []
    return sorted(rows, key=lambda s: ids.index(s.id))


def _duration(form) -> int:
    try:
        return int(str(form.get("max_duration_s") or simcases.DEFAULT_DURATION_S))
    except ValueError:
        raise simcases.FormError("Max duration is a whole number of seconds.") from None


@router.post("/p/{pid}/scenarios/run", dependencies=[Depends(csrf_guard)])
async def scenarios_run(request: Request, ctx: ProjectCtx = Depends(member_ctx),
                        user=Depends(require_user), db: DbSession = Depends(get_db)):
    form = await request.form()
    tab = str(form.get("tab") or "scenarios")
    tab = tab if tab in ("scenarios", "redteam") else "scenarios"
    run_v = dict(_target_values(form), max_duration_s=str(form.get("max_duration_s") or ""),
                 chosen=form.getlist("scenario"), repeat=str(form.get("repeat") or ""))
    try:
        rep = repeats.parse_repeat(form.get("repeat"), blank_ok=True)
        target = _run_target(request, db, ctx, form)
        chosen = _chosen(db, ctx, form.getlist("scenario"))
        tr = simrun.create_scenario_run(db, ctx.project, user.id, target, chosen,
                                        _duration(form), rep)
    except (simcases.FormError, repeats.RepeatError) as exc:
        db.rollback()
        return render(request, "scenarios.html", 400, **_scenarios_ctx(
            request, ctx, user, db, tab, error=str(exc), run_v=run_v))
    db.rollback()  # validated; the 402 check runs before anything is stored
    if rep and not form.get("confirm"):   # the total, before anything starts
        total = sum(simrun.scenario_calls(s, rep) for s in chosen)
        return render(request, "scenarios.html", **_scenarios_ctx(
            request, ctx, user, db, tab, run_v=run_v, pending=total))
    await run_in_threadpool(bounds.active_room, request.app.state.settings, db, ctx.org.id)
    tr = simrun.create_scenario_run(db, ctx.project, user.id, target, chosen,
                                    _duration(form), rep)
    db.commit()
    request.app.state.executor.submit(request.app.state, tr.id)
    return redirect(f"/p/{ctx.project.id}/tests/{tr.id}")


@router.post("/p/{pid}/scenarios/schedule", dependencies=[Depends(csrf_guard)])
async def scenarios_schedule(request: Request, ctx: ProjectCtx = Depends(member_ctx),
                             user=Depends(require_user), db: DbSession = Depends(get_db)):
    """The project's scheduled scenario run. The first run is one interval after
    saving; a worker (``python -m hotato.cloud --drain``) queues each due run."""
    form = await request.form()
    cadence = str(form.get("cadence") or "off")
    try:
        if cadence not in simrun.SCENARIO_CADENCES:
            raise simcases.FormError("Pick how often the scenarios run.")
        row = db.get(m.ScenarioSchedule, ctx.project.id)
        if cadence == "off":
            if row is not None:
                row.cadence, row.next_run_at, row.updated_at = "off", None, m.utcnow()
                db.commit()
            return redirect(f"/p/{ctx.project.id}/scenarios?tab=schedule&notice=schedule-off")
        target = _run_target(request, db, ctx, form)
        chosen = _chosen(db, ctx, form.getlist("scenario"))
        dur = _duration(form)
        simrun.create_scenario_run(db, ctx.project, user.id, target, chosen, dur)
        db.rollback()  # the same checks a run makes; nothing is queued now
    except simcases.FormError as exc:
        db.rollback()
        v = dict(_target_values(form), max_duration_s=str(form.get("max_duration_s") or ""),
                 chosen=form.getlist("scenario"))
        return render(request, "scenarios.html", 400, **_scenarios_ctx(
            request, ctx, user, db, "schedule", error=str(exc), v=v))
    row = db.get(m.ScenarioSchedule, ctx.project.id)
    if row is None:
        row = m.ScenarioSchedule(project_id=ctx.project.id)
        db.add(row)
    now = m.utcnow()
    row.cadence, row.target, row.scenario_ids = cadence, target, [s.id for s in chosen]
    row.max_duration_s, row.created_by, row.updated_at = dur, user.id, now
    row.next_run_at = now + dt.timedelta(seconds=simrun.CADENCE_SECONDS[cadence])
    row.last_error = None
    db.commit()
    return redirect(f"/p/{ctx.project.id}/scenarios?tab=schedule&notice=schedule-saved")


@router.get("/p/{pid}/scenarios/{sid}")
def scenario_edit(sid: str, request: Request, ctx: ProjectCtx = Depends(project_ctx),
                  user=Depends(require_user), db: DbSession = Depends(get_db)):
    s = _scenario(db, ctx, sid)
    return _editor(request, ctx, user, db, s, _form_values(s))


@router.post("/p/{pid}/scenarios/{sid}", dependencies=[Depends(csrf_guard)])
async def scenario_update(sid: str, request: Request, ctx: ProjectCtx = Depends(member_ctx),
                          user=Depends(require_user), db: DbSession = Depends(get_db)):
    s = _scenario(db, ctx, sid)
    form = await request.form()
    values = {k: str(form.get(k) or "") for k in _form_values({})}
    try:
        spec = simcases.parse_scenario_form(form)
        if _name_taken(db, ctx, spec["name"], exclude=s.id):
            raise simcases.FormError("A scenario with that name exists; pick another name.")
    except simcases.FormError as exc:
        return _editor(request, ctx, user, db, s, values, error=str(exc), status=400)
    _apply_spec(s, spec, user)
    db.commit()
    return redirect(f"/p/{ctx.project.id}/scenarios/{s.id}?saved=1")


@router.post("/p/{pid}/scenarios/{sid}/delete", dependencies=[Depends(csrf_guard)])
def scenario_delete(sid: str, ctx: ProjectCtx = Depends(member_ctx),
                    db: DbSession = Depends(get_db)):
    s = _scenario(db, ctx, sid)
    tab = "redteam" if s.kind == "redteam" else "scenarios"
    db.delete(s)
    db.commit()
    return redirect(f"/p/{ctx.project.id}/scenarios?tab={tab}&notice=deleted")


@router.get("/p/{pid}/scenarios/{sid}/export.yaml")
def scenario_export(sid: str, ctx: ProjectCtx = Depends(project_ctx),
                    db: DbSession = Depends(get_db)):
    s = _scenario(db, ctx, sid)
    return Response(simcases.dump_yaml(simcases.scenario_snapshot(s)),
                    media_type="application/yaml; charset=utf-8", headers={
                        "Content-Disposition": f'attachment; filename="{_case_file_name(s.name)}"'})


# ----------------------------------------------------------------- evaluators

@router.get("/p/{pid}/evaluators")
def evaluators_page(request: Request, ctx: ProjectCtx = Depends(project_ctx),
                    user=Depends(require_user), db: DbSession = Depends(get_db)):
    return _evaluators_render(request, ctx, user, db)


def _evaluators_render(request, ctx, user, db, *, evals=None, error=None, status=200):
    evals = evals if evals is not None else evaluators.settings(db, ctx.project.id)
    groups = [(key, label, [e for e in evals if e["group"] == key])
              for key, label in evaluators.GROUPS]
    return render(request, "evaluators.html", status, **_base(
        request, ctx, user, db, "evaluators", groups=groups, ops=list(evaluators.OPS),
        applies_labels=evaluators.APPLIES_LABELS, error=error, glossary=timing.glossary(),
        saved=request.query_params.get("saved"),
        cli=[e["cli"] for e in evals if e["enabled"] and e.get("cli")
             and e["group"] in ("assert_packs", "rubric_packs")]))


@router.post("/p/{pid}/evaluators", dependencies=[Depends(csrf_guard)])
async def evaluators_save(request: Request, ctx: ProjectCtx = Depends(member_ctx),
                          user=Depends(require_user), db: DbSession = Depends(get_db)):
    form = await request.form()
    try:
        config = evaluators.parse_form(form)
    except evaluators.FormError as exc:
        return _evaluators_render(request, ctx, user, db, error=str(exc), status=400)
    evaluators.save(db, ctx.project.id, config, user.id)
    db.commit()
    return redirect(f"/p/{ctx.project.id}/evaluators?saved=1")


def eval_panel(db, ctx, source: str, ref_pk: str, results: list) -> dict:
    """What the evaluator panel on a call or case page shows: the results and
    the item's place in the review queue."""
    item = db.scalar(select(m.ReviewItem).where(
        m.ReviewItem.project_id == ctx.project.id, m.ReviewItem.source == source,
        m.ReviewItem.ref_pk == ref_pk))
    return {"results": results, "item": item, "source": source, "ref_pk": ref_pk}


def run_eval_summary(db, ctx, cases, sim_cases) -> list:
    """Per evaluator over a run's cases: how many passed, failed or were measured."""
    evals = evaluators.settings(db, ctx.project.id)
    out: dict = {}
    for c in cases:
        for r in evaluators.evaluate(evals, "case", evaluators.case_metrics(sim_cases.get(c.id)),
                                     evaluators.case_verdicts(c)):
            row = out.setdefault(r["key"], {"label": r["label"], "rule": r["rule"],
                                            "pass": 0, "fail": 0, "other": 0})
            row[r["verdict"] if r["verdict"] in ("pass", "fail") else "other"] += 1
    return list(out.values())


# --------------------------------------------------------------------- review

def _review_item(db, ctx, item_id) -> m.ReviewItem:
    it = db.scalar(select(m.ReviewItem).where(m.ReviewItem.id == item_id,
                                              m.ReviewItem.project_id == ctx.project.id))
    if it is None:
        raise HTTPException(404, "not found")
    return it


def _review_render(request, ctx, user, db, status_filter, item=None, *, error=None, code=200):
    if ctx.can_run and not is_demo(request):
        try:
            if review.flag_by_rules(db, ctx.project.id):
                db.commit()
        except IntegrityError:
            db.rollback()  # a concurrent page load queued the same items first
    q = select(m.ReviewItem).where(m.ReviewItem.project_id == ctx.project.id)
    counts = {s: db.scalar(select(func.count()).select_from(
        q.where(m.ReviewItem.status == s).subquery())) or 0 for s in ("open", "done")}
    rows = db.scalars(q.where(m.ReviewItem.status == status_filter)
                      .order_by(m.ReviewItem.flagged_at.desc()).limit(200)).all()
    labels = {e["key"]: e["label"] for e in evaluators.catalogue()}
    detail = None
    if item is not None:
        call, case, sc = review.subject(db, item)
        mo = review.moment(db, request.app.state.settings, item)
        if call is not None:
            results = evaluators.for_call(db, ctx.project.id, call)
            href = f"/p/{ctx.project.id}/calls/{call.id}"
            tl = call.timeline if isinstance(call.timeline, dict) else None
        elif case is not None:
            results = evaluators.for_case(db, ctx.project.id, case, sc)
            href = f"/p/{ctx.project.id}/tests/{case.test_run_pk}/cases/{case.id}"
            tl = sc.timeline if sc is not None and isinstance(sc.timeline, dict) else None
        else:
            results, href, tl = [], None, None
        reviewer = db.get(m.User, item.reviewed_by) if item.reviewed_by else None
        detail = {"results": results, "href": href, "timeline": tl, "moment": mo,
                  "has_audio": mo["audio"] is not None, "reviewer": reviewer,
                  "files": bool(review.fixture_files(request.app.state.settings, item))}
    return render(request, "review.html", code, **_base(
        request, ctx, user, db, "review", rows=rows, counts=counts, status=status_filter,
        item=item, detail=detail, error=error, reason_label=review.reason_label,
        rule_labels=labels, expects=review.EXPECTS, saved=request.query_params.get("saved")))


@router.get("/p/{pid}/review")
def review_queue(request: Request, status: str = "open", ctx: ProjectCtx = Depends(project_ctx),
                 user=Depends(require_user), db: DbSession = Depends(get_db)):
    return _review_render(request, ctx, user, db, status if status in ("open", "done") else "open")


@router.post("/p/{pid}/review/flag", dependencies=[Depends(csrf_guard)])
def review_flag(source: str = Form(""), ref_pk: str = Form(""),
                ctx: ProjectCtx = Depends(member_ctx), user=Depends(require_user),
                db: DbSession = Depends(get_db)):
    if source == "call":
        c = _call(db, ctx, ref_pk)
        title, run_pk = f"Call {c.call_id}", None
    elif source == "case":
        case = db.scalar(select(m.TestCaseRow).where(m.TestCaseRow.id == ref_pk,
                                                     m.TestCaseRow.project_id == ctx.project.id))
        if case is None:
            raise HTTPException(404, "not found")
        title, run_pk = case.name, case.test_run_pk
    else:
        raise HTTPException(400, "source must be call or case")
    item, _ = review.flag(db, ctx.project.id, source, ref_pk, title=title, run_pk=run_pk,
                          user_id=user.id)
    db.commit()
    return redirect(f"/p/{ctx.project.id}/review/{item.id}")


@router.get("/p/{pid}/review/{item_id}")
def review_detail(item_id: str, request: Request, ctx: ProjectCtx = Depends(project_ctx),
                  user=Depends(require_user), db: DbSession = Depends(get_db)):
    item = _review_item(db, ctx, item_id)
    return _review_render(request, ctx, user, db, item.status, item)


@router.post("/p/{pid}/review/{item_id}", dependencies=[Depends(csrf_guard)])
def review_label(item_id: str, request: Request, correct: str = Form(""),
                 expected: str = Form(""), note: str = Form(""), fixture: str = Form(""),
                 ctx: ProjectCtx = Depends(member_ctx), user=Depends(require_user),
                 db: DbSession = Depends(get_db)):
    item = _review_item(db, ctx, item_id)
    if correct not in ("", "yes", "no") or expected not in ("",) + review.EXPECTS:
        return _review_render(request, ctx, user, db, item.status, item, code=400,
                              error="Pick correct or incorrect, and yield or hold, from the form.")
    review.label(db, request.app.state.settings, item, user,
                 correct={"yes": True, "no": False}.get(correct), expected=expected or None,
                 note=note, make_fixture=bool(fixture))
    db.commit()
    return redirect(f"/p/{ctx.project.id}/review/{item.id}?saved=1")


@router.get("/p/{pid}/review/{item_id}/fixture.zip")
def review_fixture(item_id: str, request: Request, ctx: ProjectCtx = Depends(project_ctx),
                   db: DbSession = Depends(get_db)):
    item = _review_item(db, ctx, item_id)
    files = review.fixture_files(request.app.state.settings, item)
    if not files:
        raise HTTPException(404, "no fixture was written for this item")
    from . import export
    budget = bounds.Budget(request.app.state.settings)

    def write(zf):
        for path, arc in files:
            budget.copy_file(zf, path, arc)

    return export.archive(f"{item.fixture_id}.zip", write)


# ------------------------------------------------------- alert rules as a form

RULE_INCIDENT_TYPES = ("any", "barge-in", "talk-over", "dead-air", "latency-spike",
                       "echo-suspected")


def rule_form_ctx() -> dict:
    from .. import monitor as _mon
    return {"rule_metrics": rules_mod.form_metrics(), "rule_ops": rules_mod.form_ops(),
            "rule_stats": tuple(rules_mod.STAT_LABELS.items()),
            "rule_incidents": RULE_INCIDENT_TYPES, "rule_severities": _mon.SEVERITIES,
            "rule_error": None, "rule_v": {"kind": "metric", "cooldown_min": "15",
                                           "channels": [], "agents": [], "resolve": True,
                                           "trend_dir": "falls", "trend_unit": "units",
                                           "baseline_calls": "50", "recent_calls": "20"}}


def _whole(form, key: str, what: str, *, lo: int = 1) -> int:
    text = str(form.get(key) or "").strip()
    try:
        n = int(text)
    except ValueError:
        raise schemas.SchemaError(f"{what} is a whole number.") from None
    if n < lo:
        raise schemas.SchemaError(f"{what} is at least {lo}.")
    return n


def parse_rule_form(form, existing: list, *, preview: bool = False) -> dict:
    """One alert rule from the form fields, in the saved-rules shape. ``preview``
    asks for the rule as far as it is filled in: no channel needed, no id clash."""
    from .. import monitor as _mon
    kind = str(form.get("kind") or "metric")
    rid = str(form.get("rule_id") or "").strip()[:100]
    window = None
    if kind in ("metric", "trend"):
        metric = str(form.get("metric") or "")
        if metric not in _mon.METRICS:
            raise schemas.SchemaError("Pick a metric from the list.")
        if metric in schemas.RETIRED_METRICS:
            raise schemas.SchemaError("The stability score is retired; pick another metric.")
    if kind == "metric":
        op = str(form.get("op") or "")
        if op not in _mon.OPS:
            raise schemas.SchemaError("Pick an operator from the list.")
        val = _float_or_none(str(form.get("value") or ""))
        if val is None:
            raise schemas.SchemaError("The threshold is a number.")
        when = {"metric": metric, "op": op, "value": val}
        stat = str(form.get("stat") or "")
        if stat:
            if stat not in _mon.STATS:
                raise schemas.SchemaError("Pick a statistic from the list.")
            when["stat"] = stat
            window = {"calls": _whole(form, "window_calls",
                                      f"The number of calls the {rules_mod.STAT_LABELS[stat]} "
                                      "is taken over")}
            if str(form.get("window_min_calls") or "").strip():
                window["min_calls"] = _whole(form, "window_min_calls", "The call count to wait for")
                if window["min_calls"] > window["calls"]:
                    raise schemas.SchemaError("Wait for no more calls than the window holds.")
        rid = rid or metric.replace("_", "-") + (f"-{stat}" if stat else "")
    elif kind == "trend":
        amount = _float_or_none(str(form.get("trend_amount") or ""))
        if amount is None or amount <= 0:
            raise schemas.SchemaError("The change is a number above zero.")
        if str(form.get("trend_dir") or "") not in ("rises", "falls"):
            raise schemas.SchemaError("Say whether the metric rises or falls.")
        sign = 1 if form.get("trend_dir") == "rises" else -1
        key = "delta_pct" if str(form.get("trend_unit") or "") == "percent" else "delta"
        when = {"drift": {"metric": metric,
                          "baseline_calls": _whole(form, "baseline_calls", "The baseline size"),
                          "recent_calls": _whole(form, "recent_calls", "The recent window"),
                          key: sign * amount}}
        rid = rid or f"{metric.replace('_', '-')}-trend"
    elif kind == "incident":
        itype, sev = str(form.get("incident_type") or ""), str(form.get("severity") or "")
        if itype not in RULE_INCIDENT_TYPES or sev not in _mon.SEVERITIES:
            raise schemas.SchemaError("Pick an incident type and a severity from the lists.")
        when = {"incident_type": itype, "severity_at_least": sev}
        rid = rid or f"{itype}-{sev}"
    else:
        raise schemas.SchemaError("Pick a metric or an incident condition.")
    calls, hits = (str(form.get(k) or "").strip() for k in ("window_calls", "window_hits"))
    if kind in ("incident", "metric") and window is None and (calls or hits):
        try:
            window = {"calls": int(calls), "min_hits": int(hits or 1)}
        except ValueError:
            raise schemas.SchemaError("The window is two whole numbers.") from None
    try:
        cooldown = int(str(form.get("cooldown_min") or "15"))
    except ValueError:
        raise schemas.SchemaError("The cooldown is a whole number of minutes.") from None
    chans = [c for c in form.getlist("channels") if c]
    if not chans and not preview:
        raise schemas.SchemaError("Pick at least one channel.")
    rule = {"id": rid, "when": when, "window": window, "channels": chans,
            "cooldown_min": cooldown}
    agents = [a.strip() for a in form.getlist("rule_agent") if a and a.strip()]
    if agents:
        rule["agents"] = agents
    if form.get("resolve_sent") and not form.get("resolve"):
        rule["resolve"] = False
    return schemas.validate_rules(([] if preview else list(existing)) + [rule])[-1]


@router.get("/p/{pid}/alerts/rules/preview")
def alert_rule_preview(request: Request, ctx: ProjectCtx = Depends(project_ctx),
                       db: DbSession = Depends(get_db)):
    """The rule the form describes so far, as one plain sentence (JSON), for the
    form's live preview. Reads nothing but the query; any member of the project
    may ask."""
    try:
        rule = parse_rule_form(request.query_params, [], preview=True)
    except schemas.SchemaError as exc:
        msg = str(exc).split(": ", 1)[-1]
        return JSONResponse({"sentence": None, "error": f"{msg[:1].upper()}{msg[1:]}"})
    names = _agent_names(request, db, ctx)[0]
    return JSONResponse({"sentence": rules_mod.sentence(rule, metric_label, names),
                         "error": None})


def _agent_names(request, db, ctx) -> tuple:
    """({agent id: name}, [{"id", "name"}]): the agents of this project's saved
    connections and stored calls, for the rule form and the tables. A platform
    that cannot be listed leaves its agents shown by id."""
    try:
        rows, _notes = agents_mod.rows(db, request.app.state.vault, ctx.project.id,
                                       lister=_agent_lister(request))
    except Exception:  # noqa: BLE001 - names are a nicety; the page never fails for them
        rows = []
    names, choices = {}, []
    for r in rows:
        if not r["agent_id"]:
            continue
        if r["name"] and not names.get(r["agent_id"]):
            names[r["agent_id"]] = r["name"]
        # one choice per platform and agent: the same id on two platforms stays apart
        if not any(c["id"] == r["agent_id"] and c["stack"] == r["stack"] for c in choices):
            choices.append({"id": r["agent_id"], "name": r["name"] or "",
                            "stack": r["stack"], "platform": r["platform"],
                            "ref": f"{r['stack']}:{r['agent_id']}"})
    return {k: v for k, v in names.items() if v}, choices[:200]


@router.post("/p/{pid}/alerts/rules", dependencies=[Depends(csrf_guard)])
async def alert_rule_add(request: Request, ctx: ProjectCtx = Depends(member_ctx),
                         user=Depends(require_user), db: DbSession = Depends(get_db)):
    form = await request.form()
    row = _rules_row(db, ctx)
    existing = list(row.rules) if row is not None and isinstance(row.rules, list) else []
    try:
        rule = parse_rule_form(form, existing)
    except schemas.SchemaError as exc:
        msg = str(exc)
        if msg.startswith("$["):
            msg = msg.split(": ", 1)[-1]
            msg = f"Rule: {msg[:1].upper()}{msg[1:]}."
        v = {k: str(form.get(k) or "") for k in (
            "kind", "rule_id", "metric", "op", "value", "incident_type", "severity",
            "window_calls", "window_hits", "cooldown_min", "stat", "window_min_calls",
            "trend_dir", "trend_unit", "trend_amount", "baseline_calls", "recent_calls")}
        v["channels"] = form.getlist("channels")
        v["agents"] = form.getlist("rule_agent")
        v["resolve"] = bool(form.get("resolve")) or not form.get("resolve_sent")
        return render(request, "alerts.html", 400, **_alerts_ctx(
            request, ctx, user, db, rule_error=msg, rule_v=v))
    if row is None:
        row = m.ProjectRules(project_id=ctx.project.id, rules=[])
        db.add(row)
    row.rules, row.updated_at, row.updated_by = existing + [rule], m.utcnow(), user.id
    db.commit()
    return redirect(f"/p/{ctx.project.id}/alerts?saved=1")


@router.post("/p/{pid}/alerts/rules/{rule_id}/delete", dependencies=[Depends(csrf_guard)])
def alert_rule_delete(rule_id: str, ctx: ProjectCtx = Depends(member_ctx),
                      user=Depends(require_user), db: DbSession = Depends(get_db)):
    row = _rules_row(db, ctx)
    if row is not None and isinstance(row.rules, list):
        row.rules = [r for r in row.rules if r.get("id") != rule_id]
        row.updated_at, row.updated_by = m.utcnow(), user.id
        db.commit()
    return redirect(f"/p/{ctx.project.id}/alerts?saved=1")


# ------------------------------------------------------------ background jobs
# Pull calls now, test-set runs and webhook calls run as jobs (jobs.py); the
# pages poll a job's status document.

def _pull_view(request, db, ctx) -> dict:
    """The pull job a page was sent back with (``?job=``): while it runs, the
    page polls it; once finished, its result shows like a pull's."""
    out = {"pull_job": None, "pull_notice": None, "pull_error": None}
    jid = request.query_params.get("job", "")
    job = jobs.get(db, ctx.project.id, jid) if jid else None
    if job is None or job.kind != jobs.PULL:
        return out
    if job.status in jobs.ACTIVE:
        jobs.reap(db, job)
    out["pull_job"], out["pull_provider"] = job, (job.payload or {}).get("provider")
    if job.status == "done":
        out["pull_result"] = job.result or {}
    elif job.status in jobs.FINISHED:
        out["pull_result"] = {"status": "error", "error": job.error or "the pull stopped",
                              "notes": []}
    if request.query_params.get("already") == "1":
        out["pull_notice"] = ("A pull for this project was already running, so no second "
                              "one was started; this is that pull.")
    return out


def _start_testset(request, db, ctx, user) -> tuple:
    """Start a re-measure of the project's test set as a job: ``(job, created,
    error)``. ``error`` is the rate-limit message (no job then)."""
    try:
        job, created = jobs.start(db, ctx.project.id, user.id if user else None, jobs.TESTSET)
    except jobs.RateLimited as exc:
        return None, False, exc.message
    if created:
        jobs.submit(request.app.state, job.id)
    return job, created, None


@router.get("/p/{pid}/jobs/{job_id}")
def job_status(job_id: str, ctx: ProjectCtx = Depends(project_ctx),
               db: DbSession = Depends(get_db)):
    """A background job's status document (jobs.status_doc), for the pages
    that poll it."""
    job = jobs.get(db, ctx.project.id, job_id)
    if job is None:
        raise HTTPException(404, "not found")
    if job.status in jobs.ACTIVE:
        jobs.reap(db, job)
    return JSONResponse(jobs.status_doc(job))


@router.post("/p/{pid}/agents/refresh", dependencies=[Depends(csrf_guard)])
def agents_refresh(request: Request, ctx: ProjectCtx = Depends(project_ctx),
                   db: DbSession = Depends(get_db)):
    """Refresh: drop the project's cached platform agent lists, so the Agents
    page lists them again from each platform."""
    cache = getattr(request.app.state, "agent_cache", None)
    if cache is not None:
        cache.forget(agents_mod.connection_keys(db, request.app.state.vault, ctx.project.id))
    return redirect(f"/p/{ctx.project.id}/agents?refreshed=1")


# ---------------------------------------------------- access-log redaction
# A platform that cannot set headers sends the webhook token as ?token=. The
# token must never reach a log line, so the server's access log (uvicorn's
# "uvicorn.access" logger, which the app's serve command leaves off but a
# deployment may turn on) is filtered to redact it.

ACCESS_LOGGERS = ("uvicorn.access", "gunicorn.access")


class TokenRedactFilter(logging.Filter):
    """Redacts link and webhook secrets in a log record's message and args."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str):
            record.msg = redact_token_query(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(redact_token_query(a) if isinstance(a, str) else a
                                for a in record.args)
        elif isinstance(record.args, dict):
            record.args = {k: redact_token_query(v) if isinstance(v, str) else v
                           for k, v in record.args.items()}
        return True


def install_log_redaction() -> None:
    """Add :class:`TokenRedactFilter` to the access loggers, once."""
    for name in ACCESS_LOGGERS:
        lg = logging.getLogger(name)
        if not any(isinstance(f, TokenRedactFilter) for f in lg.filters):
            lg.addFilter(TokenRedactFilter())


# ------------------------------------------------- OTLP/HTTP trace receiver

@router.post("/v1/traces")
async def otlp_traces(request: Request, db: DbSession = Depends(get_db)):
    """OpenTelemetry traces over OTLP/HTTP (JSON or protobuf, gzip or none),
    scoped by the project API token in the bearer header. Each conversation
    joins the call whose id it carries, or a new call; its per-stage latency
    is recomputed (otlp.py, docs/OTEL-VOICE-CONVENTIONS.md)."""
    from . import otlp
    return await otlp.receive(request, db)


@router.get("/p/{pid}/calls/{call_pk}/trace")
def call_trace_page(call_pk: str, request: Request, ctx: ProjectCtx = Depends(project_ctx),
                    user=Depends(require_user), db: DbSession = Depends(get_db)):
    """A call's OpenTelemetry trace: latency by stage (P50, P95, n), every
    turn's stages with the span each value was read from, the span waterfall."""
    from . import otlp
    c = _call(db, ctx, call_pk)
    row = otlp.call_trace(db, c)
    if row is None:
        raise HTTPException(404, "this call has no OpenTelemetry trace")
    return render(request, "call_trace.html", **_base(
        request, ctx, user, db, "calls", call=c, trace=otlp.view(row),
        waterfall=otlp.waterfall_svg(row)))


def _otlp_view(db, c: m.Call):
    """The call page's latency-by-stage card data, when the call has a trace."""
    from . import otlp
    return otlp.view(otlp.call_trace(db, c))
