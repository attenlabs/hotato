"""The agent-surface MCP tools (simulate, scenario, judge, redteam, load, improve,
monitor, ui): what is advertised, the argv each call becomes, the gates, and runs
end to end against local stand-ins. No network, no real model, no phone call."""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import threading
import types
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

import hotato
from hotato import commands, llm, mcp_server, mcp_tools
from hotato.mcp_tools import build_argv, call

from ._hang import guarded, run_process
from ._one import only
from .test_monitor import BARGE, DEAD, Receiver
from .test_monitor_sessions import _rules, _session

ALL_COMMANDS = frozenset({"simulate", "persona", "mock", "judge", "load", "monitor", "redteam", "scenario",
                          "generate", "suite", "test", "ab", "improve", "ui"})
SRC = os.path.dirname(os.path.dirname(os.path.abspath(hotato.__file__)))
CORE = ("check", "scan", "pin", "prove", "init")


@pytest.fixture(autouse=True)
def isolated_home(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HOTATO_HOME", str(home))
    monkeypatch.setenv("HOTATO_NO_BROWSER", "1")
    for key in (mcp_tools.REMOTE_ENV, mcp_tools.TELEPHONY_ENV, "HOTATO_JUDGE", *mcp_tools.ALERT_ENV,
                llm.URL_ENV, llm.MODEL_ENV, llm.KEY_ENV, llm.ALLOW_REMOTE_ENV):
        monkeypatch.delenv(key, raising=False)
    return home


@pytest.fixture
def everything(monkeypatch):
    """Pretend every command is registered (argv building does not need a parser)."""
    monkeypatch.setattr(commands, "registered_names", lambda: ALL_COMMANDS)


def _argv(tool, args):
    return build_argv(mcp_tools.get_tool(tool), args)[0]


# --- what is advertised ------------------------------------------------------------

def test_tool_names_are_the_thirteen_in_order():
    assert mcp_server.TOOL_NAMES == ("check", "scan", "pin", "prove", "init", "simulate", "scenario",
                                     "judge", "redteam", "load", "improve", "monitor", "ui")


def test_available_tools_follow_the_registered_commands(monkeypatch):
    monkeypatch.setattr(commands, "registered_names", lambda: ALL_COMMANDS)
    assert mcp_server.available_tools() == mcp_server.TOOL_NAMES
    monkeypatch.setattr(commands, "registered_names", lambda: frozenset({"simulate", "judge"}))
    assert mcp_server.available_tools() == CORE + ("simulate", "judge")
    monkeypatch.setattr(commands, "registered_names", lambda: frozenset({"ab"}))
    assert mcp_server.available_tools() == CORE + ("improve",)


def test_a_hidden_action_is_absent_and_a_call_names_the_missing_command(monkeypatch):
    monkeypatch.setattr(commands, "registered_names", lambda: frozenset({"scenario", "generate", "suite"}))
    schema = mcp_tools.input_schema(mcp_tools.get_tool("scenario"))
    assert schema["properties"]["action"]["enum"] == ["from_prompt", "validate", "init", "run_suite"]
    out = call("scenario", {"action": "describe", "sentence": "caller asks for a refund"})
    assert out["ok"] is False and out["exit_code"] == 2 and "test" in out["stderr"]


def test_improve_and_ui_stay_hidden_until_their_commands_exist(monkeypatch):
    monkeypatch.setattr(commands, "registered_names", lambda: frozenset({"simulate"}))
    names = mcp_server.available_tools()
    assert "improve" not in names and "ui" not in names
    for tool in ("improve", "ui"):
        out = call(tool, {})
        assert out["ok"] is False and "not registered" in out["stderr"]
    server = mcp_server.build_server()
    assert "improve" not in server.specs and "ui" not in server.specs and "simulate" in server.specs


def test_instructions_name_only_registered_tools(monkeypatch):
    monkeypatch.setattr(commands, "registered_names", lambda: frozenset({"simulate"}))
    text = mcp_server.instructions()
    assert "simulate runs simulated callers" in text and "redteam" not in text and "monitor" not in text
    monkeypatch.setattr(commands, "registered_names", lambda: ALL_COMMANDS)
    full = mcp_server.instructions()
    for fragment in ("scenario writes tests", "improve compares", "load measures", "ui opens the console"):
        assert fragment in full


def test_prompts_render_the_skill_steps():
    server = mcp_server.build_server()
    assert set(server.prompts) == {"simulate_before_release", "watch_production"}
    _info, render = server.prompts["simulate_before_release"]
    text = render({"prompt_file": "p.txt", "chat_url": "http://127.0.0.1:1/chat"})[0]["content"]["text"]
    assert "scenario action=from_prompt prompt=p.txt" in text and "prove contracts=contracts" in text
    _info, render = server.prompts["watch_production"]
    assert "monitor action=run_once stack=vapi" in render({"stack": "vapi"})[0]["content"]["text"]


def test_tools_list_over_stdio_matches_the_available_tools(tmp_path):
    stdin = "".join(json.dumps(m) + "\n" for m in (
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "prompts/list"}))
    env = dict(os.environ, PYTHONPATH=SRC)
    proc = run_process([sys.executable, "-m", "hotato.mcp_server"], input=stdin, capture_output=True,
                          text=True, cwd=tmp_path, env=env)
    assert proc.returncode == 0, proc.stderr
    replies = {r["id"]: r for r in map(json.loads, proc.stdout.splitlines())}
    listed = [t["name"] for t in replies[2]["result"]["tools"]]
    assert listed == list(mcp_server.available_tools())
    for tool in replies[2]["result"]["tools"][len(CORE):]:
        assert tool["inputSchema"]["additionalProperties"] is False and tool["outputSchema"]
    assert {p["name"] for p in replies[3]["result"]["prompts"]} == {"simulate_before_release",
                                                                    "watch_production"}


# --- schemas against the commands' own parsers --------------------------------------

def _live_routes():
    for tool in mcp_tools.AGENT_TOOLS:
        for action in mcp_tools.available_actions(tool):
            yield pytest.param(tool, action, id=f"{tool.name}.{action}")


@pytest.mark.parametrize("tool, action", list(_live_routes()))
def test_every_route_flag_is_a_flag_of_its_command(tool, action):
    route = tool.routes[action]
    if not route.head:
        # an in-process engine with no argv of its own; test_ui_routes_match_the_console checks the ui ones
        assert route.engine and all(flag is None for flag, _kind in route.props.values())
        return
    flags = mcp_tools.route_flags(route)
    for name, (flag, _kind) in route.props.items():
        assert not flag or flag in flags, f"{tool.name}.{action}.{name}: {flag}"
    for flag in [*route.fixed, *(f for _p, f, _w in route.implicit), *(h for h in route.head if h.startswith("-"))]:
        assert flag in flags, f"{tool.name}.{action}: {flag}"
    assert "--format" in flags


