"""The persona builder: accent, background, line, interruption style, emotion."""

import json
import wave

import pytest

from hotato import cli
from hotato.sim import persona as P


def run(argv, capsys):
    rc = cli.main(argv)
    out = capsys.readouterr()
    return rc, out.out, out.err


def test_build_persona_maps_choices():
    p = P.build_persona("p", accent="british", background="cafe", line="phone",
                        interruption="frequent", emotion="angry")
    assert p["noise"] == {"kind": "babble", "snr_db": 12.0}
    assert p["channel"]["codec"] == "mulaw" and p["emotion"] == "angry"


@pytest.mark.parametrize("kw", [{"accent": "klingon"}, {"background": "moon"}, {"line": "x"},
                                {"interruption": "x"}, {"emotion": "x"}, {"rate": 0},
                                {"background": "file"}])
def test_unknown_choice_is_refused(kw):
    with pytest.raises(ValueError):
        P.build_persona("p", **kw)


def test_interruption_style_never_overrides_the_scenario():
    doc = {"caller": {"script": [], "behavior": {"interruptions": [
        {"trigger": "t", "offset_ms": 5}]}}}
    out = P.apply_persona(doc, {"name": "p", "version": 1, "interruption": "frequent"})
    assert out["caller"]["behavior"]["interruptions"] == [{"trigger": "t", "offset_ms": 5}]
    out = P.apply_persona({"caller": {"script": []}}, {"name": "p", "version": 1,
                                                       "interruption": "frequent"})
    assert len(out["caller"]["behavior"]["interruptions"]) == 3


def test_cli_build_and_simulate_with_persona(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert run(["persona", "build", "angry", "--accent", "british", "--background", "street",
                "--line", "phone", "--emotion", "angry", "--out", "p.json"], capsys)[0] == 0
    run(["simulate", "--init", "d.json"], capsys)
    assert run(["simulate", "d.json", "--audio", "--out", "plain"], capsys)[0] == 0
    assert run(["simulate", "d.json", "--persona", "p.json", "--audio", "--out", "pers"], capsys)[0] == 0
    rec = json.loads((tmp_path / "pers" / "caller_audio.json").read_text())
    assert rec["emotion"] == "angry"
    assert rec["voice"]["settings"]["emotion_semitones"] == 3.0
    assert rec["noise"]["kind"] == "brown" and any("mulaw" in e for e in rec["effects"])
    plain = json.loads((tmp_path / "plain" / "caller_audio.json").read_text())
    assert rec["duration_sec"] < plain["duration_sec"]  # angry speaks faster
    with wave.open(str(tmp_path / "pers" / "caller.wav")) as w:
        assert w.getframerate() == 8000
    # a seeded replay with a persona stays byte-identical
    run(["simulate", "d.json", "--persona", "p.json", "--audio", "--out", "again"], capsys)
    assert (tmp_path / "pers" / "caller.wav").read_bytes() == (tmp_path / "again" / "caller.wav").read_bytes()


def test_list_and_bad_name(capsys):
    rc, out, _ = run(["persona", "list", "--format", "json"], capsys)
    assert rc == 0 and "angry" in json.loads(out)["emotions"]
    assert run(["persona", "build", "x", "--emotion", "bogus"], capsys)[0] == 2


def test_build_json_and_help_exit_codes(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    rc, out, _ = run(["persona", "build", "x", "--emotion", "calm", "--out", "p.json",
                      "--format", "json"], capsys)
    assert rc == 0
    got = json.loads(out)
    assert got["kind"] == "persona-build" and got["persona"]["emotion"] == "calm"
    with pytest.raises(SystemExit):
        cli.main(["persona", "--help"])
    assert "Exit codes:" in capsys.readouterr().out


def test_language_picks_a_kokoro_voice(tmp_path, capsys, monkeypatch):
    p = P.build_persona("p", language="es-ES")
    assert p["voice"] == {"engine": "kokoro", "id": "ef_dora"}
    with pytest.raises(ValueError):
        P.build_persona("p", language="xx-XX")
    with pytest.raises(ValueError):
        P.build_persona("p", language="es-ES", voice_id="x")
    rc, out, _ = run(["persona", "list", "--format", "json"], capsys)
    assert "ja-JP" in json.loads(out)["languages"]
    monkeypatch.chdir(tmp_path)
    assert run(["persona", "build", "fr", "--language", "fr-FR", "--out", "p.json"], capsys)[0] == 0
    assert json.loads((tmp_path / "p.json").read_text())["voice"]["id"] == "ff_siwis"


def test_language_and_dtmf_flags_work_together(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert run(["persona", "build", "both", "--language", "es-ES", "--dtmf", "12#@1.0",
                "--ivr-path", "1,2", "--out", "p.json"], capsys)[0] == 0
    got = json.loads((tmp_path / "p.json").read_text())
    assert got["voice"]["engine"] == "kokoro"
    assert got["dtmf"] == [{"digits": "12#", "at_s": 1.0}] and got["ivr"]["menu_path"] == ["1", "2"]
