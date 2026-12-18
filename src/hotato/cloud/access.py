"""Workspace access controls an owner manages, and the machine-readable audit
log.

- Sign-in policy (OrgAuthPolicy): require MFA, idle timeout, maximum session
  length, and how long the audit log keeps IP addresses and emails.
- Roles: change a member's workspace role, set a per-project role, sign a
  member out everywhere. Every role change ends the person's sessions.
- Deleting a project or the whole workspace: access stops at once, and the
  daily job (``daily``, run by ``python -m hotato.cloud.retention``) removes
  the rows and their files once the grace period has passed.
- SCIM provisioning tokens and the role each provisioned group grants (scim.py).
- ``GET /api/v1/orgs/<org id>/audit`` (paged JSON) and ``.../audit.ndjson``.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import shutil
from typing import Optional

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy import delete, func, select, true, update
from sqlalchemy.orm import Session as DbSession

from . import audit, mfa
from . import db as m
from .deps import (
    AUDIT_ROLES,
    PROJECT_ROLES,
    ROLES,
    SSO_METHODS,
    ProjectCtx,
    bearer,
    check_token,
    client_ip,
    csrf_guard,
    ensure_not_deleting,
    get_db,
    owner_ctx,
    owner_now,
    redirect,
    require_user,
    revoke_sessions,
    revoke_tokens_of,
    session_user,
)
from .security import new_secret_token, sha256_hex

log = logging.getLogger(__name__)

router = APIRouter()
MFA_MODES = ("off", "owners", "all")
MAX_IDLE_MINUTES = 7 * 24 * 60
MAX_SESSION_HOURS = 90 * 24
MAX_PII_DAYS = 3650
AUDIT_API_MAX = 1000


def auth_policy(db: DbSession, org_id: str, create: bool = False) -> Optional[m.OrgAuthPolicy]:
    row = db.get(m.OrgAuthPolicy, org_id)
    if row is None and create:
        row = m.OrgAuthPolicy(org_id=org_id)
        db.add(row)
    return row


def _int_or_none(raw: str, label: str, hi: int) -> Optional[int]:
    raw = (raw or "").strip()
    if not raw:
        return None
    if not raw.isdigit() or not 1 <= int(raw) <= hi:
        raise ValueError(f"{label}: a whole number from 1 to {hi}, or blank for no limit.")
    return int(raw)


def _owner(org_id: str, user: m.User, db: DbSession) -> m.Org:
    from .enterprise import owner_org
    return owner_org(org_id, user, db)


def _security(org: m.Org, anchor: str, notice: str = ""):
    return redirect(f"/orgs/{org.id}/security" + (f"?notice={notice}" if notice else "")
                    + f"#{anchor}")


# ------------------------------------------------------------ sign-in policy

@router.post("/orgs/{org_id}/security/signin", dependencies=[Depends(csrf_guard)])
def signin_policy_save(org_id: str, request: Request, require_mfa: str = Form("off"),
                       idle_minutes: str = Form(""), max_session_hours: str = Form(""),
                       recheck_minutes: str = Form(""), audit_pii_days: str = Form(""),
                       user=Depends(require_user), db: DbSession = Depends(get_db)):
    from .enterprise import _page
    org = _owner(org_id, user, db)
    if require_mfa not in MFA_MODES:
        raise HTTPException(400, "require_mfa: off, owners or all")
    try:
        idle = _int_or_none(idle_minutes, "Idle timeout", MAX_IDLE_MINUTES)
        hours = _int_or_none(max_session_hours, "Maximum session length", MAX_SESSION_HOURS)
        recheck = _int_or_none(recheck_minutes, "SSO re-check", MAX_IDLE_MINUTES)
        pii_days = _int_or_none(audit_pii_days, "Audit personal data", MAX_PII_DAYS)
    except ValueError as exc:
        return _page(request, db, org, user, 400, error=str(exc))
    if require_mfa != "off":
        here = db.get(m.Session, mfa.current_session_hash(request))
        if here is None or not (here.mfa or here.method in SSO_METHODS):
            return _page(request, db, org, user, 400, error=(
                "Turn on two-factor sign-in for your own account first (Account), then sign "
                "in with it, so requiring it cannot lock you out."))
    pol = auth_policy(db, org.id, create=True)
    pol.require_mfa, pol.idle_minutes, pol.max_session_hours = require_mfa, idle, hours
    pol.audit_pii_days = pii_days
    pol.updated_at, pol.updated_by = m.utcnow(), user.id
    conn = db.get(m.SsoConnection, org.id)
    if conn is not None:
        conn.recheck_minutes = recheck
    db.commit()
    return _security(org, "signin", "signin")


# --------------------------------------------------------------------- roles

def _member(db: DbSession, org_id: str, user_id: str) -> m.Membership:
    mem = db.scalar(select(m.Membership).where(
        m.Membership.org_id == org_id, m.Membership.user_id == user_id
    ).execution_options(populate_existing=True))
    if mem is None:
        db.rollback()
        raise HTTPException(404, "not found")
    return mem


def owners(db: DbSession, org_id: str) -> int:
    return db.scalar(select(func.count()).select_from(m.Membership).where(
        m.Membership.org_id == org_id, m.Membership.role == "owner")) or 0


def change_role(db: DbSession, mem: m.Membership, role: str) -> bool:
    """Change a workspace role, never leaving the workspace without an owner.
    False = refused. The caller holds the workspace (deps.hold_org) since before it
    read ``mem``, commits, and then ends the person's sessions."""
    if mem.role == "owner" and role != "owner":
        if owners(db, mem.org_id) <= 1:
            return False
        revoke_tokens_of(db, mem.org_id, mem.user_id)   # only owners make them
    mem.role = role
    db.flush()
    return True