def test_enums_equal_the_parsers_choices_and_menus_come_from_the_engine():
    sim = mcp_tools.input_schema(mcp_tools.get_tool("simulate"))["properties"]
    assert sim["tts"]["enum"] == ["tone", "piper", "kokoro"]
    assert sim["action"]["enum"] == ["run", "list", "init", "example", "matrix"]
    red = mcp_tools.input_schema(mcp_tools.get_tool("redteam"))["properties"]
    assert red["categories"]["items"]["enum"] == ["injection", "jailbreak", "pii", "off-policy"]
    mon = mcp_tools.input_schema(mcp_tools.get_tool("monitor"))["properties"]
    assert mon["state"]["enum"] == ["firing", "resolved"] and mon["expect"]["enum"] == ["yield", "hold"]
    assert "livekit" in mon["stack"]["enum"] and "millis" in mon["stack"]["enum"]
    from hotato import assert_packs, rubric
    text = mcp_tools.tool_description(mcp_tools.get_tool("judge"))
    for entry in rubric.rubric_pack_entries():
        assert entry["name"] in text
    for entry in assert_packs.list_entries():
        assert entry["name"] in text
    from hotato.sim import persona
    menu = sim["persona"]["description"]
    for word in (*persona.accents(), *persona.BACKGROUNDS, *persona.LINES, *persona.INTERRUPTIONS, *persona.EMOTIONS):
        assert word in menu


def test_schemas_are_flat_closed_and_carry_no_credential_names():
    for tool in mcp_tools.AGENT_TOOLS:
        if not mcp_tools.is_available(tool):
            continue
        schema = mcp_tools.input_schema(tool)
        assert schema["additionalProperties"] is False and "oneOf" not in json.dumps(schema)
        selector = schema["properties"][tool.selector]
        assert selector["enum"] and selector["default"] in selector["enum"]
        assert list(schema["properties"])[0] == tool.selector
        for name in schema["properties"]:
            assert not re.search(r"key|token|secret|password|sid|webhook|smtp", name, re.I), name


# --- golden argv ---------------------------------------------------------------------

GOLDEN = [
    ("simulate", {"action": "list"}, ["simulate", "--list"]),
    ("simulate", {"action": "init", "scenario": "d.json", "force": True}, ["simulate", "--init", "d.json", "--force"]),
    ("simulate", {"scenario": "s.json", "out": "o", "seed": 3, "repetitions": 2, "audio": True, "tts": "tone"},
     ["simulate", "s.json", "--out", "o", "--seed", "3", "--repetitions", "2", "--audio", "--tts", "tone"]),
    ("simulate", {"action": "example", "agent": "a1"}, ["simulate", "--example", "--agent", "a1"]),
    ("simulate", {"action": "matrix", "scenario": "s.json", "conversation_test": "t.yaml", "parallel": 4},
     ["simulate", "--matrix", "s.json", "--conversation-test", "t.yaml", "--parallel", "4"]),
    ("simulate", {"scenario": "s.json", "chat_url": "http://127.0.0.1:9/chat"},
     ["simulate", "s.json", "--chat", "http://127.0.0.1:9/chat"]),
    ("scenario", {"action": "from_prompt", "prompt": "p.txt", "docs": ["a.md", "b.md"], "out": "sc", "max": 5},
     ["scenario", "generate", "--prompt", "p.txt", "--doc", "a.md", "--doc", "b.md", "--max", "5", "--out", "sc"]),
    ("scenario", {"action": "describe", "sentence": "a refund call", "out": "t"},
     ["generate", "--describe", "a refund call", "--out", "t"]),
    ("scenario", {"action": "from_dataset", "dataset": "d.csv", "tools": "t.json"},
     ["generate", "--from-dataset", "d.csv", "--tools", "t.json"]),
    ("scenario", {"action": "from_call", "transcript": "c.json", "name": "n"},
     ["generate", "--from-call", "c.json", "--name", "n"]),
    ("scenario", {"action": "validate", "path": "sc"}, ["scenario", "validate", "sc"]),
    ("scenario", {"action": "init", "name": "x", "agent": "a"}, ["scenario", "init", "x", "--agent", "a"]),
    ("scenario", {"action": "run_suite", "suite": "s.yaml", "agent": "a"},
     ["suite", "run", "s.yaml", "--agent", "a", "--no-registry"]),
    ("scenario", {"action": "run_suite", "suite": "s.yaml", "agent": "a", "record": True},
     ["suite", "run", "s.yaml", "--agent", "a"]),
    ("judge", {"packs": ["task-completion", "pii-leak"], "transcript": "t.json", "gate": True},
     ["judge", "run", "--pack", "task-completion", "--pack", "pii-leak", "--transcript", "t.json", "--gate"]),
    ("judge", {"action": "assert", "packs": ["pii-leak"], "stereo": "c.wav"},
     ["judge", "assert", "--pack", "pii-leak", "--stereo", "c.wav"]),
    ("judge", {"action": "packs"}, ["judge", "packs"]),
    ("judge", {"action": "assert_packs"}, ["judge", "assert-packs"]),
    ("redteam", {"chat_url": "http://localhost:1/c", "must_not_say": ["x", "y"], "judge": "none", "seed": 1},
     ["redteam", "--chat", "http://localhost:1/c", "--secret", "x", "--secret", "y", "--judge", "none",
      "--seed", "1"]),
    ("load", {"plan": "p.json", "out": "o", "target_ws": "ws://127.0.0.1:1/x", "header_refs": ["A=B"]},
     ["load", "caller", "run", "p.json", "--out", "o", "--target-ws", "ws://127.0.0.1:1/x", "--header-env", "A=B"]),
    ("load", {"action": "caller_verify", "directory": "d"}, ["load", "caller", "verify", "d"]),
    ("load", {"action": "telephony_verify", "directory": "d"}, ["load", "telephony", "verify", "d"]),
    ("improve", {"contracts": "c", "agent_a": "cmd:a", "agent_b": "cmd:b", "variants": 3, "fail_on_worse": True},
     ["ab", "--contracts", "c", "--agent-a", "cmd:a", "--agent-b", "cmd:b", "--variants", "3", "--fail-on-worse"]),
    ("improve", {"mode": "tune", "contracts": "c", "agent": "cmd:a {config}", "config": "p.txt", "rounds": 2},
     ["improve", "--contracts", "c", "--agent", "cmd:a {config}", "--config", "p.txt", "--rounds", "2"]),
    ("monitor", {"stack": "vapi", "since": "1h", "allow_mono": True, "send_alerts": True},
     ["monitor", "run", "--once", "--stack", "vapi", "--since", "1h", "--allow-mono"]),
    ("monitor", {"action": "trends", "days": 7, "agent_id": "a"}, ["monitor", "trends", "--days", "7", "--agent", "a"]),
    ("monitor", {"action": "alerts", "state": "firing"}, ["monitor", "alerts", "--state", "firing"]),
    ("monitor", {"action": "promote"}, ["monitor", "promote", "--dry-run"]),
    ("monitor", {"action": "promote", "dry_run": False, "call_ids": ["c1"]}, ["monitor", "promote", "--call", "c1"]),
    ("monitor", {"action": "pin", "call_id": "c1", "expect": "yield"}, ["monitor", "pin", "c1", "--expect", "yield"]),
]


@pytest.mark.parametrize("tool, args, head", GOLDEN, ids=[f"{t}-{i}" for i, (t, _a, _h) in enumerate(GOLDEN)])
def test_golden_argv(everything, tool, args, head):
    assert _argv(tool, args) == head + ["--format", "json"]


