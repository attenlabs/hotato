"""The public read-only demo workspace: /demo, the one write gate, and the seeder
(hotato.cloud.demoseed, python -m hotato.cloud.demoseed)."""

from __future__ import annotations

import datetime as dt
import os
import re
import sqlite3
import sys
import time
from contextlib import contextmanager
from unittest.mock import patch

import pytest

for _mod in ("fastapi", "sqlalchemy", "jinja2", "argon2", "cryptography", "httpx", "multipart"):
    pytest.importorskip(_mod)

from fastapi import Depends, FastAPI, HTTPException, Request, routing  # noqa: E402
from fastapi.responses import StreamingResponse  # noqa: E402
from fastapi.routing import APIRoute  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import event, func, select  # noqa: E402
from starlette.background import BackgroundTask  # noqa: E402
from starlette.routing import Mount, WebSocketRoute  # noqa: E402

from hotato.cloud import db as m  # noqa: E402
from hotato.cloud import demo, demoseed, deps, queries, runs, web  # noqa: E402
from hotato.cloud.app import create_app  # noqa: E402
from hotato.cloud.config import Settings  # noqa: E402
from hotato.cloud.security import sha256_hex  # noqa: E402

SECRET = "test-secret-test-secret-test-secret"
ADMIN = "admin-token-admin-token-admin"
PW = "correct horse battery"
CSRF_RE = re.compile(r'name="csrf_token" value="([0-9a-f]+)"')
NOW = dt.datetime(2026, 11, 30, 15, 40)
WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


class Forbidden:
    """Fail a test if a provider, run, case or background job is started."""

    def __init__(self):
        self.calls = []

    def __call__(self, *a, **kw):
        self.calls.append(a)
        raise AssertionError("a demo session reached a provider, run or job")

    def submit(self, *a, **kw):
        self(*a)


def make_app(tmp, *, demo_org="demo", forbidden=None, **kw):
    forbidden = forbidden or Forbidden()
    settings = Settings.from_env(
        secret=SECRET, database_url=f"sqlite:///{tmp / 'cloud.sqlite3'}", allow_signup=True,
        artifact_dir=str(tmp / "art"), demo_org=demo_org, admin_token=ADMIN, **kw)
    return create_app(settings, probe=forbidden, executor=forbidden, case_runner=forbidden,
                      job_runner=forbidden)


def seed(app, ref="demo", now=NOW):
    with app.state.sessions() as db:
        return demoseed.seed_demo(db, ref, app.state.settings.artifact_dir, now=now)


def counts(app) -> dict:
    with app.state.sessions() as db:
        return {t.name: db.scalar(select(func.count()).select_from(t))
                for t in m.Base.metadata.sorted_tables}


@contextmanager
def _read_only(app):
    """Observe all SQLite sessions during a read, including middleware sessions.

    Unlike row counts, the authorizer sees UPDATEs, raw SQL, and writes that
    are later undone. Start before opening a session and close it before exit.
    """
    writes = []
    engine = app.state.engine
    calls = app.state.job_runner.calls  # shared with the provider and run stubs
    before = len(calls)

    def observe(action, table, column, database, source):
        if action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE):
            writes.append((action, table))
        return sqlite3.SQLITE_OK

    def attach(conn, record, proxy):
        conn.set_authorizer(observe)

    def detach(conn, record):
        if conn is not None:
            # sqlite3 only accepts None to remove an authorizer from Python 3.11.
            conn.set_authorizer(None if sys.version_info >= (3, 11) else lambda *_: sqlite3.SQLITE_OK)

    event.listen(engine, "checkout", attach)
    event.listen(engine, "checkin", detach)
    try:
        # HTTP responses can also schedule a Starlette task without using JobRunner.
        with patch.object(BackgroundTask, "__call__", side_effect=app.state.job_runner):
            yield
    finally:
        event.remove(engine, "checkout", attach)
        event.remove(engine, "checkin", detach)
    assert not writes, f"demo read issued database writes: {writes}"
    assert len(calls) == before, "demo read attempted a provider, run or job"


def test_demo_read_observer(tmp_path):
    app = make_app(tmp_path)
    _provision_viewer(app)
    with pytest.raises(AssertionError, match="database writes"), _read_only(app):
        with app.state.sessions() as db:
            db.get(m.Org, "demo").name = "Temporary"
            db.flush()
            db.rollback()
    with pytest.raises(AssertionError, match="attempted"), _read_only(app):
        # A caller catching the job runner's exception cannot hide the attempt.
        with pytest.raises(AssertionError, match="reached"):
            app.state.job_runner.submit(app.state, "example")


