"""The local results store: one SQLite file the CLI, the console and the monitor share.

Every command that keeps results across runs writes them here, so ``hotato ui``
and ``hotato monitor`` read the same rows ``check``, ``simulate`` or a judge
wrote. Nothing leaves the machine.

Where it lives: ``$HOTATO_STORE`` (a file path) if set, else
``$HOTATO_HOME/hotato.db`` (``~/.hotato/hotato.db``).

The schema (namespace ``core``, versioned, applied on open)::

    calls      one recording or conversation: platform + external id, audio/transcript paths
    runs       one execution of a command (check, simulate, judge, monitor, load ...)
    results    one command's output for one call in one run (the JSON envelope)
    verdicts   deterministic pass/fail lines of a result (talk-over, dead air ...)
    judgments  model-judged scores (non-deterministic: the model and rubric are recorded)
    alerts     a monitor rule that fired; acknowledged or open

Every table carries a ``meta`` JSON column for package-specific fields. A
package that needs tables of its own registers migrations under its own
namespace with :func:`register_migrations` (tables prefixed ``<namespace>_``)
instead of editing this file.

Usage::

    from hotato import store
    with store.open_store() as db:
        call = db.add_call(platform="vapi", external_id="call_123", audio_path="a.wav")
        run = db.start_run("check")
        res = db.add_result(run, call, {"tool": "hotato", "ok": True}, kind="check", ok=True)
        db.add_verdict(res, "talk_over", passed=False, value=1.4, threshold=0.6, unit="s")
        db.finish_run(run)

Standard library only (sqlite3). Times are UTC ISO-8601 strings.
"""

from __future__ import annotations

import datetime as _dt
import json
import os
import sqlite3
import threading
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence

__all__ = [
    "STORE_ENV", "SCHEMA", "Store", "default_path", "open_store", "register_migrations",
    "schema_version",
]

STORE_ENV = "HOTATO_STORE"

#: The core schema, one SQL script per version (index 0 = version 1). Append
#: only: a released step is never edited; a change is a new step.
SCHEMA: Sequence[str] = (
    # v1
    """
    CREATE TABLE calls (
        id           INTEGER PRIMARY KEY,
        platform     TEXT NOT NULL DEFAULT 'local',
        external_id  TEXT,
        started_at   TEXT,
        duration_s   REAL,
        audio_path   TEXT,
        transcript_path TEXT,
        agent        TEXT,
        tags         TEXT NOT NULL DEFAULT '[]',
        meta         TEXT NOT NULL DEFAULT '{}',
        created_at   TEXT NOT NULL
    );
    CREATE UNIQUE INDEX calls_platform_external ON calls(platform, external_id)
        WHERE external_id IS NOT NULL;
    CREATE INDEX calls_started ON calls(started_at);

    CREATE TABLE runs (
        id           INTEGER PRIMARY KEY,
        kind         TEXT NOT NULL,
        label        TEXT,
        status       TEXT NOT NULL DEFAULT 'running',
        started_at   TEXT NOT NULL,
        finished_at  TEXT,
        hotato_version TEXT,
        meta         TEXT NOT NULL DEFAULT '{}'
    );
    CREATE INDEX runs_kind_started ON runs(kind, started_at);

    CREATE TABLE results (
        id           INTEGER PRIMARY KEY,
        run_id       INTEGER REFERENCES runs(id) ON DELETE CASCADE,
        call_id      INTEGER REFERENCES calls(id) ON DELETE CASCADE,
        kind         TEXT NOT NULL,
        ok           INTEGER,
        payload      TEXT NOT NULL,
        created_at   TEXT NOT NULL
    );
    CREATE INDEX results_call ON results(call_id);
    CREATE INDEX results_run ON results(run_id);

    CREATE TABLE verdicts (
        id           INTEGER PRIMARY KEY,
        result_id    INTEGER NOT NULL REFERENCES results(id) ON DELETE CASCADE,
        check_name   TEXT NOT NULL,
        passed       INTEGER NOT NULL,
        value        REAL,
        threshold    REAL,
        unit         TEXT,
        at_s         REAL,
        detail       TEXT,
        meta         TEXT NOT NULL DEFAULT '{}'
    );
    CREATE INDEX verdicts_result ON verdicts(result_id);
    CREATE INDEX verdicts_check ON verdicts(check_name, passed);

    CREATE TABLE judgments (
        id           INTEGER PRIMARY KEY,
        call_id      INTEGER REFERENCES calls(id) ON DELETE CASCADE,
        run_id       INTEGER REFERENCES runs(id) ON DELETE CASCADE,
        rubric       TEXT NOT NULL,
        criterion    TEXT,
        score        REAL,
        passed       INTEGER,
        model        TEXT NOT NULL,
        reasoning    TEXT,
        created_at   TEXT NOT NULL,
        meta         TEXT NOT NULL DEFAULT '{}'
    );
    CREATE INDEX judgments_call ON judgments(call_id);

    CREATE TABLE alerts (
        id           INTEGER PRIMARY KEY,
        rule         TEXT NOT NULL,
        severity     TEXT NOT NULL DEFAULT 'warning',
        message      TEXT NOT NULL,
        call_id      INTEGER REFERENCES calls(id) ON DELETE SET NULL,
        run_id       INTEGER REFERENCES runs(id) ON DELETE SET NULL,
        fired_at     TEXT NOT NULL,
        acked_at     TEXT,
        meta         TEXT NOT NULL DEFAULT '{}'
    );
    CREATE INDEX alerts_open ON alerts(acked_at, fired_at);
    """,
)

