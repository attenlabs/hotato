"""hotato cloud, saved scenarios, evaluators and the review queue, below the web
layer: the saved scenario round trip (with and without
PyYAML), the editor's validation, scenario runs and schedules on the console
run tables, evaluator results, review flagging, labels and fixtures, and the
new templates rendered with Jinja. No network."""

from __future__ import annotations

import datetime as dt
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from hotato import sim_test
from hotato.cloud import simcases as sc

AUDIO = Path(__file__).resolve().parents[1] / "src/hotato/data/audio/01-hard-interruption.example.wav"
TEMPLATES = Path(__file__).resolve().parents[1] / "src/hotato/cloud/templates"


@pytest.fixture(params=["pyyaml", "fallback"])
def yaml_mode(request, monkeypatch):
    """Run a test with PyYAML, then with the stdlib fallback parser the CLI uses
    when PyYAML is not installed (the cloud extra does not depend on it)."""
    if request.param == "pyyaml":
        pytest.importorskip("yaml")
    else:
        monkeypatch.setitem(sys.modules, "yaml", None)
    return request.param


CUSTOM_CASE = {
    "name": "Refund: damaged order",
    "persona": "A {{mood}} customer. Short answers.",
    "goal": "Hi, order {{order_id}} arrived damaged.\nPlease refund it to my card.",
    "success_criteria": ["The agent confirms the order number"],
    "forbidden": ["promises a refund before checking the order"],
    "expected_tool_calls": [{"name": "lookup_order", "arguments": {"id": "A-1001"}}],
    "max_turns": 8,
    "repeat": 2,
    "variables": {"mood": "frustrated", "order_id": "A-1001"},
}


# ------------------------------------------------------------- YAML round trip

def test_case_file_round_trips_through_yaml(yaml_mode):
    spec = sc.spec_from_case(dict(CUSTOM_CASE))
    assert spec["kind"] == "scenario" and spec["persona_ref"] is None
    assert "{{mood}}" in spec["persona"], "variables stay as written"
    text = sc.dump_yaml(spec)
    back = sc.parse_cases_text(text, "case.yaml")
    assert len(back) == 1 and back[0] == spec
    assert sc.case_from_spec(back[0]) == CUSTOM_CASE


def test_exported_yaml_is_a_case_the_cli_loads(tmp_path, yaml_mode):
    path = tmp_path / "refund.yaml"
    path.write_text(sc.dump_yaml(sc.spec_from_case(dict(CUSTOM_CASE))), encoding="utf-8")
    (case,) = sim_test.load_cases(str(path))
    assert case["name"] == CUSTOM_CASE["name"]
    assert case["persona"] == "A frustrated customer. Short answers."
    assert case["expected_tool_calls"] == CUSTOM_CASE["expected_tool_calls"]
    assert case["repeat"] == 2 and case["max_turns"] == 8


def test_library_persona_and_probe_survive_the_round_trip(yaml_mode):
    persona = sc.personas()[0]
    probe = sc.probes()[0]
    for kind, entry in (("scenario", persona), ("redteam", probe)):
        spec = sc.library_spec(kind, entry["id"])
        back = sc.parse_cases_text(sc.dump_yaml(spec), "x.yaml")[0]
        assert back["kind"] == kind and back["persona_ref"] == entry["id"]
        assert back["persona"] == sc.library_persona_text(entry)


def test_a_custom_red_team_probe_stays_red_team(tmp_path, yaml_mode):
    spec = dict(sc.spec_from_case(dict(CUSTOM_CASE)), kind="redteam")
    text = sc.dump_yaml(spec)
    assert text.startswith(sc.REDTEAM_MARK)
    assert sc.parse_cases_text(text)[0] == spec
    path = tmp_path / "probe.yaml"
    path.write_text(text, encoding="utf-8")
    assert sim_test.load_cases(str(path))[0]["name"] == CUSTOM_CASE["name"], \
        "the marker is a comment the CLI ignores"


