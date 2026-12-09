#!/usr/bin/env python3
"""Start the hotato console in a container: settle its settings, prepare the
database, seed the demo workspace and the first sign-in when asked, print where
to open it, then exec the server.

It is the console image's entrypoint (Dockerfile.cloud), so ``docker compose
up``, Render, Railway, Fly and the Helm chart all start the same way.

Settings, each read from the variable, else from the file ``<NAME>_FILE`` names,
else (for the two secrets) generated once and stored 0600 under
``HOTATO_STATE_DIR``:

- ``HOTATO_CLOUD_SECRET``: encrypts stored provider keys, keys CSRF tokens.
- ``DATABASE_URL``: else built from ``POSTGRES_HOST`` / ``POSTGRES_PORT`` (5432) /
  ``POSTGRES_USER`` (hotato) / ``POSTGRES_PASSWORD`` / ``POSTGRES_DB`` (hotato),
  else a SQLite file under ``HOTATO_STATE_DIR``, else the console default.
- ``HOTATO_ADMIN_PASSWORD``: the first sign-in's password (used only when that
  account is created).

Behaviour switches:

- ``HOTATO_STATE_DIR``: a persistent directory for generated secrets and, unless
  ``HOTATO_CLOUD_ARTIFACT_DIR`` is set, call recordings (``<dir>/artifacts``).
- ``HOTATO_SEED_DEMO``: ``true`` seeds (or refreshes) the demo organisation on
  every start through ``hotato.cloud.demoseed``; ``HOTATO_CLOUD_DEMO_ORG``
  names it (default ``demo``), and ``/demo`` opens it read-only.
- ``HOTATO_ADMIN_EMAIL``: create this owner account once, with its own
  organisation and a viewer seat in the demo organisation. Seeding turns it on
  with ``admin@hotato.local``, because the demo account closes the console's
  open first sign-up. When the demo is seeded, the account's own project gets
  copies of the demo's failing calls as removable sample data (copied once),
  so the owner can pin one into the test set and run it.
- ``HOTATO_DB_WAIT``: seconds to wait for the database (default 60).
- ``HOTATO_CLOUD_PUBLIC_URL``: alert links point under it; when unset it is
  taken from ``RENDER_EXTERNAL_URL``, ``RAILWAY_PUBLIC_DOMAIN`` or ``FLY_APP_NAME``.
- ``PORT``: the listen port (default 8080).

Usage::

    cloud-start.py                # prepare, print the URL and sign-in, serve
    cloud-start.py exec CMD ...   # settle the same settings, then exec CMD
"""
from __future__ import annotations

import os
import secrets
import sys
import time
from typing import Callable, Dict, List, Mapping, Optional, Tuple
from urllib.parse import quote

DEFAULT_ADMIN_EMAIL = "admin@hotato.local"
DEFAULT_DEMO_ORG = "demo"
ADMIN_ORG_NAME = "Workspace"
_TRUE = ("1", "true", "yes", "on")


def flag(env: Mapping[str, str], name: str, default: bool = False) -> bool:
    raw = env.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in _TRUE


def _read_file(path: str) -> str:
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read().strip()


def read_value(env: Mapping[str, str], name: str) -> Tuple[str, str]:
    """``(value, source)`` from the variable or the file ``<name>_FILE`` names;
    ``("", "")`` when neither holds a value."""
    val = (env.get(name) or "").strip()
    if val:
        return val, "env"
    path = (env.get(name + "_FILE") or "").strip()
    if path and os.path.isfile(path):
        val = _read_file(path)
        if val:
            return val, "file"
    return "", ""


def stored_value(state_dir: str, name: str, generate: Optional[Callable[[], str]] = None
                 ) -> Tuple[str, str]:
    """The value stored at ``<state_dir>/<name>``; with ``generate``, create it
    (0600) when absent. ``(value, "stored"|"generated"|"")``."""
    if not state_dir:
        return "", ""
    path = os.path.join(state_dir, name.lower())
    if os.path.isfile(path):
        val = _read_file(path)
        if val:
            return val, "stored"
    if generate is None:
        return "", ""
    os.makedirs(state_dir, exist_ok=True)
    val = generate()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(val + "\n")
    return val, "generated"