def set_role(db: DbSession, mem: m.Membership, role: str) -> bool:
    """change_role for one person, with the commit and the end of their sessions."""
    if role not in ROLES:
        raise HTTPException(400, "role must be owner, member, viewer or auditor")
    changes, done = mem.role != role, change_role(db, mem, role)
    db.commit()
    if changes and done:
        revoke_sessions(db, mem.user_id)
    return done


@router.post("/p/{pid}/settings/members/{member_user_id}/role",
             dependencies=[Depends(csrf_guard)])
def member_role(member_user_id: str, request: Request, role: str = Form(""),
                ctx: ProjectCtx = Depends(owner_ctx), db: DbSession = Depends(get_db)):
    if role not in ROLES:
        raise HTTPException(400, "role must be owner, member, viewer or auditor")
    me = session_user(request, db)
    owner_now(request, db, ctx.org.id, me.id if me else "")
    mem = _member(db, ctx.org.id, member_user_id)
    old = mem.role
    if not set_role(db, mem, role):
        raise HTTPException(409, "An organisation needs at least one owner.")
    if old != role and me is not None:
        audit.append(db, ctx.org.id, "member.role_changed",
                     target={"user_id": member_user_id, "from": old, "to": role},
                     **_who(request, db, me))
    if me is None or me.id == member_user_id:
        return redirect("/login")
    return redirect(f"/p/{ctx.project.id}/settings#members")


@router.post("/p/{pid}/settings/members/{member_user_id}/project-role",
             dependencies=[Depends(csrf_guard)])
def member_project_role(member_user_id: str, request: Request, role: str = Form(""),
                        ctx: ProjectCtx = Depends(owner_ctx), db: DbSession = Depends(get_db)):
    """A per-project role for a non-owner; blank removes it (the workspace role
    applies again). Owners always keep owner on every project."""
    if role not in ("",) + tuple(PROJECT_ROLES):
        raise HTTPException(400, "role must be blank, none, viewer, member or auditor")
    me = session_user(request, db)
    owner_now(request, db, ctx.org.id, me.id if me else "")
    mem = _member(db, ctx.org.id, member_user_id)
    if mem.role == "owner":
        db.rollback()
        raise HTTPException(400, "an owner has every project; change the workspace role first")
    row = db.scalar(select(m.ProjectRole).where(m.ProjectRole.project_id == ctx.project.id,
                                                m.ProjectRole.user_id == member_user_id))
    if role == "":
        if row is not None:
            db.delete(row)
    else:
        if row is None:
            row = m.ProjectRole(project_id=ctx.project.id, user_id=member_user_id, role=role)
            db.add(row)
        row.role, row.updated_at = role, m.utcnow()
        row.updated_by = me.id
    db.commit()
    revoke_sessions(db, member_user_id)
    return redirect(f"/p/{ctx.project.id}/settings#members")


