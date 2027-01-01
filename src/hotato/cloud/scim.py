"""SCIM 2.0 provisioning (RFC 7643 / RFC 7644, the core of it), so an IdP
(Okta, Microsoft Entra ID and others) creates, updates, deactivates and
deletes a workspace's members.

- Base URL ``<public url>/scim/v2``; ``Authorization: Bearer <SCIM token>``
  (an owner creates one on the Security page; it is tied to one workspace).
- Users: list (``filter=userName eq "..."``, ``externalId eq``,
  ``emails.value eq``; ``startIndex``/``count``), create, read, replace (PUT),
  PATCH and DELETE. ``userName`` is the email and must be on one of the
  workspace's verified domains, like SSO's first sign-in.
- ``active: false`` removes the membership and ends every session of the
  account; ``active: true`` brings the membership back.
- Groups: the same verbs; an owner maps a group to a workspace role on the
  Security page. Once any group has a role, a provisioned member's role is the
  highest their groups grant (else the SSO default role). Unmapped groups grant
  nothing.
- No bulk, no sorting, no ETags, no password sync (ServiceProviderConfig says so).
- A change that would leave the workspace without an owner is refused (409).
"""

from __future__ import annotations

import functools
import re
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response
from sqlalchemy import false, func, select
from sqlalchemy.orm import Session as DbSession

from . import audit
from . import db as m
from .deps import (
    ROLES,
    bearer,
    client_ip,
    end_sessions,
    get_db,
    hold_org,
    hold_user,
    keep_only_the_mailbox,
    revoke_sessions,
    revoke_tokens_of,
)
from .security import ODD_EMAIL, odd_local_part, sha256_hex

router = APIRouter(prefix="/scim/v2")
MEDIA = "application/scim+json"
USER = "urn:ietf:params:scim:schemas:core:2.0:User"
GROUP = "urn:ietf:params:scim:schemas:core:2.0:Group"
LIST = "urn:ietf:params:scim:api:messages:2.0:ListResponse"
PATCH = "urn:ietf:params:scim:api:messages:2.0:PatchOp"
ERROR = "urn:ietf:params:scim:api:messages:2.0:Error"
MAX_COUNT = 200
ROLE_RANK = {"owner": 4, "member": 3, "auditor": 2, "viewer": 1}
NO_PASSWORD = "!sso"
_FILTER = re.compile(r'^\s*([A-Za-z][\w.]*)\s+eq\s+"((?:[^"\\]|\\.)*)"\s*$', re.I)
MAX_EMAIL_LEN = 320


def _is_email(value: str) -> bool:
    """local@domain, one "@", no whitespace, a dot inside the domain. Plain string
    checks under a length cap: no pattern here can backtrack on user input."""
    if not value or len(value) > MAX_EMAIL_LEN or any(c.isspace() for c in value):
        return False
    parts = value.split("@")
    if len(parts) != 2 or not parts[0]:
        return False
    return "." in parts[1][1:-1]


class ScimError(Exception):
    def __init__(self, status: int, detail: str, scim_type: Optional[str] = None):
        super().__init__(detail)
        self.status, self.detail, self.scim_type = status, detail, scim_type


def _out(body: Any, status: int = 200) -> JSONResponse:
    return JSONResponse(body, status_code=status, media_type=MEDIA,
                        headers={"Cache-Control": "no-store"})


def _err(exc: ScimError) -> JSONResponse:
    body = {"schemas": [ERROR], "status": str(exc.status), "detail": exc.detail}
    if exc.scim_type:
        body["scimType"] = exc.scim_type
    return _out(body, exc.status)


class Ctx:
    def __init__(self, request: Request, db: DbSession, tok: m.ScimToken):
        self.request, self.db, self.tok, self.org_id = request, db, tok, tok.org_id

    def log(self, action: str, **target) -> None:
        audit.append(self.db, self.org_id, action, actor_kind="token", actor_id=self.tok.id,
                     actor_label=f"SCIM token ({self.tok.hint}...)", target=target,
                     ip=client_ip(self.request),
                     user_agent=self.request.headers.get("user-agent", ""))


