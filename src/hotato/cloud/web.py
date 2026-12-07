"""Browser pages. Every route that touches a project goes through
``deps.project_ctx`` (membership-checked); every POST carries ``csrf_guard``."""

from __future__ import annotations

import datetime as dt
import hmac
import json
import logging
import os
import re
import time
from typing import Optional
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, PlainTextResponse
from fastapi.routing import APIRoute
from sqlalchemy import func, select
from sqlalchemy.orm import Session as DbSession

from . import agents as agents_mod
from . import (
    connections,
    jobs,
    monitoring,
    plans,
    queries,
    schemas,
    simrun,
    upload,
    usage,
)
from . import db as m
from .account import check_new_password
from .api import _json_body
from .deps import (
    ANON_COOKIE,
    SESSION_COOKIE,
    ProjectCtx,
    base_ctx,
    bearer,
    check_token,
    client_ip,
    csrf_guard,
    current_user,
    end_demo,
    ensure_not_deleting,
    ensure_not_suspended,
    get_db,
    member_ctx,
    note_attempt,
    owner_ctx,
    project_ctx,
    public_base,
    redirect,
    render,
    require_user,
    safe_next,
    session_user,
    start_session,
    throttled,
    user_projects,
)
from .security import (
    hash_password,
    retell_signature_ok,
    sha256_hex,
    verify_password,
)

router = APIRouter()
_EMAIL = re.compile(r"^[^@\s]{1,64}@[^@\s]{1,255}\.[^@\s]{2,}$")



def _settings_ctx(request, ctx, user, db, **extra):
    """The settings page context (settingsroutes), for the forms here that
    render it again with an error."""
    from .settingsroutes import _settings_ctx as settings_ctx

    return settings_ctx(request, ctx, user, db, **extra)


def _new_token(*a, **kw):
    """A project API token (teamroutes), for the webhook tokens set up here."""
    from .teamroutes import _new_token as new_token

    return new_token(*a, **kw)

# ------------------------------------------------------------- static + health

@router.get("/health")  # Cloud Run reserves /healthz on run.app; external checks use this
@router.get("/healthz")
def healthz(db: DbSession = Depends(get_db)):
    db.execute(select(1))
    return {"ok": True}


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
    """The one line the sign-in and sign-up pages say about hotato, and the
    free allowance when plans are on (plans.py is the one source of the number)."""
    free = plans.PLANS[plans.DEFAULT_PLAN].scored_calls if request.app.state.settings.plans else None
    return {"free_calls": free}


@router.get("/login")
def login_form(request: Request, next: str = "/", db: DbSession = Depends(get_db)):
    if session_user(request, db):
        resp = redirect(safe_next(next))
    else:
        resp = render(request, "login.html", next=safe_next(next), error=None, **_landing(request))
    end_demo(request, resp)
    return resp


