"""hotato cloud, hosted reliability: the artifact store (a bucket behind the
artifact directory), the periodic worker and its leases, queue-only
background mode, rate limiting, request ids and structured logs, and the
database pool settings. Skips cleanly without the cloud extra; no network."""

from __future__ import annotations

import datetime as dt
import io
import json
import logging
import os
import shutil
import sys
import threading
from functools import partial

import pytest

for _mod in ("fastapi", "sqlalchemy", "jinja2", "argon2", "cryptography", "httpx", "multipart"):
    pytest.importorskip(_mod)

import httpx  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import select  # noqa: E402

from hotato.cloud import db as m  # noqa: E402
from hotato.cloud import (  # noqa: E402
    jobs,
    observability,
    ratelimit,
    retention,
    simrun,
    storage,
    worker,
)
from hotato.cloud.app import create_app  # noqa: E402
from hotato.cloud.config import ConfigError, Settings  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_cloud_runs import (  # noqa: E402
    AUDIO,
    SECRET,
    TWILIO_KEY,
    Browser,
    make_app,
    owner,
    rows,
    run_pk,
)

BUCKET = "test-artifacts"


@pytest.fixture
def store():
    s = storage.MemoryStore()
    storage.install(BUCKET, s)
    yield s
    storage.install(BUCKET, None)


def settings(tmp_path, **kw):
    return Settings.from_env(secret=SECRET, database_url="sqlite://",
                             artifact_dir=str(tmp_path / "cache"), **kw)


# ------------------------------------------------------------- artifact store

def test_no_bucket_means_the_directory_is_the_store(tmp_path):
    st = settings(tmp_path)
    assert storage.for_settings(st) is None
    assert storage.publish(st, "x.wav") == 0 and storage.fetch(st, "x.wav") is False


def test_bucket_settings_from_the_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("HOTATO_CLOUD_ARTIFACT_BUCKET", "b1")
    monkeypatch.setenv("HOTATO_CLOUD_ARTIFACT_PREFIX", "prod")
    monkeypatch.setenv("HOTATO_CLOUD_ARTIFACT_CACHE_MB", "64")
    st = Settings.from_env(secret=SECRET)
    assert (st.artifact_bucket, st.artifact_prefix, st.artifact_cache_mb) == ("b1", "prod", 64)
    assert storage.key(st, os.path.join("p1", "r", "call.wav")) == "prod/p1/r/call.wav"


def test_a_runs_recording_survives_an_instance_restart(tmp_path, store):
    """The recording is uploaded when the call ends; a new instance (an empty
    cache) serves it from the bucket."""
    app, b = owner(tmp_path, artifact_bucket=BUCKET)
    b.save_key("twilio", TWILIO_KEY)
    pk = run_pk(b.run(target_kind="phone", to_number="+14155550100",
                      from_number="+14155550199", personas=[], count="1"))
    case = rows(app, m.TestCaseRow, test_run_pk=pk)[0]
    sc = rows(app, m.SimCase, test_case_pk=case.id)[0]
    assert store.objects[sc.audio_path.replace(os.sep, "/")] == AUDIO.read_bytes()
    shutil.rmtree(app.state.settings.artifact_dir)          # the instance is gone
    r = b.c.get(f"/p/{b.pid}/tests/{pk}/cases/{case.id}/audio")
    assert r.status_code == 200 and r.content == AUDIO.read_bytes()


def test_fetch_never_leaves_the_root(tmp_path, store):
    st = settings(tmp_path, artifact_bucket=BUCKET)
    store.objects["../escape.wav"] = b"x"
    assert storage.fetch(st, "../escape.wav") is False
    assert simrun.audio_file(st, "../escape.wav") is None
    assert not (tmp_path / "escape.wav").exists()


def test_missing_object_reads_as_not_kept(tmp_path, store):
    st = settings(tmp_path, artifact_bucket=BUCKET)
    assert simrun.audio_file(st, "p/none.wav") is None


