"""hotato cloud: the hosted-reliability and identity features together.

- The schema upgrade: a database at the schema before either feature (no
  worker leases, no identity tables or columns) is brought forward by
  ``db.ensure_schema``; every table and column both added exists afterwards,
  rows that predate them keep working, and a second run changes nothing. On
  SQLite always, and on Postgres when HOTATO_TEST_POSTGRES_URL is set (a
  throwaway schema of its own).
- Deleting a project or workspace purges its artifacts through the artifact
  store, so a bucket-backed deployment loses the objects too.
- Rate limiting keys on the API token the app would accept (scoped project
  tokens), runs outside the audit and SSO middleware, and a 429 carries the
  request id and the security headers.
- create_app installs both features' middleware and the OpenAPI hook.

Skips cleanly without the cloud extra; no network."""

from __future__ import annotations

import datetime as dt
import os
import sys
import types
import uuid

import pytest

for _mod in ("fastapi", "sqlalchemy", "jinja2", "argon2", "cryptography", "httpx", "multipart"):
    pytest.importorskip(_mod)

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import (  # noqa: E402
    JSON,
    Boolean,
    DateTime,
    Integer,
    MetaData,
    Table,
    create_engine,
    insert,
    inspect,
    select,
    text,
)

from hotato.cloud import access, storage  # noqa: E402
from hotato.cloud import db as m  # noqa: E402
from hotato.cloud.app import create_app  # noqa: E402
from hotato.cloud.config import Settings  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_cloud_identity import make_token, owner  # noqa: E402

SECRET = "x" * 32
BUCKET = "combined-artifacts"

# What the two features added to the schema.
NEW_TABLES = {
    # hosted reliability
    "cloud_worker_leases", "pending_recording_deletes",
    # identity and access
    "audit_pii", "user_mfa", "mfa_challenges", "org_auth_policies", "project_roles",
    "scim_tokens", "scim_users", "scim_groups", "scim_group_members",
}
NEW_COLUMNS = {
    ("users", "failed_logins"), ("users", "locked_until"), ("users", "password_changed_at"),
    ("orgs", "delete_after"), ("projects", "delete_after"),
    ("sessions", "last_seen_at"), ("sessions", "ip"), ("sessions", "user_agent"),
    ("sessions", "method"), ("sessions", "mfa"), ("sessions", "sso_org_id"),
    ("sessions", "sso_checked_at"), ("sessions", "sso_refresh_enc"),
    ("api_tokens", "scopes"), ("api_tokens", "expires_at"), ("api_tokens", "created_by"),
    ("api_tokens", "last_used_ip"), ("api_tokens", "rotated_to"),
    ("connections", "webhook_secret_enc"), ("sso_connections", "recheck_minutes"),
    ("audit_events", "pii_commit"),
}
LEGACY_ROWS = ("orgs", "users", "projects", "api_tokens", "sessions")


def test_the_lists_above_match_the_models():
    """Every new column is an ADDED_COLUMNS entry (create_all never adds one
    to an existing table), and every new table is a model."""
    added = {(t, c) for t, c, _ in m.ADDED_COLUMNS}
    assert NEW_COLUMNS <= added
    assert NEW_TABLES <= set(m.Base.metadata.tables)
    for t, c in NEW_COLUMNS:
        assert c in m.Base.metadata.tables[t].c


def old_metadata() -> MetaData:
    """The schema before both features: the models minus their new tables and
    new columns."""
    md = MetaData()
    for t in m.Base.metadata.sorted_tables:
        if t.name in NEW_TABLES:
            continue
        cols = [c._copy() for c in t.columns if (t.name, c.name) not in NEW_COLUMNS]
        Table(t.name, md, *cols)
    return md


def _filler(col, ids: dict, n: int):
    for fk in col.foreign_keys:
        return ids.get(fk.column.table.name)
    if isinstance(col.type, DateTime):
        return dt.datetime(2026, 1, 1)
    if isinstance(col.type, Boolean):
        return False
    if isinstance(col.type, Integer):
        return 0
    if isinstance(col.type, JSON):
        return {}
    length = getattr(col.type, "length", None) or 32
    return (f"{col.name}{n}{uuid.uuid4().hex}")[:length]


