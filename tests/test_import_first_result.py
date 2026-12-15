"""What a person switching to hotato sees first: an import followed by the next
command must never read as "my agent passed", must never put a description in the
caller's mouth, and must name every check it could not bring over. Offline."""

from __future__ import annotations

import json
import os
import xml.etree.ElementTree as ET
from urllib.parse import parse_qs, urlparse

import pytest

from hotato import badge, cli, pr_report, prove
from hotato import importers as I
from hotato import scenario as SCN
from hotato import suite_run as SR

FIX = os.path.join(os.path.dirname(__file__), "fixtures", "import")


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOTATO_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HOTATO_STORE", str(tmp_path / "hotato.db"))
    monkeypatch.chdir(tmp_path)


def _write(path, obj):
    os.makedirs(os.path.dirname(str(path)) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(obj, fh)
    return str(path)


def _read(path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def _import(vendor, source, tmp_path):
    out = tmp_path / "out" / vendor
    return I.run_import(vendor, file=str(source), out=str(out)), out


def _suite(path, **kw):
    doc, base = SR.load_suite_file(str(path))
    return SR.run_suite(doc, base, agent_id="my-agent", **kw)


def _unmapped(rep):
    return rep["unmapped"] + [u for c in rep["cases"] for u in c["unmapped"]]


def _script(rep, i=0):
    return [t["say"] for t in _read(rep["cases"][i]["files"]["scenario"])["caller"]["script"]]


# --------------------------------------------------------------------- 1: no false green

@pytest.mark.parametrize("vendor", I.VENDORS)
def test_a_fresh_import_has_no_verdict_and_says_the_agent_was_not_tested(
        vendor, tmp_path, capsys):
    _, out = _import(vendor, os.path.join(FIX, vendor), tmp_path)
    run = tmp_path / "run"
    rc = cli.main(["suite", "run", str(out / "suite.json"), "--agent", "my-agent",
                   "--no-registry", "--out", str(run), "--junit", str(tmp_path / "j.xml")])
    text = capsys.readouterr().out
    assert rc == 2
    res = _read(run / "suite-run.json")
    assert res["agent_tested"] is False and res["exit_code"] == 2
    assert res["counts"]["passed_tests"] == 0 and res["checks"]["scored"] == 0
    assert res["checks"]["defined"] > 0
    assert res["reliability"]["n"] == 0  # no pass rate out of nothing
    n = res["checks"]["defined"]
    for shown in (text, (run / "suite-report.md").read_text("utf-8"),
                  (run / "suite-report.html").read_text("utf-8")):
        assert "YOUR AGENT WAS NOT TESTED" in shown
        assert f"0 of {n} check(s) scored" in shown
        assert "pass@1=1.000" not in shown and "pass@1 = 1.000" not in shown
    root = ET.parse(tmp_path / "j.xml").getroot()
    assert int(root.get("errors")) >= 1  # a dashboard does not show this green


def _imported_tool_test(tmp_path):
    """An ElevenLabs tool test: its mock agent is a copy of the expected call."""
    src = _write(tmp_path / "src" / "t.json", {
        "name": "Calls lookup", "type": "tool",
        "chat_history": [{"role": "user", "message": "Where is my order A-1?"}],
        "tool_call_parameters": {"referenced_tool": {"id": "lookup", "type": "client"},
                                 "parameters": [{"path": "order", "eval": {
                                     "type": "exact", "expected_value": "A-1"}}]}})
    return _import("elevenlabs", src, tmp_path)


def test_a_copied_tool_call_is_not_a_pass_until_someone_writes_the_mock(tmp_path):
    rep, out = _imported_tool_test(tmp_path)
    res = _suite(out / "suite.json")
    t = res["tests"][0]
    assert t["status"] == "not_scored" and t["dimensions"]["outcome"] == "INCONCLUSIVE"
    assert res["exit_code"] == 2 and res["checks"]["scored"] == 0

    # a hand-written result makes the mock the user's own fixture: it scores as any suite does
    path = rep["cases"][0]["files"]["scenario"]
    doc = _read(path)
    doc["agent_mock"]["tools"][0]["result"] = {"found": True}
    _write(path, doc)
    res = _suite(out / "suite.json")
    assert res["tests"][0]["status"] == "pass" and res["exit_code"] == 0
    assert res["checks"]["scored"] == 1 and res["agent_tested"] is False


def test_a_test_with_nothing_scored_is_left_out_of_the_passes_of_a_mixed_suite(tmp_path):
    scn = {"kind": "hotato.scenario", "version": 1, "id": "ok",
           "goal": {"type": "ask", "target": "hours"}, "facts": {},
           "caller": {"script": [{"say": "when do you open"}]},
           "agent_mock": {"tools": [{"name": "hours", "arguments": {}, "result": {"open": 9}}]}}
    _write(tmp_path / "ok.scenario.json", scn)
    base = {"kind": "hotato.conversation-test", "version": 1, "agent": "a",
            "success": {"required": ["no_deterministic_fail"]}}
    _write(tmp_path / "ok.test.json", dict(
        base, id="ok", scenario="ok.scenario.json", assertions={"deterministic": [
            {"id": "t", "kind": "tool_call", "name": "hours", "dimension": "outcome"}]}))
    _write(tmp_path / "bare.test.json", dict(
        base, id="bare", scenario="ok.scenario.json", assertions={"deterministic": []}))
    _write(tmp_path / "s.json", {"kind": "hotato.suite", "version": 1, "suite_id": "s", "name": "s",
                                 "tests": ["ok.test.json", "bare.test.json"]})
    res = _suite(tmp_path / "s.json")
    assert res["exit_code"] == 0  # something was scored and nothing failed: as before
    assert {t["test_id"]: t["status"] for t in res["tests"]} == {"ok": "pass", "bare": "not_scored"}
    assert res["counts"]["passed_tests"] == 1 and res["counts"]["not_scored_tests"] == 1
    assert res["reliability"]["n"] == res["tests"][0]["reliability"]["n"]

    # everything that reads the result agrees
    passed, total, ok = badge._count_result(res)
    assert (passed, total, ok) == (1, 2, False)
    md = pr_report.render_pr_report(res)
    assert "did not test it" in md and "nothing was scored" in md
    root = ET.fromstring(SR.render_report_junit(res))
    skipped = [tc for tc in root.iter("testcase") if tc.find("skipped") is not None]
    assert [tc.get("name") for tc in skipped] == ["bare"]


def test_prove_does_not_pass_on_a_suite_with_nothing_scored(tmp_path):
    _, out = _imported_tool_test(tmp_path)
    lane = prove._lane_suite(str(out / "suite.json"), "my-agent")
    assert lane["verdict"] == prove.VERDICT_INCONCLUSIVE
    assert lane["counts"]["passed_tests"] == 0 and lane["counts"]["not_scored_tests"] == 1


def test_suite_run_without_agent_says_what_to_pass(capsys):
    assert cli.main(["suite", "run", "suite.json"]) == 2
    err = capsys.readouterr().err
    for need in ("--agent my-agent", "does not contact the agent", "hotato simulate",
                 "hotato check CALL.wav"):
        assert need in err


# --------------------------------------------------------------------- 2: the caller's words

def test_a_description_is_never_spoken_and_the_field_to_fill_is_named(tmp_path, capsys):
    goal = "You are Sam, calling about a duplicate charge."
    src = _write(tmp_path / "src" / "sc.json", [
        {"id": "s1", "name": "Dup", "instructions": goal, "evaluations": [
            {"structuredOutput": {"name": "ok", "type": "ai", "schema": {"type": "boolean"}},
             "comparator": "=", "value": True}]}])
    out = tmp_path / "out"
    assert cli.main(["import", "vapi", src, "--out", str(out)]) == 0
    text = capsys.readouterr().out
    rep = _read(out / "import-report.json")
    row = rep["cases"][0]
    path = row["files"]["scenario"]
    assert _script(rep) == [""]
    assert _read(path)["goal"]["target"] == goal  # kept, as what the caller wants
    assert row["needs_caller_lines"] == [{"field": "caller.script[0].say", "source_says": goal}]
    assert rep["summary"]["tests_needing_caller_lines"] == 1
    assert "NEEDS AN OPENING LINE: 1 of 1 test(s)" in text
    assert path in text and "caller.script[0].say" in text

    # simulate names the same field; suite run refuses the test with file and field
    assert cli.main(["simulate", path]) == 2
    assert "caller.script[0].say is empty" in capsys.readouterr().err
    t = _suite(out / "suite.json")["tests"][0]
    assert t["status"] == "refuse"
    assert t["reason"].endswith("caller.script[0].say of scenarios/001-dup.scenario.json")

    doc = _read(path)
    doc["caller"]["script"][0]["say"] = "Hi, I was charged twice."
    _write(path, doc)
    assert cli.main(["simulate", path]) == 0


def test_one_unwritten_line_does_not_stop_the_other_tests(tmp_path):
    _, out = _import("elevenlabs", os.path.join(FIX, "elevenlabs"), tmp_path)
    status = [t["status"] for t in _suite(out / "suite.json")["tests"]]
    assert status.count("refuse") == 1 and status.count("not_scored") == 3


def test_roark_verbatim_turns_are_spoken_and_described_turns_are_not(tmp_path, capsys):
    # The example of CreateScriptedCustomerFlowInput in
    # https://docs.roark.ai/api-reference/openapi.documented.json (read 2026-12-15), where "A
    # CUSTOMER_TURN describes what the simulated customer says" and a "CUSTOMER_VERBATIM_TURN is
    # said word for word".
    flow = {"type": "SCRIPTED", "title": "Reschedule an appointment", "graph": [
        {"type": "CUSTOMER_VERBATIM_TURN", "content": "Hi, I need to move my appointment.",
         "steps": [{"type": "AGENT_TURN", "content": "Offers alternative times", "steps": [
             {"type": "CUSTOMER_TURN", "content": "Takes the first slot"},
             {"type": "CUSTOMER_TURN", "content": "Asks for later in the week"}]}]}]}
    src = _write(tmp_path / "src" / "flow.yaml", dict(flow, kind="flow", name="reschedule"))
    out = tmp_path / "out"
    assert cli.main(["import", "roark", src, "--out", str(out)]) == 0
    text = capsys.readouterr().out
    rep = _read(out / "import-report.json")
    assert _script(rep) == ["Hi, I need to move my appointment.", ""]
    assert rep["cases"][0]["needs_caller_lines"] == [
        {"field": "caller.script[1].say", "source_says": "Takes the first slot"}]
    assert "NEEDS THE CALLER'S WORDS: 1 of 1" in text
    assert "caller.script[1].say  (source: Takes the first slot)" in text
    branch = [u for u in _unmapped(rep) if "another branch" in u["reason"]]
    assert [u["value"]["content"] for u in branch] == ["Asks for later in the week"]
    with pytest.raises(SCN.NeedsCallerLine, match=r"caller\.script\[1\]\.say is empty"):
        SCN.load_scenario_file(rep["cases"][0]["files"]["scenario"])


def test_roark_path_follows_a_merge_and_keeps_repeated_turns(tmp_path):
    say = "CUSTOMER_VERBATIM_TURN"
    graph = [{"type": say, "content": "one", "steps": [
        {"type": say, "content": "two", "mergeIntoNodeIds": ["end"]},
        {"type": say, "content": "other", "steps": [
            {"type": say, "content": "three", "ref": "end"}]}]}]
    src = _write(tmp_path / "src" / "f.yaml", {
        "kind": "flow", "type": "scripted", "name": "m", "graph": graph,
        "expectations": ["ends well"]})
    rep, _ = _import("roark", src, tmp_path)
    assert _script(rep) == ["one", "two", "three"]


@pytest.mark.parametrize("where", ["top", "legacy"])
def test_coval_script_turns_are_the_callers_lines(tmp_path, where):
    # script_turns as documented in Coval's Test Cases API spec (server https://api.coval.dev/v1;
    # the three lines are its example), read 2026-12-15.
    turns = ["Hi, I'd like to check my account balance.",
             {"type": "text", "text": "Yes, my account number is 12345."},
             {"type": "dtmf", "digits": "1"}, "Thank you, goodbye."]
    case = {"id": "c1", "name": "balance", "input_type": "SCRIPT", "input_str": "Balance check",
            "expected_behaviors": ["States the balance"]}
    if where == "top":
        case["script_turns"] = turns
    else:
        case["simulation_metadata_input"] = {"script_turns": turns, "tier": "gold"}
    src = _write(tmp_path / "src" / "c.json", {"test_cases": [case]})
    rep, _ = _import("coval", src, tmp_path)
    assert _script(rep) == [turns[0], "Yes, my account number is 12345.", "Thank you, goodbye."]
    assert "needs_caller_lines" not in rep["cases"][0]
    assert any(u["value"] == {"type": "dtmf", "digits": "1"} for u in _unmapped(rep))
    if where == "legacy":  # the turns are not also a variable
        assert _read(rep["cases"][0]["files"]["test"])["caller"]["facts"] == {"tier": "gold"}


# --------------------------------------------------------------------- 3: next steps

def test_next_steps_start_with_a_call_recording_and_never_offer_suite_run_as_a_test(
        tmp_path, capsys):
    assert cli.main(["import", "cekura", os.path.join(FIX, "cekura"),
                     "--out", str(tmp_path / "o")]) == 0
    tail = capsys.readouterr().out.split("next, for a first result on your own agent:")[1]
    steps = [ln.strip() for ln in tail.splitlines() if ln.startswith("  hotato ")]
    assert steps[0] == "hotato check CALL.wav"
    assert steps[1].startswith("hotato simulate ") and "--chat " in steps[1]
    assert steps[2].startswith("hotato judge run --rubrics ")
    assert len(steps) == 3
    assert "hotato suite run is offline and never contacts your agent" in tail


# --------------------------------------------------------------------- 4: Bluejay id types

@pytest.mark.parametrize("given", ["digital-human:7", "digital_human:7"])
def test_bluejay_takes_both_spellings_and_sends_the_vendors(tmp_path, given):
    # Root types as spelled on https://docs.getbluejay.ai/bluejay-as-code/overview (read
    # 2026-12-15): simulation, agent, digital-human, custom-metric.
    with open(os.path.join(FIX, "bluejay", "bluejay-as-code.yaml"), encoding="utf-8") as fh:
        text = fh.read()
    urls = []

    def get_text(url, headers):
        urls.append(url)
        return text

    I.run_import("bluejay", api=True, ids=[given], env={"BLUEJAY_API_KEY": "k"},
                 out=str(tmp_path / "o"), http=I.Http(get_text=get_text))
    assert urls == ["https://api.getbluejay.ai/v1/bluejay-as-code/digital-human/7"]


# --------------------------------------------------------------------- 5: Vapi paging

# GET /eval/simulation/scenario takes `page` and `limit` (maximum 1000) and answers a bare
# array; GET /eval answers {results, metadata}: https://api.vapi.ai/api-json, read 2026-12-15.

def _scenario(i):
    return {"id": f"s{i}", "name": f"n{i}", "instructions": f"Ask {i}", "evaluations": [
        {"structuredOutput": {"name": "ok", "type": "ai", "schema": {"type": "boolean"}},
         "comparator": "=", "value": True}]}


def _vapi(tmp_path, scenarios, *, cap=1000, honour_page=True, extra=None):
    from hotato.capture import _HTTPStatusError

    def get_json(url, headers):
        u = urlparse(url)
        q = {k: int(v[0]) for k, v in parse_qs(u.query).items()}
        if extra and u.path in extra:
            return extra[u.path]
        if u.path.startswith(("/test-suite", "/structured-output/")):
            raise _HTTPStatusError("HTTP 404", 404)
        if u.path != "/eval/simulation/scenario":
            return []
        size = min(q["limit"], cap)
        start = (q["page"] - 1) * size if honour_page else 0
        return scenarios[start:start + size]

    return I.run_import("vapi", api=True, env={"VAPI_API_KEY": "vk"}, out=str(tmp_path / "o"),
                        http=I.Http(get_json=get_json))


@pytest.mark.parametrize("cap", [1000, 40])
def test_vapi_reads_every_page_of_a_bare_array(tmp_path, cap):
    rep = _vapi(tmp_path, [_scenario(i) for i in range(130)], cap=cap)
    assert rep["summary"]["tests_written"] == 130
    assert not [w for w in rep["warnings"] if "incomplete" in w]


def test_vapi_says_so_when_a_list_may_be_cut(tmp_path):
    rep = _vapi(tmp_path, [_scenario(i) for i in range(130)], honour_page=False)
    assert rep["summary"]["tests_written"] == 100
    assert any("/eval/simulation/scenario may be incomplete" in w for w in rep["warnings"])
    assert "may be incomplete" in I.render_summary(rep)


def test_vapi_does_not_repeat_items_that_have_no_id():
    from hotato.importers import vapi

    items = [{"name": f"n{i}"} for i in range(5)]
    assert vapi._get_all(I.Http(get_json=lambda *a: items), "eval", "k", []) == items


@pytest.mark.parametrize("odd", [123, True])
def test_vapi_evaluations_of_an_odd_type_do_not_crash(tmp_path, odd):
    rep = _vapi(tmp_path, [dict(_scenario(0), evaluations=odd), _scenario(1)])
    assert rep["summary"]["tests_written"] >= 1


def test_vapi_says_so_when_the_count_disagrees(tmp_path):
    rep = _vapi(tmp_path, [_scenario(0)], extra={
        "/eval": {"results": [], "metadata": {"itemsPerPage": 100, "totalItems": 7,
                                              "currentPage": 1}}})
    assert any("/eval may be incomplete: Vapi counts 7 items and 0 were listed" in w
               for w in rep["warnings"])


def test_a_field_that_lands_in_two_places_names_both(tmp_path):
    src = tmp_path / "set.csv"
    src.write_text("input,expected_behaviors,type\n"
                   "Move my cleaning,Offers a slot,SCENARIO\n"
                   "User: I want to cancel,Asks why,SCENARIO\n", encoding="utf-8")
    rep, _ = _import("coval", src, tmp_path)
    to = rep["mapped_fields"]["rows[].input"]
    assert "scenario goal.target" in to and "scenario caller.script" in to
    assert len(set(to.split(" + "))) == len(to.split(" + "))


_VENDOR_INPUTS = {"bluejay": "bluejay", "cekura": "cekura", "coval": "coval/test-set.csv",
                  "coval-api": "coval/api.json", "elevenlabs": "elevenlabs", "roark": "roark",
                  "vapi": "vapi"}


@pytest.mark.parametrize("name", sorted(_VENDOR_INPUTS))
def test_every_mapped_place_was_written(tmp_path, name):
    src = os.path.join(FIX, _VENDOR_INPUTS[name])
    rep, _ = _import(name.split("-")[0], src, tmp_path)
    assert rep["cases"]
    for c in rep["cases"]:
        files = {k: _read(p) for k, p in c["files"].items()}
        places = {p for m in c["mapped"] for p in m["to"].split(" + ")}
        assert not any(p.startswith("case.") or not p for p in places), places
        if c["status"] == "incomplete":
            assert not any(p.startswith(("scenario ", "test ", "personas/")) for p in places)
            continue
        assert any(p.startswith("personas/") for p in places) <= ("persona" in files)
        assert any(p.startswith("scenario variables") for p in places) \
            <= bool(files["scenario"].get("variables"))
        assert any(p.startswith("scenario variation_matrix") for p in places) \
            <= ("variation_matrix" in files["scenario"])
        assert any(p.startswith("checks/") for p in places) <= ("rubrics" in files)


def test_coval_mapped_lines_follow_the_files(tmp_path):
    src = tmp_path / "set.csv"
    src.write_text("input,expected_behaviors,type,city,tier\n"
                   "User: I am in {{city}},Asks why,SCENARIO,Oslo,gold\n"
                   "Hello there,,SCENARIO,,\n"
                   "Call back,Says yes,AUDIO,,\n", encoding="utf-8")
    rep, _ = _import("coval", src, tmp_path)
    said, draft, _ = ({m["field"].split(".")[-1]: m["to"] for m in c["mapped"]}
                      for c in rep["cases"])
    assert said["city"] == "scenario variables + test caller.facts"
    assert said["tier"] == "test caller.facts"
    assert "type" not in said and set(draft.values()) == {
        "incomplete/*.json (a draft, not a test yet)"}
    assert [u["value"] for u in _unmapped(rep) if u["field"].endswith(".type")] == ["AUDIO"]


@pytest.mark.parametrize("blank", [{}, {"id": ""}, {"id": None}])
def test_vapi_keeps_every_scenario_with_no_id(tmp_path, blank):
    items = [{k: v for k, v in _scenario(i).items() if k != "id"} | blank for i in range(5)]
    rep, _ = _import("vapi", _write(tmp_path / "in.json", items), tmp_path)
    assert rep["summary"]["tests_written"] == 5
    assert len({c["name"] for c in rep["cases"]}) == 5
    assert "\\u0000" not in json.dumps(rep)


def test_vapi_names_what_it_skips(tmp_path):
    items = [_scenario(0), None, 5, "x", dict(_scenario(0), instructions="Another")]
    rep, _ = _import("vapi", _write(tmp_path / "in.json", items), tmp_path)
    assert any("3 item(s) in the input are not objects" in w for w in rep["warnings"])
    assert any("two different scenario objects share the id" in w for w in rep["warnings"])
    rep = _vapi(tmp_path, [_scenario(0), None, 5])
    assert any("2 item(s) listed by /eval/simulation/scenario" in w for w in rep["warnings"])


@pytest.mark.parametrize("part,expect", [
    ({"required": "false"}, "required"),
    ({"path": "gone", "schema": {"type": "object", "properties": {"a": {"type": "boolean"}}}},
     "structuredOutput.schema"),
    ({"schema": "boolean"}, "structuredOutput.schema")])
def test_vapi_lists_odd_evaluation_parts(tmp_path, part, expect):
    part = dict(part)
    so = {"name": "ok", "type": "ai", "schema": part.pop("schema", {"type": "boolean"})}
    ev = {"structuredOutput": so, "comparator": "=", "value": True, **part}
    rep, _ = _import("vapi", _write(tmp_path / "in.json", [dict(_scenario(0), evaluations=[ev])]),
                     tmp_path)
    assert [u["field"].split("].", 2)[-1] for u in _unmapped(rep)] == [expect]


def test_vapi_lists_the_evaluation_parts_it_leaves_out(tmp_path):
    ev = {"structuredOutput": {"name": "ok", "type": "ai", "schema": {
        "type": "boolean", "description": "Only if a refund id was read out"}},
        "comparator": "=", "value": True, "required": False}
    rep, _ = _import("vapi", _write(tmp_path / "in.json", [dict(_scenario(0), evaluations=[ev])]),
                     tmp_path)
    left = {u["field"].split("].", 2)[-1] for u in _unmapped(rep)}
    assert {"required", "structuredOutput.schema"} <= left
    assert not any(k.endswith((".required", ".schema", ".type")) for k in rep["mapped_fields"])


# --------------------------------------------------------------------- 6: checks that cannot be judged

_BY_ID = dict(_scenario(1), evaluations=[
    {"structuredOutputId": "so_1", "comparator": "=", "value": True}])
_SO = {"id": "so_1", "orgId": "o", "name": "resolved", "type": "ai",
       "description": "The issue was resolved", "schema": {"type": "boolean"}}


def _criteria(rep):
    return [r["criterion"] for r in _read(rep["cases"][0]["files"]["test"])["assertions"]["rubric"]]


def test_vapi_structured_output_id_alone_is_not_written_as_a_criterion(tmp_path):
    src = _write(tmp_path / "src" / "s.json", [_BY_ID])
    rep, _ = _import("vapi", src, tmp_path)
    assert rep["summary"]["tests_written"] == 0 and rep["summary"]["tests_incomplete"] == 1
    entry = [u for u in _unmapped(rep) if u["field"].endswith("structuredOutputId")][0]
    assert entry["value"]["structuredOutputId"] == "so_1"
    assert "/structured-output/{id}" in entry["reason"]
    assert "so_1" in I.render_summary(rep)


@pytest.mark.parametrize("route", ["file", "api"])
def test_vapi_structured_output_definition_makes_it_judgeable(tmp_path, route):
    if route == "file":
        _write(tmp_path / "src" / "s.json", [_BY_ID])
        _write(tmp_path / "src" / "so_1.json", _SO)
        rep, _ = _import("vapi", tmp_path / "src", tmp_path)
    else:
        rep = _vapi(tmp_path, [_BY_ID], extra={"/structured-output/so_1": _SO})
    assert _criteria(rep) == ["The issue was resolved: yes"]
    assert not [u for u in _unmapped(rep) if "structuredOutputId" in u["field"]]


def test_cekura_metric_ids_without_definitions_are_listed_with_a_remedy(tmp_path):
    scn = {"id": 1, "name": "a", "instructions": "Ask", "first_message": "Hi",
           "expected_outcome_prompt": "Answers", "metrics": [11, 12]}
    _write(tmp_path / "src" / "scenarios.json", {"results": [scn]})
    _write(tmp_path / "src" / "metrics.json", {"results": [
        {"id": 11, "name": "Polite", "eval_type": "binary_qualitative",
         "description": "Was the agent polite?"}]})
    rep, _ = _import("cekura", tmp_path / "src", tmp_path)
    entry = [u for u in _unmapped(rep) if u["field"].endswith(".metrics")][0]
    assert entry["value"] == ["12"]  # 11 has its definition
    assert "cekura metrics list --format json" in entry["reason"]
    assert any("metrics list" in w for w in rep["warnings"])


def test_roark_plan_metric_without_a_definition_is_not_reported_as_mapped(tmp_path):
    _write(tmp_path / "src" / "f.yaml", {
        "kind": "flow", "type": "improv", "name": "f", "happyPath": {
            "prompt": "Ask", "openingLine": "Hi", "expectations": ["Answers"]}})
    _write(tmp_path / "src" / "p.yaml", {
        "kind": "simulationPlan", "name": "p", "flows": ["f"], "metrics": ["no-such-metric"]})
    rep, _ = _import("roark", tmp_path / "src", tmp_path)
    entry = [u for u in _unmapped(rep) if u["field"].endswith(".metrics")][0]
    assert entry["value"] == ["no-such-metric"] and "kind: metric" in entry["reason"]
    assert "simulationPlan[].metrics" not in rep["mapped_fields"]


# --------------------------------------------------------------------- 7: what the docs promise

def test_import_docs_state_how_they_were_built_and_who_the_roark_file_route_is_for():
    with open(os.path.join(os.path.dirname(FIX), "..", "..", "docs", "IMPORT.md"),
              encoding="utf-8") as fh:
        doc = " ".join(fh.read().split())
    assert "built from each vendor's published formats, not run against live accounts" in doc
    assert "You keep them as config files" in doc and "You built them in the dashboard" in doc
    assert "`digital-human:<id>`, `custom-metric:<id>`" in doc