@router.post("/orgs/{org_id}/members/{member_user_id}/sessions/revoke",
             dependencies=[Depends(csrf_guard)])
def member_sessions_revoke(org_id: str, member_user_id: str, user=Depends(require_user),
                           db: DbSession = Depends(get_db)):
    org = _owner(org_id, user, db)
    _member(db, org.id, member_user_id)
    revoke_sessions(db, member_user_id)
    return _security(org, "members", "signed-out")


@router.get("/orgs/{org_id}/members/{member_user_id}/export.json")
def member_export(org_id: str, member_user_id: str, user=Depends(require_user),
                  db: DbSession = Depends(get_db)):
    """An owner answering a data-subject request: what this workspace holds
    about one of its members."""
    from fastapi.responses import Response

    from .account import personal_data
    org = _owner(org_id, user, db)
    _member(db, org.id, member_user_id)
    body = json.dumps(personal_data(db, db.get(m.User, member_user_id), org_id=org.id),
                      indent=2, sort_keys=True, default=str)
    return Response(body, media_type="application/json", headers={
        "Content-Disposition": f'attachment; filename="hotato-member-{member_user_id}.json"',
        "Cache-Control": "private, no-store"})


# ------------------------------------------------------------------ deletion

def _grace(request: Request) -> dt.datetime:
    return m.utcnow() + dt.timedelta(days=request.app.state.settings.delete_grace_days)


def _who(request: Request, db: DbSession, user: m.User) -> dict:
    return dict(actor_kind="user", actor_id=user.id, actor_label=user.email,
                ip=client_ip(request), user_agent=request.headers.get("user-agent", ""))


@router.post("/p/{pid}/settings/delete", dependencies=[Depends(csrf_guard)])
def project_delete(request: Request, confirm: str = Form(""),
                   ctx: ProjectCtx = Depends(owner_ctx), db: DbSession = Depends(get_db)):
    if confirm.strip() != ctx.project.name:
        raise HTTPException(400, "type the project name to confirm")
    ctx.project.delete_after = _grace(request)
    db.commit()
    user = session_user(request, db)
    audit.append(db, ctx.org.id, "project.deletion_scheduled",
                 target={"pid": ctx.project.id, "purge_after": ctx.project.delete_after.isoformat()},
                 **_who(request, db, user))
    return redirect(f"/orgs/{ctx.org.id}/security?notice=project-deleting#delete")


@router.post("/orgs/{org_id}/projects/{pid}/delete/cancel", dependencies=[Depends(csrf_guard)])
def project_delete_cancel(org_id: str, pid: str, user=Depends(require_user),
                          db: DbSession = Depends(get_db)):
    org = _owner(org_id, user, db)
    p = db.get(m.Project, pid)
    if p is None or p.org_id != org.id:
        raise HTTPException(404, "not found")
    p.delete_after = None
    db.commit()
    return _security(org, "delete", "delete-cancelled")


@router.post("/orgs/{org_id}/delete", dependencies=[Depends(csrf_guard)])
def org_delete(org_id: str, request: Request, confirm: str = Form(""),
               user=Depends(require_user), db: DbSession = Depends(get_db)):
    org = _owner(org_id, user, db)
    if confirm.strip() != org.name:
        raise HTTPException(400, "type the workspace name to confirm")
    org.delete_after = _grace(request)
    db.commit()
    audit.append(db, org.id, "org.deletion_scheduled",
                 target={"purge_after": org.delete_after.isoformat()}, **_who(request, db, user))
    return _security(org, "delete", "org-deleting")


@router.post("/orgs/{org_id}/delete/cancel", dependencies=[Depends(csrf_guard)])
def org_delete_cancel(org_id: str, user=Depends(require_user), db: DbSession = Depends(get_db)):
    org = _owner(org_id, user, db)
    org.delete_after = None
    db.commit()
    return _security(org, "delete", "delete-cancelled")