def scim_ctx(request: Request, db: DbSession = Depends(get_db)) -> Ctx:
    raw = bearer(request)
    tok = db.scalar(select(m.ScimToken).where(m.ScimToken.token_hash == sha256_hex(raw),
                                              m.ScimToken.revoked_at.is_(None))) if raw else None
    if tok is None:
        raise ScimError(401, "missing, invalid or revoked SCIM token")
    org = db.get(m.Org, tok.org_id)
    if org is None or org.delete_after is not None:
        raise ScimError(403, "this workspace is scheduled for deletion")
    now = m.utcnow()
    if tok.last_used_at is None or (now - tok.last_used_at).total_seconds() > 60:
        tok.last_used_at = now
        db.commit()
    return Ctx(request, db, tok)


def _writes(handler):
    """A change to the directory's users or groups: one at a time for a workspace
    (deps.hold_org), and a refused one lets go before the error leaves. The handlers
    are plain ``def``: a wait for the lock must not stop the server's event loop."""
    @functools.wraps(handler)
    def run(*args, **kw):
        db = kw["ctx"].db
        try:
            hold_org(db, kw["ctx"].org_id)
            return handler(*args, **kw)
        except BaseException:
            db.rollback()
            raise
    return run


def install(app) -> None:
    app.include_router(router)

    @app.exception_handler(ScimError)
    async def _scim_error(_request: Request, exc: ScimError):
        return _err(exc)


async def _body(request: Request) -> Dict[str, Any]:
    try:
        body = await request.json()
    except ValueError:
        raise ScimError(400, "the body is not JSON", "invalidSyntax") from None
    if not isinstance(body, dict):
        raise ScimError(400, "the body must be a JSON object", "invalidSyntax")
    return body


def _bool(v: Any) -> bool:
    if isinstance(v, bool):
        return v
    if isinstance(v, str) and v.strip().lower() in ("true", "false"):
        return v.strip().lower() == "true"
    raise ScimError(400, "active must be a boolean", "invalidValue")


def _page(request: Request) -> Tuple[int, int]:
    q = request.query_params
    try:
        start = max(1, int(q.get("startIndex") or 1))
        count = min(MAX_COUNT, max(0, int(q.get("count") or 100)))
    except ValueError:
        raise ScimError(400, "startIndex and count are integers", "invalidValue") from None
    return start, count


def _filter(request: Request, allowed: Dict[str, str]) -> Optional[Tuple[str, str]]:
    raw = request.query_params.get("filter")
    if not raw:
        return None
    mt = _FILTER.match(raw)
    if not mt or mt.group(1).lower() not in allowed:
        raise ScimError(400, "supported filters: " + ", ".join(
            f'{a} eq "..."' for a in sorted(set(allowed.values()))), "invalidFilter")
    return allowed[mt.group(1).lower()], mt.group(2).replace('\\"', '"')


def _location(request: Request, kind: str, rid: str) -> str:
    base = request.app.state.settings.public_url or str(request.base_url).rstrip("/")
    return f"{base}/scim/v2/{kind}/{rid}"


# --------------------------------------------------------------------- roles

def default_role(db: DbSession, org_id: str) -> str:
    conn = db.get(m.SsoConnection, org_id)
    role = conn.default_role if conn is not None else "member"
    return role if role in ("member", "viewer") else "member"


def group_user_ids(db: DbSession, group_id: str) -> List[str]:
    return list(db.scalars(select(m.ScimGroupMember.scim_user_id)
                           .where(m.ScimGroupMember.group_id == group_id)))


def _mapped(db: DbSession, org_id: str) -> bool:
    return (db.scalar(select(func.count()).select_from(m.ScimGroup).where(
        m.ScimGroup.org_id == org_id, m.ScimGroup.role.is_not(None))) or 0) > 0


def role_for(db: DbSession, su: m.ScimUser) -> str:
    roles = list(db.scalars(select(m.ScimGroup.role)
                            .join(m.ScimGroupMember, m.ScimGroupMember.group_id == m.ScimGroup.id)
                            .where(m.ScimGroupMember.scim_user_id == su.id,
                                   m.ScimGroup.role.is_not(None))))
    roles = [r for r in roles if r in ROLES]
    return max(roles, key=ROLE_RANK.get) if roles else default_role(db, su.org_id)


