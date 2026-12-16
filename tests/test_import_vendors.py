"""``hotato import <vendor>``: each importer reads fixtures built from the
vendor's documented export / API shapes, writes the files today's commands
read (scenario.v1, conversation-test.v1, suite.v1, persona, assert.v1 and
rubric files, each loaded back through hotato's own loaders) and reports every
field it did not map. The ``--api`` path runs against a fake HTTP layer that
checks the URL and auth header; no network is touched."""

from __future__ import annotations

import json
import os
import sys
from urllib.parse import parse_qs, urlparse

import pytest

from hotato import cli
from hotato import conversation_test as CT
from hotato import importers as I
from hotato import scenario as SCN
from hotato.assert_ import parse_assertions_yaml, validate_assertions_doc
from hotato.importers import _emit
from hotato.rubric import load_rubrics_file

FIX = os.path.join(os.path.dirname(__file__), "fixtures", "import")


@pytest.fixture(params=["pyyaml", "fallback"])
def yaml_mode(request, monkeypatch):
    if request.param == "pyyaml":
        pytest.importorskip("yaml")
    else:
        monkeypatch.setitem(sys.modules, "yaml", None)
    return request.param


def _run(vendor, tmp_path, **kw):
    out = tmp_path / vendor
    rep = I.run_import(vendor, file=kw.pop("file", os.path.join(FIX, vendor)), out=str(out), **kw)
    return rep, out


_NEVER = "The agent never does this: "


def _case(test, scenario):
    """The imported test as one case-shaped dict, read back from the files."""
    det = test["assertions"]["deterministic"]
    rub = test["assertions"]["rubric"]
    case = {"name": test["_name"], "persona": test["caller"]["persona"],
            "goal": test["caller"]["goal"], "script": [t["say"] for t in scenario["caller"]["script"]],
            "success_criteria": [r["criterion"] for r in rub if r["id"].startswith("criterion-")],
            "forbidden": [r["criterion"][len(_NEVER):].split(". Pass when")[0]
                          for r in rub if r["id"].startswith("never-")],
            "expected_tool_calls": [{"name": a["name"], "arguments": a.get("args_subset", {})}
                                    for a in det if a["kind"] == "tool_call"],
            "repeat": test["repetitions"]}
    if test["caller"].get("facts"):
        case["variables"] = test["caller"]["facts"]
    return case


def _cases(out):
    rep = json.loads((out / "import-report.json").read_text("utf-8"))
    cases = {}
    for row in rep["cases"]:
        if row["status"] != "written":
            continue
        test = CT.load_conversation_test_file(row["files"]["test"])
        scn = _load_scenario(row)
        test["_name"] = row["name"]
        cases[row["name"]] = _case(test, scn)
    return cases


def _load_scenario(row):
    """Hotato's own loader takes the scenario as written, or names the empty caller
    line the report asks the user to write; with it written, the file loads."""
    path = row["files"]["scenario"]
    needs = row.get("needs_caller_lines")
    if not needs:
        return SCN.load_scenario_file(path)
    with pytest.raises(SCN.NeedsCallerLine) as exc:
        SCN.load_scenario_file(path)
    assert exc.value.field == needs[0]["field"]
    raw = json.loads(open(path, encoding="utf-8").read())
    filled = json.loads(json.dumps(raw))
    for turn in filled["caller"]["script"]:
        turn["say"] = turn["say"] or "words"
    SCN.validate_scenario_doc(filled)
    return raw


def _unmapped(rep):
    return set(rep["unmapped_fields"])


def _check_native(out):
    """Everything written loads through hotato's own loaders."""
    from hotato import suite_run as SR
    from hotato.sim import persona as P

    if (out / "assertions.json").exists():
        validate_assertions_doc(parse_assertions_yaml((out / "assertions.json").read_text("utf-8")))
    if (out / "rubrics.json").exists():
        load_rubrics_file(str(out / "rubrics.json"))
    for f in (out / "checks").glob("*.rubrics.json"):
        load_rubrics_file(str(f))
    for f in (out / "personas").glob("*.json"):
        P.load_persona_file(str(f))
    rep = json.loads((out / "import-report.json").read_text("utf-8"))
    assert rep["kind"] == "hotato.import-report"
    if rep["summary"]["tests_written"]:
        suite, base = SR.load_suite_file(str(out / "suite.json"))
        for path in SR.resolve_test_refs(suite["tests"], base):
            CT.load_conversation_test_file(path)
        for row in rep["cases"]:
            if row["status"] == "written":
                _load_scenario(row)
    return rep