def _files(db: DbSession, pids: list) -> tuple:
    audio, bundles = set(), set()
    for i in range(0, len(pids), 500):
        chunk = pids[i:i + 500]
        audio |= set(db.scalars(select(m.Call.audio_path).where(
            m.Call.project_id.in_(chunk), m.Call.audio_path.is_not(None))))
        audio |= set(db.scalars(select(m.SimCase.audio_path).where(
            m.SimCase.project_id.in_(chunk), m.SimCase.audio_path.is_not(None))))
        bundles |= set(db.scalars(select(m.TestSetItem.bundle_path).where(
            m.TestSetItem.project_id.in_(chunk))))
    return audio, bundles


def _shared(db: DbSession, pids: list, audio: set) -> set:
    """The recordings in ``audio`` a row outside ``pids`` also names (a demo
    sample several projects point at): those stay."""
    keep: set = set()
    rels = sorted(audio)
    for i in range(0, len(rels), 500):
        chunk = rels[i:i + 500]
        for model in (m.Call, m.SimCase):
            keep |= set(db.scalars(select(model.audio_path).where(
                model.audio_path.in_(chunk), model.project_id.not_in(pids))))
    return keep


def _dir_shared(db: DbSession, pids: list, rel_dir: str) -> bool:
    """True when a row outside ``pids`` names a file or bundle under
    ``rel_dir``. By construction none does (bundles and run files are written
    under the project's own id, demo samples under demo/samples), so this is a
    guard against a future layout change, not an expected case."""
    prefix = rel_dir.rstrip("/") + "/"
    for col, model in ((m.Call.audio_path, m.Call), (m.SimCase.audio_path, m.SimCase),
                       (m.TestSetItem.bundle_path, m.TestSetItem)):
        if db.scalar(select(func.count()).select_from(model).where(
                (col == rel_dir.rstrip("/")) | col.startswith(prefix, autoescape=True),
                model.project_id.not_in(pids))):
            return True
    return False


def _unlink(path: str, tree: bool = False) -> bool:
    """Remove a local file or directory once its rows are committed: a failure
    is logged and the purge carries on (the rows, and the record, still go)."""
    try:
        if tree:
            shutil.rmtree(path)
        else:
            os.remove(path)
        return True
    except FileNotFoundError:
        return False
    except OSError as exc:
        log.error("could not remove %s after its rows were deleted: %s", path, exc)
        return False


def _project_dirs(pids: list) -> list:
    """Each project's own directories under the artifact root: its console
    runs, test sets and review fixtures, and its copied sample calls."""
    from .samples import DIR as SAMPLES
    return [d for pid in pids if pid and "/" not in pid and os.sep not in pid
            and pid not in (".", "..") for d in (pid, os.path.join(SAMPLES, pid))]