def apply_group_roles(db: DbSession, org_id: str, scim_user_ids: List[str]) -> None:
    """Bring provisioned members' roles in line with their groups (only once
    any group of the workspace maps to a role), all in one commit."""
    from .access import change_role
    hold_org(db, org_id)
    people = []
    if _mapped(db, org_id):
        found = (db.get(m.ScimUser, sid, populate_existing=True) for sid in scim_user_ids)
        people = [su for su in found if su is not None and su.org_id == org_id and su.active]
    for su in sorted(people, key=lambda su: su.user_id):    # row locks in one order
        mem = db.scalar(select(m.Membership).where(
            m.Membership.org_id == org_id, m.Membership.user_id == su.user_id
        ).execution_options(populate_existing=True))
        if mem is None:
            continue
        role = role_for(db, su)
        if mem.role != role:
            change_role(db, mem, role)     # refused for the last owner
    db.commit()


def _join(ctx: Ctx, su: m.ScimUser) -> None:
    db = ctx.db
    mem = db.scalar(select(m.Membership).where(m.Membership.org_id == su.org_id,
                                               m.Membership.user_id == su.user_id))
    if mem is None:
        u = db.get(m.User, su.user_id)
        if u is not None and u.mailbox_proved_at is None:   # as in users_create
            keep_only_the_mailbox(db, u)
        role = role_for(db, su) if _mapped(db, su.org_id) else default_role(db, su.org_id)
        end_sessions(db, su.user_id)
        db.add(m.Membership(org_id=su.org_id, user_id=su.user_id, role=role))


def _leave(ctx: Ctx, su: m.ScimUser) -> None:
    from .access import owners
    db = ctx.db
    mem = db.scalar(select(m.Membership).where(m.Membership.org_id == su.org_id,
                                               m.Membership.user_id == su.user_id))
    if mem is not None:
        if mem.role == "owner" and owners(db, su.org_id) <= 1:
            raise ScimError(409, "this is the workspace's only owner", "mutability")
        db.delete(mem)
    db.query(m.ProjectRole).filter(          # per-project overrides end with the membership
        m.ProjectRole.user_id == su.user_id,
        m.ProjectRole.project_id.in_(select(m.Project.id).where(m.Project.org_id == su.org_id))
    ).delete(synchronize_session=False)
    revoke_tokens_of(db, su.org_id, su.user_id)


# --------------------------------------------------------------------- users

def _user_json(request: Request, db: DbSession, su: m.ScimUser) -> Dict[str, Any]:
    groups = db.execute(select(m.ScimGroup.id, m.ScimGroup.display_name)
                        .join(m.ScimGroupMember, m.ScimGroupMember.group_id == m.ScimGroup.id)
                        .where(m.ScimGroupMember.scim_user_id == su.id)).all()
    out = {"schemas": [USER], "id": su.id, "userName": su.user_name,
           "name": {"givenName": su.given_name, "familyName": su.family_name},
           "displayName": su.display_name or su.user_name,
           "emails": [{"value": su.user_name, "type": "work", "primary": True}],
           "active": su.active,
           "groups": [{"value": gid, "display": name} for gid, name in groups],
           "meta": {"resourceType": "User", "created": su.created_at.isoformat() + "Z",
                    "lastModified": su.updated_at.isoformat() + "Z",
                    "location": _location(request, "Users", su.id)}}
    if su.external_id:
        out["externalId"] = su.external_id
    return out


def _email_of(body: Dict[str, Any], current: str = "") -> str:
    """The address the body names. One in an unusual spelling is refused, as at
    sign-in, unless it is ``current``, the name the user already has (so a user
    from before this rule can still be deactivated)."""
    name = str(body.get("userName") or "").strip()
    if not _is_email(name):
        for e in body.get("emails") or []:
            if isinstance(e, dict) and _is_email(str(e.get("value") or "")):
                name = str(e["value"]).strip()
                break
    if not _is_email(name):
        raise ScimError(400, "userName must be an email address", "invalidValue")
    if name.lower() != current and odd_local_part(name):
        raise ScimError(400, ODD_EMAIL, "invalidValue")
    return name.lower()


def _check_domain(db: DbSession, org_id: str, email: str) -> None:
    from .oidc import verified_domains
    dom = email.rsplit("@", 1)[1]
    if dom not in verified_domains(db, org_id):
        raise ScimError(400, f"{dom} is not a verified domain of this workspace (verify it on "
                             "the Security page first)", "invalidValue")


GONE = ("this account is no longer on a verified domain of this workspace; it can only be "
        "deactivated or deleted here")