def seed_legacy_rows(engine, md: MetaData) -> dict:
    """One row in each table identity extends, written as the old app would."""
    ids: dict = {}
    with engine.begin() as conn:
        for i, name in enumerate(LEGACY_ROWS):
            t = md.tables[name]
            vals = {}
            for c in t.columns:
                if c.primary_key or not (c.nullable is False and c.default is None
                                         and c.server_default is None):
                    if c.primary_key and c.default is None:
                        vals[c.name] = _filler(c, ids, i)
                    elif c.foreign_keys:
                        vals[c.name] = _filler(c, ids, i)
                    continue
                vals[c.name] = _filler(c, ids, i)
            conn.execute(insert(t).values(**vals))
            pk = list(t.primary_key.columns)[0]
            ids[name] = conn.execute(select(pk).order_by(pk.desc())).scalars().first()
    return ids


def check_upgrade(engine) -> None:
    md = old_metadata()
    md.create_all(engine)
    insp = inspect(engine)
    assert not NEW_TABLES & set(insp.get_table_names())
    assert "failed_logins" not in {c["name"] for c in insp.get_columns("users")}
    ids = seed_legacy_rows(engine, md)

    added = m.ensure_schema(engine)
    assert set(added) >= {f"{t}.{c}" for t, c in NEW_COLUMNS}

    insp = inspect(engine)
    assert NEW_TABLES <= set(insp.get_table_names())
    for t in m.Base.metadata.sorted_tables:   # the upgraded schema = a fresh one
        assert {c.name for c in t.columns} <= {c["name"] for c in insp.get_columns(t.name)}
    assert m.ensure_schema(engine) == []      # a second run is a no-op

    sessions = m.make_session_factory(engine)
    with sessions() as db:   # rows that predate the columns read their defaults
        tok = db.get(m.ApiToken, ids["api_tokens"])
        assert tok.scopes == "ingest,read" and tok.expires_at is None
        user = db.get(m.User, ids["users"])
        assert user.failed_logins == 0 and user.locked_until is None
        sess = db.get(m.Session, ids["sessions"])
        assert sess.method == "password" and sess.mfa is False and sess.ip == ""
        assert db.get(m.Project, ids["projects"]).delete_after is None
        db.add(m.WorkerLease(name="t", holder="h", expires_at=m.utcnow()))
        db.add(m.OrgAuthPolicy(org_id=ids["orgs"], require_mfa="all"))
        db.commit()


def test_upgrade_from_the_previous_schema_on_sqlite(tmp_path):
    engine = m.make_engine(f"sqlite:///{tmp_path / 'old.sqlite3'}")
    check_upgrade(engine)
    engine.dispose()
    # and the app starts on the upgraded file
    app = create_app(Settings.from_env(secret=SECRET,
                                       database_url=f"sqlite:///{tmp_path / 'old.sqlite3'}",
                                       artifact_dir=str(tmp_path / "a")))
    assert TestClient(app).get("/healthz").status_code == 200


PG_URL = os.environ.get("HOTATO_TEST_POSTGRES_URL", "")


@pytest.mark.skipif(not PG_URL, reason="set HOTATO_TEST_POSTGRES_URL to run against Postgres")
def test_upgrade_from_the_previous_schema_on_postgres():
    url = PG_URL.replace("postgresql://", "postgresql+psycopg://", 1) \
        if PG_URL.startswith("postgresql://") else PG_URL
    schema = "upg_" + uuid.uuid4().hex[:10]
    admin = create_engine(url)
    with admin.begin() as conn:
        conn.execute(text(f"CREATE SCHEMA {schema}"))
    engine = create_engine(url, connect_args={"options": f"-csearch_path={schema}"})
    try:
        check_upgrade(engine)
    finally:
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f"DROP SCHEMA {schema} CASCADE"))
        admin.dispose()


# ------------------------------------------- deletion purges through the store

@pytest.fixture
def store():
    s = storage.MemoryStore()
    storage.install(BUCKET, s)
    yield s
    storage.install(BUCKET, None)


def _bucket_app(tmp_path):
    return create_app(Settings.from_env(secret=SECRET, database_url="sqlite://",
                                        allow_signup=True, artifact_dir=str(tmp_path / "art"),
                                        artifact_bucket=BUCKET))