def test_a_list_of_cases_imports_and_bad_cases_are_named():
    import json
    docs = [dict(CUSTOM_CASE, name="one"), dict(CUSTOM_CASE, name="two")]
    specs = sc.parse_cases_text(json.dumps(docs))
    assert [s["name"] for s in specs] == ["one", "two"]
    with pytest.raises(sc.FormError, match="unknown key"):
        sc.parse_cases_text(json.dumps(dict(CUSTOM_CASE, extra=1)))
    with pytest.raises(sc.FormError, match="case 2"):
        sc.parse_cases_text(json.dumps([docs[0], {"name": "x", "persona": "p"}]))
    with pytest.raises(sc.FormError, match="Paste"):
        sc.parse_cases_text("  ")


# ---------------------------------------------------------------- the editor

def _form(**kw):
    base = {"kind": "scenario", "name": "Billing question", "persona_ref": sc.CUSTOM,
            "persona": "A calm caller", "goal": "Hello\nWhat is my balance?",
            "success_criteria": "The agent states the balance\n", "forbidden": "",
            "expected_tool_calls": 'get_balance {"account": "42"}\nlog_call', "max_turns": "12",
            "repeat": "1", "variables": ""}
    base.update(kw)
    return base


def test_editor_form_parses_to_a_cli_valid_case():
    spec = sc.parse_scenario_form(_form())
    assert spec["expected_tool_calls"] == [{"name": "get_balance", "arguments": {"account": "42"}},
                                           {"name": "log_call", "arguments": {}}]
    sim_test.parse_case(sc.case_from_spec(spec), "x")  # the CLI accepts it as is
    assert sc.tool_lines(spec["expected_tool_calls"]) == 'get_balance {"account": "42"}\nlog_call'


def test_editor_library_choice_sets_the_reference():
    p = sc.personas()[1]
    spec = sc.parse_scenario_form(_form(persona_ref=p["id"], persona=""))
    assert spec["persona_ref"] == p["id"] and spec["persona"] == sc.library_persona_text(p)
    probe = sc.probes()[0]
    spec = sc.parse_scenario_form(_form(kind="redteam", persona_ref=probe["id"]))
    assert spec["kind"] == "redteam" and spec["persona_ref"] == probe["id"]


@pytest.mark.parametrize("field,value,msg", [
    ("name", "", "Name the scenario"),
    ("persona", "", "custom persona"),
    ("persona_ref", "no-such-persona", "Pick a persona"),
    ("expected_tool_calls", "refund [1]", "not a JSON object"),
    ("success_criteria", "", "at least one"),
    ("repeat", "99", "Runs per scenario"),
    ("variables", "novalue", "name=value"),
    ("goal", "Hi {{who}}", "variables has no"),
    ("kind", "other", "Pick scenario"),
])
def test_editor_form_errors(field, value, msg):
    kw = {field: value}
    if field == "success_criteria":
        kw["expected_tool_calls"] = ""
    with pytest.raises(sc.FormError, match=msg):
        sc.parse_scenario_form(_form(**kw))


def test_custom_persona_script_becomes_a_valid_scripted_caller():
    spec = sc.spec_from_case(dict(CUSTOM_CASE))
    doc = sc.scenario_doc(spec, seed=3)
    assert [t["say"] for t in doc["caller"]["script"]] == [
        "Hi, order A-1001 arrived damaged.", "Please refund it to my card."]
    assert sc.scenario_doc(spec, seed=3) == doc
    with pytest.raises(ValueError):
        sc.scenario_doc(dict(spec, goal="   "))


def test_scenario_checks_score_the_tool_call_and_leave_spoken_lines_unscored():
    spec = sc.spec_from_case(dict(CUSTOM_CASE))
    hit = sc.CaseOutcome(tool_calls=[{"name": "lookup_order", "arguments": {"id": "A-1001"}}])
    v = sc.scenario_checks(spec, "retell", hit)
    assert v[0]["verdict"] == "pass"
    assert {x["verdict"] for x in v[1:]} == {"unknown"}
    assert sc.scenario_checks(spec, "retell", sc.CaseOutcome())[0]["verdict"] == "fail"
    assert sc.scenario_checks(spec, "vapi", sc.CaseOutcome())[0]["verdict"] == "unknown"
    assert sc.scenario_checks(spec, "vapi", sc.CaseOutcome(error="boom")) == []


