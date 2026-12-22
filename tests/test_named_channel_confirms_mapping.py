"""Naming the caller's channel answers the "are the channels swapped?" question."""
import math
import struct
import wave

import pytest

from hotato import cli

RATE = 8000


def _call(path):
    """The caller talks far more than the agent, which reads as a possible swap."""
    def track(runs, hz):
        out = [0] * (12 * RATE)
        for start, end in runs:
            for i in range(int(start * RATE), int(end * RATE)):
                out[i] = int(8000 * math.sin(2 * math.pi * hz * i / RATE))
        return out
    pairs = zip(track([(0.5, 9.0)], 180), track([(2.0, 2.5), (4.0, 7.0)], 240))
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(b"".join(struct.pack("<hh", *p) for p in pairs))


def _run(capsys, *args):
    try:
        code = cli.main(list(args))
    except SystemExit as exc:
        code = exc.code
    got = capsys.readouterr()
    return code or 0, got.out + got.err


@pytest.fixture
def call(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BROWSER", "/bin/true")
    _call(tmp_path / "call.wav")
    return "call.wav"


def _pin_ref(text):
    return next(w for w in text.split() if w.startswith("apx-")).split("#")[0]


def test_a_call_that_looks_swapped_is_pinned_once_the_caller_channel_is_named(call, capsys):
    _, text = _run(capsys, "check", call)
    code, refused = _run(capsys, "pin", _pin_ref(text))
    assert code == 2
    assert "--caller-channel left or right" in refused

    _, text = _run(capsys, "check", call, "--caller-channel", "left")
    code, pinned = _run(capsys, "pin", _pin_ref(text))
    assert code == 0, pinned
    assert "in call.wav" in pinned

    code, verified = _run(capsys, "contract", "verify", "contracts")
    assert code == 1
    assert "[FAIL]" in verified and "REFUSED" not in verified


def test_rank_and_a_saved_scan_carry_the_named_channel(call, capsys):
    _, ranked = _run(capsys, "check", call, "--rank")
    assert "REFUSED" in ranked
    _, ranked = _run(capsys, "check", call, "--rank", "--caller-channel", "left")
    assert "REFUSED" not in ranked

    _run(capsys, "scan", "--stereo", call, "--caller-channel", "left", "--out", "s.json")
    code, text = _run(capsys, "pin", "--promote", "s.json#1", "--expect", "yield", "--out", "c", "--id", "p")
    assert code == 0, text


def test_pin_by_time_takes_the_named_channel_as_confirmed(call, capsys):
    args = ("pin", "--stereo", call, "--onset", "1.99", "--expect", "yield", "--out", "c", "--id", "x")
    assert _run(capsys, *args)[0] == 2
    code, text = _run(capsys, *args, "--caller-channel", "left")
    assert code == 0, text