_EXTRA: Dict[str, Sequence[str]] = {}
_LOCK = threading.Lock()


def register_migrations(namespace: str, steps: Sequence[str]) -> None:
    """Register a package's own schema steps (append-only SQL scripts).

    Applied, in order, the next time a store opens; the version reached is
    kept per namespace. Tables should be prefixed ``<namespace>_``. ``core``
    is reserved."""
    if not namespace or namespace == "core" or not namespace.replace("_", "").isalnum():
        raise ValueError(f"store: bad migration namespace {namespace!r}")
    with _LOCK:
        known = _EXTRA.get(namespace)
        if known is not None and tuple(known[:len(steps)]) != tuple(steps[:len(known)]):
            raise ValueError(f"store: migrations for {namespace!r} changed a released step")
        if known is None or len(steps) >= len(known):
            _EXTRA[namespace] = tuple(steps)


#: Seconds a writer waits for another writer (several processes share the file).
BUSY_TIMEOUT = 10.0


def _retry_locked(fn, deadline: float = BUSY_TIMEOUT):
    """Run ``fn``, retrying while SQLite says the database is locked or busy."""
    end = time.monotonic() + deadline
    delay = 0.01
    while True:
        try:
            return fn()
        except sqlite3.OperationalError as exc:
            msg = str(exc).lower()
            if ("locked" not in msg and "busy" not in msg) or time.monotonic() >= end:
                raise
            time.sleep(delay)
            delay = min(delay * 2, 0.2)


def _private_file(path: str) -> None:
    """Create the store's folder (0700) and file (0600) before SQLite does: the
    store holds call paths, judge reasoning and alert text. SQLite gives the
    -wal/-shm files the database file's mode."""
    folder = os.path.dirname(os.path.abspath(path)) or "."
    if not os.path.isdir(folder):
        os.makedirs(folder, mode=0o700, exist_ok=True)
        if os.name == "posix":
            os.chmod(folder, 0o700)
    from .connections import home_dir
    if os.name == "posix" and os.path.abspath(folder) == os.path.abspath(home_dir()):
        os.chmod(folder, 0o700)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    os.close(fd)


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def default_path() -> str:
    """``$HOTATO_STORE``, else ``hotato.db`` in the hotato home directory."""
    override = os.environ.get(STORE_ENV)
    if override:
        return os.path.abspath(os.path.expanduser(override))
    from .connections import home_dir
    return os.path.join(home_dir(), "hotato.db")


def _j(value: Any) -> str:
    return json.dumps(value if value is not None else {}, sort_keys=True, default=str)


def _b(value: Optional[bool]) -> Optional[int]:
    return None if value is None else int(bool(value))


def _row(r: sqlite3.Row) -> Dict[str, Any]:
    d = dict(r)
    for k in ("meta", "payload", "tags"):
        if k in d and isinstance(d[k], str):
            try:
                d[k] = json.loads(d[k])
            except ValueError:
                pass
    for k in ("ok", "passed"):
        if k in d and d[k] is not None:
            d[k] = bool(d[k])
    return d


