"""Other people talking behind the caller: a warning, and no saved test from it.

The crowd is made from the bundled calls' own voices, mixed under the caller of
the bundled demo call, who cuts in at 2.00 s."""
from __future__ import annotations

import array
import glob
import json
import math
import os
import random
import wave

import pytest

from hotato import cli, scan, signal_check

DATA = os.path.join(os.path.dirname(os.path.abspath(scan.__file__)), "data")
DEMO = os.path.join(DATA, "demo", "failing", "audio",
                    "fd-01-missed-interruption.example.wav")


def _read(path):
    with wave.open(path) as w:
        data = array.array("h", w.readframes(w.getnframes()))
        return data[0::2], data[1::2], w.getframerate()


def _level(x):
    return math.sqrt(sum(v * v for v in x) / len(x)) or 1.0


def _call(path, under_db, crowd=True, behind_agent=False, base=DEMO):
    caller, agent, rate = _read(base)
    if behind_agent:
        caller, agent = agent, caller
    rng = random.Random(5)
    bed = [0.0] * len(caller)
    if crowd:
        for name in sorted(glob.glob(os.path.join(DATA, "audio", "*.wav"))):
            left, right, other = _read(name)
            for voice in (left, right) if other == rate else ():
                level, at = _level(voice), rng.randrange(len(voice))
                for i in range(len(bed)):
                    bed[i] += voice[(i + at) % len(voice)] / level
    else:
        bed = [rng.gauss(0, 1) for _ in bed]
    gain = _level([v for v in caller if abs(v) > 200]) * 10 ** (-under_db / 20) / _level(bed)
    out = array.array("h")
    for c, b, a in zip(caller, bed, agent):
        out.extend((max(-32768, min(32767, int(c + gain * b))), a)[::-1 if behind_agent else 1])
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(out.tobytes())
    return str(path)


def _codes(path):
    return [(f["code"], f["channel"]) for f in
            scan.scan_recording(path)["signal_check"]["faults"]]