def secret_or_stored(env: Mapping[str, str], name: str,
                     generate: Optional[Callable[[], str]] = None) -> Tuple[str, str]:
    val, src = read_value(env, name)
    if val:
        return val, src
    return stored_value((env.get("HOTATO_STATE_DIR") or "").strip(), name, generate)


def database_url(env: Mapping[str, str]) -> str:
    """DATABASE_URL, else one built from the POSTGRES_* parts, else a SQLite
    file in the state directory, else "" (the console's own default)."""
    url, _ = read_value(env, "DATABASE_URL")
    if url:
        return url
    host = (env.get("POSTGRES_HOST") or "").strip()
    if host:
        pw, _ = read_value(env, "POSTGRES_PASSWORD")
        user = (env.get("POSTGRES_USER") or "hotato").strip()
        name = (env.get("POSTGRES_DB") or "hotato").strip()
        port = (env.get("POSTGRES_PORT") or "5432").strip()
        auth = quote(user, safe="") + (":" + quote(pw, safe="") if pw else "")
        return "postgresql://%s@%s:%s/%s" % (auth, host, port, quote(name, safe=""))
    state = (env.get("HOTATO_STATE_DIR") or "").strip()
    if state:
        return "sqlite:///" + os.path.join(state, "hotato-cloud.sqlite3")
    return ""


def host_url(env: Mapping[str, str]) -> str:
    """The public URL a host names (HOTATO_CLOUD_PUBLIC_URL, else Render's,
    Railway's or Fly's own variables), else ""."""
    for name in ("HOTATO_CLOUD_PUBLIC_URL", "RENDER_EXTERNAL_URL"):
        val = (env.get(name) or "").strip()
        if val:
            return val.rstrip("/")
    domain = (env.get("RAILWAY_PUBLIC_DOMAIN") or "").strip()
    if domain:
        return "https://" + domain
    app = (env.get("FLY_APP_NAME") or "").strip()
    if app:
        return "https://%s.fly.dev" % app
    return ""


def public_url(env: Mapping[str, str]) -> str:
    """Where a person opens the console: the host's public URL, else localhost."""
    url = host_url(env)
    if url:
        return url
    port = (env.get("HOTATO_PORT") or env.get("PORT") or "8080").strip()
    return "http://localhost:%s" % port


def _token() -> str:
    return secrets.token_urlsafe(32)


def resolve(env: Mapping[str, str]) -> Dict[str, str]:
    """The environment the console runs with: ``env`` plus the settled secret,
    database URL, artifact directory and demo organisation."""
    out = dict(env)
    secret, _ = secret_or_stored(env, "HOTATO_CLOUD_SECRET", _token)
    if secret:
        out["HOTATO_CLOUD_SECRET"] = secret
    url = database_url(env)
    if url:
        out["DATABASE_URL"] = url
    state = (env.get("HOTATO_STATE_DIR") or "").strip()
    if state and not (env.get("HOTATO_CLOUD_ARTIFACT_DIR") or "").strip():
        out["HOTATO_CLOUD_ARTIFACT_DIR"] = os.path.join(state, "artifacts")
    if flag(env, "HOTATO_SEED_DEMO") and not (env.get("HOTATO_CLOUD_DEMO_ORG") or "").strip():
        out["HOTATO_CLOUD_DEMO_ORG"] = DEFAULT_DEMO_ORG
    url = host_url(env)
    if url:   # alert links point at it (Settings.public_url)
        out["HOTATO_CLOUD_PUBLIC_URL"] = url
    return out


def admin_email(env: Mapping[str, str]) -> str:
    email = (env.get("HOTATO_ADMIN_EMAIL") or "").strip().lower()
    if email:
        return email
    return DEFAULT_ADMIN_EMAIL if flag(env, "HOTATO_SEED_DEMO") else ""


def serve_command(env: Mapping[str, str]) -> List[str]:
    port = (env.get("PORT") or "8080").strip()
    return ["hotato", "cloud", "serve", "--host", "0.0.0.0", "--port", port]