@pytest.fixture(scope="module")
def seeded(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("demo")
    forbidden = Forbidden()
    app = make_app(tmp, forbidden=forbidden)
    now = m.utcnow()   # the pages filter on the clock, so seed at the clock
    summary = seed(app, now=now)
    app.state.forbidden, app.state.summary, app.state.now = forbidden, summary, now
    with app.state.sessions() as db:
        app.state.pids = {p.name: p.id for p in db.scalars(
            select(m.Project).where(m.Project.org_id == summary["org_id"]))}
    return app


@pytest.fixture()
def read_only_pages(seeded):
    with _read_only(seeded):
        yield


@pytest.fixture()
def visitor(seeded):
    c = TestClient(seeded, follow_redirects=False)
    r = c.get("/demo")
    assert r.status_code == 303, r.text
    return c


# --------------------------------------------------------------------- seeding

def test_seed_fills_every_part_of_the_console(seeded):
    s = seeded.state.summary
    assert s["projects"] == 2 and s["calls"] == sum(x.calls for x in demoseed.PROJECTS) and s["test_runs"] == 3
    assert s["test_calls_with_audio"] >= 40 and s["alerts_fired"] > 0
    with seeded.state.sessions() as db:
        org = s["org_id"]
        pids = [p.id for p in db.scalars(select(m.Project).where(m.Project.org_id == org))]
        assert {c.stack for c in db.scalars(select(m.Call))} == {"vapi", "retell"}
        ts = [c.ts for c in db.scalars(select(m.Call).where(m.Call.project_id.in_(pids)))]
        now = seeded.state.now
        assert dt.timedelta(days=28) <= now - min(ts) < dt.timedelta(days=30)
        assert max(ts) < now
        assert any(c.n_incidents for c in db.scalars(select(m.Call)))
        assert any(c.alerts_fired for c in db.scalars(select(m.Call)))
        sims = db.scalars(select(m.SimCase)).all()
        probes = [c for c in sims if c.kind == "probe"]
        assert {c.status for c in probes} == {"passed", "failed"}
        assert {c.ref for c in probes if c.status == "failed"} == set(demoseed.DEFECT_REPLIES)
        root = os.path.realpath(seeded.state.settings.artifact_dir)
        recorded = [c for c in sims if c.audio_path]
        assert len(recorded) == s["test_calls_with_audio"]
        for c in recorded:
            assert os.path.isfile(os.path.join(root, c.audio_path))
            assert c.timeline["duration"] > 0 and c.metrics["call_seconds"] > 0
        for row in db.scalars(select(m.ProjectMonitor)):
            assert row.schedule == "off" and row.last_alerts >= 0 and row.last_calls > 0
        assert db.scalar(select(func.count()).select_from(m.ProjectRules)) == 2
    c = counts(seeded)
    # nothing that counts usage or reaches a provider
    assert c["call_usage"] == 0 and c["connections"] == 0


def test_seed_is_deterministic_and_idempotent(tmp_path):
    for d in ("a", "b"):
        (tmp_path / d).mkdir()
    a, b = make_app(tmp_path / "a"), make_app(tmp_path / "b")
    seed(a)
    seed(b)

    def dump(app):
        with app.state.sessions() as db:
            calls = [(c.id, c.call_id, c.ts, c.score, c.incidents, c.alerts_fired)
                     for c in db.scalars(select(m.Call).order_by(m.Call.id))]
            runs = [(r.id, r.run_id, r.pass_rate, r.n_cases)
                    for r in db.scalars(select(m.TestRun).order_by(m.TestRun.id))]
            cases = [(c.test_case_pk, c.status, c.audio_path, c.timeline)
                     for c in db.scalars(select(m.SimCase).order_by(m.SimCase.test_case_pk))]
            return calls, runs, cases
    first = dump(a)
    assert first == dump(b)
    before = counts(a)
    seed(a)
    assert dump(a) == first and counts(a) == before
    seed(a, now=NOW + dt.timedelta(days=3))  # a later run moves the dates, not the counts
    assert counts(a) == before
    assert dump(a)[0][0][2] == first[0][0][2] + dt.timedelta(days=3)


def test_refresh_keeps_previous_data_visible_until_commit(tmp_path, monkeypatch):
    app = make_app(tmp_path)
    pid = demoseed.did("demo", "project", demoseed.PROJECTS[0].key)
    with app.state.sessions() as db:
        db.add(m.Org(id="demo", name="Demo"))
        db.flush()
        db.add(m.Project(id=pid, org_id="demo", name="Previous"))
        db.flush()
        db.add(m.Call(project_id=pid, call_id="previous", stack="vapi", ts=NOW,
                      scored_at=NOW, incidents=[], alerts_fired=[]))
        db.commit()

    def read_calls():
        with app.state.sessions() as reader:
            return reader.scalars(select(m.Call.call_id).where(m.Call.project_id == pid)).all()

    def interrupt(*args):
        # The monitor has written the first new call, but the refresh isn't done.
        assert read_calls() == ["previous"]
        raise RuntimeError("interrupted refresh")

    monkeypatch.setattr(demoseed, "_phone_outcome", interrupt)
    with pytest.raises(RuntimeError, match="interrupted refresh"):
        seed(app)
    assert read_calls() == ["previous"]


def test_sample_refresh_replaces_a_complete_file(tmp_path, monkeypatch):
    src = tmp_path / "sample.wav"
    src.write_bytes(b"new recording")
    monkeypatch.setattr(demoseed, "sample_paths", lambda: [str(src)])
    dest = tmp_path / demoseed.SAMPLE_DIR / src.name
    dest.parent.mkdir(parents=True)
    dest.write_bytes(b"old")
    with dest.open("rb") as playing:
        demoseed._install_samples(str(tmp_path))
        assert playing.read() == b"old"
    assert dest.read_bytes() == src.read_bytes()


def test_seed_adopts_an_existing_org_by_id_and_leaves_its_projects_alone(tmp_path):
    app = make_app(tmp_path)
    with app.state.sessions() as db:
        org = m.Org(name="Acme Demo")
        db.add(org)
        db.flush()
        own = m.Project(org_id=org.id, name="Own project")
        db.add(own)
        db.flush()
        db.add(m.Call(project_id=own.id, call_id="mine", stack="vapi", ts=NOW, scored_at=NOW,
                      incidents=[], alerts_fired=[]))
        db.commit()
        org_id, own_id = org.id, own.id
    assert seed(app, org_id)["org_id"] == org_id
    seed(app, org_id)
    with app.state.sessions() as db:
        assert db.scalar(select(func.count()).select_from(m.Call)
                         .where(m.Call.project_id == own_id)) == 1
        assert db.scalar(select(func.count()).select_from(m.Project)
                         .where(m.Project.org_id == org_id)) == 3


def _staffed_org(app):
    with app.state.sessions() as db:
        db.add(m.Org(id="work", name="Demo"))
        db.add(m.User(id="owner", email="owner@example.com", pw_hash="unused"))
        db.flush()
        db.add(m.Membership(org_id="work", user_id="owner", role="owner"))
        db.commit()


def test_demo_requires_a_dedicated_workspace(tmp_path):
    app = make_app(tmp_path, demo_org="work")
    _staffed_org(app)
    before = counts(app)
    with app.state.sessions() as db:
        assert demo.resolve_org(db, "work") is None
        assert demo.resolve_org(db, "demo") is None
        with pytest.raises(HTTPException) as exc:
            demo.demo_start(Request({"type": "http", "app": app}), db)
        assert exc.value.status_code == 404
    with pytest.raises(ValueError, match="dedicated"):
        seed(app, "work")
    assert counts(app) == before


def _provision_viewer(app):
    with app.state.sessions() as db:
        org = demoseed._ensure_org(db, "demo")
        demoseed._ensure_account(db, org)
        db.add(m.Project(id="example", org_id=org.id, name="Sample"))
        db.commit()


def test_demo_unavailable_for_staffed_workspace_http(tmp_path):
    app = make_app(tmp_path)
    _provision_viewer(app)
    client = TestClient(app, follow_redirects=False)
    assert client.get("/demo").status_code == 303
    with app.state.sessions() as db:
        db.add(m.User(id="staff", email="staff@example.com", pw_hash="unused"))
        db.flush()
        db.add(m.Membership(org_id="demo", user_id="staff", role="member"))
        db.commit()
    resp = client.get("/demo")
    assert resp.status_code == 404
    assert deps.DEMO_COOKIE not in resp.cookies


def test_seed_keeps_existing_account_unchanged(tmp_path):
    app = make_app(tmp_path)
    with app.state.sessions() as db:
        db.add(m.User(id="existing", email=deps.DEMO_EMAIL, pw_hash="unchanged"))
        db.commit()
    with pytest.raises(ValueError, match="account"):
        seed(app)
    with app.state.sessions() as db:
        assert db.get(m.User, "existing").pw_hash == "unchanged"
        assert db.get(m.Org, "demo") is None


def test_seed_project_must_belong_to_target(tmp_path):
    app = make_app(tmp_path)
    _staffed_org(app)
    pid = demoseed.did("demo", "project", demoseed.PROJECTS[0].key)
    with app.state.sessions() as db:
        db.add(m.Project(id=pid, org_id="work", name="Sales"))
        db.commit()
    with pytest.raises(ValueError, match="project"):
        seed(app)
    with app.state.sessions() as db:
        assert db.get(m.Project, pid).name == "Sales"
        assert db.get(m.Org, "demo") is None


def test_demo_viewer_requires_the_configured_membership(tmp_path):
    app = make_app(tmp_path)
    _provision_viewer(app)
    before = counts(app)
    scope = {"type": "http", "app": app, "method": "GET", "path": "/demo",
             "scheme": "https", "headers": []}
    with app.state.sessions() as db:
        assert demo.resolve_org(db, "demo-workspace").id == "demo"
        resp = demo.demo_start(Request(scope), db)
        assert resp.status_code == 303 and resp.headers["location"] == "/p/example/"
        cookie = resp.headers["set-cookie"].split(";", 1)[0].encode()
        request = Request(dict(scope, path="/p/example/", headers=[(b"cookie", cookie)]))
        user = deps.current_user(request, db)
        assert user is not None and user == demo.demo_account(db)
        ctx = deps.project_ctx("example", request, user, db)
        assert ctx.org.id == "demo" and ctx.role == "viewer" and not ctx.can_run
        assert counts(app) == before
        db.add(m.Org(id="other", name="Other"))
        db.flush()
        db.add(m.Membership(org_id="other", user_id=user.id, role="viewer"))
        db.commit()
        assert deps.current_user(request, db) is None
        assert demo.landing(db, "demo") is None
    before = counts(app)
    with pytest.raises(ValueError, match="membership"):
        seed(app)
    assert counts(app) == before


def test_demo_gate_method_contract(monkeypatch):
    monkeypatch.setattr(deps, "is_demo", lambda req: True)
    for method in ("GET", "HEAD", "OPTIONS"):
        deps.refuse_demo_writes(Request({"type": "http", "method": method}))
    for method in WRITE_METHODS:
        with pytest.raises(HTTPException) as exc:
            deps.refuse_demo_writes(Request({"type": "http", "method": method}))
        assert exc.value.status_code == 403 and exc.value.detail == deps.DEMO_READ_ONLY


def test_a_customer_org_whose_name_slugs_alike_is_never_the_demo(tmp_path):
    """Org names are chosen at signup: an org named "Demo" before the seeder runs
    is neither adopted nor opened by /demo; the seeder makes its own org."""
    app = make_app(tmp_path, demo_org="demo")
    c = TestClient(app, follow_redirects=False)
    tok = CSRF_RE.search(c.get("/signup").text).group(1)
    assert c.post("/signup", data={"email": "cust@example.com", "password": PW,
                                   "org_name": "Demo", "csrf_token": tok}).status_code == 303
    with app.state.sessions() as db:
        cust = db.scalar(select(m.Org).where(m.Org.name == "Demo"))
        assert demo.resolve_org(db, "demo") is None
    assert TestClient(app).get("/demo").status_code == 404
    out = seed(app, "demo")
    assert out["org_id"] == "demo" != cust.id
    with app.state.sessions() as db:
        user = demo.demo_account(db)
        assert db.scalar(select(m.Membership).where(m.Membership.org_id == cust.id,
                                                    m.Membership.user_id == user.id)) is None
        # the seeded org answers to the slug of its own name as well
        assert demo.resolve_org(db, "demo-workspace").id == "demo"
    r = TestClient(app, follow_redirects=False).get("/demo")
    with app.state.sessions() as db:
        landed = db.get(m.Project, r.headers["location"].split("/")[2])
        assert landed.org_id == "demo"


def test_demo_account_is_a_viewer_of_the_demo_org_only(seeded):
    with seeded.state.sessions() as db:
        user = demo.demo_account(db)
        mems = db.scalars(select(m.Membership).where(m.Membership.user_id == user.id)).all()
        assert [(x.org_id, x.role) for x in mems] == [(seeded.state.summary["org_id"], "viewer")]
    r = TestClient(seeded, follow_redirects=False)
    tok = CSRF_RE.search(r.get("/login").text).group(1)
    resp = r.post("/login", data={"email": deps.DEMO_EMAIL, "password": PW, "csrf_token": tok})
    assert resp.status_code == 401


def test_seed_refuses_an_unusable_org_ref(tmp_path):
    app = make_app(tmp_path)
    with app.state.sessions() as db, pytest.raises(ValueError):
        demoseed.seed_demo(db, "not a valid id / and no such org", str(tmp_path / "art"))


def test_demoseed_main_seeds_the_cloud(tmp_path, monkeypatch, capsys):
    db = tmp_path / "cloud.sqlite3"
    monkeypatch.setenv("HOTATO_CLOUD_SECRET", SECRET)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db}")
    monkeypatch.setenv("HOTATO_CLOUD_ARTIFACT_DIR", str(tmp_path / "art"))
    monkeypatch.delenv("HOTATO_CLOUD_DEMO_ORG", raising=False)
    assert demoseed.main([]) == 2
    monkeypatch.setenv("HOTATO_CLOUD_DEMO_ORG", "demo")
    assert demoseed.main([]) == 0
    assert f"{sum(x.calls for x in demoseed.PROJECTS)} calls" in capsys.readouterr().out
    app = create_app(Settings.from_env(database_url=f"sqlite:///{db}", demo_org="demo"))
    r = TestClient(app, follow_redirects=False).get("/demo")
    assert r.status_code == 303 and r.headers["location"].startswith("/p/")


