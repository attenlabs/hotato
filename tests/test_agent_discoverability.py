"""Agent discoverability surfaces: one core loop everywhere (generated from the CLI),
package metadata, MCP client docs, Context7 file, Claude Code plugin + skill, hotato-mcp shim."""

import base64
import importlib.util
import json
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOOP_FILES = ("README.md", "AGENTS.md", "llms.txt", "plugins/hotato/skills/hotato/SKILL.md")
BLOCK = re.compile(r"<!-- core-loop:begin[^\n]*-->\n(.*?)\n<!-- core-loop:end -->", re.S)


def _read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as fh:
        return fh.read()


def _version():
    return re.search(r'(?m)^version\s*=\s*"([^"]+)"', _read("pyproject.toml")).group(1)


def _describe_loop():
    env = dict(os.environ, PYTHONPATH=os.path.join(ROOT, "src"))
    out = subprocess.run([sys.executable, "-m", "hotato", "describe", "--format", "json"],
                         capture_output=True, text=True, env=env, check=True).stdout
    return json.loads(out)["core_loop"]


def test_core_loop_blocks_match_hotato_describe():
    expected = "\n".join(f"{s['step']}. `{s['command']}` -- {s['purpose']}" for s in _describe_loop())
    for name in LOOP_FILES:
        m = BLOCK.search(_read(*name.split("/")))
        assert m, f"{name}: core-loop block missing"
        assert m.group(1) == expected, (
            f"{name}: core loop drifted from `hotato describe`; run python3 scripts/sync_core_loop.py")


def test_sync_core_loop_check_passes():
    r = subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "sync_core_loop.py"), "--check"],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_no_other_five_step_loop_is_advertised_as_the_core_loop():
    for name in ("llms.txt", "README.md"):
        assert "hotato autopsy RECORDING" not in _read(name)


def test_pyproject_urls_and_keywords():
    py = _read("pyproject.toml")
    assert 'Documentation = "https://hotato.dev/docs/"' in py
    for url in ("https://hotato.dev/atlas/", "https://hotato.dev/docs/mcp", "https://hotato.dev/llms.txt"):
        assert f'"{url}"' in py
    for kw in ("mcp-server", "model-context-protocol", "turn-detection", "endpointing", "dead-air", "latency"):
        assert f'"{kw}"' in py


def test_readme_links_the_atlas():
    assert "https://hotato.dev/atlas/" in _read("README.md")


def test_mcp_doc_covers_each_client_with_the_real_entry_point():
    doc = _read("docs", "MCP.md")
    assert 'claude mcp add hotato -- uvx --from "hotato[mcp]" hotato-mcp' in doc
    for needle in (".vscode/mcp.json", '"servers"', "windsurf/mcp_config.json", "~/.gemini/settings.json",
                   "cursor.com/en/install-mcp", "cursor://anysphere.cursor-deeplink/mcp/install"):
        assert needle in doc, needle
    py = _read("pyproject.toml")
    assert 'hotato-mcp = "hotato.mcp_server:main"' in py
    from hotato import mcp_server
    assert callable(mcp_server.main)
    for b64 in set(re.findall(r"config=([A-Za-z0-9+/=]+)", doc)):
        cfg = json.loads(base64.b64decode(b64))
        assert cfg == {"command": "uvx", "args": ["--from", "hotato[mcp]", "hotato-mcp"]}


def test_context7_json():
    c = json.loads(_read("context7.json"))
    assert c["projectTitle"] == "hotato" and c["description"]
    assert "docs" in c["folders"]
    for f in ("corpus", "tests", "autopilot", "atlas/records"):
        assert f in c["excludeFolders"]
    for f in c["folders"]:
        assert os.path.isdir(os.path.join(ROOT, f))


def test_claude_code_plugin_and_skill():
    mk = json.loads(_read(".claude-plugin", "marketplace.json"))
    assert mk["name"] == "hotato" and mk["owner"]["name"]
    entry = mk["plugins"][0]
    plugin_dir = os.path.join(ROOT, entry["source"])
    pj = json.loads(open(os.path.join(plugin_dir, ".claude-plugin", "plugin.json")).read())
    assert pj["name"] == entry["name"] == "hotato"
    assert pj["version"] == entry["version"] == _version()
    mcp = json.loads(open(os.path.join(plugin_dir, ".mcp.json")).read())
    assert mcp["mcpServers"]["hotato"]["args"] == ["--from", "hotato[mcp]", "hotato-mcp"]
    skill = open(os.path.join(plugin_dir, "skills", "hotato", "SKILL.md"), encoding="utf-8").read()
    fm = re.match(r"---\nname: hotato\ndescription: (.+)\n---\n", skill)
    assert fm and "voice agent" in fm.group(1)


def test_hotato_mcp_shim_package():
    base = os.path.join(ROOT, "packages", "hotato-mcp")
    py = open(os.path.join(base, "pyproject.toml")).read()
    assert 'name = "hotato-mcp"' in py
    assert 'dependencies = ["hotato[mcp]>=' in py
    assert 'hotato-mcp = "hotato_mcp:main"' in py
    assert re.search(r'(?m)^version = "([^"]+)"', py).group(1) == _version()
    spec = importlib.util.spec_from_file_location("hotato_mcp", os.path.join(base, "src", "hotato_mcp", "__init__.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert callable(mod.main)
