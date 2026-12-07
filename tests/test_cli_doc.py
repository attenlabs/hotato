"""docs/CLI.md covers every command in `hotato describe`, each with an example
that parses against the real argument parser (scripts/build_cli_doc.py)."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "scripts", "build_cli_doc.py")


def _mod():
    spec = importlib.util.spec_from_file_location("build_cli_doc", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_check_passes_on_the_committed_files():
    proc = subprocess.run([sys.executable, SCRIPT, "--check"], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


def test_every_describe_command_has_a_section_and_an_example():
    mod = _mod()
    man = mod.manifest()
    examples = mod.load_examples()
    page = open(os.path.join(ROOT, "docs", "CLI.md"), encoding="utf-8").read()
    for cmd in man["subcommands"]:
        if cmd.get("surface") == "internal":
            assert f"## hotato {cmd['name']}\n" not in page
            continue
        if cmd.get("surface") == "retired":
            # retired commands run and print their replacement; the reference
            # leaves them out (docs/RETIRED.md lists them)
            assert f"## hotato {cmd['name']}\n" not in page
            continue
        assert f"## hotato {cmd['name']}\n" in page
        assert examples.get(cmd["name"]), cmd["name"]
    assert mod.problems(man, examples) == []


def test_check_fails_when_a_command_has_no_example():
    mod = _mod()
    man = mod.manifest()
    examples = mod.load_examples()
    examples.pop("scan")
    assert any("hotato scan" in p for p in mod.problems(man, examples))


def test_check_fails_on_an_example_that_does_not_parse():
    mod = _mod()
    assert mod.parse_error("hotato scan --no-such-flag") is not None
    assert mod.parse_error("hotato scan ./calls --top 5") is None
    assert mod.parse_error("hotato investigate label apx-1 --expect yield") is None


def test_check_fails_on_a_stale_page(tmp_path):
    stale = tmp_path / "CLI.md"
    stale.write_text("# stale\n", encoding="utf-8")
    proc = subprocess.run([sys.executable, SCRIPT, "--check", "--out", str(stale)],
                          capture_output=True, text=True)
    assert proc.returncode == 1
    assert "stale" in proc.stderr


def test_examples_file_is_valid_json_keyed_by_command():
    data = json.load(open(os.path.join(ROOT, "docs", "cli-examples.json"), encoding="utf-8"))
    assert all(isinstance(v, list) and v for v in data.values())