# ---------------------------------------------------------------------- /demo

def test_demo_is_off_unless_configured(tmp_path):
    app = make_app(tmp_path, demo_org="")
    seed(app)
    assert TestClient(app).get("/demo").status_code == 404


def test_demo_needs_the_seeded_org(tmp_path):
    app = make_app(tmp_path)
    r = TestClient(app).get("/demo")
    assert r.status_code == 404 and demo.NOT_SET_UP in r.text


def test_demo_project_reads_without_writes_or_jobs(seeded, read_only_pages):
    """Exercise the seeded viewer and rendering without a socket. The HTTP tests
    below also consume the streamed responses and include the middleware."""
    scope = {"type": "http", "app": seeded, "method": "GET", "path": "/demo",
             "scheme": "https", "headers": [], "query_string": b""}
    with seeded.state.sessions() as db:
        start = demo.demo_start(Request(scope), db)
        assert start.status_code == 303
        cookie = start.headers["set-cookie"].split(";", 1)[0].encode()
        path = start.headers["location"]
        pid = seeded.state.pids["Support line"]
        assert path == f"/p/{pid}/"

        def page(suffix):
            return Request(dict(scope, path=path + suffix, headers=[(b"cookie", cookie)]))

        req = page("")
        user = deps.require_user(req, deps.current_user(req, db))
        ctx = deps.project_ctx(pid, req, user, db)
        assert ctx.role == "viewer"
        call = db.scalar(select(m.Call).where(m.Call.project_id == pid,
                                             m.Call.audio_path.is_not(None)))
        case = db.scalar(select(m.SimCase).where(m.SimCase.project_id == pid,
                                                m.SimCase.audio_path.is_not(None)))
        assert call and case
        run, pk = case.test_run_pk, case.test_case_pk
        detail, tests = f"calls/{call.id}", f"tests/{run}"
        scenario = f"{tests}/cases/{pk}"
        cf = web.call_filters(since="30d")
        # Consume the actual CSV producer synchronously, before Starlette's
        # asynchronous adapter. No event loop or socket is needed for this.
        with patch("fastapi.responses.StreamingResponse", wraps=StreamingResponse) as stream:
            export = web.calls_csv(page("calls/export.csv"), cf, ctx, db)
            chunks = list(stream.call_args.args[0])
        assert len(chunks) == int(export.headers["X-Rows"]) + 1 > 1
        recording = web.call_audio(call.id, page(detail + "/audio"), ctx, db)
        case_recording = runs.case_audio(run, pk, page(scenario + "/audio"), ctx, db)
        for audio in (recording, case_recording):
            with open(audio.path, "rb") as wav:
                assert wav.read(4) == b"RIFF"
        for response in (
            web.overview(req, ctx, user, db),
            web.calls(page("calls"), cf=cf, ctx=ctx, user=user, db=db),
            export,
            web.call_detail(call.id, page(detail), ctx, user, db),
            recording,
            web.tests(page("tests"), ctx=ctx, user=user, db=db),
            web.test_run(run, page(tests), ctx, user, db),
            runs.run_status(run, ctx, db),
            web.test_case(run, pk, page(scenario), ctx, user, db),
            case_recording,
        ):
            assert response.status_code == 200
            assert response.background is None


