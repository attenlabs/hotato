"""Flags the docs show are honoured: ``check --demo --out PATH`` writes the
report there too, and ``scan --from STACK --allow-mono`` parses (the vendor
stacks that know their layout imply it; the generic pull path needs it)."""
from __future__ import annotations

import os

from hotato import cli, retire


def test_check_demo_out_writes_the_report_there(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOTATO_NO_BROWSER", "1")
    assert cli.main(["check", "--demo", "--out", "mine.html"]) == 0
    mine = tmp_path / "mine.html"
    assert mine.is_file() and "<html" in mine.read_text(encoding="utf-8").lower()
    # the canonical copy that `hotato pin` resolves from is still written
    assert any(p.suffix == ".html" for p in (tmp_path / "hotato-output").iterdir())


def test_check_demo_out_into_a_folder(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "reports").mkdir()
    assert cli.main(["check", "--demo", "--out", "reports"]) == 0
    assert [p.suffix for p in (tmp_path / "reports").iterdir()] == [".html"]


def test_scan_from_vendor_accepts_allow_mono():
    import argparse

    parser = argparse.ArgumentParser()
    folded = retire.fold(parser, ["scan", "--from", "elevenlabs", "--since", "7d",
                                  "--allow-mono"])
    assert folded[:2] == ["elevenlabs", "health"]
    assert "--allow-mono" not in folded and "--last" in folded


def test_scan_from_an_unknown_stack_is_refused_by_scan_itself():
    import argparse

    # not folded into the internal sweep parser: scan refuses it and names
    # the stacks it pulls from
    assert retire.fold(argparse.ArgumentParser(),
                       ["scan", "--from", "ultravox", "--allow-mono"]) is None


def test_scan_from_vendor_with_allow_mono_reaches_the_credential_check(
        tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOTATO_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("ELEVENLABS_API_KEY", raising=False)
    rc = cli.main(["scan", "--from", "elevenlabs", "--since", "7d", "--allow-mono"])
    err = capsys.readouterr().err
    assert rc == 2
    assert "unrecognized arguments" not in err
    assert "ElevenLabs API key" in err
    assert not os.path.exists(tmp_path / "hotato-output" / "elevenlabs-calls")


def test_check_demo_format_csv_writes_the_csvs_to_out_dir(tmp_path, capsys):
    out = tmp_path / "csv-out"
    assert cli.main(["check", "--demo", "--format", "csv", "--out", str(out)]) == 0
    assert sorted(p.name for p in out.iterdir()) == [
        "envelope.json", "events.csv", "frames.csv"]
    # overwrite in place, same as the WAV form
    assert cli.main(["check", "--demo", "--format", "csv", "--out", str(out)]) == 0
    assert len((out / "events.csv").read_text(encoding="utf-8").splitlines()) > 2


def test_check_format_csv_without_demo_or_wav_is_still_a_usage_error(tmp_path):
    import pytest

    try:
        rc = cli.main(["check", "--format", "csv", "--out", str(tmp_path / "d")])
    except SystemExit as e:
        rc = e.code
    assert rc == 2
