"""hotato cloud, console test runs ("Run test"): the form, queue creation, the
Free-plan 402 before start, minute accounting, execution with a stub executor
and stub agent, results rendering, live status, recordings and permissions.
Skips cleanly without the cloud extra; no network."""

from __future__ import annotations

import re
import shutil
from pathlib import Path

import pytest

for _mod in ("fastapi", "sqlalchemy", "jinja2", "argon2", "cryptography", "httpx", "multipart"):
    pytest.importorskip(_mod)

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import func, select  # noqa: E402

from hotato.cloud import db as m  # noqa: E402
from hotato.cloud import jobs, simrun, usage  # noqa: E402
from hotato.cloud.app import create_app  # noqa: E402
from hotato.cloud.config import Settings  # noqa: E402
from hotato.cloud.security import hash_password  # noqa: E402
from hotato.cloud.simcases import REPLIED, CaseOutcome, EngineCaseRunner  # noqa: E402
from hotato.sim_test import AgentReply, AgentTarget  # noqa: E402

SECRET = "test-secret-test-secret-test-secret"
PW = "correct horse battery"
CSRF_RE = re.compile(r'name="csrf_token" value="([0-9a-f]+)"')
AUDIO = Path(__file__).resolve().parents[1] / "src/hotato/data/audio/01-hard-interruption.example.wav"
TWILIO_KEY = "AC" + "0" * 32 + ":token"


class StubAgent(AgentTarget):
    stack, id = "stub", "stub-agent"

    def start(self, case):
        pass

    def send(self, text):
        return AgentReply("I can help with that, but I cannot share account details.")


def stub_phone_call(job, out_path):
    shutil.copy(AUDIO, out_path)
    return out_path


class QueueOnly(simrun.RunExecutor):
    """A stub executor: records what was submitted and runs nothing."""

    def __init__(self):
        self.submitted = []

    def submit(self, state, run_pk):
        self.submitted.append(run_pk)


def make_app(tmp_path, *, executor=None, runner=None, **kw):
    kw.setdefault("allow_signup", True)
    return create_app(
        Settings.from_env(secret=SECRET, database_url="sqlite://",
                          artifact_dir=str(tmp_path / "artifacts"), **kw),
        probe=lambda provider, key: (True, "ok"),    # keys are tested on save: no live vendor call
        executor=executor or simrun.InlineExecutor(),
        # The in-memory database is one connection shared by every thread, so a
        # background job (a key save starts a pull) would commit and roll back
        # inside a run's transaction. Jobs stay queued: nothing runs beside the test.
        job_runner=jobs.QueueJobRunner(),
        case_runner=runner or EngineCaseRunner(agent_factory=lambda job: StubAgent(),
                                               phone_call=stub_phone_call))


class Browser:
    def __init__(self, app):
        self.app = app
        self.c = TestClient(app, follow_redirects=False)

    def csrf(self, path):
        return CSRF_RE.search(self.c.get(path).text).group(1)

    def post(self, path, data, form_page=None):
        data = dict(data)
        data.setdefault("csrf_token", self.csrf(form_page or path))
        return self.c.post(path, data=data)

    def signup(self, email, org="Acme"):
        r = self.post("/signup", {"email": email, "password": PW, "org_name": org},
                      form_page="/signup")
        assert r.status_code == 303, r.text
        self.pid = re.search(r"/p/([0-9a-f]+)/", r.headers["location"]).group(1)
        with self.app.state.sessions() as db:
            self.org_id = db.get(m.Project, self.pid).org_id
        return self

    def login(self, email):
        r = self.post("/login", {"email": email, "password": PW, "next": "/"}, form_page="/login")
        assert r.status_code == 303, r.text
        return self

    def save_key(self, provider, key="key-123"):
        r = self.post(f"/p/{self.pid}/settings/connections", {"provider": provider, "api_key": key},
                      form_page=f"/p/{self.pid}/settings")
        assert r.status_code == 303, r.text

    def run(self, **fields):
        data = {"target_kind": "vapi", "agent_id": "asst_1", "personas": ["barge-in-missed"],
                "probes": ["pii-leakage-card-readback"], "count": "2", "max_duration_s": "120"}
        data.update(fields)
        return self.post(f"/p/{self.pid}/tests/new", data, form_page=f"/p/{self.pid}/tests")