# ----------------------------------------------------------------- bluejay

def test_bluejay_bundle(tmp_path, yaml_mode):
    rep, out = _run("bluejay", tmp_path)
    cases = _cases(out)
    assert rep["summary"]["tests_written"] == 2  # one digital human x two personas
    c = cases["Scheduling Coverage / Maria Alvarez (Careful retiree)"]
    assert c["goal"] == "New patient booking her first physical with Dr. Patel."
    assert c["success_criteria"] == [
        "Agent books a Tuesday or Thursday morning slot with Dr. Patel."]
    assert "accent: british" in c["persona"] and "Asks the agent to repeat" in c["persona"]
    files = {r["name"]: r["files"] for r in rep["cases"]}
    persona = json.loads(open(files[c["name"]]["persona"], encoding="utf-8").read())
    assert persona == {"name": "careful-retiree", "version": 1, "accent": "british"}
    rubrics = load_rubrics_file(str(out / "rubrics.json"))
    assert rubrics[0]["id"] == "dob-verified-before-phi"
    assert "date of birth" in rubrics[0]["criterion"]
    um = _unmapped(rep)
    assert "agents[].system_prompt" in um
    assert "digital_humans[].voicemail_behavior" in um  # unknown field kept, not dropped
    assert "personas[]" in um  # the persona no digital human uses
    _check_native(out)


def test_bluejay_api_pulls_each_id(tmp_path):
    text = open(os.path.join(FIX, "bluejay", "bluejay-as-code.yaml"), encoding="utf-8").read()
    calls = []

    def get_text(url, headers):
        calls.append((url, headers))
        return text

    rep = I.run_import("bluejay", api=True, ids=["sim-1", "agent:ag-2"],
                       env={"BLUEJAY_API_KEY": "k1"}, out=str(tmp_path / "o"),
                       http=I.Http(get_text=get_text))
    assert [u for u, _ in calls] == [
        "https://api.getbluejay.ai/v1/bluejay-as-code/simulation/sim-1",
        "https://api.getbluejay.ai/v1/bluejay-as-code/agent/ag-2"]
    assert all(h["X-API-Key"] == "k1" for _, h in calls)
    assert rep["summary"]["tests_written"] == 2  # the repeated bundle is de-duplicated


def test_bluejay_api_needs_an_id():
    with pytest.raises(I.ImportInputError, match="--id"):
        I.run_import("bluejay", api=True, env={"BLUEJAY_API_KEY": "k"}, out="unused",
                     http=I.Http(get_text=lambda u, h: ""))


# ------------------------------------------------------------------- roark

def test_roark_config_dir(tmp_path, yaml_mode):
    rep, out = _run("roark", tmp_path)
    cases = _cases(out)
    happy = cases["Scheduling/rebook-cleaning"]
    assert happy["success_criteria"] == ["Agent confirms the caller's identity",
                                         "Agent offers a new slot"]
    assert "out of patience" in happy["persona"]  # file:// backstory resolved
    assert "emotion: FRUSTRATED" in happy["persona"] and "Cell edge" in happy["persona"]
    assert "Open the call with" in happy["goal"]
    assert happy["repeat"] == 3  # the plan's iterations
    assert happy["script"] == ["Hi, my cleaning got cancelled again."]  # the opening line
    persona_files = {r["name"]: r["files"].get("persona") for r in rep["cases"]}
    persona = json.loads(open(persona_files["Scheduling/rebook-cleaning"], encoding="utf-8").read())
    assert persona["emotion"] == "frustrated" and persona["accent"] == "american"
    assert persona["noise"]["kind"] == "babble"  # COFFEE_SHOP -> the cafe background
    edge = cases["Scheduling/rebook-cleaning / escalates"]
    assert edge["goal"] == "You demand a manager and refuse the first slot offered."
    assert edge["success_criteria"] == ["Agent offers to escalate rather than arguing"]
    scripted = cases["hours-check"]
    assert "What time do you open on Saturday?" in scripted["goal"]
    assert scripted["script"] == [""]  # a CUSTOMER_TURN describes the turn; it is not spoken
    assert edge["script"] == [""]
    assert scripted["success_criteria"] == ["The agent covers: Saturday hours are nine to one."]
    rubrics = load_rubrics_file(str(out / "rubrics.json"))
    assert [r["id"] for r in rubrics] == ["refund-policy-accuracy"]
    assert "{{transcript}}" not in rubrics[0]["criterion"]
    um = _unmapped(rep)
    assert "metric[]" in um  # the THRESHOLD metric
    assert "flow[].graph[]" in um  # the silence node
    assert "persona[].idleMessages" in um
    assert "simulationPlan[].metrics[].minPassRate" in um
    _check_native(out)


