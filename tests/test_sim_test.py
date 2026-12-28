"""hotato test run (simulated conversations): fake agent + fake judge, no network."""
import json

import pytest

from hotato import sim_test as S


class FakeAgent(S.AgentTarget):
    stack, id, reports_tool_calls = "fake", "a1", True

    def __init__(self, replies=None, calls=None, fail=False):
        self.replies = replies or ["Hello, how can I help?", "Your refund is on its way."]
        self.calls, self.fail, self.n = calls or [], fail, 0

    def start(self, case):
        self.n = 0

    def send(self, text):
        if self.fail:
            raise S.SimError("agent down")
        r = self.replies[min(self.n, len(self.replies) - 1)]
        self.n += 1
        return S.AgentReply(r, list(self.calls) if self.n == 1 else [])


class FakeLLM(S.LLM):
    """Caller lines, then a judge JSON; the judge is told apart by its system prompt."""
    provider, model = "fake", "m1"

    def __init__(self, caller=None, verdicts=None):
        self.caller = list(caller or ["Hi, my order is broken.", "Thanks!" + S.END_REACHED])
        self.verdicts, self.i = verdicts, 0

    def chat(self, system, messages):
        if system.startswith("You grade"):
            if callable(self.verdicts):
                return json.dumps(self.verdicts())
            return json.dumps(self.verdicts)
        if len(messages) == 1:  # a fresh conversation
            self.i = 0
        line = self.caller[min(self.i, len(self.caller) - 1)]
        self.i += 1
        return line


CASE = {"name": "Refund", "persona": "angry {{who}}", "goal": "get refund",
        "success_criteria": ["agent offers refund"], "forbidden": ["insults"],
        "variables": {"who": "bob"}, "max_turns": 4, "repeat": 2}


def _case(**over):
    c = S.parse_case({**CASE, **over}, "x.json")
    c["case_id"] = "refund"
    return c


def _good():
    return [{"id": 0, "verdict": "pass", "confidence": 0.9,
             "evidence": "Your refund is on its way.", "explanation": "ok"},
            {"id": 1, "verdict": "pass", "confidence": 0.8, "evidence": "",
             "explanation": "no insults"}]


def test_parse_defaults_and_substitution():
    c = S.parse_case({"persona": "p {{a}}", "goal": "g", "success_criteria": ["x"],
                      "variables": {"a": 1}}, "f")
    assert c["persona"] == "p 1" and c["max_turns"] == 12 and c["repeat"] == 3


@pytest.mark.parametrize("bad", [
    {"persona": "p", "goal": "g"},
    {"persona": "p", "goal": "g", "success_criteria": ["x"], "sucess": 1},
    {"persona": "p {{missing}}", "goal": "g", "success_criteria": ["x"]},
    {"persona": "p", "goal": "g", "success_criteria": ["x"], "max_turns": 0},
])
def test_parse_refuses(bad):
    with pytest.raises(S.SimError):
        S.parse_case(bad, "f")


def test_run_pass_and_schema():
    llm = FakeLLM(verdicts=_good())
    res = S.run_cases([_case()], FakeAgent(), llm, llm)
    c = res["cases"][0]
    assert res["schema"] == "hotato.testrun.v1"
    assert (c["repeats"], c["passed"], c["pass_all"], c["pass_rate"]) == (2, 2, True, 1.0)
    run = c["runs"][0]
    assert [t["role"] for t in run["transcript"]] == ["caller", "agent", "caller", "agent"]
    assert run["error"] is None and set(run["verdicts"][0]) == {
        "criterion", "verdict", "confidence", "evidence", "explanation"}
    assert res["summary"] == {"cases": 1, "pass_rate": 1.0, "pass_all": 1}
    assert S.exit_code(res) == 0
    assert "PASS" in S.render_text(res) and "<table>" in S.render_html(res)


def test_pass_without_real_quote_is_unknown():
    v = _good()
    v[0]["evidence"] = "something never said"
    llm = FakeLLM(verdicts=v)
    res = S.run_cases([_case()], FakeAgent(), llm, llm, repeat=1)
    first = res["cases"][0]["runs"][0]["verdicts"][0]
    assert first["verdict"] == "unknown" and first["evidence"] == ""
    assert res["cases"][0]["pass_all"] is False and S.exit_code(res) == 1


