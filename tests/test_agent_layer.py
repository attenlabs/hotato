"""The agent layer over the five commands: the hotato-mcp server over stdio,
the --format json output schema, the skills and plugin naming only public
commands and flags, and the registry files at the release version."""

import json
import os
import re
import shlex
import sys
from pathlib import Path

import pytest

import hotato
from hotato import autopsy, cli, mcp_server
from tests._hang import run_process

ROOT = Path(__file__).resolve().parent.parent
SRC = str(Path(hotato.__file__).resolve().parent.parent)


def _version():
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    return re.search(r'(?m)^version\s*=\s*"([^"]+)"', text).group(1)


def _rpc(*messages, cwd):
    stdin = "".join(json.dumps(m) + "\n" for m in messages)
    env = dict(os.environ, PYTHONPATH=SRC, HOTATO_NO_BROWSER="1")
    proc = run_process([sys.executable, "-m", "hotato.mcp_server"], input=stdin,
                          capture_output=True, text=True, cwd=cwd, env=env)
    assert proc.returncode == 0, proc.stderr
    return {r["id"]: r for r in map(json.loads, proc.stdout.splitlines())}


def test_mcp_server_over_stdio_lists_the_tools_and_runs_check_demo(tmp_path):
    replies = _rpc(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize",
         "params": {"protocolVersion": "2025-06-18"}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
         "params": {"name": "check", "arguments": {"demo": True, "platform": "vapi"}}},
        cwd=tmp_path)
    assert replies[1]["result"]["serverInfo"]["version"] == hotato.__version__
    tools = [t["name"] for t in replies[2]["result"]["tools"]]
    assert tools == list(mcp_server.available_tools())
    assert tools[:5] == list(mcp_server.CORE_TOOL_NAMES) == ["check", "scan", "pin", "prove", "init"]
    assert set(tools[:5]) == cli._PUBLIC_SURFACE
    call = replies[3]["result"]
    out = call["structuredContent"]
    assert call["isError"] is False and out["exit_code"] == 0
    assert out["command"] == "hotato check"
    assert out["result"]["kind"] == "autopsy" and out["result"]["incidents"]
    assert out["result"]["incidents"][0]["fix"]
    assert out["result"]["report_path"] == ""
    assert out["result"]["audio_included"] is False
    assert out["result"]["incidents"][0]["t_sec"] == out["result"]["incidents"][0]["start_sec"]
    assert (tmp_path / "hotato-output" / f"handoff-{out['result']['id']}.html").is_file()
    assert str(tmp_path) not in json.dumps(call)
    assert not any(item["type"] == "resource_link" for item in call["content"])


@pytest.mark.parametrize("command", mcp_server.CORE_TOOL_NAMES)
def test_every_tool_property_is_a_flag_of_its_command(command):
    parser = mcp_server._command_parser(command)
    subs = mcp_server._subparsers(parser)
    flags = {f for p in [parser, *subs.values()] for a in p._actions for f in a.option_strings}
    for name, (flag, _kind, _text) in mcp_server._SPECS[command][1].items():
        assert not flag or flag in flags, f"{command}.{name}: {flag} is not a flag"
    assert mcp_server.input_schema(command)["properties"]