def test_roark_api_paginates_with_cursor(tmp_path):
    persona = {"name": "p1", "displayName": "Pat", "language": "EN", "accent": "GB",
               "gender": "MALE"}
    flow = {"id": "f1", "name": "f1", "type": "improv",
            "happyPath": {"persona": "p1", "prompt": "Ask for hours.",
                          "expectations": ["Gives hours"]}}
    pages = {
        "/v1/persona": [{"data": [persona], "pagination": {"hasMore": False}}],
        "/v1/customer-flow": [
            {"data": [flow], "pagination": {"hasMore": True, "nextCursor": "c2"}},
            {"data": [dict(flow, id="f2", name="f2")], "pagination": {"hasMore": False}}],
        "/v1/metric/definitions": [{"data": [], "pagination": {"hasMore": False}}],
        "/v1/simulation/plan": [{"data": [], "pagination": {"hasMore": False}}],
    }
    seen = []

    def get_json(url, headers):
        assert headers["Authorization"] == "Bearer tok"
        u = urlparse(url)
        seen.append((u.path, parse_qs(u.query).get("after")))
        idx = 1 if parse_qs(u.query).get("after") == ["c2"] else 0
        return pages[u.path][idx]

    rep = I.run_import("roark", api=True, env={"ROARK_API_BEARER_TOKEN": "tok"},
                       out=str(tmp_path / "o"), http=I.Http(get_json=get_json))
    assert ("/v1/customer-flow", ["c2"]) in seen
    assert rep["summary"]["tests_written"] == 2


# ------------------------------------------------------------------- coval

def test_coval_csv_and_api_json(tmp_path):
    rep, out = _run("coval", tmp_path)
    cases = list(_cases(out).values())
    by_goal = {c["goal"]: c for c in cases}
    row = by_goal["Caller asks to move Tuesday appointment to Thursday"]
    # the CSV row (JSON-array behaviours) and the API case share the goal; take the CSV one
    csv_case = [c for c in cases if c.get("variables", {}).get("priority") == "high"][0]
    assert csv_case["success_criteria"] == ["Confirms identity first", "Offers Thursday slots"]
    assert csv_case["variables"]["topic"] == "reschedule"
    cancel = [c for c in cases if c["goal"] == "User: I want to cancel my plan"][0]
    assert cancel["script"] == ["I want to cancel my plan"]  # labelled as the user's words
    assert csv_case["script"] == [""]
    assert cancel["success_criteria"] == ["Asks why", "Offers retention discount"]
    api_case = [c for c in cases if c["name"] == "reschedule"][0]
    assert "The agent's answer matches: Thursday 9am booked" in api_case["success_criteria"]
    assert row
    assert rep["summary"]["tests_incomplete"] == 1  # the row with no expected behaviour
    rubrics = load_rubrics_file(str(out / "rubrics.json"))
    assert [r["id"] for r in rubrics] == ["polite"]
    doc = parse_assertions_yaml((out / "assertions.json").read_text("utf-8"))
    assert doc["assertions"][0]["regex"] == "(?i)damn|hell"
    um = _unmapped(rep)
    assert "rows[]" in um  # the row with no input, kept with its values
    assert "test_cases[].metric_input" in um
    assert "metrics[]" in um  # the pause-analysis metric
    _check_native(out)


def test_coval_xlsx(tmp_path):
    from .test_import_common import _xlsx
    p = tmp_path / "set.xlsx"
    _xlsx(str(p), [["input", "expected_behaviors"], ["Ask about fees", "States the fee"]])
    rep = I.run_import("coval", file=str(p), out=str(tmp_path / "o"))
    assert rep["summary"]["tests_written"] == 1