@pytest.mark.usefixtures("read_only_pages")
def test_demo_session_opens_without_an_account_and_writes_nothing(seeded):
    before = counts(seeded)
    c = TestClient(seeded, follow_redirects=False)
    r = c.get("/demo")
    assert r.status_code == 303
    assert r.headers["location"] == f"/p/{seeded.state.pids['Support line']}/"
    assert deps.DEMO_COOKIE in r.cookies
    page = c.get(r.headers["location"])
    assert page.status_code == 200
    assert "Demo workspace" in page.text and 'href="/signup">Start free</a>' in page.text
    assert counts(seeded) == before   # no session row, no account, no usage


@pytest.mark.usefixtures("read_only_pages")
def test_every_page_of_the_demo_has_content(seeded, visitor):
    home = visitor.get("/")
    assert home.status_code == 200 and "Support line" in home.text and "Booking desk" in home.text
    with seeded.state.sessions() as db:
        runs = db.scalars(select(m.TestRun)).all()
        calls = db.scalars(select(m.Call).where(m.Call.n_incidents > 0)).all()
        audio = db.scalars(select(m.SimCase).where(m.SimCase.audio_path.is_not(None))).first()
        failed = db.scalars(select(m.SimCase).where(m.SimCase.status == "failed",
                                                    m.SimCase.kind == "probe")).first()
    for name, pid in seeded.state.pids.items():
        p = f"/p/{pid}"
        ov = visitor.get(f"{p}/")
        assert ov.status_code == 200 and name in ov.text
        assert ov.text.count('class="spark"') >= 2   # calls and score per day
        assert ov.text.count("<path") >= 1
        spec = next(x for x in demoseed.PROJECTS if x.name == name)
        cl = visitor.get(f"{p}/calls?since=30d")
        assert cl.status_code == 200 and spec.agents[0] in cl.text and spec.stack in cl.text
        assert cl.text.count(f"/p/{pid}/calls/") >= min(spec.calls, queries.PAGE)
        assert spec.agents[0] in visitor.get(f"{p}/calls?since=30d&only_incidents=1").text
        export = visitor.get(f"{p}/calls/export.csv?since=30d")
        assert export.status_code == 200 and int(export.headers["X-Rows"]) == spec.calls
        assert len(export.content.splitlines()) >= spec.calls + 1
        assert visitor.get(f"{p}/tests").status_code == 200
        al = visitor.get(f"{p}/alerts")
        assert al.status_code == 200 and "critical-barge-in" in al.text and "Alerts fired" in al.text
        st = visitor.get(f"{p}/settings")
        assert st.status_code == 200 and "Demo workspace" in st.text
    for r in runs:
        page = visitor.get(f"/p/{r.project_id}/tests/{r.id}")
        assert page.status_code == 200 and r.run_id in page.text
        assert visitor.get(f"/p/{r.project_id}/tests/{r.id}/status.json").json()["status"] == "done"
    for c in calls[:3]:
        page = visitor.get(f"/p/{c.project_id}/calls/{c.id}")
        assert page.status_code == 200 and c.incidents[0]["type"] in page.text
    case = visitor.get(f"/p/{audio.project_id}/tests/{audio.test_run_pk}/cases/{audio.test_case_pk}")
    assert case.status_code == 200 and "<audio" in case.text and "<svg" in case.text
    wav = visitor.get(f"/p/{audio.project_id}/tests/{audio.test_run_pk}/cases/"
                      f"{audio.test_case_pk}/audio")
    assert wav.status_code == 200 and wav.content[:4] == b"RIFF"
    red = visitor.get(f"/p/{failed.project_id}/tests/{failed.test_run_pk}/cases/"
                      f"{failed.test_case_pk}")
    assert red.status_code == 200 and "Red-team probe" in red.text and "fail" in red.text
    # a viewer: no Run test button, no owner forms
    tests = visitor.get(f"/p/{seeded.state.pids['Support line']}/tests").text
    assert "/tests/new" not in tests
    assert seeded.state.forbidden.calls == []