@router.post("/login", dependencies=[Depends(csrf_guard)])
def login(request: Request, email: str = Form(""), password: str = Form(""),
          next: str = Form("/"), db: DbSession = Depends(get_db)):
    email = email.strip().lower()[:320]
    ip_key, em_key = f"login-ip:{client_ip(request)}", "login-em:" + sha256_hex(email)[:40]
    if throttled(db, ip_key, 20, 15) or throttled(db, em_key, 8, 15):
        return render(request, "login.html", 429, **_landing(request), next=safe_next(next),
                      error="Too many sign-in attempts. Wait 15 minutes and try again.")
    u = db.scalar(select(m.User).where(m.User.email == email))
    now = m.utcnow()
    if u is not None and u.locked_until is not None and u.locked_until > now:
        note_attempt(db, ip_key)
        return render(request, "login.html", 429, **_landing(request), next=safe_next(next),
                      error="Too many sign-in attempts. Wait a few minutes and try again.")
    ok = verify_password(u.pw_hash if u else None, password)
    if not (u and ok):
        note_attempt(db, ip_key)
        note_attempt(db, em_key)
        if u is not None:
            lock_after_failure(u, now)
            db.commit()
        return render(request, "login.html", 401, **_landing(request), next=safe_next(next),
                      error="Email or password is wrong.")
    u.failed_logins, u.locked_until = 0, None
    db.commit()
    from . import mfa
    return mfa.after_first_factor(request, db, u, next, method="password")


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
    raw = request.cookies.get(SESSION_COOKIE)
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
    """The new account's organisation and Default project; on a self-serve install
    with plans on, the organisation starts on Free (plans.DEFAULT_PLAN)."""
    org, proj = create_org_with_project(db, user, org_name)
    st = request.app.state.settings
    if st.allow_signup and st.plans:  # not the always-allowed first user of a closed install
        db.add(m.OrgBilling(org_id=org.id, external_id=m.SELF_SERVE_PREFIX + org.id,
                            plan=plans.DEFAULT_PLAN))
    return org, proj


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
    key = f"signup:{client_ip(request)}"
    email, org_name = email.strip().lower()[:320], org_name.strip()[:200]
    err = None
    if throttled(db, key, 10, 60):
        err = "Too many sign-ups from this address. Try again later."
    elif not first_token_ok(request, db, token):
        note_attempt(db, key)
        return signup_page(request, db, 403, error=FIRST_TOKEN_ERROR)
    elif not _email_ok(email):
        err = "Enter a valid email address."
    elif check_new_password(request, password, email):
        err = check_new_password(request, password, email)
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
    inv = db.scalar(select(m.Invite).where(m.Invite.token_hash == sha256_hex(token)))
    if inv is None or inv.used_at is not None or inv.expires_at < m.utcnow():
        return None
    return inv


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
    if user is None or not db.scalar(select(m.Membership).where(
            m.Membership.org_id == inv.org_id, m.Membership.user_id == user.id)):
        usage.enforce_seat(request, db, inv.org_id)  # before any account is created
    resp = None
    if user is None:
        key = f"invite:{client_ip(request)}"
        email = email.strip().lower()[:320]
        err = None
        if throttled(db, key, 10, 60):
            err = "Too many attempts. Try again later."
        elif not _email_ok(email):
            err = "Enter a valid email address."
        elif check_new_password(request, password, email):
            err = check_new_password(request, password, email)
        elif db.scalar(select(m.User).where(m.User.email == email)):
            err = "That email already has an account. Sign in, then open this link again."
        if err:
            note_attempt(db, key)
            return render(request, "invite.html", 400, user=None, invite=inv, org=org,
                          error=err, token=token)
        user = _create_account(db, email, password)
        resp = True
    if not db.scalar(select(m.Membership).where(m.Membership.org_id == inv.org_id,
                                                m.Membership.user_id == user.id)):
        db.add(m.Membership(org_id=inv.org_id, user_id=user.id, role=inv.role))
    inv.used_at = m.utcnow()
    db.commit()
    first = db.scalar(select(m.Project).where(m.Project.org_id == inv.org_id)
                      .order_by(m.Project.created_at))
    target = f"/p/{first.id}/" if first else "/"
    if resp:
        from . import mfa
        return mfa.after_first_factor(request, db, user, target, method="invite")
    return redirect(target)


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


# ------------------------------------------------------------------- overview

@router.get("/p/{pid}/")
def overview(request: Request, ctx: ProjectCtx = Depends(project_ctx),
             user=Depends(require_user), db: DbSession = Depends(get_db)):
    ov = queries.overview(db, ctx.project.id)
    n_samples = sample_calls(db, ctx)
    # the sample calls are the demo's, not the customer's: they never stand in
    # for a first call of their own
    own_calls = max(0, (ov["total_calls"] or 0) - n_samples)
    if _needs_setup(request, db, ctx, ov, own_calls):
        return render(request, "onboarding.html", **_onboarding_ctx(request, ctx, user, db))
    return render(request, "overview.html", **base_ctx(request, ctx, user, db, "overview", ov=ov,
                                                    n_samples=n_samples, own_calls=own_calls))


def _monitor_conns(db, project_id):
    """The saved connections a monitor can pull from: [(provider, label)]."""
    have = set(db.scalars(select(m.Connection.provider).where(
        m.Connection.project_id == project_id,
        m.Connection.provider.in_(monitoring.PROVIDERS))))
    return [(p, connections.PROVIDERS[p]) for p in monitoring.PROVIDERS if p in have]


def _monitor_row(db, project_id) -> m.ProjectMonitor:
    row = db.get(m.ProjectMonitor, project_id)
    if row is None:
        row = m.ProjectMonitor(project_id=project_id, schedule="off", state={})
        db.add(row)
    return row


# ---- connect: save a key only after the vendor accepts it (field E, gap 6/7)

class KeyRefused(Exception):
    """The key was not saved; ``args[0]`` is the sentence to show."""