def test_fetch_dir_and_remove_dir(tmp_path, store):
    st = settings(tmp_path, artifact_bucket=BUCKET, artifact_prefix="pre")
    for name in ("a.json", "b.wav", "other.txt"):
        store.objects[f"pre/p1/set/x.hotato/{name}"] = name.encode()
    store.objects["pre/p2/keep.wav"] = b"k"
    n = storage.fetch_dir(st, os.path.join("p1", "set", "x.hotato"),
                          match=lambda name: name != "other.txt")
    assert n == 2 and (tmp_path / "cache/p1/set/x.hotato/b.wav").read_bytes() == b"b.wav"
    assert storage.remove_dir(st, os.path.join("p1", "set")) == 3
    assert list(store.objects) == ["pre/p2/keep.wav"]


def test_upload_failure_keeps_the_local_file(tmp_path, caplog):
    class Down(storage.MemoryStore):
        def upload(self, key, path):
            raise storage.StoreError("unreachable")

    storage.install(BUCKET, Down())
    try:
        st = settings(tmp_path, artifact_bucket=BUCKET)
        f = tmp_path / "cache" / "p" / "a.wav"
        f.parent.mkdir(parents=True)
        f.write_bytes(b"x")
        with caplog.at_level(logging.ERROR, logger="hotato.cloud.storage"):
            assert storage.publish(st, str(f)) == 0
        assert f.exists() and "artifact upload failed" in caplog.text
    finally:
        storage.install(BUCKET, None)


def test_cache_evicts_only_uploaded_files_past_the_bound(tmp_path, store, monkeypatch):
    monkeypatch.setattr(storage, "EVICT_AFTER_S", 0)
    st = settings(tmp_path, artifact_bucket=BUCKET, artifact_cache_mb=1)
    root = tmp_path / "cache"
    root.mkdir()
    local_only = root / "unsent.wav"
    local_only.write_bytes(b"0" * 900_000)
    for i in range(3):
        f = root / f"sent{i}.wav"
        f.write_bytes(b"1" * 500_000)
        storage.publish(st, str(f))
    left = sorted(p.name for p in root.iterdir())
    assert "unsent.wav" in left                      # never uploaded: never evicted
    assert len([n for n in left if n.startswith("sent")]) == 2
    assert all(f"sent{i}.wav" in store.objects for i in range(3))


def test_retention_deletes_the_bucket_object(tmp_path, store):
    app = make_app(tmp_path, artifact_bucket=BUCKET)
    st = app.state.settings
    store.objects["rec/old.wav"] = b"x"              # only in the bucket (another instance)
    with app.state.sessions() as db:
        assert retention._remove_files(st, ["rec/old.wav", "../out.wav"], db) == 1
    assert "rec/old.wav" not in store.objects


# --------------------------------------------------------- the GCS JSON client

def _gcs_transport(objects, calls, fail_first=0):
    state = {"fails": fail_first}

    def handler(req: httpx.Request):
        calls.append((req.method, req.url.path, dict(req.url.params)))
        if req.url.host == "metadata.google.internal":
            assert req.headers["metadata-flavor"] == "Google"
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
        assert req.headers["authorization"] == "Bearer tok"
        if state["fails"]:
            state["fails"] -= 1
            return httpx.Response(503)
        path = req.url.path
        if path.startswith("/upload/storage/v1/b/bk/o"):
            objects[req.url.params["name"]] = req.content
            return httpx.Response(200, json={})
        if path == "/storage/v1/b/bk/o":
            pre = req.url.params.get("prefix", "")
            return httpx.Response(200, json={"items": [{"name": k} for k in sorted(objects)
                                                       if k.startswith(pre)]})
        name = httpx.URL(str(req.url)).raw_path.decode().split("/o/", 1)[1].split("?")[0]
        from urllib.parse import unquote
        name = unquote(name)
        if req.method == "GET":
            if name not in objects:
                return httpx.Response(404)
            return httpx.Response(200, content=objects[name])
        if req.method == "DELETE":
            return httpx.Response(204 if objects.pop(name, None) is not None else 404)
        return httpx.Response(400)

    return httpx.MockTransport(handler)