def banner(url: str, demo: bool, admin: Optional[Dict[str, str]]) -> str:
    lines = ["", "hotato console", "  Open:     %s" % url]
    if demo:
        lines.append("  Demo:     %s/demo  (read-only, no sign-in)" % url)
    if admin:
        lines.append("  Sign in:  %s" % admin["email"])
        lines.append("  Password: %s" % admin["password_note"])
    lines.append("")
    return "\n".join(lines)


def password_note(status: str, password: str, source: str, state_dir: str) -> str:
    """How the banner names the sign-in password, without guessing one."""
    if status == "exists" and source in ("env", "file"):
        return ("the one set when this account was created (HOTATO_ADMIN_PASSWORD "
                "applies to a new account only)")
    if source == "env":
        return "the value of HOTATO_ADMIN_PASSWORD"
    if source == "file":
        return "the contents of HOTATO_ADMIN_PASSWORD_FILE"
    if password:
        where = os.path.join(state_dir, "hotato_admin_password") if source in (
            "stored", "generated") else ""
        return password + ("  (stored in %s)" % where if where else "")
    if status == "exists":
        return "the one set when this account was created"
    return "(none)"


# ------------------------------------------------------------- database steps
# Everything below needs the console extra (hotato[cloud]); imported lazily so
# the settings logic above runs and is tested with the standard library alone.

def wait_for_database(url: str, seconds: float, sleep=time.sleep) -> None:
    from hotato.cloud import db as m
    from hotato.cloud.config import normalize_database_url

    try:
        engine = m.make_engine(normalize_database_url(url))
    except Exception as exc:  # noqa: BLE001 - a malformed URL
        raise RuntimeError("DATABASE_URL is not a usable database URL: %s" % exc) from exc
    deadline = time.monotonic() + max(0.0, seconds)
    try:
        while True:
            try:
                m.ensure_schema(engine)
                return
            except Exception as exc:  # noqa: BLE001 - any driver error means "not yet"
                if time.monotonic() >= deadline:
                    raise RuntimeError("the database at DATABASE_URL did not answer within "
                                       "%ss: %s" % (int(seconds), exc)) from exc
                print("cloud-start: waiting for the database (%s)" % type(exc).__name__,
                      file=sys.stderr)
                engine.dispose()
                sleep(2.0)
    finally:
        engine.dispose()


def wait_seconds(env: Mapping[str, str]) -> float:
    """HOTATO_DB_WAIT as seconds; 60 when unset or not a number."""
    try:
        return max(0.0, float((env.get("HOTATO_DB_WAIT") or "60").strip()))
    except ValueError:
        return 60.0


def ensure_admin(db, email: str, password_for_new: Callable[[], str],
                 demo_org_id: str = "", hasher: Optional[Callable[[str], str]] = None
                 ) -> Tuple[str, str]:
    """Create the owner account ``email`` with its own organisation once, and
    give it a viewer seat in the demo organisation. Returns ``(status, password)``:
    ``("created", pw)`` the first time, ``("exists", "")`` after."""
    from sqlalchemy import select

    from hotato.cloud import db as m

    status, password = "exists", ""
    user = db.scalar(select(m.User).where(m.User.email == email))
    if user is None:
        if hasher is None:
            from hotato.cloud.security import hash_password as hasher
        password = password_for_new()
        user = m.User(email=email, pw_hash=hasher(password))
        db.add(user)
        db.flush()
        org = m.Org(name=ADMIN_ORG_NAME)
        db.add(org)
        db.flush()
        db.add(m.Membership(org_id=org.id, user_id=user.id, role="owner"))
        db.add(m.Project(org_id=org.id, name="Default"))
        status = "created"
    if demo_org_id and db.get(m.Org, demo_org_id) is not None and not db.scalar(
            select(m.Membership).where(m.Membership.org_id == demo_org_id,
                                       m.Membership.user_id == user.id)):
        db.add(m.Membership(org_id=demo_org_id, user_id=user.id, role="viewer"))
    db.commit()
    return status, password