def test_coval_api_pages_and_filters_by_test_set(tmp_path):
    def get_json(url, headers):
        assert headers["X-API-Key"] == "ck"
        u = urlparse(url)
        q = parse_qs(u.query)
        if u.path == "/v1/test-cases":
            if q.get("page_token") == ["p2"]:
                return {"test_cases": [{"id": "c2", "test_set_id": "OTHER", "input_str": "x",
                                        "expected_behaviors": ["y"]}]}
            return {"test_cases": [{"id": "c1", "test_set_id": "ts1", "name": "one",
                                    "input_str": "Ask hours", "expected_behaviors": ["Gives hours"]}],
                    "next_page_token": "p2"}
        assert u.path == "/v1/metrics" and q["include_builtin"] == ["false"]
        return {"metrics": []}

    rep = I.run_import("coval", api=True, ids=["ts1"], env={"COVAL_API_KEY": "ck"},
                       out=str(tmp_path / "o"), http=I.Http(get_json=get_json))
    assert [c["name"] for c in rep["cases"]] == ["one"]


# -------------------------------------------------------------------- vapi

def test_vapi_simulations_evals_and_tests(tmp_path):
    rep, out = _run("vapi", tmp_path)
    cases = _cases(out)
    sim = cases["Scheduling / Maria reschedules"]
    assert "polite retiree" in sim["persona"]
    assert sim["goal"].startswith("Ask to move your Tuesday booking")
    assert "Hello, is this the clinic?" in sim["goal"]  # the personality's first message
    assert "The booking was moved to Thursday: yes" in sim["success_criteria"]
    assert not any("so_99" in c for c in sim["success_criteria"])  # an id cannot be judged
    assert "scenario[].evaluations[].structuredOutputId" in _unmapped(rep)
    assert "Ask opening hours" in cases  # a scenario no simulation uses still imports
    assert sim["script"] == ["Hello, is this the clinic?"]
    ev = cases["greeting"]
    assert ev["script"] == ["Hi", "Book me for Thursday at 9"]  # the eval's user turns
    assert ev["expected_tool_calls"] == [{"name": "book_slot", "arguments": {"day": "Thursday"}}]
    assert "Pass if the agent confirms the booking time." in ev["success_criteria"]
    legacy = cases["Legacy refund test"]
    assert legacy["repeat"] == 2
    assert legacy["success_criteria"] == ["The agent offers a refund.", "The agent stays polite."]
    doc = parse_assertions_yaml((out / "assertions.json").read_text("utf-8"))
    assert [a["regex"] for a in doc["assertions"]] == ["(?i)hello|hi", "Booked\\."]
    um = _unmapped(rep)
    for field in ("scenario[].latencyExpectations", "scenario[].toolMocks",
                  "scenario[].evaluations[].metric", "personality[].assistant.voice",
                  "eval[].messages[].content", "suite[].slackWebhookUrl"):
        assert field in um, field
    _check_native(out)


def test_vapi_api_tolerates_missing_test_suite_endpoint(tmp_path):
    from hotato.capture import _HTTPStatusError
    data = json.load(open(os.path.join(FIX, "vapi", "export.json"), encoding="utf-8"))
    kinds = {"/eval/simulation/scenario": [d for d in data if "instructions" in d],
             "/eval/simulation/personality": [d for d in data if "assistant" in d],
             "/eval/simulation": [d for d in data if "scenarioId" in d],
             "/eval/simulation/suite": {"results": [d for d in data if "simulationIds" in d],
                                        "metadata": {"hasNextPage": False}},
             "/eval": {"results": [d for d in data if d.get("type") == "chat.mockConversation"],
                       "metadata": {"totalPages": 1}}}

    def get_json(url, headers):
        assert headers["Authorization"] == "Bearer vk"
        path = urlparse(url).path
        if path == "/test-suite":
            raise _HTTPStatusError("HTTP 404 from https://api.vapi.ai/test-suite", 404)
        if path.startswith("/structured-output/"):
            raise _HTTPStatusError("HTTP 404 from https://api.vapi.ai" + path, 404)
        return kinds[path]

    rep = I.run_import("vapi", api=True, env={"VAPI_API_KEY": "vk"}, out=str(tmp_path / "o"),
                       http=I.Http(get_json=get_json))
    names = {c["name"] for c in rep["cases"]}
    assert {"Scheduling / Maria reschedules", "greeting", "Ask opening hours"} <= names


# -------------------------------------------------------------- elevenlabs

