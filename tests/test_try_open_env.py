"""A report-writing command never opens a browser when $HOTATO_NO_BROWSER or
$CI is set, the same rule ``hotato ui`` follows; it prints the path instead."""
from __future__ import annotations

import webbrowser

import pytest

from hotato import cli
from hotato._browser import browser_disabled
from hotato.serve import app as serve_app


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


def test_try_open_still_opens_when_nothing_says_no(opened, tmp_path):
    report = tmp_path / "r.html"
    report.write_text("<html></html>", encoding="utf-8")
    cli._try_open(str(report))
    assert len(opened) == 1


def test_one_rule_for_every_open_path(monkeypatch):
    for var in ("HOTATO_NO_BROWSER", "CI"):
        monkeypatch.delenv("HOTATO_NO_BROWSER", raising=False)
        monkeypatch.delenv("CI", raising=False)
        assert not browser_disabled()
        monkeypatch.setenv(var, "1")
        assert browser_disabled()
        assert serve_app._maybe_open_browser("http://127.0.0.1:1/", enabled=True) is False