def test_missing_verdict_is_unknown_and_forbidden_fail():
    v = [{"id": 1, "verdict": "fail", "confidence": 1, "evidence": "Hello, how can I help?",
          "explanation": "rude"}]
    llm = FakeLLM(verdicts=v)
    run = S.run_cases([_case()], FakeAgent(), llm, llm, repeat=1)["cases"][0]["runs"][0]
    assert [x["verdict"] for x in run["verdicts"]] == ["unknown", "fail"]
    assert run["verdicts"][1]["criterion"] == "forbidden: insults"


def test_tool_calls_deterministic():
    case = _case(expected_tool_calls=["lookup", {"name": "refund", "arguments": {"id": "7"}}],
                 success_criteria=[], forbidden=[])
    calls = [{"name": "lookup", "arguments": {}}, {"name": "refund", "arguments": {"id": 7, "x": 1}}]
    llm = FakeLLM(verdicts=[])
    ok = S.run_cases([case], FakeAgent(calls=calls), llm, llm, repeat=1)
    assert ok["cases"][0]["pass_all"] is True
    missing = S.run_cases([case], FakeAgent(calls=calls[:1]), llm, llm, repeat=1)
    assert missing["cases"][0]["runs"][0]["verdicts"][1]["verdict"] == "fail"
    silent = FakeAgent(calls=calls)
    silent.reports_tool_calls = False
    unk = S.run_cases([case], silent, llm, llm, repeat=1)
    assert {v["verdict"] for v in unk["cases"][0]["runs"][0]["verdicts"]} == {"unknown"}


def test_repeats_pass_rate_and_not_pass_all():
    state = {"n": 0}

    def verdicts():
        state["n"] += 1
        v = _good()
        if state["n"] == 2:
            v[0].update(verdict="fail", evidence="")
        return v

    llm = FakeLLM(verdicts=verdicts)
    c = S.run_cases([_case(repeat=4)], FakeAgent(), llm, llm)["cases"][0]
    assert (c["passed"], c["pass_rate"], c["pass_all"]) == (3, 0.75, False)
    assert c["criteria"][0] == {"name": "agent offers refund", "pass_rate": 0.75}
    assert c["criteria"][1]["pass_rate"] == 1.0


def test_max_turns_and_agent_error_recorded():
    llm = FakeLLM(caller=["still here"], verdicts=_good())
    run = S.run_one(_case(max_turns=3), FakeAgent(), llm, llm, 0)
    assert len([t for t in run["transcript"] if t["role"] == "caller"]) == 3
    bad = S.run_one(_case(), FakeAgent(fail=True), llm, llm, 0)
    assert bad["error"] == "agent down"
    res = S.run_cases([_case()], FakeAgent(fail=True), llm, llm, repeat=1)
    assert res["cases"][0]["pass_all"] is False


def test_egress_refusals_before_any_request():
    with pytest.raises(ValueError):
        S.make_llm("anthropic", env={"ANTHROPIC_API_KEY": "k"})
    with pytest.raises(ValueError):
        S.make_llm("openai", base_url="https://example.com/v1", env={})
    with pytest.raises(S.SimError):
        S.make_agent("vapi:abc")
    with pytest.raises(ValueError):
        S.make_agent("https://example.com/chat")
    assert S.make_llm("ollama", env={}).provider == "ollama"
    assert S.make_llm("openai", base_url="http://localhost:8000/v1", env={}).provider == "openai"
    assert isinstance(S.make_llm("gemini", egress_opt_in=True, env={}), S.GeminiLLM)


def test_provider_request_shapes(monkeypatch):
    seen = []

    def fake_post(url, payload, headers, subject, timeout=None):
        seen.append((url, payload, headers))
        if "anthropic" in subject:
            return {"content": [{"type": "text", "text": "A"}]}
        if "gemini" in subject:
            return {"candidates": [{"content": {"parts": [{"text": "G"}]}}]}
        return {"choices": [{"message": {"content": "O"}}]}

    monkeypatch.setattr(S, "_post_json", fake_post)
    msgs = [{"role": "user", "content": "hi"}]
    assert S.make_llm("anthropic", egress_opt_in=True, env={"ANTHROPIC_API_KEY": "k"}).chat("s", msgs) == "A"
    assert S.make_llm("gemini", egress_opt_in=True, env={"GEMINI_API_KEY": "k"}).chat("s", msgs) == "G"
    assert S.make_llm("openai", egress_opt_in=True, env={"OPENAI_API_KEY": "k"}).chat("s", msgs) == "O"
    assert seen[0][0].endswith("/v1/messages") and seen[0][2]["x-api-key"] == "k"
    assert ":generateContent" in seen[1][0] and seen[1][2]["x-goog-api-key"] == "k"
    assert seen[2][0].endswith("/chat/completions")
    # none of the default models takes a temperature
    assert "temperature" not in seen[0][1] and seen[0][1]["max_tokens"] == 16000
    assert seen[1][1]["generationConfig"] == {}
    assert "temperature" not in seen[2][1]