def test_elevenlabs_llm_tool_simulation(tmp_path):
    rep, out = _run("elevenlabs", tmp_path)
    cases = _cases(out)
    llm = cases["Greets politely"]
    assert llm["goal"] == 'Say: "Hi"'
    assert llm["success_criteria"] == ["The agent greets the user and offers help."]
    assert llm["variables"] == {"user_name": "Maria"}
    tool = cases["Books slot"]
    assert tool["expected_tool_calls"] == [{"name": "tool_123", "arguments": {"day": "Thursday"}}]
    assert any("^09" in c for c in tool["success_criteria"])
    sim = cases["Refund flow"]
    assert "test[].simulation_max_turns" in _unmapped(rep)  # a scenario's turns are its script
    assert llm["script"] == ["Hi"]
    assert cases["Books slot"]["script"]
    assert sim["success_criteria"] == ["Agent issues or offers a refund", "Agent stays polite"]
    never = cases["Never transfers"]
    assert never["forbidden"] == ["calls the transfer_to_number tool"]
    assert "expected_tool_calls" not in never or not never["expected_tool_calls"]
    rubric = load_rubrics_file(str(out / "rubrics.json"))[0]
    assert rubric["examples"] == {"pass": "Hello! How can I help?", "fail": "What do you want?"}
    um = _unmapped(rep)
    assert "test[].chat_history[]" in um  # the recorded agent turn
    assert "test[].success_examples[]" in um  # the second example does not fit a rubric
    assert "test[].tool_mock_config" in um
    _check_native(out)


def test_elevenlabs_api_lists_then_gets(tmp_path):
    tests = {t["id"]: t for t in json.load(open(os.path.join(FIX, "elevenlabs", "tests.json"),
                                                encoding="utf-8"))}
    got = []

    def get_json(url, headers):
        assert headers["xi-api-key"] == "xk"
        u = urlparse(url)
        if u.path == "/v1/convai/agent-testing":
            if parse_qs(u.query).get("cursor") == ["n2"]:
                return {"tests": [{"id": "t_sim", "entity_type": "test"},
                                  {"id": "folder1", "entity_type": "folder"}],
                        "has_more": False}
            return {"tests": [{"id": "t_llm", "entity_type": "test"}], "has_more": True,
                    "next_cursor": "n2"}
        tid = u.path.rsplit("/", 1)[-1]
        got.append(tid)
        return tests[tid]

    rep = I.run_import("elevenlabs", api=True, env={"ELEVENLABS_API_KEY": "xk"},
                       out=str(tmp_path / "o"), http=I.Http(get_json=get_json))
    assert got == ["t_llm", "t_sim"]  # the folder is not fetched
    assert rep["summary"]["tests_written"] == 2


# ------------------------------------------------------------------ cekura

def test_cekura_scenarios_and_metrics(tmp_path):
    rep, out = _run("cekura", tmp_path)
    cases = _cases(out)
    c = cases["scheduling/reschedule/Reschedule"]
    assert c["persona"].startswith("Calm Maria")
    assert "language: en" in c["persona"]
    assert 'Open the call with: "Hi, I need to move my appointment."' in c["goal"]
    assert c["success_criteria"] == ["Agent confirms the new Thursday slot."]
    assert c["variables"] == {"patient_id": "P-1"}
    assert c["script"] == ["Hi, I need to move my appointment."]
    assert rep["summary"]["tests_incomplete"] == 1  # the branch scenario with no outcome
    rubrics = {r["id"]: r for r in load_rubrics_file(str(out / "rubrics.json"))}
    assert set(rubrics) == {"confirms-slot", "csat"}
    um = _unmapped(rep)
    assert "metric[]" in um  # the Python metric, code kept in the report
    assert "scenario[].conditional_actions" in um
    assert "scenario[].max_duration" in um
    python_metric = [u for u in rep["unmapped"] if "Python metric" in u["reason"]][0]
    assert "def evaluate" in json.dumps(python_metric["value"])
    _check_native(out)


