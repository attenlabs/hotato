"""The starter CI says what it checks: stored clips, not the agent, and a
visible notice (not a silent green) when nothing is pinned."""

from __future__ import annotations

import os

import yaml

from hotato import cli


def _workflow(tmp_path):
    assert cli._dispatch(["init", "starter", "--stack", "vapi", "--out", str(tmp_path)]) == 0
    path = os.path.join(tmp_path, ".github", "workflows", "hotato-contracts.yml")
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def test_step_is_named_stored_evidence(tmp_path):
    text = _workflow(tmp_path)
    assert "Re-score pinned clips (stored evidence; does not run your agent)" in text
    assert "Verify failure contracts" not in text


def test_empty_contracts_is_a_visible_notice(tmp_path):
    text = _workflow(tmp_path)
    assert "::notice::no contracts pinned: nothing was checked" in text
    assert "GITHUB_STEP_SUMMARY" in text


def test_ready_to_enable_replay_step_is_commented(tmp_path):
    text = _workflow(tmp_path)
    assert "# - name: Replay against the PR build (runs your agent)" in text
    assert "--replay-agent 'cmd:python -m your_agent'" in text
    steps = yaml.safe_load(text)["jobs"]["verify"]["steps"]
    assert not any("--replay-agent" in str(s.get("run", "")) for s in steps)


def test_guides_do_not_call_the_stored_clip_run_a_proof(tmp_path):
    _workflow(tmp_path)
    guide = (tmp_path / "HOTATO.md").read_text(encoding="utf-8")
    assert "re-scores the stored" in guide and "--replay-agent" in guide
    assert "prove it:" not in guide