def _put(app, rel: str, evict: bool = False) -> str:
    st = app.state.settings
    path = os.path.join(os.path.realpath(st.artifact_dir), rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(b"RIFF" + rel.encode())
    assert storage.publish(st, rel) == 1
    if evict:   # only the bucket holds it now (the local cache let it go)
        os.remove(path)
    return path


def _call(db, pid: str, rel: str) -> None:
    now = m.utcnow()
    db.add(m.Call(project_id=pid, call_id="c-" + uuid.uuid4().hex[:8], stack="retell",
                  ts=now, scored_at=now, incidents=[], alerts_fired=[], audio_path=rel))
    db.commit()


@pytest.mark.parametrize("what", ["project", "org"])
def test_deletion_purges_artifacts_from_the_bucket(tmp_path, store, what):
    app = _bucket_app(tmp_path)
    b = owner(app)
    other = owner(app, "bob@other.test")
    keep = _put(app, f"{other.pid}/run1/case.wav")
    with app.state.sessions() as db:
        _call(db, other.pid, f"{other.pid}/run1/case.wav")
        _call(db, b.pid, f"samples/{b.pid}/call.wav")
    _put(app, f"samples/{b.pid}/call.wav", evict=True)
    local = _put(app, f"{b.pid}/run9/case.wav")
    _put(app, f"{b.pid}/testset/bundle/manifest.json", evict=True)
    assert len(store.objects) == 4

    with app.state.sessions() as db:
        row = db.get(m.Project, b.pid) if what == "project" else db.get(m.Org, b.org)
        row.delete_after = m.utcnow() - dt.timedelta(minutes=1)
        db.commit()
    res = access.purge_deletions(app.state.settings, app.state.sessions)
    assert f"{what}:{b.pid if what == 'project' else b.org}" in res

    assert list(store.objects) == [storage.key(app.state.settings,
                                               f"{other.pid}/run1/case.wav")]
    assert not os.path.exists(local) and not os.path.isdir(os.path.dirname(local))
    assert os.path.isfile(keep)


def test_retention_daily_job_runs_the_identity_purge(tmp_path, store, monkeypatch):
    from hotato.cloud import retention
    monkeypatch.setenv("HOTATO_CLOUD_SECRET", SECRET)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'r.sqlite3'}")
    monkeypatch.setenv("HOTATO_CLOUD_ARTIFACT_DIR", str(tmp_path / "art"))
    monkeypatch.setenv("HOTATO_CLOUD_ARTIFACT_BUCKET", BUCKET)
    monkeypatch.setenv("HOTATO_CLOUD_ALLOW_SIGNUP", "true")
    app = create_app()
    b = owner(app)
    _put(app, f"{b.pid}/run1/case.wav", evict=True)
    with app.state.sessions() as db:
        db.get(m.Project, b.pid).delete_after = m.utcnow() - dt.timedelta(minutes=1)
        db.commit()
    app.state.engine.dispose()
    assert retention.main([]) == 0
    assert store.objects == {}


# ------------------------------------------------------ rate limit + identity

def _limited_app(tmp_path, **kw):
    return create_app(Settings.from_env(secret=SECRET, database_url="sqlite://",
                                        allow_signup=True, artifact_dir=str(tmp_path / "art"),
                                        **{"rate_limit_per_min": 60, "rate_limit_burst": 3,
                                           **kw}))


def _tighten(app) -> None:
    """After a set-up that needs many requests: 3 a key, none refilled."""
    rl = app.state.rate_limit
    rl.burst, rl.rate = 3.0, 1e-6
    rl.state.clear()


def test_rate_limit_keys_on_scoped_tokens(tmp_path):
    app = _limited_app(tmp_path, rate_limit_burst=1000)
    b = owner(app)
    t1 = make_token(b, scopes=("read",))
    t2 = make_token(b, scopes=("ingest", "read"))
    _tighten(app)
    c = TestClient(app)
    path = f"/api/v1/projects/{b.pid}/calls"
    codes = [c.get(path, headers={"Authorization": f"Bearer {t1}"}).status_code
             for _ in range(4)]
    assert codes[-1] == 429 and 429 not in codes[:3]
    assert c.get(path, headers={"Authorization": f"Bearer {t2}"}).status_code != 429
    r = c.get(path, headers={"Authorization": f"Bearer {t1}", "X-Request-ID": "rl-1"})
    assert r.status_code == 429
    assert r.headers["X-Request-ID"] == "rl-1"
    assert "Content-Security-Policy" in r.headers and r.headers["Retry-After"]