def test_a_crowd_behind_the_caller_is_named_and_not_pinned(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    call = _call(tmp_path / "crowd.wav", 12)
    assert cli.main(["check", call, "--fail-on", "critical", "--format", "json"]) == 1
    result = json.loads(capsys.readouterr().out)
    check = result["signal_check"]
    assert [f["code"] for f in check["faults"]] == ["background_sound"]
    assert check["judged"] and check["faults"][0]["noise_counted"]
    assert 9 < -check["faults"][0]["level_db"] < 17
    assert cli.main(["check", call]) == 0
    out = capsys.readouterr().out
    assert "other people talking" in out and "noise or other voices counted as talking" in out
    assert cli.main(["pin", result["id"] + "#1"]) == 2
    err = capsys.readouterr().err
    assert "noise or other voices" in err and "as loud as" not in err
    # The caller cuts in at 2.00 s, which the crowd hides: the advice must not go round.
    assert "a time that hotato check lists" in err
    assert cli.main(["pin", "--stereo", call, "--onset", "2.0", "--expect", "yield",
                     "--id", "my-call", "--out", "contracts"]) == 2
    assert "pin a call with less background sound" in capsys.readouterr().err


def test_a_crowd_behind_the_agent_is_named(tmp_path):
    base = os.path.join(DATA, "audio", "04-correction.example.wav")
    assert _codes(_call(tmp_path / "call.wav", 12, behind_agent=True, base=base)) == [
        ("background_sound", "agent")]


@pytest.mark.parametrize("under_db", [8, 10, 13])
def test_a_crowd_that_moves_the_incident_is_named(tmp_path, under_db):
    assert ("background_sound", "caller") in _codes(_call(tmp_path / "call.wav", under_db))


@pytest.mark.parametrize("under_db, crowd", [(25, True), (20, False), (15, False)])
def test_a_quiet_crowd_and_steady_noise_are_not_named(tmp_path, under_db, crowd):
    assert ("background_sound", "caller") not in _codes(
        _call(tmp_path / "call.wav", under_db, crowd))


def _hum(path, hz, size, base=DEMO):
    caller, agent, rate = _read(base)
    out = array.array("h")
    for i, (c, a) in enumerate(zip(caller, agent)):
        t = 2 * math.pi * hz * i / rate
        out.extend((max(-32768, min(32767, int(c + size * (math.sin(t) + math.sin(2 * t) / 2)))), a))
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(out.tobytes())
    return str(path)


@pytest.mark.parametrize("hz", [100, 120, 200, 300])
def test_a_hum_that_changes_nothing_is_not_named(tmp_path, monkeypatch, capsys, hz):
    # It is not counted as talking, and the right finding can be pinned.
    monkeypatch.chdir(tmp_path)
    call = _hum(tmp_path / "hum.wav", hz, 1300)
    assert cli.main(["check", call, "--format", "json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert [i["t_sec"] for i in result["incidents"]] == [pytest.approx(2.0, abs=0.05)]
    assert "background_sound" not in [f["code"] for f in result["signal_check"]["faults"]]
    assert cli.main(["pin", result["id"] + "#1"]) == 0


@pytest.mark.parametrize("hz", [100, 120, 200, 300])
def test_a_hum_that_invents_an_incident_is_named(tmp_path, monkeypatch, capsys, hz):
    monkeypatch.chdir(tmp_path)
    base = os.path.join(DATA, "audio", "01-hard-interruption.example.wav")
    assert not scan.scan_recording(base)["candidates"]
    call = _hum(tmp_path / "hum.wav", hz, 1900, base)
    assert cli.main(["check", call, "--format", "json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["incidents"]
    assert [(f["code"], f["noise_counted"]) for f in result["signal_check"]["faults"]] == [
        ("background_sound", True)]
    assert cli.main(["pin", result["id"] + "#1"]) == 2


def test_no_bundled_call_gets_the_warning():
    for path in sorted(glob.glob(os.path.join(DATA, "**", "*.wav"), recursive=True)):
        with wave.open(path) as w:
            stereo = w.getnchannels() == 2
        if stereo:
            assert "background_sound" not in [code for code, _ in _codes(path)], path


def _under(rms, voice=True, heard=True, shares=None):
    def voice_at(frames, share):
        if shares is not None:
            shares.append(share)
        return voice

    return signal_check.background_under_db(rms, 0.01, voice_at, [heard] * len(rms))


LASTING = [0.015, 0.02, 0.025] * 100 + [0.08] * 300


def test_levels_without_a_lasting_sound_give_none():
    for rms in ([], [0.0] * 600, [0.1] * 600, [0.1, 0.02] * 100,
                ([0.03, 0.003] * 25 + [0.12, 0.012] * 25) * 10):
        assert _under(rms) is None
    assert _under(LASTING) == pytest.approx(11.57, abs=0.05)
    assert _under(LASTING, voice=False) is None      # noise has no pitch
    assert _under(LASTING, heard=False) is None      # it was not counted as talking
    assert _under([0.0] * 60 + LASTING) is None      # one party who does pause


def test_each_limit_of_the_rule():
    shares = []
    assert _under(LASTING, shares=shares) and shares == [0.15]
    assert _under(LASTING[60:300] + [0.08] * 240) is None              # 4.8 s
    assert _under([0.03, 0.04, 0.05] * 100 + [0.075] * 300) is None    # under 6 dB apart
    assert _under([x / 25 for x in LASTING]) is None                   # under -60 dBFS
    assert _under([0.015, 0.02, 0.025] * 100 + [0.28] * 300) is None   # over 22 dB apart
    # A tenth of the frames more than 6 dB under the quiet blocks: the sound has gaps.
    assert _under([0.02, 0.025, 0.02, 0.025, 0.008] * 60 + [0.08] * 300) is None
    assert _under([0.0] * 40 + LASTING) is None                        # silent for 6%
    # Only the sound near the quiet level is asked about, not the speech above it.
    levels = [0.015, 0.02, 0.025] * 40 + [0.05] * 400 + [0.08] * 150
    assert signal_check.background_under_db(
        levels, 0.01, lambda frames, share: True, [x < 0.03 for x in levels])
    for heard, named in ((60, False), (90, True)):         # of 300 quiet frames
        assert named == bool(signal_check.background_under_db(
            LASTING, 0.01, lambda frames, share: True, [i < heard for i in range(600)]))


def test_the_share_with_a_pitch_reaches_the_samples(tmp_path, monkeypatch):
    shares, real = [], signal_check.is_voice

    def is_voice(windows, rate, share=signal_check.VOICED_SHARE):
        shares.append(share)
        return real(windows, rate, share)

    monkeypatch.setattr(signal_check, "is_voice", is_voice)
    scan.scan_recording(_call(tmp_path / "call.wav", 12))
    assert signal_check.BACKGROUND_VOICED_SHARE in shares


def test_a_leaking_channel_gets_the_leak_warning_only(tmp_path, monkeypatch):
    # The leak is what lies behind that voice; "other people talking" would be wrong.
    caller, agent, rate = _read(DEMO)
    out = array.array("h")
    for c, a in zip(caller, agent):
        out.extend((max(-32768, min(32767, int(c + a * 10 ** (-35 / 20)))), a))
    call = str(tmp_path / "leak.wav")
    with wave.open(call, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(out.tobytes())
    monkeypatch.setattr(signal_check, "background_under_db", lambda *a: 12.0)
    assert sorted(_codes(call)) == [("background_sound", "agent"), ("crosstalk", "caller")]
