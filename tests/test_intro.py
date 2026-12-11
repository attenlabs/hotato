"""The first-run screen (src/hotato/intro.py): when it is coloured, and which
header it prints at a given terminal width."""

from __future__ import annotations

import io
import os

import pytest

from hotato import intro

ESC = "\033"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class _Stream(io.StringIO):
    def __init__(self, tty: bool):
        super().__init__()
        self._tty = tty

    def isatty(self) -> bool:
        return self._tty


class _NoIsatty:
    """A writable stream with no isatty at all."""

    def __init__(self):
        self.text = ""

    def write(self, s):
        self.text += s


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("FORCE_COLOR", raising=False)


def test_a_terminal_gets_colour_by_default():
    assert intro._use_color(_Stream(tty=True)) is True


def test_a_pipe_gets_no_colour_by_default():
    assert intro._use_color(_Stream(tty=False)) is False


def test_a_stream_without_isatty_gets_no_colour():
    assert intro._use_color(_NoIsatty()) is False
    assert intro._use_color(object()) is False


def test_no_color_turns_colour_off_on_a_terminal(monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    assert intro._use_color(_Stream(tty=True)) is False


def test_force_color_turns_colour_on_off_a_terminal(monkeypatch):
    monkeypatch.setenv("FORCE_COLOR", "1")
    assert intro._use_color(_Stream(tty=False)) is True
    assert intro._use_color(_NoIsatty()) is True


def test_no_color_wins_when_both_are_set(monkeypatch):
    monkeypatch.setenv("NO_COLOR", "1")
    monkeypatch.setenv("FORCE_COLOR", "1")
    assert intro._use_color(_Stream(tty=True)) is False


def test_an_empty_value_counts_as_unset(monkeypatch):
    monkeypatch.setenv("NO_COLOR", "")
    assert intro._use_color(_Stream(tty=True)) is True
    monkeypatch.setenv("FORCE_COLOR", "")
    assert intro._use_color(_Stream(tty=False)) is False


def test_plain_render_has_no_escape_sequence():
    for width in (40, 120):
        assert ESC not in intro.render(color=False, width=width)


def test_colour_render_has_escape_sequences():
    out = intro.render(color=True, width=120)
    assert ESC in out
    assert out.count(intro._RESET) > 0


def test_wide_terminal_gets_the_full_logo():
    out = intro.render(width=120)
    for line in intro._LOGO:
        assert line in out
    assert "(a hot potato)" not in out


def test_narrow_terminal_gets_the_compact_header():
    out = intro.render(width=40)
    assert "hotato  (a hot potato)" in out
    for line in intro._LOGO:
        assert line not in out


def test_the_logo_switch_is_at_its_own_width():
    assert all(len(line) <= intro._LOGO_WIDTH for line in intro._LOGO)
    assert intro._LOGO[0] in intro.render(width=intro._LOGO_WIDTH)
    assert intro._LOGO[0] not in intro.render(width=intro._LOGO_WIDTH - 1)


def test_print_intro_follows_the_stream(monkeypatch):
    tty = _Stream(tty=True)
    intro.print_intro(tty)
    assert ESC in tty.getvalue()

    pipe = _Stream(tty=False)
    intro.print_intro(pipe)
    assert ESC not in pipe.getvalue()
    assert "hotato check --demo" in pipe.getvalue()


def test_cli_reference_states_the_same_rules():
    with open(os.path.join(ROOT, "docs", "CLI.md"), encoding="utf-8") as fh:
        doc = fh.read()
    assert "When both are set, `NO_COLOR` wins." in doc
    assert f"narrower than {intro._LOGO_WIDTH} columns" in doc