def test_a_refusal_is_a_tool_error_naming_the_next_command(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    out = mcp_server.run("pin", {"ref": "apx-000000000000"})
    assert out["ok"] is False and out["exit_code"] == 2
    assert "hotato check RECORDING" in out["result"]["message"]


# --- --format json output ----------------------------------------------------

def test_each_command_json_output_matches_the_output_schema(tmp_path, monkeypatch):
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads((Path(hotato.__file__).parent / "schema" / "output.v1.json")
                        .read_text(encoding="utf-8"))
    monkeypatch.chdir(tmp_path)
    runs = [("check", {"demo": True}),
            ("scan", {"from": "vapi", "demo": True}),
            ("pin", {"ref": "apx-6b6440627a76"}),
            ("prove", {"contracts": "contracts"}),
            ("init", {"dry_run": True})]
    for command, args in runs:
        out = mcp_server.run(command, args)
        assert out["exit_code"] in (0, 1), (command, out)
        jsonschema.validate(out["result"], {**schema["$defs"][command],
                                            "$defs": schema["$defs"]})


# --- skills, plugin and registry --------------------------------------------

_DOCS = sorted([*ROOT.glob("skills/*/SKILL.md"), *ROOT.glob("plugins/hotato/**/*.md")])


def _hotato_commands(text):
    """Every `hotato <command> ...` line in the code of a markdown file."""
    for line in re.findall(r"`([^`\n]*)`|^\s{3,}(hotato .*)$", text, re.M):
        code = (line[0] or line[1]).split(" #")[0]
        for part in re.split(r"&&|\|", code):
            words = shlex.split(part.strip())
            if len(words) > 1 and words[0] == "hotato" and re.match(r"[a-z]", words[1]):
                yield words


def test_skills_exist_and_the_plugin_mirrors_them():
    names = sorted(p.parent.name for p in ROOT.glob("skills/*/SKILL.md"))
    assert names == ["add-voice-regression-ci", "find-voice-agent-interruptions",
                     "pin-and-prove-a-voice-fix", "simulate-before-release", "watch-production-calls"]
    for name in names:
        text = (ROOT / "skills" / name / "SKILL.md").read_text(encoding="utf-8")
        assert text.startswith(f"---\nname: {name}\ndescription: ")
        assert (ROOT / "plugins/hotato/skills" / name / "SKILL.md").read_text(
            encoding="utf-8") == text


def test_every_command_in_the_skills_and_plugin_is_registered_with_real_flags():
    from hotato import commands
    seen = 0
    for path in _DOCS:
        for words in _hotato_commands(path.read_text(encoding="utf-8")):
            command = words[1]
            known = cli._PUBLIC_SURFACE | commands.registered_names()
            assert command in known, f"{path}: hotato {command}"
            parser = mcp_server._command_parser(command)
            parsers = [parser, *mcp_server._subparsers(parser).values()]
            flags = {f for p in parsers for a in p._actions for f in a.option_strings}
            for word in words[2:]:
                if word.startswith("--"):
                    assert word.split("=")[0] in flags, f"{path}: {' '.join(words)}"
            seen += 1
    assert seen >= 25
    for rel in ("plugins/hotato/.mcp.json", "packages/hotato-mcp/registry/mcp-so.json"):
        doc = json.loads((ROOT / rel).read_text(encoding="utf-8"))
        servers = doc.get("mcpServers") or doc["server_config"]["mcpServers"]
        assert servers["hotato"]["args"] == ["--from", "hotato", "hotato-mcp"]
    mcp_so = json.loads((ROOT / "packages/hotato-mcp/registry/mcp-so.json").read_text("utf-8"))
    assert mcp_so["tools"] == list(mcp_server.available_tools())


def test_the_interruptions_skill_names_every_incident_kind():
    text = (ROOT / "skills/find-voice-agent-interruptions/SKILL.md").read_text("utf-8")
    result = " ".join(text.split("## Read the result")[1].split())
    # SILENCE is not a label: autopsy.py gives it to a one-channel latency spike.
    for kind in [*autopsy._KIND_LABELS.values(), "SILENCE"]:
        assert re.search(rf"\b{kind}\b", result), f"the skill does not name {kind}"


def test_plugin_text_counts_the_tools_and_skills_it_ships():
    for rel in ("plugins/hotato/.claude-plugin/plugin.json", ".claude-plugin/marketplace.json"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert f"MCP server ({len(mcp_server.available_tools())} tools) and five skills" in text, rel


def test_skills_name_only_tools_the_server_can_list():
    for path in ROOT.glob("skills/*/SKILL.md"):
        text = path.read_text(encoding="utf-8")
        for line in re.findall(r"MCP: ([^.]*)\.", text):
            for name in re.findall(r"`(\w+)`", line):
                assert name in mcp_server.TOOL_NAMES, f"{path}: {name}"


def test_registry_and_plugin_files_carry_the_release_version_and_sync_with_it():
    sys.path.insert(0, str(ROOT / "scripts"))
    try:
        import sync_version
    finally:
        sys.path.pop(0)
    v = _version()
    for rel in ("server.json", ".claude-plugin/marketplace.json",
                "plugins/hotato/.claude-plugin/plugin.json",
                "packages/hotato-mcp/pyproject.toml",
                "packages/hotato-mcp/registry/mcp-so.json",
                "packages/hotato-mcp/registry/smithery.yaml",
                "packages/hotato-mcp/src/hotato_mcp/__init__.py"):
        assert rel in sync_version.SITES
        assert re.search(r"(?<![\d.])" + re.escape(v) + r"(?![\d])",
                         (ROOT / rel).read_text(encoding="utf-8")), rel
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'hotato-mcp = "hotato.mcp_server:main"' in pyproject


def test_github_topics_file_lists_valid_topics():
    topics = (ROOT / ".github" / "topics.txt").read_text(encoding="utf-8").split()
    assert len(topics) == len(set(topics)) <= 20
    assert all(re.fullmatch(r"[a-z0-9][a-z0-9-]{0,49}", t) for t in topics), topics
    assert {"voice-agents", "mcp", "claude-code", "agent-skills"} <= set(topics)


def test_usage_error_is_the_json_error_shape_under_format_json(capsys):
    import json as _json

    from hotato import cli as _cli
    try:
        _cli._dispatch(["init", "starter", "--format", "json"])
    except SystemExit as e:
        assert e.code == 2
    out = _json.loads(capsys.readouterr().out)
    assert out["ok"] is False and out["error_code"] == "usage_error" and "--stack" in out["message"]


@pytest.mark.parametrize("fmt, is_json", [
    (["--format", "json"], True), (["--form", "json"], True), (["--form=json"], True), (["--for", "json"], True),
    (["--format", "text"], False), (["--form", "text"], False), (["--form=text"], False),
])
def test_usage_error_shape_follows_a_shortened_format(fmt, is_json, capsys):
    import json as _json

    from hotato import cli as _cli
    with pytest.raises(SystemExit) as e:
        _cli._dispatch(["check", *fmt, "--bogus"])
    assert e.value.code == 2
    out, err = capsys.readouterr()
    if is_json:
        doc = _json.loads(out)
        assert doc["error_code"] == "usage_error" and "--bogus" in doc["message"] and err == ""
    else:
        assert out == "" and "--bogus" in err


def test_a_folder_named_json_does_not_ask_for_json():
    from hotato import cli as _cli
    assert not _cli._wants_json(["check", "--fo", "json"])


def test_badge_reads_prove_json(tmp_path):
    import json as _json

    from hotato import badge as _badge
    doc = {"tool": "hotato", "schema_version": "hotato.proof.v1", "overall": "pass", "content_id": "x",
           "lanes": [{"lane": "contracts", "verdict": "pass", "counts": {"contracts": 3, "passed": 3}}]}
    p = tmp_path / "proof.json"
    p.write_text(_json.dumps(doc))
    assert _badge._count_result(doc) == (3, 3, True)
    doc["overall"] = "fail"
    doc["lanes"][0]["counts"]["passed"] = 2
    assert _badge._count_result(doc) == (2, 3, False)