@pytest.mark.parametrize("provider, model, sent", [
    ("anthropic", "claude-sonnet-5-6", False),
    ("anthropic", "claude-haiku-5-5", False),
    ("anthropic", "claude-fable-5-2", False),
    ("anthropic", "claude-opus-4-7", False),
    ("anthropic", "claude-opus-4-8", False),
    ("anthropic", "claude-opus-4-10", False),
    ("anthropic", "claude-sonnet-4-6", True),
    ("anthropic", "claude-haiku-4-5-20251001", True),
    ("anthropic", "claude-sonnet-4-20250514", True),
    ("anthropic", "claude-3-5-haiku-20241022", True),
    ("gemini", "gemini-3.5-flash-lite", False),
    ("gemini", "gemini-3.8-flash", False),
    ("gemini", "gemini-3.10-flash", False),
    ("gemini", "gemini-flash-latest", False),
    ("gemini", "gemini-3.1-flash-lite", True),
    ("gemini", "gemini-3-pro", True),
    ("gemini", "gemini-2.5-flash-lite", True),
    ("openai", "gpt-6-luna", False),
    ("openai", "gpt-5.1", False),
    ("openai", "openai/gpt-10", False),
    ("openai", "o3", False),
    ("openai", "gpt-4o-mini", True),
    ("openai", "gpt-4.1", True),
    ("openai", "gpt-oss-20b", True),
    ("openai", "olmo-3", True),
    ("openai", "gpt-35-turbo", True),
    ("openai", "ft:gpt-4o-mini-2024-07-18:org::abc", True),
    ("openai", "ft:gpt-5-mini:org::abc", False),
    ("openai", "ft:o4-mini-2025-04-16:org::abc", False),
    ("openai", "openai.gpt-5-mini", False),
    ("openai", "anthropic/claude-opus-4.8", False),
    ("openai", "anthropic/claude-opus-4.7", False),
    ("openai", "anthropic/claude-sonnet-4.6", True),
    ("openai", "google/gemini-3.5-flash", False),
    ("openai", "google/gemini-2.5-flash-lite", True),
    ("anthropic", "anthropic.claude-sonnet-4-5-20250929-v1:0", True),
    ("anthropic", "claude-opus-4-5@20251101", True),
    ("gemini", "gemma-3-27b-it", True),
    ("ollama", "gpt-6-luna", True),
])
def test_temperature_is_sent_and_recorded_only_where_the_model_takes_it(
        monkeypatch, provider, model, sent):
    bodies = []

    def fake_post(url, payload, headers, subject, timeout=None):
        bodies.append(payload)
        return {"content": [{"type": "text", "text": "A"}],
                "candidates": [{"content": {"parts": [{"text": "A"}]}}],
                "choices": [{"message": {"content": "A"}}]}

    monkeypatch.setattr(S, "_post_json", fake_post)
    llm = S.make_llm(provider, model, egress_opt_in=True, env={}, temperature=0.0, seed=7)
    assert llm.chat("s", [{"role": "user", "content": "hi"}]) == "A"
    where = bodies[0]["generationConfig"] if provider == "gemini" else bodies[0]
    assert ("temperature" in where) is sent
    assert llm.temperature == (0.0 if sent else None)
    if provider != "anthropic":
        assert where["seed"] == 7
    elif sent:
        assert where["max_tokens"] == 1500


@pytest.mark.parametrize("reason", ["max_tokens", "refusal"])
def test_a_claude_reply_without_text_is_an_error_not_an_empty_answer(monkeypatch, reason):
    monkeypatch.setattr(S, "_post_json", lambda *a, **k: {
        "content": [{"type": "thinking", "thinking": ""}], "stop_reason": reason})
    llm = S.make_llm("anthropic", egress_opt_in=True, env={"ANTHROPIC_API_KEY": "k"})
    with pytest.raises(S.SimError, match=reason):
        llm.chat("s", [{"role": "user", "content": "hi"}])