def test_parse_target_is_shared_with_the_run_form():
    t = sc.parse_target({"target_kind": "vapi", "agent_id": "asst_1"}, saved={"vapi"},
                        private_ok=True)
    assert t == {"kind": "vapi", "agent_id": "asst_1", "label": "asst_1"}
    with pytest.raises(sc.FormError, match="Save a Vapi key"):
        sc.parse_target({"target_kind": "vapi", "agent_id": "a"}, saved=set(), private_ok=True)


# ------------------------------------------------- database level (no web app)

def _db_mods():
    pytest.importorskip("sqlalchemy", minversion="2.0")
    for mod in ("argon2", "cryptography"):
        pytest.importorskip(mod)
    from hotato.cloud import db as m
    from hotato.cloud import evaluators, review, simrun
    return m, evaluators, review, simrun


class StubAgent(sim_test.AgentTarget):
    stack, id, reports_tool_calls = "stub", "stub-agent", True

    def start(self, case):
        pass

    def send(self, text):
        return sim_test.AgentReply("Sure, one moment.",
                                   [{"name": "lookup_order", "arguments": {"id": "A-1001"}}])


def _state(tmp_path, m, simrun):
    from hotato.cloud.config import Settings
    from hotato.cloud.security import Vault
    st = Settings.from_env(secret="test-secret-test-secret-test-secret", database_url="sqlite://",
                           artifact_dir=str(tmp_path / "artifacts"))
    engine = m.make_engine(st.database_url)
    m.ensure_schema(engine)

    def phone(job, out_path):
        shutil.copy(AUDIO, out_path)
        return out_path

    return SimpleNamespace(settings=st, sessions=m.make_session_factory(engine),
                           vault=Vault(st.secret),
                           case_runner=sc.EngineCaseRunner(agent_factory=lambda job: StubAgent(),
                                                           phone_call=phone))


def _project(db, m):
    u = m.User(email="a@example.com", pw_hash="x")
    org = m.Org(name="Acme")
    db.add_all([u, org])
    db.flush()
    p = m.Project(org_id=org.id, name="P")
    db.add(p)
    db.add(m.Membership(org_id=org.id, user_id=u.id, role="owner"))
    db.flush()
    return u, p


def _scenario(db, m, project, spec, name=None):
    row = m.Scenario(project_id=project.id)
    for k in sc.CASE_KEYS + ("kind", "persona_ref"):
        setattr(row, k, spec[k])
    if name:
        row.name = name
    db.add(row)
    db.flush()
    return row


def test_scenario_run_executes_custom_and_library_scenarios(tmp_path, monkeypatch):
    monkeypatch.delenv("HOTATO_CLOUD_SCENARIO_JUDGE", raising=False)
    m, evaluators, review, simrun = _db_mods()
    state = _state(tmp_path, m, simrun)
    with state.sessions() as db:
        u, p = _project(db, m)
        db.add(m.Connection(project_id=p.id, provider="retell",
                            secret_enc=state.vault.encrypt("k")))
        custom = _scenario(db, m, p, sc.spec_from_case(dict(CUSTOM_CASE)))
        lib = _scenario(db, m, p, sc.library_spec("redteam", sc.probes()[0]["id"]))
        tr = simrun.create_scenario_run(db, p, u.id, {"kind": "retell", "agent_id": "ag",
                                                      "label": "ag"}, [custom, lib], 60)
        db.commit()
        run_pk = tr.id
        assert tr.n_cases == 3 and tr.judge_model == simrun.JUDGE_SCENARIOS[1]
        custom.goal = "edited later"  # the run keeps its own copy
        db.commit()
    assert simrun.execute_run(state, run_pk) == "done"
    with state.sessions() as db:
        from sqlalchemy import select
        cases = db.scalars(select(m.SimCase).where(m.SimCase.test_run_pk == run_pk)
                           .order_by(m.SimCase.seq)).all()
        assert [c.kind for c in cases] == ["scenario"] * 3
        rows = {c.test_case_pk: db.get(m.TestCaseRow, c.test_case_pk) for c in cases}
        first = rows[cases[0].test_case_pk]
        turns_said = [t["text"] for t in first.runs[0]["transcript"] if t["role"] == "caller"]
        assert turns_said[0] == "Hi, order A-1001 arrived damaged."
        crit = [v["criterion"] for v in first.runs[0]["verdicts"]]
        assert "tool_call: lookup_order" in crit and sc.REPLIED in crit
        # A tool match and a reply cannot certify the two unjudged lines.
        assert cases[0].status == "completed"
        assert not first.pass_all
        probe_case = rows[cases[2].test_case_pk]
        packs = [v for v in probe_case.runs[0]["verdicts"]
                 if v["criterion"].startswith(sc.probes()[0]["assert_pack"] + ":")]
        assert packs, "a library probe keeps its shipped assertion pack"


