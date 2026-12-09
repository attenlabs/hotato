"""hotato cloud, Scenarios > Generate: scenarios from the agent's prompt
(offline template and a stub model on app.state), the preview -> add flow,
evaluator settings applied on add, a failed call replayed as a scenario with
PII masked, the route ordering ahead of /scenarios/{sid}, and permissions.
Skips cleanly without the cloud extra; no network."""

from __future__ import annotations

import html
import json
import re

import pytest

for _mod in ("fastapi", "jinja2", "argon2", "cryptography", "httpx", "multipart"):
    pytest.importorskip(_mod)
pytest.importorskip("sqlalchemy", minversion="2.0")

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import select  # noqa: E402

from hotato import prompt2tests as P  # noqa: E402
from hotato import sim_test  # noqa: E402
from hotato.cloud import db as m  # noqa: E402
from hotato.cloud import evaluators, simcases, simrun, turns  # noqa: E402
from hotato.cloud.app import create_app  # noqa: E402
from hotato.cloud.config import Settings  # noqa: E402
from hotato.cloud.security import hash_password  # noqa: E402

SECRET = "test-secret-test-secret-test-secret"
PW = "correct horse battery"
CSRF_RE = re.compile(r'name="csrf_token" value="([0-9a-f]+)"')
PAYLOAD_RE = re.compile(r'name="payload" value="([^"]*)"')
PROMPT = ("You are the front desk agent for a dental office. You can book, cancel or "
          "reschedule appointments. Always ask for the patient's date of birth. "
          "Never give medical advice.")
TRANSCRIPT = ("[0.0] Agent: Thanks for calling, how can I help?\n"
              "[2.4] Caller: Hi, my name is Dana Whitfield, my number is 415-555-0199.\n"
              "[5.5] Agent: Thanks Dana, one moment while I look that up for you.\n"
              "[6.1] Caller: Actually I need to cancel instead.\n")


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
        r = self.post("/login", {"email": email, "password": PW, "next": "/"},
                      form_page="/login")
        assert r.status_code == 303, r.text
        return self


def make_app(tmp_path):
    return create_app(
        Settings.from_env(secret=SECRET, database_url="sqlite://", allow_signup=True,
                          artifact_dir=str(tmp_path / "artifacts")),
        executor=simrun.InlineExecutor())


@pytest.fixture
def owner(tmp_path, monkeypatch):
    monkeypatch.delenv("HOTATO_JUDGE_PROVIDER", raising=False)
    return Browser(make_app(tmp_path)).signup("owner@example.com")


def _gen_page(b):
    return f"/p/{b.pid}/scenarios/generate"


def _preview(b, **kw):
    data = {"prompt": PROMPT, "tools": "book_appointment\ncancel_appointment",
            "knowledge": "", "max": "10"}
    data.update(kw)
    return b.post(_gen_page(b), data, form_page=_gen_page(b))


def _rows(app, pid):
    with app.state.sessions() as db:
        return db.scalars(select(m.Scenario).where(m.Scenario.project_id == pid)
                          .order_by(m.Scenario.name)).all()


def test_scenarios_page_links_to_generate(owner):
    page = owner.c.get(f"/p/{owner.pid}/scenarios").text
    assert f'href="/p/{owner.pid}/scenarios/generate"' in page
    assert "Generate from prompt" in page


def test_generate_page_is_matched_ahead_of_the_scenario_route(owner):
    r = owner.c.get(_gen_page(owner))
    assert r.status_code == 200
    assert "Generate scenarios" in r.text and "System prompt" in r.text
    r = owner.c.get(_gen_page(owner) + "?tab=replay")
    assert r.status_code == 200 and "Replay a failed call" in r.text


