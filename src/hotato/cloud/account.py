"""The signed-in person's own account page (/account): password, second
factor, signed-in sessions, a copy of their personal data (data-subject
export) and deleting the account.

Every POST carries ``csrf_guard``; the audit middleware records each one in
every workspace the account belongs to.
"""

from __future__ import annotations

import json
from typing import Optional

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session as DbSession

from . import audit, mfa
from . import db as m
from .deps import (
    SESSION_COOKIE,
    LoginRedirect,
    csrf_binding,
    csrf_guard,
    get_db,
    is_demo,
    policy_limits,
    redirect,
    render,
    require_user,
    revoke_sessions,
    rotate_session,
    set_cookie,
)
from .security import (
    hash_password,
    new_login_refusal,
    pwned_count,
    sha256_hex,
    verify_password,
)

router = APIRouter()
NO_PASSWORD = "!sso"    # every hash that starts with "!" means no password (has_password)
SESSION_REF = 16    # characters of a session's id hash shown and used to revoke it


def has_password(user: m.User) -> bool:
    """False for an account opened by single sign-on, the directory or a link
    ("!sso", "!email-link"), or one whose password a reset removed."""
    return not user.pw_hash.startswith("!")


def _user(request: Request, user: m.User = Depends(require_user)) -> m.User:
    if is_demo(request):
        raise HTTPException(403, "The demo workspace has no account settings.")
    return user


def check_new_password(request: Request, password: str, email: str) -> Optional[str]:
    """The reason a new password is refused, or None (offline rules, then the
    opt-in breached-password check)."""
    err = new_login_refusal(password, email)
    if err is None and request.app.state.settings.pwned_check:
        n = pwned_count(password, transport=getattr(request.app.state, "pwned_transport", None))
        if n:
            err = ("That password appears in known data breaches. Pick another.")
    return err


def _page(request: Request, db: DbSession, user: m.User, status: int = 200, **extra):
    here = sha256_hex(csrf_binding(request) or "-")
    sessions = list(db.scalars(select(m.Session).where(m.Session.user_id == user.id)
                               .order_by(m.Session.created_at.desc())))
    row = db.get(m.UserMfa, user.id)
    ctx = dict(user=user, sessions=sessions, here=here, ref_len=SESSION_REF,
               mfa_on=row is not None and row.enabled_at is not None,
               mfa_codes_left=len(row.recovery or []) if row is not None else 0,
               mfa_required=policy_limits(db, user.id)[2],
               has_password=has_password(user), setup=None, codes=None,
               error=None, notice=None)
    ctx.update(extra)
    return render(request, "account.html", status, **ctx)


@router.get("/account")
def account(request: Request, notice: str = "", user=Depends(_user),
            db: DbSession = Depends(get_db)):
    notes = {"password": "Password changed. Your other sessions were signed out.",
             "revoked": "Session signed out.", "others": "Every other session was signed out.",
             "mfa-off": "Two-factor sign-in is off.",
             "password-set": "Password set. Your other sessions were signed out.",
             "password-removed": "You signed in with the emailed link. This account's old "
                                 "password was removed and every other session was signed "
                                 "out. API tokens and unused invitations made with the account "
                                 "stopped working too. Set a new password below if you want one."}
    return _page(request, db, user, notice=notes.get(notice))


def _write_password(request: Request, db: DbSession, user, old: str, new: str):
    """Store a new password, unless the account was reset since the request read it
    (deps.keep_only_the_mailbox): then the reset wins and the person signs in again.
    The write comes first, so it waits for a reset that is under way."""
    n = db.query(m.User).filter(m.User.id == user.id, m.User.pw_hash == old).update(
        {"pw_hash": hash_password(new), "password_changed_at": m.utcnow(),
         "failed_logins": 0, "locked_until": None}, synchronize_session=False)
    if not n:
        db.rollback()
        raise LoginRedirect("/account")
    raw, age = rotate_session(request, db, user.id)
    resp = redirect("/account?notice=password-set" if old.startswith("!") else
                    "/account?notice=password")
    set_cookie(request, resp, SESSION_COOKIE, raw, max_age=age)
    return resp