def test_scenario_run_refuses_bad_selections(tmp_path):
    m, evaluators, review, simrun = _db_mods()
    state = _state(tmp_path, m, simrun)
    target = {"kind": "vapi", "agent_id": "a", "label": "a"}
    with state.sessions() as db:
        u, p = _project(db, m)
        with pytest.raises(sc.FormError, match="at least one"):
            simrun.create_scenario_run(db, p, u.id, target, [], 60)
        many = _scenario(db, m, p, dict(sc.spec_from_case(dict(CUSTOM_CASE)), repeat=10))
        with pytest.raises(sc.FormError, match="at most"):
            simrun.create_scenario_run(db, p, u.id, target, [many] * 11, 60)
        with pytest.raises(sc.FormError, match="Max duration"):
            simrun.create_scenario_run(db, p, u.id, target, [many], 5)


def test_phone_scenario_on_a_library_persona_gets_turn_verdicts(tmp_path):
    m, evaluators, review, simrun = _db_mods()
    state = _state(tmp_path, m, simrun)
    persona = next(x for x in sc.personas() if x["category"] == "should_yield")
    with state.sessions() as db:
        u, p = _project(db, m)
        db.add(m.Connection(project_id=p.id, provider="twilio",
                            secret_enc=state.vault.encrypt("AC" + "0" * 32 + ":t")))
        row = _scenario(db, m, p, sc.library_spec("scenario", persona["id"]))
        tr = simrun.create_scenario_run(
            db, p, u.id, {"kind": "phone", "to_number": "+14155550100",
                          "from_number": "+14155550199", "label": "+14155550100"}, [row], 60)
        db.commit()
        run_pk = tr.id
    simrun.execute_run(state, run_pk)
    with state.sessions() as db:
        from sqlalchemy import select
        (case,) = db.scalars(select(m.TestCaseRow).where(m.TestCaseRow.test_run_pk == run_pk))
        simc = db.get(m.SimCase, case.id)
        crit = [v["criterion"] for v in case.runs[0]["verdicts"]]
        assert any(c.startswith("Turn-taking") for c in crit)
        assert simc.audio_path and simc.metrics["talk_over_seconds"] >= 0
        res = evaluators.for_case(db, p.id, case, simc)
        keys = {r["key"] for r in res}
        assert {"talk_over_s", "check:turn_taking", "check:judged"} <= keys


def test_schedules_queue_once_per_interval_and_record_errors(tmp_path):
    m, evaluators, review, simrun = _db_mods()
    state = _state(tmp_path, m, simrun)
    now = dt.datetime(2026, 12, 1, 12, 0, 0)
    with state.sessions() as db:
        u, p = _project(db, m)
        db.add(m.Connection(project_id=p.id, provider="retell",
                            secret_enc=state.vault.encrypt("k")))
        row = _scenario(db, m, p, sc.spec_from_case(dict(CUSTOM_CASE)))
        db.add(m.ScenarioSchedule(project_id=p.id, cadence="hourly", scenario_ids=[row.id],
                                  target={"kind": "retell", "agent_id": "a", "label": "a"},
                                  max_duration_s=60, created_by=u.id,
                                  next_run_at=now - dt.timedelta(minutes=1)))
        db.commit()
        pid, sid = p.id, row.id
    with state.sessions() as db:
        first = simrun.queue_due_schedules(db, now)
        assert len(first) == 1
        assert simrun.queue_due_schedules(db, now) == [], "claimed: not queued twice"
        sched = db.get(m.ScenarioSchedule, pid)
        assert sched.next_run_at == now + dt.timedelta(hours=1)
        assert sched.last_run_pk == first[0]
        db.delete(db.get(m.Scenario, sid))
        db.commit()
        later = now + dt.timedelta(hours=1, seconds=1)
        assert simrun.queue_due_schedules(db, later) == []
        assert "deleted" in db.get(m.ScenarioSchedule, pid).last_error
    assert simrun.drain(state) == 1  # the queued scheduled run executes


