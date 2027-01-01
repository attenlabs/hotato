"""``hotato ui``: the console on this machine, with no Docker and no account.

One command starts the team console (``hotato.cloud``) on a SQLite file in a
workspace directory (default ``~/.hotato/console``):

  * first run creates the workspace: a random secret (``secret``, mode 0600),
    the database (``console.sqlite3``), the recordings root (``artifacts/``),
    and one local owner with an organisation and a first project. The owner has
    no password; the browser is signed in through a sign-in link that carries a
    token minted at each start (printed, and opened in the default browser);
  * the server binds 127.0.0.1 and answers only requests whose Host header names
    this machine (127.0.0.1, localhost, ::1), so a page on another site cannot
    reach it through a rebound DNS name. ``--host`` binds another address and
    prints a warning; the sign-in link is still the only way in;
  * ``--demo`` fills the demo workspace (``cloud/demoseed.py``) and makes the
    local owner its owner too;
  * every ``hotato check`` / ``hotato check`` envelope
    (``hotato-output/autopsy-<id>.json``) and every ``hotato.monitorevent.v1``
    file under the watched folders (``./hotato-output`` plus each ``--watch``)
    becomes a call in the console. ``hotato ui import PATH`` does the same once.

Import goes through the path ``hotato cloud push`` ingests with: the event is
validated by :func:`hotato.cloud.schemas.validate_event` and written by
:func:`hotato.cloud.monitoring.upsert_call`, so a call is keyed by its report id
(``apx-<sha256 prefix of the recording>``) and a re-import updates the row in
place. An autopsy envelope becomes an event by the scheduled monitor's own
mapping (:func:`hotato.monitor._event_incidents`, :func:`hotato.monitor.call_score`);
nothing here scores a call. The recording is attached when a file whose bytes
hash to the report id sits at the envelope's ``source_path`` or beside the
envelope; its two-track timeline is the console's phone-run measurement
(:mod:`hotato.cloud.simcases`), the one the call page draws everywhere else.

The stdlib-only core imports this module for the CLI table; everything that
needs the ``[cloud]`` extra is imported inside the functions that use it.
"""

from __future__ import annotations

import datetime as _dt
import hmac
import json
import os
import secrets
import shutil
import socket
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from . import errors as _errors

DEFAULT_PORT = 8765
DEFAULT_WATCH = "hotato-output"
WATCH_INTERVAL_S = 2.0
LOOPBACK_NAMES = frozenset({"127.0.0.1", "localhost", "::1"})
# The local owner: ".invalid" is a reserved name, so no mail ever reaches it.
LOCAL_EMAIL = "owner@local.invalid"
# Not an argon2 hash: verify_password never matches it, so nobody signs in with
# a password; the sign-in link is the way in.
NO_PASSWORD = "!local-owner-signs-in-by-link"
LOCAL_ORG_NAME = "Local workspace"
DEMO_ORG_ID = "local-demo"
LOGIN_PATH = "/local/login"
EVENT_SCHEMA = "hotato.monitorevent.v1"
LOCAL_STACK = "local"
IMPORT_DIR = "local"   # recordings of imported calls, under the artifact root

def default_dir() -> Path:
    return Path.home() / ".hotato" / "console"


def is_loopback(host: str) -> bool:
    return (host or "").strip("[]").lower() in LOOPBACK_NAMES


# ------------------------------------------------------------------ workspace

