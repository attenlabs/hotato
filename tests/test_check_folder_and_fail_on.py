"""``hotato check``: a folder is checked call by call, and ``--fail-on``
turns incidents into exit 1 (default behaviour stays: 0 = analysed)."""

import os
import shutil
from importlib import resources

from hotato import cli


def _bundled(sid):
    return str(resources.files("hotato").joinpath(
        "data", "audio", sid + ".example.wav"))


def _demo(sid):
    return str(resources.files("hotato").joinpath(
        "data", "demo", "failing", "audio", sid + ".example.wav"))


def _calls(tmp_path):
    d = tmp_path / "calls"
    d.mkdir()
    shutil.copy(_bundled("06-double-talk"), d / "a.wav")
    # the bad-agent demo: a missed interruption, CRITICAL (the echo call used
    # to stand in here, but its overlap is echo, so it carries no critical)
    shutil.copy(_demo("fd-01-missed-interruption"), d / "b.wav")
    (d / "broken.wav").write_text("not audio")
    return d


def test_check_folder_prints_a_verdict_per_call_and_a_summary(
        tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    d = _calls(tmp_path)
    assert cli.main(["check", str(d)]) == 0
    out = capsys.readouterr().out
    lines = [ln for ln in out.splitlines() if ln.startswith("  [")]
    assert len(lines) == 3
    assert any("a.wav" in ln for ln in lines)
    assert any("[refused]" in ln and "broken.wav" in ln for ln in lines)
    assert "hotato check: 3 calls, 2 analyzed, 1 refused" in out
    report = [ln for ln in out.splitlines() if "report:" in ln][0].split()[-1]
    assert os.path.isfile(report)


def test_check_folder_json_is_the_folder_envelope(tmp_path, monkeypatch, capsys):
    import json

    monkeypatch.chdir(tmp_path)
    d = _calls(tmp_path)
    assert cli.main(["check", str(d), "--format", "json"]) == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["kind"] == "scan-folder" and doc["counts"]["scanned"] == 3


def test_fail_on_exit_paths(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    d = _calls(tmp_path)
    a = str(d / "a.wav")      # warning only
    b = str(d / "b.wav")      # carries a critical incident
    assert cli.main(["check", b]) == 0
    assert cli.main(["check", b, "--fail-on", "critical"]) == 1
    assert cli.main(["check", a, "--fail-on", "critical"]) == 0
    assert cli.main(["check", a, "--fail-on", "warning"]) == 1
    # the folder holds an unanalysable file (broken.wav): exit 2, not 1
    assert cli.main(["check", str(d), "--fail-on", "critical"]) == 2
    capsys.readouterr()


def test_check_help_names_check_and_fail_on(capsys):
    import pytest

    with pytest.raises(SystemExit):
        cli.main(["check", "--help"])
    out = capsys.readouterr().out
    assert "usage: hotato check" in out and "--fail-on" in out
    assert "hotato autopsy" not in out


def _only_corrupt(tmp_path):
    d = tmp_path / "only-bad"
    d.mkdir()
    (d / "broken.wav").write_text("not audio")
    return d


def _clean_and_corrupt(tmp_path):
    d = tmp_path / "mixed"
    d.mkdir()
    shutil.copy(_bundled("02-backchannel-mhm"), d / "ok.wav")
    (d / "broken.wav").write_text("not audio")
    return d


def test_fail_on_exits_2_when_the_only_file_is_corrupt(
        tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    d = _only_corrupt(tmp_path)
    for level in ("critical", "warning"):
        assert cli.main(["check", str(d), "--fail-on", level]) == 2
        err = capsys.readouterr().err
        assert "broken.wav" in err and "could not analyse" in err
    # unchanged without --fail-on
    assert cli.main(["check", str(d)]) == 0
    capsys.readouterr()


def test_fail_on_exits_2_when_a_corrupt_file_sits_beside_clean_ones(
        tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    d = _clean_and_corrupt(tmp_path)
    for level in ("critical", "warning"):
        assert cli.main(["check", str(d), "--fail-on", level]) == 2
        assert "broken.wav" in capsys.readouterr().err
    assert cli.main(["check", str(d)]) == 0
    capsys.readouterr()
