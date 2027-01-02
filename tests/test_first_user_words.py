"""What a first-time user reads: where the demo report goes, what a mistyped
command and a pin from the wrong folder say, and the help when one setting
cannot fix both failures."""

import json
import os

import pytest

from hotato import cli
from hotato._advice import quote_path


def _refused(argv):
    with pytest.raises(SystemExit) as exc:
        cli.main(argv)
    assert exc.value.code == 2


def test_demo_report_with_audio_goes_under_hotato_output(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert cli.main(["check", "--demo", "--all", "--no-open"]) == 0
    out = capsys.readouterr().out
    path = os.path.join("hotato-output", "local", "hotato-demo-report.html")
    assert os.path.isfile(path) and f"report: {path}" in out
    assert os.listdir(tmp_path) == ["hotato-output"]


def test_demo_report_without_audio_stays_out_of_local(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert cli.main(["check", "--demo", "--all", "--no-open", "--no-audio"]) == 0
    assert os.path.isfile(os.path.join("hotato-output", "hotato-demo-report.html"))
    assert not os.path.exists(os.path.join("hotato-output", "local"))


def test_demo_text_is_plain_help(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert cli.main(["check", "--demo", "--all", "--no-open"]) == 0
    out = capsys.readouterr().out
    assert "one setting cannot fix both calls" in out
    assert "minimum number of words" in out and "docs/FIX.md" in out
    for pitch in ("learned engagement", "addressee", "funnel"):
        assert pitch not in out


def test_unknown_command_shows_the_help_list_only(capsys):
    _refused(["frobnicate"])
    err = capsys.readouterr().err
    assert "unknown command 'frobnicate'" in err and "Did you mean" not in err
    for name in cli._FIRST_RUN_COMMANDS:
        assert f"\n  {name} " in err
    for hidden in ("setup", "sweep", "badge", "diagnose", "invalid choice"):
        assert hidden not in err


def test_mistyped_command_offers_the_closest_one(capsys):
    _refused(["chek", "call.wav"])
    assert "Did you mean: hotato check" in capsys.readouterr().err


def test_bare_recording_offers_check(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "my call.wav").write_bytes(b"x")
    _refused(["my call.wav"])
    assert f"hotato check {quote_path('my call.wav')}" in capsys.readouterr().err


def test_unknown_command_in_json(capsys):
    _refused(["frobnicate", "--format", "json"])
    doc = json.loads(capsys.readouterr().out)
    assert doc["error_code"] == "usage_error"
    assert "frobnicate" in doc["message"] and "sweep" not in doc["message"]


def test_pin_from_another_folder_says_where_the_finding_is(tmp_path, monkeypatch, capsys):
    first = tmp_path / "first"
    other = tmp_path / "other"
    first.mkdir()
    other.mkdir()
    monkeypatch.chdir(first)
    assert cli.main(["check", "--demo"]) == 0
    monkeypatch.chdir(other)
    capsys.readouterr()
    assert cli.main(["pin", "apx-6b6440627a76"]) == 2
    err = capsys.readouterr().err
    assert "inside the folder where you ran it" in err
    assert "hotato pin apx-6b6440627a76 --from PATH-TO-THAT-FOLDER/hotato-output" in err
    # what it says to type works
    assert cli.main(["pin", "apx-6b6440627a76", "--from",
                     str(first / "hotato-output")]) == 0