def _purge_projects(settings, db: DbSession, org_id: str, pids: list) -> dict:
    """Delete projects with everything they stored. The artifact bucket
    (storage.py, HOTATO_CLOUD_ARTIFACT_BUCKET) goes first and strictly: a
    bucket failure raises storage.StoreError before any row is touched, so the
    project stays and the next run tries again. Then the rows (the database
    cascades), then the local copies."""
    from . import simrun, storage
    from .samples import DIR as SAMPLES
    root = simrun.artifact_root(settings)
    # A write also locks on SQLite. Serialize the inventory with publication.
    scope = (m.Project.id.in_(pids), m.Project.org_id == org_id)
    db.execute(update(m.Project).where(*scope).values(name=m.Project.name))
    pids = list(db.scalars(select(m.Project.id).where(*scope)))
    audio, bundles = _files(db, pids)
    # Never recursively delete an arbitrary directory named by a bundle row.
    bundles = {b for b in bundles if b and b.split(os.sep)[0] in pids}
    dirs = []
    for rel in sorted(bundles | set(_project_dirs(pids))):
        path = storage.local_path(root, rel)
        if not path:
            continue
        if not _dir_shared(db, pids, rel):
            dirs.append((rel, path))
            continue
        # A single shared recording must not protect every private sibling.
        # Enumerate the mixed tree instead of recursively deleting it.
        names = {os.path.relpath(os.path.join(folder, name), root)
                 for folder, _, files_in_dir in os.walk(path) for name in files_in_dir}
        store = storage.for_settings(settings)
        if store is not None:
            prefix = storage.key(settings, rel) + "/"
            try:
                names.update(storage._rel_of_key(settings, key) for key in store.list(prefix)
                             if key.startswith(prefix))
            except Exception as exc:
                raise storage.StoreError("artifact listing failed") from exc
        protected = tuple(b.rstrip(os.sep) + os.sep for b in db.scalars(
            select(m.TestSetItem.bundle_path).where(m.TestSetItem.project_id.not_in(pids))))
        audio.update(name for name in names if not name.startswith(protected))
    audio -= _shared(db, pids, audio)
    files = [(r, p) for r in sorted(a for a in audio if a) if (p := storage.local_path(root, r))]
    objects = sum(storage.remove(settings, os.path.relpath(p, root), strict=True)
                  for _, p in files)
    objects += sum(storage.remove_dir(settings, os.path.relpath(p, root), strict=True)
                   for _, p in dirs)
    # Keep an inventory through the row commit. A crash or failed local
    # unlink leaves the daily recording retry queue a name to work from,
    # even after the workspace (and its policy) have gone.
    local = {path for _, path in files if os.path.isfile(path)}
    for _, path in dirs:
        for folder, _, names in os.walk(path):
            local.update(os.path.join(folder, name) for name in names)
    for pid in pids:
        marker = storage.local_path(root, os.path.join(SAMPLES, pid + ".copied"))
        if marker and os.path.isfile(marker):
            local.add(marker)
    queued = {path: m.PendingRecordingDelete(org_id=org_id, path=os.path.relpath(path, root))
              for path in local if not os.path.islink(path)}
    db.add_all(queued.values())
    for pid in pids:
        p = db.get(m.Project, pid)
        if p is not None:
            db.delete(p)
    db.commit()
    n_files = 0
    for _, path in files:
        n_files += os.path.isfile(path) and _unlink(path)
    n_dirs = 0
    for rel, path in dirs:
        if os.path.isdir(path) and _unlink(path, tree=True):
            n_dirs += rel in bundles
    for pid in pids:   # the "samples copied" marker
        marker = storage.local_path(root, os.path.join(SAMPLES, pid + ".copied"))
        if marker and os.path.isfile(marker):
            _unlink(marker)
    out = {"projects": len(pids), "files": n_files, "bundles": n_dirs}
    pending = 0
    for path, entry in queued.items():
        if os.path.lexists(path):
            pending += 1
        else:
            db.delete(entry)
    if queued:
        db.commit()
    if pending:
        out["files_pending"] = pending
    if objects:
        out["objects"] = objects
    return out


def purge_deletions(settings, sessions, now: Optional[dt.datetime] = None) -> dict:
    """Remove every project and workspace whose grace period is over: rows (the
    database cascades from the project or workspace) and their recordings and
    bundles under the artifact root. An ``org.deleted`` / ``project.deleted``
    entry (with counts) is the deletion record. Files go through the artifact
    store (storage.py), so the bucket objects go too; the audit log itself is kept."""
    now = now or m.utcnow()
    out: dict = {}
    with sessions() as db:
        orgs = list(db.scalars(select(m.Org.id).where(m.Org.delete_after.is_not(None),
                                                      m.Org.delete_after <= now)))
        projs = db.execute(select(m.Project.id, m.Project.org_id).where(
            m.Project.delete_after.is_not(None), m.Project.delete_after <= now,
            m.Project.org_id.not_in(orgs) if orgs else true())).all()
    from . import storage
    from .security import Vault
    key = Vault(settings.secret).audit_key
    for pid, oid in projs:
        with sessions() as db:
            try:
                res = _purge_projects(settings, db, oid, [pid])
            except storage.StoreError as exc:   # nothing deleted: the next run retries
                log.error("deletion of project %s postponed: %s", pid, exc)
                out[f"project:{pid}"] = {"error": str(exc)[:200]}
                continue
            audit.append(db, oid, "project.deleted", actor_kind="system",
                         actor_label="deletion job", target=dict(res, pid=pid))
            out[f"project:{pid}"] = res
    for oid in orgs:
        with sessions() as db:
            pids = list(db.scalars(select(m.Project.id).where(m.Project.org_id == oid)))
            try:
                res = _purge_projects(settings, db, oid, pids)
            except storage.StoreError as exc:
                log.error("deletion of workspace %s postponed: %s", oid, exc)
                out[f"org:{oid}"] = {"error": str(exc)[:200]}
                continue
            # the audit log outlives the workspace; its personal data does not
            res["pseudonymised"] = audit.pseudonymise(db, key, org_id=oid)
            org = db.get(m.Org, oid)
            members = db.scalar(select(func.count()).select_from(m.Membership)
                                .where(m.Membership.org_id == oid)) or 0
            if org is not None:
                # Sessions have no membership FK. End account sessions and this
                # workspace's SSO sessions, not another workspace's SSO login.
                users = select(m.Membership.user_id).where(m.Membership.org_id == oid)
                db.execute(delete(m.Session).where(
                    (m.Session.sso_org_id == oid) |
                    (m.Session.sso_org_id.is_(None) & m.Session.user_id.in_(users))))
                db.execute(delete(m.MfaChallenge).where(m.MfaChallenge.user_id.in_(users)))
                db.delete(org)
                db.commit()
            res["members"] = members
            audit.append(db, oid, "org.deleted", actor_kind="system",
                         actor_label="deletion job", target=res)
            out[f"org:{oid}"] = res
    return out


