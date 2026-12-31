"""Server-side commands (need the extra): serve, drain, monitor-tick, worker
and admin create-user, reset-user and check-accounts."""

from __future__ import annotations

import functools
import getpass
import sys
from typing import Optional


def serve(host: str, port: int) -> int:
    import uvicorn

    from .app import create_app
    from .config import ConfigError

    try:
        app = create_app()
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    # Only a loopback bind counts as local: a closed install with no admin token
    # opens its first account to /signup then, and otherwise never
    # (web.first_account_rule; any other entrypoint stays closed).
    app.state.local_bind = host in ("127.0.0.1", "localhost", "::1")
    kw = {}
    if app.state.settings.log_format == "json":
        kw["log_config"] = None   # uvicorn's own records go through the JSON handler too
    uvicorn.run(app, host=host, port=port, proxy_headers=False, access_log=False,
                log_level="warning", **kw)
    return 0


def create_user(email: str, org_name: str, password: Optional[str]) -> int:
    from sqlalchemy import select

    from . import db as m
    from .app import create_app
    from .config import ConfigError
    from .security import ODD_EMAIL, new_login_refusal, odd_local_part
    from .web import _create_account, create_org_with_project

    try:
        app = create_app()
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if odd_local_part(email):
        print(f"error: {ODD_EMAIL}", file=sys.stderr)
        return 2
    email = email.strip().lower()
    if password is None:
        password = getpass.getpass("Password: ")
        if password != getpass.getpass("Repeat password: "):
            print("error: passwords differ", file=sys.stderr)
            return 2
    problem = new_login_refusal(password, email)
    if problem:
        print(f"error: {problem}", file=sys.stderr)
        return 2
    with app.state.sessions() as db:
        if db.scalar(select(m.User).where(m.User.email == email)):
            print(f"error: {email} already has an account", file=sys.stderr)
            return 2
        user = _create_account(db, email, password)
        _, proj = create_org_with_project(db, user, org_name)
        db.commit()
        print(f"created {email} as owner of {org_name!r}; project id {proj.id}")
    return 0


def _app_or_none():
    from .app import create_app
    from .config import ConfigError
    try:
        return create_app()
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
    return None


def _needs_database(command):
    """Exit 2 with one line, never a traceback, when the database cannot be used."""
    @functools.wraps(command)
    def run(*args, **kw):
        from sqlalchemy.exc import SQLAlchemyError
        try:
            return command(*args, **kw)
        except (SQLAlchemyError, ImportError) as exc:     # ImportError: its driver is missing
            print(f"error: cannot use the database DATABASE_URL names ({type(exc).__name__})",
                  file=sys.stderr)
            return 2
    return run