def api_routes(routes):
    """Every APIRoute of the app, whether FastAPI flattens included routers into
    app.routes (older releases) or keeps each as a branch (newer ones)."""
    for r in routes:
        if isinstance(r, APIRoute):
            yield r
        elif getattr(r, "original_router", None) is not None:
            yield from api_routes(r.original_router.routes)
        elif getattr(r, "routes", None):
            yield from api_routes(r.routes)


def _fill(path: str, pid: str) -> str:
    return re.sub(r"\{(\w+)\}", lambda mt: pid if mt.group(1) == "pid" else "x", path)


def test_every_write_route_is_refused_for_a_demo_session(seeded, visitor):
    """Walk every POST, PUT, PATCH and DELETE route of the app: each one answers
    403 with the demo message for a demo session, even carrying a valid CSRF
    token, a valid admin token or a valid project API token, and nothing in the
    database changes."""
    pid = seeded.state.pids["Support line"]
    raw = "hto_demo-walk-token-demo-walk-token"
    with seeded.state.sessions() as db:
        db.add(m.ApiToken(project_id=pid, name="walk", token_hash=sha256_hex(raw), hint=raw[:8]))
        db.commit()
    before = counts(seeded)
    csrf = CSRF_RE.search(visitor.get(f"/p/{pid}/alerts").text).group(1)
    walked = []
    for route in api_routes(seeded.routes):
        for method in sorted(route.methods & WRITE_METHODS):
            path = _fill(route.path, pid)
            bearer = raw
            r = visitor.request(method, path, data={"csrf_token": csrf, "email": "x@example.com",
                                                    "password": PW, "org_name": "X"},
                                headers={"Authorization": f"Bearer {bearer}"})
            assert r.status_code == 403, (method, path, r.status_code, r.text[:200])
            if path.startswith("/api/"):
                assert r.json()["error"] == deps.DEMO_READ_ONLY, path
            else:
                assert "read-only demo workspace" in r.text, path
            walked.append((method, route.path))
    paths = {p for _m, p in walked}
    for must in ("/login", "/logout", "/signup", "/p/{pid}/tests/new", "/p/{pid}/alerts",
                 "/p/{pid}/settings/connections/{provider}/test",
                 "/api/v1/projects/{pid}/events", "/api/v1/projects/{pid}/testruns"):
        assert must in paths, must
    assert len(walked) >= 20
    assert counts(seeded) == before
    assert seeded.state.forbidden.calls == []


