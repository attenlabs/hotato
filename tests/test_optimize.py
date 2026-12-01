"""hotato optimize: the reflective prompt search and the turn-taking settings
search, end to end with a stub LLM and the offline rule agent."""

import json
import os
import re
from importlib import resources

import pytest

from hotato import cli
from hotato import sim_test as st
from hotato.optimize import audit as oaudit
from hotato.optimize import prompt_search as ps
from hotato.optimize import report as orep
from hotato.optimize import targets as otargets
from hotato.optimize import turn_search as ts

SEED_PROMPT = (
    "You are the support agent for Acme Outfitters.\n"
    "When the caller asks about hours, say: We are open nine to five every day.\n"
    "Otherwise, say: Let me check on that for you.\n"
)
REFUND_RULE = ("When the caller mentions refund, say: Your refund has been issued "
               "to your card, and call tool issue_refund")
OPENING = {
    "Get a refund for order A-1": "Hi, I want a refund for order A-1.",
    "Find out the opening hours": "What are your hours this week?",
}
NEEDS = {
    "The agent confirms the refund was issued": "your refund has been issued",
    "The agent states the opening hours": "open nine to five every day",
}


class StubLLM(st.LLM):
    """Plays caller, judge, reflection model and (for --target llm) agent,
    from the system prompt it is given. Fully deterministic."""
    provider, model = "stub", "stub-1"

    def __init__(self, reflections=()):
        self.reflections = list(reflections)
        self.calls = {"caller": 0, "judge": 0, "reflect": 0, "agent": 0}

    def chat(self, system, messages):
        if system.startswith("You are role-playing the CALLER"):
            self.calls["caller"] += 1
            if any(m["role"] == "assistant" for m in messages):
                return "Thanks, that is all. [END:goal_reached]"
            goal = re.search(r"Your goal: (.+)", system).group(1).strip()
            return OPENING[goal]
        if system.startswith("You grade a transcript"):
            self.calls["judge"] += 1
            user = messages[0]["content"]
            transcript, items = user.split("\n\nITEMS:\n")
            agent_text = " ".join(
                line[len("AGENT: "):] for line in transcript.splitlines()
                if line.startswith("AGENT: ")).lower()
            out = []
            for line in items.splitlines():
                m = re.match(r"(\d+)\. \[(\w+)\] (.+)", line)
                need = NEEDS[m.group(3)]
                ok = need in agent_text
                out.append({"id": int(m.group(1)), "verdict": "pass" if ok else "fail",
                            "confidence": 0.9, "evidence": need if ok else "",
                            "explanation": "said it" if ok else "never said it"})
            return json.dumps(out)
        if system == ps.REFLECT_SYSTEM:
            self.calls["reflect"] += 1
            if self.reflections:
                return self.reflections.pop(0)
            return json.dumps({"rationale": "nothing", "edits": []})
        self.calls["agent"] += 1
        if "refund" in system.lower() and "refund" in messages[-1]["content"].lower():
            return "Your refund has been issued to your card."
        if "hours" in messages[-1]["content"].lower():
            return "We are open nine to five every day."
        return "Let me check on that for you."


def _cases():
    out = []
    for i, (name, goal, crit) in enumerate([
        ("refund request", "Get a refund for order A-1",
         "The agent confirms the refund was issued"),
        ("store hours", "Find out the opening hours", "The agent states the opening hours"),
    ]):
        c = st.parse_case({"name": name, "persona": "a customer", "goal": goal,
                           "success_criteria": [crit], "repeat": 1}, f"case{i}")
        c["case_id"] = st._slug(name)
        out.append(c)
    return out


def _append_refund():
    return json.dumps({"rationale": "the refund case never confirms the refund",
                       "edits": [{"op": "append", "text": REFUND_RULE}]})


def _search(stub, **kw):
    kw.setdefault("budget", 20)
    return ps.run_prompt_search(
        prompt=SEED_PROMPT, cases=_cases(), target_factory=otargets.OfflineRuleAgent,
        caller_llm=stub, judge_llm=stub, reflection_llm=stub, target_label="offline", **kw)


