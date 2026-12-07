"""hotato cloud console routes for saved scenarios, the evaluator catalogue, the
review queue and the alert-rule form: create/edit/delete, YAML import and
export, run now and on a schedule, evaluator settings, flag -> label -> fixture
download, rule add/delete, and permissions. Skips cleanly without the cloud
extra; no network."""

from __future__ import annotations

import io
import shutil
import zipfile
from pathlib import Path

import pytest

for _mod in ("fastapi", "jinja2", "argon2", "cryptography", "httpx", "multipart"):
    pytest.importorskip(_mod)
pytest.importorskip("sqlalchemy", minversion="2.0")

import re  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import select  # noqa: E402

from hotato import sim_test  # noqa: E402
from hotato.cloud import db as m  # noqa: E402
from hotato.cloud import simcases as sc  # noqa: E402
from hotato.cloud import jobs, simrun  # noqa: E402
from hotato.cloud.app import create_app  # noqa: E402
from hotato.cloud.config import Settings  # noqa: E402
from hotato.cloud.security import hash_password  # noqa: E402

SECRET = "test-secret-test-secret-test-secret"
PW = "correct horse battery"
CSRF_RE = re.compile(r'name="csrf_token" value="([0-9a-f]+)"')
AUDIO = Path(__file__).resolve().parents[1] / "src/hotato/data/audio/01-hard-interruption.example.wav"


class StubAgent(sim_test.AgentTarget):
    stack, id = "stub", "stub-agent"

    def start(self, case):
        pass

    def send(self, text):
        return sim_test.AgentReply("Your balance is ten dollars.")


def stub_phone_call(job, out_path):
    shutil.copy(AUDIO, out_path)
    return out_path


class QueueOnly(simrun.RunExecutor):
    def __init__(self):
        self.submitted = []

    def submit(self, state, run_pk):
        self.submitted.append(run_pk)