def test_the_gate_is_installed_once_on_the_app(seeded):
    """One gate on the app's root router, ahead of every route it includes (the
    walk above proves each route answers through it)."""
    assert [d.dependency for d in seeded.router.dependencies] == [deps.refuse_demo_writes]


PROJECT_READS = {web.overview, web.calls, web.calls_csv, web.call_detail, web.call_audio,
                 web.tests, web.test_run, web.test_case, runs.case_audio, runs.run_status}


def _assert_demo_registration(routes):
    """Check effective dependencies, not the original router before inclusion.

    FastAPI used to flatten included routers. Newer versions apply their
    prefix and dependencies in a RouteContext. Mounts start a new app and
    must independently satisfy the same contract.
    """
    contexts = getattr(routing, "iter_route_contexts", iter)
    checked = set()
    for route in contexts(routes):
        original = getattr(route, "original_route", route)
        if isinstance(original, Mount):
            assert original.routes, "opaque or empty mount needs a demo policy"
            checked.update(_assert_demo_registration(original.routes))
            continue
        assert not isinstance(original, WebSocketRoute), "WebSocket needs a separate demo policy"
        assert isinstance(original, APIRoute), "unexpected transport needs a demo policy"
        chain = route.dependant.dependencies
        assert chain and chain[0].call is deps.refuse_demo_writes, "expected the app method gate"
        if route.endpoint in PROJECT_READS:
            assert "GET" in route.methods
            assert any(d.call is deps.project_ctx for d in chain), "expected project context"
            checked.add(route.endpoint)
    return checked


