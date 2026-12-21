"""Tests for the GitHub Action's app client without a running app."""

import json
import os
from unittest.mock import patch
from urllib.parse import unquote

from ci.action import app_ci


def test_hotato_keeps_the_app_token_out_of_the_child(monkeypatch):
    monkeypatch.setenv("HOTATO_APP_TOKEN", "test-token")
    monkeypatch.setenv("HOTATO_APP_PROJECT", "test-project")
    with patch.object(app_ci.subprocess, "run") as run:
        app_ci._hotato(["contract", "verify", "contracts", "--replay"])
    env = run.call_args.kwargs["env"]
    assert "HOTATO_APP_TOKEN" not in env
    assert env["HOTATO_APP_PROJECT"] == "test-project"
    assert os.environ["HOTATO_APP_TOKEN"] == "test-token"


def test_annotation_escapes_the_title_and_message_on_one_line(capsys):
    value = "first: 50%, %0A\r\nsecond"
    app_ci._annotation("warning", value, value)
    line, = capsys.readouterr().out.splitlines()
    title, message = line.removeprefix("::warning title=").split("::")
    assert title == "first%3A 50%25%2C %250A%0D%0Asecond"
    assert message == "first: 50%25, %250A%0D%0Asecond"
    assert unquote(title) == unquote(message) == value


def test_app_error_stays_on_one_line(monkeypatch, capsys):
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    value = "first: 50%, %0A\r\nsecond"
    with patch.object(app_ci, "fetch", side_effect=app_ci.AppError(value)):
        assert app_ci.main(["fetch"]) == 2
    line, = capsys.readouterr().out.splitlines()
    assert unquote(line) == f"::error title=hotato app::{value}"


def test_report_measures_both_sets_for_project_limits(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("HOTATO_APP_OUT", str(tmp_path))
    monkeypatch.delenv("HOTATO_APP_MAX_REPLY_P95_S", raising=False)
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    contracts = [{"id": "a", "set": app_ci.EXPECTED}, {"id": "b", "set": app_ci.KNOWN}]
    (tmp_path / "manifest.json").write_text(json.dumps({
        "contracts": contracts, "gates": {"max_reply_p95_s": 1}}))
    for c in contracts:
        audio = tmp_path / app_ci.DIRS[c["set"]] / (c["id"] + ".hotato") / "audio"
        audio.mkdir(parents=True)
        (audio / "call.wav").touch()

    def metrics(path):
        return {"replies": [2 if "b.hotato" in path else 0.5], "talk_over_s": 0, "seconds": 10}

    results = {"a": {"passed": True}, "b": {"passed": False}}
    with patch.object(app_ci, "_base", return_value=("https://example.org", "p", "t")), \
            patch.object(app_ci, "_verify", return_value=results), \
            patch.object(app_ci, "gate_metrics", metrics), \
            patch.object(app_ci, "_call", return_value=(201, b'{"url": "/run"}')):
        assert app_ci.main(["report"]) == 1
    log = capsys.readouterr().out
    assert "measured over 2 recording(s)" in log
    assert "0 pinned moment(s) red, 1 gate(s) breached" in log
