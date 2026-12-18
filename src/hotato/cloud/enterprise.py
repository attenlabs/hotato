"""The workspace Security page and the enterprise routes, wired in once by
``install`` (app.py): single sign-on (oidc.py), the audit log (audit.py),
retention (retention.py), PII redaction (redact.py) and bulk export (export.py).

Every route here is for a workspace owner: a member or viewer gets 403, anyone
else 404 (ids never leak). Every POST carries ``csrf_guard``.
"""

from __future__ import annotations

import datetime as dt
import os
import secrets
from typing import Optional

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.orm import Session as DbSession

from . import audit, export, oidc, redact, retention, saml
from . import db as m
from .deps import AUDIT_ROLES, ROLES, csrf_guard, get_db, owner_now, redirect, render, require_user

router = APIRouter()
ROLES_JIT = ("member", "viewer")
AUDIT_PAGE = 100


def install(app) -> None:
    """Routes and the audit middleware; the one call app.py makes."""
    app.include_router(router)
    app.include_router(oidc.router)
    app.include_router(saml.router)
    app.add_middleware(audit.AuditMiddleware, state_getter=lambda: app.state)


def owner_org(org_id: str, user: m.User, db: DbSession) -> m.Org:
    mem = db.scalar(select(m.Membership).where(m.Membership.org_id == org_id,
                                               m.Membership.user_id == user.id))
    org = db.get(m.Org, org_id) if mem else None
    if org is None:
        raise HTTPException(404, "not found")
    if mem.role != "owner":
        raise HTTPException(403, "only an organisation owner can do this")
    return org


def owner_change(request: Request, db: DbSession, org_id: str, user: m.User) -> m.Org:
    """owner_org for a change that ends sessions, sets roles or makes a directory
    token: it holds the workspace (deps.owner_now) before anything else is read, so
    the locks are always taken in the same order."""
    org = owner_org(org_id, user, db)
    owner_now(request, db, org.id, user.id)
    return org


def _page(request: Request, db: DbSession, org: m.Org, user: m.User, status: int = 200,
          **extra):
    if status >= 400:
        db.rollback()       # lets go of the workspace (owner_change)
    conn = db.get(m.SsoConnection, org.id)
    domains = list(db.scalars(select(m.SsoDomain).where(m.SsoDomain.org_id == org.id)
                              .order_by(m.SsoDomain.created_at)))
    projects = list(db.scalars(select(m.Project).where(m.Project.org_id == org.id)
                               .order_by(m.Project.name)))
    ctx = dict(
        user=user, sec_org=org, conn=conn, domains=domains, projects=projects,
        policy=retention.policy(db, org.id), kinds=retention.LABELS,
        max_days=retention.MAX_DAYS, sso_ready=oidc.available(),
        sso_missing="Single sign-on is not available on this server.", redirect_uri=oidc.redirect_uri(request),
        txt_prefix=oidc.TXT_PREFIX, txt_value=oidc.TXT_VALUE,
        sso_link=oidc.sign_in_link(org.id), engine=redact.active_engine(),
        engine_pref=redact.engine_pref(), audit_count=audit.count(db, org.id),
        verified=oidc.verified_domains(db, org.id), error=None, notice=None)
    ctx.update(_identity_ctx(db, org))
    ctx["facts"] = data_facts(request.app.state.settings, ctx["policy"], ctx["engine"])
    ctx.update(extra)
    return render(request, "org_security.html", status, **ctx)


REGION_ENV = "HOTATO_CLOUD_REGION"   # the cloud region the operator runs the service in


