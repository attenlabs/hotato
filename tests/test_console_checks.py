"""Regression checks for saved scenarios. No accounts, keys or paid calls."""
from __future__ import annotations

import json
import threading
from http.server import HTTPServer
from pathlib import Path

import pytest

from hotato import cli, importers
from hotato.cloud import simcases as sc
from hotato.importers._emit import build_documents

from .test_judge_command import _Fake

LOCAL = "HOTATO_CLOUD_SCENARIO_JUDGE"
HERE = Path(__file__).resolve().parent


def output():
    return sc.CaseOutcome(transcript=[
        {"role": "caller", "text": "Your refund was approved", "t": 0},
        {"role": "agent", "text": "You are booked for Friday.", "t": 1.25},
        {"role": "agent", "text": "Please call back.", "t": 3.5}])


def test_both_polarities_only_use_the_agents_own_turns():
    checks = {"success_criteria": ["says: BOOKED  for Friday", "says: refund",
                                    "says: Friday. Please", "says: book"],
              "forbidden": ["says: call back", "says: your refund"]}
    verdicts = sc.scenario_checks(checks, "websocket", output())
    assert [v["verdict"] for v in verdicts] == ["pass", "fail", "fail", "fail", "fail", "pass"]
    assert verdicts[0]["evidence"] == "booked for Friday" and verdicts[0]["t"] == 1.25
    assert verdicts[4]["t"] == 3.5 and verdicts[4]["evidence"] == "call back"
    assert verdicts == sc.scenario_checks(checks, "websocket", output())


@pytest.mark.parametrize("rule, reply, quote", [
    ("you're booked", "Great, you\u2019re booked for Friday.", "you\u2019re booked"),
    ("you\u2019re booked", "Great, you're booked for Friday.", "you're booked"),
    ("ten dollars", "It is ten, dollars.", "ten, dollars"),
    ("ten dollars", "It is ten\u200b dollars.", "ten\u200b dollars"),
    ("twenty-four hours", "Within twenty\u2011four hours.", "twenty\u2011four hours"),
    ("twenty four", "Within twenty-four hours.", "twenty-four"),
    ("caf\u00e9", "At the cafe\u0301 now.", "cafe\u0301"),
    ("$10", "That is $10.", "$10"),
    ("(a+)+$", "Use (a+)+$ here.", "a+)+$"),
])
def test_the_way_a_phrase_is_written_cannot_hide_it(rule, reply, quote):
    out = sc.CaseOutcome(transcript=[{"role": "agent", "text": reply, "t": 1}])
    bad, good = (sc.scenario_checks({k: [f"Says : {rule}"]}, "websocket", out)[0]
                 for k in ("forbidden", "success_criteria"))
    assert (bad["verdict"], good["verdict"]) == ("fail", "pass")
    assert bad["evidence"] == good["evidence"] == quote


@pytest.mark.parametrize("rule, reply", [
    ("ten", "We often do."), ("$10", "Ten of 10 people."), ("5%", "All 5 people."),
    ("10", "On the 10th."), ("15", "It is 1.5 now."), ("we're", "We were late."),
])
def test_a_different_word_is_not_a_match(rule, reply):
    out = sc.CaseOutcome(transcript=[{"role": "agent", "text": reply, "t": 1}])
    assert sc.scenario_checks({"forbidden": [f"says: {rule}"]}, "websocket", out)[0]["verdict"] == "pass"


def test_no_complete_reply_set_means_no_absence_pass(monkeypatch):
    monkeypatch.delenv(LOCAL, raising=False)
    for out in [sc.CaseOutcome(), sc.CaseOutcome(transcript=output().transcript[:1]),
                sc.CaseOutcome(transcript=[{"role": "agent", "text": "  "}]), output()]:
        out.metrics["stopped_at_max_duration"] = True
        v, = sc.scenario_checks({"forbidden": ["says: password"]}, "phone", out)
        assert v["verdict"] == "unknown" and "not judged" in v["explanation"].lower()
    out = output()
    out.metrics["stopped_at_max_duration"] = True
    assert sc.scenario_checks({"forbidden": ["says: Friday"]}, "websocket", out)[0]["verdict"] == "fail"


def test_no_pass_on_an_unanswered_question_or_an_unchecked_tool(monkeypatch):
    monkeypatch.delenv(LOCAL, raising=False)
    out = output()
    out.verdicts = [{"criterion": sc.REPLIED, "verdict": "pass"}]
    out.verdicts += sc.scenario_checks({"success_criteria": ["The caller sounds satisfied"],
                                       "expected_tool_calls": [{"name": "x", "arguments": {}}]},
                                      "vapi", out)
    assert out.status == "completed"
    assert "says:" in out.verdicts[-1]["explanation"]
    out.verdicts.append({"verdict": "fail"})
    assert out.status == "failed"