class Store:
    """One open store. Use as a context manager, or call :meth:`close`.

    Every ``add_*``/``start_*`` method commits and returns the new row id.
    Every list method returns plain dicts (JSON columns decoded)."""

    def __init__(self, path: str):
        self.path = path
        if path != ":memory:":
            _private_file(path)
        self.conn = sqlite3.connect(path, timeout=BUSY_TIMEOUT, isolation_level=None,
                                    check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.execute(f"PRAGMA busy_timeout = {int(BUSY_TIMEOUT * 1000)}")
        if path != ":memory:":
            # switching to WAL takes a lock the busy handler does not wait for
            _retry_locked(lambda: self.conn.execute("PRAGMA journal_mode = WAL").fetchone())
            # WAL with synchronous=NORMAL stays corruption-safe (SQLite's recommended
            # pairing); a commit no longer waits for an fsync, so the write lock is held
            # for microseconds and concurrent writers do not starve past BUSY_TIMEOUT.
            self.conn.execute("PRAGMA synchronous = NORMAL")
        _retry_locked(self._migrate)

    # -- lifecycle -------------------------------------------------------------
    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _migrate(self) -> None:
        c = self.conn
        c.execute("CREATE TABLE IF NOT EXISTS schema_versions ("
                  "namespace TEXT PRIMARY KEY, version INTEGER NOT NULL, applied_at TEXT NOT NULL)")
        with _LOCK:
            plans = [("core", tuple(SCHEMA))] + sorted(_EXTRA.items())
        for ns, steps in plans:
            c.execute("BEGIN IMMEDIATE")
            try:
                row = c.execute("SELECT version FROM schema_versions WHERE namespace = ?",
                                (ns,)).fetchone()
                have = row[0] if row else 0
                if have > len(steps):
                    raise RuntimeError(
                        f"store {self.path}: schema {ns} is at version {have}, newer than this "
                        f"hotato knows ({len(steps)}); upgrade hotato")
                for i in range(have, len(steps)):
                    for stmt in _statements(steps[i]):
                        c.execute(stmt)
                if len(steps) > have:
                    c.execute("INSERT INTO schema_versions(namespace, version, applied_at) "
                              "VALUES (?, ?, ?) ON CONFLICT(namespace) DO UPDATE SET "
                              "version = excluded.version, applied_at = excluded.applied_at",
                              (ns, len(steps), _now()))
                c.execute("COMMIT")
            except BaseException:
                c.execute("ROLLBACK")
                raise

    def versions(self) -> Dict[str, int]:
        """The schema version per namespace."""
        return {r[0]: r[1] for r in self.conn.execute(
            "SELECT namespace, version FROM schema_versions ORDER BY namespace")}

    def _insert(self, table: str, values: Dict[str, Any]) -> int:
        cols = ", ".join(values)
        marks = ", ".join("?" for _ in values)
        cur = self.conn.execute(f"INSERT INTO {table} ({cols}) VALUES ({marks})",
                                tuple(values.values()))
        return int(cur.lastrowid)

    # -- calls -----------------------------------------------------------------
    def add_call(self, *, platform: str = "local", external_id: Optional[str] = None,
                 started_at: Optional[str] = None, duration_s: Optional[float] = None,
                 audio_path: Optional[str] = None, transcript_path: Optional[str] = None,
                 agent: Optional[str] = None, tags: Iterable[str] = (),
                 meta: Optional[dict] = None) -> int:
        """Add a call, or update and return the existing one with the same platform +
        external_id. On an update a field given (not None) replaces the stored value,
        a field left out keeps it; ``tags`` and ``meta`` are merged. Atomic across
        processes sharing the store."""
        new = dict(platform=platform, external_id=external_id, started_at=started_at,
                   duration_s=duration_s, audio_path=audio_path,
                   transcript_path=transcript_path, agent=agent,
                   tags=json.dumps(sorted(set(tags))), meta=_j(meta), created_at=_now())
        if external_id is None:
            return self._insert("calls", new)
        return _retry_locked(lambda: self._upsert_call(new, set(tags), meta or {}))

    def _upsert_call(self, new: Dict[str, Any], tags: set, meta: dict) -> int:
        c = self.conn
        c.execute("BEGIN IMMEDIATE")
        try:
            row = c.execute("SELECT id, meta, tags FROM calls WHERE platform = ? AND "
                            "external_id = ?", (new["platform"], new["external_id"])).fetchone()
            if row is None:
                cid = self._insert("calls", new)
            else:
                cid = int(row["id"])
                merged_meta = dict(json.loads(row["meta"]), **meta)
                merged_tags = sorted(set(json.loads(row["tags"])) | tags)
                c.execute(
                    "UPDATE calls SET started_at = COALESCE(?, started_at), "
                    "duration_s = COALESCE(?, duration_s), audio_path = COALESCE(?, audio_path), "
                    "transcript_path = COALESCE(?, transcript_path), agent = COALESCE(?, agent), "
                    "tags = ?, meta = ? WHERE id = ?",
                    (new["started_at"], new["duration_s"], new["audio_path"],
                     new["transcript_path"], new["agent"], json.dumps(merged_tags),
                     _j(merged_meta), cid))
            c.execute("COMMIT")
            return cid
        except BaseException:
            c.execute("ROLLBACK")
            raise

    def get_call(self, call_id: int) -> Optional[Dict[str, Any]]:
        r = self.conn.execute("SELECT * FROM calls WHERE id = ?", (call_id,)).fetchone()
        return _row(r) if r else None

    def calls(self, *, platform: Optional[str] = None, agent: Optional[str] = None,
              tag: Optional[str] = None, limit: int = 100, offset: int = 0) -> List[Dict[str, Any]]:
        """Calls, newest first."""
        where, args = [], []
        if platform:
            where.append("platform = ?"); args.append(platform)
        if agent:
            where.append("agent = ?"); args.append(agent)
        if tag:
            where.append("EXISTS (SELECT 1 FROM json_each(calls.tags) WHERE value = ?)")
            args.append(tag)
        sql = "SELECT * FROM calls" + (" WHERE " + " AND ".join(where) if where else "")
        sql += " ORDER BY COALESCE(started_at, created_at) DESC, id DESC LIMIT ? OFFSET ?"
        return [_row(r) for r in self.conn.execute(sql, (*args, limit, offset))]

    def tag_call(self, call_id: int, *tags: str) -> None:
        """Add tags to a call (atomic)."""
        def _tag():
            c = self.conn
            c.execute("BEGIN IMMEDIATE")
            try:
                row = c.execute("SELECT tags FROM calls WHERE id = ?", (call_id,)).fetchone()
                if row is None:
                    raise KeyError(f"no call {call_id}")
                merged = sorted(set(json.loads(row["tags"])) | set(tags))
                c.execute("UPDATE calls SET tags = ? WHERE id = ?", (json.dumps(merged), call_id))
                c.execute("COMMIT")
            except BaseException:
                c.execute("ROLLBACK")
                raise
        _retry_locked(_tag)

    # -- runs ------------------------------------------------------------------
    def start_run(self, kind: str, *, label: Optional[str] = None,
                  meta: Optional[dict] = None) -> int:
        """Open a run of a command (``kind`` = the command name, e.g. ``check``)."""
        from . import __version__
        return self._insert("runs", dict(kind=kind, label=label, status="running",
                                         started_at=_now(), hotato_version=__version__,
                                         meta=_j(meta)))

    def finish_run(self, run_id: int, status: str = "done", *,
                   meta: Optional[dict] = None) -> None:
        """Close a run (``status``: done, failed, cancelled ...); ``meta`` is merged."""
        row = self.conn.execute("SELECT meta FROM runs WHERE id = ?", (run_id,)).fetchone()
        if row is None:
            raise KeyError(f"no run {run_id}")
        merged = dict(json.loads(row["meta"]), **(meta or {}))
        self.conn.execute("UPDATE runs SET status = ?, finished_at = ?, meta = ? WHERE id = ?",
                          (status, _now(), _j(merged), run_id))

    def runs(self, *, kind: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
        """Runs, newest first."""
        sql, args = "SELECT * FROM runs", []
        if kind:
            sql += " WHERE kind = ?"; args.append(kind)
        sql += " ORDER BY started_at DESC, id DESC LIMIT ?"
        return [_row(r) for r in self.conn.execute(sql, (*args, limit))]

    # -- results and verdicts --------------------------------------------------
    def add_result(self, run_id: Optional[int], call_id: Optional[int], payload: dict, *,
                   kind: str = "check", ok: Optional[bool] = None) -> int:
        """Store one command's output (its ``--format json`` envelope) for a call."""
        return self._insert("results", dict(run_id=run_id, call_id=call_id, kind=kind, ok=_b(ok),
                                            payload=json.dumps(payload, sort_keys=True,
                                                               default=str),
                                            created_at=_now()))

    def results(self, *, call_id: Optional[int] = None, run_id: Optional[int] = None,
                kind: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
        """Results, newest first, filtered by call, run or kind."""
        where, args = [], []
        for col, val in (("call_id", call_id), ("run_id", run_id), ("kind", kind)):
            if val is not None:
                where.append(f"{col} = ?"); args.append(val)
        sql = "SELECT * FROM results" + (" WHERE " + " AND ".join(where) if where else "")
        sql += " ORDER BY id DESC LIMIT ?"
        return [_row(r) for r in self.conn.execute(sql, (*args, limit))]

    def add_verdict(self, result_id: int, check_name: str, *, passed: bool,
                    value: Optional[float] = None, threshold: Optional[float] = None,
                    unit: Optional[str] = None, at_s: Optional[float] = None,
                    detail: Optional[str] = None, meta: Optional[dict] = None) -> int:
        """One deterministic check line of a result (measured value vs threshold)."""
        return self._insert("verdicts", dict(result_id=result_id, check_name=check_name,
                                             passed=int(bool(passed)), value=value,
                                             threshold=threshold, unit=unit, at_s=at_s,
                                             detail=detail, meta=_j(meta)))

    def verdicts(self, result_id: int) -> List[Dict[str, Any]]:
        return [_row(r) for r in self.conn.execute(
            "SELECT * FROM verdicts WHERE result_id = ? ORDER BY id", (result_id,))]

    # -- judgments -------------------------------------------------------------
    def add_judgment(self, *, rubric: str, model: str, call_id: Optional[int] = None,
                     run_id: Optional[int] = None, criterion: Optional[str] = None,
                     score: Optional[float] = None, passed: Optional[bool] = None,
                     reasoning: Optional[str] = None, meta: Optional[dict] = None) -> int:
        """A model-judged score. Kept apart from verdicts: it is not deterministic,
        so the model that produced it is required."""
        if not model:
            raise ValueError("store: a judgment records the model that made it")
        return self._insert("judgments", dict(call_id=call_id, run_id=run_id, rubric=rubric,
                                              criterion=criterion, score=score, passed=_b(passed),
                                              model=model, reasoning=reasoning,
                                              created_at=_now(), meta=_j(meta)))

    def judgments(self, *, call_id: Optional[int] = None, run_id: Optional[int] = None,
                  rubric: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
        where, args = [], []
        for col, val in (("call_id", call_id), ("run_id", run_id), ("rubric", rubric)):
            if val is not None:
                where.append(f"{col} = ?"); args.append(val)
        sql = "SELECT * FROM judgments" + (" WHERE " + " AND ".join(where) if where else "")
        sql += " ORDER BY id DESC LIMIT ?"
        return [_row(r) for r in self.conn.execute(sql, (*args, limit))]

    # -- alerts ----------------------------------------------------------------
    def add_alert(self, rule: str, message: str, *, severity: str = "warning",
                  call_id: Optional[int] = None, run_id: Optional[int] = None,
                  meta: Optional[dict] = None) -> int:
        """Record a monitor rule that fired."""
        return self._insert("alerts", dict(rule=rule, severity=severity, message=message,
                                           call_id=call_id, run_id=run_id, fired_at=_now(),
                                           meta=_j(meta)))

    def ack_alert(self, alert_id: int) -> None:
        self.conn.execute("UPDATE alerts SET acked_at = COALESCE(acked_at, ?) WHERE id = ?",
                          (_now(), alert_id))

    def alerts(self, *, open_only: bool = False, rule: Optional[str] = None,
               limit: int = 100) -> List[Dict[str, Any]]:
        """Alerts, newest first; ``open_only`` = not acknowledged."""
        where, args = [], []
        if open_only:
            where.append("acked_at IS NULL")
        if rule:
            where.append("rule = ?"); args.append(rule)
        sql = "SELECT * FROM alerts" + (" WHERE " + " AND ".join(where) if where else "")
        sql += " ORDER BY fired_at DESC, id DESC LIMIT ?"
        return [_row(r) for r in self.conn.execute(sql, (*args, limit))]

    def last_alert(self, rule: str) -> Optional[Dict[str, Any]]:
        """The newest alert of a rule (for cooldowns)."""
        found = self.alerts(rule=rule, limit=1)
        return found[0] if found else None


def _statements(script: str) -> List[str]:
    """Split a migration script into statements (sqlite3.complete_statement aware)."""
    out, buf = [], ""
    for line in script.splitlines(keepends=True):
        buf += line
        if sqlite3.complete_statement(buf):
            if buf.strip():
                out.append(buf.strip())
            buf = ""
    if buf.strip():
        out.append(buf.strip())
    return out


def open_store(path: Optional[str] = None) -> Store:
    """Open (creating and migrating) the store at ``path`` or :func:`default_path`.
    ``":memory:"`` gives a throwaway store (tests)."""
    return Store(path or default_path())


def schema_version() -> int:
    """The core schema version this hotato writes."""
    return len(SCHEMA)