def test_gcs_store_round_trip(tmp_path, monkeypatch):
    monkeypatch.setattr(storage.time, "sleep", lambda s: None)
    objects, calls = {}, []
    gcs = storage.GcsStore("bk", transport=_gcs_transport(objects, calls, fail_first=1))
    src = tmp_path / "a b.wav"
    src.write_bytes(b"RIFF")
    gcs.upload("p/a b.wav", str(src))                # retried once after a 503
    assert objects == {"p/a b.wav": b"RIFF"}
    assert gcs.list("p/") == ["p/a b.wav"]
    assert gcs.download("p/a b.wav", str(tmp_path / "out" / "x.wav"))
    assert (tmp_path / "out" / "x.wav").read_bytes() == b"RIFF"
    assert gcs.download("p/none", str(tmp_path / "n")) is False
    assert gcs.delete("p/a b.wav") is True and gcs.delete("p/a b.wav") is False
    assert sum(1 for c in calls if c[1].startswith("/computeMetadata")) == 1   # token cached


def test_gcs_store_gives_up_after_retries(tmp_path, monkeypatch):
    monkeypatch.setattr(storage.time, "sleep", lambda s: None)
    gcs = storage.GcsStore("bk", transport=_gcs_transport({}, [], fail_first=10))
    with pytest.raises(storage.StoreError):
        gcs.delete("x")


# ------------------------------------------------------ worker and queue mode

def test_queue_mode_leaves_runs_and_jobs_for_the_worker(tmp_path):
    app = create_app(settings(tmp_path, background="queue", allow_signup=True))
    assert isinstance(app.state.executor, simrun.QueueExecutor)
    assert isinstance(app.state.job_runner, jobs.QueueJobRunner)
    with pytest.raises(ConfigError):
        settings(tmp_path, background="sometimes")


def test_worker_runs_queued_test_runs(tmp_path):
    from test_cloud_runs import StubAgent, stub_phone_call

    from hotato.cloud.simcases import EngineCaseRunner

    runner = EngineCaseRunner(agent_factory=lambda job: StubAgent(), phone_call=stub_phone_call)
    app, b = owner(tmp_path, executor=simrun.QueueExecutor(), runner=runner)
    pk = run_pk(b.run(target_kind="vapi", agent_id="asst_1", count="1"))
    assert rows(app, m.SimRun, test_run_pk=pk)[0].status == "queued"
    out = worker.run_once(app.state)
    assert out["ok"] and [p["phase"] for p in out["phases"]] == ["monitor", "jobs", "runs", "reports"]
    assert out["phases"][2]["result"] == {"ran": 1}
    assert rows(app, m.SimRun, test_run_pk=pk)[0].status != "queued"
    with app.state.sessions() as db:                 # every lease released
        assert db.scalars(select(m.WorkerLease)).all() == []


def test_a_held_lease_skips_that_phase_only(tmp_path):
    app = make_app(tmp_path)
    s = app.state.sessions
    assert worker.acquire(s, "runs", "other", 600)
    out = worker.run_once(app.state, holder="me")
    by = {p["phase"]: p["status"] for p in out["phases"]}
    assert by == {"monitor": "ok", "jobs": "ok", "runs": "skipped", "reports": "ok"} and out["ok"]
    assert worker.acquire(s, "runs", "other", 600)   # the holder renews its own lease


def test_an_expired_lease_is_taken_over(tmp_path):
    app = make_app(tmp_path)
    s = app.state.sessions
    past = m.utcnow() - dt.timedelta(hours=2)
    assert worker.acquire(s, "monitor", "dead", 60, now=past)
    assert worker.acquire(s, "monitor", "live", 60)
    assert not worker.acquire(s, "monitor", "third", 60)
    worker.release(s, "monitor", "live")
    assert worker.acquire(s, "monitor", "third", 60)