def test_demo_registration_contract(tmp_path):
    app = make_app(tmp_path)
    assert _assert_demo_registration(app.routes) == PROJECT_READS


def test_demo_registration_includes_mounts_and_websockets():
    def subapp():
        return FastAPI(docs_url=None, redoc_url=None, openapi_url=None,
                       dependencies=[Depends(deps.refuse_demo_writes)])

    parent, child = subapp(), subapp()
    parent.mount("/example", child)

    @child.get("/")
    def page():
        return "example"

    _assert_demo_registration(parent.routes)
    child.add_api_websocket_route("/events", page)
    with pytest.raises(AssertionError, match="WebSocket"):
        _assert_demo_registration(parent.routes)

    other = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    other.add_api_route("/", page)
    parent = subapp()
    parent.mount("/other", other)
    with pytest.raises(AssertionError, match="method gate"):
        _assert_demo_registration(parent.routes)


def test_signup_ends_the_demo_and_works(seeded, visitor):
    r = visitor.get("/signup")
    assert r.status_code == 200
    assert deps.DEMO_COOKIE not in visitor.cookies
    tok = CSRF_RE.search(r.text).group(1)
    r = visitor.post("/signup", data={"email": "new@example.com", "password": PW,
                                      "org_name": "New Org", "csrf_token": tok})
    assert r.status_code == 303 and r.headers["location"].startswith("/p/")
    assert "Demo workspace" not in visitor.get(r.headers["location"]).text


def test_login_page_ends_the_demo(visitor):
    assert visitor.get("/login").status_code == 200
    assert deps.DEMO_COOKIE not in visitor.cookies
    assert visitor.get("/").status_code == 303   # back to signed out


def test_a_forged_or_expired_demo_cookie_is_no_session(seeded):
    vault = seeded.state.vault
    for odd in ("\u00b2.x", "\u0661" * 10 + ".x", "1" * 13 + ".x"):   # never raises
        assert vault.demo_ok(odd, time.time()) is False
    for value in ("1.deadbeef", f"{int(time.time()) + 999}.00", vault.demo_token(int(time.time()) - 1),
                  ""):
        c = TestClient(seeded, follow_redirects=False)
        c.cookies.set(deps.DEMO_COOKIE, vault.encrypt(value))
        assert c.get("/").status_code == 303, value
    good = TestClient(seeded, follow_redirects=False)
    good.cookies.set(deps.DEMO_COOKIE,
                     vault.encrypt(vault.demo_token(int(time.time()) + 60)))
    assert good.get("/").status_code == 200


def test_a_signed_in_user_is_not_read_only(seeded):
    c = TestClient(seeded, follow_redirects=False)
    tok = CSRF_RE.search(c.get("/signup").text).group(1)
    r = c.post("/signup", data={"email": "owner@example.com", "password": PW,
                                "org_name": "Owner Org", "csrf_token": tok})
    pid = re.search(r"/p/([0-9a-f]+)/", r.headers["location"]).group(1)
    tok = CSRF_RE.search(c.get(f"/p/{pid}/alerts").text).group(1)
    r = c.post(f"/p/{pid}/alerts", data={"rules_json": "[]", "csrf_token": tok})
    assert r.status_code == 303
    assert "Demo workspace" not in c.get(f"/p/{pid}/").text


# ------------------------------------------------------ turn-taking, as shown

def _case(app, name):
    with app.state.sessions() as db:
        case = db.scalar(select(m.TestCaseRow).where(m.TestCaseRow.name == name,
                                                     m.TestCaseRow.project_id
                                                     == app.state.pids["Support line"]))
        return case.test_run_pk, case.id