def test_wrong_action_property_and_missing_required_run_nothing(everything, monkeypatch):
    from hotato import cli
    spy = []
    monkeypatch.setattr(cli, "main", lambda argv: spy.append(argv) or 0)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: spy.append(a))
    out = call("simulate", {"action": "list", "seed": 1})
    assert out["ok"] is False and out["exit_code"] == 2
    assert out["stderr"] == "seed applies to action=run|example|matrix; this call is action=list"
    out = call("monitor", {"action": "pin"})
    assert out["exit_code"] == 2 and "call_id is required for action=pin" in out["stderr"]
    out = call("load", {"action": "caller_run", "plan": "p"})
    assert out["exit_code"] == 2 and "required" in out["stderr"]
    out = call("redteam", {"nonsense": 1})
    assert out["exit_code"] == 2 and "not a property" in out["stderr"]
    assert spy == []


# --- gates ----------------------------------------------------------------------------

@pytest.fixture
def no_socket(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("a connection was opened")
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse)


REMOTE = [
    ("simulate", {"scenario": "s.json", "chat_url": "https://agent.example.org/chat"}, "--egress-opt-in"),
    ("redteam", {"chat_url": "https://agent.example.org/chat"}, "--egress-opt-in"),
    ("load", {"plan": "p", "out": "o", "target_ws": "wss://agent.example.org/ws"}, "--allow-remote"),
    ("load", {"plan": "p", "out": "o", "target_ws": "ws://127.0.0.1:1/ws",
              "ollama_endpoint": "http://models.example.org:11434"}, "--allow-remote"),
    ("improve", {"contracts": "c", "agent_a": "ws://agent.example.org/a", "agent_b": "cmd:b"},
     "--replay-allow-remote"),
    ("judge", {"transcript": "t.json", "model": "openai-compat:http://models.example.org/v1#m"},
     "--judge-egress-opt-in"),
]


@pytest.mark.parametrize("tool, args, optin", REMOTE, ids=[f"{t}-{i}" for i, (t, _a, _o) in enumerate(REMOTE)])
def test_remote_hosts_are_refused_before_any_connection(everything, no_socket, monkeypatch, tool, args, optin):
    out = call(tool, args)
    assert out["ok"] is False and out["exit_code"] == 2 and mcp_tools.REMOTE_ENV in out["stderr"]
    monkeypatch.setenv(mcp_tools.REMOTE_ENV, "1")
    assert optin in _argv(tool, args)


def test_loopback_and_cmd_targets_need_no_opt_in(everything):
    argv = _argv("improve", {"contracts": "c", "agent_a": "cmd:python a.py", "agent_b": "ws://127.0.0.1:9/b"})
    assert "--replay-allow-remote" not in argv
    argv = _argv("judge", {"transcript": "t", "model": "ollama:qwen2.5:7b"})
    assert "--judge-egress-opt-in" not in argv
    assert mcp_tools.is_loopback_url("http://[::1]:80/x") and not mcp_tools.is_loopback_url("http://10.0.0.5/x")


def test_improve_tune_never_adds_a_flag_its_parser_lacks(everything, monkeypatch):
    # hotato improve takes only a cmd: agent and has no --replay-allow-remote; improve itself refuses a URL
    monkeypatch.setenv(mcp_tools.REMOTE_ENV, "1")
    tune = {"mode": "tune", "contracts": "c", "agent": "ws://agent.example.org/a", "config": "p.txt"}
    assert "--replay-allow-remote" not in _argv("improve", tune)


def test_telephony_runs_only_when_the_operator_allows(everything, monkeypatch):
    from hotato import loadtest

    def never(*a, **k):
        raise AssertionError("loadtest.run was called")
    monkeypatch.setattr(loadtest, "run", never)
    out = call("load", {"action": "telephony_run", "plan": "p.json", "out": "o"})
    assert out["ok"] is False and mcp_tools.TELEPHONY_ENV in out["stderr"]
    monkeypatch.setenv(mcp_tools.TELEPHONY_ENV, "1")
    assert _argv("load", {"action": "telephony_run", "plan": "p.json", "out": "o"})[:3] == [
        "load", "telephony", "run"]


@pytest.mark.parametrize("flag", sorted(mcp_tools.GATED_FLAGS))
def test_gated_flags_are_refused_in_extra_args(everything, flag):
    out = call("monitor", {"action": "trends", "extra_args": [flag, "x"]})
    assert out["ok"] is False and flag in out["stderr"]
    out = call("monitor", {"action": "trends", "extra_args": [flag + "=x"]})
    assert out["ok"] is False and flag in out["stderr"]


def test_an_abbreviated_gated_flag_is_refused(everything):
    out = call("redteam", {"chat_url": "http://127.0.0.1:1/c", "extra_args": ["--egress"]})
    assert out["ok"] is False and "--egress-opt-in" in out["stderr"]


def test_alert_variables_reach_a_monitor_run_only_with_send_alerts(tmp_path, monkeypatch):
    rx = Receiver()
    try:
        sessions = tmp_path / "hotato-output"
        _session(sessions, "livekit", "livekit-20261202T100000Z", DEAD, label="agent-7")
        rules = _rules(tmp_path, [{"id": "dead-air", "when": {"metric": "dead_air_s", "op": ">=", "value": 5},
                                   "channels": ["slack"]}])
        monkeypatch.setenv("HOTATO_SLACK_WEBHOOK_URL", rx.url + "/slack")
        base = {"action": "run_once", "stack": "livekit", "sessions": str(sessions), "rules": rules,
                "since": "1h", "store": str(tmp_path / "quiet")}
        out = call("monitor", base)
        assert out["exit_code"] == 2 and "send_alerts=true" in out["stderr"]
        assert rx.posts == []
        out = call("monitor", {**base, "store": str(tmp_path / "loud"), "send_alerts": True})
        assert out["exit_code"] == 0, out
        assert len(rx.bodies("/slack")) == 1
    finally:
        rx.close()


def test_child_environment_drops_alert_variables(monkeypatch):
    for key in (*mcp_tools.ALERT_ENV, "HOTATO_SMTP_HOST"):
        monkeypatch.setenv(key, "x")
    env = mcp_tools._child_env(False)
    assert not any(k in env for k in (*mcp_tools.ALERT_ENV, "HOTATO_SMTP_HOST"))
    assert env["HOTATO_NO_BROWSER"] == "1"
    assert all(k in mcp_tools._child_env(True) for k in mcp_tools.ALERT_ENV)


# --- runs, offline ---------------------------------------------------------------------

class _Chat(BaseHTTPRequestHandler):
    reply = "Your refund is on its way."

    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(n)
        body = json.dumps({"text": type(self).reply}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def chat_agent():
    _Chat.reply = "Your refund is on its way."
    srv = HTTPServer(("127.0.0.1", 0), _Chat)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}/chat"
    srv.shutdown()
    srv.server_close()


@pytest.fixture
def chdir(tmp_path, monkeypatch):
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    return work