@pytest.mark.parametrize("query_tokens", [False, True])
def test_query_token_buys_a_bucket_only_when_the_app_accepts_it(tmp_path, query_tokens):
    app = _limited_app(tmp_path, query_tokens=query_tokens)
    _tighten(app)                   # a slow machine must not earn a refill
    c = TestClient(app)
    codes = [c.get(f"/api/v1/projects/p/calls?token=made-up-{i}").status_code
             for i in range(4)]
    assert (codes[-1] == 429) is (not query_tokens)


def test_a_limited_sign_in_never_reaches_the_audit_log(tmp_path):
    app = _limited_app(tmp_path, rate_limit_burst=1000)
    owner(app)
    _tighten(app)
    c = TestClient(app)
    with app.state.sessions() as db:
        before = len(list(db.scalars(select(m.AuditEvent))))
    codes = [c.post("/login", data={"email": "x@acme.test", "password": "nope"}).status_code
             for _ in range(6)]
    assert 429 in codes
    with app.state.sessions() as db:
        after = len(list(db.scalars(select(m.AuditEvent))))
    assert after - before <= codes.index(429)


def test_create_app_installs_both_features(tmp_path, monkeypatch):
    called = []
    fake = types.ModuleType("hotato.cloud_openapi")
    fake.install = lambda app: called.append(app)
    monkeypatch.setitem(sys.modules, "hotato.cloud_openapi", fake)
    # `from .. import cloud_openapi` reads the package attribute first once the real module was imported
    # by another test in this worker, so replace that too.
    import hotato
    monkeypatch.setattr(hotato, "cloud_openapi", fake, raising=False)
    app = _limited_app(tmp_path)
    assert called == [app]
    names = [mw.cls.__name__ if hasattr(mw.cls, "__name__") else str(mw.cls)
             for mw in app.user_middleware]
    assert "AuditMiddleware" in names
    assert app.state.rate_limit is not None
    r = TestClient(app).get("/healthz", headers={"X-Request-ID": "abc-1"})
    assert r.status_code == 200 and r.headers["X-Request-ID"] == "abc-1"


class _BrokenStore(storage.MemoryStore):
    def delete(self, key):
        raise OSError("bucket unreachable")


def test_a_bucket_failure_postpones_the_deletion(tmp_path):
    broken = _BrokenStore()
    storage.install(BUCKET, broken)
    try:
        app = _bucket_app(tmp_path)
        b = owner(app)
        _put(app, f"{b.pid}/run1/case.wav", evict=True)
        with app.state.sessions() as db:
            db.get(m.Project, b.pid).delete_after = m.utcnow() - dt.timedelta(minutes=1)
            db.commit()
        res = access.purge_deletions(app.state.settings, app.state.sessions)
        assert "error" in res[f"project:{b.pid}"]
        with app.state.sessions() as db:   # nothing went: the next run tries again
            assert db.get(m.Project, b.pid) is not None
            assert not db.scalar(select(m.AuditEvent).where(
                m.AuditEvent.action == "project.deleted"))
        assert len(broken.objects) == 1
        storage.install(BUCKET, storage.MemoryStore())   # the bucket is back
        res = access.purge_deletions(app.state.settings, app.state.sessions)
        assert "error" not in res[f"project:{b.pid}"]
        with app.state.sessions() as db:
            assert db.get(m.Project, b.pid) is None
    finally:
        storage.install(BUCKET, None)