def data_facts(settings, policy, engine: str) -> dict:
    """What the Security page says about where data lives and how long it stays: each line
    comes from the running settings, the workspace's own policy or code that does it, so a
    statement here is one the server keeps. Nothing about vendors, certifications or
    sub-processors: the code cannot know them."""
    region = os.environ.get(REGION_ENV, "").strip()[:40]
    bucket = bool(getattr(settings, "artifact_bucket", ""))
    pg = str(settings.database_url).startswith(("postgres", "postgresql"))
    where = [("Account data, calls, runs",
              "a PostgreSQL database" if pg else "a SQLite database file on this server"),
             ("Recordings and contract bundles",
              "a Cloud Storage bucket" if bucket else "a folder on this server's disk")]
    if region:
        where.insert(0, ("Service region", region))
    days = {k: getattr(policy, k, None) if policy else None for k in retention.KINDS}
    kept = [(retention.LABELS[k], f"deleted after {v} days" if v else "kept until you delete them")
            for k, v in days.items()]
    return dict(
        region=region, where=where, kept=kept, grace_days=settings.delete_grace_days,
        stored=[("Passwords", "stored only as an Argon2 hash"),
                ("API tokens", "only a SHA-256 hash is stored; shown once at creation"),
                ("Vendor API keys and webhook secrets", "encrypted with the server's secret before they are stored")],
        redaction=("on: " + ("Microsoft Presidio" if engine == "presidio" else "pattern rules")
                   if policy and policy.redact_transcripts else "off: transcripts are stored as sent"))


def _identity_ctx(db: DbSession, org: m.Org) -> dict:
    """Sign-in policy, SCIM and scheduled deletions for the security page."""
    from . import access
    pids = [p.id for p in db.scalars(select(m.Project).where(m.Project.org_id == org.id))]
    return dict(
        auth=access.auth_policy(db, org.id), mfa_modes=access.MFA_MODES,
        scim_tokens=list(db.scalars(select(m.ScimToken).where(
            m.ScimToken.org_id == org.id).order_by(m.ScimToken.created_at.desc()))),
        owner_ids=set(db.scalars(select(m.Membership.user_id).where(
            m.Membership.org_id == org.id, m.Membership.role == "owner"))),
        scim_groups=list(db.scalars(select(m.ScimGroup).where(
            m.ScimGroup.org_id == org.id).order_by(m.ScimGroup.display_name))),
        roles=ROLES, new_scim_token=None,
        deleting=[p for p in db.scalars(select(m.Project).where(
            m.Project.id.in_(pids), m.Project.delete_after.is_not(None)))] if pids else [],
        now=m.utcnow())


def audit_org(org_id: str, user: m.User, db: DbSession) -> m.Org:
    """An owner or an auditor of the workspace; 404 for non-members."""
    role = db.scalar(select(m.Membership.role).where(m.Membership.org_id == org_id,
                                                     m.Membership.user_id == user.id))
    org = db.get(m.Org, org_id) if role else None
    if org is None:
        raise HTTPException(404, "not found")
    if role not in AUDIT_ROLES:
        raise HTTPException(403, "only an owner or auditor reads the audit log")
    return org


def _back(org: m.Org, anchor: str, notice: str = "") -> object:
    return redirect(f"/orgs/{org.id}/security" + (f"?notice={notice}" if notice else "")
                    + f"#{anchor}")


NOTICES = {"retention": "Retention saved. The daily purge job applies it.",
           "redaction-on": "Redaction is on for transcripts stored from now on; the next "
                           "purge run redacts the ones stored before.",
           "redaction-off": "Redaction is off for transcripts stored from now on.",
           "sso": "SSO settings saved. Run Test sign-in next.",
           "sso-moved": "SSO settings saved for the new provider. SSO is off and everyone it "
                        "had signed in is signed out: run Test sign-in, then turn it on.",
           "sso-enabled": "SSO is on.", "sso-disabled": "SSO is off.",
           "sso-enforced": "SSO is required for the verified domains.",
           "sso-optional": "SSO is optional again.", "sso-removed": "SSO settings removed.",
           "domain": "Domain added. Publish the TXT record, then verify it.",
           "domain-verified": "Domain verified.", "domain-removed": "Domain removed.",
           "signin": "Sign-in policy saved. It applies to sessions from their next request.",
           "scim-revoked": "SCIM token revoked.", "scim-group": "Group role saved and applied.",
           "signed-out": "That member is signed out everywhere.",
           "org-deleting": "The workspace is scheduled for deletion. Cancel below to keep it.",
           "project-deleting": "The project is scheduled for deletion. Cancel below to keep it.",
           "delete-cancelled": "Deletion cancelled."}