def copy_samples(db, email: str, demo_org_id: str, artifact_dir: str) -> Tuple[int, str]:
    """Copy the demo's failing calls (recordings included) into the first
    project ``email`` owns outside the demo organisation, tagged as sample
    data, so the first owner can pin one into the test set and run it.
    Returns ``(calls added, project name)``."""
    from sqlalchemy import select

    from hotato.cloud import db as m
    from hotato.cloud import samples

    proj = db.scalar(
        select(m.Project).join(m.Membership, m.Membership.org_id == m.Project.org_id)
        .join(m.User, m.User.id == m.Membership.user_id)
        .where(m.User.email == email, m.Membership.role == "owner",
               m.Project.org_id != demo_org_id)
        .order_by(m.Project.created_at, m.Project.id))
    if proj is None:
        return 0, ""
    from hotato.cloud.config import Settings
    return samples.copy_once(db, demo_org_id, proj.id, artifact_dir,
                             settings=Settings.from_env()), proj.name


def prepare(env: Mapping[str, str]) -> Optional[Dict[str, str]]:
    """Wait for the database, seed the demo, create the first sign-in. Returns
    the sign-in for the banner (or None). Seed or account errors are printed and
    the console still starts."""
    from hotato.cloud import db as m
    from hotato.cloud.config import Settings

    settings = Settings.from_env()
    wait_for_database(settings.database_url, wait_seconds(env))
    engine = m.make_engine(settings.database_url)
    sessions = m.make_session_factory(engine)
    demo_id = ""
    try:
        if flag(env, "HOTATO_SEED_DEMO") and settings.demo_org:
            try:
                from hotato.cloud.demoseed import seed_demo
                with sessions() as db:
                    out = seed_demo(db, settings.demo_org, settings.artifact_dir)
                demo_id = out["org_id"]
                print("cloud-start: demo workspace %r ready: %d projects, %d calls, %d test "
                      "runs." % (out["org_name"], out["projects"], out["calls"],
                                 out["test_runs"]))
            except Exception as exc:  # noqa: BLE001
                print("cloud-start: the demo seed did not finish: %s" % exc, file=sys.stderr)
        email = admin_email(env)
        if not email:
            return None
        state = (env.get("HOTATO_STATE_DIR") or "").strip()
        pw, src = secret_or_stored(env, "HOTATO_ADMIN_PASSWORD")
        holder = {"pw": pw, "src": src}

        def new_password() -> str:
            if not holder["pw"]:
                holder["pw"], holder["src"] = stored_value(
                    state, "HOTATO_ADMIN_PASSWORD", _token)
                if not holder["pw"]:   # no state dir: shown once, here
                    holder["pw"], holder["src"] = _token(), "once"
            return holder["pw"]

        try:
            with sessions() as db:
                status, _ = ensure_admin(db, email, new_password, demo_id)
        except Exception as exc:  # noqa: BLE001
            print("cloud-start: could not create the sign-in %s: %s" % (email, exc),
                  file=sys.stderr)
            return None
        if demo_id:
            # once per project (a marker file under the artifact root): a start
            # cut short retries, sample data the owner removed stays removed
            try:
                with sessions() as db:
                    n, name = copy_samples(db, email, demo_id, settings.artifact_dir)
                if n:
                    print("cloud-start: copied %d failing demo calls into %r as sample data "
                          "(remove them from its Calls page)." % (n, name))
            except Exception as exc:  # noqa: BLE001
                print("cloud-start: the sample calls were not copied: %s" % exc,
                      file=sys.stderr)
        if status == "exists" and holder["src"] not in ("env", "file", "stored"):
            holder["pw"] = ""
        return {"email": email,
                "password_note": password_note(status, holder["pw"], holder["src"], state)}
    finally:
        engine.dispose()


def main(argv: Optional[List[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    env = resolve(os.environ)
    os.environ.update(env)
    if argv and argv[0] == "exec":
        cmd = argv[1:]
        if not cmd:
            print("usage: cloud-start.py exec CMD [ARGS...]", file=sys.stderr)
            return 2
        os.execvp(cmd[0], cmd)
    cmd = argv or serve_command(env)
    from hotato.cloud.config import ConfigError

    try:
        admin = prepare(env)
    except ConfigError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2
    except RuntimeError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 1
    print(banner(public_url(env), bool(env.get("HOTATO_CLOUD_DEMO_ORG")), admin), flush=True)
    os.execvp(cmd[0], cmd)
    return 0  # pragma: no cover - execvp does not return


if __name__ == "__main__":
    sys.exit(main())