# --- the offline rule agent ---------------------------------------------------

def test_offline_agent_answers_from_the_prompt_rules():
    agent = otargets.OfflineRuleAgent(SEED_PROMPT + REFUND_RULE + "\n")
    reply = agent.send("I need a REFUND please")
    assert reply.text == "Your refund has been issued to your card"
    assert reply.tool_calls == [{"name": "issue_refund", "arguments": {}}]
    assert agent.send("what are your hours?").text == "We are open nine to five every day."
    assert agent.send("hello").text == "Let me check on that for you."
    assert otargets.OfflineRuleAgent("no rules here").send("hi").text == \
        otargets.FALLBACK_REPLY


def test_parse_rules_reads_alternatives_and_ignores_other_lines():
    parsed = otargets.parse_rules(
        "Be kind.\n- If the caller says 'cancel' or stop, reply: Okay, cancelled.\n")
    assert parsed["rules"] == [{"phrases": ["cancel", "stop"], "reply": "Okay, cancelled.",
                                "tool": None}]


def test_target_factory_validates_before_any_request():
    assert otargets.make_target_factory("offline") is otargets.OfflineRuleAgent
    with pytest.raises(ValueError, match="egress-opt-in"):
        otargets.make_target_factory("chat:http://agent.example.com/turn")
    with pytest.raises(ValueError, match="--target"):
        otargets.make_target_factory("vapi:abc")
    f = otargets.make_target_factory("chat:http://127.0.0.1:9/turn")
    assert f("P").prompt == "P"


# --- edits and the Pareto set ---------------------------------------------------

def test_apply_edits_is_exact_and_skips_what_does_not_match():
    text, applied, skipped = ps.apply_edits("a\nb\nb\n", [
        {"op": "append", "text": "c"},
        {"op": "replace", "find": "a", "with": "A"},
        {"op": "replace", "find": "b", "with": "B"},
        {"op": "delete", "find": "zzz"},
        {"op": "rename"}, "junk",
    ])
    assert text == "A\nb\nb\nc\n"
    assert [a["op"] for a in applied] == ["append", "replace"]
    reasons = [s["reason"] for s in skipped]
    assert "find text occurs 2 times" in reasons
    assert "find text not in the prompt" in reasons
    assert "unknown op 'rename'" in reasons and "not an object" in reasons


def test_pareto_front_keeps_case_leaders_and_drops_dominated():
    ids = ["x", "y"]
    cands = [
        {"id": "c0", "scores": {"x": 0.0, "y": 1.0}},
        {"id": "c1", "scores": {"x": 1.0, "y": 0.0}},
        {"id": "c2", "scores": {"x": 0.5, "y": 0.5}},
        {"id": "c3", "scores": {"x": 1.0, "y": 0.0}},
    ]
    front = ps.pareto_front(cands, ids)
    assert [c["id"] for c in front] == ["c0", "c1"]
    assert front[1]["leads"] == ["x"]
    cands.append({"id": "c4", "scores": {"x": 1.0, "y": 1.0}})
    assert [c["id"] for c in ps.pareto_front(cands, ids)] == ["c4"]


# --- the prompt search ------------------------------------------------------------