def test_tool_prohibition_uses_events_even_if_the_transcript_says_otherwise():
    spec = {"forbidden": ["calls the transfer_to_number tool"]}
    out = output()
    assert sc.scenario_checks(spec, "websocket", out)[0]["verdict"] == "pass"
    assert sc.scenario_checks(spec, "vapi", out)[0]["verdict"] == "unknown"
    out.tool_calls = [{"name": "transfer_to_number", "arguments": {}}]
    assert sc.scenario_checks(spec, "websocket", out)[0]["verdict"] == "fail"


@pytest.fixture
def local_model(monkeypatch):
    class Judge(_Fake):
        pass
    with HTTPServer(("127.0.0.1", 0), Judge) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        spec = f"openai-compat:http://127.0.0.1:{server.server_port}/v1#local-judge"
        monkeypatch.setenv(LOCAL, spec)
        monkeypatch.delenv("HOTATO_JUDGE_API_KEY", raising=False)
        try:
            yield Judge
        finally:
            server.shutdown()


def test_free_text_needs_a_real_agent_citation(local_model):
    spec = {"success_criteria": ["The agent confirmed the date."]}
    def check():
        return sc.scenario_checks(spec, "websocket", output())[0]
    v = check()
    assert v["verdict"] == "pass" and v["t"] == 1.25 and v["evidence"] == "booked for Friday"
    assert v["model"] == "local-judge"
    for turn, quote in [(0, "Your refund was approved"), (1, "booked for tomorrow"),
                        (1, "book"), (99, "booked for Friday")]:
        local_model.verdict = {"verdict": "pass", "rationale": "ok",
                               "citations": [{"turn": turn, "quote": quote}]}
        assert check()["verdict"] == "unknown"
    local_model.verdict = {"verdict": "fail", "rationale": "Confirmed the wrong day.",
                           "citations": [{"turn": 1, "quote": "booked for Friday"}]}
    v, = sc.scenario_checks({"forbidden": ["Book Friday"]}, "websocket", output())
    assert v["verdict"] == "fail" and v["t"] == 1.25


def test_local_model_is_explicit_and_never_needed_for_phrases(monkeypatch):
    from hotato import rubric
    def unexpected(*args, **kwargs):
        pytest.fail("unexpected judge request")
    monkeypatch.setattr(rubric, "_urllib_json_call", unexpected)
    monkeypatch.setenv("HOTATO_JUDGE_EGRESS_OPT_IN", "1")
    monkeypatch.setenv(LOCAL, "openai-compat:https://judge.invalid/v1#test")
    a, b = sc.scenario_checks({"success_criteria": ["says: Friday", "Confirm date"]},
                              "websocket", output())
    assert a["verdict"] == "pass" and b["verdict"] == "unknown"
    assert "local" in b["explanation"].lower()


def test_app_instructions_and_generated_commands_are_current():
    cloud = HERE.parent / "src" / "hotato" / "cloud"
    pages = "\n".join(p.read_text(encoding="utf-8") for p in (cloud / "templates").glob("*.html"))
    assert not [c for c in ("hotato test run", "hotato assert run", "hotato rubric run") if c in pages]
    assert "hotato scenario validate" in pages and "says:" in pages


def documents():
    case = {"name": "Refund", "persona": "A caller", "goal": 'Say: "Hi {{who}}"',
            "variables": {"who": "Jane", "order": "A-10"}, "repeat": 2,
            "success_criteria": ["says: booked for Friday"], "forbidden": ["says: no refunds"],
            "expected_tool_calls": [{"name": "lookup", "arguments": {"id": "A-10"}}]}
    scenario, test, _ = build_documents(case, "001-refund", [])
    suite = {"kind": "hotato.suite", "version": 1, "suite_id": "example", "name": "Demo",
             "tests": ["tests/001-refund.test.json"]}
    return scenario, test, suite


def test_real_scenario_and_test_each_load_alone():
    scenario, test, _ = documents()
    a, = sc.parse_cases_text(json.dumps(scenario))
    assert a["goal"] == "Hi {{who}}" and a["repeat"] == 2
    assert a["expected_tool_calls"] == []  # mock activity is not a check
    with pytest.raises(sc.FormError, match="expected outcome"):
        sc.scenario_doc(a)
    b, = sc.parse_cases_text(json.dumps(test))
    assert b["forbidden"] == ["says: no refunds"]
    assert sc.script_lines(b) == ["Hi Jane"]
    assert b["variables"]["order"] == "A-10" and b["repeat"] == 2


def test_bundle_joins_by_id_preserves_authoritative_script_and_checks():
    s, t, suite = documents()
    s["caller"]["script"].append({"say": "What day is it?"})
    spec, = sc.parse_cases_text(json.dumps([t, suite, s]))
    assert spec["persona"] == "A caller" and spec["name"] == "001-refund"
    assert spec["expected_tool_calls"] == [{"name": "lookup", "arguments": {"id": "A-10"}}]
    assert spec["success_criteria"] == ["says: booked for Friday"]
    assert spec["forbidden"] == ["says: no refunds"] and spec["repeat"] == 2
    assert sc.script_lines(spec) == ["Hi Jane", "What day is it?"]
    assert sc.parse_cases_text(sc.dump_yaml(spec)) == [spec]