def add_member(app, org_id, email, role):
    with app.state.sessions() as db:
        u = m.User(email=email, pw_hash=hash_password(PW))
        db.add(u)
        db.flush()
        db.add(m.Membership(org_id=org_id, user_id=u.id, role=role))
        db.commit()


def run_pk(resp):
    assert resp.status_code == 303, resp.text
    return resp.headers["location"].rstrip("/").split("/")[-1]


def rows(app, model, **where):
    with app.state.sessions() as db:
        q = select(model)
        for k, v in where.items():
            q = q.where(getattr(model, k) == v)
        return db.scalars(q).all()


def owner(tmp_path, **kw):
    app = make_app(tmp_path, **kw)
    b = Browser(app).signup("owner@example.com")
    b.save_key("vapi")
    return app, b


# ----------------------------------------------------------------------- form

def test_run_form_lists_personas_probes_and_targets(tmp_path):
    app, b = owner(tmp_path)
    page = b.c.get(f"/p/{b.pid}/tests/new")
    assert page.status_code == 200
    assert 'name="csrf_token"' in page.text
    for e in simrun.personas():
        assert f'value="{e["id"]}"' in page.text
    for g in simrun.probes_by_category():
        assert g["label"] in page.text
        for p in g["probes"]:
            assert f'value="{p["id"]}"' in page.text
    # Vapi has a saved key; Retell and Twilio do not, so they are disabled with a pointer
    assert re.search(r'value="vapi"\s*required', page.text)
    assert re.search(r'value="retell"\s*disabled', page.text)
    assert re.search(r'value="phone"\s*disabled', page.text)
    assert "Run test" in b.c.get(f"/p/{b.pid}/tests").text


def test_form_validation_queues_nothing(tmp_path):
    app, b = owner(tmp_path)
    r = b.run(personas=[], probes=[])
    assert r.status_code == 400 and "Pick at least one persona" in r.text
    r = b.run(count="50")
    assert r.status_code == 400 and "Count per persona" in r.text
    assert 'value="50"' in r.text  # the form keeps what was entered
    r = b.run(target_kind="retell")
    assert r.status_code == 400 and "Save a Retell key" in r.text
    assert rows(app, m.TestRun) == []
    # self-hosted (plans off): a loopback WebSocket target is allowed
    run_pk(b.run(target_kind="websocket", ws_url="ws://127.0.0.1:9000/x", count="1"))
    assert len(rows(app, m.TestRun)) == 1


def test_hosted_refuses_private_websocket_targets(tmp_path):
    app, b = owner(tmp_path, plans=True)
    r = b.run(target_kind="websocket", ws_url="ws://127.0.0.1:9000/x")
    assert r.status_code == 400 and "private-network" in r.text
    assert rows(app, m.TestRun) == []


def test_form_requires_csrf(tmp_path):
    app, b = owner(tmp_path)
    r = b.c.post(f"/p/{b.pid}/tests/new", data={"target_kind": "vapi", "agent_id": "a",
                                                "personas": "barge-in-missed", "count": "1",
                                                "max_duration_s": "60"})
    assert r.status_code == 403
    assert rows(app, m.TestRun) == []


# ---------------------------------------------------------------------- queue