@router.get("/orgs/{org_id}/security")
def security(org_id: str, request: Request, notice: str = "",
             user=Depends(require_user), db: DbSession = Depends(get_db)):
    org = owner_org(org_id, user, db)
    return _page(request, db, org, user, notice=NOTICES.get(notice))


# ------------------------------------------------------------- retention + redaction

@router.post("/orgs/{org_id}/security/retention", dependencies=[Depends(csrf_guard)])
def retention_save(org_id: str, request: Request, calls_days: str = Form(""),
                   recordings_days: str = Form(""), transcripts_days: str = Form(""),
                   runs_days: str = Form(""), user=Depends(require_user),
                   db: DbSession = Depends(get_db)):
    org = owner_org(org_id, user, db)
    raw = dict(calls_days=calls_days, recordings_days=recordings_days,
               transcripts_days=transcripts_days, runs_days=runs_days)
    try:
        vals = {k: retention.parse_days(v, retention.LABELS[k]) for k, v in raw.items()}
    except retention.PolicyError as exc:
        return _page(request, db, org, user, 400, error=str(exc))
    pol = retention.policy(db, org.id, create=True)
    for k, v in vals.items():
        setattr(pol, k, v)
    pol.updated_at, pol.updated_by = m.utcnow(), user.id
    db.commit()
    return _back(org, "retention", "retention")


@router.post("/orgs/{org_id}/security/redaction", dependencies=[Depends(csrf_guard)])
def redaction_save(org_id: str, on: str = Form(""), user=Depends(require_user),
                   db: DbSession = Depends(get_db)):
    org = owner_org(org_id, user, db)
    pol = retention.policy(db, org.id, create=True)
    want = on == "1"
    if want and not pol.redact_transcripts:
        pol.redact_since, pol.redact_backfilled_at = m.utcnow(), None
    pol.redact_transcripts = want
    pol.updated_at, pol.updated_by = m.utcnow(), user.id
    db.commit()
    return _back(org, "redaction", "redaction-on" if want else "redaction-off")


# ------------------------------------------------------------- single sign-on

def _need_sso() -> None:
    if not oidc.available():
        raise HTTPException(400, oidc.missing_message())


@router.post("/orgs/{org_id}/security/sso", dependencies=[Depends(csrf_guard)])
def sso_save(org_id: str, request: Request, issuer: str = Form(""), client_id: str = Form(""),
             client_secret: str = Form(""), default_role: str = Form("member"),
             jit: str = Form(""), user=Depends(require_user), db: DbSession = Depends(get_db)):
    org = owner_org(org_id, user, db)
    _need_sso()
    st = request.app.state
    conn = db.get(m.SsoConnection, org.id)
    client_id = client_id.strip()[:300]
    try:
        iss = oidc.check_issuer(issuer, private_ok=st.settings.private_targets)
        if not client_id:
            raise oidc.SsoError("Enter the client id the IdP gave the app.")
        if default_role not in ROLES_JIT:
            raise oidc.SsoError("New accounts join as member or viewer.")
        if not client_secret.strip() and not (conn and conn.client_secret_enc):
            raise oidc.SsoError("Enter the client secret the IdP gave the app.")
        oidc.discover(st, iss, fresh=True)
    except oidc.SsoError as exc:
        return _page(request, db, org, user, 400, error=str(exc))
    db.rollback()       # the provider may have taken its time: read again, with the lock
    org = owner_change(request, db, org_id, user)
    conn = db.get(m.SsoConnection, org.id, populate_existing=True)
    if conn is None and not client_secret.strip():      # removed meanwhile
        db.rollback()
        return _page(request, db, org, user, 400,
                     error="Enter the client secret the IdP gave the app.")
    changed = conn is None or conn.issuer != iss or conn.client_id != client_id \
        or bool(client_secret.strip())
    moved = conn is not None and conn.issuer != iss
    if conn is None:
        conn = m.SsoConnection(org_id=org.id, issuer=iss, client_id=client_id)
        db.add(conn)
    conn.issuer, conn.client_id = iss, client_id
    if client_secret.strip():
        conn.client_secret_enc = st.vault.encrypt(client_secret.strip())
    conn.default_role, conn.jit = default_role, jit == "1"
    if changed:   # a new IdP setup has to pass a test again before it is required
        conn.last_test_ok, conn.last_test_at, conn.last_test_detail = None, None, None
        conn.enforce = False
    if moved:     # another provider: off until it passes a test, and nobody stays signed in
        conn.enabled = False
        oidc.end_sessions(db, org.id)
    conn.updated_at, conn.updated_by = m.utcnow(), user.id
    db.commit()
    return _back(org, "sso", "sso-moved" if moved else "sso")