def test_failing_case_flips_to_passing_with_the_offline_simulator():
    stub = StubLLM([_append_refund()])
    log = oaudit.AuditLog()
    res = _search(stub, audit=log)
    assert res["outcome"] == "improved"
    assert res["stopped"] == "every case passes"
    by = {c["case_id"]: c for c in res["per_case"]}
    assert by["refund-request"]["before"] == "0/1"
    assert by["refund-request"]["after"] == "1/1"
    assert by["refund-request"]["status"] == "fixed"
    assert by["store-hours"]["status"] == "unchanged"
    assert res["best"] == "c1" and res["pareto_front"] == ["c1"]
    assert "+" + REFUND_RULE in res["diff"]
    assert res["best_prompt"].endswith(REFUND_RULE + "\n")
    assert res["current_mean_pass_rate"] == 0.5 and res["best_mean_pass_rate"] == 1.0
    # seed: 2 rollouts; child: 1 minibatch + 1 full
    assert res["budget"] == {"unit": "rollouts", "limit": 20, "used": 4}
    events = [e["event"] for e in log.events]
    assert events[0] == "candidate" and events[-1] == "stop"
    assert {"evaluate", "reflect", "accept"} <= set(events)
    child = [e for e in log.events if e["event"] == "candidate"][1]
    assert child["prompt"] == res["best_prompt"]
    assert child["prompt_sha256"] == oaudit.sha256_text(res["best_prompt"])
    reflect = next(e for e in log.events if e["event"] == "reflect")
    assert "never said it" in reflect["message"] and "store-hours" in reflect["message"]


def test_same_seed_same_search():
    a = _search(StubLLM([_append_refund()]), seed=7)
    b = _search(StubLLM([_append_refund()]), seed=7)
    assert a == b


def test_child_that_breaks_a_passing_case_is_rejected_then_a_fix_is_accepted():
    breaking = json.dumps({"rationale": "swap", "edits": [{
        "op": "replace",
        "find": "When the caller asks about hours, say: We are open nine to five every day.",
        "with": REFUND_RULE}]})
    log = oaudit.AuditLog()
    res = _search(StubLLM([breaking, _append_refund()]), audit=log)
    statuses = {c["id"]: c["status"] for c in res["candidates"]}
    assert statuses == {"c0": "seed", "c1": "rejected", "c2": "accepted"}
    assert "did not beat the parent" in res["candidates"][1]["reason"]
    assert res["best"] == "c2" and res["outcome"] == "improved"
    rejects = [e for e in log.events if e["event"] == "reject"]
    assert rejects and rejects[0]["candidate"] == "c1"


def test_no_usable_proposal_ends_on_the_proposal_limit_with_no_improvement():
    res = _search(StubLLM(["not json", json.dumps({"edits": [{"op": "delete", "find": "zz"}]})]),
                  max_proposals=3)
    assert res["stopped"] == "proposal limit reached"
    assert res["outcome"] == "no improvement"
    assert res["best"] == "c0" and res["diff"] == ""
    reasons = [c.get("reason") for c in res["candidates"][1:]]
    assert reasons == ["unparseable reply", "no edit applied", "no edit applied"]
    doc = orep.build_document(run_id="r", seed=0, started_at="t", prompt=res,
                              turn_taking=None, files={})
    assert doc["exit_code"] == 1


def test_budget_below_one_scoring_is_refused():
    with pytest.raises(st.SimError, match="below the 2 rollouts"):
        _search(StubLLM(), budget=1)


def test_budget_stops_the_search():
    # a rejected proposal spends a minibatch; the next one no longer fits
    res = _search(StubLLM([json.dumps({"edits": [{"op": "append", "text": "Be brief."}]})]),
                  budget=4, minibatch=2)
    assert res["stopped"] == "budget spent"
    assert res["budget"]["used"] <= 4


def test_llm_target_flips_the_failing_case_too():
    stub = StubLLM([_append_refund()])
    res = ps.run_prompt_search(
        prompt=SEED_PROMPT, cases=_cases(),
        target_factory=otargets.make_target_factory("llm", agent_llm=stub),
        caller_llm=stub, judge_llm=stub, reflection_llm=stub, budget=20,
        target_label="llm")
    assert res["outcome"] == "improved"
    assert stub.calls["agent"] > 0