def test_preview_then_add_selected_scenarios_and_evaluators(owner):
    b = owner
    r = _preview(b)
    assert r.status_code == 200, r.text
    assert "10 scenarios ready to add" in r.text
    assert "offline template expansion" in r.text
    assert "Longest silence" in r.text and "&lt;= 5" in r.text
    assert not _rows(b.app, b.pid), "nothing is stored by a preview"
    payload = html.unescape(PAYLOAD_RE.search(r.text).group(1))
    items = json.loads(payload)["scenarios"]
    assert len(items) == 10
    r = b.c.post(f"/p/{b.pid}/scenarios/generate/save", data={
        "csrf_token": b.csrf(_gen_page(b)), "payload": payload,
        "pick": ["0", "1", "9", "9", "99"], "apply_evaluators": "1"})
    assert r.status_code == 303 and r.headers["location"].endswith("notice=imported-3")
    rows = _rows(b.app, b.pid)
    assert len(rows) == 3
    names = {s.name for s in rows}
    assert {items[0]["case"]["name"], items[1]["case"]["name"], items[9]["case"]["name"]} == names
    red = [s for s in rows if s.kind == "redteam"]
    assert red and red[0].persona_ref, "library probe linked on add"
    for s in rows:
        sim_test.parse_case(simcases.case_from_spec(simcases.scenario_snapshot(s)), s.name)
    with b.app.state.sessions() as db:
        evs = {e["key"]: e for e in evaluators.settings(db, b.pid)}
    assert evs["longest_silence_s"]["enabled"] and evs["longest_silence_s"]["threshold"] == 5.0
    assert evs["check:tool_call"]["enabled"]
    # adding the same set again keeps names unique
    r = b.c.post(f"/p/{b.pid}/scenarios/generate/save", data={
        "csrf_token": b.csrf(_gen_page(b)), "payload": payload, "pick": ["0"]})
    assert r.status_code == 303
    assert f"{items[0]['case']['name']} (2)" in {s.name for s in _rows(b.app, b.pid)}


def test_add_without_applying_evaluators_keeps_settings(owner):
    b = owner
    payload = html.unescape(PAYLOAD_RE.search(_preview(b).text).group(1))
    with b.app.state.sessions() as db:
        before = evaluators.settings(db, b.pid)
    r = b.c.post(f"/p/{b.pid}/scenarios/generate/save", data={
        "csrf_token": b.csrf(_gen_page(b)), "payload": payload, "pick": ["0"]})
    assert r.status_code == 303
    with b.app.state.sessions() as db:
        assert evaluators.settings(db, b.pid) == before


@pytest.mark.parametrize("data,msg", [
    ({"prompt": ""}, "Paste the agent"),
    ({"max": "0"}, "Number of scenarios is 1 to 200"),
    ({"max": "abc"}, "whole number"),
    ({"prompt": "x" * 100_001}, "100 KB"),
])
def test_preview_errors_keep_the_form(owner, data, msg):
    r = _preview(owner, **data)
    assert r.status_code == 400 and msg in html.unescape(r.text)


@pytest.mark.parametrize("data,msg", [
    ({"payload": ""}, "preview expired"),
    ({"payload": "{not json"}, "could not be read"),
    ({"payload": json.dumps({"scenarios": [{"case": {"name": "x"}}]}), "pick": "0"},
     "persona is required"),
    ({"payload": json.dumps({"scenarios": []})}, "Pick at least one"),
])
def test_save_refuses_bad_payloads(owner, data, msg):
    b = owner
    r = b.c.post(f"/p/{b.pid}/scenarios/generate/save",
                 data=dict(data, csrf_token=b.csrf(_gen_page(b))))
    assert r.status_code == 400 and msg in html.unescape(r.text)
    assert not _rows(b.app, b.pid)


class StubLLM(sim_test.LLM):
    provider, model = "stub", "stub-1"

    def chat(self, system, messages):
        return json.dumps({"scenarios": [{
            "name": "Model scenario", "kind": "scenario", "edge_case": "silence",
            "persona": "A quiet caller", "goal": "Hello?\nAre you there?",
            "success_criteria": ["The agent checks in once"]}],
            "evaluators": [{"key": "longest_silence_s", "op": "<=", "threshold": 3}]})


def test_a_model_on_app_state_writes_the_scenarios(owner):
    owner.app.state.prompt2tests_llm = StubLLM()
    r = _preview(owner)
    assert r.status_code == 200
    assert "1 scenario ready to add" in r.text and "Written by stub/stub-1" in r.text
    assert "Model scenario" in r.text and "&lt;= 3" in r.text


def _call(app, pid):
    with app.state.sessions() as db:
        c = m.Call(project_id=pid, call_id="call-77", stack="vapi", ts=m.utcnow(),
                   scored_at=m.utcnow(), score=0.0, alerts_fired=[], n_incidents=1,
                   incidents=[{"type": "barge_in", "severity": "critical", "at_s": 6.1}],
                   timeline={"caller_spans": [[2.4, 5.0], [6.1, 8.0]],
                             "agent_spans": [[0.0, 2.0], [5.5, 7.5]]})
        db.add(c)
        db.commit()
        return c.id