@router.post("/account/password", dependencies=[Depends(csrf_guard)])
def change_password(request: Request, current: str = Form(""), new: str = Form(""),
                    user=Depends(_user), db: DbSession = Depends(get_db)):
    if not has_password(user):
        return _page(request, db, user, 400, error="This account signs in with SSO or an "
                     "emailed link and has no password to change. Set one below.")
    old = user.pw_hash
    if not verify_password(old, current):
        return _page(request, db, user, 401, error="The current password is wrong.")
    err = check_new_password(request, new, user.email)
    if err:
        return _page(request, db, user, 400, error=err)
    return _write_password(request, db, user, old, new)


@router.post("/account/password/set", dependencies=[Depends(csrf_guard)])
def set_password(request: Request, new: str = Form(""), user=Depends(_user),
                 db: DbSession = Depends(get_db)):
    """A first password for an account that has none. The signed-in session is
    the proof: there is no current password to ask for."""
    if has_password(user):
        return _page(request, db, user, 400, error="This account has a password. Change it "
                     "with the current one.")
    old = user.pw_hash
    err = check_new_password(request, new, user.email)
    if err:
        return _page(request, db, user, 400, error=err)
    return _write_password(request, db, user, old, new)


@router.post("/account/sessions/{ref}/revoke", dependencies=[Depends(csrf_guard)])
def session_revoke(ref: str, user=Depends(_user), db: DbSession = Depends(get_db)):
    if len(ref) != SESSION_REF or not all(c in "0123456789abcdef" for c in ref):
        raise HTTPException(404, "not found")
    rows = list(db.scalars(select(m.Session).where(m.Session.user_id == user.id,
                                                   m.Session.id_hash.startswith(ref))))
    if len(rows) != 1:
        raise HTTPException(404, "not found")
    db.delete(rows[0])
    db.commit()
    return redirect("/account?notice=revoked")


@router.post("/account/sessions/revoke-others", dependencies=[Depends(csrf_guard)])
def sessions_revoke_others(request: Request, user=Depends(_user),
                           db: DbSession = Depends(get_db)):
    revoke_sessions(db, user.id, keep=mfa.current_session_hash(request))
    return redirect("/account?notice=others")


# ------------------------------------------------------------------- MFA

@router.post("/account/mfa/setup", dependencies=[Depends(csrf_guard)])
def mfa_setup(request: Request, user=Depends(_user), db: DbSession = Depends(get_db)):
    return _page(request, db, user, setup=mfa.setup(request, db, user))


@router.post("/account/mfa/confirm", dependencies=[Depends(csrf_guard)])
def mfa_confirm(request: Request, code: str = Form(""), user=Depends(_user),
                db: DbSession = Depends(get_db)):
    codes = mfa.confirm(request, db, user, code)
    if codes is None:
        row = db.get(m.UserMfa, user.id)
        setup = None
        if row is not None and row.enabled_at is None:
            from .security import totp_uri
            secret = request.app.state.vault.decrypt(row.secret_enc)
            setup = {"secret": secret, "uri": totp_uri(secret, user.email)}
        return _page(request, db, user, 400, setup=setup,
                     error="That code is wrong. Check the time on your phone and try again.")
    raw, age = rotate_session(request, db, user.id, mfa=True)
    resp = _page(request, db, user, codes=codes,
                 notice="Two-factor sign-in is on. Keep these recovery codes somewhere safe.")
    set_cookie(request, resp, SESSION_COOKIE, raw, max_age=age)
    return resp


def _second_factor_ok(request: Request, db: DbSession, user: m.User, password: str,
                      code: str) -> bool:
    row = mfa.enabled(db, user.id)
    if row is None or not mfa.check_code(request, db, row, code):
        return False
    return not has_password(user) or verify_password(user.pw_hash, password)


