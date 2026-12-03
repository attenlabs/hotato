"""The stdlib MCP server (hotato.mcp_protocol + build_server) against the MCP
specification: version negotiation for modern (2026-07-28, per-request _meta)
and legacy (initialize) clients, the tools/list shape per version, structured
results that match each tool's outputSchema, MCP errors (never a crash) for bad
input to the replay and monitoring tools, progress notifications, resources,
prompts, and the real stdio transport.
"""

import json
import os
import subprocess
import sys
import time

import jsonschema
import pytest

from hotato import __version__, cli
from hotato import mcp_protocol as P
from hotato import mcp_server as m

from .test_monitor import BARGE
from .test_monitor_sessions import _session

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
FAKE_AGENT = os.path.join(HERE, "_replay_fake_agent.py")
MODERN = "2026-07-28"


def _meta(version=MODERN, **extra):
    return {"io.modelcontextprotocol/protocolVersion": version,
            "io.modelcontextprotocol/clientCapabilities": {}, **extra}


def _req(rid, method, params=None):
    msg = {"jsonrpc": "2.0", "id": rid, "method": method}
    if params is not None:
        msg["params"] = params
    return msg


def _call(server, name, arguments, *, version=MODERN, notify=None, **meta):
    reply = server.handle(_req(1, "tools/call", {
        "name": name, "arguments": arguments, "_meta": _meta(version, **meta)}),
        notify)
    assert "result" in reply, reply
    return reply["result"]


@pytest.fixture()
def server():
    return m.build_server()