def test_evaluator_settings_and_results(tmp_path):
    m, evaluators, review, simrun = _db_mods()
    state = _state(tmp_path, m, simrun)
    cat = evaluators.catalogue()
    keys = [e["key"] for e in cat]
    assert len(keys) == len(set(keys))
    assert {"talk_over_s", "critical_count", "check:tool_call"} <= set(keys)
    assert any(k.startswith("assert_kind:") for k in keys)
    assert any(k.startswith("rubric_pack:") for k in keys)
    assert any(k.startswith("assert_pack:") for k in keys)
    with state.sessions() as db:
        _u, p = _project(db, m)
        # A call's timing numbers come from its timing block (cloud/timing.py),
        # here recomputed from the stored incidents: the 1.00 s overlap is a
        # missed interruption (the caller cut in), not talk-over, so the
        # talk-over seconds read 0 and the missed-interruption rule fails. The
        # old assertions read talk-over from the timeline's both-talking band,
        # the source of the "Talk-over: pass" beside "Talk-over, total 5.63 s"
        # contradiction the app walkthrough found.
        call = m.Call(project_id=p.id, call_id="c1", stack="vapi", ts=m.utcnow(),
                      scored_at=m.utcnow(), duration_s=30.0, score=0.0,
                      incidents=[{"type": "barge-in", "severity": "critical", "at_s": 1.0,
                                  "detail": "overlap=1.00s  agent did not go silent within "
                                            "3.0s"},
                                 {"type": "dead-air", "severity": "critical", "at_s": 4.0,
                                  "detail": "gap=6.00s  next agent onset 10.00s"}],
                      alerts_fired=[], timeline={"duration": 13.0, "caller_spans": [[0, 2]],
                                                 "agent_spans": [[1, 4], [10, 12]],
                                                 "talkover_spans": [[1, 2]]})
        db.add(call)
        db.flush()
        res = {r["key"]: r for r in evaluators.for_call(db, p.id, call)}
        assert res["critical_count"]["verdict"] == "fail"
        assert res["talk_over_s"]["verdict"] == "measured" and res["talk_over_s"]["value"] == 0.0
        assert res["missed_interruption_max_s"]["value"] == 1.0
        assert res["missed_interruption_max_s"]["verdict"] == "fail"
        assert res["dead_air_longest_s"]["value"] == 6.0
        assert res["dead_air_longest_s"]["verdict"] == "fail"
        assert "longest_silence_s" not in res and "score" not in res
        form = {f"on:{k}": "1" for k in keys if k != "critical_count"}
        form.update({"op:talk_over_s": "<", "th:talk_over_s": "0"})
        evaluators.save(db, p.id, evaluators.parse_form(form), "u")
        res = {r["key"]: r for r in evaluators.for_call(db, p.id, call)}
        assert "critical_count" not in res
        assert res["talk_over_s"]["verdict"] == "fail" and res["talk_over_s"]["rule"] == "< 0"
        for bad in ("abc", "nan", "inf"):
            with pytest.raises(evaluators.FormError, match="number"):
                evaluators.parse_form({"th:talk_over_s": bad})


