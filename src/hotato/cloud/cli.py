"""Server-side commands (need the extra): serve, drain, monitor-tick, worker
and admin create-user."""

from __future__ import annotations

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
    from .security import MIN_PASSWORD_LEN
    from .web import _create_account, create_org_with_project

    try:
        app = create_app()
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    email = email.strip().lower()
    if password is None:
        password = getpass.getpass("Password: ")
        if password != getpass.getpass("Repeat password: "):
            print("error: passwords differ", file=sys.stderr)
            return 2
    if len(password) < MIN_PASSWORD_LEN:
        print(f"error: use a password of at least {MIN_PASSWORD_LEN} characters", file=sys.stderr)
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
    import argparse
    p = argparse.ArgumentParser(prog="python -m hotato.cloud")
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