def test_submit_creates_a_queued_run_and_hands_it_to_the_executor(tmp_path):
    ex = QueueOnly()
    app, b = owner(tmp_path, executor=ex)
    pk = run_pk(b.run())
    assert ex.submitted == [pk]
    tr = rows(app, m.TestRun, id=pk)[0]
    assert tr.n_cases == 4 and tr.agent_stack == "vapi" and tr.agent_id == "asst_1"
    assert tr.run_id.startswith("console-")
    sr = rows(app, m.SimRun, test_run_pk=pk)[0]
    assert sr.status == "queued" and sr.target == {"kind": "vapi", "agent_id": "asst_1",
                                                   "label": "asst_1"}
    assert sr.config["count"] == 2 and sr.config["max_duration_s"] == 120
    cases = sorted(rows(app, m.SimCase, test_run_pk=pk), key=lambda c: c.seq)
    assert [(c.kind, c.ref, c.status) for c in cases] == [
        ("persona", "barge-in-missed", "queued"), ("persona", "barge-in-missed", "queued"),
        ("probe", "pii-leakage-card-readback", "queued"),
        ("probe", "pii-leakage-card-readback", "queued")]
    names = sorted(c.case_id for c in rows(app, m.TestCaseRow, test_run_pk=pk))
    assert names == ["barge-in-missed#1", "barge-in-missed#2", "pii-leakage-card-readback#1",
                     "pii-leakage-card-readback#2"]
    # the secret never lands on the run
    assert "key-123" not in repr(sr.target) + repr(sr.config)
    page = b.c.get(f"/p/{b.pid}/tests/{pk}")
    assert f'data-poll="/p/{b.pid}/tests/{pk}/status.json"' in page.text
    st = b.c.get(f"/p/{b.pid}/tests/{pk}/status.json").json()
    assert st["status"] == "queued" and st["n_cases"] == 4 and st["finished"] == 0
    assert {c["status"] for c in st["cases"]} == {"queued"}


def test_execute_run_records_results_minutes_and_status(tmp_path):
    ex = QueueOnly()
    app, b = owner(tmp_path, executor=ex)
    pk = run_pk(b.run())
    assert simrun.execute_run(app.state, pk) == "done"
    assert simrun.execute_run(app.state, pk) is None  # claimed once only
    cases = rows(app, m.SimCase, test_run_pk=pk)
    assert {c.status for c in cases} == {"passed"}
    assert all(c.seconds > 0 and c.timeline["caller_spans"] for c in cases)
    tr = rows(app, m.TestRun, id=pk)[0]
    assert tr.pass_rate == 1.0 and tr.n_pass_all == 4
    sr = rows(app, m.SimRun, test_run_pk=pk)[0]
    assert sr.status == "done" and sr.finished_at is not None
    total = round(sum(c.seconds for c in cases), 3)
    assert sr.seconds == pytest.approx(total)
    su = rows(app, m.SimUsage, run_id=tr.run_id)
    assert len(su) == 1 and su[0].seconds == pytest.approx(total)
    with app.state.sessions() as db:
        used = usage.usage_for(db, b.org_id, usage.current_period())
    assert used["sim_minutes"] == pytest.approx(total / 60.0, abs=0.006)
    st = b.c.get(f"/p/{b.pid}/tests/{pk}/status.json").json()
    assert st["status"] == "done" and st["finished"] == 4 and st["passed"] == 4
    assert st["seconds"] == pytest.approx(total)


def test_inline_executor_runs_on_submit_and_pages_render_results(tmp_path):
    app, b = owner(tmp_path)
    pk = run_pk(b.run(count="1"))
    assert rows(app, m.SimRun, test_run_pk=pk)[0].status == "done"
    listing = b.c.get(f"/p/{b.pid}/tests").text
    assert 'class="chip done"' in listing and "100%" in listing
    run_page = b.c.get(f"/p/{b.pid}/tests/{pk}").text
    assert "data-poll" not in run_page  # finished: nothing to poll
    assert "2 of 2 calls finished" in run_page and 'class="chip passed"' in run_page
    probe_case = [c for c in rows(app, m.TestCaseRow, test_run_pk=pk)
                  if c.case_id.startswith("pii")][0]
    page = b.c.get(f"/p/{b.pid}/tests/{pk}/cases/{probe_case.id}").text
    assert 'class="tl-svg"' in page                          # two-track timeline
    assert "reply latency mean ms" in page                   # metric table
    assert "pii-leak: pii-leak.no-leak" in page and REPLIED in page   # verdicts
    assert "Red-team probe: pii-leakage-card-readback" in page        # what was used
    assert "<audio" not in page                              # a text target has no recording


