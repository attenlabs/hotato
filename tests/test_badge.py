"""`hotato badge`: shields.io endpoint JSON from a result hotato already wrote."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from hotato import badge, cli

_FIX = Path(__file__).parent / "fixtures" / "pr-report" / "contract-verify.base.json"

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")


def _repo(tmp_path: Path, remote: str = "git@github.com:acme/voice-agent.git") -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    if remote:
        subprocess.run(["git", "remote", "add", "origin", remote], cwd=repo, check=True)
    return repo


def _verify_doc(passing: bool) -> dict:
    doc = json.loads(_FIX.read_text())
    doc["evidence_mode"] = "replay"
    if passing:
        for r in doc["results"]:
            r["passed"] = True
        doc["exit_code"] = 0
    return doc


def test_contract_verify_counts_and_color():
    assert badge.badge_json(_verify_doc(False)) == {
        "schemaVersion": 1, "label": "voice tested",
        "message": "hotato 2/3 pass", "color": "red",
    }
    assert badge.badge_json(_verify_doc(True))["color"] == "green"
    assert badge.badge_json(_verify_doc(True))["message"] == "hotato 3/3 pass"


def test_failing_embedded_assertion_or_tamper_is_not_a_pass():
    doc = _verify_doc(True)
    doc["results"][0]["assertions"] = {"exit_code": 1}
    doc["results"][1]["authenticity"] = "tampered"
    doc["exit_code"] = 1
    out = badge.badge_json(doc)
    assert out["message"] == "hotato 1/3 pass" and out["color"] == "red"


def test_suite_and_test_run_kinds():
    suite = {"kind": "hotato.suite-run", "exit_code": 0,
             "counts": {"tests": 12, "passed_tests": 12}}
    assert badge.badge_json(suite)["message"] == "hotato 12/12 pass"
    assert badge.badge_json(suite)["color"] == "green"
    run = {"kind": "hotato.test-run", "exit_code": 1, "assertions": {"results": [
        {"status": "PASS"}, {"status": "FAIL"}, {"status": "PASS"}]}}
    assert badge.badge_json(run) == {"schemaVersion": 1, "label": "voice tested",
                                     "message": "hotato 2/3 pass", "color": "red"}


def test_empty_result_is_red():
    suite = {"kind": "hotato.suite-run", "exit_code": 0, "counts": {"tests": 0}}
    assert badge.badge_json(suite)["color"] == "red"


def test_unknown_kind_refused():
    with pytest.raises(ValueError):
        badge.badge_json({"kind": "nope", "exit_code": 0})


def test_unknown_kind_names_commands_that_exist(tmp_path, capsys):
    src = tmp_path / "other.json"
    src.write_text(json.dumps({"kind": "nope", "exit_code": 0}))
    assert cli._dispatch(["badge", str(src)]) == 2
    err = " ".join(capsys.readouterr().err.split())
    assert "not a hotato result this command reads (kind='nope')" in err
    commands = [c.split() for c in re.findall(r"`hotato ([^`]+)`", err)]
    assert ["suite", "run"] in commands
    for words in commands:
        flags = [w for w in words if w.startswith("--")]
        name = words[:words.index(flags[0])] if flags else words
        with pytest.raises(SystemExit) as e:
            cli._dispatch([*name, "--help"])
        assert e.value.code == 0, name
        shown = capsys.readouterr().out
        assert [f for f in flags if f not in shown] == [], name


def test_suite_run_without_exit_code_refused(tmp_path, capsys):
    src = tmp_path / "suite.json"
    src.write_text(json.dumps({"kind": "hotato.suite-run", "counts": {"tests": 1, "passed_tests": 1}}))
    assert cli._dispatch(["badge", str(src)]) == 2
    assert "the result carries no integer exit_code" in capsys.readouterr().err


@pytest.mark.parametrize("remote", [
    "git@github.com:acme/voice-agent.git",
    "https://github.com/acme/voice-agent.git",
    "https://github.com/acme/voice-agent",
    "ssh://git@github.com/acme/voice-agent.git",
])
@needs_git
def test_raw_url_from_github_remote(tmp_path, remote):
    repo = _repo(tmp_path, remote)
    url = badge.github_raw_url(str(repo / ".github" / "badges" / "hotato.json"))
    assert url == ("https://raw.githubusercontent.com/acme/voice-agent/main/"
                   ".github/badges/hotato.json")


@needs_git
def test_non_github_remote_needs_url(tmp_path, monkeypatch, capsys):
    repo = _repo(tmp_path, "https://gitlab.com/acme/voice-agent.git")
    monkeypatch.chdir(repo)
    src = repo / "cv.json"
    src.write_text(_FIX.read_text())
    assert cli._dispatch(["badge", str(src)]) == 2
    assert "--url" in capsys.readouterr().err
    assert not (repo / ".github").exists()


@needs_git
def test_cli_writes_deterministic_json_and_prints_snippet(tmp_path, monkeypatch, capsys):
    repo = _repo(tmp_path)
    monkeypatch.chdir(repo)
    src = repo / "cv.json"
    src.write_text(_FIX.read_text())
    assert cli._dispatch(["badge", str(src)]) == 0
    out = capsys.readouterr().out.strip()
    written = (repo / ".github" / "badges" / "hotato.json").read_bytes()
    assert json.loads(written) == {"color": "red", "label": "stored clip",
                                   "message": "hotato 2/3 re-scored", "schemaVersion": 1}
    assert out == (
        "[![hotato contracts](https://img.shields.io/endpoint?url="
        "https%3A%2F%2Fraw.githubusercontent.com%2Facme%2Fvoice-agent%2Fmain%2F"
        ".github%2Fbadges%2Fhotato.json)](https://hotato.dev/?utm_source=badge)")
    assert cli._dispatch(["badge", str(src)]) == 0
    assert (repo / ".github" / "badges" / "hotato.json").read_bytes() == written


def test_explicit_url_works_outside_git(tmp_path, capsys):
    src = tmp_path / "cv.json"
    src.write_text(_FIX.read_text())
    out = tmp_path / "b" / "hotato.json"
    rc = cli._dispatch(["badge", str(src), "--out", str(out),
                   "--url", "https://example.com/raw/hotato.json"])
    assert rc == 0 and out.exists()
    assert "url=https%3A%2F%2Fexample.com%2Fraw%2Fhotato.json" in capsys.readouterr().out


def test_bad_json_is_usage_error(tmp_path):
    src = tmp_path / "x.json"
    src.write_text("{not json")
    assert cli._dispatch(["badge", str(src), "--url", "https://e.com/x.json",
                     "--out", str(tmp_path / "o.json")]) == 2


_ROOT = Path(__file__).resolve().parents[1]
_WRITER = _ROOT / "ci" / "action" / "badge_write.py"


def _run_writer(ws: Path, tmp_path: Path, out_rel: str):
    import os
    import sys

    gh_out = tmp_path / "gh-output.txt"
    summary = tmp_path / "summary.md"
    env = dict(os.environ, GITHUB_WORKSPACE=str(ws), GITHUB_REPOSITORY="acme/voice-agent",
               GITHUB_OUTPUT=str(gh_out), GITHUB_STEP_SUMMARY=str(summary),
               HOTATO_BADGE_OUT=out_rel, HOTATO_BADGE_RESULT="res/contract-verify.json",
               HOTATO_BADGE_BRANCH="main", HOTATO_ACTION_PATH=str(_ROOT))
    proc = subprocess.run([sys.executable, str(_WRITER)], env=env,
                          capture_output=True, text=True, check=False)
    return proc, gh_out, summary


def test_action_badge_step_writes_json_and_summary(tmp_path):
    ws = tmp_path / "ws"
    (ws / "res").mkdir(parents=True)
    (ws / "res" / "contract-verify.json").write_text(_FIX.read_text())
    proc, gh_out, summary = _run_writer(ws, tmp_path, ".github/badges/hotato.json")
    assert proc.returncode == 0, proc.stderr
    doc = json.loads((ws / ".github" / "badges" / "hotato.json").read_text())
    assert doc["message"] == "hotato 2/3 re-scored"
    assert gh_out.read_text() == "badge=.github/badges/hotato.json\n"
    assert ("raw.githubusercontent.com%2Facme%2Fvoice-agent%2Fmain%2F.github%2F"
            "badges%2Fhotato.json") in summary.read_text()


def test_action_badge_step_is_fail_open(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    proc, gh_out, _ = _run_writer(ws, tmp_path, "../escape.json")
    assert proc.returncode == 0
    assert "badge not written" in proc.stdout
    assert not gh_out.exists()