@router.post("/orgs/{org_id}/security/sso/test", dependencies=[Depends(csrf_guard)])
def sso_test(org_id: str, request: Request, user=Depends(require_user),
             db: DbSession = Depends(get_db)):
    org = owner_org(org_id, user, db)
    _need_sso()
    conn = db.get(m.SsoConnection, org.id)
    if conn is None:
        return _page(request, db, org, user, 400, error="Save the SSO settings first.")
    try:
        return oidc.begin(request, db, conn, next_path=f"/orgs/{org.id}/security",
                          test_by=user.id)
    except oidc.SsoError as exc:
        return _page(request, db, org, user, 502, error=str(exc))


@router.post("/orgs/{org_id}/security/sso/state", dependencies=[Depends(csrf_guard)])
def sso_state(org_id: str, request: Request, action: str = Form(""),
              user=Depends(require_user), db: DbSession = Depends(get_db)):
    _need_sso()
    org = owner_change(request, db, org_id, user)
    conn = db.get(m.SsoConnection, org.id)
    if conn is None:
        return _page(request, db, org, user, 400, error="Save the SSO settings first.")
    if action in ("enable", "enforce") and not conn.last_test_ok:
        return _page(request, db, org, user, 400,
                     error="Run Test sign-in and see it pass before turning SSO on.")
    saml_is_on = ("SAML sign-on is on. Turn it off first: a workspace has one "
                  "sign-on method.")
    if action in ("enable", "enforce") and saml.active_here(db, org.id):
        return _page(request, db, org, user, 400, error=saml_is_on)
    if action == "enforce" and not oidc.verified_domains(db, org.id):
        return _page(request, db, org, user, 400,
                     error="Verify at least one domain before requiring SSO.")
    if action == "enable":
        conn.enabled, notice = True, "sso-enabled"
    elif action == "disable":
        conn.enabled, conn.enforce, notice = False, False, "sso-disabled"
        oidc.end_sessions(db, org.id)
    elif action == "enforce":
        conn.enabled, conn.enforce, notice = True, True, "sso-enforced"
    elif action == "unenforce":
        conn.enforce, notice = False, "sso-optional"
    else:
        raise HTTPException(400, "unknown action")
    conn.updated_at, conn.updated_by = m.utcnow(), user.id
    try:
        db.commit()
    except saml.BothMethodsOn:      # SAML was turned on since the check above
        db.rollback()
        return _page(request, db, org, user, 400, error=saml_is_on)
    return _back(org, "sso", notice)


@router.post("/orgs/{org_id}/security/sso/delete", dependencies=[Depends(csrf_guard)])
def sso_delete(org_id: str, request: Request, user=Depends(require_user),
               db: DbSession = Depends(get_db)):
    org = owner_change(request, db, org_id, user)
    conn = db.get(m.SsoConnection, org.id)
    if conn is not None:
        db.delete(conn)
        oidc.end_sessions(db, org.id)
    db.commit()
    return _back(org, "sso", "sso-removed")


@router.post("/orgs/{org_id}/security/domains", dependencies=[Depends(csrf_guard)])
def domain_add(org_id: str, request: Request, domain: str = Form(""),
               user=Depends(require_user), db: DbSession = Depends(get_db)):
    org = owner_org(org_id, user, db)
    try:
        d = oidc.normalize_domain(domain)
    except oidc.SsoError as exc:
        return _page(request, db, org, user, 400, error=str(exc))
    if db.scalar(select(m.SsoDomain).where(m.SsoDomain.org_id == org.id,
                                           m.SsoDomain.domain == d)) is None:
        db.add(m.SsoDomain(org_id=org.id, domain=d, token=secrets.token_urlsafe(24)))
        db.commit()
    return _back(org, "domains", "domain")