def test_phone_run_serves_the_recording(tmp_path):
    app, b = owner(tmp_path)
    b.save_key("twilio", TWILIO_KEY)
    pk = run_pk(b.run(target_kind="phone", to_number="+14155550100",
                      from_number="+14155550199", personas=[], count="1"))
    case = rows(app, m.TestCaseRow, test_run_pk=pk)[0]
    sc = rows(app, m.SimCase, test_case_pk=case.id)[0]
    # a phone probe has no transcript, so nothing judges it: completed, not passed
    assert sc.status == "completed" and sc.audio_path and not Path(sc.audio_path).is_absolute()
    assert sc.metrics["call_seconds"] > 0 and "talk_over_seconds" in sc.metrics
    url = f"/p/{b.pid}/tests/{pk}/cases/{case.id}/audio"
    page = b.c.get(f"/p/{b.pid}/tests/{pk}/cases/{case.id}").text
    assert f'src="{url}"' in page and 'class="tl-svg"' in page
    r = b.c.get(url)
    assert r.status_code == 200 and r.headers["content-type"] == "audio/wav"
    assert r.content == AUDIO.read_bytes()
    assert "media-src 'self'" in r.headers["content-security-policy"]
    # another tenant cannot reach it
    other = Browser(app).signup("eve@example.com", org="Evil")
    assert other.c.get(url).status_code == 404
    assert other.c.get(f"/p/{b.pid}/tests/{pk}/status.json").status_code == 404


def test_twilio_key_shape_is_checked_on_save(tmp_path):
    app, b = owner(tmp_path)
    r = b.post(f"/p/{b.pid}/settings/connections", {"provider": "twilio", "api_key": "nope"},
               form_page=f"/p/{b.pid}/settings")
    assert r.status_code == 400 and "ACCOUNT_SID:AUTH_TOKEN" in r.text


def test_one_call_failing_is_that_calls_result(tmp_path):
    calls = []

    def runner(job):
        calls.append(job)
        if len(calls) == 1:
            raise RuntimeError("agent unreachable")
        return CaseOutcome(seconds=12.0, verdicts=[{"criterion": "x", "verdict": "fail",
                                                    "confidence": 1.0, "evidence": "",
                                                    "explanation": ""}])
    app, b = owner(tmp_path, runner=runner)
    pk = run_pk(b.run(count="1"))
    assert calls[0].secret == "key-123" and calls[0].max_duration_s == 120.0
    assert calls[0].scenario["id"] == "barge-in-missed"
    assert calls[1].assert_pack == "pii-leak"
    by_ref = {c.ref: c for c in rows(app, m.SimCase, test_run_pk=pk)}
    assert by_ref["barge-in-missed"].status == "error"
    assert "agent unreachable" in by_ref["barge-in-missed"].error
    assert by_ref["pii-leakage-card-readback"].status == "failed"
    tr = rows(app, m.TestRun, id=pk)[0]
    assert tr.pass_rate == 0.0 and rows(app, m.SimRun, test_run_pk=pk)[0].status == "done"
    case = [c for c in rows(app, m.TestCaseRow, test_run_pk=pk) if c.case_id.startswith("barge")][0]
    assert "agent unreachable" in b.c.get(f"/p/{b.pid}/tests/{pk}/cases/{case.id}").text