@pytest.fixture()
def workdir(tmp_path, monkeypatch):
    """A clean working directory and home: no stack credentials, no sandbox
    overrides, no replay opt-ins."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HOTATO_HOME", str(tmp_path / ".hotato"))
    for key in ("HOTATO_MCP_INPUT_DIR", "HOTATO_MCP_REPORT_DIR",
                m.REPLAY_CMD_ENV, m.REPLAY_REMOTE_ENV):
        monkeypatch.delenv(key, raising=False)
    for key in list(os.environ):
        if key.endswith(("_API_KEY", "_AUTH_TOKEN", "_ACCOUNT_SID")):
            monkeypatch.delenv(key, raising=False)
    return tmp_path


# --- negotiation ---------------------------------------------------------------

@pytest.mark.parametrize("version", P.LEGACY_VERSIONS)
def test_initialize_echoes_each_legacy_version(server, version):
    result = server.handle(_req(1, "initialize", {
        "protocolVersion": version, "capabilities": {},
        "clientInfo": {"name": "old-client", "version": "0"}}))["result"]
    assert result["protocolVersion"] == version
    assert result["serverInfo"]["name"] == "hotato"
    assert result["serverInfo"]["version"] == __version__
    assert result["instructions"].startswith("hotato measures turn-taking")
    assert set(result["capabilities"]) == {"tools", "resources", "prompts"}
    assert ("title" in result["serverInfo"]) == (version >= "2025-06-18")
    assert ("websiteUrl" in result["serverInfo"]) == (version >= "2025-11-25")
    assert "resultType" not in result
    # the session now answers at that version, with no _meta
    tools = server.handle(_req(2, "tools/list"))["result"]
    assert "ttlMs" not in tools and "resultType" not in tools


@pytest.mark.parametrize("requested", ["2024-01-01", "2030-01-01", MODERN, None])
def test_initialize_with_an_unknown_version_answers_the_newest_legacy(server, requested):
    result = server.handle(_req(1, "initialize", {"protocolVersion": requested}))["result"]
    assert result["protocolVersion"] == P.LATEST_LEGACY_VERSION


def test_modern_discover_and_per_request_version(server):
    reply = server.handle(_req(1, "server/discover", {"_meta": _meta()}))
    result = reply["result"]
    assert result["supportedVersions"][0] == MODERN
    assert set(P.LEGACY_VERSIONS) <= set(result["supportedVersions"])
    assert result["capabilities"]["tools"] == {"listChanged": False}
    assert result["instructions"]
    assert result["resultType"] == "complete"
    assert result["ttlMs"] > 0 and result["cacheScope"] in ("public", "private")
    info = result["_meta"]["io.modelcontextprotocol/serverInfo"]
    assert info["name"] == "hotato" and info["version"] == __version__
    # a stdio probe without _meta is answered too
    assert server.handle(_req(2, "server/discover"))["result"]["supportedVersions"]
    # no initialize needed: every request carries its version
    tools = server.handle(_req(3, "tools/list", {"_meta": _meta()}))["result"]
    assert tools["resultType"] == "complete" and tools["ttlMs"] > 0
    assert tools["cacheScope"] in ("public", "private")


def test_unsupported_version_is_error_32022_listing_supported(server):
    reply = server.handle(_req(7, "tools/list", {"_meta": _meta("1900-01-01")}))
    err = reply["error"]
    assert reply["id"] == 7 and err["code"] == -32022
    assert err["data"]["requested"] == "1900-01-01"
    assert err["data"]["supported"] == list(P.SUPPORTED_VERSIONS)


def test_request_without_version_or_initialize_is_an_error(server):
    err = server.handle(_req(1, "tools/list"))["error"]
    assert err["code"] == -32600 and "initialize" in err["message"]
    assert server.handle(_req(2, "ping"))["result"] == {}


def test_unknown_method_and_malformed_messages(server):
    assert server.handle(_req(1, "nope/nope", {"_meta": _meta()}))["error"]["code"] == -32601
    assert server.handle(_req(1, "tools/list", [1]))["error"]["code"] == -32602
    assert server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    assert server.handle("junk")["error"]["code"] == -32600
    assert server.handle(_req(1, "tools/call", {"_meta": _meta(), "name": "nope"}))[
        "error"]["code"] == -32602


# --- tools/list shape ----------------------------------------------------------

def _tools(server, version):
    if version in P.MODERN_VERSIONS:
        return server.handle(_req(1, "tools/list", {"_meta": _meta(version)}))["result"]["tools"]
    server.handle(_req(1, "initialize", {"protocolVersion": version}))
    return server.handle(_req(2, "tools/list"))["result"]["tools"]


@pytest.mark.parametrize("version", P.SUPPORTED_VERSIONS)
def test_tools_list_fields_follow_the_negotiated_version(version):
    tools = _tools(m.build_server(), version)
    assert [t["name"] for t in tools] == list(m.TOOL_NAMES)
    for t in tools:
        keys = set(t)
        assert {"name", "description", "inputSchema"} <= keys
        assert ("annotations" in keys) == (version >= "2025-03-26"), (version, t["name"])
        assert ("title" in keys) == (version >= "2025-06-18"), (version, t["name"])
        assert ("outputSchema" in keys) == (version >= "2025-06-18"), (version, t["name"])


def test_every_tool_has_title_annotations_and_valid_schemas(server):
    tools = _tools(server, MODERN)
    assert tools == _tools(server, MODERN)  # deterministic order
    validator = jsonschema.Draft202012Validator
    for t in tools:
        assert t["title"] and t["title"] == t["annotations"]["title"]
        hints = t["annotations"]
        for hint in ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"):
            assert isinstance(hints[hint], bool), (t["name"], hint)
        if hints["readOnlyHint"]:
            assert not hints["destructiveHint"], t["name"]
        validator.check_schema(t["inputSchema"])
        validator.check_schema(t["outputSchema"])
        assert t["inputSchema"]["type"] == "object"
        assert t["outputSchema"]["type"] == "object"
        assert set(m._CONTROL_KEYS) <= set(t["outputSchema"]["required"])
    by_name = {t["name"]: t for t in tools}
    assert by_name["replay"]["annotations"]["openWorldHint"] is True
    assert by_name["monitor_sessions"]["annotations"]["readOnlyHint"] is True
    assert by_name["replay"]["inputSchema"]["required"] == ["contracts", "target"]


# --- structuredContent matches outputSchema, for every tool -------------------

def _tool_calls(home):
    """Cheap arguments for every tool: a success where one is cheap, else a
    refusal (which must match the schema too)."""
    fleet = {"home": home}
    return {
        "voice_eval_run": {"suite": "barge-in"},
        "counterexample_compile": {"scenario_path": "missing.json", "test_path": "missing.json",
                                   "target": "t", "out_dir": "capsule"},
        "counterexample_verify": {"path": "missing.hotato-repro"},
        "counterexample_reproduce": {"path": "missing.hotato-repro"},
        "fleet_status": fleet,
        "candidate_list": fleet,
        "candidate_inspect": dict(fleet, candidate_id="nope"),
        "contract_list": fleet,
        "trial_explain": dict(fleet, trial_id="nope"),
        "experiment_status": dict(fleet, trial_id="nope"),
        "artifact_verify": {"report_path": "missing.json"},
        "experiment_propose": dict(fleet, agent_id="bot", contract_id="nope"),
        "experiment_create": dict(fleet, agent_id="bot", trial_id="t1"),
        "experiment_run": dict(fleet, agent_id="bot", trial_id="t1"),
        "clone_cleanup": dict(fleet, trial_id="nope"),
        "check": {"demo": True},
        "scan": {"directory": "missing-dir"},
        "pull": {"stack": "nope"},
        "health": {"stack": "vapi", "call_ids": ["x"]},
        "pin": {"ref": "apx-0000#1"},
        "prove": {"contracts": "missing-contracts"},
        "run_scenarios": {"scenario": "no-such-scenario"},
        "list_scenarios": {},
        "generate_scenarios": {"prompt": "missing.txt", "out": "generated"},
        "describe_metrics": {},
        "describe": {},
        "list_incidents": {},
        "replay": {"contracts": "missing-contracts", "target": "ws://127.0.0.1:9/replay"},
        "monitor_sessions": {"sessions": ".", "stack": "pipecat"},
        "monitor_once": {"sessions": ".", "stack": "livekit"},
    }


def test_structured_content_matches_output_schema_for_every_tool(server, workdir):
    calls = _tool_calls(str(workdir / "fleet"))
    assert set(calls) == set(m.TOOL_NAMES), "add the new tool to _tool_calls"
    schemas = {t["name"]: t["outputSchema"] for t in _tools(server, MODERN)}
    successes = set()
    for name, args in calls.items():
        result = _call(server, name, args)
        data = result["structuredContent"]
        problems = sorted(e.message for e in
                          jsonschema.Draft202012Validator(schemas[name]).iter_errors(data))
        assert not problems, (name, problems)
        assert json.loads(result["content"][0]["text"]) == data, name
        assert result["isError"] is (data.get("ok") is False), name
        if not result["isError"]:
            successes.add(name)
    # the cheap success paths really ran
    assert {"voice_eval_run", "check", "describe", "list_scenarios",
            "monitor_sessions", "monitor_once"} <= successes, successes


def test_legacy_results_carry_text_only(server, workdir):
    server.handle(_req(1, "initialize", {"protocolVersion": "2025-03-26"}))
    reply = server.handle(_req(2, "tools/call", {"name": "describe", "arguments": {}}))
    result = reply["result"]
    assert set(result) == {"content", "isError"}
    assert [c["type"] for c in result["content"]] == ["text"]
    assert json.loads(result["content"][0]["text"])["exit_code"] == 0


# --- bad input to the new tools: an MCP error, never a crash ------------------

@pytest.mark.parametrize("name, args, needle", [
    ("replay", {}, "missing required property 'contracts'"),
    ("replay", {"contracts": "c", "target": 5}, "expected string"),
    ("replay", {"contracts": "c", "target": "ws://127.0.0.1:9/", "bogus": 1}, "unknown property"),
    ("replay", {"contracts": "c", "target": "ws://127.0.0.1:9/", "frame_ms": 15}, "must be one of"),
    ("replay", {"contracts": "c", "target": "ws://127.0.0.1:9/", "pace": "fast"}, "must be one of"),
    ("replay", {"contracts": "c", "target": "ws://127.0.0.1:9/", "timeout": 0}, "must be > 0"),
    ("replay", {"contracts": "c", "target": "ws://127.0.0.1:9/", "seed": -1}, "must be >= 0"),
    ("replay", {"contracts": "/etc", "target": "ws://127.0.0.1:9/"}, "contracts must resolve inside"),
    ("replay", {"contracts": "c", "target": "sip:agent@example.com"}, "not a replay target"),
    ("replay", {"contracts": "c", "target": "ws://agent.example.com/r"}, "not a loopback"),
    ("replay", {"contracts": "c", "target": f"cmd:{sys.executable} -c pass"},
     m.REPLAY_CMD_ENV),
    ("replay", {"contracts": "c", "target": "wss://agent.example.com/r",
                "allow_remote": True}, m.REPLAY_REMOTE_ENV),
    ("replay", {"contracts": "missing", "target": "ws://127.0.0.1:9/"}, "is not a directory"),
    ("monitor_sessions", {"sessions": "."}, "missing required property 'stack'"),
    ("monitor_sessions", {"sessions": ".", "stack": "zoom"}, "must be one of"),
    ("monitor_sessions", {"sessions": "missing", "stack": "livekit"}, "does not exist"),
    ("monitor_sessions", {"sessions": "/etc", "stack": "livekit"}, "sessions must resolve inside"),
    ("monitor_sessions", {"sessions": ".", "stack": "livekit", "limit": 0}, "must be >= 1"),
    ("monitor_once", {"sessions": ".", "stack": "vapi"}, "must be one of"),
    ("monitor_once", {"sessions": "missing", "stack": "pipecat"}, "is not a folder"),
    ("monitor_once", {"sessions": ".", "stack": "pipecat", "store": "/etc/hotato"},
     "store must resolve inside"),
    ("monitor_once", {"sessions": ".", "stack": "pipecat", "since": "yesterday"}, ""),
    ("monitor_once", {"sessions": ".", "stack": "pipecat", "limit": "many"}, "expected integer"),
])
def test_bad_input_to_new_tools_is_an_mcp_error(server, workdir, name, args, needle):
    result = _call(server, name, args)
    data = result["structuredContent"]
    assert result["isError"] is True, data
    assert data["ok"] is False and data["exit_code"] == 2
    assert data["refusal_reason"] == data["message"]
    assert needle in data["message"], data["message"]


def test_arguments_must_be_an_object(server):
    result = _call(server, "replay", ["not", "an", "object"])
    assert result["isError"] is True
    assert "JSON object" in result["structuredContent"]["message"]


def test_lax_scalars_are_coerced_like_the_sdk_did(server, workdir):
    result = _call(server, "monitor_sessions",
                   {"sessions": ".", "stack": "pipecat", "limit": "3"})
    assert result["isError"] is False, result["structuredContent"]


# --- replay end to end -----------------------------------------------------------

@pytest.fixture()
def contracts(workdir):
    from .test_contract_replay import _write_stereo

    wav = _write_stereo(workdir / "incident.wav", [(2.0, 4.0)], [(0.3, 5.5)])
    out = workdir / "contracts"
    assert cli.main(["contract", "create", "--stereo", wav, "--id", "barge-001",
                     "--onset", "2.0", "--expect", "yield", "--out", str(out)]) == 0
    return str(out)


def test_replay_scores_the_current_agent(server, workdir, contracts, monkeypatch):
    monkeypatch.setenv(m.REPLAY_CMD_ENV, "1")
    target = f"cmd:{sys.executable} {FAKE_AGENT} --fixed"
    result = _call(server, "replay", {"contracts": contracts, "target": target,
                                      "out_dir": "replayed"})
    data = result["structuredContent"]
    assert result["isError"] is False, data
    assert data["lane"] == "replay" and data["summary"] == {"passed": 1, "failed": 0}
    assert data["exit_code"] == 0 and data["evidence_status"] == 2
    assert len(data["artifact_digests"]) == 1
    links = [c for c in result["content"] if c["type"] == "resource_link"]
    assert any(link["name"].endswith(".wav") and link["uri"].startswith("file://")
               for link in links), result["content"]
    # the linked recording is readable through resources/read
    wav_link = next(link for link in links if link["name"].endswith(".wav"))
    read = server.handle(_req(9, "resources/read", {"uri": wav_link["uri"], "_meta": _meta()}))
    assert read["result"]["contents"][0]["blob"]

    buggy = _call(server, "replay", {"contracts": contracts, "target":
                                     f"cmd:{sys.executable} {FAKE_AGENT} --buggy",
                                     "out_dir": "replayed"})["structuredContent"]
    assert buggy["summary"] == {"passed": 0, "failed": 1} and buggy["exit_code"] == 1


def test_replay_to_a_dead_bridge_is_not_a_pass(server, workdir, contracts):
    data = _call(server, "replay", {"contracts": contracts,
                                    "target": "ws://127.0.0.1:9/replay",
                                    "timeout": 1})["structuredContent"]
    assert data["summary"]["passed"] == 0
    assert data["results"][0]["scorable"] is False
    assert data["results"][0]["not_scorable_reason"].startswith("replay failed")


# --- LiveKit / Pipecat monitoring --------------------------------------------------

def test_monitor_sessions_then_monitor_once(server, workdir):
    sessions = workdir / "hotato-output"
    _session(sessions, "pipecat", "support-bot", BARGE, label="support-bot")
    listed = _call(server, "monitor_sessions", {"sessions": "hotato-output",
                                                "stack": "pipecat"})["structuredContent"]
    assert listed["count"] == 1
    row = listed["sessions"][0]
    assert row["agent_id"] == "support-bot" and row["recording"].endswith("session.wav")

    first = _call(server, "monitor_once", {"sessions": "hotato-output", "stack": "pipecat"})
    data = first["structuredContent"]
    assert first["isError"] is False, data
    assert data["scored"] == 1 and len(data["events"]) == 1
    event = data["events"][0]
    assert event["incidents"] and event["agent_id"] == "support-bot"
    assert not any(k.startswith("_") for k in event)
    assert any(c["type"] == "resource_link" and c["name"].endswith(".html")
               for c in first["content"])
    # the autopsy folder feeds list_incidents
    incidents = _call(server, "list_incidents",
                      {"from_dir": os.path.relpath(data["autopsy_dir"])})["structuredContent"]
    assert incidents["count"] >= 1

    again = _call(server, "monitor_once", {"sessions": "hotato-output", "stack": "pipecat"})
    assert again["structuredContent"]["scored"] == 0


# --- progress ----------------------------------------------------------------------

def _slow_server():
    s = P.Server("t", "1")
    s.heartbeat_sec = 0.02

    @s.tool(name="slow", description="sleeps")
    def slow(seconds: float = 0.2) -> dict:
        time.sleep(seconds)
        return {"ok": True}

    return s


def test_progress_notifications_for_a_long_tool():
    sent = []
    result = _call(_slow_server(), "slow", {}, notify=lambda mt, p: sent.append((mt, p)),
                   progressToken="tok-1")
    assert result["isError"] is False
    assert len(sent) >= 3 and all(mt == "notifications/progress" for mt, _ in sent)
    values = [p["progress"] for _, p in sent]
    assert values == sorted(values) and len(set(values)) == len(values)
    assert all(p["progressToken"] == "tok-1" and p["message"] for _, p in sent)
    assert sent[-1][1]["total"] == sent[-1][1]["progress"]


def test_no_progress_without_a_token_and_no_message_for_2024_11_05():
    s, sent = _slow_server(), []
    _call(s, "slow", {"seconds": 0.05}, notify=lambda mt, p: sent.append(p))
    assert sent == []
    s.handle(_req(1, "initialize", {"protocolVersion": "2024-11-05"}))
    s.handle(_req(2, "tools/call", {"name": "slow", "arguments": {"seconds": 0.05},
                                    "_meta": {"progressToken": 3}}),
             lambda mt, p: sent.append(p))
    assert sent and all("message" not in p for p in sent)


# --- resources and prompts ---------------------------------------------------------

def test_schema_resources_list_and_read(server):
    listed = server.handle(_req(1, "resources/list", {"_meta": _meta()}))["result"]
    uris = [r["uri"] for r in listed["resources"]]
    assert uris and all(u.startswith("hotato://schema/") for u in uris)
    assert listed["ttlMs"] > 0
    read = server.handle(_req(2, "resources/read", {"uri": uris[0], "_meta": _meta()}))
    content = read["result"]["contents"][0]
    assert content["uri"] == uris[0] and json.loads(content["text"])
    missing = server.handle(_req(3, "resources/read",
                                 {"uri": "hotato://nope", "_meta": _meta()}))
    assert missing["error"]["code"] == -32602
    server.handle(_req(4, "initialize", {"protocolVersion": "2025-06-18"}))
    legacy = server.handle(_req(5, "resources/read", {"uri": "hotato://nope"}))
    assert legacy["error"]["code"] == -32002


def test_file_resources_stay_inside_the_sandbox(server, workdir):
    (workdir / "note.json").write_text('{"hotato": 1}')
    inside = (workdir / "note.json").as_uri()
    read = server.handle(_req(1, "resources/read", {"uri": inside, "_meta": _meta()}))
    assert json.loads(read["result"]["contents"][0]["text"]) == {"hotato": 1}
    outside = server.handle(_req(2, "resources/read",
                                 {"uri": "file:///etc/hostname", "_meta": _meta()}))
    assert outside["error"]["code"] == -32602


def test_prompts_list_and_get(server):
    prompts = server.handle(_req(1, "prompts/list", {"_meta": _meta()}))["result"]["prompts"]
    names = {p["name"] for p in prompts}
    assert {"triage_recording", "verify_fix_with_replay", "watch_live_sessions"} <= names
    got = server.handle(_req(2, "prompts/get", {
        "name": "verify_fix_with_replay", "_meta": _meta(),
        "arguments": {"contracts": "contracts", "target": "ws://127.0.0.1:8765/replay"}}))
    text = got["result"]["messages"][0]["content"]["text"]
    assert "`replay`" in text and "ws://127.0.0.1:8765/replay" in text
    missing = server.handle(_req(3, "prompts/get", {"name": "verify_fix_with_replay",
                                                    "_meta": _meta(), "arguments": {}}))
    assert missing["error"]["code"] == -32602


# --- the real stdio transport -------------------------------------------------------

def test_stdio_transport_serves_legacy_and_modern_clients(tmp_path):
    lines = [
        _req(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                               "clientInfo": {"name": "t", "version": "0"}}),
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        _req(2, "tools/list"),
        _req(3, "tools/call", {"name": "describe_metrics", "arguments": {}}),
        _req(4, "server/discover", {"_meta": _meta()}),
        [_req(5, "ping"), _req(6, "tools/list", {"_meta": _meta()})],
    ]
    stdin = "".join(json.dumps(x) + "\n" for x in lines) + "not json\n"
    env = dict(os.environ, PYTHONPATH=os.path.join(ROOT, "src")
               + os.pathsep + os.environ.get("PYTHONPATH", ""))
    proc = subprocess.run([sys.executable, "-m", "hotato.mcp_server"], input=stdin,
                          capture_output=True, text=True, cwd=str(tmp_path),
                          env=env, timeout=120)
    assert proc.returncode == 0, proc.stderr
    out = [json.loads(line) for line in proc.stdout.splitlines()]  # every line is JSON
    replies = {}
    for msg in out:
        for one in (msg if isinstance(msg, list) else [msg]):
            replies[one.get("id")] = one
    assert replies[1]["result"]["protocolVersion"] == "2025-06-18"
    assert len(replies[2]["result"]["tools"]) == len(m.TOOL_NAMES)
    assert replies[3]["result"]["structuredContent"]["kind"] == "metric-catalog"
    assert replies[4]["result"]["supportedVersions"][0] == MODERN
    assert replies[5]["result"] == {}
    assert replies[6]["result"]["resultType"] == "complete"
    assert replies[None]["error"]["code"] == -32700