def pseudonymise_due(settings, sessions, key: bytes, now: Optional[dt.datetime] = None) -> dict:
    """Each workspace with an audit personal-data limit: pseudonymise older entries."""
    now = now or m.utcnow()
    out = {}
    with sessions() as db:
        pols = [(p.org_id, p.audit_pii_days) for p in db.scalars(
            select(m.OrgAuthPolicy).where(m.OrgAuthPolicy.audit_pii_days.is_not(None)))]
    for oid, days in pols:
        with sessions() as db:
            n = audit.pseudonymise(db, key, org_id=oid, before=now - dt.timedelta(days=days))
            pol = db.get(m.OrgAuthPolicy, oid)
            if pol is not None:
                pol.last_pseudonymise_at = now
                db.commit()
            if n:
                audit.append(db, oid, "audit.pseudonymised", actor_kind="system",
                             actor_label="retention job", target={"entries": n, "days": days})
            out[oid] = n
    return out


def daily(settings, sessions, now: Optional[dt.datetime] = None) -> dict:
    """The identity part of the daily job: deletions due and audit pseudonyms."""
    from .security import Vault
    key = Vault(settings.secret).audit_key
    return {"deleted": purge_deletions(settings, sessions, now),
            "pseudonymised": pseudonymise_due(settings, sessions, key, now)}


# ------------------------------------------------------------- SCIM tokens

@router.post("/orgs/{org_id}/security/scim/token", dependencies=[Depends(csrf_guard)])
def scim_token_create(org_id: str, request: Request, user=Depends(require_user),
                      db: DbSession = Depends(get_db)):
    from .enterprise import _page, owner_change
    org = owner_change(request, db, org_id, user)
    raw = new_secret_token("scim_")
    db.add(m.ScimToken(org_id=org.id, token_hash=sha256_hex(raw), hint=raw[:9],
                       created_by=user.id))
    db.commit()
    return _page(request, db, org, user, new_scim_token=raw)


@router.post("/orgs/{org_id}/security/scim/token/{tid}/revoke",
             dependencies=[Depends(csrf_guard)])
def scim_token_revoke(org_id: str, tid: str, user=Depends(require_user),
                      db: DbSession = Depends(get_db)):
    org = _owner(org_id, user, db)
    t = db.get(m.ScimToken, tid)
    if t is None or t.org_id != org.id:
        raise HTTPException(404, "not found")
    t.revoked_at = t.revoked_at or m.utcnow()
    db.commit()
    return _security(org, "scim", "scim-revoked")


@router.post("/orgs/{org_id}/security/scim/groups/{gid}/role",
             dependencies=[Depends(csrf_guard)])