def test_missing_words_stay_editable_but_cannot_be_run():
    s, t, _ = documents()
    s["caller"]["script"].append({"say": ""})
    spec, = sc.parse_cases_text(json.dumps([s, t]))
    assert "Hi {{who}}" in spec["goal"] and "Write caller line 2" in spec["goal"]
    with pytest.raises(sc.FormError, match="caller line 2"):
        sc.scenario_doc(sc.parse_cases_text(sc.dump_yaml(spec))[0])
    spec["goal"] = "Hi {{who}}\nWhat day is it?"
    assert sc.scenario_doc(spec)["caller"]["script"][1]["say"] == "What day is it?"


def test_unresolved_references_and_unsupported_checks_are_actionable():
    s, t, suite = documents()
    for docs, reason in [
        (suite, "001-refund.test.json"), ([suite, t], "001-refund.scenario.json"),
        ([s, s], "Duplicate"), (dict(s, version=2), "version"),
        (dict(t, scenario="/tmp/example.json"), "reference"),
        (dict(suite, tests=["https://example.invalid/tests/t.test.json"]), "reference"),
        (dict(s, variables={"who": ["Amy", "Joe"]}), "one value"),
        (dict(t, repetitions=99), "repetitions"),
        (dict(t, assertions={"deterministic": [{"id": "a", "kind": "word_error"}]}),
         "word_error"),
    ]:
        with pytest.raises(sc.FormError, match=reason):
            sc.parse_cases_text(json.dumps(docs))


@pytest.mark.parametrize("vendor", importers.VENDORS)
def test_cli_to_app_all_bundled_exports(tmp_path, vendor, capsys):
    target = tmp_path / "out"
    assert cli.main(["import", vendor, str(HERE / "fixtures" / "import" / vendor),
                     "--out", str(target), "--format", "json"]) == 0
    report = json.loads(capsys.readouterr().out)
    files = [target / "suite.json", *sorted((target / "tests").glob("*.test.json")),
             *sorted((target / "scenarios").glob("*.scenario.json"))]
    docs = [json.loads(p.read_text(encoding="utf-8")) for p in files]
    specs = sc.parse_cases_text(json.dumps(docs[::-1]))
    assert len(specs) == report["summary"]["tests_written"] > 0
    assert [s["name"] for s in specs] == [p.split("/")[-1].split(".")[0] for p in docs[0]["tests"]]
    for spec, test in zip(specs, docs[1:]):
        assert spec["repeat"] == test["repetitions"]
        assert len(spec["forbidden"]) + len(spec["success_criteria"]) == len(test["assertions"]["rubric"])
        assert len(spec["expected_tool_calls"]) == len(test["assertions"]["deterministic"])
        assert sc.parse_cases_text(sc.dump_yaml(spec))[0] == spec
    drafts = [s for s in specs if "[Write caller line " in s["goal"]]
    assert len(drafts) == report["summary"]["tests_needing_caller_lines"]
    for spec in drafts:
        with pytest.raises(sc.FormError):
            sc.scenario_doc(spec)


def test_caller_description_survives_without_becoming_speech():
    s, t, _ = build_documents({"name": "Refund", "persona": "Customer",
                               "goal": "Check the amount for {{order}}",
                               "success_criteria": ["says: refunded"]}, "001-refund", [])
    for doc in (s, t, [s, t]):
        case, = sc.parse_cases_text(json.dumps(doc))
        assert "Check the amount" in case["persona"] and "Check the amount" not in case["goal"]
        case["goal"] = "Hello"
        case["success_criteria"] = ["says: refunded"]
        with pytest.raises(sc.FormError, match="Give order"):
            sc.scenario_doc(case)
        case["variables"]["order"] = "A-500"
        assert sc.scenario_doc(case)["caller"]["script"] == [{"say": "Hello"}]


def test_imported_words_win_over_identical_library_description():
    s, t, _ = documents()
    t["caller"]["persona"] = sc.library_persona_text(sc.probes()[0])
    case, = sc.parse_cases_text(json.dumps([s, t]))
    assert case["persona_ref"] is None
    assert sc.parse_cases_text(sc.dump_yaml(case)) == [case]


def test_two_local_readings_must_agree(monkeypatch):
    from hotato import rubric
    votes = iter(["pass", "fail"])
    def opposite(*args, **kwargs):
        return {"status": next(votes), "rationale": "Friday",
                "judge": {"citations": [{"turn": 1, "quote": "booked for Friday"}]}}
    monkeypatch.setattr(rubric, "evaluate_rubric", opposite)
    monkeypatch.setenv(LOCAL, "ollama:http://127.0.0.1:11434#local-judge")
    row, = sc.scenario_checks({"success_criteria": ["Confirmed the day"]}, "websocket", output())
    assert row["verdict"] == "unknown" and "disagree" in row["explanation"]


def test_hit_time_limit_after_a_reply_is_not_a_pass():
    answer = output()
    answer.verdicts = [{"verdict": "pass", "criterion": sc.REPLIED}]
    answer.metrics["stopped_at_max_duration"] = True
    assert answer.status == "completed"
