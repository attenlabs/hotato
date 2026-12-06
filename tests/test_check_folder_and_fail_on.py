"""``hotato check``: a folder is checked call by call, and ``--fail-on``
turns incidents into exit 1 (default behaviour stays: 0 = analysed)."""

import os
import shutil
from importlib import resources

from hotato import cli


def _bundled(sid):
    return str(resources.files("hotato").joinpath(
        "data", "audio", sid + ".example.wav"))


def _calls(tmp_path):
    d = tmp_path / "calls"
    d.mkdir()
    shutil.copy(_bundled("01-hard-interruption"), d / "a.wav")
    shutil.copy(_bundled("02-backchannel-mhm"), d / "b.wav")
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
    assert cli.main(["check", str(d), "--fail-on", "critical"]) == 1
    capsys.readouterr()


def test_check_help_names_check_and_fail_on(capsys):
    import pytest

    with pytest.raises(SystemExit):
        cli.main(["check", "--help"])
    out = capsys.readouterr().out
    assert "usage: hotato check" in out and "--fail-on" in out
    assert "hotato autopsy" not in out