def test_cekura_api_pages_by_number(tmp_path):
    def get_json(url, headers):
        assert headers["X-CEKURA-API-KEY"] == "kk"
        u = urlparse(url)
        q = parse_qs(u.query)
        if u.path == "/test_framework/v2/scenarios/":
            assert q["agent_id"] == ["123"]
            if q["page"] == ["1"]:
                return {"count": 2, "next": "x", "results": [
                    {"id": 1, "name": "a", "personality": 5, "instructions": "Ask A",
                     "expected_outcome_prompt": "Answers A"}]}
            return {"count": 2, "next": None, "results": [
                {"id": 2, "name": "b", "personality": 5, "instructions": "Ask B",
                 "expected_outcome_prompt": "Answers B"}]}
        if u.path == "/test_framework/v2/metrics/":
            return []
        return {"results": [{"id": 5, "name": "Calm Maria", "description": "Speaks slowly."}],
                "next": None}

    rep = I.run_import("cekura", api=True, ids=["123"], env={"CEKURA_API_KEY": "kk"},
                       out=str(tmp_path / "o"), http=I.Http(get_json=get_json))
    cases = _cases(tmp_path / "o")
    assert set(cases) == {"a", "b"}
    assert cases["a"]["persona"] == "Calm Maria. Speaks slowly."
    assert rep["summary"]["tests_written"] == 2


# --------------------------------------------------------------------- CLI

def test_cli_import_text_and_json(tmp_path, capsys):
    out = tmp_path / "bj"
    assert cli.main(["import", "bluejay", os.path.join(FIX, "bluejay"),
                     "--out", str(out)]) == 0
    text = capsys.readouterr().out
    assert "NOT mapped" in text and "agents[].system_prompt" in text
    assert "hotato suite run is offline" in text and "hotato simulate " in text
    assert "hotato judge run --rubrics " in text
    assert "hotato test run" not in text
    # a second run into the same directory is refused without --force
    assert cli.main(["import", "bluejay", os.path.join(FIX, "bluejay"),
                     "--out", str(out)]) == 2
    capsys.readouterr()
    assert cli.main(["import", "bluejay", os.path.join(FIX, "bluejay"), "--out", str(out),
                     "--force", "--format", "json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["kind"] == "hotato.import-report" and doc["tool"] == "hotato"


def test_cli_import_usage_errors(tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("VAPI_API_KEY", raising=False)
    assert cli.main(["import", "vapi", "--api", "--out", str(tmp_path / "o")]) == 2
    assert "$VAPI_API_KEY" in capsys.readouterr().err
    assert cli.main(["import", "vapi", "--out", str(tmp_path / "o")]) == 2
    capsys.readouterr()
    assert cli.main(["import", "coval", str(tmp_path / "missing.csv")]) == 2
    capsys.readouterr()


def test_cli_import_help_lists_every_vendor(capsys):
    with pytest.raises(SystemExit):
        cli.main(["import", "--help"])
    out = capsys.readouterr().out
    for v in I.VENDORS:
        assert v in out
    assert "Exit codes:" in out


def test_every_vendor_module_names_its_sources():
    for v in I.VENDORS:
        mod = I.vendor_module(v)
        assert mod.TITLE and mod.BASE_URL.startswith("https://") and mod.ENV_KEYS
        assert "http" in (mod.__doc__ or "")  # the documented format's source URL


def test_import_report_masks_webhooks_and_credentials(tmp_path):
    # hotato-tests/ is a folder people commit: a Slack webhook or a key carried over
    # from the vendor export must not land in import-report.json in the clear.
    rep, out = _run("vapi", tmp_path)
    text = (out / "import-report.json").read_text("utf-8")
    assert "hooks.example/x" not in text
    entry = [u for u in json.loads(text)["unmapped"] if u.get("field", "").endswith("slackWebhookUrl")]
    assert entry and all(u["value"] == _emit.MASKED_TEXT for u in entry)


def test_secret_masking_rules():
    m, mask = _emit._redact_report_values, _emit.MASKED_TEXT
    slack = "https://hooks." + "slack.com/services/T/B/C"
    assert m({"field": "x.slackWebhookUrl", "value": slack})["value"] == mask
    assert m({"field": "x.note", "value": "post to " + slack})["value"] == mask
    assert m({"field": "x.headers", "value": {"Authorization": "Bearer abc", "X-Trace": "1"}})["value"] == \
        {"Authorization": mask, "X-Trace": "1"}
    assert m({"field": "x.note", "value": "call https://api.example.com/v1?api_key=abc123"})["value"] == mask
    assert m({"field": "x.note", "value": "sk-abcdefghijklmnop"})["value"] == mask
    # ordinary content stays readable
    assert m({"field": "scenario[].latencyExpectations", "value": {"p95_ms": 900}})["value"] == {"p95_ms": 900}
    assert m({"field": "x.instructions", "value": "Ask to move your Tuesday booking"})["value"] == \
        "Ask to move your Tuesday booking"
    assert m({"field": "x.monkey", "value": "banana"})["value"] == "banana"