def test_cases_rebuilt_from_a_testrun_result(tmp_path):
    doc = {"schema": st.SCHEMA, "cases": [{
        "case_id": "refund-request", "name": "refund request", "persona": "a customer",
        "goal": "Get a refund for order A-1", "repeats": 2,
        "criteria": [{"name": "The agent confirms the refund was issued", "pass_rate": 0.0},
                     {"name": "forbidden: promise a date", "pass_rate": 1.0},
                     {"name": "tool_call: issue_refund", "pass_rate": 0.0}]}]}
    p = tmp_path / "result.json"
    p.write_text(json.dumps(doc))
    (case,) = ps.load_prompt_cases(str(p))
    assert case["case_id"] == "refund-request" and case["repeat"] == 2
    assert case["success_criteria"] == ["The agent confirms the refund was issued"]
    assert case["forbidden"] == ["promise a date"]
    assert case["expected_tool_calls"] == [{"name": "issue_refund", "arguments": {}}]


# --- the CLI ----------------------------------------------------------------------

def _write_inputs(tmp_path):
    (tmp_path / "prompt.txt").write_text(SEED_PROMPT)
    cdir = tmp_path / "cases"
    cdir.mkdir()
    for c in _cases():
        (cdir / f"{c['case_id']}.json").write_text(json.dumps({
            "name": c["name"], "persona": c["persona"], "goal": c["goal"],
            "success_criteria": c["success_criteria"], "repeat": 1}))
    return str(tmp_path / "prompt.txt"), str(cdir)


def test_cli_offline_run_writes_the_diff_and_the_audit_log(tmp_path, monkeypatch, capsys):
    stub = StubLLM([_append_refund()])
    monkeypatch.setattr(st, "make_llm", lambda **kw: stub)
    prompt, cases = _write_inputs(tmp_path)
    out = tmp_path / "out"
    rc = cli.main(["optimize", "--prompt", prompt, "--cases", cases,
                   "--target", "offline", "--out", str(out)])
    text = capsys.readouterr().out
    assert rc == 0
    assert "refund-request" in text and "fixed" in text
    assert "Nothing was applied to any agent or platform." in text
    assert (out / "prompt.diff").read_text().count("+" + REFUND_RULE) == 1
    assert (out / "best-prompt.txt").read_text().endswith(REFUND_RULE + "\n")
    rows = [json.loads(line) for line in (out / "audit.jsonl").read_text().splitlines()]
    assert rows[0]["event"] == "start" and rows[-1]["event"] == "stop"
    assert [r["seq"] for r in rows] == list(range(len(rows)))
    doc = json.loads((out / "optimize.json").read_text())
    assert doc["schema"] == orep.SCHEMA and doc["applied"] is False
    assert doc["exit_code"] == 0