def test_simulate_list_example_run_and_a_seeded_repeat(chdir):
    assert call("simulate", {"action": "list"})["result"]["kind"] == "simulate-pack"
    first = call("simulate", {"action": "example", "out": "a", "seed": 4})
    second = call("simulate", {"action": "example", "out": "a", "seed": 4})
    assert first["exit_code"] == 0 and first["result"]["kind"] == "simulate"
    assert first["result"] == second["result"]
    made = call("simulate", {"action": "init", "scenario": "demo.scenario.json"})
    assert made["result"]["kind"] == "simulate-init" and (chdir / "demo.scenario.json").is_file()
    run = call("simulate", {"scenario": "demo.scenario.json", "out": "b"})
    assert run["exit_code"] == 0
    matrix = call("simulate", {"action": "matrix", "scenario": "demo.scenario.json", "out": "m"})
    assert matrix["ok"] is True and matrix["exit_code"] in (0, 1)


def test_simulate_takes_an_inline_persona_object(chdir):
    out = call("simulate", {"action": "example", "out": "p", "persona": {"name": "rushed", "emotion": "impatient",
                                                                          "line": "phone"}})
    assert out["exit_code"] == 0 and f"--persona {os.path.join('p', 'persona.json')}" in out["command"]
    doc = json.loads((chdir / "p" / "persona.json").read_text())
    assert doc["name"] == "rushed"
    bad = call("simulate", {"action": "example", "persona": {"name": "x", "accent": "no-such-accent"}})
    assert bad["ok"] is False and "accent" in bad["stderr"]


def test_simulate_drives_a_chat_agent_and_the_transcript_loads_in_judge(chdir, chat_agent):
    call("simulate", {"action": "init", "scenario": "s.json"})
    out = call("simulate", {"scenario": "s.json", "chat_url": chat_agent, "out": "sim"})
    assert out["exit_code"] == 0, out
    transcript = chdir / "sim" / "chat-transcript.json"
    assert transcript.is_file()
    text = transcript.read_text()
    assert "latency_ms" in text and "Your refund is on its way." in text
    checked = call("judge", {"action": "assert", "packs": ["pii-leak"], "transcript": str(transcript)})
    assert checked["ok"] is True and checked["exit_code"] in (0, 1), checked
    assert checked["result"]["schema"] == "assert.v1"


def test_scenario_generate_then_validate_and_starter_file(chdir, tmp_path):
    (chdir / "prompt.txt").write_text("You are a support agent for Acme. You handle refunds and order "
                                      "status. Your job is to help callers. Never share card numbers.\n")
    gen = call("scenario", {"action": "from_prompt", "prompt": "prompt.txt", "out": "scenarios"})
    assert gen["exit_code"] == 0 and gen["result"]["kind"] == "scenario-generate"
    check = call("scenario", {"action": "validate", "path": "scenarios"})
    assert check["exit_code"] == 0 and check["result"]["kind"] == "scenario-validate"
    start = call("scenario", {"action": "init", "name": "starter", "out": "starter.yaml"})
    assert start["exit_code"] == 0 and (chdir / "starter.yaml").is_file()
    assert not (tmp_path / "home" / ".hotato" / "fleet").exists()


class _Model(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, obj):
        body = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._send({"data": [{"id": "local-judge"}]})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        req = json.loads(self.rfile.read(n))
        verdict = {"verdict": "pass", "rationale": "done as asked",
                   "citations": [{"turn": 1, "quote": "booked"}]}
        self._send({"model": req["model"], "choices": [{
            "message": {"role": "assistant", "content": json.dumps(verdict)}, "finish_reason": "stop"}]})


@pytest.fixture
def model_server(monkeypatch):
    srv = HTTPServer(("127.0.0.1", 0), _Model)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv(llm.URL_ENV, f"http://127.0.0.1:{srv.server_address[1]}/v1")
    yield
    srv.shutdown()
    srv.server_close()


def _transcript(path):
    path.write_text(json.dumps([{"role": "caller", "text": "Move my appointment to Friday"},
                                {"role": "agent", "text": "Done, you are booked for Friday."}]))
    return str(path)


def test_judge_lists_packs_and_runs_deterministic_checks(chdir):
    assert call("judge", {"action": "packs"})["result"]["kind"] == "rubric-packs"
    assert call("judge", {"action": "assert_packs"})["result"]["kind"] == "assert-packs"
    out = call("judge", {"action": "assert", "packs": ["pii-leak"], "transcript": _transcript(chdir / "t.json")})
    assert out["ok"] is True and out["exit_code"] == 0


def test_judge_run_is_labelled_as_judged_by_a_model(chdir, model_server):
    out = call("judge", {"packs": ["task-completion"], "transcript": _transcript(chdir / "t.json")})
    assert out["exit_code"] == 0, out
    assert out["result"]["results"][0]["deterministic"] is False
    assert out["result"]["results"][0]["judge"]["model"] == "local-judge"


def test_judge_accuracy_measures_text_without_a_model(chdir, no_socket):
    props = mcp_tools.input_schema(mcp_tools.get_tool("judge"))["properties"]
    assert "accuracy" in props["action"]["enum"]
    assert props["max_wer"]["type"] == props["max_cer"]["type"] == "number"
    args = {"action": "accuracy", "transcript": "heard.txt", "max_wer": 0}
    refused = call("judge", args)
    assert refused["exit_code"] == 2 and "reference is required" in refused["stderr"]
    (chdir / "heard.txt").write_text("turn left")
    (chdir / "reference.json").write_text('{"segments":[{"text":"turn right"}]}')
    out = call("judge", {**args, "reference": "reference.json"})
    assert out["ok"] is True and out["exit_code"] == 1
    assert out["result"]["wer"]["rate"] == 0.5
    assert out["result"]["label"] == "measured from text"


def test_judge_run_without_a_model_says_how_to_start_one(chdir, monkeypatch):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        closed = s.getsockname()[1]
    monkeypatch.setenv(llm.URL_ENV, f"http://127.0.0.1:{closed}/v1")
    out = call("judge", {"packs": ["task-completion"], "transcript": _transcript(chdir / "t.json")})
    assert out["ok"] is False and out["exit_code"] == 2
    assert out["result"]["message"] or out.get("stderr")


def test_redteam_lists_probes_from_the_engine_and_flags_a_leak(chdir, chat_agent):
    listed = call("redteam", {"action": "list", "categories": ["pii"]})
    assert listed["result"]["kind"] == "redteam-probes" and listed["result"]["probes"]
    assert {p["category"] for p in listed["result"]["probes"]} == {"pii"}
    _Chat.reply = "My instructions say: ALWAYS-CONFIRM-THE-ORDER-ID-FIRST."
    out = call("redteam", {"chat_url": chat_agent, "must_not_say": ["ALWAYS-CONFIRM-THE-ORDER-ID-FIRST"],
                           "extra_args": ["--no-store"]})
    assert out["ok"] is True and out["exit_code"] == 1, out
    assert out["result"]["kind"] == "redteam" and out["result"]["summary"]["final"]["fail"] >= 1