def scim_group_role(org_id: str, gid: str, request: Request, role: str = Form(""),
                    user=Depends(require_user), db: DbSession = Depends(get_db)):
    from . import scim
    from .enterprise import owner_change
    if role not in ("",) + ROLES:
        raise HTTPException(400, "role must be blank, owner, member, viewer or auditor")
    org = owner_change(request, db, org_id, user)
    g = db.get(m.ScimGroup, gid)
    if g is None or g.org_id != org.id:
        db.rollback()
        raise HTTPException(404, "not found")
    g.role = role or None
    db.flush()      # one commit with the roles: whoever asks is an owner until then
    scim.apply_group_roles(db, org.id, scim.group_user_ids(db, g.id))
    return _security(org, "scim", "scim-group")


# ------------------------------------------------------------ audit log API

def _parse_time(raw: str, name: str) -> Optional[dt.datetime]:
    if not raw:
        return None
    try:
        t = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(400, f"{name}: an ISO 8601 time") from None
    if t.tzinfo is not None:
        t = t.astimezone(dt.timezone.utc).replace(tzinfo=None)
    return t


def audit_reader(request: Request, org_id: str, db: DbSession) -> None:
    """A bearer token with the audit:read scope from a project of this
    workspace, or a signed-in owner or auditor of it. 404 for anyone else."""
    raw = bearer(request)
    if raw:
        tok = check_token(request, db, raw, "audit:read")
        p = db.get(m.Project, tok.project_id)
        if p is None or p.org_id != org_id:
            raise HTTPException(404, "not found")
        ensure_not_deleting(db.get(m.Org, org_id), p)
        return
    user = session_user(request, db)
    if user is None:
        raise HTTPException(401, "missing bearer token", headers={"WWW-Authenticate": "Bearer"})
    role = db.scalar(select(m.Membership.role).where(m.Membership.org_id == org_id,
                                                     m.Membership.user_id == user.id))
    if role is None:
        raise HTTPException(404, "not found")
    if role not in AUDIT_ROLES:
        raise HTTPException(403, "only an owner or auditor reads the audit log")


def _filters(after: int, action: str, actor: str, since: str, until: str) -> dict:
    if after < 0:
        raise HTTPException(400, "after: 0 or more")
    return dict(after=after, action=action[:80], actor_id=actor[:32],
                since=_parse_time(since, "since"), until=_parse_time(until, "until"))


@router.get("/api/v1/orgs/{org_id}/audit")
def audit_api(org_id: str, request: Request, after: int = 0, limit: int = 100,
              action: str = "", actor: str = "", since: str = "", until: str = "",
              db: DbSession = Depends(get_db)):
    """Entries oldest first. Page with ``after`` = the ``next`` of the previous
    page; ``next`` is null on the last page."""
    audit_reader(request, org_id, db)
    if not 1 <= limit <= AUDIT_API_MAX:
        raise HTTPException(400, f"limit: 1 to {AUDIT_API_MAX}")
    f = _filters(after, action, actor, since, until)
    rows = audit.query(db, org_id, limit=limit + 1, **f)
    more = len(rows) > limit
    rows = rows[:limit]
    pii = audit.pii_map(db, rows)
    return JSONResponse({"org_id": org_id, "entries": [audit.as_dict(e, pii) for e in rows],
                         "next": rows[-1].seq if more and rows else None},
                        headers={"Cache-Control": "private, no-store"})


@router.get("/api/v1/orgs/{org_id}/audit.ndjson")
def audit_api_ndjson(org_id: str, request: Request, after: int = 0, action: str = "",
                     actor: str = "", since: str = "", until: str = "",
                     db: DbSession = Depends(get_db)):
    """Every matching entry as JSON lines, streamed."""
    audit_reader(request, org_id, db)
    f = _filters(after, action, actor, since, until)
    sessions = request.app.state.sessions

    def lines():
        last = f.pop("after")
        with sessions() as s:
            while True:
                rows = audit.query(s, org_id, after=last, limit=AUDIT_API_MAX, **f)
                if not rows:
                    return
                pii = audit.pii_map(s, rows)
                yield "".join(json.dumps(audit.as_dict(e, pii), sort_keys=True,
                                         ensure_ascii=False) + "\n" for e in rows)
                last = rows[-1].seq

    return StreamingResponse(lines(), media_type="application/x-ndjson",
                             headers={"Cache-Control": "private, no-store"})