def test_lease_race_has_one_winner(tmp_path):
    engine = m.make_engine(f"sqlite:///{tmp_path / 'l.sqlite3'}")
    m.ensure_schema(engine)
    s = m.make_session_factory(engine)
    wins, barrier = [], threading.Barrier(6)

    def go(i):
        barrier.wait()
        try:
            if worker.acquire(s, "jobs", f"h{i}", 600):
                wins.append(i)
        except Exception:  # noqa: BLE001 - SQLite may report a lock; that is a loss
            pass

    ts = [threading.Thread(target=go, args=(i,)) for i in range(6)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert len(wins) == 1


def test_a_failing_phase_is_reported_and_the_rest_run(tmp_path, monkeypatch):
    app = make_app(tmp_path)

    def boom(state):
        raise RuntimeError("db gone")

    monkeypatch.setattr(jobs, "run_due", boom)
    out = worker.run_once(app.state)
    by = {p["phase"]: p for p in out["phases"]}
    assert by["jobs"]["status"] == "error" and "db gone" in by["jobs"]["error"]
    assert by["runs"]["status"] == "ok" and out["ok"] is False


def test_cli_worker_entry(tmp_path, monkeypatch, capsys):
    from hotato.cloud.cli import main

    monkeypatch.setenv("HOTATO_CLOUD_SECRET", SECRET)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'w.sqlite3'}")
    monkeypatch.setenv("HOTATO_CLOUD_ARTIFACT_DIR", str(tmp_path / "a"))
    assert main(["worker", "--phase", "jobs"]) == 0
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["ok"] and [p["phase"] for p in out["phases"]] == ["jobs"]


# ---------------------------------------------------------------- rate limits

def test_buckets_refill_and_say_when():
    now = [0.0]
    b = ratelimit.Buckets(60, burst=2, clock=lambda: now[0])
    assert b.take("k") is None and b.take("k") is None
    assert b.take("k") == 1
    now[0] += 1.0
    assert b.take("k") is None
    assert b.take("other") is None


def test_buckets_forget_old_keys():
    b = ratelimit.Buckets(60, max_keys=3)
    for i in range(10):
        b.take(f"k{i}")
    assert len(b.state) == 3


@pytest.fixture
def frozen_buckets(monkeypatch):
    # install() builds both the token and address buckets during app creation.
    monkeypatch.setattr(ratelimit, "Buckets", partial(ratelimit.Buckets, clock=lambda: 0.0))


def test_api_gets_429_with_retry_after_per_token(tmp_path, frozen_buckets):
    app = make_app(tmp_path, rate_limit_per_min=1, rate_limit_burst=2)
    c = TestClient(app)
    h1 = {"Authorization": "Bearer token-one"}
    assert c.get("/api/v1/nothing", headers=h1).status_code != 429
    assert c.get("/api/v1/nothing", headers=h1).status_code != 429
    r = c.get("/api/v1/nothing", headers=h1)
    assert r.status_code == 429 and int(r.headers["retry-after"]) == 60
    assert r.json()["error"] == "rate_limited"
    assert r.headers["x-request-id"] and r.headers["x-content-type-options"] == "nosniff"
    # another token has its own budget; health checks are never limited
    assert c.get("/api/v1/nothing", headers={"Authorization": "Bearer two"}).status_code != 429
    assert all(c.get("/healthz").status_code == 200 for _ in range(5))


def test_pages_are_limited_per_address(tmp_path, frozen_buckets):
    app = make_app(tmp_path, rate_limit_per_min=1, rate_limit_burst=1)
    c = TestClient(app)
    assert c.get("/login").status_code == 200
    r = c.get("/login")
    assert r.status_code == 429 and "Try again" in r.text


def test_rate_limit_is_off_by_default(tmp_path):
    app = make_app(tmp_path)
    c = TestClient(app)
    assert all(c.get("/login").status_code == 200 for _ in range(30))


# ----------------------------------------------- request ids, logs and errors

def test_request_id_is_echoed_or_made():
    assert observability.request_id_from("abc-123.x") == "abc-123.x"
    made = observability.request_id_from("<script>")
    assert made != "<script>" and len(made) == 32
    assert observability.trace_from("105445aa7843bc8bf206b120001000/1;o=1", "proj") == \
        "projects/proj/traces/105445aa7843bc8bf206b120001000"
    assert observability.trace_from("nope", "proj") == "" and observability.trace_from("ab/1", "") == ""


def test_responses_carry_the_request_id(tmp_path):
    c = TestClient(make_app(tmp_path))
    assert c.get("/healthz", headers={"X-Request-ID": "req-42"}).headers["x-request-id"] == "req-42"
    assert len(c.get("/healthz").headers["x-request-id"]) == 32