def test_workspace_deletion_pseudonymises_its_audit_personal_data(tmp_path, store):
    app = _bucket_app(tmp_path)
    b = owner(app)
    with app.state.sessions() as db:
        assert db.scalar(select(m.AuditPii).where(m.AuditPii.org_id == b.org,
                                                  m.AuditPii.pseudonymised_at.is_(None)))
        db.get(m.Org, b.org).delete_after = m.utcnow() - dt.timedelta(minutes=1)
        db.commit()
    res = access.purge_deletions(app.state.settings, app.state.sessions)
    assert res[f"org:{b.org}"]["pseudonymised"] >= 1
    with app.state.sessions() as db:   # only the deletion job's own entry is left as is
        left = list(db.scalars(select(m.AuditPii).where(
            m.AuditPii.org_id == b.org, m.AuditPii.pseudonymised_at.is_(None))))
        assert all(r.actor_id is None and not r.ip and "@" not in r.actor_label
                   for r in left)


def _env_app(tmp_path, monkeypatch):
    monkeypatch.setenv("HOTATO_CLOUD_SECRET", SECRET)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'r.sqlite3'}")
    monkeypatch.setenv("HOTATO_CLOUD_ARTIFACT_DIR", str(tmp_path / "art"))
    monkeypatch.setenv("HOTATO_CLOUD_ARTIFACT_BUCKET", BUCKET)
    monkeypatch.setenv("HOTATO_CLOUD_ALLOW_SIGNUP", "true")
    return create_app()


def test_retention_exits_nonzero_when_a_deletion_is_postponed(tmp_path, monkeypatch):
    from hotato.cloud import retention
    broken = _BrokenStore()
    storage.install(BUCKET, broken)
    try:
        app = _env_app(tmp_path, monkeypatch)
        b = owner(app)
        _put(app, f"{b.pid}/run1/case.wav", evict=True)
        with app.state.sessions() as db:
            db.get(m.Project, b.pid).delete_after = m.utcnow() - dt.timedelta(minutes=1)
            db.commit()
        app.state.engine.dispose()
        assert retention.main([]) != 0
    finally:
        storage.install(BUCKET, None)


def test_retention_keeps_the_first_error_when_both_jobs_fail(tmp_path, monkeypatch, capsys):
    from hotato.cloud import retention

    def purge_boom(*a, **k):
        raise RuntimeError("purge failed")

    def daily_boom(*a, **k):
        raise ValueError("daily failed")

    _env_app(tmp_path, monkeypatch).state.engine.dispose()
    monkeypatch.setattr(retention, "purge", purge_boom)
    monkeypatch.setattr(access, "daily", daily_boom)
    with pytest.raises(RuntimeError, match="purge failed") as exc:
        retention.main([])
    assert isinstance(exc.value.__context__, ValueError)
    assert "daily failed" in capsys.readouterr().err


def test_a_local_remove_failure_still_records_the_deletion(tmp_path, store, monkeypatch):
    app = _bucket_app(tmp_path)
    b = owner(app)
    _put(app, f"{b.pid}/run1/case.wav")
    with app.state.sessions() as db:
        db.get(m.Project, b.pid).delete_after = m.utcnow() - dt.timedelta(minutes=1)
        db.commit()

    def refuse(*a, **k):
        raise PermissionError("read-only file system")

    monkeypatch.setattr(access.shutil, "rmtree", refuse)
    monkeypatch.setattr(access.os, "remove", refuse)
    res = access.purge_deletions(app.state.settings, app.state.sessions)
    assert "error" not in res[f"project:{b.pid}"]
    with app.state.sessions() as db:
        assert db.get(m.Project, b.pid) is None
        assert db.scalar(select(m.AuditEvent).where(m.AuditEvent.action == "project.deleted"))
    assert store.objects == {}


def test_a_directory_another_project_names_is_kept(tmp_path, store):
    app = _bucket_app(tmp_path)
    b = owner(app)
    other = owner(app, "bob@other.test")
    shared = _put(app, f"{b.pid}/run1/case.wav")
    with app.state.sessions() as db:   # a row of another project points inside b's directory
        _call(db, other.pid, f"{b.pid}/run1/case.wav")
        db.get(m.Project, b.pid).delete_after = m.utcnow() - dt.timedelta(minutes=1)
        db.commit()
    access.purge_deletions(app.state.settings, app.state.sessions)
    with app.state.sessions() as db:
        assert db.get(m.Project, b.pid) is None
    assert os.path.isfile(shared) and len(store.objects) == 1