def _ours(db: DbSession, su: m.ScimUser) -> bool:
    """Is the account still on a verified domain of this workspace? If not, the directory may
    only take the person out of the workspace: the account itself is not its any more."""
    from .oidc import email_domain, verified_domains
    u = db.get(m.User, su.user_id)
    return u is not None and email_domain(u.email) in verified_domains(db, su.org_id)


def _set_names(su: m.ScimUser, body: Dict[str, Any]) -> None:
    name = body.get("name")
    if isinstance(name, dict):
        su.given_name = str(name.get("givenName") or "")[:200]
        su.family_name = str(name.get("familyName") or "")[:200]
    if "displayName" in body:
        su.display_name = str(body.get("displayName") or "")[:300]
    if "externalId" in body:
        su.external_id = (str(body["externalId"])[:255] or None) if body["externalId"] else None


def _rename(ctx: Ctx, su: m.ScimUser, email: str) -> None:
    if email == su.user_name:
        return
    _check_domain(ctx.db, ctx.org_id, email)
    other = ctx.db.scalar(select(m.User).where(m.User.email == email))
    if other is not None and other.id != su.user_id:
        raise ScimError(409, "another account already has that email", "uniqueness")
    u = ctx.db.get(m.User, su.user_id)
    if u is not None:
        if not _ours(ctx.db, su):
            raise ScimError(400, GONE, "mutability")
        # An outstanding link must not follow a reassigned mailbox.
        ctx.db.query(m.EmailLink).filter(
            m.EmailLink.email.in_([u.email, email]), m.EmailLink.used_at.is_(None)
        ).delete(synchronize_session=False)
        u.email = email
        end_sessions(ctx.db, u.id)
    # An invitation to the old address is not for this person any more, and would not
    # be found by their new one when they leave.
    ctx.db.query(m.Invite).filter(
        m.Invite.org_id == ctx.org_id, m.Invite.email == su.user_name,
        m.Invite.used_at.is_(None)).delete(synchronize_session=False)
    su.user_name = email


def _set_active(ctx: Ctx, su: m.ScimUser, active: bool) -> bool:
    """Returns True when the account's sessions must end."""
    if active == su.active and (active or ctx.db.scalar(select(m.Membership.id).where(
            m.Membership.org_id == su.org_id, m.Membership.user_id == su.user_id)) is None):
        return False        # already so; somebody who is a member all the same is removed
    ours = _ours(ctx.db, su)
    if active:
        if not ours:
            raise ScimError(400, GONE, "mutability")
        su.active = True
        _join(ctx, su)
        return False
    _leave(ctx, su)
    su.active = False
    return ours


def _user(ctx: Ctx, uid: str) -> m.ScimUser:
    su = ctx.db.get(m.ScimUser, uid)
    if su is None or su.org_id != ctx.org_id:
        raise ScimError(404, "no such user")
    return su


def _named(value: str):
    """The user of this name. A spelling that only becomes a plain address when
    lower-cased (a Kelvin sign) names nobody: the directory would go on to change
    the plain address's user."""
    low = value.strip().lower()
    if odd_local_part(value) and not odd_local_part(low):
        return false()
    return func.lower(m.ScimUser.user_name) == low


@router.get("/Users")
def users_list(request: Request, ctx: Ctx = Depends(scim_ctx)):
    start, count = _page(request)
    f = _filter(request, {"username": "userName", "externalid": "externalId",
                          "emails.value": "emails.value", "emails": "emails.value"})
    q = select(m.ScimUser).where(m.ScimUser.org_id == ctx.org_id)
    if f is not None:
        attr, val = f
        if attr == "externalId":
            q = q.where(m.ScimUser.external_id == val)
        else:
            q = q.where(_named(val))
    total = ctx.db.scalar(select(func.count()).select_from(q.subquery())) or 0
    rows = list(ctx.db.scalars(q.order_by(m.ScimUser.created_at, m.ScimUser.id)
                               .offset(start - 1).limit(count)))
    return _out({"schemas": [LIST], "totalResults": total, "startIndex": start,
                 "itemsPerPage": len(rows),
                 "Resources": [_user_json(request, ctx.db, su) for su in rows]})


