"""Printed commands should work on the recording just checked."""
import json
import os
import re
import shlex

import pytest

from hotato import cli, investigate
from hotato._engine.audio import write_wav

from .test_run_gate_crosstalk_r01b import _tone, _write_raw_stereo, _write_stereo


@pytest.fixture
def call(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    return _write_stereo("Pat's call.wav", [(0.3, 2.5)], [(1.5, 4.2)], duration_sec=5)


def _full(flags):
    """The same channel flags with their full names, one word each."""
    words = " ".join(flags).replace("=", " ").split()
    return [("--caller-channel" if w.startswith("--c") else "--agent-channel") if w.startswith("--") else w
            for w in words]


def test_one_incident_has_one_pin_id(call, capsys):
    assert cli.main(["check", call]) == 0
    text = capsys.readouterr().out
    assert re.search(r"pin: (apx-[0-9a-f]{12})  \(incident \1#1\)", text)
    assert "#1..#1" not in text


@pytest.mark.parametrize("flags", [
    [], ["--caller-channel", "left"], ["--caller-channel", "right"], ["--agent-channel", "1"],
    ["--caller-channel=right", "--agent-channel", "0"], ["--caller-chan", "right"], ["--caller-c=right"],
])
def test_handoff_hint_replays_the_same_call(call, flags, capsys):
    assert cli.main(["check", call, *flags]) == 0
    text = capsys.readouterr().out
    cmd = shlex.split(text.split("to send this call to engineering: ")[1].splitlines()[0])
    assert cmd == ["hotato", "check", call, *_full(flags), "--handoff"]
    assert cli.main(cmd[1:]) == 0
    assert re.search(r"apx-[0-9a-f]{12}", text)[0] in capsys.readouterr().out


@pytest.fixture
def leaky_call(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    # A real overlap, then two long agent turns leaking onto the caller track.
    n = 12 * 16000
    caller = _tone(n, (0.3, 1.8), 220)
    turns = [_tone(n, span, 330) for span in [(1.1, 2.1), (3, 6), (7, 11)]]
    agent = [sum(samples) for samples in zip(*turns)]
    return _write_raw_stereo("leak.wav", [c + 0.04 * a for c, a in zip(caller, agent)], agent)


@pytest.mark.parametrize("args", [
    ["check"], ["check", "--rank"], ["check", "--trust-only"], ["scan", "--stereo"],
])
@pytest.mark.parametrize("flag", ["--caller-channel", "--caller-chan"])
def test_named_channels_still_refused_for_leakage(leaky_call, args, flag, capsys):
    assert cli.main([*args, leaky_call, flag, "left"]) == 0
    text = capsys.readouterr().out
    assert "leakage" in text and "confirm" not in text


def test_pin_keeps_the_leakage_reason(leaky_call, capsys):
    assert cli.main(["check", leaky_call, "--caller-channel", "left"]) == 0
    ref = re.search(r"pin: (apx-[0-9a-f]{12})", capsys.readouterr().out)[1]
    assert cli.main(["pin", ref + "#1"]) == 2
    error = capsys.readouterr().err
    assert "leakage" in error and "--caller-channel" not in error


@pytest.mark.parametrize("flags", [
    ["--caller-channel", "right"], ["--caller-channel", "right", "--agent-channel", "left"], ["--caller-chan", "right"],
])
@pytest.mark.parametrize("path", ["two turns.wav", "calls/two.wav", "-two.wav"])
def test_rank_see_all_repeats_the_same_check(tmp_path, monkeypatch, capsys, flags, path):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "calls").mkdir()
    _write_stereo(path, [(0.3, 2.5), (5, 6.4)],
                         [(1.5, 4.2), (5.4, 9)], duration_sec=10)

    def channels():
        config = investigate.load_state("my state.json")["config"]
        return config["caller_channel"], config["agent_channel"]

    assert cli.main(["check", "--rank", *flags, "--min-gap", "1.5", "--state", "my state.json", "--", path]) == 0
    first = capsys.readouterr().out
    assert channels() == (1, 0)
    assert "overlap_while_agent_talking" in first
    cmd = shlex.split(first.split("See all: ")[1].splitlines()[0])
    assert cli.main(cmd[1:]) == 0
    assert channels() == (1, 0)
    assert "overlap_while_agent_talking" in capsys.readouterr().out
    shown = os.path.join(".", path) if path.startswith("-") else path
    assert cmd == ["hotato", "check", shown, "--rank", "--all", *_full(flags),
                   "--min-gap", "1.5", "--state", "my state.json"]


def test_scan_file_instead_of_folder_suggests_that_file(call, capsys):
    assert cli.main(["scan", call, "--caller-channel", "right"]) == 2
    cmd = shlex.split(capsys.readouterr().err.split("hotato scan --stereo ")[1].splitlines()[0])
    assert cmd == [call, "--caller-channel", "right"]
    assert cli.main(["scan", "--stereo", *cmd]) == 0


def test_scan_mono_file_does_not_suggest_stereo(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    write_wav("mono.wav", 16000, [_tone(32000, (0.2, 1.5), 220)])
    assert cli.main(["scan", "mono.wav"]) == 2
    error = capsys.readouterr().err
    assert "hotato check mono.wav" in error and "--stereo" not in error


def test_scan_saved_one_candidate(call, capsys):
    assert cli.main(["scan", "--stereo", call, "--out", "one.json"]) == 0
    assert "wrote 1 candidate to one.json" in capsys.readouterr().err


def _see_all(text):
    return shlex.split(text.split("See all: ")[1].splitlines()[0])


def _moments(text):
    return re.findall(r"t=[\d.]+s \w+", text)


def test_rank_see_all_for_a_transcript_keeps_the_roles(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "calls").mkdir()
    # Standard role names, swapped on purpose: losing the flags would score the wrong side.
    turns = [("agent", 0, 2), ("user", 6, 8), ("agent", 9, 10), ("user", 14, 16), ("agent", 23, 24)]
    (tmp_path / "calls" / "t.json").write_text(json.dumps(
        [{"role": r, "start": s, "end": e, "text": "x"} for r, s, e in turns]))
    flags = ["--caller-role", "agent", "--agent-role", "user"]
    assert cli.main(["check", "--rank", "--transcript", "calls/t.json", *flags]) == 0
    first = capsys.readouterr().out
    cmd = _see_all(first)
    assert cmd == ["hotato", "check", "--transcript", "calls/t.json", "--rank", "--all", *flags]
    assert cli.main(cmd[1:]) == 0
    assert _moments(capsys.readouterr().out)[:1] == _moments(first)[:1] != []


def test_rank_see_all_for_the_demo_call_runs(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    flags = ["--caller-channel", "right", "--min-gap", "0.05"]
    assert cli.main(["check", "--rank", "--demo", *flags]) == 0
    cmd = _see_all(capsys.readouterr().out)
    assert cmd == ["hotato", "check", "--demo", "--rank", "--all", *flags]
    assert cli.main(cmd[1:]) == 0
