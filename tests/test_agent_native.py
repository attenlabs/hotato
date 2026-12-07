"""Agent-native distribution: skills, the Claude Code plugin, the MCP core-loop
tools, the registry listings and their lockstep with the CLI.

What is pinned here:

  * every SKILL.md (skills/ and the plugin) has valid Agent Skills frontmatter
    and the plugin's copy of each skill is byte-identical to skills/;
  * every ``hotato ...`` command a skill names exists: the command in
    ``hotato --help`` (or ``hotato lab --help``), the subcommand and every flag
    in the ``describe`` manifest generated from the CLI's own parser;
  * every MCP core tool runs a CLI command that exists with flags it takes, the
    core loop from ``describe`` has a tool for each step, the registered tool
    set equals ``mcp_server.TOOL_NAMES``, and each tool's JSON equals the CLI's
    JSON for the same command once the added envelope keys are removed;
  * the plugin, the marketplace entry, the hotato-mcp package and the registry
    listings carry the pyproject version.

The MCP extra is not a test dependency: a minimal FastMCP stand-in captures the
registrations, as in tests/test_mcp_new_tools.py.
"""

from __future__ import annotations

import contextlib
import importlib.resources
import importlib.util
import inspect
import io
import json
import os
import re
import shlex
import sys
import types
from pathlib import Path

import pytest

from hotato import cli, pincmd, retire
from hotato import mcp_server as m

ROOT = Path(__file__).resolve().parent.parent
SKILLS = ROOT / "skills"
PLUGIN = ROOT / "plugins" / "hotato"
MCP_PKG = ROOT / "packages" / "hotato-mcp"
REGISTRY = MCP_PKG / "registry"
# The demo fixtures are resolved from the IMPORTED hotato package, not from
# ROOT/src: the MCP input sandbox trusts the installed package's own data dir,
# and when the suite runs from an extracted sdist against a non-editable
# install (the sdist-guard job) ROOT/src is a different, untrusted tree.
DEMO_AUDIO = (Path(str(importlib.resources.files("hotato").joinpath("data")))
              / "demo" / "failing" / "audio")
DEMO_CALL = DEMO_AUDIO / "fd-01-missed-interruption.example.wav"

EXPECTED_SKILLS = {
    "test-my-voice-agent",
    "turn-taking-debug",
    "add-voice-ci",
    "generate-scenarios",
}
ALLOWED_FRONTMATTER = {"name", "description", "license", "compatibility",
                       "metadata", "allowed-tools"}


# --- helpers -----------------------------------------------------------------

def _version() -> str:
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    return re.search(r'(?m)^version\s*=\s*"([^"]+)"', text).group(1)


def _cli_stdout(argv) -> tuple:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = cli.main(list(argv))
        except SystemExit as exc:
            code = exc.code
    return code, out.getvalue()


_MANIFEST = None


def _manifest() -> dict:
    global _MANIFEST
    if _MANIFEST is None:
        code, out = _cli_stdout(["describe", "--format", "json"])
        assert code == 0
        _MANIFEST = json.loads(out)
    return _MANIFEST


def _entry(path: list) -> dict:
    """The describe entry for a command path (``["vapi", "health"]``)."""
    top = {c["name"]: c for c in _manifest()["subcommands"]}
    entry = top.get(path[0])
    assert entry is not None, f"`hotato {path[0]}` is not a CLI command"
    if len(path) > 1:
        subs = {s["name"]: s for s in entry.get("subcommands") or []}
        key = " ".join(path[:2])
        assert key in subs, f"`hotato {key}` is not a CLI subcommand"
        entry = subs[key]
    return entry


def _flags(entry: dict) -> set:
    names = set()
    for arg in entry.get("args") or []:
        names.update(arg["name"].split("/"))
    return names


def _help_commands(argv) -> set:
    """Command names a help screen lists (4-space indented for the top level
    and its aliases in parentheses, 2-space for `hotato lab`)."""
    _, out = _cli_stdout(argv)
    names = set()
    for m_ in re.finditer(r"^ {2,4}([a-z][\w-]*)(?: \(([\w, -]+)\))?(?=\s)", out, re.M):
        names.add(m_.group(1))
        if m_.group(2):
            names.update(a.strip() for a in m_.group(2).split(","))
    return names