def test_unhandled_error_is_logged_for_error_reporting(tmp_path, caplog):
    app = make_app(tmp_path)

    @app.get("/api/v1/boom")
    def boom():
        raise ValueError("kaput")

    c = TestClient(app, raise_server_exceptions=False)
    with caplog.at_level(logging.ERROR, logger="hotato.cloud.request"):
        r = c.get("/api/v1/boom", headers={"X-Request-ID": "rid-1"})
    assert r.status_code == 500 and r.json() == {"ok": False, "error": "internal error",
                                                 "request_id": "rid-1"}
    rec = [x for x in caplog.records if x.name == "hotato.cloud.request"][-1]
    assert rec.request_id == "rid-1" and rec.exc_info
    line = json.loads(observability.JsonFormatter(service="svc").format(rec))
    assert line["severity"] == "ERROR" and line["request_id"] == "rid-1"
    assert line["@type"].endswith("ReportedErrorEvent") and line["serviceContext"] == {"service": "svc"}
    assert "ValueError: kaput" in line["message"]
    page = c.get("/boom-page-missing")
    assert page.status_code == 404


def test_json_formatter_plain_record():
    rec = logging.LogRecord("x", logging.INFO, __file__, 1, "hello %s", ("you",), None)
    observability.ContextFilter().filter(rec)
    line = json.loads(observability.JsonFormatter().format(rec))
    assert line["message"] == "hello you" and line["severity"] == "INFO"
    assert "@type" not in line and "request_id" not in line


def test_configure_logging_json_writes_json(monkeypatch):
    root = logging.getLogger()
    saved, level = list(root.handlers), root.level
    monkeypatch.setitem(observability._INSTALLED, "json", False)
    buf = io.StringIO()
    monkeypatch.setattr(observability.sys, "stdout", buf)
    try:
        observability.configure_logging(Settings.from_env(secret=SECRET, log_format="json"))
        logging.getLogger("hotato.test").warning("structured")
        assert json.loads(buf.getvalue().strip().splitlines()[-1])["message"] == "structured"
    finally:
        for h in list(root.handlers):
            root.removeHandler(h)
        for h in saved:
            root.addHandler(h)
        root.setLevel(level)


# ------------------------------------------------------------- database pool

def test_pool_settings_reach_the_engine(monkeypatch):
    monkeypatch.setenv("HOTATO_CLOUD_DB_POOL_SIZE", "4")
    monkeypatch.setenv("HOTATO_CLOUD_DB_MAX_OVERFLOW", "2")
    st = Settings.from_env(secret=SECRET, database_url="postgresql://u:p@localhost/db")
    assert (st.db_pool_size, st.db_max_overflow) == (4, 2)
    eng = m.engine_for(st)
    assert eng.pool.size() == 4 and eng.pool._max_overflow == 2
    eng.dispose()
    monkeypatch.setenv("HOTATO_CLOUD_DB_POOL_SIZE", "many")
    with pytest.raises(ConfigError):
        Settings.from_env(secret=SECRET)


def test_signup_still_works_with_every_layer_on(tmp_path, store):
    app = make_app(tmp_path, artifact_bucket=BUCKET, rate_limit_per_min=600,
                   background="queue")
    b = Browser(app).signup("a@example.com")
    assert b.c.get(f"/p/{b.pid}/tests").status_code == 200


# --------------------------------------------- a real Postgres (CI cloud job)

PG_URL = os.environ.get("HOTATO_TEST_POSTGRES_URL", "")


@pytest.mark.skipif(not PG_URL, reason="set HOTATO_TEST_POSTGRES_URL to run against Postgres")
def test_postgres_schema_health_and_leases(tmp_path):
    app = create_app(Settings.from_env(secret=SECRET, database_url=PG_URL,
                                       artifact_dir=str(tmp_path / "a"),
                                       db_pool_size=2, db_max_overflow=1))
    assert app.state.engine.pool.size() == 2
    assert TestClient(app).get("/healthz").status_code == 200
    s = app.state.sessions
    name = "pg-test-" + os.urandom(4).hex()
    wins, barrier = [], threading.Barrier(4)

    def go(i):
        barrier.wait()
        if worker.acquire(s, name, f"h{i}", 600):
            wins.append(i)

    ts = [threading.Thread(target=go, args=(i,)) for i in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert len(wins) == 1
    worker.release(s, name, f"h{wins[0]}")
    assert worker.run_once(app.state, phases=("jobs",))["ok"]
    app.state.engine.dispose()