def connect_key(request: Request, ctx: ProjectCtx, user, db: DbSession, provider: str,
                api_key: str):
    """Test ``api_key`` against the platform through the app's connection test and
    save it only when the platform accepts it (KeyRefused otherwise: nothing is
    stored, so a rejected key never shows as saved). On success, a platform the
    monitor can pull from also gets the scheduled monitor ON (when nobody set one)
    and a backfill pull of its recent calls queued at once. Returns the pull job
    id or None."""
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
    if provider in monitoring.PROVIDERS:
        mon = _monitor_row(db, ctx.project.id)
        if mon.schedule == "off" and mon.provider in (None, provider):
            mon.provider, mon.schedule, mon.next_run_at = provider, "hourly", None
            mon.updated_at, mon.updated_by = m.utcnow(), user.id
    db.commit()
    if provider in monitoring.PROVIDERS and ctx.can_run:
        try:
            job, created = jobs.start(db, ctx.project.id, user.id, jobs.PULL,
                                      {"provider": provider})
            if created:
                jobs.submit(request.app.state, job.id)
            job_id = job.id
        except jobs.RateLimited:
            job_id = None
    return job_id


@router.post("/p/{pid}/settings/connections", dependencies=[Depends(csrf_guard)])
def connection_save(request: Request, provider: str = Form(""), api_key: str = Form(""),
                    ctx: ProjectCtx = Depends(owner_ctx), user=Depends(require_user),
                    db: DbSession = Depends(get_db)):
    try:
        job_id = connect_key(request, ctx, user, db, provider, api_key)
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
               ingest_providers=monitoring.WEBHOOK_PROVIDERS)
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
    c = base_ctx(request, ctx, user, db, "overview", conns=conns, provider=provider,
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
    c.update(extra)
    return c


@router.get("/p/{pid}/onboarding")
def onboarding(request: Request, ctx: ProjectCtx = Depends(project_ctx),
               user=Depends(require_user), db: DbSession = Depends(get_db)):
    return render(request, "onboarding.html", **_onboarding_ctx(request, ctx, user, db))


@router.post("/p/{pid}/onboarding/connection", dependencies=[Depends(csrf_guard)])
def onboarding_connection(request: Request, provider: str = Form(""), api_key: str = Form(""),
                          ctx: ProjectCtx = Depends(owner_ctx), user=Depends(require_user),
                          db: DbSession = Depends(get_db)):
    """Step 2: test the key against the platform and save it only when accepted;
    the backfill pull starts at once and the page follows it."""
    if provider not in connections.PROVIDERS:
        raise HTTPException(400, "pick a platform")
    try:
        job_id = connect_key(request, ctx, user, db, provider, api_key)
    except KeyRefused as exc:
        return render(request, "onboarding.html", 400, **_onboarding_ctx(
            request, ctx, user, db, provider, key_error=str(exc)))
    q = {"provider": provider, **({"job": job_id} if job_id else {})}
    return redirect(f"/p/{ctx.project.id}/onboarding?{urlencode(q)}#pull")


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
    usage.enforce(request, db, ctx.org.id, "sim_minutes", 1 / 60)
    tr = simrun.create_run(db, ctx.project, user, spec)
    db.commit()
    st.executor.submit(st, tr.id)
    return redirect(f"/p/{ctx.project.id}/tests/{tr.id}")


WEBHOOK_TOKEN_NAMES = {"vapi": "vapi webhook"}
WEBHOOK_REGISTER_LIMIT = (6, 10)     # runs per project per minutes


def _webhook_token(db, vault, project_id: str, provider: str, user_id: str):
    """(raw token, ApiToken row, minted) for a platform's webhook header: the one
    stored for the project while it is still live, else a new one (kept encrypted
    on the monitor row so a re-run reuses it instead of minting another)."""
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
    raw, tok = _new_token(db, project_id, WEBHOOK_TOKEN_NAMES[provider], ["ingest"], None,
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
    base = public_base(request)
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
                token, token_row, minted = _webhook_token(
                    db, request.app.state.vault, ctx.project.id, provider, user.id)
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
    c = base_ctx(request, ctx, user, db, "overview", results=None, upload_error=None,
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
            if declared.isdigit() and int(declared) > upload.MAX_BODY_BYTES:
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
    with _tf.TemporaryDirectory(prefix="hotato-up-") as work:
        for i, f in enumerate(files):
            name = upload.safe_name(f.filename)
            if not upload.extension_ok(name):
                results.append({"name": name, "status": "unsupported", "pk": None})
                continue
            dest, size = os.path.join(work, f"{i}-{name}"), 0
            # open-ok: a path we just made inside our own temp folder
            with open(dest, "wb") as out:
                while True:
                    chunk = f.file.read(1 << 20)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > upload.MAX_BYTES:
                        break
                    out.write(chunk)
            if size > upload.MAX_BYTES:
                results.append({"name": name, "status": "too_big", "pk": None})
                continue
            usage.enforce(request, db, ctx.org.id, "scored_calls", 1)
            got = upload.score_file(request.app.state, db, ctx.project, dest, name)
            results.append({"name": name, **got})
    return _upload_page(request, ctx, user, db, results=results)


router.add_api_route("/p/{pid}/upload", upload_recordings, methods=["POST"],
                     dependencies=[Depends(csrf_guard)], route_class_override=CappedUploadRoute)


# ---------------------------------------------------------------------- agents

@router.get("/p/{pid}/agents")
def agents_page(request: Request, ctx: ProjectCtx = Depends(project_ctx),
                user=Depends(require_user), db: DbSession = Depends(get_db)):
    rows, notes = agents_mod.rows(db, request.app.state.vault, ctx.project.id,
                                  lister=_agent_lister(request))
    return render(request, "agents.html", **base_ctx(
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
    return render(request, "agent.html", **base_ctx(
        request, ctx, user, db, "agents", stack=stack, agent_id=agent_id, calls=calls,
        platform=connections.stack_label(stack),
        stats=s.get((stack, agent_id)) or {"last_ts": None, "calls_7d": 0, "pass_rate": None}))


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
            ensure_not_suspended(request, db, project.org_id)
            ensure_not_deleting(db.get(m.Org, project.org_id), project)
            return project
    if raw.strip():
        tok = check_token(request, db, raw.strip(), "ingest")
        project = db.get(m.Project, pid) if tok.project_id == pid else None
        if project is None:
            raise HTTPException(404, "not found")
        ensure_not_suspended(request, db, project.org_id)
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
        raw_body = await request.body()
        project = _ingest_project(request, pid, db, provider, raw_body)
        body = await _json_body(request)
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


# --------------------------------------------------------------- sample data
# Copies of the demo's failing calls in an owner's own project (samples.py).

from . import samples as samples_mod  # noqa: E402


def sample_calls(db, ctx: ProjectCtx) -> int:
    """How many sample calls the project holds (the Calls and Overview note)."""
    return samples_mod.count(db, ctx.project.id)


@router.post("/p/{pid}/samples/delete", dependencies=[Depends(csrf_guard)])
def samples_remove(request: Request, ctx: ProjectCtx = Depends(owner_ctx),
                   db: DbSession = Depends(get_db)):
    """Remove sample data: the project's sample calls and their recordings."""
    n = samples_mod.remove(request.app.state.settings, db, ctx.project.id)
    note = f"Removed {n} sample call{'s' if n != 1 else ''}." if n else "No sample calls to remove."
    return redirect(f"/p/{ctx.project.id}/calls?" + urlencode({"notice": note}))


# ------------------------------------------------------------------ scenarios
# Scenarios, personas and red-team probes; their runs, schedule and YAML.


from .deps import member_ctx  # noqa: E402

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

_TOKEN_QUERY = re.compile(r"((?:^|[?&])token=)[^&#\s\"']*", re.IGNORECASE)
REDACTED = "[redacted]"
ACCESS_LOGGERS = ("uvicorn.access", "gunicorn.access")


def redact_token_query(text: str) -> str:
    """``text`` with every ``token=`` query value replaced by ``[redacted]``."""
    return _TOKEN_QUERY.sub(lambda mo: mo.group(1) + REDACTED, text)


class TokenRedactFilter(logging.Filter):
    """Redacts ``token=`` query values in a log record's message and args."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.msg, str) and "token=" in record.msg.lower():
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
    is recomputed (otlp.py, docs/OTEL.md)."""
    from . import otlp
    return await otlp.receive(request, db)



# The page routes by area moved to their own modules (callroutes, reviewroutes,
# alertroutes, simroutes, teamroutes, billingroutes, settingsroutes). The public
# names other code imported from here still resolve, from their new module.
_MOVED = {"FAULT_NAMES": "alertroutes", "METRIC_LABELS": "alertroutes",
          "metric_label": "alertroutes", "read_alert_history": "alertroutes",
          "with_query": "billingroutes", "contact_href": "billingroutes",
          "upgrade_href": "billingroutes", "eval_panel": "reviewroutes",
          "run_eval_summary": "reviewroutes", "writer_ctx": "deps"}


def __getattr__(name: str):
    if name == "_base":
        return base_ctx
    if name not in _MOVED:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib

    return getattr(importlib.import_module(f"{__package__}.{_MOVED[name]}"), name)