def test_cli_json_format_and_usage_errors(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(st, "make_llm", lambda **kw: StubLLM())
    prompt, cases = _write_inputs(tmp_path)
    rc = cli.main(["optimize", "--prompt", prompt, "--cases", cases, "--target",
                   "offline", "--max-proposals", "1", "--out", str(tmp_path / "o"),
                   "--format", "json"])
    doc = json.loads(capsys.readouterr().out)
    assert rc == 1 and doc["prompt"]["outcome"] == "no improvement"
    assert cli.main(["optimize", "--out", str(tmp_path / "o2")]) == 2
    assert cli.main(["optimize", "--prompt", prompt, "--out", str(tmp_path / "o3")]) == 2


def test_cli_refuses_an_off_box_model_without_opt_in(tmp_path, capsys):
    prompt, cases = _write_inputs(tmp_path)
    rc = cli.main(["optimize", "--prompt", prompt, "--cases", cases,
                   "--judge-provider", "anthropic", "--out", str(tmp_path / "o")])
    assert rc == 2
    assert "judge-egress-opt-in" in capsys.readouterr().err


def test_optimize_is_in_the_exit_code_table():
    assert [c for c, _ in cli._EXIT_CODES["optimize"]] == [0, 1, 2]


# --- the turn-taking search ---------------------------------------------------------

def _turn_doc(**over):
    doc = {
        "schema": ts.TURN_CASES_SCHEMA, "stack": "vapi",
        "settings": {"interrupt_voice_seconds": 0.4, "interrupt_min_words": 0},
        "cases": [
            {"id": "short-stop", "expect": "yield", "caller_speech_sec": 0.32,
             "measured": {"did_yield": False}},
            {"id": "slow-yield", "expect": "yield", "caller_speech_sec": 1.2,
             "measured": {"did_yield": True, "seconds_to_yield": 0.6, "talk_over_sec": 0.55},
             "max_time_to_yield_sec": 0.55},
            {"id": "uh-huh", "expect": "hold", "caller_speech_sec": 0.15,
             "measured": {"did_yield": False}},
        ],
    }
    doc.update(over)
    return doc


def _turn(tmp_path, doc=None, **kw):
    p = tmp_path / "turn.json"
    p.write_text(json.dumps(doc or _turn_doc()))
    cases, stack, settings = ts.load_turn_cases(str(p))
    return ts.run_turn_search(cases=cases, stack=kw.pop("stack", stack),
                              settings=settings, **kw)


def test_turn_search_finds_the_smallest_safe_setting(tmp_path):
    res = _turn(tmp_path)
    assert res["model"] == "interruption-gate"
    assert res["changes"] == [{
        "field": "stopSpeakingPlan.voiceSeconds", "key": "interrupt_voice_seconds",
        "from": 0.4, "to": 0.3, "basis": res["changes"][0]["basis"]}]
    by = {c["id"]: c for c in res["per_case"]}
    assert by["short-stop"]["status"] == "fixed"
    assert by["short-stop"]["predicted"]["seconds_to_yield"] == 0.5  # median remainder 0.2
    assert by["slow-yield"]["status"] == "fixed"
    assert by["slow-yield"]["predicted"]["seconds_to_yield"] == 0.5
    assert by["uh-huh"]["status"] == "unchanged" and by["uh-huh"]["after"] == "pass"
    assert res["current_passes"] == 1 and res["best_passes"] == 3
    assert res["outcome"] == "improved"
    # numWords is held: no case carries a word count
    assert [f["key"] for f in res["fields"]] == ["interrupt_voice_seconds"]
    assert any("word count" in n for n in res["notes"])
    # 0.1 would stop on the backchannel: it is on no safe path
    assert res["best_settings"] == {"interrupt_voice_seconds": 0.3}


def test_turn_search_word_gate_with_word_counts(tmp_path):
    doc = _turn_doc(settings={"interrupt_voice_seconds": 0.1, "interrupt_min_words": 0})
    doc["cases"] = [
        {"id": "stop-now", "expect": "yield", "caller_speech_sec": 0.8, "caller_words": 3,
         "measured": {"did_yield": True, "seconds_to_yield": 0.3, "talk_over_sec": 0.3}},
        {"id": "yeah", "expect": "hold", "caller_speech_sec": 0.3, "caller_words": 1,
         "measured": {"did_yield": True, "seconds_to_yield": 0.3, "talk_over_sec": 0.3}},
    ]
    res = _turn(tmp_path, doc)
    assert {c["field"]: c["to"] for c in res["changes"]} == {"stopSpeakingPlan.numWords": 2}
    assert all(c["after"] == "pass" for c in res["per_case"])


def test_turn_search_lists_unexplained_cases_and_refuses_unmodelled_stacks(tmp_path):
    doc = _turn_doc()
    doc["cases"].append({"id": "odd", "expect": "yield", "caller_speech_sec": 2.0,
                         "measured": {"did_yield": False}})
    res = _turn(tmp_path, doc)
    assert [u["id"] for u in res["unmodelled"]] == ["odd"]
    assert "did not stop" in res["unmodelled"][0]["reason"]
    with pytest.raises(ts.TurnSearchError, match="unitless"):
        _turn(tmp_path, stack="retell")
    with pytest.raises(ts.TurnSearchError, match="--settings"):
        _turn(tmp_path, _turn_doc(settings={}))


def test_turn_search_with_no_regression_free_setting_keeps_the_current_one(tmp_path):
    # case a was captured at 0.1 and only yields below 0.15; the hold case
    # stops at 0.1 or less, so every setting regresses one of them
    doc = _turn_doc(settings={"interrupt_voice_seconds": 0.2, "interrupt_min_words": 0})
    doc["cases"] = [
        {"id": "a", "expect": "yield", "caller_speech_sec": 0.15,
         "settings": {"interrupt_voice_seconds": 0.1},
         "measured": {"did_yield": True, "seconds_to_yield": 0.3, "talk_over_sec": 0.3}},
        {"id": "b", "expect": "hold", "caller_speech_sec": 0.12,
         "measured": {"did_yield": False}},
    ]
    res = _turn(tmp_path, doc)
    assert res["changes"] == [] and res["best"] == "t0"
    assert res["outcome"] == "nothing to fix"


def test_turn_inputs_with_the_wrong_shape_are_usage_errors(tmp_path):
    doc = _turn_doc()
    doc["cases"][0]["measured"] = "yes"
    with pytest.raises(ts.TurnSearchError, match="measured.did_yield"):
        _turn(tmp_path, doc)
    with pytest.raises(ts.TurnSearchError, match="stack must be a string"):
        _turn(tmp_path, _turn_doc(stack=["vapi"]))
    bundle = tmp_path / "b.hotato"
    (bundle / "evidence").mkdir(parents=True)
    (bundle / "evidence" / "frames.jsonl").write_text('{"caller_active": true}\n')
    with pytest.raises(ts.TurnSearchError, match="unreadable frame evidence"):
        ts._caller_speech_sec(str(bundle), 0.0)


def test_turn_search_budget_and_seed(tmp_path):
    res = _turn(tmp_path, budget=2)
    assert res["stopped"] == "budget spent" and res["budget"]["used"] == 2
    assert _turn(tmp_path, seed=3) == _turn(tmp_path, seed=3)


def test_cli_turn_cases(tmp_path, capsys):
    p = tmp_path / "turn.json"
    p.write_text(json.dumps(_turn_doc()))
    rc = cli.main(["optimize", "--turn-cases", str(p), "--out", str(tmp_path / "o")])
    text = capsys.readouterr().out
    assert rc == 0
    assert "change: stopSpeakingPlan.voiceSeconds 0.4 -> 0.3" in text
    assert "predicted by the offline interruption-gate model" in text
    best = json.loads((tmp_path / "o" / "best-settings.json").read_text())
    assert best["settings"] == {"interrupt_voice_seconds": 0.3}


def test_turn_cases_from_a_pinned_contract(tmp_path, monkeypatch):
    from hotato import attest, contract
    monkeypatch.delenv(attest.ATTEST_KEY_ENV, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    audio = str(resources.files("hotato").joinpath(
        "data", "audio", "01-hard-interruption.example.wav"))
    contract.create_contract(
        stereo=audio, contract_id="slow-stop", expect="yield",
        out_dir=str(tmp_path / "contracts"), onset_sec=2.40, stack="vapi",
        max_time_to_yield_sec=0.3,
        config_snapshot={"stack": "vapi", "note": "test",
                         "config": {"turn_taking": {"interrupt_voice_seconds": 0.2,
                                                    "interrupt_min_words": 0}}})
    cases, stack = ts.cases_from_contracts(str(tmp_path / "contracts"))
    assert stack == "vapi"
    (case,) = cases
    assert case["expect"] == "yield" and case["measured"]["did_yield"] is True
    assert case["caller_speech_sec"] and case["caller_speech_sec"] > 0.2
    assert case["settings"] == {"interrupt_voice_seconds": 0.2, "interrupt_min_words": 0}
    res = ts.run_turn_search(cases=cases, stack=stack)
    assert res["per_case"][0]["before"] == "fail"
    assert res["per_case"][0]["after"] == "pass"
    assert res["changes"][0]["to"] == 0.1
    assert os.path.basename(case["source"]) == "slow-stop.hotato"