@router.post("/Users")
@_writes
def users_create(request: Request, ctx: Ctx = Depends(scim_ctx),
                 body: Dict[str, Any] = Depends(_body)):
    db = ctx.db
    email = _email_of(body)
    _check_domain(db, ctx.org_id, email)
    u = db.scalar(select(m.User).where(m.User.email == email))
    if u is not None and db.scalar(select(m.ScimUser).where(
            m.ScimUser.org_id == ctx.org_id, m.ScimUser.user_id == u.id)) is not None:
        raise ScimError(409, "that user is already provisioned in this workspace", "uniqueness")
    if u is None:
        u = m.User(email=email, pw_hash=NO_PASSWORD, mailbox_proved_at=m.utcnow())
        db.add(u)
        db.flush()
    elif u.mailbox_proved_at is None and db.scalar(select(m.Membership).where(
            m.Membership.org_id == ctx.org_id, m.Membership.user_id == u.id)) is None:
        keep_only_the_mailbox(db, u)      # as at a first single sign-on (oidc.sign_in)
    su = m.ScimUser(org_id=ctx.org_id, user_id=u.id, user_name=email,
                    active=_bool(body.get("active", True)))
    _set_names(su, body)
    db.add(su)
    db.flush()
    if su.active:
        _join(ctx, su)
    db.commit()
    ctx.log("scim.user_created", scim_id=su.id, user_id=u.id, active=su.active)
    return _out(_user_json(request, db, su), 201)


@router.get("/Users/{uid}")
def users_get(uid: str, request: Request, ctx: Ctx = Depends(scim_ctx)):
    return _out(_user_json(request, ctx.db, _user(ctx, uid)))


def _finish_user(ctx: Ctx, su: m.ScimUser, end: bool, action: str):
    su.updated_at = m.utcnow()
    if end:
        end_sessions(ctx.db, su.user_id)
    ctx.db.commit()
    ctx.log(action, scim_id=su.id, user_id=su.user_id, active=su.active)
    return _out(_user_json(ctx.request, ctx.db, su))


@router.put("/Users/{uid}")
@_writes
def users_replace(uid: str, request: Request, ctx: Ctx = Depends(scim_ctx),
                  body: Dict[str, Any] = Depends(_body)):
    su = _user(ctx, uid)
    _rename(ctx, su, _email_of(body, su.user_name))
    for k in ("name", "displayName", "externalId"):
        body.setdefault(k, None if k != "name" else {})
    _set_names(su, body)
    end = _set_active(ctx, su, _bool(body.get("active", su.active)))   # absent = unchanged
    return _finish_user(ctx, su, end, "scim.user_replaced")


_EMAIL_PATH = re.compile(r'^emails(\[.*\])?(\.value)?$', re.I)


def _patch_user_attr(ctx: Ctx, su: m.ScimUser, path: str, value: Any, op: str) -> bool:
    p = path.strip()
    low = p.lower()
    if low == "active":
        return _set_active(ctx, su, _bool(value) if op != "remove" else False)
    if low == "username":
        _rename(ctx, su, _email_of({"userName": value}, su.user_name))
    elif _EMAIL_PATH.match(p) and op != "remove":
        v = value[0].get("value") if isinstance(value, list) and value and \
            isinstance(value[0], dict) else value
        _rename(ctx, su, _email_of({"userName": v}, su.user_name))
    elif low == "name.givenname":
        su.given_name = "" if op == "remove" else str(value or "")[:200]
    elif low == "name.familyname":
        su.family_name = "" if op == "remove" else str(value or "")[:200]
    elif low == "name" and isinstance(value, dict):
        _set_names(su, {"name": value})
    elif low == "displayname":
        su.display_name = "" if op == "remove" else str(value or "")[:300]
    elif low == "externalid":
        su.external_id = None if op == "remove" else (str(value or "")[:255] or None)
    # Other attributes (title, the enterprise extension...) are not kept.
    return False


def _ops(body: Dict[str, Any]) -> List[Dict[str, Any]]:
    ops = body.get("Operations")
    if not isinstance(ops, list) or not ops:
        raise ScimError(400, "a PatchOp needs Operations", "invalidSyntax")
    out = []
    for op in ops:
        if not isinstance(op, dict):
            raise ScimError(400, "each operation is an object", "invalidSyntax")
        name = str(op.get("op") or "").lower()
        if name not in ("add", "replace", "remove"):
            raise ScimError(400, "op: add, replace or remove", "invalidSyntax")
        out.append(dict(op, op=name))
    return out