@router.post("/account/mfa/disable", dependencies=[Depends(csrf_guard)])
def mfa_disable(request: Request, password: str = Form(""), code: str = Form(""),
                user=Depends(_user), db: DbSession = Depends(get_db)):
    if policy_limits(db, user.id)[2]:
        return _page(request, db, user, 409, error="A workspace you belong to requires "
                     "two-factor sign-in, so it cannot be turned off.")
    if not _second_factor_ok(request, db, user, password, code):
        return _page(request, db, user, 401, error="The password or code is wrong.")
    db.delete(db.get(m.UserMfa, user.id))
    raw, age = rotate_session(request, db, user.id, mfa=False)
    resp = redirect("/account?notice=mfa-off")
    set_cookie(request, resp, SESSION_COOKIE, raw, max_age=age)
    return resp


@router.post("/account/mfa/recovery", dependencies=[Depends(csrf_guard)])
def mfa_recovery(request: Request, code: str = Form(""), user=Depends(_user),
                 db: DbSession = Depends(get_db)):
    row = mfa.enabled(db, user.id)
    if row is None or not mfa.check_code(request, db, row, code):
        return _page(request, db, user, 401, error="That code is wrong.")
    codes = mfa.new_recovery(row)
    db.commit()
    return _page(request, db, user, codes=codes,
                 notice="New recovery codes. The old ones no longer work.")


# ------------------------------------------------------- data-subject export

def _personal_chunks(db, user, org_id, budget):
    """Only project the disclosed fields. Scope each query before applying the limit."""
    def iso(t):
        return t.isoformat() if t else None

    account = {"id": user.id, "email": user.email, "created_at": iso(user.created_at),
               "has_password": has_password(user), "password_changed_at": iso(user.password_changed_at),
               "mfa_enabled": mfa.enabled(db, user.id) is not None}
    yield '{"schema":"hotato.cloud.personal-data.v1","exported_at":' + json.dumps(iso(m.utcnow()))
    yield ',"account":' + json.dumps(account)
    mem, sess, ident, scim = m.Membership, m.Session, m.SsoIdentity, m.ScimUser
    comment, tok, ev = m.CallComment, m.ApiToken, m.AuditEvent
    sections = {
        "memberships": select(mem.org_id, m.Org.name.label("org_name"), mem.role)
            .join(m.Org, m.Org.id == mem.org_id).where(mem.user_id == user.id),
        "sso_identities": select(ident.org_id, ident.issuer, ident.subject, ident.email,
                                 ident.last_login_at).where(ident.user_id == user.id),
        "provisioning": select(scim.org_id, scim.user_name, scim.external_id, scim.active,
                               scim.given_name, scim.family_name).where(scim.user_id == user.id),
        "call_comments": select(comment.project_id, comment.call_pk, comment.body, comment.at_s,
                                comment.created_at).where(comment.author_id == user.id),
        "api_tokens_created": select(tok.project_id, tok.name, tok.hint, tok.created_at)
            .where(tok.created_by == user.id),
        "audit_entries": select(ev).where(ev.actor_id == user.id).order_by(ev.org_id, ev.seq),
    }
    if org_id is None:
        sections["sessions"] = select(sess.created_at, sess.last_seen_at, sess.ip, sess.user_agent,
                                      sess.method).where(sess.user_id == user.id)
    else:
        projects = select(m.Project.id).where(m.Project.org_id == org_id)
        for key, model in (("memberships", mem), ("sso_identities", ident), ("provisioning", scim),
                           ("audit_entries", ev)):
            sections[key] = sections[key].where(model.org_id == org_id)
        for key, model in (("call_comments", comment), ("api_tokens_created", tok)):
            sections[key] = sections[key].where(model.project_id.in_(projects))

    for key, q in sections.items():
        yield ',' + json.dumps(key) + ':['
        sep = ""
        with db.execute(q.limit(budget.rows + 1).execution_options(yield_per=64)) as result:
            for rows in result.partitions(64):
                budget.charge(rows=len(rows))
                if key == "audit_entries":
                    pii = audit.pii_map(db, [r[0] for r in rows])
                for row in rows:
                    obj = audit.as_dict(row[0], pii) if key == "audit_entries" else dict(row._mapping)
                    yield sep + json.dumps(obj, default=iso)
                    sep = ","
        yield "]"
    yield "}"


