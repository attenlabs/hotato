"""A ``--since`` window too long to be one is refused as any other bad value is."""
from __future__ import annotations

import time

import pytest

from hotato import capture, cli, monitor

LONG = {"400 digits": "9" * 400 + "d", "5000 digits": "9" * 5000 + "d",
        "before year 1": "999999999w", "words": "x" * 5000}


@pytest.mark.parametrize("value", LONG.values(), ids=LONG.keys())
def test_a_window_too_long_is_not_a_duration(value):
    with pytest.raises(ValueError, match="is not a duration; use e.g. 7d") as exc:
        capture.since_epoch(value)
    assert len(str(exc.value)) < 200


@pytest.mark.parametrize("value", LONG.values(), ids=LONG.keys())
@pytest.mark.parametrize("argv, says", [
    (["monitor", "promote", "--since"], "is not a duration"),
    (["monitor", "run", "--once", "--stack", "vapi", "--since"], "is not a history window"),
    (["scan", "--from", "vapi", "--since"], "is not a duration"),
])
def test_the_cli_exits_2_with_one_short_message(argv, says, value, monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("VAPI_API_KEY", "k")
    (tmp_path / "events").mkdir()
    store = [] if argv[0] == "scan" else ["--store", str(tmp_path)]
    assert cli.main([*argv, value, *store]) == 2
    err = capsys.readouterr().err
    assert says in err and len(err) < 400


def test_windows_people_use_are_read_as_before(monkeypatch):
    now = 1_800_000_000
    monkeypatch.setattr(time, "time", lambda: now)
    for text, seconds in (("30m", 1800), ("12h", 43200), ("7d", 604800), (" 2 W ", 1209600),
                          ("0000000007d", None), ("3650d", 315360000), ("999999999s", 999999999)):
        if seconds is None:          # ten digits
            with pytest.raises(ValueError):
                capture.since_epoch(text)
        else:
            assert capture.since_epoch(text) == now - seconds
    assert capture.since_epoch(None) is None
    assert monitor.history_start("skip") is None


def test_a_short_bad_value_is_repeated_whole():
    with pytest.raises(ValueError, match="--since 'last-tuesday' is not a duration"):
        capture.since_epoch("last-tuesday")