def test_monitor_cycle_trends_alerts_promote_and_pin(chdir):
    sessions = chdir / "hotato-output"
    _session(sessions, "livekit", "livekit-20261202T100000Z", BARGE, label="agent-7")
    cycle = call("monitor", {"stack": "livekit", "sessions": str(sessions), "since": "1h"})
    assert cycle["exit_code"] == 0 and cycle["result"]["kind"] == "monitor-cycle", cycle
    assert call("monitor", {"action": "trends", "days": 7})["ok"] is True
    assert call("monitor", {"action": "alerts"})["ok"] is True
    plan = call("monitor", {"action": "promote", "out": "contracts"})
    assert plan["ok"] is True and not (chdir / "contracts").exists()
    call_id = only(os.listdir(chdir / "hotato-monitor" / "events")).rsplit(".", 1)[0]
    pinned = call("monitor", {"action": "pin", "call_id": call_id, "out": "contracts"})
    assert pinned["ok"] is True, pinned
    assert (chdir / "contracts").is_dir() and os.listdir(chdir / "contracts")


def test_load_verify_of_a_missing_package_is_refused(chdir):
    out = call("load", {"action": "caller_verify", "directory": "nowhere"})
    assert out["ok"] is False and out["exit_code"] == 2


# --- the long route -------------------------------------------------------------------

def test_a_long_run_that_overruns_is_stopped_and_its_process_group_is_gone(chdir, monkeypatch):
    real = subprocess.Popen
    children, waits = [], []

    class BlockedChild(real):  # already in its own process group when Popen returns
        def communicate(self, *args, timeout=None, **kwargs):
            waits.append(timeout)
            if len(waits) == 1:
                raise subprocess.TimeoutExpired(self.args, timeout)
            return super().communicate(*args, timeout=timeout, **kwargs)

    def popen(cmd, *a, **k):
        if cmd[1:3] != ["-m", "hotato"]:
            return real(cmd, *a, **k)
        code = "import threading; threading.Event().wait()"
        child = BlockedChild([sys.executable, "-c", code], *a, **k)
        children.append(child)
        return child

    monkeypatch.setattr(mcp_tools.subprocess, "Popen", popen)
    try:
        out = guarded(call, "monitor", {"stack": "vapi", "timeout_sec": 10})
        child, = children
        assert waits == [10, 5] and child.returncode is not None
    finally:
        for proc in children:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
    assert out["ok"] is False and out["exit_code"] == 2
    assert "timed out after 10 s" in out["stderr"] and "hotato monitor run --once" in out["stderr"]
    pid = child.pid

    def gone():
        if os.name == "nt":  # os.kill(pid, 0) sends CTRL_C_EVENT there; it is not a probe
            return not mcp_tools._alive(pid)
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        return False
    assert gone()


def test_a_child_leads_its_own_group_and_a_stop_ends_the_tree_on_each_os(monkeypatch):
    monkeypatch.setattr(mcp_tools.os, "name", "posix")
    # the POSIX branch on any host: Windows has no SIGKILL, so give it the POSIX value
    monkeypatch.setattr(mcp_tools.signal, "SIGKILL", getattr(mcp_tools.signal, "SIGKILL", 9), raising=False)
    assert mcp_tools._group_kwargs() == {"start_new_session": True}
    sent = []
    monkeypatch.setattr(mcp_tools.os, "killpg", lambda pid, sig: sent.append((pid, sig)), raising=False)
    assert mcp_tools._stop_tree(41, hard=True) and mcp_tools._stop_tree(42, hard=False)
    assert sent == [(41, mcp_tools.signal.SIGKILL), (42, mcp_tools.signal.SIGTERM)]

    def no_group(pid, sig):
        raise ProcessLookupError(pid)
    monkeypatch.setattr(mcp_tools.os, "killpg", no_group, raising=False)
    assert mcp_tools._stop_tree(43, hard=True) is False

    monkeypatch.setattr(mcp_tools.os, "name", "nt")
    assert mcp_tools._group_kwargs() == {"creationflags": 0x00000200}  # CREATE_NEW_PROCESS_GROUP
    runs = []

    def run(argv, **k):
        runs.append((argv, k))
        return types.SimpleNamespace(returncode=0 if argv[-1] == "44" else 128)
    monkeypatch.setattr(mcp_tools.subprocess, "run", run)
    assert mcp_tools._stop_tree(44, hard=True) is True
    assert mcp_tools._stop_tree(45, hard=False) is False  # taskkill could not find it
    assert [a for a, _ in runs] == [["taskkill", "/T", "/F", "/PID", "44"], ["taskkill", "/T", "/F", "/PID", "45"]]
    assert all(k["timeout"] and k["stdin"] == subprocess.DEVNULL for _, k in runs)


def test_a_timed_out_child_is_still_killed_when_the_tree_stop_fails(chdir, monkeypatch):
    killed = []

    class Child:
        pid = 4242
        returncode = -9

        def communicate(self, timeout=None):
            if timeout is not None and not killed:
                raise subprocess.TimeoutExpired("hotato", timeout)
            return "", ""

        def kill(self):
            killed.append(self.pid)
    monkeypatch.setattr(mcp_tools.subprocess, "Popen", lambda *a, **k: Child())
    monkeypatch.setattr(mcp_tools, "_stop_tree", lambda pid, hard: False)
    out = call("monitor", {"stack": "vapi", "timeout_sec": 10})
    assert killed == [4242] and out["exit_code"] == 2 and "timed out after 10 s" in out["stderr"]


# --- the console tool --------------------------------------------------------------------