def personal_data(db: DbSession, user: m.User, org_id: Optional[str] = None) -> dict:
    """JSON-ready data for non-HTTP callers; the routes stream sections instead."""
    from . import bounds, config
    return json.loads("".join(_personal_chunks(db, user, org_id, bounds.Budget(config.Settings))))


def personal_download(request, db, user, name, org_id=None):
    from . import bounds, export
    budget = bounds.Budget(request.app.state.settings)
    return export.text_download(_personal_chunks(db, user, org_id, budget), budget,
                                "application/json", name)


@router.get("/account/export.json")
def account_export(request: Request, user=Depends(_user), db: DbSession = Depends(get_db)):
    stamp = m.utcnow().strftime("%Y%m%dT%H%M%SZ")
    return personal_download(request, db, user, f"hotato-personal-data-{stamp}.json")


# ------------------------------------------------------------ delete account

def sole_owner_orgs(db: DbSession, user_id: str) -> list:
    """Workspaces where this account is the only owner."""
    out = []
    for org in db.scalars(select(m.Org).join(m.Membership, m.Membership.org_id == m.Org.id)
                          .where(m.Membership.user_id == user_id, m.Membership.role == "owner")):
        n = db.scalar(select(func.count()).select_from(m.Membership).where(
            m.Membership.org_id == org.id, m.Membership.role == "owner")) or 0
        if n <= 1:
            out.append(org)
    return out


def erase_user(request: Request, db: DbSession, user: m.User, *, actor: str = "self") -> bool:
    """False, with nothing done, when the account is the only owner of a workspace.
    Otherwise delete it in one commit: comment bylines cleared and the row removed
    (sessions, memberships, SSO links, MFA and SCIM rows go with it). Then an audit
    entry in each of its workspaces, and its audit personal fields pseudonymised.
    In that order, because an audit entry commits and so would let go of the lock."""
    from .deps import client_ip, hold_org, revoke_tokens_of
    orgs = audit.user_org_ids(db, user.id)
    for org_id in sorted(orgs):     # all of them before the person's own row
        hold_org(db, org_id)
    if sole_owner_orgs(db, user.id):        # the other owner left a moment ago
        db.rollback()
        return False
    user_id, email = user.id, user.email
    for org_id in orgs:
        revoke_tokens_of(db, org_id, user.id)
    for c in db.scalars(select(m.CallComment).where(m.CallComment.author_id == user.id)):
        c.author_id, c.author_email = None, "deleted account"
    db.query(m.Session).filter(m.Session.user_id == user.id).delete(synchronize_session=False)
    db.delete(user)
    db.commit()
    audit.record(db, orgs, "account.deleted", actor_kind="user" if actor == "self" else "system",
                 actor_id=user_id, actor_label=email, target={"by": actor},
                 ip=client_ip(request), user_agent=request.headers.get("user-agent", ""))
    audit.pseudonymise(db, request.app.state.vault.audit_key, actor_id=user_id)
    return True


@router.post("/account/delete", dependencies=[Depends(csrf_guard)])
def account_delete(request: Request, confirm: str = Form(""), password: str = Form(""),
                   code: str = Form(""), user=Depends(_user), db: DbSession = Depends(get_db)):
    if confirm.strip().lower() != user.email:
        return _page(request, db, user, 400, error="Type your email address to confirm.")
    if has_password(user) and not verify_password(user.pw_hash, password):
        return _page(request, db, user, 401, error="The password is wrong.")
    if mfa.enabled(db, user.id) is not None and not _second_factor_ok(
            request, db, user, password, code):
        return _page(request, db, user, 401, error="The two-factor code is wrong.")
    if not erase_user(request, db, user):
        names = ", ".join(o.name for o in sole_owner_orgs(db, user.id)) or "a workspace"
        return _page(request, db, user, 409, error=f"You are the only owner of {names}. Make "
                     "someone else an owner, or delete the workspace, first.")
    request.state.not_signed_in = True      # erase_user wrote the entries; another one here
    resp = redirect("/login")               # would hold the address again
    resp.delete_cookie(SESSION_COOKIE, path="/")
    return resp
