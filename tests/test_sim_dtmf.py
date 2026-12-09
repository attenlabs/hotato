"""DTMF/IVR in the persona builder, rendered by simulate --audio, decoded back."""

import json

import pytest

from hotato import cli
from hotato import simulate_channel as ch
from hotato.sim import dtmf_check
from hotato.sim import persona as P


def run(argv, capsys):
    rc = cli.main(argv)
    return rc, capsys.readouterr().out


def test_decoder_reads_the_tones_it_is_given():
    rate = 8000
    sig = [0.0] * 800 + ch.dtmf_tone("1A9*#07", rate) + [0.0] * 800
    keys = dtmf_check.decode(sig, rate)
    assert "".join(k for k, _ in keys) == "1A9*#07"
    assert dtmf_check.decode([0.0] * 4000, rate) == []


def test_builder_options_and_errors():
    p = P.build_persona("p", dtmf=["1234#@4.5"], ivr_path=["1", "3"], ivr_at_s=2)
    assert p["dtmf"] == [{"digits": "1234#", "at_s": 4.5}]
    assert p["ivr"] == {"menu_path": ["1", "3"], "at_s": 2.0}
    for bad in ("12", "12@x"):
        with pytest.raises(ValueError):
            P.build_persona("p", dtmf=[bad])


def test_simulated_keypresses_decode_back(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert run(["persona", "build", "k", "--dtmf", "4821#@1.0", "--out", "p.json"], capsys)[0] == 0
    run(["simulate", "--init", "d.json"], capsys)
    rc, _ = run(["simulate", "d.json", "--persona", "p.json", "--audio", "--out", "o"], capsys)
    assert rc == 0
    rc, out = run(["dtmf", "decode", "o/caller.wav", "--expect", "4821#", "--format", "json"], capsys)
    assert rc == 0 and json.loads(out)["match"] is True
    assert run(["dtmf", "decode", "o/caller.wav", "--expect", "999"], capsys)[0] == 1


@pytest.mark.parametrize("fmt", ["text", "json"])
def test_decode_a_file_that_is_not_a_wav_is_bad_input(tmp_path, capsys, fmt):
    bad = tmp_path / "not.wav"
    bad.write_text("x\n")
    rc = cli.main(["dtmf", "decode", str(bad), "--format", fmt])
    cap = capsys.readouterr()
    assert rc == 2
    if fmt == "json":
        err = json.loads(cap.out)
        assert err["ok"] is False and "not a readable WAV" in json.dumps(err)
    else:
        assert cap.err.strip().count("\n") == 0 and "not a readable WAV" in cap.err