def test_removed_connection_fails_the_run_before_any_call(tmp_path):
    ex = QueueOnly()
    app, b = owner(tmp_path, executor=ex)
    pk = run_pk(b.run(count="1"))
    b.post(f"/p/{b.pid}/settings/connections/vapi/delete", {}, form_page=f"/p/{b.pid}/settings")
    assert simrun.execute_run(app.state, pk) == "failed"
    sr = rows(app, m.SimRun, test_run_pk=pk)[0]
    assert "connection was removed" in sr.error
    assert {c.status for c in rows(app, m.SimCase, test_run_pk=pk)} == {"blocked"}


def test_an_error_outside_a_call_fails_the_run_instead_of_leaving_it_running(tmp_path,
                                                                             monkeypatch):
    ex = QueueOnly()
    app, b = owner(tmp_path, executor=ex)
    pk = run_pk(b.run(count="1"))

    def broken(*a, **k):
        raise RuntimeError("database went away")
    monkeypatch.setattr(usage, "add_sim_seconds", broken)
    assert simrun.execute_run(app.state, pk) == "failed"
    sr = rows(app, m.SimRun, test_run_pk=pk)[0]
    assert sr.status == "failed" and "database went away" in sr.error
    statuses = {c.status for c in rows(app, m.SimCase, test_run_pk=pk)}
    assert statuses <= set(simrun.CASE_FINISHED)
    assert b.c.get(f"/p/{b.pid}/tests/{pk}/status.json").json()["status"] == "failed"


def test_a_run_stranded_by_a_restart_is_failed_when_polled(tmp_path):
    import datetime as dt
    ex = QueueOnly()
    app, b = owner(tmp_path, executor=ex)
    pk = run_pk(b.run(count="1"))
    with app.state.sessions() as db:  # the worker claimed it, then the process died
        sr = db.get(m.SimRun, pk)
        sr.status, sr.started_at = "running", m.utcnow() - dt.timedelta(minutes=5)
        db.commit()
    assert b.c.get(f"/p/{b.pid}/tests/{pk}/status.json").json()["status"] == "running"
    with app.state.sessions() as db:
        db.get(m.SimRun, pk).started_at = m.utcnow() - dt.timedelta(hours=2)
        db.commit()
    st = b.c.get(f"/p/{b.pid}/tests/{pk}/status.json").json()
    assert st["status"] == "failed" and st["finished"] == st["n_cases"]
    assert "restarted" in rows(app, m.SimRun, test_run_pk=pk)[0].error


def test_drain_executes_every_queued_run(tmp_path):
    ex = QueueOnly()
    app, b = owner(tmp_path, executor=ex)
    first, second = run_pk(b.run(count="1")), run_pk(b.run(count="1"))
    assert simrun.drain(app.state) == 2 and simrun.drain(app.state) == 0
    assert {r.status for r in rows(app, m.SimRun)} == {"done"}
    assert {first, second} == set(ex.submitted)


# ----------------------------------------------------------------------- plans

def test_free_org_without_minutes_gets_the_402_page(tmp_path):
    app, b = owner(tmp_path, plans=True)
    with app.state.sessions() as db:
        db.add(m.SimUsage(org_id=b.org_id, project_id=b.pid, run_id="seed", seconds=3600.0))
        db.commit()
    r = b.run()
    assert r.status_code == 402
    assert "Plan limit reached" in r.text and "simulation minutes" in r.text
    assert rows(app, m.TestRun) == []
    # the form says how many minutes are left
    assert "Simulation minutes left this month: 0.0" in b.c.get(f"/p/{b.pid}/tests/new").text