def test_persona_calls_carry_verdicts_not_completion(seeded, visitor):
    pid = seeded.state.pids["Support line"]
    run_pk, case_pk = _case(seeded, "Missed barge-in (hard interruption) (call 1)")
    run = visitor.get(f"/p/{pid}/tests/{run_pk}").text
    assert 'class="chip failed"' in run and "did not yield: missed interruption, 2.48 s over the caller" in run
    assert "Pass rate, judged calls" in run and ">100%<" not in run
    with seeded.state.sessions() as db:
        tr = db.get(m.TestRun, run_pk)
        statuses = [s.status for s in db.scalars(select(m.SimCase)
                                                 .where(m.SimCase.test_run_pk == run_pk))]
    assert statuses.count("failed") >= 3 and 0 < tr.pass_rate < 1
    page = visitor.get(f"/p/{pid}/tests/{run_pk}/cases/{case_pk}").text
    assert "Recording: the bundled example fd-01-missed-interruption" in page
    assert "1 stretch of both talking (2.48 s)" in page and "Both talking 2.48 s" in page
    assert "Pin as a CI test" in page and 'data-copy="pin-cmd"' in page
    assert re.search(r"hotato pin apx-[0-9a-f]{12}#1 --expect yield", page)
    assert "hotato prove --contracts contracts" in page
    for empty in ("The transcript is empty", "No criteria were judged", "No verdicts were recorded"):
        assert empty not in page


def test_dead_air_case_shows_the_silence_as_an_incident(seeded, visitor):
    pid = seeded.state.pids["Support line"]
    run_pk, case_pk = _case(seeded, "Long silence and dead air (call 1)")
    page = visitor.get(f"/p/{pid}/tests/{run_pk}/cases/{case_pk}").text
    assert "left 5.81 s of silence after the caller stopped" in page
    assert "Silence 5.81 s" in page and "dead-air" in page and "longest silence seconds" in page
    assert "Pin as a CI test" not in page        # hotato pin refuses dead air


@pytest.mark.usefixtures("read_only_pages")
def test_production_call_shows_timeline_audio_and_an_honest_score(seeded, visitor):
    pid = seeded.state.pids["Support line"]
    with seeded.state.sessions() as db:
        calls = db.scalars(select(m.Call).where(m.Call.project_id == pid)).all()
    worst = next(c for c in calls if c.audio_path and "fd-01" in c.audio_path)
    page = visitor.get(f"/p/{pid}/calls/{worst.id}").text
    assert 'class="tl-svg"' in page and f"/calls/{worst.id}/audio" in page
    # the four fault rows, each naming its source, and reply time; no stability score
    assert "Stability score" not in page and "Reply time P95" in page
    assert "Missed interruption" in page and page.count("Source: the ") >= 4
    assert "The monitor did not write a report" not in page
    assert re.search(r"hotato pin apx-[0-9a-f]{12}#1 --expect yield", page)
    r = visitor.get(f"/p/{pid}/calls/{worst.id}/audio")
    assert r.status_code == 200 and r.headers["content-type"] == "audio/wav"
    # the list shows the timing columns and fault chips instead of the retired score
    lst = visitor.get(f"/p/{pid}/calls?since=30d").text
    assert "Stability score" not in lst and "Reply P95" in lst and "Missed interruptions" in lst
    assert "chip fault f-missed-interruption crit" in lst


def test_overview_names_the_latest_run_and_lists_recent_incidents(seeded, visitor):
    pid = seeded.state.pids["Support line"]
    page = visitor.get(f"/p/{pid}/").text
    # the support line's latest run is the red-team run (12 days ago, after the personas)
    assert re.search(r"Red-team test: \d+ red-team probes, \d+ calls", page)
    assert "Latest turn-taking incidents" in page and "barge-in" in page
    assert ">console-" not in page                       # no raw run id as the link text
    assert "Calls with no critical incident, 7 days" in page


def test_demo_seed_has_calls_on_every_one_of_the_last_7_days(seeded):
    from hotato.cloud import queries
    for name, pid in seeded.state.pids.items():
        with seeded.state.sessions() as db:
            ov = queries.overview(db, pid, seeded.state.now)
        per_day, score = ov["calls_per_day"], ov["critical_free_per_day"]
        assert len(per_day) == len(score) == 7          # the tiles say 7 days
        # a run just after midnight UTC can leave today's bucket empty
        assert sum(1 for c in per_day if c >= 4) >= 6, (name, per_day)
        # the six complete days carry the trend; today's thin bucket can score 100
        got = [v for v in score[:-1] if v is not None]
        # echo overlaps are warnings, not critical, so a clean day can score 100;
        # the demo still has to show failures on most days
        assert len(got) >= 5 and all(50 <= v <= 100 for v in got), (name, score)
        assert sum(1 for v in got if v < 100) >= 4, (name, score)
        assert score[-1] is None or 0 <= score[-1] <= 100, (name, score)
        assert len({round(v) for v in got}) >= 4        # a trend, not a zigzag