def test_replay_a_failed_call_creates_a_masked_scenario(owner):
    b = owner
    pk = _call(b.app, b.pid)
    page = b.c.get(_gen_page(b) + f"?tab=replay&call={pk}").text
    assert "call-77" in page and f'value="{pk}" selected' in page
    r = b.post(f"/p/{b.pid}/scenarios/generate/replay",
               {"call": pk, "transcript": TRANSCRIPT, "name": ""},
               form_page=_gen_page(b) + "?tab=replay")
    assert r.status_code == 303, r.text
    sid = r.headers["location"].split("?")[0].rsplit("/", 1)[-1]
    (row,) = _rows(b.app, b.pid)
    assert row.id == sid and row.kind == "scenario" and row.persona_ref is None
    blob = json.dumps([row.name, row.persona, row.goal, row.success_criteria, row.variables])
    assert "Dana" not in blob and "Whitfield" not in blob and "0199" not in blob
    assert row.goal.splitlines()[0] == "Hi, my name is [NAME], my number is [PHONE]."
    assert row.variables["origin"] == "replay" and row.variables["source_call"] == "call-77"
    assert row.variables["caller_turn_starts_s"] == "2.4, 6.1"
    assert any("barge in (critical) at 6.1 s" in c for c in row.success_criteria)
    editor = b.c.get(f"/p/{b.pid}/scenarios/{sid}?saved=1").text
    assert "origin=replay" in editor
    y = b.c.get(f"/p/{b.pid}/scenarios/{sid}/export.yaml").text
    assert simcases.parse_cases_text(y)[0]["variables"]["origin"] == "replay"


def test_replay_errors(owner, tmp_path):
    b = owner
    form = _gen_page(b) + "?tab=replay"
    r = b.post(f"/p/{b.pid}/scenarios/generate/replay",
               {"call": "", "transcript": "Agent: hello only"}, form_page=form)
    assert r.status_code == 400 and "no caller turns" in r.text
    r = b.post(f"/p/{b.pid}/scenarios/generate/replay",
               {"call": "nope", "transcript": TRANSCRIPT}, form_page=form)
    assert r.status_code == 400 and "Pick a call from this project" in r.text
    other = Browser(b.app).signup("x@example.com", org="Other")
    pk = _call(b.app, other.pid)
    r = b.post(f"/p/{b.pid}/scenarios/generate/replay",
               {"call": pk, "transcript": TRANSCRIPT}, form_page=form)
    assert r.status_code == 400
    assert not _rows(b.app, b.pid)


def test_viewers_cannot_generate(owner):
    b = owner
    with b.app.state.sessions() as db:
        u = m.User(email="viewer@example.com", pw_hash=hash_password(PW))
        db.add(u)
        db.flush()
        db.add(m.Membership(org_id=b.org_id, user_id=u.id, role="viewer"))
        db.commit()
    v = Browser(b.app).login("viewer@example.com")
    assert v.c.get(_gen_page(b)).status_code == 403
    csrf = v.csrf(f"/p/{b.pid}/scenarios")
    for path in ("", "/save", "/replay"):
        assert v.c.post(_gen_page(b) + path, data={"csrf_token": csrf}).status_code == 403


def test_core_constants_match_the_console():
    assert P.DEAD_AIR_S == turns.DEAD_AIR_S
    assert P.REDTEAM_MARK == simcases.REDTEAM_MARK
    assert P.MAX_CASES == simcases.MAX_IMPORT
    assert P.MAX_SCRIPT_LINES == simcases.MAX_SCRIPT_LINES
    assert set(P.catalogue_keys()) <= set(evaluators.by_key())
    assert set(P._METRIC_KEYS) == {e["key"] for e in evaluators.METRICS}
    assert set(P._CHECK_KEYS) == {c["key"] for c in evaluators.CHECKS}


def test_forged_payload_thresholds_are_ignored_not_fatal(owner):
    b = owner
    payload = html.unescape(PAYLOAD_RE.search(_preview(b).text).group(1))
    doc = json.loads(payload)
    doc["evaluators"] = [{"key": "talk_over_s", "threshold": "abc"},
                         {"key": "longest_silence_s", "threshold": [1]},
                         {"key": "duration_s", "op": ["<"], "threshold": float("inf")}]
    r = b.c.post(f"/p/{b.pid}/scenarios/generate/save", data={
        "csrf_token": b.csrf(_gen_page(b)), "payload": json.dumps(doc), "pick": "0",
        "apply_evaluators": "1"})
    assert r.status_code == 303
    with b.app.state.sessions() as db:
        evs = {e["key"]: e for e in evaluators.settings(db, b.pid)}
    assert evs["talk_over_s"]["enabled"] and evs["talk_over_s"]["threshold"] is None
    assert evs["duration_s"]["threshold"] is None and evs["duration_s"]["op"] == "<="