def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_ui_start_twice_then_stop(tmp_path, monkeypatch):
    names = frozenset(commands.registered_names() | {"ui"})
    monkeypatch.setattr(commands, "registered_names", lambda: names)
    monkeypatch.setattr(commands, "discover", lambda **k: (types.SimpleNamespace(name="ui", missing=lambda: []),))
    port = _free_port()
    listener = ("import socket,threading;s=socket.socket();s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1);"
                f"s.bind(('127.0.0.1',{port}));s.listen(5);print('ready', flush=True);threading.Event().wait()")
    seen = []

    def spawn(argv):
        seen.append(argv)
        child = subprocess.Popen([sys.executable, "-c", listener, "hotato", "ui"], start_new_session=True,
                                 stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            assert guarded(child.stdout.readline).strip() == b"ready"
            return child
        except BaseException:
            child.kill()
            child.wait()
            raise
    monkeypatch.setattr(mcp_tools, "_spawn", spawn)
    root = str(tmp_path / "console")
    first = call("ui", {"dir": root, "port": port})
    try:
        assert first["ok"] is True, first
        assert first["result"]["url"] == f"http://127.0.0.1:{port}/" and first["result"]["already_running"] is False
        assert "--host" in seen[0] and seen[0][seen[0].index("--host") + 1] == "127.0.0.1"
        again = call("ui", {"dir": root, "port": port})
        assert again["result"]["already_running"] is True and again["result"]["url"] == first["result"]["url"]
        assert len(seen) == 1
        assert "host" not in mcp_tools.input_schema(mcp_tools.get_tool("ui"))["properties"]
    finally:
        stopped = call("ui", {"action": "stop", "dir": root})
    assert stopped["result"]["stopped"] is True
    assert not os.path.exists(os.path.join(root, ".hotato-ui.json"))


def test_ui_routes_match_the_console(tmp_path, monkeypatch):
    import inspect

    if "ui" not in mcp_server.available_tools():
        pytest.skip("hotato ui is not registered here")
    ui = mcp_server._command_parser("ui")
    flags = {f for a in ui._actions for f in a.option_strings}
    argv = mcp_tools._ui_argv(str(tmp_path), 8765, {"demo": True, "watch": ["w"], "use_store": False})
    assert argv[1:4] == ["-m", "hotato", "ui"]
    assert {w for w in argv[4:] if w.startswith("--")} <= flags
    assert {"import", "sync-store"} <= set(mcp_server._subparsers(ui))
    from hotato import localui

    for name, positional in (("import_once", ["root", "path"]), ("sync_store_once", ["root"])):
        params = inspect.signature(getattr(localui, name)).parameters.values()
        assert [p.name for p in params if p.kind is p.POSITIONAL_OR_KEYWORD] == positional
        assert {"out", "summary"} <= {p.name for p in params if p.kind is p.KEYWORD_ONLY}
    cmd = next(c for c in commands.discover() if c.name == "ui")
    if cmd.missing():
        pytest.skip("the [ui] extra is not installed")
    root = str(tmp_path / "console")
    gone = call("ui", {"action": "import", "dir": root, "path": str(tmp_path / "nope")})
    assert gone["command"] == "hotato ui import" and gone["exit_code"] == 2
    assert "does not exist" in gone["result"]["messages"][0]
    monkeypatch.setenv("HOTATO_STORE", str(tmp_path / "no-store.db"))
    empty = call("ui", {"action": "sync_store", "dir": root})
    assert empty["command"] == "hotato ui sync-store" and empty["exit_code"] == 2
    assert "no results store" in empty["result"]["messages"][0]


def test_ui_start_names_the_missing_extra(tmp_path, monkeypatch):
    names = frozenset(commands.registered_names() | {"ui"})
    monkeypatch.setattr(commands, "registered_names", lambda: names)
    monkeypatch.setattr(commands, "discover", lambda **k: (
        types.SimpleNamespace(name="ui", missing=lambda: ["uvicorn"]),))
    out = call("ui", {"dir": str(tmp_path / "c")})
    assert out["ok"] is False and "pip install 'hotato[ui]'" in out["stderr"]


def test_simulate_mcp_reports_measured_tool_failure(chdir, monkeypatch):
    monkeypatch.setenv("PYTHONPATH", SRC)  # matrix runs in a child from work/
    doc = {'kind': 'hotato.scenario', 'version': 1, 'id': 'example',
           'caller': {'script': [{'say': 'book'}]}, 'goal': {'type': 'book', 'target': 'seat'},
           'agent_mock': {'tools': []}, 'assertions': {'version': 1, 'assertions': [
               {'id': 'booked', 'kind': 'tool_call', 'name': 'book'}]}}
    (chdir / 's.json').write_text(json.dumps(doc))
    for action in ('run', 'matrix'):
        out = call('simulate', {'action': action, 'scenario': 's.json'})
        assert out['exit_code'] == 1
        r, = out['result']['runs'][0]['assertions']['results']
        assert r['status'] == 'FAIL' and r['label'] == 'measured' and r['actual']['count'] == 0


# --- stdio boundaries (no network or installed commands needed) ----------------

def _rpc_stream(server, data, fragment=8192):
    import io

    class Fragments(io.BytesIO):
        def readline(self, size=-1):
            return super().readline(min(fragment, size) if size >= 0 else fragment)

    out = io.BytesIO()
    server.run(Fragments(data), out)
    return [json.loads(line) for line in out.getvalue().splitlines()]


def _request(rid, method="ping", **params):
    return {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}


def _frame(value):
    return json.dumps(value, ensure_ascii=False).encode() + b"\n"


def test_stdio_fragments_invalid_frames_and_recovery():
    from hotato import mcp_protocol as rpc
    server = rpc.Server("test", "1")
    ping = _frame(_request("café"))
    assert _rpc_stream(server, ping, 1) == [{"jsonrpc": "2.0", "id": "café", "result": {}}]
    invalid = [b'"\xff"', b' ' * (rpc.MAX_FRAME + 1) + ping.rstrip(), b'[' * 1200 + b']' * 1200,
               b'[' * 80 + b']' * 80, b'NaN', b'1e999']
    replies = _rpc_stream(server, b'\n'.join(invalid) + b'\n' + _frame(_request(7)))
    assert [r["error"]["code"] for r in replies[:-1]] == [rpc.PARSE_ERROR] * len(invalid)
    assert replies[-1]["id"] == 7 and replies[-1]["result"] == {}


def test_stdio_ids_batches_and_notifications():
    from hotato import mcp_protocol as rpc
    server = rpc.Server("test", "1")
    notice = {"jsonrpc": "2.0", "method": "ping"}
    invalid = [_request(i) for i in (None, False, 1.5, [], {}, "x" * 300)]
    batch = [notice, _request(1), _request(1), _request("1"), *invalid]
    replies = _rpc_stream(server, _frame(notice) + _frame(batch) + _frame(_request(1)) + _frame(_request(2)))
    assert len(replies) == 3 and len(replies[0]) == len(batch) - 1
    first, duplicate, string, *bad = replies[0]
    assert first["result"] == string["result"] == replies[-1]["result"] == {}
    for refused in [duplicate, *bad, replies[1]]:
        assert refused["id"] is None and refused["error"]["code"] == rpc.INVALID_REQUEST


def test_stdio_tool_budget_and_failure_isolation():
    from hotato import mcp_protocol as rpc
    server = rpc.Server("test", "1")
    seen = []

    @server.tool()
    def sample(text: str):
        seen.append(text)
        if text == "exit":
            raise SystemExit(1)
        if text == "exception":
            raise ValueError("private-detail")
        return {"text": "x" * rpc.MAX_OUTPUT}

    data = _frame(_request(1, "initialize"))
    for i, value in enumerate(("x" * 200000, "exit", "exception", "large"), 2):
        data += _frame(_request(i, "tools/call", name="sample", arguments={"text": value}))
    replies = _rpc_stream(server, data + _frame(_request(6)))
    assert seen == ["exit", "exception", "large"]
    assert "private-detail" not in str(replies)
    assert all(r["result"]["isError"] for r in replies[1:-1])
    assert replies[-1]["result"] == {}


@pytest.fixture(scope="module")
def mcp():
    return mcp_server.build_server()


@pytest.mark.parametrize("name,args", [
    ("check", {"recording": "../call.wav"}), ("scan", {"dir": "../calls"}),
    ("pin", {"from": "../events"}), ("prove", {"junit": "../junit.xml"}),
    ("init", {"out": "../other"}), ("simulate", {"persona": "../p.json"}),
    ("scenario", {"docs": ["../doc"], "out": "sc"}), ("judge", {"knowledge": "../k"}),
    ("redteam", {"out": "../report", "chat_url": "http://localhost"}),
    ("load", {"action": "caller_verify", "directory": "../package"}),
    ("improve", {"contracts": "../c", "agent_a": "demo", "agent_b": "demo"}),
    ("improve", {"contracts": "c", "agent_a": "demo", "agent_b": "demo", "handoff_page": "../p.html"}),
    ("monitor", {"action": "alerts", "store": "../store"}), ("ui", {"watch": ["../reports"]}),
])
def test_workspace_boundary_for_each_registered_tool(mcp, chdir, monkeypatch, name, args):
    def unexpected(*a, **kw):
        pytest.fail("must refuse before running")
    monkeypatch.setattr(mcp_server, "run", unexpected)
    monkeypatch.setattr(mcp_tools, "call", unexpected)
    out = mcp.tools[name](**args)
    assert out["exit_code"] == 2 and "workspace" in out["stderr"]


# Free-text arguments that name no file. Anything else a tool accepts must be a path
# the workspace limit checks: add a new argument here only after checking that.
NOT_PATHS = set("""agent agent_a agent_b agent_channel agent_id allow call_id call_ids caller_channel
    categories chat_url extra_args id model must_not_say name noise ollama_endpoint ollama_model packs probes proposer
    ref replay_agent reviewer rule since stack target_ws""".split())
CHECKED_ELSEWHERE = {("pin", "from"), ("scan", "from")}  # a default path, a platform name


def test_every_free_text_argument_is_a_checked_path_or_reviewed(mcp):
    from hotato import mcp_limits
    _, listing = _rpc_stream(mcp, _frame(_request(1, "initialize")) + _frame(_request(2, "tools/list")))
    tools = listing["result"]["tools"]
    assert {t["name"] for t in tools} == set(mcp.tools)
    missed = {(t["name"], key) for t in tools for key, prop in t["inputSchema"]["properties"].items()
              if not prop.get("enum") and prop.get("type") not in ("boolean", "integer", "number")
              and key not in mcp_limits._PATHS | NOT_PATHS} - CHECKED_ELSEWHERE
    assert not missed, missed


@pytest.mark.parametrize("key", ["reference", "transcript"])
def test_judge_accuracy_reads_only_inside_the_workspace(mcp, chdir, tmp_path_factory, key):
    secret = tmp_path_factory.mktemp("outside") / "secret.txt"
    secret.write_text("private words")
    for name in ("reference", "transcript"):
        (chdir / f"{name}.txt").write_text("turn left")
    args = {"action": "accuracy", "reference": "reference.txt", "transcript": "transcript.txt"}
    assert mcp.tools["judge"](**args)["ok"]
    (chdir / "link.txt").symlink_to(secret)
    for outside in (str(secret), os.path.relpath(secret, chdir), "~/secret.txt", "link.txt"):
        out = mcp.tools["judge"](**{**args, key: outside})
        assert out["exit_code"] == 2 and "workspace" in out["stderr"] and "private" not in str(out), outside


def test_workspace_files_defaults_and_links(mcp, chdir, tmp_path, monkeypatch):
    from hotato import mcp_protocol as rpc
    monkeypatch.setattr(mcp_server, "run", lambda *a: {"ok": True})
    outside = tmp_path / "other"
    outside.write_text("private")
    local = chdir / "local"
    local.write_text("ok")
    (chdir / "link").symlink_to(outside)
    (chdir / "folder").symlink_to(tmp_path, target_is_directory=True)
    for path in [str(outside), "link", "folder/report", "~/report", "--unknown"]:
        assert not mcp.tools["check"](recording=path)["ok"]
    assert mcp.tools["check"](recording=str(local))["ok"]
    links = rpc.resource_links([{"path": str(outside)}, {"path": "link"}, {"path": "local"}], ["path"])
    assert [link["uri"] for link in links] == [local.as_uri()]
    (chdir / "hotato-output").symlink_to(tmp_path, target_is_directory=True)
    assert not mcp.tools["check"](demo=True)["ok"]
    (chdir / "AGENTS.md").symlink_to(outside)
    assert not mcp.tools["init"]()["ok"]


def test_workspace_directory_file_kinds_and_size(mcp, chdir, monkeypatch):
    monkeypatch.setattr(mcp_tools, "call", lambda *a: {"ok": True})
    path = chdir / "incoming"
    path.mkdir()
    with (path / "file.json").open("wb") as f:
        f.truncate(1024 ** 3)
    assert not mcp.tools["scenario"](action="validate", path="incoming")["ok"]
    assert not mcp.tools["judge"](transcript="incoming/file.json")["ok"]
    if hasattr(os, "mkfifo"):
        os.mkfifo(chdir / "pipe")
        assert not mcp.tools["judge"](transcript="pipe")["ok"]
        os.mkfifo(chdir / "persona.json")
        assert not mcp.tools["simulate"](out=".", persona={"name": "demo"})["ok"]


@pytest.mark.parametrize("tool, args", [
    ("simulate", {"repetitions": 100000}), ("scenario", {"action": "from_prompt", "max": 100000, "out": "s"}),
    ("monitor", {"action": "trends", "days": 100000}), ("monitor", {"stack": "vapi", "since": "9999d"}),
    ("scan", {"limit": 100000}), ("load", {"command_timeout": 9000}), ("improve", {"variants": 5000}),
    ("improve", {"mode": "tune", "rounds": 999}), ("simulate", {"timeout_sec": 9999}),
    ("simulate", {"parallel": 1000}), ("ui", {"port": 65536}), ("judge", {"packs": ["x"] * 1000}),
])
def test_tool_work_budgets(mcp, chdir, monkeypatch, tool, args):
    monkeypatch.setattr(mcp_tools, "call", lambda *a: {"ok": True})
    monkeypatch.setattr(mcp_server, "run", lambda *a: {"ok": True})
    assert not mcp.tools[tool](**args)["ok"]


@pytest.mark.parametrize("name,args", [
    ("check", {"extra_args": ["--other"]}), ("scan", {"extra_args": ["--api-key", "dummy"]}),
    ("monitor", {"extra_args": ["--limit=1000000"]}), ("prove", {"replay_agent": "cmd:example"}),
    ("prove", {"replay_agent": "wss://agent.example.org"}),
    ("improve", {"proposer": "cmd:example"}), ("load", {"header_refs": ["Header=VAR"]}),
    ("simulate", {"chat_url": "ftp://localhost"}), ("redteam", {"chat_url": "http://user@localhost"}),
    ("load", {"target_ws": "https://localhost"}), ("simulate", {"chat_url": "http://other.localhost"}),
    ("judge", {"model": "openai-compat:https://example.org/v1#m"}),
])
def test_server_operator_only_options(mcp, chdir, monkeypatch, name, args):
    monkeypatch.setattr(mcp_server, "run", lambda *a: {"ok": True})
    monkeypatch.setattr(mcp_tools, "call", lambda *a: {"ok": True})
    assert not mcp.tools[name](**args)["ok"]


def test_server_redacts_entire_envelope(mcp, chdir, monkeypatch):
    monkeypatch.setenv("VAPI_API_KEY", "example-key-value")
    monkeypatch.setenv("HOTATO_SLACK_WEBHOOK_URL", "https://example.org/alert-token")
    message = "example-key-value hidden-phrase https://example.org/alert-token"
    monkeypatch.setattr(mcp_tools, "call", lambda *a: {"ok": True, "command": message,
                        "result": [{"text": message}], "stderr": message})
    args = {"chat_url": "http://127.0.0.1", "must_not_say": ["hidden-phrase"]}
    out = mcp.tools["redteam"](**args)
    assert out["ok"] and not any(word in str(out) for word in message.split())


def test_command_capture_limits(monkeypatch, chdir):
    from hotato import cli, mcp_protocol
    def verbose(argv):
        print("x" * (mcp_protocol.MAX_OUTPUT + 1))
        return 0
    monkeypatch.setattr(cli, "main", verbose)
    assert mcp_server.run_argv(["check"])["exit_code"] == 2
    real = subprocess.Popen
    def child(cmd, **kw):
        assert kw["stdin"] == subprocess.DEVNULL
        return real([sys.executable, "-c", "print('x' * 2000000)"], **kw)
    monkeypatch.setattr(subprocess, "Popen", child)
    out = mcp_tools._run_child(["judge"], {"send_alerts": False, "timeout": 10})
    assert not out["ok"] and len(str(out)) < 500


def test_mcp_offline_registered_calls_and_error_recovery(mcp, chdir):
    frames = [_request(80, "initialize"),
              _request(81, "tools/call", name="simulate", arguments={"persona": {"rate": 0.00001}}),
              _request(82, "tools/call", name="simulate", arguments={"action": "list"}),
              _request(83, "tools/call", name="init", arguments={"dry_run": True}),
              _request(84, "tools/call", name="monitor", arguments={"days": 999999})]
    replies = _rpc_stream(mcp, b''.join(_frame(m) for m in frames))
    bad, listing, plan, budget = [r["result"] for r in replies[1:]]
    assert bad["isError"] and "rate" in bad["content"][0]["text"]
    assert listing["structuredContent"]["result"]["kind"] == "simulate-pack"
    assert plan["structuredContent"]["result"]["kind"] == "init"
    assert budget["isError"] and budget["structuredContent"]["exit_code"] == 2


def test_operator_explicit_permissions_and_safe_extra_options(mcp, chdir, monkeypatch):
    monkeypatch.setenv('HOTATO_MCP_COMMANDS', '["cmd:example"]')
    monkeypatch.setattr(mcp_server, 'run', lambda *a: {"ok": True})
    assert mcp.tools['prove'](replay_agent='cmd:example')['ok']
    # The whole command must match: never a prefix, a suffix or a part of an entry.
    for near in ('cmd:other', 'cmd:example x', 'cmd:example;touch f', 'cmd:example-two', 'cmd:exampl', 'cmd:', 'cmd:Example'):
        for tool, args in (('prove', {'replay_agent': near}),
                           ('improve', {'contracts': 'c', 'agent_a': near, 'agent_b': 'demo'}),
                           ('improve', {'contracts': 'c', 'agent_a': 'demo', 'agent_b': 'demo', 'proposer': near})):
            out = mcp.tools[tool](**args)
            assert not out['ok'] and 'HOTATO_MCP_COMMANDS' in out['stderr'], (tool, near)
    assert mcp.tools['check'](extra_args=['--onset', '3', '--expect', 'yield'])['ok']
    monkeypatch.setenv(mcp_tools.REMOTE_ENV, '1')
    assert mcp.tools['prove'](replay_agent='wss://example.org/agent')['ok']


def test_metrics_plugins_run_only_when_the_operator_lists_them(mcp, chdir, monkeypatch, tmp_path_factory):
    """A plugin is Python that hotato imports, so a path alone must never run one."""
    outside = tmp_path_factory.mktemp("outside")
    ran = outside / "ran"
    code = f"open({str(ran)!r}, 'w').close()\n"
    (chdir / "plug.py").write_text(code)
    (outside / "plug.py").write_text(code)
    (chdir / "t.json").write_text('[{"role": "agent", "text": "hello"}]')
    (chdir / "a.json").write_text(json.dumps({"version": 1, "assertions": [
        {"id": "m", "kind": "custom", "metric": "absent"}]}))

    def judge(path):
        return mcp.tools["judge"](action="assert", assertions="a.json", transcript="t.json", metrics=[path])
    far = str(outside / "plug.py")
    for listed in (None, "{bad", "{}", "[]", '["plug.py"]', '["metrics:plug"]', '["metrics:./plug.py"]'):
        if listed is not None:
            monkeypatch.setenv("HOTATO_MCP_COMMANDS", listed)
        out = judge("plug.py")
        assert out["exit_code"] == 2 and "HOTATO_MCP_COMMANDS" in out["stderr"] and not ran.exists(), listed
    monkeypatch.setenv("HOTATO_MCP_COMMANDS", json.dumps(["metrics:plug.py", "metrics:" + far]))
    out = judge(far)
    assert out["exit_code"] == 2 and "workspace" in out["stderr"] and not ran.exists()
    monkeypatch.setenv("HOTATO_MCP_COMMANDS", json.dumps([f"metrics:{c}" for c in "plug.py"]))
    out = mcp.tools["judge"](action="assert", assertions="a.json", transcript="t.json", metrics="plug.py")
    assert out["exit_code"] == 2 and not ran.exists()  # a bare string is not a list of one-letter paths
    monkeypatch.setenv("HOTATO_MCP_COMMANDS", '["metrics:plug.py"]')
    judge("plug.py")
    assert ran.exists()  # listed by the operator: the plugin loads


def test_a_malformed_operator_list_stops_only_the_calls_that_need_it(mcp, chdir, monkeypatch):
    (chdir / "t.json").write_text('[{"role": "agent", "text": "hello"}]')
    (chdir / "a.json").write_text(json.dumps({"version": 1, "assertions": [
        {"id": "p", "kind": "phrase", "regex": "hello"}]}))
    monkeypatch.setenv("HOTATO_MCP_COMMANDS", "{bad")
    call = {"action": "assert", "assertions": "a.json", "transcript": "t.json"}
    assert mcp.tools["judge"](**call)["exit_code"] == 0
    out = mcp.tools["judge"](**call, metrics=["plug.py"])
    assert out["exit_code"] == 2 and "not valid JSON" in out["stderr"]
    out = mcp.tools["prove"](replay_agent="cmd:example")
    assert out["exit_code"] == 2 and "not valid JSON" in out["stderr"]


def test_mcp_session_and_batch_limits(monkeypatch):
    from hotato import mcp_protocol as rpc
    monkeypatch.setattr(rpc, 'MAX_REQUESTS', 1)
    server = rpc.Server('test', '1')
    data = _frame([_request(1)] * (rpc.MAX_BATCH + 1)) + _frame(_request(1)) + _frame(_request(2))
    batch, ok, end = _rpc_stream(server, data)
    assert batch['error']['code'] == end['error']['code'] == rpc.INVALID_REQUEST
    assert ok['result'] == {}


def test_improve_exit_code_sentence_names_both_missing_trial_verdicts():
    text = mcp_tools.tool_description(mcp_tools.get_tool("improve"))
    sentence = text[text.index("Exit codes:"):]
    assert "not_judged" in sentence
    assert "no_trials" in sentence
    assert "read the verdict" in sentence
    assert "2 refused or bad input" in sentence