@_needs_database
def reset_user(email: str, *, set_password: bool = False, password: Optional[str] = None) -> int:
    """Take every way in off an account: its password, second factor, sessions and
    linked sign-ons, and the API tokens and unused invitations made with it. The
    account and its workspaces stay. For an account that may be in the wrong hands,
    or whose owner is locked out by a second factor that is not theirs."""
    from sqlalchemy import select

    from . import audit, emailauth, saml
    from . import db as m
    from .deps import keep_only_the_mailbox
    from .security import hash_password, new_login_refusal

    app = _app_or_none()
    if app is None:
        return 2
    email = email.strip().lower()
    with app.state.sessions() as db:
        user = db.scalar(select(m.User).where(m.User.email == email))
        if user is None:
            print(f"error: {email} has no account", file=sys.stderr)
            return 2
        if set_password:
            if password is None:
                try:
                    password = getpass.getpass("New password: ")
                    again = getpass.getpass("Repeat password: ")
                except EOFError:
                    print("error: there is no terminal to ask for the password; set "
                          "HOTATO_CLOUD_NEW_PASSWORD", file=sys.stderr)
                    return 2
                if password != again:
                    print("error: passwords differ", file=sys.stderr)
                    return 2
            problem = new_login_refusal(password, email)
            if problem:
                print(f"error: {problem}", file=sys.stderr)
                return 2
        removed = keep_only_the_mailbox(db, user, proved=False)
        if set_password:
            user.pw_hash, user.password_changed_at = hash_password(password), m.utcnow()
        user.failed_logins, user.locked_until = 0, None
        places = db.execute(select(m.Org.name, m.Org.id, m.Membership.role)
                            .join(m.Membership, m.Membership.org_id == m.Org.id)
                            .where(m.Membership.user_id == user.id).order_by(m.Org.name)).all()
        scim = len(db.scalars(select(m.ScimToken.id).where(
            m.ScimToken.created_by == user.id, m.ScimToken.revoked_at.is_(None))).all())
        db.commit()
        audit.record(db, [oid for _n, oid, _r in places], "account.reset_by_operator",
                     actor_kind="system", actor_label="hotato cloud admin reset-user",
                     target={"user_id": user.id})
        ids = [oid for _n, oid, _r in places]
        sso = any(db.scalar(select(t.org_id).where(
            t.org_id.in_(ids), t.enabled.is_(True)).limit(1)) is not None
            for t in (m.SsoConnection, saml.SamlConnection))
    print(f"reset {email}. Removed: " + (", ".join(
        k if v is True else f"{k} ({v})" for k, v in removed.items() if v) or "nothing"))
    for name, _oid, role in places:
        print(f"still in workspace {name!r} as {role}; an owner can remove it on the Settings page")
    if scim:
        print(f"{scim} SCIM token(s) this account made still work: replace them on the "
              "workspace's Security page")
    if set_password:
        print("the account has the new password you gave; give it to the person directly")
    elif emailauth.links_ready(app.state.settings) or sso:
        print("the person signs in with an emailed link or the workspace's single sign-on")
    else:
        print("this server sends no sign-in links and the account has no single sign-on, so nobody "
              "can sign in to it now: run this again with --set-password")
    return 0


@_needs_database
def check_accounts() -> int:
    """List accounts and tokens an operator should look at after an upgrade from a
    version where somebody else's account could join a workspace. Changes none of
    them. 0 = nothing listed, 1 = something is, 2 = could not look."""
    from sqlalchemy import or_, select

    from . import db as m

    app = _app_or_none()
    if app is None:
        return 2
    n = 0
    with app.state.sessions() as db:
        email_of = dict(db.execute(select(m.User.id, m.User.email)).all())
        if not email_of:
            print("error: this database has no accounts, so there was nothing to check. Set "
                  "DATABASE_URL to the one the server uses, or run this in the folder the server "
                  "runs in.", file=sys.stderr)
            return 2
        org_name = dict(db.execute(select(m.Org.id, m.Org.name)).all())
        members: dict = {}
        for org_id, user_id, role in db.execute(
                select(m.Membership.org_id, m.Membership.user_id, m.Membership.role)):
            members.setdefault(org_id, {})[user_id] = role
        named = set(db.scalars(select(m.SsoIdentity.user_id))) | set(
            db.scalars(select(m.ScimUser.user_id)))
        shared = {u for who in members.values() if len(who) > 1 for u in who}
        linked: dict = {}
        for addr, at in db.execute(select(m.EmailLink.email, m.EmailLink.used_at).where(
                m.EmailLink.purpose == "login", m.EmailLink.used_at.is_not(None))):
            linked[addr] = max(at, linked.get(addr, at))
        both, by_link = [], []
        for u in db.scalars(select(m.User).order_by(m.User.email)):
            if u.pw_hash.startswith("!"):
                continue
            if u.id in named:
                if u.mailbox_proved_at is None:   # else the password came after the proof
                    both.append(u)
            elif (u.mailbox_proved_at is None and u.id in shared
                    and linked.get(u.email, u.created_at) > u.created_at):
                by_link.append(u)

        def places(uid):
            return ", ".join(f"{org_name.get(o, o)!r} as {who[uid]}"
                             for o, who in members.items() if uid in who) or "no workspace"

        for title, rows in (
                ("Accounts with a password that also came in by single sign-on or SCIM. The "
                 "password may belong to somebody who opened the account first:", both),
                ("Accounts with a password that were also entered by an emailed link, in a "
                 "workspace with other people:", by_link)):
            if rows:
                n += len(rows)
                print(title)
                for u in rows:
                    print(f"  {u.email}  opened {u.created_at:%Y-%m-%d}, in {places(u.id)}")
        if both or by_link:
            print("  Ask each person whether they set that password. If not, run:\n"
                  "  hotato cloud admin reset-user EMAIL")

        def gone(org_id, maker):
            """Why a token's maker no longer vouches for it, or None."""
            if not maker:
                return "its maker is not recorded"
            if maker not in email_of:
                return "its maker's account is gone"
            role = members.get(org_id, {}).get(maker)
            if role == "owner":
                return None
            return f"{email_of[maker]} " + ("is no longer an owner" if role
                                            else "has left the workspace")

        now = m.utcnow()
        api = [(p, t, why) for t, p in db.execute(
            select(m.ApiToken, m.Project).join(m.Project, m.Project.id == m.ApiToken.project_id)
            .where(m.ApiToken.revoked_at.is_(None),
                   or_(m.ApiToken.expires_at.is_(None), m.ApiToken.expires_at > now))
            .order_by(m.ApiToken.created_at)) if (why := gone(p.org_id, t.created_by))]
        if api:
            n += len(api)
            print("API tokens that still work although nobody answers for them. Revoke them in the "
                  "project's Settings:")
            for p, t, why in api:
                print(f"  {t.hint}... {t.name!r} in project {p.name!r} of "
                      f"{org_name.get(p.org_id, p.org_id)!r}: {why}")
        scim = [(t, why) for t in db.scalars(select(m.ScimToken).where(
            m.ScimToken.revoked_at.is_(None)).order_by(m.ScimToken.created_at))
            if (why := gone(t.org_id, t.created_by))]
        if scim:
            n += len(scim)
            print("SCIM tokens whose maker is no longer an owner. Make a new one on the workspace's "
                  "Security page, give it to the directory, then revoke the old one:")
            for t, why in scim:
                print(f"  {t.hint}... of {org_name.get(t.org_id, t.org_id)!r}: {why}")
    print(f"{n} to look at" if n else "nothing to look at")
    return 1 if n else 0


