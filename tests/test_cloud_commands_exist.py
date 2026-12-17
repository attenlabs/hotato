"""Every ``hotato ...`` command the web app shows must run on the real CLI.

The app's pages and messages named ``hotato test run``, ``hotato assert run``,
``hotato rubric run``, ``hotato autopsy`` and ``hotato fixture promote`` after
2.0 removed them. This reads the templates and the strings in
``src/hotato/cloud`` (no web extra needed) and judges each command with
``scripts/truth_check.py``, as ``test_docs_commands_exist.py`` does for the docs.
"""
from __future__ import annotations

import ast
import html
import importlib.util
import re
import shlex
from pathlib import Path

from hotato import cli, retire

ROOT = Path(__file__).resolve().parents[1]
CLOUD = ROOT / "src" / "hotato" / "cloud"
_BLOCK = re.compile(r"<(code|pre)\b[^>]*>(.*?)</\1>|<(span|div) class=\"mono[^>]*>(.*?)</\3>", re.S)
_JINJA = re.compile(r"\{\{.*?\}\}", re.S)
_TICKS = re.compile(r"`(hotato [^`]+)`")
# Text that starts with the product's name and is not a command.
PROSE = {"hotato run complete", "hotato <no-reply@localhost>"}


def _truth_check():
    spec = importlib.util.spec_from_file_location("hotato_truth_check_cloud",
                                                  ROOT / "scripts" / "truth_check.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def from_template(text):
    for m in _BLOCK.finditer(re.sub(r"\{%.*?%\}", "", text, flags=re.S)):
        body = _JINJA.sub("X", m.group(2) or m.group(4) or "")
        for line in html.unescape(re.sub(r"<[^>]+>", "", body)).splitlines():
            if line.strip().startswith("hotato "):
                yield line.strip()


def _strings(tree):
    docs = {id(n.body[0].value) for n in ast.walk(tree)
            if isinstance(n, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
            and n.body and isinstance(n.body[0], ast.Expr)}
    inner = {id(v) for n in ast.walk(tree) if isinstance(n, ast.JoinedStr) for v in n.values}
    for n in ast.walk(tree):
        if isinstance(n, ast.JoinedStr):
            yield "".join(v.value if isinstance(v, ast.Constant) else "X" for v in n.values)
        elif (isinstance(n, ast.Constant) and isinstance(n.value, str)
              and id(n) not in docs and id(n) not in inner):
            yield n.value


def from_python(text):
    """Commands in backticks, and lines that start with one."""
    for s in _strings(ast.parse(text)):
        for m in _TICKS.finditer(s):
            yield m.group(1)
        for line in s.splitlines():
            if line.startswith("hotato ") and "`" not in line:
                yield line.strip()


def _checker():
    tc = _truth_check()
    index = tc.command_index(cli.build_capability_manifest(entry_points=False))
    tops = {n.split()[0] for n in index}

    def why(cmd):
        """Why the CLI would refuse ``cmd``; None when it runs or is not a command."""
        if cmd in PROSE:
            return None
        try:
            tokens = shlex.split(cmd)[1:]
        except ValueError:
            return None               # a sentence with an apostrophe
        if retire.removed_row(tokens):
            return "removed"
        if tokens[0] not in tops:     # "hotato scores every call ...": a sentence
            return None if len(tokens) > 3 or not cmd.islower() else "no such command"
        if tokens[0].endswith(":"):
            return None
        name, rest = tc.resolve(tokens, index)
        return "no such command" if name is None else "; ".join(
            tc.parse_problems(name, rest, index)) or None
    return why


def _shown():
    for p in sorted(CLOUD.rglob("*.html")):
        for cmd in from_template(p.read_text(encoding="utf-8")):
            yield p.name, cmd
    for p in sorted(CLOUD.rglob("*.py")):
        for cmd in from_python(p.read_text(encoding="utf-8")):
            yield p.name, cmd


def test_the_app_shows_only_commands_the_cli_runs():
    why, shown = _checker(), list(_shown())
    assert len(shown) >= 25, "the scan finds the commands the pages show"
    names = {" ".join(c.split()[:3]) for _f, c in shown}
    assert {"hotato judge assert", "hotato judge run", "hotato scenario validate"} <= names
    bad = [f"{f}: `{c}`: {why(c)}" for f, c in shown if why(c)]
    assert not bad, "the app names commands the CLI refuses:\n  " + "\n  ".join(bad)


def test_the_scan_catches_what_it_is_for():
    why = _checker()
    page = ("<p>Run <code>hotato test run FILE.yaml --agent vapi:X</code></p>"
            "<pre>hotato autopsy {{ name }}\nhotato check --demo</pre>"
            "<p><code>hotato check a.wav --no-such-flag</code></p>")
    assert [bool(why(c)) for c in from_template(page)] == [True, True, False, True]
    code = ('"""hotato test run in a docstring"""\n'
            'A = ("judged by a model in `hotato test run`; the console "\n     "does not")\n'
            'B = f"hotato rubric run --pack {p} --transcript call.json"\n'
            'C = "hotato judge run --pack x"\n')
    assert [(c.split()[1], bool(why(c))) for c in from_python(code)] == [
        ("test", True), ("rubric", True), ("judge", False)]