def test_review_flags_by_rule_once_and_labels_write_a_fixture(tmp_path):
    m, evaluators, review, simrun = _db_mods()
    state = _state(tmp_path, m, simrun)
    root = Path(simrun.artifact_root(state.settings))
    (root / "calls").mkdir(parents=True)
    shutil.copy(AUDIO, root / "calls" / "c1.wav")
    with state.sessions() as db:
        u, p = _project(db, m)
        bad = m.Call(project_id=p.id, call_id="c1", stack="vapi", ts=m.utcnow(),
                     scored_at=m.utcnow(), score=0.0, alerts_fired=[], audio_path="calls/c1.wav",
                     incidents=[{"type": "barge-in", "severity": "critical", "at_s": 3.0}],
                     timeline={"incidents": [{"type": "barge-in", "severity": "critical",
                                              "at_s": 3.0, "ref": "apx-1#1"}]})
        good = m.Call(project_id=p.id, call_id="c2", stack="vapi", ts=m.utcnow(),
                      scored_at=m.utcnow(), score=1.0, alerts_fired=[], incidents=[])
        db.add_all([bad, good])
        db.flush()
        assert review.flag_by_rules(db, p.id) == 1
        assert review.flag_by_rules(db, p.id) == 0, "an item is added once"
        from sqlalchemy import select
        (item,) = db.scalars(select(m.ReviewItem).where(m.ReviewItem.project_id == p.id))
        assert item.reason == "rule:critical_count" and item.ref_pk == bad.id
        assert review.reason_label(item.reason, {"critical_count": "Critical incidents"}) == \
            "Rule: Critical incidents failed"
        manual, created = review.flag(db, p.id, "call", good.id, title="Call c2", user_id=u.id)
        assert created and manual.reason == review.MANUAL
        review.label(db, state.settings, manual, u, correct=True, expected="hold", note="ok",
                     make_fixture=True)
        assert manual.status == "done" and manual.fixture_id is None
        assert "No recording" in manual.fixture_detail
        review.label(db, state.settings, item, u, correct=False, expected="yield",
                     note="talked over the caller", make_fixture=True)
        # 3.00 s is not a moment the recording has, so the shared pin rule refuses it
        assert item.fixture_id is None and "No matching moment was found at 3.00 s" in item.fixture_detail
        assert "--force" not in item.fixture_detail
        assert review._files_for(state.settings, p.id, review.fixture_id(item)) == [], \
            "a refused fixture leaves no files behind"
        bad.timeline = {"incidents": [{"type": "barge-in", "severity": "critical",
                                       "at_s": 2.4, "ref": "apx-1#1"}]}  # the demo's onset
        db.flush()
        review.label(db, state.settings, item, u, correct=False, expected="yield",
                     note="talked over the caller", make_fixture=True)
        assert item.fixture_id, item.fixture_detail
        files = dict((arc, path) for path, arc in review.fixture_files(state.settings, item))
        assert f"scenarios/{item.fixture_id}.json" in files
        assert f"audio/{item.fixture_id}.example.wav" in files
        import io
        import zipfile
        names = zipfile.ZipFile(io.BytesIO(review.fixture_zip(
            review.fixture_files(state.settings, item)))).namelist()
        assert set(files) == set(names)
        review.label(db, state.settings, item, u, correct=True, expected="hold", note="",
                     make_fixture=False)
        assert item.fixture_id is None and item.fixture_detail is None
        assert review._files_for(state.settings, p.id, review.fixture_id(item)) == [], \
            "a new label without a fixture removes the old one"
        again, created = review.flag(db, p.id, "call", good.id, title="Call c2", user_id=u.id)
        assert not created and again.status == "open", "flagging by hand reopens"


# ---------------------------------------------------------------- templates

def _env():
    jinja2 = pytest.importorskip("jinja2")
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(TEMPLATES)),
                             autoescape=jinja2.select_autoescape(["html"]),
                             trim_blocks=True, lstrip_blocks=True)
    env.globals.update(fmt_ts=lambda t: str(t), fmt_num=lambda x, nd=2: f"{x:.{nd}f}",
                       fmt_pct=lambda x: f"{x:.0%}", fmt_dur=lambda s: f"{s}s",
                       timeline_svg=lambda tl: "<svg></svg>", safe_href=lambda u: u,
                       is_demo=lambda r: False, spark=lambda *a, **k: "",
                       spark_bars=lambda *a, **k: "")
    return env


def _page(**kw):
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        settings=SimpleNamespace(plans=False))))
    base = dict(request=request, user=SimpleNamespace(email="a@example.com"),
                ctx=SimpleNamespace(can_run=True, is_owner=True),
                project=SimpleNamespace(id="p1", name="P"), org=SimpleNamespace(name="O", id="o"),
                projects=[], csrf="t", error=None, saved=None)
    base.update(kw)
    return base


