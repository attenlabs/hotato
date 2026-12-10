"""ci/github_action.yml is the workflow docs/CI.md "Drop it in" tells users to
copy into their own repository, so it must work outside hotato's checkout.

The 9 Dec 2026 review found "Drop it in" pointing at hotato's own
.github/workflows/hotato.yml, which runs `pip install .` (installs the user's
package, not hotato) and scripts/pr_comment.py (only in hotato's repository).
These tests pin the replacement: it installs the released hotato from PyPI,
reaches for nothing in hotato's tree, every `hotato` command in it is live and
runs on a real recording, and the copy in docs/CI.md is the file, byte for byte.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import re
import shlex
import shutil

import pytest

from hotato import cli, retire

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORKFLOW = os.path.join(ROOT, "ci", "github_action.yml")
CI_MD = os.path.join(ROOT, "docs", "CI.md")
DEMO = os.path.join(ROOT, "src", "hotato", "data", "demo", "failing", "audio")


def _read(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def _version():
    m = re.search(r'(?m)^version\s*=\s*"([^"]+)"', _read(os.path.join(ROOT, "pyproject.toml")))
    assert m
    return m.group(1)


def _run_lines():
    lines = []
    for line in _read(WORKFLOW).splitlines():
        m = re.match(r"\s*run:\s*(.*)$", line)
        if m:
            # a block scalar would hide commands from this check
            assert m.group(1) not in ("|", ">", "|-", ">-"), line
            lines.append(m.group(1))
    assert lines
    return lines


def _hotato_commands():
    """(argv after `hotato`, stdout file or None) for every hotato run line."""
    out = []
    for line in _run_lines():
        if not line.startswith("hotato "):
            continue
        cmd, _, target = line.partition(" > ")
        out.append((shlex.split(cmd)[1:], target.strip() or None))
    assert out
    return out


def _truth_check():
    spec = importlib.util.spec_from_file_location(
        "hotato_truth_check", os.path.join(ROOT, "scripts", "truth_check.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_installs_the_released_hotato_and_nothing_from_hotatos_tree():
    text = _read(WORKFLOW)
    runs = _run_lines()
    assert f'python -m pip install "hotato=={_version()}"' in runs
    for line in runs:
        assert not re.search(r"pip install (-e )?\.(\s|$|\[)", line), line
        assert "scripts/" not in line, line
    # every action is pinned by full commit SHA
    for ref in re.findall(r"uses:\s*(\S+)", text):
        assert re.fullmatch(r"[\w.-]+/[\w.-]+@[0-9a-f]{40}", ref), ref


def test_every_hotato_command_is_live_and_parses():
    tc = _truth_check()
    index = tc.command_index(cli.build_capability_manifest(entry_points=False))
    for argv, _ in _hotato_commands():
        assert retire.removed_row(argv) is None, argv
        name, rest = tc.resolve(argv, index)
        assert name is not None, argv
        assert tc.parse_problems(name, rest, index) == [], argv


def test_docs_ci_md_shows_the_file_itself():
    doc = _read(CI_MD)
    section = doc[doc.index("## Drop it in\n"):]
    section = section[:section.index("\n## ", 1)]
    assert "(../ci/github_action.yml)" in section
    m = re.search(r"```yaml\n(.*?)```", section, re.S)
    assert m, "no yaml block under Drop it in"
    wf = _read(WORKFLOW)
    assert m.group(1) == wf[wf.index("name: hotato\n"):]
    # the self-test workflow is named only as not-a-template
    assert ".github/workflows/hotato.yml` is not a template" in section


def test_workflow_parses_as_yaml():
    yaml = pytest.importorskip("yaml")
    doc = yaml.safe_load(_read(WORKFLOW))
    on = doc.get("on", doc.get(True))
    assert set(on) == {"push", "pull_request"}
    assert doc["permissions"] == {"contents": "read"}
    steps = doc["jobs"]["turn-taking"]["steps"]
    upload = [s for s in steps if "upload-artifact" in s.get("uses", "")]
    assert upload and upload[0]["if"] == "always()"


def _dispatch(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = cli._dispatch(argv)
        except SystemExit as exc:
            rc = exc.code
    return rc, out.getvalue(), err.getvalue()


def test_the_commands_run_on_a_recorded_call(tmp_path, monkeypatch):
    """Run the workflow's hotato steps in a stand-in consumer repository: the
    bundled bad call (the agent talks over a caller who starts at 2.0 s) fails
    the check with exit 1, and once it is pinned prove re-scores it and writes
    the JUnit report and proof the upload step names."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOTATO_NO_BROWSER", "1")
    (tmp_path / "calls").mkdir()
    shutil.copy(os.path.join(DEMO, "fd-01-missed-interruption.example.wav"),
                tmp_path / "calls" / "barge-in.wav")
    cmds = dict((argv[0], (argv, target)) for argv, target in _hotato_commands())
    assert set(cmds) == {"check", "prove"}

    argv, target = cmds["check"]
    rc, out, _ = _dispatch(argv)
    assert rc == 1
    assert json.loads(out)["exit_code"] == 1
    assert target == "hotato-check.json"

    rc, _, err = _dispatch(["contract", "create", "--stereo", "calls/barge-in.wav",
                            "--onset", "2.0", "--expect", "yield",
                            "--id", "barge-in-001", "--out", "contracts"])
    assert rc == 0, err
    argv, _ = cmds["prove"]
    rc, _, _ = _dispatch(argv)
    assert rc == 1
    uploaded = re.search(r"path: \|\n((?:\s+\S+\n)+)", _read(WORKFLOW)).group(1).split()
    for path in uploaded:
        if path == "hotato-check.json":
            continue
        assert (tmp_path / path).exists(), path
