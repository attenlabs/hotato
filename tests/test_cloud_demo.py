"""The public read-only demo workspace: /demo, the one write gate, and the seeder
(hotato.cloud.demoseed, deploy/seed-demo.py --cloud)."""

from __future__ import annotations

import datetime as dt
import importlib.util
import os
import re
import time
from pathlib import Path

import pytest

for _mod in ("fastapi", "sqlalchemy", "jinja2", "argon2", "cryptography", "httpx", "multipart"):
    pytest.importorskip(_mod)

from fastapi.routing import APIRoute  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import func, select  # noqa: E402

from hotato.cloud import db as m  # noqa: E402
from hotato.cloud import demo, demoseed, deps, queries, usage  # noqa: E402
from hotato.cloud.app import create_app  # noqa: E402
from hotato.cloud.config import Settings  # noqa: E402
from hotato.cloud.security import sha256_hex  # noqa: E402

SECRET = "test-secret-test-secret-test-secret"
ADMIN = "admin-token-admin-token-admin"
PW = "correct horse battery"
CSRF_RE = re.compile(r'name="csrf_token" value="([0-9a-f]+)"')
NOW = dt.datetime(2026, 11, 30, 15, 40)
REPO = Path(__file__).resolve().parents[1]
WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


class Forbidden:
    """A probe, executor and case runner that fail the test when called."""

    def __init__(self):
        self.calls = []

    def __call__(self, *a, **kw):
        self.calls.append(a)
        raise AssertionError("a demo session reached a provider or a run")

    def submit(self, *a, **kw):
        self(*a)


def make_app(tmp, *, demo_org="demo", forbidden=None, **kw):
    forbidden = forbidden or Forbidden()
    settings = Settings.from_env(
        secret=SECRET, database_url=f"sqlite:///{tmp / 'cloud.sqlite3'}", allow_signup=True,
        artifact_dir=str(tmp / "art"), demo_org=demo_org, admin_token=ADMIN, plans=True, **kw)
    return create_app(settings, probe=forbidden, executor=forbidden, case_runner=forbidden)


def seed(app, ref="demo", now=NOW):
    with app.state.sessions() as db:
        return demoseed.seed_demo(db, ref, app.state.settings.artifact_dir, now=now)


def counts(app) -> dict:
    with app.state.sessions() as db:
        return {t.name: db.scalar(select(func.count()).select_from(t))
                for t in m.Base.metadata.sorted_tables}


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
    assert c["call_usage"] == 0 and c["sim_usage"] == 0 and c["connections"] == 0
    assert c["org_billing"] == 0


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


def test_deploy_script_seeds_the_cloud(tmp_path, monkeypatch, capsys):
    spec = importlib.util.spec_from_file_location("seed_demo_script",
                                                  REPO / "deploy" / "seed-demo.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    db = tmp_path / "cloud.sqlite3"
    monkeypatch.setenv("HOTATO_CLOUD_SECRET", SECRET)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db}")
    monkeypatch.setenv("HOTATO_CLOUD_ARTIFACT_DIR", str(tmp_path / "art"))
    monkeypatch.delenv("HOTATO_CLOUD_DEMO_ORG", raising=False)
    assert mod.main(["--cloud"]) == 2
    monkeypatch.setenv("HOTATO_CLOUD_DEMO_ORG", "demo")
    assert mod.main(["--cloud"]) == 0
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
            bearer = ADMIN if path.startswith("/api/admin/") else raw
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
                 "/api/v1/projects/{pid}/events", "/api/v1/projects/{pid}/testruns",
                 "/api/admin/v1/tenants"):
        assert must in paths, must
    assert len(walked) >= 20
    assert counts(seeded) == before
    assert seeded.state.forbidden.calls == []
    with seeded.state.sessions() as db:
        assert usage.usage_for(db, seeded.state.summary["org_id"], usage.current_period()) == {
            "scored_calls": 0, "sim_minutes": 0.0}


def test_the_gate_is_installed_once_on_the_app(seeded):
    """One gate on the app's root router, ahead of every route it includes (the
    walk above proves each route answers through it)."""
    assert [d.dependency for d in seeded.router.dependencies] == [deps.refuse_demo_writes]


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
        c.cookies.set(deps.DEMO_COOKIE, value)
        assert c.get("/").status_code == 303, value
    good = TestClient(seeded, follow_redirects=False)
    good.cookies.set(deps.DEMO_COOKIE, vault.demo_token(int(time.time()) + 60))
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
        per_day, score = ov["calls_per_day"], ov["score_per_day"]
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