@dataclass(frozen=True)
class Workspace:
    """The files of one local console."""

    root: Path

    @property
    def db_path(self) -> Path:
        return self.root / "console.sqlite3"

    @property
    def secret_path(self) -> Path:
        return self.root / "secret"

    @property
    def artifacts(self) -> Path:
        return self.root / "artifacts"

    @property
    def database_url(self) -> str:
        return "sqlite:///" + self.db_path.resolve().as_posix()

    def ensure(self) -> None:
        # owner-only on POSIX (Windows ignores the mode; the user profile is private)
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.artifacts.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.secret_path.is_file() and len(self.secret()) >= 16:
            return
        # absent, or left empty by an interrupted first run: write a new one
        fd = os.open(str(self.secret_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(secrets.token_urlsafe(48) + "\n")

    def secret(self) -> str:
        with _errors.open_regular(self.secret_path, "r", encoding="utf-8") as fh:
            return fh.read().strip()


def local_settings(ws: Workspace):
    """Console settings for one machine: SQLite in the workspace, plain-http
    cookies, no proxy, no signup, no plans, nothing read from the environment."""
    from .cloud.config import Settings

    ws.ensure()
    return Settings(secret=ws.secret(), database_url=ws.database_url, secure_cookies=False,
                    trust_proxy=False, allow_signup=False, max_body_bytes=8 * 1024 * 1024,
                    artifact_dir=str(ws.artifacts.resolve()), private_targets=True)


@dataclass(frozen=True)
class LocalOwner:
    user_id: str
    org_id: str
    project_id: str
    landing: str


def ensure_owner(db, *, demo: bool = False) -> LocalOwner:
    """The local owner, its organisation and its first project, created on the
    first run and found on every later one. ``demo`` also makes the owner an
    owner of the seeded demo organisation and lands on its first project."""
    from sqlalchemy import select

    from .cloud import db as m
    from .cloud.web import create_org_with_project

    user = db.scalar(select(m.User).where(m.User.email == LOCAL_EMAIL))
    if user is None:
        user = m.User(email=LOCAL_EMAIL, pw_hash=NO_PASSWORD)
        db.add(user)
        db.flush()
        _org, proj = create_org_with_project(db, user, LOCAL_ORG_NAME)
    else:
        proj = db.scalar(
            select(m.Project).join(m.Membership, m.Membership.org_id == m.Project.org_id)
            .where(m.Membership.user_id == user.id, m.Membership.role == "owner",
                   m.Project.org_id != DEMO_ORG_ID)
            .order_by(m.Project.created_at, m.Project.id))
        if proj is None:
            _org, proj = create_org_with_project(db, user, LOCAL_ORG_NAME)
    landing = f"/p/{proj.id}/"
    if demo:
        from .cloud import demoseed

        mem =db.scalar(select(m.Membership).where(m.Membership.org_id == DEMO_ORG_ID,
                                                   m.Membership.user_id == user.id))
        if mem is None and db.get(m.Org, DEMO_ORG_ID) is not None:
            db.add(m.Membership(org_id=DEMO_ORG_ID, user_id=user.id, role="owner"))
        first = demoseed.did(DEMO_ORG_ID, "project", demoseed.PROJECTS[0].key)
        if db.get(m.Project, first) is not None:
            landing = f"/p/{first}/"
    db.commit()
    return LocalOwner(user.id, proj.org_id, proj.id, landing)


def seed_demo(sessions, artifact_dir: str) -> dict:
    """Fill the demo workspace through the hosted demo's seeder, once. A later
    start opens it as it was left: the seeder deletes what the reader did there,
    and it refuses an organisation in which the local owner is a member."""
    from sqlalchemy import select

    from .cloud import db as m
    from .cloud import demoseed

    with sessions() as db:
        if db.scalar(select(m.Membership.id).join(m.User, m.User.id == m.Membership.user_id)
                     .where(m.Membership.org_id == DEMO_ORG_ID, m.User.email == LOCAL_EMAIL)):
            return {}
        return demoseed.seed_demo(db, DEMO_ORG_ID, artifact_dir)


# ------------------------------------------------------------------------ app

def create_local_app(root: Path, *, demo: bool = False, allow_any_host: bool = False,
                     token: Optional[str] = None, executor=None):
    """The console for one machine. Returns ``(app, owner)``; the sign-in token
    is ``app.state.local_token``."""
    from fastapi import Request
    from fastapi.responses import PlainTextResponse
    from starlette.routing import Route

    from .cloud import db as m
    from .cloud import deps
    from .cloud.app import create_app

    ws = Workspace(Path(root))
    settings = local_settings(ws)
    app = create_app(settings, executor=executor)
    st = app.state
    if demo:
        seed_demo(st.sessions, settings.artifact_dir)
    with st.sessions() as db:
        owner = ensure_owner(db, demo=demo)
    st.local_token = token or secrets.token_urlsafe(32)
    st.local_owner = owner
    st.local_workspace = ws
    # empty states name this mode's next step: `hotato check --demo` in the
    # folder whose hotato-output/ is watched, or a restart with --demo
    st.templates.globals["local_ui"] = {"folder": str(Path(DEFAULT_WATCH).resolve().parent)}

    def local_login(request):
        token = request.query_params.get("token", "")
        nxt = request.query_params.get("next", "")
        if not hmac.compare_digest(token.encode(), st.local_token.encode()):
            return deps.render(request, "error.html", 401, status=401, message=(
                "This sign-in link is not the one this console printed. Use the link "
                "`hotato ui` printed when it started, or run `hotato ui` again."))
        with st.sessions() as db:
            user = db.get(m.User, owner.user_id)
            resp = deps.redirect(deps.safe_next(nxt) if nxt else owner.landing)
            deps.start_session(request, db, user, resp, method="local")   # the printed link
        return resp

    def login_page(request):
        with st.sessions() as db:
            if deps.session_user(request, db):
                return deps.redirect(deps.safe_next(request.query_params.get("next", "/")))
        return deps.render(request, "error.html", 401, status=401, message=(
            "This console signs you in from the link `hotato ui` prints when it starts. "
            "Open that link, or run `hotato ui` again for a new one."))

    # Plain routes ahead of every other: the sign-in link, and a /login page in
    # place of the hosted form (the local owner has no password to type).
    app.router.routes[0:0] = [Route(LOGIN_PATH, local_login, methods=["GET"]),
                              Route("/login", login_page, methods=["GET"])]

    @app.middleware("http")
    async def local_hosts_only(request: Request, call_next):
        if not allow_any_host and not is_loopback(_host_name(request.headers.get("host", ""))):
            return PlainTextResponse(
                "hotato ui answers on this machine only (127.0.0.1, localhost). "
                "Start it with --host to serve another address.", status_code=403)
        return await call_next(request)

    return app, owner


def _host_name(header: str) -> str:
    header = header.strip()
    if header.startswith("["):
        return header[1:header.find("]")] if "]" in header else header
    return header.rsplit(":", 1)[0] if header.count(":") == 1 else header


# --------------------------------------------------------------------- import

@dataclass
class ImportResult:
    created: List[str] = field(default_factory=list)
    updated: List[str] = field(default_factory=list)
    failed: List[Tuple[str, str]] = field(default_factory=list)
    calls: Dict[str, str] = field(default_factory=dict)   # call_id -> console row id

    @property
    def reports(self) -> int:
        return len(self.created) + len(self.updated)


def report_files(path: Path) -> List[Path]:
    """The JSON files under ``path`` (itself, when it is a file), sorted."""
    if path.is_file():
        return [path]
    if not path.is_dir():
        return []
    return sorted(p for p in path.rglob("*.json") if p.is_file())


def _read_json(path: Path):
    with _errors.open_regular(path, "r", encoding="utf-8") as fh:
        return json.loads(fh.read())


def _is_autopsy(doc) -> bool:
    return (isinstance(doc, dict) and doc.get("tool") == "hotato"
            and doc.get("kind") == "autopsy" and isinstance(doc.get("incidents"), list))


def _is_event(doc) -> bool:
    return isinstance(doc, dict) and doc.get("schema") == EVENT_SCHEMA


def _iso(epoch: float) -> str:
    return _dt.datetime.fromtimestamp(epoch, _dt.timezone.utc).isoformat()


def event_from_autopsy(env: dict, json_path: Optional[Path], *,
                       scored_at: Optional[str] = None) -> dict:
    """The ``hotato.monitorevent.v1`` document of one autopsy envelope, mapped by
    the scheduled monitor's own functions. The scoring time is the envelope's
    file time (the envelope carries no wall clock)."""
    from . import monitor as _mon

    incidents, _extra = _mon._event_incidents(env)
    report = json_path.with_suffix(".html") if json_path else None
    return {
        "schema": EVENT_SCHEMA, "call_id": str(env.get("id") or ""), "stack": LOCAL_STACK,
        "agent_id": None, "started_at": None,
        "duration_s": float(env["duration_sec"]),
        "score": None if env.get("mode") == "mono" else _mon.call_score(incidents),
        "incidents": incidents, "alerts_fired": [],
        "report_path": str(report.resolve()) if report and report.is_file() else None,
        "scored_at": scored_at or _iso(json_path.stat().st_mtime),
    }


def _recording(env: dict, json_path: Path) -> Optional[Path]:
    """The recording a report was made from: a regular file at the envelope's
    ``source_path`` or beside the envelope whose bytes hash to the report id."""
    from . import autopsy as _autopsy

    name = os.path.basename(str(env.get("source") or ""))
    candidates = []
    locator = _autopsy.local_source(env, str(json_path))
    if locator:
        candidates.append(Path(locator))
    if name:
        candidates += [json_path.parent / name, json_path.parent.parent / name]
    for c in candidates:
        try:
            cc = ((env.get("channel_mapping") or {}).get("caller_channel")) or 0
            if c.is_file() and _autopsy.autopsy_id(
                    str(c), int(cc), env.get("min_gap_sec", 2.0)) == env.get("id"):
                return c
        except (OSError, ValueError):
            continue
    return None


def _timeline(wav: Path) -> Optional[dict]:
    """The console's two-track timeline of a two-channel WAV (the phone-run
    measurement the call page draws), or None when the file does not give one."""
    from .cloud import simcases

    job = simcases.CaseJob(kind="persona", ref="", scenario={}, seed=0,
                           target={"kind": "phone"}, secret=None,
                           max_duration_s=simcases.DEFAULT_DURATION_S,
                           artifact_dir=str(wav.parent), category="")
    try:
        return simcases.EngineCaseRunner(phone_call=lambda _j, _o: str(wav))(job).timeline
    except Exception:  # noqa: BLE001 - a recording without a timeline still imports
        return None


def _attach_audio(row, env: dict, json_path: Path, artifact_root: Path) -> None:
    if row.audio_path and isinstance(row.timeline, dict) and row.timeline:
        return  # same report id = same recording bytes: nothing to redo
    src = _recording(env, json_path)
    if src is not None:
        _attach_file(row, src, str(env["id"]), env.get("mode") == "mono", artifact_root)


def _attach_file(row, src: Path, key: str, mono: bool, artifact_root: Path) -> None:
    """Copy a recording under the artifact root and give the call its audio path and
    two-track timeline."""
    dest_dir = artifact_root / IMPORT_DIR
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / f"{key}{src.suffix.lower()}"
    if not dest.is_file() or dest.stat().st_size != src.stat().st_size:
        shutil.copyfile(str(src), str(dest))
    row.audio_path = os.path.relpath(str(dest.resolve()), str(artifact_root.resolve()))
    if dest.suffix == ".wav" and not mono:
        old = row.timeline if isinstance(row.timeline, dict) else {}
        tl = _timeline(dest)
        if old.get("timing") is not None:  # the event's measured timing block
            tl = dict(tl or {}, timing=old["timing"])
        row.timeline = tl


def _event_envelope(event: dict) -> Tuple[Optional[dict], Optional[Path]]:
    """The autopsy envelope a ``hotato monitor`` event was scored from (the
    ``.json`` beside its ``report_path``), so a monitored call, on any stack,
    gets the same recording and timeline as a ``hotato check`` report."""
    rp = event.get("report_path")
    if not isinstance(rp, str) or not rp.endswith(".html"):
        return None, None
    path = Path(rp).with_suffix(".json")
    try:
        doc = _read_json(path)
    except Exception:  # noqa: BLE001 - no envelope: the call imports without audio
        return None, None
    return (doc, path) if _is_autopsy(doc) else (None, None)


def import_reports(sessions, project_id: str, paths: Iterable[Path], artifact_root: Path,
                   *, out: Optional[Callable[[str], None]] = None) -> ImportResult:
    """Import every autopsy envelope and monitor event under ``paths`` into the
    project. Other JSON files are passed over without a word; a report that
    does not validate is named in ``failed``."""
    from sqlalchemy import select

    from .cloud import db as m
    from .cloud import monitoring, schemas

    res = ImportResult()
    say = out or (lambda _s: None)
    with sessions() as db:
        project = db.get(m.Project, project_id)
        for path in paths:
            for f in report_files(Path(path)):
                try:
                    doc = _read_json(f)
                except Exception as exc:  # noqa: BLE001 - unreadable, not UTF-8, too deep
                    if Path(path).is_file():
                        res.failed.append((str(f), f"not readable JSON: {exc}"))
                    continue
                if not (_is_autopsy(doc) or _is_event(doc)):
                    continue
                try:
                    raw = event_from_autopsy(doc, f) if _is_autopsy(doc) else doc
                    ev = schemas.validate_event(raw)
                except Exception as exc:  # noqa: BLE001 - any malformed report is one rejection
                    res.failed.append((str(f), f"{type(exc).__name__}: {exc}"))
                    continue
                created = monitoring.upsert_call(db, project, ev, count_usage=False)
                row = db.scalar(select(m.Call).where(m.Call.project_id == project.id,
                                                     m.Call.call_id == ev["call_id"]))
                db.commit()  # the call is stored; the write lock is free during the audio work
                env_doc, env_path = ((doc, f) if _is_autopsy(doc)
                                     else _event_envelope(doc))
                if env_doc is not None:
                    try:
                        _attach_audio(row, env_doc, env_path, artifact_root)
                        db.commit()
                    except Exception as exc:  # noqa: BLE001 - the call stays, without a recording
                        db.rollback()
                        say(f"{ev['call_id']}: recording not attached: {exc}")
                (res.created if created else res.updated).append(ev["call_id"])
                res.calls[ev["call_id"]] = row.id
                say(f"{'imported' if created else 'updated'} {ev['call_id']} from {f}")
    return res


# ---------------------------------------------------------- the results store

#: Verdict names of the store that are incidents of the call (a failed check).
_SEVERITY = {True: "warning", False: "critical"}


def _store_event(db, call: dict) -> Tuple[dict, Optional[dict]]:
    """The monitor event of one store call, and the autopsy envelope it came from
    (None when the call has no check result: its verdicts become the incidents)."""
    from . import monitor as _mon

    results = db.results(call_id=call["id"])
    env = next((r["payload"] for r in results
                if isinstance(r.get("payload"), dict) and _is_autopsy(r["payload"])), None)
    ref = call.get("external_id") or str(call["id"])
    when = call.get("started_at") or call.get("created_at")
    if env is not None:
        ev = event_from_autopsy(env, None, scored_at=when)
        ev["call_id"] = str(env.get("id") or ref)
        ev["stack"] = call.get("platform") or LOCAL_STACK
        ev["agent_id"] = call.get("agent")
        ev["started_at"] = call.get("started_at")
        return ev, env
    incidents = []
    for r in results:
        for v in db.verdicts(r["id"]):
            if not v["passed"]:
                incidents.append({"type": str(v["check_name"]), "severity": "critical",
                                  "at_s": float(v["at_s"] or 0.0),
                                  "detail": str(v.get("detail") or "")})
    scored = bool(results)
    return {"schema": EVENT_SCHEMA, "call_id": f"{call['platform']}:{ref}",
            "stack": call.get("platform") or LOCAL_STACK, "agent_id": call.get("agent"),
            "started_at": call.get("started_at"), "duration_s": call.get("duration_s"),
            "score": _mon.call_score(incidents) if scored else None,
            "incidents": incidents, "alerts_fired": [], "report_path": None,
            "scored_at": when}, None


def sync_store(sessions, project_id: str, artifact_root: Path, *,
               store_path: Optional[str] = None,
               out: Optional[Callable[[str], None]] = None) -> ImportResult:
    """Copy the calls of the local results store (hotato.store) into the console:
    one console call per store call, updated in place on every sync."""
    from sqlalchemy import select

    from . import store as _store
    from .cloud import db as m
    from .cloud import monitoring, schemas

    res = ImportResult()
    say = out or (lambda _s: None)
    path = store_path or _store.default_path()
    if not os.path.isfile(path):
        return res
    with _store.open_store(path) as sdb, sessions() as db:
        project = db.get(m.Project, project_id)
        for call in sdb.calls(limit=100000):
            try:
                raw, env = _store_event(sdb, call)
                ev = schemas.validate_event(raw)
            except Exception as exc:  # noqa: BLE001 - one bad row is one rejection
                res.failed.append((f"store call {call['id']}", f"{type(exc).__name__}: {exc}"))
                continue
            created = monitoring.upsert_call(db, project, ev, count_usage=False)
            row = db.scalar(select(m.Call).where(m.Call.project_id == project.id,
                                                 m.Call.call_id == ev["call_id"]))
            db.commit()
            src = Path(call["audio_path"]).expanduser() if call.get("audio_path") else None
            if src is not None and src.is_file() and not (
                    row.audio_path and isinstance(row.timeline, dict) and row.timeline):
                try:
                    _attach_file(row, src, ev["call_id"].replace(":", "-").replace("/", "-"),
                                 bool(env and env.get("mode") == "mono"), artifact_root)
                    db.commit()
                except Exception as exc:  # noqa: BLE001 - the call stays, without a recording
                    db.rollback()
                    say(f"{ev['call_id']}: recording not attached: {exc}")
            (res.created if created else res.updated).append(ev["call_id"])
            res.calls[ev["call_id"]] = row.id
    return res


def sync_store_once(root: Path, *, out=print, summary: Optional[dict] = None) -> int:
    from . import store as _store
    from .cloud import db as m

    path = _store.default_path()
    if not os.path.isfile(path):
        out(f"error: no results store at {path}; hotato check, simulate and the monitor create it")
        return 2
    app_settings = local_settings(Workspace(Path(root)))
    engine = m.make_engine(app_settings.database_url)
    m.ensure_schema(engine)
    sessions = m.make_session_factory(engine)
    with sessions() as db:
        owner = ensure_owner(db)
    res = sync_store(sessions, owner.project_id, Path(app_settings.artifact_dir), out=out)
    engine.dispose()
    for f, why in res.failed:
        out(f"rejected {f}: {why}")
    if summary is not None:
        summary.update(created=len(res.created), updated=len(res.updated),
                       rejected=len(res.failed), source=path)
    out(f"{len(res.created)} new call(s), {len(res.updated)} updated, "
        f"{len(res.failed)} rejected from {path}; open them with: hotato ui")
    return 1 if res.failed else 0



class Watcher:
    """Polls folders for new or changed report files and imports them. Polling
    (no inotify, no fork) behaves the same on Linux, macOS and Windows."""

    def __init__(self, paths: Sequence[Path], importer: Callable[[List[Path]], object],
                 interval: float = WATCH_INTERVAL_S):
        self.paths = [Path(p) for p in paths]
        self.importer = importer
        self.interval = interval
        self.seen: Dict[Path, tuple] = {}
        self.stop = threading.Event()

    @staticmethod
    def _key(f: Path) -> Optional[tuple]:
        try:
            s = f.stat()
        except OSError:
            return None
        # the HTML report beside an envelope counts too: written after the JSON,
        # it still reaches the call's report link
        try:
            html = f.with_suffix(".html").stat().st_mtime_ns
        except OSError:
            html = None
        return (s.st_mtime_ns, s.st_size, html)

    def changed(self) -> Dict[Path, tuple]:
        out = {}
        for root in self.paths:
            try:
                files = report_files(root)
            except OSError:
                continue  # the folder went away mid-walk: next tick
            for f in files:
                key = self._key(f)
                if key is not None and self.seen.get(f) != key:
                    out[f] = key
        return out

    def tick(self):
        found = self.changed()
        if not found:
            return None
        res = self.importer(list(found))   # raises: nothing is marked, all retried
        self.seen.update(found)
        return res

    def run(self) -> None:
        while not self.stop.is_set():
            try:
                self.tick()
            except Exception as exc:  # noqa: BLE001 - the watcher outlives one bad tick
                print(f"hotato ui: import failed: {exc}", file=sys.stderr)
            self.stop.wait(self.interval)


# ---------------------------------------------------------------------- serve

def _port_free(host: str, port: int) -> bool:
    fam = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(fam, socket.SOCK_STREAM) as s:
        if os.name != "nt":  # as uvicorn binds; on Windows the flag would allow a steal
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((host, port))
        except OSError:
            return False
    return True


def _open_when_up(url: str, host: str, port: int, enabled: bool) -> None:
    import webbrowser

    from ._browser import browser_disabled

    if "pytest" in sys.modules:  # a test run never opens a browser window
        return

    def _maybe_open_browser(target: str, *, enabled: bool) -> bool:
        """Open the link once, only for a person at a terminal (never CI, a script
        or a coding agent)."""
        if not enabled or browser_disabled():
            return False
        if not (hasattr(sys.stdout, "isatty") and sys.stdout.isatty()):
            return False
        try:
            webbrowser.get()
        except Exception:  # noqa: BLE001 - no browser registered
            return False
        threading.Thread(target=lambda: webbrowser.open(target, new=2), daemon=True).start()
        return True

    def _wait_then_open() -> None:
        for _ in range(100):
            try:
                with socket.create_connection((host, port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.1)
        if _maybe_open_browser(url, enabled=enabled):
            print("  browser:  opened in your default browser", file=sys.stderr)

    threading.Thread(target=_wait_then_open, name="hotato-ui-open", daemon=True).start()


def serve(root: Path, *, host: Optional[str] = None, port: int = DEFAULT_PORT,
          open_browser: bool = True, demo: bool = False,
          watch: Sequence[str] = (), store: bool = True) -> int:
    import uvicorn

    bind = host or "127.0.0.1"
    wide = not is_loopback(bind)
    if wide:
        print(f"warning: hotato ui is serving on {bind}, so other machines that reach this "
              "address can load the console. The sign-in link below is the only way in; "
              "keep it to yourself.", file=sys.stderr)
    if not _port_free(bind, port):
        print(f"error: port {port} on {bind} is in use (pick another with --port)",
              file=sys.stderr)
        return 2
    first_run = not Workspace(Path(root)).db_path.exists()
    try:
        if demo:
            print("hotato ui: preparing the demo workspace...", file=sys.stderr)
        app, owner = create_local_app(root, demo=demo, allow_any_host=wide)
    except OSError as exc:
        print(f"error: cannot use {root}: {exc}", file=sys.stderr)
        return 2
    st = app.state
    shown = "127.0.0.1" if bind in ("0.0.0.0", "::", "") else bind
    base = f"http://{'[' + shown + ']' if ':' in shown else shown}:{port}"
    url = f"{base}{LOGIN_PATH}?token={st.local_token}"
    folders = [Path(DEFAULT_WATCH).resolve()] + [Path(p).expanduser().resolve() for p in watch]
    artifact_root = Path(st.settings.artifact_dir)

    def _import(files: List[Path]):
        res = import_reports(st.sessions, owner.project_id, files, artifact_root)
        for cid in res.created:
            print(f"  imported: {cid}  {base}/p/{owner.project_id}/calls/{res.calls[cid]}",
                  file=sys.stderr)
        for f, why in res.failed:
            print(f"  skipped:  {f}: {why}", file=sys.stderr)
        return res

    watcher = Watcher(folders, _import)
    if store:
        from . import store as _store

        store_path = _store.default_path()
        last = {"sig": None}

        def _sync_store() -> None:
            """Copy the results store into the console whenever its file changed."""
            try:
                st_ = os.stat(store_path)
            except OSError:
                return
            sig = (st_.st_mtime_ns, st_.st_size)
            if sig == last["sig"]:
                return
            res = sync_store(st.sessions, owner.project_id, artifact_root, store_path=store_path)
            last["sig"] = sig
            for cid in res.created:
                print(f"  from the results store: {cid}", file=sys.stderr)

        _tick = watcher.tick

        def tick_with_store():
            _sync_store()
            return _tick()

        watcher.tick = tick_with_store
    print(f"\n  hotato ui  ·  {st.local_workspace.root.resolve()}", file=sys.stderr)
    print(f"  sign in:  {url}", file=sys.stderr)
    print("  watching: " + ", ".join(str(f) for f in folders)
          + ("  +  " + _store.default_path() if store else ""), file=sys.stderr)
    if first_run and not demo:
        print("  first run: the workspace is empty. Run `hotato check --demo` in "
              f"{folders[0].parent} for one scored call, or restart with "
              "`hotato ui --demo` for the demo workspace.", file=sys.stderr)
    print("  stop:     press Ctrl-C\n", file=sys.stderr)
    thread = threading.Thread(target=watcher.run, name="hotato-ui-watch", daemon=True)
    thread.start()
    _open_when_up(url, "127.0.0.1" if shown == "127.0.0.1" else shown, port, open_browser)
    try:
        uvicorn.run(app, host=bind, port=port, proxy_headers=False, access_log=False,
                    log_level="warning")
    finally:
        watcher.stop.set()
        thread.join(timeout=5)
    return 0


def import_once(root: Path, path: str, *, out=print, summary: Optional[dict] = None) -> int:
    p = Path(path).expanduser()
    if not p.exists():
        out(f"error: {path} does not exist")
        return 2
    from .cloud import db as m

    app_settings = local_settings(Workspace(Path(root)))
    engine = m.make_engine(app_settings.database_url)
    m.ensure_schema(engine)
    sessions = m.make_session_factory(engine)
    with sessions() as db:
        owner = ensure_owner(db)
    res = import_reports(sessions, owner.project_id, [p], Path(app_settings.artifact_dir),
                         out=out)
    engine.dispose()
    for f, why in res.failed:
        out(f"rejected {f}: {why}")
    if not res.reports and not res.failed:
        out(f"error: no hotato check/autopsy report or monitor event under {path}")
        return 2
    if summary is not None:
        summary.update(created=len(res.created), updated=len(res.updated),
                       rejected=len(res.failed), source=str(p))
    out(f"{len(res.created)} new call(s), {len(res.updated)} updated, "
        f"{len(res.failed)} rejected; open them with: hotato ui")
    return 1 if res.failed else 0


# ------------------------------------------------------------------------ CLI

def _root(args) -> Path:
    return Path(os.path.expanduser(args.dir)) if args.dir else default_dir()