@router.patch("/Users/{uid}")
@_writes
def users_patch(uid: str, request: Request, ctx: Ctx = Depends(scim_ctx),
                body: Dict[str, Any] = Depends(_body)):
    su = _user(ctx, uid)
    end = False
    for op in _ops(body):
        path, value = op.get("path"), op.get("value")
        if path:
            end = _patch_user_attr(ctx, su, str(path), value, op["op"]) or end
        elif isinstance(value, dict) and op["op"] != "remove":
            for k, v in value.items():
                end = _patch_user_attr(ctx, su, k, v, op["op"]) or end
        else:
            raise ScimError(400, "an operation without a path needs an object value",
                            "invalidSyntax")
    return _finish_user(ctx, su, end, "scim.user_updated")


@router.delete("/Users/{uid}")
@_writes
def users_delete(uid: str, ctx: Ctx = Depends(scim_ctx)):
    db = ctx.db
    su = _user(ctx, uid)
    if su.active:
        _leave(ctx, su)
    user_id, ours = su.user_id, _ours(db, su)
    db.delete(su)
    if not ours:
        db.commit()
        ctx.log("scim.user_deleted", scim_id=uid, user_id=user_id)
        return Response(status_code=204)
    revoke_sessions(db, user_id)
    hold_user(db, user_id)      # and FOR UPDATE: a join under way commits first, and counts
    u = db.scalar(select(m.User).where(m.User.id == user_id).with_for_update()
                  .execution_options(populate_existing=True))
    left = db.scalar(select(func.count()).select_from(m.Membership)
                     .where(m.Membership.user_id == user_id)) or 0
    if u is not None and left == 0 and u.pw_hash == NO_PASSWORD:
        db.delete(u)     # an account only this workspace's IdP made, with nothing left
    db.commit()
    ctx.log("scim.user_deleted", scim_id=uid, user_id=user_id)
    return Response(status_code=204)


# -------------------------------------------------------------------- groups

def _group_json(request: Request, db: DbSession, g: m.ScimGroup) -> Dict[str, Any]:
    members = db.execute(select(m.ScimUser.id, m.ScimUser.user_name)
                         .join(m.ScimGroupMember, m.ScimGroupMember.scim_user_id == m.ScimUser.id)
                         .where(m.ScimGroupMember.group_id == g.id)).all()
    out = {"schemas": [GROUP], "id": g.id, "displayName": g.display_name,
           "members": [{"value": sid, "display": name, "type": "User"} for sid, name in members],
           "meta": {"resourceType": "Group", "created": g.created_at.isoformat() + "Z",
                    "lastModified": g.updated_at.isoformat() + "Z",
                    "location": _location(request, "Groups", g.id)}}
    if g.external_id:
        out["externalId"] = g.external_id
    return out


def _group(ctx: Ctx, gid: str) -> m.ScimGroup:
    g = ctx.db.get(m.ScimGroup, gid)
    if g is None or g.org_id != ctx.org_id:
        raise ScimError(404, "no such group")
    return g


def _member_ids(ctx: Ctx, value: Any) -> List[str]:
    items = value if isinstance(value, list) else [value]
    ids = [str(i.get("value")) for i in items if isinstance(i, dict) and i.get("value")]
    known = set(ctx.db.scalars(select(m.ScimUser.id).where(
        m.ScimUser.org_id == ctx.org_id, m.ScimUser.id.in_(ids)))) if ids else set()
    unknown = [i for i in ids if i not in known]
    if unknown:
        raise ScimError(400, f"not a user of this workspace: {unknown[0]}", "invalidValue")
    return ids


def _add_members(db: DbSession, g: m.ScimGroup, ids: List[str]) -> None:
    have = set(group_user_ids(db, g.id))
    for sid in ids:
        if sid not in have:
            db.add(m.ScimGroupMember(group_id=g.id, scim_user_id=sid))
            have.add(sid)


def _remove_members(db: DbSession, g: m.ScimGroup, ids: Optional[List[str]]) -> None:
    q = db.query(m.ScimGroupMember).filter(m.ScimGroupMember.group_id == g.id)
    if ids is not None:
        q = q.filter(m.ScimGroupMember.scim_user_id.in_(ids))
    q.delete(synchronize_session=False)