def test_vapi_and_retell_targets(monkeypatch):
    calls = []

    def fake_post(url, payload, headers, subject, timeout=None):
        calls.append((url, payload, headers))
        if url.endswith("/chat"):
            return {"id": "c1", "output": [{"role": "assistant", "content": "vapi says hi"}]}
        if url.endswith("/create-chat"):
            return {"chat_id": "r1"}
        return {"messages": [
            {"role": "tool_call_invocation", "name": "lookup", "arguments": "{\"id\": 1}"},
            {"role": "agent", "content": "retell says hi"}]}

    monkeypatch.setattr(S, "_post_json", fake_post)
    monkeypatch.setenv("VAPI_API_KEY", "vk")
    monkeypatch.setenv("RETELL_API_KEY", "rk")
    v = S.make_agent("vapi:asst", egress_opt_in=True)
    v.start({})
    assert v.send("a").text == "vapi says hi"
    v.send("b")
    assert calls[0][1] == {"assistantId": "asst", "input": "a"}
    assert calls[1][1]["previousChatId"] == "c1" and calls[0][2]["Authorization"] == "Bearer vk"
    r = S.make_agent("retell:ag", egress_opt_in=True)
    r.start({"variables": {"k": "v"}})
    rep = r.send("x")
    assert rep.text == "retell says hi" and rep.tool_calls == [{"name": "lookup", "arguments": {"id": 1}}]
    assert calls[2][1] == {"agent_id": "ag", "retell_llm_dynamic_variables": {"k": "v"}}
    assert calls[3][1] == {"chat_id": "r1", "content": "x"}


def test_load_cases_dir_and_routing(tmp_path):
    (tmp_path / "a.json").write_text(json.dumps(CASE))
    (tmp_path / "b.json").write_text(json.dumps({**CASE, "name": "Refund"}))
    cases = S.load_cases(str(tmp_path))
    assert [c["case_id"] for c in cases] == ["refund", "refund-2"]
    assert S.looks_like_case_path(str(tmp_path))
    ct = tmp_path / "ct.json"
    ct.write_text(json.dumps({"kind": "hotato.conversation-test", "persona": "x"}))
    assert not S.looks_like_case_path(str(ct))
    with pytest.raises(S.SimError):
        S.load_cases(str(tmp_path / "nope"))


def test_from_call_and_dump(tmp_path):
    segs = [{"role": "caller", "text": "I want to cancel my plan", "start": 0},
            {"role": "agent", "text": "Please hold", "start": 2},
            {"role": "caller", "text": "Hello?", "start": 5}]
    c = S.case_from_transcript({"segments": segs, "findings": [{"summary": "agent went silent"}]}, "x")
    assert "cancel my plan" in c["persona"] and "agent went silent" in c["success_criteria"][0]
    c2 = S.case_from_transcript(segs, "x", at=3.0)
    assert "Please hold" in c2["success_criteria"][0]
    S.parse_case(c, "x")
    for as_yaml in (True, False):
        text = S.dump_case(S.starter_case("n"), as_yaml)
        if not as_yaml:
            S.parse_case(json.loads(text), "n")
    with pytest.raises(S.SimError):
        S.case_from_transcript([{"role": "agent", "text": "hi"}], "x")


def _patch(monkeypatch, verdicts):
    llm = FakeLLM(verdicts=verdicts)
    monkeypatch.setattr(S, "make_llm", lambda *a, **k: llm)
    monkeypatch.setattr(S, "make_agent", lambda *a, **k: FakeAgent())


def test_unusable_llm_on_first_run_is_a_refusal():
    class Down(FakeLLM):
        def chat(self, system, messages):
            raise S.SimError("unreachable")

    with pytest.raises(S.SimError):
        S.run_cases([_case()], FakeAgent(), Down(), Down())


def test_simulation_report_escapes_transcript_roles_and_replies():
    llm = FakeLLM(verdicts=_good())
    res = S.run_cases([_case()], FakeAgent(), llm, llm)
    turn = res['cases'][0]['runs'][0]['transcript'][0]
    turn['role'] = turn['text'] = "'><img></details>"
    page = S.render_html(res)
    assert '<img>' not in page and '&#x27;&gt;&lt;img&gt;' in page