def _domain(db: DbSession, org: m.Org, did: str) -> m.SsoDomain:
    row = db.get(m.SsoDomain, did)
    if row is None or row.org_id != org.id:
        raise HTTPException(404, "not found")
    return row


@router.post("/orgs/{org_id}/security/domains/{did}/verify", dependencies=[Depends(csrf_guard)])
def domain_verify(org_id: str, did: str, request: Request, user=Depends(require_user),
                  db: DbSession = Depends(get_db)):
    org = owner_org(org_id, user, db)
    row = _domain(db, org, did)
    try:
        oidc.verify_domain(request.app.state, db, row)
    except oidc.SsoError as exc:
        return _page(request, db, org, user, 400, error=str(exc))
    return _back(org, "domains", "domain-verified")


@router.post("/orgs/{org_id}/security/domains/{did}/delete", dependencies=[Depends(csrf_guard)])
def domain_delete(org_id: str, did: str, user=Depends(require_user),
                  db: DbSession = Depends(get_db)):
    org = owner_org(org_id, user, db)
    row = _domain(db, org, did)
    if row.verified_domain:
        oidc.forget_domain(db, org.id, row.verified_domain)
    db.delete(row)
    conn = db.get(m.SsoConnection, org.id)
    db.flush()
    if conn is not None and conn.enforce and not oidc.verified_domains(db, org.id):
        conn.enforce = False   # nothing left to require it for
    db.commit()
    return _back(org, "domains", "domain-removed")


# ------------------------------------------------------------- audit log

@router.get("/orgs/{org_id}/audit")
def audit_page(org_id: str, request: Request, before: Optional[int] = None,
               user=Depends(require_user), db: DbSession = Depends(get_db)):
    org = audit_org(org_id, user, db)
    rows = audit.entries(db, org.id, before_seq=before, limit=AUDIT_PAGE)
    ok, n, problem = audit.verify(db, org.id)
    older = rows[-1].seq if rows and rows[-1].seq > 1 else None
    rows = audit.views(db, rows)
    return render(request, "org_audit.html", user=user, sec_org=org, rows=rows, older=older,
                  chain_ok=ok, checked=n, problem=problem)


@router.get("/orgs/{org_id}/audit.{fmt}")
def audit_download(org_id: str, fmt: str, request: Request, user=Depends(require_user),
                   db: DbSession = Depends(get_db)):
    org = audit_org(org_id, user, db)
    if fmt not in ("jsonl", "csv"):
        raise HTTPException(404, "not found")
    stamp = m.utcnow().strftime("%Y%m%dT%H%M%SZ")
    media = "text/csv" if fmt == "csv" else "application/x-ndjson"
    sessions = request.app.state.sessions

    def lines():   # its own session: the request's closes before the body streams
        with sessions() as s:
            yield from audit.export_lines(s, org.id, fmt)

    return StreamingResponse(lines(), media_type=media, headers={
        "Content-Disposition": f'attachment; filename="hotato-audit-{org.id}-{stamp}.{fmt}"',
        "Cache-Control": "private, no-store"})


# ------------------------------------------------------------- bulk export

@router.get("/orgs/{org_id}/export")
def data_export(org_id: str, request: Request, format: str = "jsonl", project: str = "",
                audio: str = "", user=Depends(require_user), db: DbSession = Depends(get_db)):
    org = owner_org(org_id, user, db)
    from .deps import ensure_not_deleting
    ensure_not_deleting(org)
    if format not in export.FORMATS:
        raise HTTPException(400, "format: jsonl or csv")
    pids = None
    if project:
        p = db.get(m.Project, project)
        if p is None or p.org_id != org.id:
            raise HTTPException(404, "not found")
        ensure_not_deleting(org, p)
        pids = [p.id]
    fh, _counts = export.build(db, request.app.state.settings, org, fmt=format,
                               project_ids=pids, audio=audio == "1")
    stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return StreamingResponse(export.stream(fh), media_type="application/zip", headers={
        "Content-Disposition": f'attachment; filename="hotato-export-{org.id}-{stamp}.zip"',
        "Cache-Control": "private, no-store"})