def _rename_group(ctx: Ctx, g: m.ScimGroup, name: Any) -> None:
    name = str(name or "").strip()[:300]
    if not name:
        raise ScimError(400, "displayName is required", "invalidValue")
    clash = ctx.db.scalar(select(m.ScimGroup).where(m.ScimGroup.org_id == ctx.org_id,
                                                    m.ScimGroup.display_name == name))
    if clash is not None and clash.id != g.id:
        raise ScimError(409, "a group with that displayName exists", "uniqueness")
    g.display_name = name


def _finish_group(ctx: Ctx, g: m.ScimGroup, touched: set, action: str, status: int = 200):
    g.updated_at = m.utcnow()
    ctx.db.commit()
    apply_group_roles(ctx.db, ctx.org_id, sorted(touched | set(group_user_ids(ctx.db, g.id))))
    ctx.log(action, group_id=g.id, members=len(group_user_ids(ctx.db, g.id)))
    return _out(_group_json(ctx.request, ctx.db, g), status)


@router.get("/Groups")
def groups_list(request: Request, ctx: Ctx = Depends(scim_ctx)):
    start, count = _page(request)
    f = _filter(request, {"displayname": "displayName", "externalid": "externalId"})
    q = select(m.ScimGroup).where(m.ScimGroup.org_id == ctx.org_id)
    if f is not None:
        q = q.where(m.ScimGroup.display_name == f[1] if f[0] == "displayName"
                    else m.ScimGroup.external_id == f[1])
    total = ctx.db.scalar(select(func.count()).select_from(q.subquery())) or 0
    rows = list(ctx.db.scalars(q.order_by(m.ScimGroup.created_at, m.ScimGroup.id)
                               .offset(start - 1).limit(count)))
    return _out({"schemas": [LIST], "totalResults": total, "startIndex": start,
                 "itemsPerPage": len(rows),
                 "Resources": [_group_json(request, ctx.db, g) for g in rows]})


@router.post("/Groups")
@_writes
def groups_create(request: Request, ctx: Ctx = Depends(scim_ctx),
                  body: Dict[str, Any] = Depends(_body)):
    g = m.ScimGroup(org_id=ctx.org_id, display_name="",
                    external_id=(str(body.get("externalId"))[:255] if body.get("externalId")
                                 else None))
    _rename_group(ctx, g, body.get("displayName"))
    ids = _member_ids(ctx, body.get("members") or [])
    ctx.db.add(g)
    ctx.db.flush()
    _add_members(ctx.db, g, ids)
    return _finish_group(ctx, g, set(ids), "scim.group_created", 201)


@router.get("/Groups/{gid}")
def groups_get(gid: str, request: Request, ctx: Ctx = Depends(scim_ctx)):
    return _out(_group_json(request, ctx.db, _group(ctx, gid)))


@router.put("/Groups/{gid}")
@_writes
def groups_replace(gid: str, request: Request, ctx: Ctx = Depends(scim_ctx),
                   body: Dict[str, Any] = Depends(_body)):
    g = _group(ctx, gid)
    _rename_group(ctx, g, body.get("displayName"))
    ids = _member_ids(ctx, body.get("members") or [])
    before = set(group_user_ids(ctx.db, g.id))
    _remove_members(ctx.db, g, None)
    ctx.db.flush()
    _add_members(ctx.db, g, ids)
    return _finish_group(ctx, g, before | set(ids), "scim.group_replaced")


_MEMBER_FILTER = re.compile(r'^members\[\s*value\s+eq\s+"([^"]+)"\s*\]$', re.I)


