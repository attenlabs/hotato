"""A report-writing command opens a browser only for a person at an interactive
terminal, and never when $HOTATO_NO_BROWSER or $CI is set; otherwise it prints
the path. Scripts, timers and coding agents (no TTY) never get a window."""
from __future__ import annotations

import sys
import webbrowser

import pytest

from hotato import cli


@pytest.fixture
def opened(monkeypatch):
    calls = []
    monkeypatch.setattr(webbrowser, "open", lambda url, *a, **k: calls.append(url) or True)
    monkeypatch.setenv("DISPLAY", ":0")  # not headless, so only the env rule decides
    monkeypatch.delenv("HOTATO_NO_BROWSER", raising=False)
    monkeypatch.delenv("CI", raising=False)
    return calls


@pytest.mark.parametrize("var", ["HOTATO_NO_BROWSER", "CI"])
def test_try_open_prints_the_path_when_the_env_says_no_browser(
        opened, monkeypatch, tmp_path, capsys, var):
    report = tmp_path / "r.html"
    report.write_text("<html></html>", encoding="utf-8")
    monkeypatch.setenv(var, "1")
    cli._try_open(str(report))
    assert opened == []
    assert str(report) in capsys.readouterr().out


def _tty(monkeypatch, on):
    monkeypatch.setattr(sys.stdin, "isatty", lambda: on, raising=False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: on, raising=False)


def test_try_open_opens_for_a_person_at_a_terminal(opened, monkeypatch, tmp_path):
    report = tmp_path / "r.html"
    report.write_text("<html></html>", encoding="utf-8")
    _tty(monkeypatch, True)
    cli._try_open(str(report))
    assert len(opened) == 1


def test_try_open_never_opens_without_a_terminal(opened, monkeypatch, tmp_path, capsys):
    # a timer, a script or a coding agent: no TTY, so the path is printed and no window appears
    report = tmp_path / "r.html"
    report.write_text("<html></html>", encoding="utf-8")
    _tty(monkeypatch, False)
    cli._try_open(str(report))
    assert opened == []
    assert str(report) in capsys.readouterr().out