def drain() -> int:
    """Execute every queued console test run and background job (jobs.py),
    then exit (a worker or job entry)."""
    from . import simrun
    from .app import create_app
    from .config import ConfigError

    try:
        app = create_app(executor=simrun.InlineExecutor())
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    n = simrun.drain(app.state)
    print(f"executed {n} queued test run(s)")
    from . import jobs
    print(f"ran {jobs.run_due(app.state)} queued background job(s)")
    return 0


def monitor_tick() -> int:
    """Run every project monitor that is due now, then exit (a cron or Cloud Run
    job entry). A failed project run is recorded on that project, not raised."""
    from .config import ConfigError
    from .monitoring import backfill_timing, monitor_state, run_due_monitors, tick_summary

    try:
        state = monitor_state()
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(tick_summary(run_due_monitors(state=state)))
    from .jobs import run_due
    run_due(state)  # webhook retries whose time has come
    backfill_timing(state)  # reply times of kept recordings not yet measured
    return 0


def main(argv=None) -> int:
    from .._safe_args import SafeParser
    p = SafeParser(prog="python -m hotato.cloud")
    p.add_argument("command", nargs="?", choices=("serve", "monitor-tick", "worker"),
                   default="serve",
                   help="serve (default) runs the web app; monitor-tick runs every due "
                        "project monitor once, then exits (cron or job entry); worker runs "
                        "the monitor tick, due background jobs and queued test runs once, "
                        "then exits (worker.py; worker --help for its options)")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8080)
    p.add_argument("--drain", action="store_true",
                   help="execute queued console test runs, then exit (worker or job entry)")
    a, rest = p.parse_known_args(argv)
    if a.command == "worker":
        from .worker import main as worker_main
        return worker_main(rest)
    if rest:
        p.error("unrecognized arguments: " + " ".join(rest))
    if a.command == "monitor-tick":
        return monitor_tick()
    if a.drain:
        return drain()
    return serve(a.host, a.port)