@router.patch("/Groups/{gid}")
@_writes
def groups_patch(gid: str, request: Request, ctx: Ctx = Depends(scim_ctx),
                 body: Dict[str, Any] = Depends(_body)):
    g = _group(ctx, gid)
    touched: set = set()
    for op in _ops(body):
        path = str(op.get("path") or "").strip()
        value, name = op.get("value"), op["op"]
        one = _MEMBER_FILTER.match(path)
        if one and name == "remove":
            touched.add(one.group(1))
            _remove_members(ctx.db, g, [one.group(1)])
        elif path.lower() == "members":
            ids = _member_ids(ctx, value) if value is not None else None
            if name == "add":
                _add_members(ctx.db, g, ids or [])
            elif name == "remove":
                touched |= set(ids if ids is not None else group_user_ids(ctx.db, g.id))
                _remove_members(ctx.db, g, ids)
            else:
                touched |= set(group_user_ids(ctx.db, g.id))
                _remove_members(ctx.db, g, None)
                ctx.db.flush()
                _add_members(ctx.db, g, ids or [])
            touched |= set(ids or [])
        elif path.lower() == "displayname" and name != "remove":
            _rename_group(ctx, g, value)
        elif path.lower() == "externalid":
            g.external_id = None if name == "remove" else (str(value or "")[:255] or None)
        elif not path and isinstance(value, dict) and name != "remove":
            if "displayName" in value:
                _rename_group(ctx, g, value["displayName"])
            if "externalId" in value:
                g.external_id = str(value["externalId"] or "")[:255] or None
            if "members" in value:
                ids = _member_ids(ctx, value["members"])
                if name == "replace":
                    touched |= set(group_user_ids(ctx.db, g.id))
                    _remove_members(ctx.db, g, None)
                    ctx.db.flush()
                _add_members(ctx.db, g, ids)
                touched |= set(ids)
        else:
            raise ScimError(400, f"unsupported patch path: {path or '(none)'}", "invalidPath")
        ctx.db.flush()
    return _finish_group(ctx, g, touched, "scim.group_updated")


@router.delete("/Groups/{gid}")
@_writes
def groups_delete(gid: str, ctx: Ctx = Depends(scim_ctx)):
    g = _group(ctx, gid)
    members = group_user_ids(ctx.db, g.id)
    ctx.db.delete(g)
    ctx.db.commit()
    apply_group_roles(ctx.db, ctx.org_id, members)
    ctx.log("scim.group_deleted", group_id=gid)
    return Response(status_code=204)


# ----------------------------------------------------------- discovery

@router.get("/ServiceProviderConfig")
def service_provider_config(ctx: Ctx = Depends(scim_ctx)):
    no = {"supported": False}
    return _out({
        "schemas": ["urn:ietf:params:scim:schemas:core:2.0:ServiceProviderConfig"],
        "documentationUri": "https://github.com/attenlabs/hotato/blob/main/docs/SELF-HOST.md",
        "patch": {"supported": True}, "bulk": dict(no, maxOperations=0, maxPayloadSize=0),
        "filter": {"supported": True, "maxResults": MAX_COUNT}, "changePassword": no,
        "sort": no, "etag": no,
        "authenticationSchemes": [{"type": "oauthbearertoken", "name": "Bearer token",
                                   "description": "A SCIM token from the Security page",
                                   "primary": True}]})


@router.get("/ResourceTypes")
def resource_types(request: Request, ctx: Ctx = Depends(scim_ctx)):
    res = [{"schemas": ["urn:ietf:params:scim:schemas:core:2.0:ResourceType"], "id": k,
            "name": k, "endpoint": f"/{k}s", "schema": s,
            "meta": {"resourceType": "ResourceType",
                     "location": _location(request, "ResourceTypes", k)}}
           for k, s in (("User", USER), ("Group", GROUP))]
    return _out({"schemas": [LIST], "totalResults": 2, "startIndex": 1, "itemsPerPage": 2,
                 "Resources": res})


@router.get("/Schemas")
def schemas(ctx: Ctx = Depends(scim_ctx)):
    def attr(name, typ="string", **kw):
        return dict({"name": name, "type": typ, "multiValued": False, "required": False,
                     "mutability": "readWrite", "returned": "default",
                     "uniqueness": "none"}, **kw)
    user = {"id": USER, "name": "User", "attributes": [
        attr("userName", required=True, uniqueness="server"), attr("displayName"),
        attr("externalId"), attr("active", "boolean"),
        attr("name", "complex", subAttributes=[attr("givenName"), attr("familyName")]),
        attr("emails", "complex", multiValued=True, subAttributes=[attr("value")])]}
    group = {"id": GROUP, "name": "Group", "attributes": [
        attr("displayName", required=True, uniqueness="server"), attr("externalId"),
        attr("members", "complex", multiValued=True, subAttributes=[attr("value")])]}
    return _out({"schemas": [LIST], "totalResults": 2, "startIndex": 1, "itemsPerPage": 2,
                 "Resources": [user, group]})
