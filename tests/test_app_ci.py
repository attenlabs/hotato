"""Tests for the GitHub Action's app client without a running app."""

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