def make_app(tmp_path, *, executor=None):
    return create_app(
        Settings.from_env(secret=SECRET, database_url="sqlite://", allow_signup=True,
                          artifact_dir=str(tmp_path / "artifacts")),
        probe=lambda provider, key: (True, "ok"),    # keys are tested on save: no live vendor call
        executor=executor or simrun.InlineExecutor(),
        # The in-memory database is one connection shared by every thread, so the
        # pull job a key save starts would commit and roll back inside a request's
        # transaction. Jobs stay queued: nothing runs beside the test.
        job_runner=jobs.QueueJobRunner(),
        case_runner=sc.EngineCaseRunner(agent_factory=lambda job: StubAgent(),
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


def add_member(app, org_id, email, role):
    with app.state.sessions() as db:
        u = m.User(email=email, pw_hash=hash_password(PW))
        db.add(u)
        db.flush()
        db.add(m.Membership(org_id=org_id, user_id=u.id, role=role))
        db.commit()

CASE_YAML = """name: "Refund: damaged order"
persona: "A {{mood}} customer"
goal: "Hi, order {{order_id}} arrived damaged.\\nPlease refund it."
success_criteria:
  - "The agent confirms the order number"
forbidden: []
expected_tool_calls: [{"name": "lookup_order", "arguments": {"id": "A-1001"}}]
max_turns: 8
repeat: 1
variables: {"mood": "frustrated", "order_id": "A-1001"}
"""


def editor(**kw):
    data = {"kind": "scenario", "name": "Billing question", "persona_ref": sc.CUSTOM,
            "persona": "A calm caller", "goal": "Hello\nWhat is my balance?",
            "success_criteria": "The agent states the balance", "forbidden": "",
            "expected_tool_calls": "", "max_turns": "6", "repeat": "1", "variables": ""}
    data.update(kw)
    return data


@pytest.fixture
def owner(tmp_path):
    b = Browser(make_app(tmp_path)).signup("owner@example.com")
    b.save_key("vapi")
    return b


def create(b, **kw):
    r = b.post(f"/p/{b.pid}/scenarios/new", editor(**kw), form_page=f"/p/{b.pid}/scenarios/new")
    assert r.status_code == 303, r.text
    return r.headers["location"].split("?")[0].rsplit("/", 1)[-1]


def test_scenario_create_edit_export_delete(owner):
    b = owner
    for page in ("tests", "alerts"):
        html = b.c.get(f"/p/{b.pid}/{page}").text
        assert f"/p/{b.pid}/evaluators" in html and f"/p/{b.pid}/review" in html
    assert f'/p/{b.pid}/scenarios"' in b.c.get(f"/p/{b.pid}/tests").text
    assert "No scenarios yet" in b.c.get(f"/p/{b.pid}/scenarios").text
    sid = create(b)
    page = b.c.get(f"/p/{b.pid}/scenarios/{sid}?saved=1").text
    assert "Billing question" in page and "What is my balance?" in page
    r = b.post(f"/p/{b.pid}/scenarios/{sid}", editor(name="Billing, edited"),
               form_page=f"/p/{b.pid}/scenarios/{sid}")
    assert r.status_code == 303
    y = b.c.get(f"/p/{b.pid}/scenarios/{sid}/export.yaml")
    assert y.status_code == 200 and "billing-edited.yaml" in y.headers["content-disposition"]
    spec = sc.parse_cases_text(y.text)[0]
    assert spec["name"] == "Billing, edited" and spec["goal"] == "Hello\nWhat is my balance?"
    sim_test.parse_case(sc.case_from_spec(spec), "x")
    r = b.post(f"/p/{b.pid}/scenarios/{sid}/delete", {}, form_page=f"/p/{b.pid}/scenarios/{sid}")
    assert r.status_code == 303 and b.c.get(f"/p/{b.pid}/scenarios/{sid}").status_code == 404


def test_editor_errors_keep_the_values_and_names_stay_unique(owner):
    b = owner
    r = b.post(f"/p/{b.pid}/scenarios/new", editor(persona=""),
               form_page=f"/p/{b.pid}/scenarios/new")
    assert r.status_code == 400 and "custom persona" in r.text and "What is my balance?" in r.text
    create(b)
    r = b.post(f"/p/{b.pid}/scenarios/new", editor(), form_page=f"/p/{b.pid}/scenarios/new")
    assert r.status_code == 400 and "exists" in r.text


def test_library_entries_open_prefilled_and_bad_ones_404(owner):
    b = owner
    p = sc.personas()[0]
    page = b.c.get(f"/p/{b.pid}/scenarios/new?kind=scenario&source={p['id']}").text
    assert p["title"] in page
    probe = sc.probes()[0]
    assert b.c.get(f"/p/{b.pid}/scenarios/new?kind=redteam&source={probe['id']}").status_code == 200
    assert b.c.get(f"/p/{b.pid}/scenarios/new?source=nope").status_code == 404
    for tab in ("redteam", "personas", "import", "schedule", "bogus"):
        assert b.c.get(f"/p/{b.pid}/scenarios?tab={tab}").status_code == 200


def test_import_paste_and_upload_then_zip_export(owner):
    b = owner
    r = b.post(f"/p/{b.pid}/scenarios/import", {"cases_text": CASE_YAML},
               form_page=f"/p/{b.pid}/scenarios?tab=import")
    assert r.status_code == 303 and "imported-1" in r.headers["location"]
    csrf = b.csrf(f"/p/{b.pid}/scenarios?tab=import")
    r = b.c.post(f"/p/{b.pid}/scenarios/import", data={"csrf_token": csrf},
                 files={"cases_file": ("case.yaml", CASE_YAML.encode(), "application/yaml")})
    assert r.status_code == 303
    page = b.c.get(f"/p/{b.pid}/scenarios").text
    assert "Refund: damaged order (2)" in page, "a second import gets a fresh name"
    z = zipfile.ZipFile(io.BytesIO(b.c.get(f"/p/{b.pid}/scenarios/export.zip").content))
    names = sorted(z.namelist())
    assert names == ["scenarios/refund-damaged-order-2.yaml", "scenarios/refund-damaged-order.yaml"]
    spec = sc.parse_cases_text(z.read(names[1]).decode())[0]
    assert spec["goal"] == "Hi, order {{order_id}} arrived damaged.\nPlease refund it."
    r = b.post(f"/p/{b.pid}/scenarios/import", {"cases_text": "name: x\n"},
               form_page=f"/p/{b.pid}/scenarios?tab=import")
    assert r.status_code == 400 and 'role="alert"' in r.text


def test_run_selected_scenarios(tmp_path):
    executor = QueueOnly()
    b = Browser(make_app(tmp_path, executor=executor)).signup("o@example.com")
    b.save_key("vapi")
    sid = create(b)
    r = b.post(f"/p/{b.pid}/scenarios/run", {"target_kind": "vapi", "agent_id": "asst_1",
                                             "scenario": [sid], "max_duration_s": "60"},
               form_page=f"/p/{b.pid}/scenarios")
    assert r.status_code == 303 and executor.submitted
    run_pk = r.headers["location"].rsplit("/", 1)[-1]
    assert executor.submitted == [run_pk]
    with b.app.state.sessions() as db:
        tr = db.get(m.TestRun, run_pk)
        assert tr.n_cases == 1
        assert db.get(m.SimRun, run_pk).config["scenarios"][sid]["name"] == "Billing question"
    r = b.post(f"/p/{b.pid}/scenarios/run", {"target_kind": "vapi", "agent_id": "asst_1",
                                             "max_duration_s": "60"},
               form_page=f"/p/{b.pid}/scenarios")
    assert r.status_code == 400 and "at least one" in r.text


def test_run_executes_inline_and_the_run_page_shows_evaluators(owner):
    b = owner
    sid = create(b)
    r = b.post(f"/p/{b.pid}/scenarios/run", {"target_kind": "vapi", "agent_id": "asst_1",
                                             "scenario": [sid], "max_duration_s": "60"},
               form_page=f"/p/{b.pid}/scenarios")
    loc = r.headers["location"]
    page = b.c.get(loc).text
    assert "Billing question" in page and "Evaluators across this run" in page


def test_schedule_save_turn_off_and_drain(owner):
    b = owner
    sid = create(b)
    page = f"/p/{b.pid}/scenarios?tab=schedule"
    r = b.post(f"/p/{b.pid}/scenarios/schedule", {"cadence": "daily", "target_kind": "vapi",
                                                  "agent_id": "asst_1", "scenario": [sid],
                                                  "max_duration_s": "60"}, form_page=page)
    assert r.status_code == 303 and "schedule-saved" in r.headers["location"]
    with b.app.state.sessions() as db:
        s = db.get(m.ScenarioSchedule, b.pid)
        assert s.cadence == "daily" and s.scenario_ids == [sid]
        s.next_run_at = m.utcnow() - simrun.dt.timedelta(minutes=1)
        db.commit()
        assert db.scalar(select(m.TestRun).where(m.TestRun.project_id == b.pid)) is None
    assert simrun.drain(b.app.state) == 1
    with b.app.state.sessions() as db:
        assert db.scalar(select(m.TestRun).where(m.TestRun.project_id == b.pid)) is not None
    r = b.post(f"/p/{b.pid}/scenarios/schedule", {"cadence": "daily", "target_kind": "vapi",
                                                  "agent_id": "asst_1", "max_duration_s": "60"},
               form_page=page)
    assert r.status_code == 400
    r = b.post(f"/p/{b.pid}/scenarios/schedule", {"cadence": "off"}, form_page=page)
    assert r.status_code == 303
    with b.app.state.sessions() as db:
        assert db.get(m.ScenarioSchedule, b.pid).next_run_at is None


def test_evaluators_page_saves_settings(owner):
    b = owner
    page = b.c.get(f"/p/{b.pid}/evaluators").text
    assert "Save evaluators" in page
    r = b.post(f"/p/{b.pid}/evaluators", {"on:talk_over_s": "1", "op:talk_over_s": "<=",
                                          "th:talk_over_s": "0.4"})
    assert r.status_code == 303
    assert 'value="0.4"' in b.c.get(f"/p/{b.pid}/evaluators").text
    r = b.post(f"/p/{b.pid}/evaluators", {"th:talk_over_s": "abc"})
    assert r.status_code == 400


def _call(app, pid, *, audio=True):
    root = Path(simrun.artifact_root(app.state.settings))
    (root / "calls").mkdir(parents=True, exist_ok=True)
    shutil.copy(AUDIO, root / "calls" / "c1.wav")
    with app.state.sessions() as db:
        c = m.Call(project_id=pid, call_id="c1", stack="vapi", ts=m.utcnow(),
                   scored_at=m.utcnow(), score=0.0, alerts_fired=[],
                   audio_path="calls/c1.wav" if audio else None,
                   incidents=[{"type": "barge-in", "severity": "critical", "at_s": 2.4}],
                   timeline={"incidents": [{"type": "barge-in", "severity": "critical",
                                            "at_s": 2.4}]})
        db.add(c)
        db.commit()
        return c.id


def test_review_rule_flag_label_and_fixture_download(owner):
    b = owner
    cid = _call(b.app, b.pid)
    assert "Send to review" in b.c.get(f"/p/{b.pid}/calls/{cid}").text
    page = b.c.get(f"/p/{b.pid}/review").text
    assert "Call c1" in page and "Rule:" in page, "an enabled rule that fails flags the call"
    with b.app.state.sessions() as db:
        item = db.scalar(select(m.ReviewItem).where(m.ReviewItem.project_id == b.pid))
        iid = item.id
    r = b.post(f"/p/{b.pid}/review/{iid}", {"correct": "no", "expected": "yield",
                                           "note": "talked over", "fixture": "1"})
    assert r.status_code == 303
    page = b.c.get(f"/p/{b.pid}/review/{iid}").text
    assert "Download the fixture" in page and "Label saved" not in page
    z = b.c.get(f"/p/{b.pid}/review/{iid}/fixture.zip")
    assert z.status_code == 200
    names = zipfile.ZipFile(io.BytesIO(z.content)).namelist()
    assert any(n.startswith("scenarios/") for n in names)
    assert any(n.startswith("audio/") for n in names)
    assert "Labeled (1)" in b.c.get(f"/p/{b.pid}/review?status=done").text
    r = b.post(f"/p/{b.pid}/review/{iid}", {"correct": "maybe"})
    assert r.status_code == 400


def test_review_flag_by_hand_and_bad_source(owner):
    b = owner
    cid = _call(b.app, b.pid, audio=False)
    r = b.post(f"/p/{b.pid}/review/flag", {"source": "call", "ref_pk": cid},
               form_page=f"/p/{b.pid}/calls/{cid}")
    assert r.status_code == 303
    page = b.c.get(r.headers["location"]).text
    assert "no recording is kept" in page
    r = b.post(f"/p/{b.pid}/review/flag", {"source": "nope", "ref_pk": cid},
               form_page=f"/p/{b.pid}/review")
    assert r.status_code == 400
    r = b.post(f"/p/{b.pid}/review/flag", {"source": "case", "ref_pk": "missing"},
               form_page=f"/p/{b.pid}/review")
    assert r.status_code == 404
    assert b.c.get(f"/p/{b.pid}/review/missing").status_code == 404


def test_alert_rule_form_add_and_delete(owner):
    b = owner
    page = f"/p/{b.pid}/alerts"
    r = b.post(f"/p/{b.pid}/alerts/rules", {"kind": "metric", "metric": "talk_over_s",
                                            "op": ">", "value": "1.5", "channels": ["slack"],
                                            "cooldown_min": "10"}, form_page=page)
    assert r.status_code == 303, r.text
    r = b.post(f"/p/{b.pid}/alerts/rules", {"kind": "incident", "incident_type": "barge-in",
                                            "severity": "critical", "channels": ["email"],
                                            "window_calls": "5", "window_hits": "2"},
               form_page=page)
    assert r.status_code == 303, r.text
    with b.app.state.sessions() as db:
        rules = db.scalar(select(m.ProjectRules).where(m.ProjectRules.project_id == b.pid)).rules
    assert [x["id"] for x in rules] == ["talk-over-s", "barge-in-critical"]
    assert rules[1]["window"] == {"calls": 5, "min_hits": 2}
    r = b.post(f"/p/{b.pid}/alerts/rules", {"kind": "metric", "metric": "talk_over_s",
                                            "op": ">", "value": "x", "channels": ["slack"]},
               form_page=page)
    assert r.status_code == 400 and "number" in r.text
    r = b.post(f"/p/{b.pid}/alerts/rules", {"kind": "metric", "metric": "talk_over_s",
                                            "op": ">", "value": "1"}, form_page=page)
    assert r.status_code == 400 and "channel" in r.text
    r = b.post(f"/p/{b.pid}/alerts/rules/talk-over-s/delete", {}, form_page=page)
    assert r.status_code == 303
    with b.app.state.sessions() as db:
        rules = db.scalar(select(m.ProjectRules).where(m.ProjectRules.project_id == b.pid)).rules
    assert [x["id"] for x in rules] == ["barge-in-critical"]


def test_viewers_read_but_cannot_change_anything(owner, tmp_path):
    b = owner
    sid = create(b)
    add_member(b.app, b.org_id, "viewer@example.com", "viewer")
    v = Browser(b.app).login("viewer@example.com")
    v.pid = b.pid
    assert v.c.get(f"/p/{b.pid}/scenarios").status_code == 200
    assert v.c.get(f"/p/{b.pid}/scenarios/{sid}").status_code == 200
    assert v.c.get(f"/p/{b.pid}/scenarios/export.zip").status_code == 200
    assert v.c.get(f"/p/{b.pid}/evaluators").status_code == 200
    assert v.c.get(f"/p/{b.pid}/review").status_code == 200
    assert v.c.get(f"/p/{b.pid}/scenarios/new").status_code == 403
    csrf = v.csrf(f"/p/{b.pid}/scenarios")
    for path in (f"/p/{b.pid}/scenarios/new", f"/p/{b.pid}/scenarios/{sid}/delete",
                 f"/p/{b.pid}/scenarios/run", f"/p/{b.pid}/scenarios/schedule",
                 f"/p/{b.pid}/scenarios/import", f"/p/{b.pid}/evaluators",
                 f"/p/{b.pid}/alerts/rules", f"/p/{b.pid}/review/flag"):
        assert v.c.post(path, data={"csrf_token": csrf}).status_code == 403, path


def test_other_orgs_cannot_reach_a_scenario(owner, tmp_path):
    sid = create(owner)
    other = Browser(owner.app).signup("x@example.com", org="Other")
    assert other.c.get(f"/p/{other.pid}/scenarios/{sid}").status_code == 404
    assert other.c.get(f"/p/{owner.pid}/scenarios/{sid}").status_code in (403, 404)