def _frontmatter(text: str) -> dict:
    match = re.match(r"---\n(.*?)\n---\n", text, re.S)
    assert match, "SKILL.md must open with a --- frontmatter block"
    fields = {}
    for line in match.group(1).splitlines():
        key, sep, value = line.partition(":")
        assert sep and key == key.strip() and value.startswith(" "), (
            f"frontmatter line is not `key: value`: {line!r}")
        fields[key] = value.strip()
    return fields


def _all_skill_files() -> list:
    return sorted(set(SKILLS.glob("*/SKILL.md")) | set(PLUGIN.glob("skills/*/SKILL.md")))


def _skill_commands(text: str) -> list:
    """Every ``hotato ...`` command in a skill: fenced code lines and inline
    code spans that start with ``hotato ``."""
    commands = []
    for block in re.findall(r"```[a-z]*\n(.*?)```", text, re.S):
        for line in block.splitlines():
            line = line.strip()
            if line.startswith("hotato "):
                commands.append(line)
    prose = re.sub(r"```.*?```", "", text, flags=re.S)
    commands.extend(s for s in re.findall(r"`([^`\n]+)`", prose)
                    if s.startswith("hotato "))
    return commands


def _load_script(path: Path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _FakeFastMCP:
    def __init__(self, name):
        self.name = name
        self.tools = {}

    def tool(self, name=None, description=None):
        def deco(fn):
            self.tools[name or fn.__name__] = (fn, description)
            return fn
        return deco

    def run(self):  # pragma: no cover - never started in a test
        raise AssertionError("the stdio transport must not start in a test")


@pytest.fixture()
def fake_server():
    saved = {k: sys.modules.get(k) for k in
             ("mcp", "mcp.server", "mcp.server.fastmcp", "mcp.server.mcpserver")}
    mcp_mod = types.ModuleType("mcp")
    server_mod = types.ModuleType("mcp.server")
    fastmcp_mod = types.ModuleType("mcp.server.fastmcp")
    fastmcp_mod.FastMCP = _FakeFastMCP
    server_mod.fastmcp = fastmcp_mod
    mcp_mod.server = server_mod
    sys.modules.update({"mcp": mcp_mod, "mcp.server": server_mod,
                        "mcp.server.fastmcp": fastmcp_mod,
                        "mcp.server.mcpserver": None})
    try:
        yield m.build_server()
    finally:
        for k, v in saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v


@pytest.fixture()
def workdir(tmp_path, monkeypatch):
    """A clean working directory and home with no stack credentials."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HOTATO_HOME", str(tmp_path / ".hotato"))
    monkeypatch.delenv("HOTATO_MCP_INPUT_DIR", raising=False)
    for key in list(os.environ):
        if key.endswith(("_API_KEY", "_AUTH_TOKEN", "_ACCOUNT_SID")):
            monkeypatch.delenv(key, raising=False)
    return tmp_path


def _strip_added(payload: dict) -> dict:
    return {k: v for k, v in payload.items() if k not in m.CORE_TOOL_ADDED_KEYS}


def _shape(obj):
    if isinstance(obj, dict):
        return {k: _shape(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_shape(obj[0])] if obj else []
    return type(obj).__name__


# --- 1. skills ---------------------------------------------------------------

def test_expected_skills_exist():
    names = {p.parent.name for p in SKILLS.glob("*/SKILL.md")}
    assert EXPECTED_SKILLS <= names, EXPECTED_SKILLS - names


@pytest.mark.parametrize("path", _all_skill_files(), ids=lambda p: str(p.relative_to(ROOT)))
def test_skill_frontmatter_is_valid(path):
    text = path.read_text(encoding="utf-8")
    fields = _frontmatter(text)
    assert set(fields) <= ALLOWED_FRONTMATTER, set(fields) - ALLOWED_FRONTMATTER
    name = fields.get("name", "")
    assert re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", name) and len(name) <= 64, name
    assert name == path.parent.name, "the skill name must equal its folder name"
    desc = fields.get("description", "")
    assert 20 <= len(desc) <= 1024, len(desc)
    assert "<" not in desc and ">" not in desc
    body = text.split("---\n", 2)[2]
    assert body.strip().startswith("# "), "the body opens with a title"
    assert len(body.splitlines()) < 500, "keep SKILL.md short"


def test_plugin_mirror_matches_skills():
    sync = _load_script(ROOT / "scripts" / "sync_skills.py")
    assert sync.drift() == [], (
        "plugins/hotato/skills is out of date; run python3 scripts/sync_skills.py")
    assert set(sync.skill_names()) == {p.parent.name for p in SKILLS.glob("*/SKILL.md")}


def test_every_skill_script_is_referenced_and_compiles():
    for script in SKILLS.glob("*/scripts/*.py"):
        skill = (script.parent.parent / "SKILL.md").read_text(encoding="utf-8")
        assert f"scripts/{script.name}" in skill, script
        compile(script.read_text(encoding="utf-8"), str(script), "exec")


def test_top_level_and_lab_help_list_commands():
    top = _help_commands(["--help"])
    lab = _help_commands(["lab", "--help"])
    for name in ("check", "scan", "pin", "prove", "connect", "describe", "test", "ui", "lab"):
        assert name in top or name == "lab", name
    for name in ("init", "bench", "trace", "analyze"):
        assert name in lab, name
    # retired commands still run but are listed nowhere (docs/RETIRED.md)
    for name in ("vapi", "pull", "simulate", "scenario", "plan", "run", "assert"):
        assert name not in top and name not in lab, name


@pytest.mark.parametrize("path", _all_skill_files(), ids=lambda p: str(p.relative_to(ROOT)))
def test_every_skill_command_exists_in_the_cli(path):
    top = _help_commands(["--help"])
    lab = _help_commands(["lab", "--help"])
    commands = _skill_commands(path.read_text(encoding="utf-8"))
    assert commands, f"{path} names no hotato command"
    for line in commands:
        tokens = shlex.split(line)[1:]
        if tokens[0] == "lab":
            assert tokens[1] in lab, f"`hotato lab {tokens[1]}` is not in `hotato lab --help`: {line}"
            tokens = tokens[1:]
        else:
            assert tokens[0] in top, f"`hotato {tokens[0]}` is not in `hotato --help`: {line}"
        path_ = [tokens[0]]
        entry = _entry(path_)
        subs = {s["name"] for s in entry.get("subcommands") or []}
        if len(tokens) > 1 and f"{tokens[0]} {tokens[1]}" in subs:
            path_.append(tokens[1])
        elif (subs and len(tokens) > 1 and not tokens[1].startswith("-")
              and not any(not a["name"].startswith("-") for a in entry["args"])):
            pytest.fail(f"`{line}` names no subcommand of `hotato {tokens[0]}` ({sorted(subs)})")
        flags = _flags(_entry(path_))
        for tok in tokens[len(path_):]:
            if tok.startswith("--"):
                flag = tok.split("=", 1)[0]
                assert flag in flags, f"`{flag}` is not a flag of `hotato {' '.join(path_)}`: {line}"


# --- 2. MCP core tools match the CLI ----------------------------------------

def test_core_tools_are_in_the_inventory():
    assert len(set(m.TOOL_NAMES)) == len(m.TOOL_NAMES)
    assert set(m.CORE_TOOL_NAMES) <= set(m.TOOL_NAMES)
    for name in ("check", "scan", "pull", "pin", "prove", "run_scenarios",
                 "list_incidents", "describe_metrics"):
        assert name in m.CORE_TOOL_NAMES, name


@pytest.mark.parametrize("tool", sorted(m.CORE_TOOL_SPECS))
def test_core_tool_command_and_flags_exist_in_the_cli(tool):
    spec = m.CORE_TOOL_SPECS[tool]
    command = list(spec["command"])
    listed = _help_commands(["lab", "--help"] if command[0] == "lab" else ["--help"])
    if command[0] == "lab":
        command = command[1:]
    # a tool may still run a retired command: it works, it is just hidden from the listings
    listed = listed | set(retire.retired_top_level())
    paths = ([[s if t == "{stack}" else t for t in command] for s in m.HEALTH_STACKS]
             if "{stack}" in command else [command])
    for path in paths:
        assert path[0] in listed, f"{tool}: `{path[0]}` is not in its help screen"
        entry = _entry(path)
        flags = _flags(entry)
        emitted = (list(spec.get("options", {}).values())
                   + list(spec.get("repeat", {}).values())
                   + list(spec.get("switches", {}).values())
                   + list(spec.get("fixed", ())))
        missing = [f for f in emitted if f not in flags]
        assert not missing, f"{tool}: `hotato {' '.join(path)}` has no {missing}"
        if spec.get("no_command"):
            continue
        fmt = [a for a in entry["args"] if a["name"] == "--format"]
        assert fmt and "json" in (fmt[0].get("choices") or []), (
            f"{tool}: `hotato {' '.join(path)}` has no --format json")
        positionals = [a["name"] for a in entry["args"] if not a["name"].startswith("-")]
        assert len(spec.get("positional", ())) <= len(positionals), tool


def test_every_core_loop_step_has_a_tool():
    covered = set()
    for spec in m.CORE_TOOL_SPECS.values():
        cmd = [t for t in spec["command"] if t != "lab"]
        if "{stack}" in cmd:
            covered.update(f"{s} {cmd[1]}" for s in m.HEALTH_STACKS)
        else:
            covered.add(" ".join(cmd))
    for step in _manifest()["core_loop"]:
        words = step["command"].split()[1:]
        path = " ".join(w for w in words[:2] if not w.startswith(("-", ".", "apx")))
        assert path in covered or words[0] in covered, (
            f"core loop step `{step['command']}` has no MCP tool")


def test_registered_tools_equal_the_inventory(fake_server):
    assert set(fake_server.tools) == set(m.TOOL_NAMES)


@pytest.mark.parametrize("tool", sorted(set(m.CORE_TOOL_SPECS) - {"list_incidents"}))
def test_core_tool_parameters_map_to_cli_arguments(fake_server, tool):
    fn = fake_server.tools[tool]
    description = fake_server.specs[tool].description
    spec = m.CORE_TOOL_SPECS[tool]
    mapped = (set(spec.get("positional", ())) | set(spec.get("options", {}))
              | set(spec.get("repeat", {})) | set(spec.get("switches", {})))
    if "{stack}" in spec["command"]:
        mapped.add("stack")
    assert set(inspect.signature(fn).parameters) == mapped, tool
    assert description and description == m._CORE_TOOL_DESCRIPTIONS[tool]


def test_core_tool_argv_builder():
    assert m.core_tool_argv("pull", stack="vapi", limit=5, call_ids=["a", "b"],
                            allow_mono=True, score=False) == [
        "lab", "pull", "--stack", "vapi", "--limit", "5", "--call-id", "a",
        "--call-id", "b", "--allow-mono", "--format", "json"]
    assert m.core_tool_argv("health", stack="retell", last="2w") == [
        "retell", "health", "--last", "2w", "--format", "json"]
    assert m.core_tool_argv("list_scenarios") == [
        "lab", "simulate", "--list", "--format", "json"]
    assert m.core_tool_argv("prove", contracts="contracts", name="nightly") == [
        "prove", "--contracts", "contracts", "--name", "nightly", "--format", "json"]


@pytest.mark.parametrize("tool,params", [
    ("check", {"demo": True}),
    ("describe_metrics", {}),
    ("describe_metrics", {"family": "timing"}),
    ("list_scenarios", {}),
    ("describe", {}),
])
def test_core_tool_json_equals_cli_json(workdir, tool, params):
    via_tool = m.run_core_tool(tool, **params)
    argv = m.core_tool_argv(tool, **params)
    code, out = _cli_stdout(argv)
    via_cli = json.loads(out)
    assert via_tool["exit_code"] == code
    assert via_tool["cli_command"] == "hotato " + " ".join(argv)
    for key in ("evidence_status", "refusal_reason", "artifact_digests",
                "pending_irreversible_action"):
        assert key in via_tool
    assert _strip_added(via_tool) == _strip_added(via_cli)


def test_check_pin_prove_loop_through_the_tools(workdir):
    checked = m.run_core_tool("check", recording=str(DEMO_CALL))
    assert checked["kind"] == "autopsy" and checked["exit_code"] == 0
    assert checked["evidence_status"] == 2
    listed = m.mcp_list_incidents()
    assert listed["kind"] == "incident-list" and listed["count"] == len(checked["incidents"])
    first = listed["incidents"][0]
    assert {k: first[k] for k in checked["incidents"][0]} == checked["incidents"][0]
    assert first["autopsy_id"] == checked["id"] and first["pinnable"] is True

    pinned = m.run_core_tool("pin", ref=first["id"], out="contracts")
    assert pinned["exit_code"] == 0 and pinned["pin"]["ref"] == first["id"]
    assert pinned["artifact_digests"] == [
        pinned["contract"]["attestation"]["canonical_digest"]]
    code, out = _cli_stdout(["pin", first["id"], "--out", "contracts-cli",
                             "--format", "json"])
    assert code == 0
    assert _shape(_strip_added(pinned)) == _shape(_strip_added(json.loads(out)))

    proved = m.run_core_tool("prove", contracts="contracts", out="proof")
    # a pinned known failure is red until the agent is fixed and recaptured
    assert proved["exit_code"] == 1 and proved["overall"] == "fail"
    assert proved["artifact_digests"] == [proved["content_id"]]
    code, out = _cli_stdout(["prove", "--contracts", "contracts", "--out",
                             "proof-cli", "--format", "json"])
    assert code == 1
    assert _shape(_strip_added(proved)) == _shape(_strip_added(json.loads(out)))


def test_scan_tool_matches_cli_shape(workdir):
    via_tool = m.run_core_tool("scan", directory=str(DEMO_AUDIO))
    assert via_tool["kind"] == "scan-folder" and via_tool["exit_code"] == 0
    code, out = _cli_stdout(["scan", str(DEMO_AUDIO), "--format", "json"])
    assert code == 0
    via_cli = _strip_added(json.loads(out))
    via_tool = _strip_added(via_tool)
    via_cli.pop("prior_runs")  # the second run sees the first one's envelope
    via_tool.pop("prior_runs")
    assert _shape(via_tool) == _shape(via_cli)


def test_scenario_tools(workdir):
    (workdir / "prompt.txt").write_text(
        "You help callers book, move or cancel appointments. Always verify the "
        "caller's date of birth. Never give medical advice.\n", encoding="utf-8")
    gen = m.run_core_tool("generate_scenarios", prompt="prompt.txt", out="gen",
                          max_scenarios=2)
    assert gen["kind"] == "scenario-generate" and len(gen["scenarios"]) == 2
    sim = m.run_core_tool("run_scenarios", scenario=gen["scenarios"][0]["path"],
                          out="sim")
    assert sim["kind"] == "simulate" and sim["exit_code"] == 0
    assert sim["all_simulated"] is True


def test_list_incidents_filters_and_refusals(workdir):
    m.run_core_tool("check", demo=True)
    assert m.mcp_list_incidents(severity="warning")["count"] == 0
    assert m.mcp_list_incidents(severity="CRITICAL")["count"] >= 1
    assert m.mcp_list_incidents(autopsy_id="apx-000000000000")["count"] == 0
    bad = m._guarded(m.mcp_list_incidents, severity="loud")
    assert bad["ok"] is False and bad["exit_code"] == 2
    missing = m._guarded(m.mcp_list_incidents, from_dir="nope")
    assert missing["ok"] is False and "not a directory" in missing["message"]


def test_refusals_use_the_shared_error_envelope(workdir, monkeypatch):
    import socket

    def _no_network(*a, **k):
        raise AssertionError("a refused pull must not reach the network")

    monkeypatch.setattr(socket.socket, "connect", _no_network)
    pulled = m._guarded(m.run_core_tool, "pull", stack="vapi", limit=1)
    assert pulled["ok"] is False and pulled["exit_code"] == 2
    assert pulled["refusal_reason"] == pulled["message"]
    assert "hotato connect vapi" in pulled["message"]
    assert m._guarded(m.run_core_tool, "health", stack="nope")["ok"] is False
    escaped = m._guarded(m.run_core_tool, "check", recording="/etc/passwd")
    assert escaped["ok"] is False and "refusing to read" in escaped["message"]
    usage = m._guarded(m.run_core_tool, "pin", ref="apx-0", expect="maybe")
    assert usage["ok"] is False and usage["error_code"] == "usage_error"


@pytest.mark.parametrize("tool,params", [
    ("pin", {"ref": "--out=/tmp/elsewhere"}),
    ("check", {"recording": "--trace=/etc/passwd"}),
    ("scan", {"directory": "--out=x.json"}),
    ("run_scenarios", {"scenario": "--chat=http://example.com/chat"}),
])
def test_positional_arguments_never_become_flags(workdir, tool, params):
    resp = m._guarded(m.run_core_tool, tool, **params)
    assert resp["ok"] is False and "must not start with '-'" in resp["message"]


def test_write_paths_use_the_write_sandbox(workdir, monkeypatch, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside")
    monkeypatch.setenv("HOTATO_MCP_REPORT_DIR", str(workdir / "reports"))
    (workdir / "reports").mkdir()
    refused = m._guarded(m.run_core_tool, "prove", contracts="contracts",
                         out=str(outside))
    assert refused["ok"] is False and "refusing to write" in refused["message"]
    monkeypatch.delenv("HOTATO_MCP_REPORT_DIR")
    (workdir / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
    clobber = m._guarded(m.run_core_tool, "prove", contracts="contracts",
                         junit="pyproject.toml")
    assert clobber["ok"] is False and "refusing to overwrite" in clobber["message"]
    assert (workdir / "pyproject.toml").read_text(encoding="utf-8") == "[project]\n"
    escaped = m._guarded(m.run_core_tool, "pull", stack="vapi", out="/etc/calls")
    assert escaped["ok"] is False and "refusing to write" in escaped["message"]


def test_tool_never_writes_to_the_real_stdout(workdir, capsys):
    m.run_core_tool("describe_metrics")
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == ""


# --- 3. skill scripts --------------------------------------------------------

def test_pin_candidates_script_agrees_with_pin(workdir, capsys):
    script = _load_script(SKILLS / "test-my-voice-agent" / "scripts" / "pin_candidates.py")
    assert script.PINNABLE_SCAN_KINDS == set(pincmd.EXPECT_BY_SCAN_KIND)
    checked = m.run_core_tool("check", demo=True)
    rows = script.rows(checked)
    assert rows and rows[0]["pinnable"] is True
    assert rows[0]["pin_command"] == f"hotato pin {checked['incidents'][0]['id']} --format json"
    assert script.main([checked["envelope_path"]]) == 0
    assert "hotato pin apx-" in capsys.readouterr().out


def test_map_fixes_script_reads_fix_map_and_plan(workdir):
    script = _load_script(SKILLS / "turn-taking-debug" / "scripts" / "map_fixes.py")
    check = m.run_core_tool("check", recording=str(DEMO_CALL))
    code, out = _cli_stdout(["run", "--stereo", str(DEMO_CALL), "--stack", "vapi",
                             "--format", "json"])
    assert code == 1
    result = json.loads(out)
    (workdir / "result.json").write_text(out, encoding="utf-8")
    code, out = _cli_stdout(["plan", "result.json", "--stack", "vapi", "--format", "json"])
    assert code == 0
    doc = script.build(check, result, json.loads(out))
    fix = doc["fixes"][0]
    assert fix["fix_class"] == result["fix_map"][0]["fix_class"]
    assert fix["parameter"] == result["fix_map"][0]["knob"]["parameter"]
    assert doc["plan"]["platform_mutation_performed"] is False
    assert "setting:" in script.render(doc) or fix["fix_class"] != "config"


# --- 4. plugin, package, registry and docs lockstep -------------------------

def test_versions_in_lockstep():
    version = _version()
    plugin = json.loads((PLUGIN / ".claude-plugin" / "plugin.json").read_text())
    market = json.loads((ROOT / ".claude-plugin" / "marketplace.json").read_text())
    entry = [p for p in market["plugins"] if p["name"] == "hotato"][0]
    assert plugin["version"] == entry["version"] == version
    shim = (MCP_PKG / "pyproject.toml").read_text(encoding="utf-8")
    assert re.search(r'(?m)^version = "([^"]+)"', shim).group(1) == version
    init = _load_script(MCP_PKG / "src" / "hotato_mcp" / "__init__.py")
    assert init.__version__ == version
    smithery = (REGISTRY / "smithery.yaml").read_text(encoding="utf-8")
    assert re.search(r"(?m)^# version: (\S+)$", smithery).group(1) == version
    listing = json.loads((REGISTRY / "mcp-so.json").read_text(encoding="utf-8"))
    assert listing["version"] == version


def test_registry_listings_describe_the_server():
    listing = json.loads((REGISTRY / "mcp-so.json").read_text(encoding="utf-8"))
    assert listing["tools"] == list(m.TOOL_NAMES)
    args = listing["server_config"]["mcpServers"]["hotato"]["args"]
    assert args == ["--from", "hotato[mcp]", "hotato-mcp"]
    smithery = (REGISTRY / "smithery.yaml").read_text(encoding="utf-8")
    assert "type: stdio" in smithery
    assert "args: ['--from', 'hotato[mcp]', 'hotato-mcp']" in smithery
    glama = json.loads((REGISTRY / "glama.json").read_text(encoding="utf-8"))
    assert glama["$schema"] == "https://glama.ai/mcp/schemas/server.json"
    assert glama["maintainers"]


def test_plugin_bundles_the_skills_and_the_server():
    market = json.loads((ROOT / ".claude-plugin" / "marketplace.json").read_text())
    entry = [p for p in market["plugins"] if p["name"] == "hotato"][0]
    assert (ROOT / entry["source"]).resolve() == PLUGIN.resolve()
    mcp = json.loads((PLUGIN / ".mcp.json").read_text())
    assert mcp["mcpServers"]["hotato"]["args"] == ["--from", "hotato[mcp]", "hotato-mcp"]
    for name in EXPECTED_SKILLS:
        assert (PLUGIN / "skills" / name / "SKILL.md").is_file(), name


def test_hotato_mcp_runs_as_a_module():
    main_py = MCP_PKG / "src" / "hotato_mcp" / "__main__.py"
    text = main_py.read_text(encoding="utf-8")
    assert "from . import main" in text and "sys.exit(main())" in text
    readme = (MCP_PKG / "README.md").read_text(encoding="utf-8")
    for name in m.TOOL_NAMES:
        assert f"`{name}`" in readme, f"packages/hotato-mcp/README.md does not name {name}"


def test_docs_name_every_skill_and_core_tool():
    agent_native = (ROOT / "docs" / "AGENT-NATIVE.md").read_text(encoding="utf-8")
    agents = (ROOT / "AGENTS.md").read_text(encoding="utf-8")
    llms = (ROOT / "llms.txt").read_text(encoding="utf-8")
    mcp_doc = (ROOT / "docs" / "MCP.md").read_text(encoding="utf-8")
    for name in EXPECTED_SKILLS:
        for label, text in (("docs/AGENT-NATIVE.md", agent_native),
                            ("AGENTS.md", agents), ("llms.txt", llms)):
            assert f"`{name}`" in text, f"{label} does not name the {name} skill"
    for tool in m.CORE_TOOL_NAMES:
        for label, text in (("docs/AGENT-NATIVE.md", agent_native),
                            ("docs/MCP.md", mcp_doc), ("AGENTS.md", agents),
                            ("llms.txt", llms)):
            assert f"`{tool}`" in text, f"{label} does not name the {tool} tool"
    assert "docs/AGENT-NATIVE.md" in llms