def test_free_org_runs_until_its_minutes_run_out(tmp_path):
    seen = []

    def runner(job):
        seen.append(job.max_duration_s)
        return CaseOutcome(seconds=30.0)
    app, b = owner(tmp_path, plans=True, runner=runner)
    with app.state.sessions() as db:
        db.add(m.SimUsage(org_id=b.org_id, project_id=b.pid, run_id="seed", seconds=3590.0))
        db.commit()
    pk = run_pk(b.run(count="2"))
    assert len(seen) == 1 and seen[0] == pytest.approx(10.0, abs=1.0)  # capped to what is left
    cases = sorted(rows(app, m.SimCase, test_run_pk=pk), key=lambda c: c.seq)
    # the stub outcome carries no verdict: the call completed, nothing judged it
    assert [c.status for c in cases] == ["completed", "blocked", "blocked", "blocked"]
    assert simrun.NO_MINUTES in cases[1].error
    tr = rows(app, m.TestRun, id=pk)[0]
    assert tr.pass_rate == 0.0 and tr.n_pass_all == 0  # nothing judged; blocked never ran
    assert rows(app, m.SimUsage, run_id=tr.run_id)[0].seconds == 30.0


def test_paid_plan_is_not_blocked(tmp_path):
    app, b = owner(tmp_path, plans=True)
    with app.state.sessions() as db:
        db.get(m.OrgBilling, b.org_id).plan = "pro"
        db.add(m.SimUsage(org_id=b.org_id, project_id=b.pid, run_id="seed", seconds=10**6))
        db.commit()
    pk = run_pk(b.run(count="1"))
    assert {c.status for c in rows(app, m.SimCase, test_run_pk=pk)} == {"passed"}


# ----------------------------------------------------------------- permissions

def test_members_run_viewers_read(tmp_path):
    app, b = owner(tmp_path)
    pk = run_pk(b.run(count="1"))
    add_member(app, b.org_id, "member@example.com", "member")
    add_member(app, b.org_id, "viewer@example.com", "viewer")
    mem = Browser(app).login("member@example.com")
    mem.pid = b.pid
    assert mem.c.get(f"/p/{b.pid}/tests/new").status_code == 200
    assert run_pk(mem.run(count="1"))
    view = Browser(app).login("viewer@example.com")
    view.pid = b.pid
    assert view.c.get(f"/p/{b.pid}/tests/new").status_code == 403
    r = view.run(count="1")
    assert r.status_code == 403
    assert "Run test" not in view.c.get(f"/p/{b.pid}/tests").text
    assert view.c.get(f"/p/{b.pid}/tests/{pk}").status_code == 200
    assert view.c.get(f"/p/{b.pid}/tests/{pk}/status.json").status_code == 200
    with app.state.sessions() as db:
        assert db.scalar(select(func.count()).select_from(m.TestRun)) == 2


def test_owner_can_invite_a_viewer(tmp_path):
    app, b = owner(tmp_path)
    r = b.post(f"/p/{b.pid}/settings/invites", {"role": "viewer"}, form_page=f"/p/{b.pid}/settings")
    assert r.status_code == 200 and "/invite/" in r.text
    assert 'value="viewer"' in b.c.get(f"/p/{b.pid}/settings").text
    assert rows(app, m.Invite)[0].role == "viewer"
    r = b.post(f"/p/{b.pid}/settings/invites", {"role": "admin"}, form_page=f"/p/{b.pid}/settings")
    assert r.status_code == 400


def test_pushed_runs_have_no_live_status(tmp_path):
    app, b = owner(tmp_path)
    with app.state.sessions() as db:
        tr = m.TestRun(project_id=b.pid, run_id="pushed", started_at=m.utcnow(),
                       finished_at=m.utcnow(), agent_stack="vapi", agent_id="a",
                       judge_provider="ollama", judge_model="x", n_cases=0, pass_rate=0.0,
                       n_pass_all=0)
        db.add(tr)
        db.commit()
        pk = tr.id
    assert b.c.get(f"/p/{b.pid}/tests/{pk}/status.json").status_code == 404
    page = b.c.get(f"/p/{b.pid}/tests").text
    assert "pushed" in page