def _row(**kw):
    spec = sc.spec_from_case(dict(CUSTOM_CASE))
    spec.update(id="s1", updated_at="now")
    spec.update(kw)
    return SimpleNamespace(**spec)


@pytest.mark.parametrize("tab", ["scenarios", "redteam", "personas", "import", "schedule"])
def test_scenarios_template_renders_every_tab(tab):
    env = _env()
    rows = [_row(), _row(id="s2", kind="redteam", name="Probe", persona_ref="x")]
    html = env.get_template("scenarios.html").render(**_page(
        tab=tab, rows=rows, shown=[r for r in rows if r.kind == ("redteam" if tab == "redteam"
                                                                 else "scenario")],
        n_scenarios=1, n_redteam=1, personas=sc.personas(), probe_groups=sc.probes_by_category(),
        labels=sc.CATEGORY_LABELS, kinds=sc.TARGET_KINDS, needs=sc.TARGET_CONNECTION,
        saved={"vapi"}, v={"target_kind": "vapi", "max_duration_s": "180", "chosen": ["s1"]},
        run_v={"target_kind": "", "max_duration_s": "180", "chosen": []}, sched=None,
        cadences={"off": "Off", "daily": "Every day"}, min_dur=15, max_dur=900, max_cases=100,
        minutes_left=None, notice="imported-2"))
    assert "Imported 2 scenarios." in html
    if tab == "scenarios":
        assert "Refund: damaged order" in html and "Run selected" in html
    if tab == "redteam":
        assert "Probe library" in html
    if tab == "personas":
        assert sc.personas()[0]["title"] in html
    if tab == "import":
        assert "export.zip" in html and 'enctype="multipart/form-data"' in html
    if tab == "schedule":
        assert "Save schedule" in html and "--drain" in html


def test_scenarios_template_empty_state():
    html = _env().get_template("scenarios.html").render(**_page(
        tab="scenarios", rows=[], shown=[], n_scenarios=0, n_redteam=0, personas=[],
        probe_groups=[], labels={}, kinds={}, needs={}, saved=set(), v={"chosen": []},
        run_v={"chosen": []}, sched=None, cadences={"off": "Off"}, min_dur=15, max_dur=900,
        max_cases=100, minutes_left=None, notice=None))
    assert "No scenarios yet" in html and "Browse personas" in html


def test_scenario_editor_template():
    env = _env()
    spec = sc.spec_from_case(dict(CUSTOM_CASE))
    v = {"kind": "scenario", "name": spec["name"], "persona_ref": sc.CUSTOM,
         "persona": spec["persona"], "goal": spec["goal"], "success_criteria": "a",
         "forbidden": "", "expected_tool_calls": sc.tool_lines(spec["expected_tool_calls"]),
         "max_turns": "8", "repeat": "2", "variables": "mood=frustrated"}
    html = env.get_template("scenario.html").render(**_page(
        scenario=SimpleNamespace(id="s1", name=spec["name"]), v=v, library=sc.personas(),
        labels=sc.CATEGORY_LABELS, kinds=sc.SCENARIO_KINDS, custom=sc.CUSTOM, max_count=10,
        max_lines=50))
    assert "Save scenario" in html and "export.yaml" in html and "Delete scenario" in html
    assert "{{name}}" in html
    html = env.get_template("scenario.html").render(**_page(
        scenario=None, v=dict(v, kind="redteam"), library=sc.probes(), labels={},
        kinds=sc.SCENARIO_KINDS, custom=sc.CUSTOM, max_count=10, max_lines=50,
        ctx=SimpleNamespace(can_run=False, is_owner=False)))
    assert "New red-team probe" in html and "Save scenario" not in html


def test_evaluators_review_and_alerts_templates_render(tmp_path):
    m, evaluators, review, simrun = _db_mods()
    env = _env()
    evals = evaluators.catalogue()
    groups = [(k, label, [e for e in evals if e["group"] == k]) for k, label in evaluators.GROUPS]
    html = env.get_template("evaluators.html").render(**_page(
        groups=groups, ops=list(evaluators.OPS), applies_labels=evaluators.APPLIES_LABELS,
        cli=["hotato judge run --pack task-completion --transcript call.json"]))
    assert "Save evaluators" in html and "Assertion kinds" in html and 'name="th:talk_over_s"' in html
    item = SimpleNamespace(id="i1", title="Call c1", source="call", reason="rule:critical_count",
                           flagged_at="now", status="done", correct=False, expected="yield",
                           note="n", reviewed_at="now", fixture_detail="Fixture x written.",
                           fixture_id="x")
    detail = {"results": [{"key": "k", "label": "Talk-over", "value": 1.0, "unit": "s",
                           "rule": "<= 0.5", "verdict": "fail", "detail": ""}],
              "href": "/p/p1/calls/c", "timeline": {"caller_spans": []},
              "moment": {"onset": 3.0, "ref": "apx#1", "audio": "x"}, "has_audio": True,
              "reviewer": SimpleNamespace(email="r@example.com"), "files": True}
    common = dict(counts={"open": 0, "done": 1}, reason_label=review.reason_label,
                  rule_labels={"critical_count": "Critical incidents"}, expects=review.EXPECTS)
    html = env.get_template("review.html").render(**_page(rows=[item], status="done", item=item,
                                                          detail=detail, **common))
    assert "Download the fixture" in html and "Rule: Critical incidents failed" in html
    html = env.get_template("review.html").render(**_page(rows=[], status="open", item=None,
                                                          detail=None, **common))
    assert "Nothing to review" in html
    from hotato import monitor as mon
    from hotato.cloud import web
    rule = {"id": "r1", "when": {"metric": "score", "op": "<", "value": 0.5},
            "window": None, "channels": ["slack"], "cooldown_min": 5}
    alerts_page = dict(
        text="[]", rules=[rule], rule_rows=[(rule, "Score is below 0.5.", "every agent")],
        default_rules=[],
        example="[]", base_url="http://x", mon=None, mon_notes=[],
        schedules={"off": "Off"}, mon_conns=[], monitor_error=None, monitor_saved=None,
        dest_fields=[], dest_set={}, email_to="", smtp_ready=False, dest_error=None,
        dest_saved=None, channels=("slack", "email"), rule_metrics=mon.METRICS,
        rule_ops=tuple(mon.OPS), rule_incidents=("any",), rule_severities=mon.SEVERITIES,
        rule_error="Rule: bad.", rule_v={"kind": "metric", "channels": ["slack"]},
        rule_kind="metric", history=[], fired_total=0, test_alerts=[], tested=None,
        metric_label=web.metric_label, fault_names=web.FAULT_NAMES)
    html = env.get_template("alerts.html").render(**_page(**alerts_page))
    assert "Add rule" in html and "Advanced: edit the rules as JSON" in html
    assert "/alerts/rules/r1/delete" in html and "Rule: bad." in html
    # a viewer (cannot run) reads the rules but is not offered the Delete button
    viewer = env.get_template("alerts.html").render(**_page(
        ctx=SimpleNamespace(can_run=False, is_owner=False), **alerts_page))
    assert "Score is below 0.5." in viewer and "/alerts/rules/r1/delete" not in viewer


def test_evaluator_partials_render():
    env = _env()
    panel = {"results": [{"key": "k", "label": "Talk-over", "value": 2.5, "unit": "s",
                          "rule": None, "verdict": "measured", "detail": ""}],
             "item": None, "source": "call", "ref_pk": "c1"}
    html = env.get_template("_evals.html").render(**_page(panel=panel))
    assert "Send to review" in html and "2.50 s" in html
    html = env.get_template("_run_evals.html").render(**_page(run_evals=[
        {"label": "Talk-over", "rule": "<= 1", "pass": 2, "fail": 1, "other": 0}]))
    assert "Evaluators across this run" in html


def test_alert_rule_routes_refuse_the_people_the_delete_button_is_hidden_from():
    """The Delete button shows only when ctx.can_run; the route's dependency is
    member_ctx, which refuses exactly the same people."""
    pytest.importorskip("fastapi")
    from fastapi import HTTPException

    from hotato.cloud import deps
    ok = SimpleNamespace(can_run=True)
    assert deps.member_ctx(ok) is ok
    with pytest.raises(HTTPException) as e:
        deps.member_ctx(SimpleNamespace(can_run=False))
    assert e.value.status_code == 403
