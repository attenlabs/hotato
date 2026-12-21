"""The contract every registered command keeps, whichever package added it.

* ``hotato --help`` lists the five core commands first, then the others in
  alphabetical order, each once.
* Each command's help ends with exactly one ``Exit codes:`` line.
* A usage error with ``--format json`` prints the one structured error object
  (schema error.v1) on stdout and exits 2, never a traceback.
* Running a command with no arguments exits 0 or 2, never 1 or a crash
  (``hotato ui`` serves the console, so its server is stubbed).
"""
from __future__ import annotations

import json
import re

import pytest

from hotato import cli, commands

CORE = ("check", "scan", "pin", "prove", "init")
NAMES = sorted(c.name for c in commands.discover() if not c.third_party)


def _help(argv, capsys):
    with pytest.raises(SystemExit) as stop:
        cli.main(argv + ["--help"])
    assert stop.value.code == 0
    return capsys.readouterr().out


def test_top_level_help_lists_core_first_then_the_rest_alphabetically(capsys):
    with pytest.raises(SystemExit) as stop:
        cli.main(["--help-all"])
    assert stop.value.code == 0
    out = capsys.readouterr().out
    listed = re.findall(r"^    ([a-z][a-z-]*)\s{2,}\S", out, re.M)
    assert tuple(listed[:5]) == CORE
    rest = listed[5:]
    assert len(rest) == len(set(rest)), "a command is listed twice"
    assert rest == sorted(rest)
    for name in NAMES:
        if next(c for c in commands.discover() if c.name == name).listed:
            assert name in rest, f"{name} is registered but missing from hotato --help"


@pytest.mark.parametrize("name", NAMES)
def test_help_has_one_exit_codes_line(name, capsys):
    out = _help([name], capsys)
    assert out.count("Exit codes:") == 1, f"hotato {name} --help prints {out.count('Exit codes:')} exit-code lines"


@pytest.mark.parametrize("name", NAMES)
def test_a_usage_error_is_the_structured_json_error(name, capsys):
    try:
        rc = cli.main([name, "--no-such-flag", "--format", "json"])
    except SystemExit as stop:  # argparse exits; the JSON is already on stdout
        rc = stop.code
    out = capsys.readouterr().out
    assert rc == 2
    err = json.loads(out)
    assert err["ok"] is False and err["exit_code"] == 2
    assert err["tool"] == "hotato" and err["schema_version"] == "1"
    assert re.fullmatch(r"[a-z_]+", err["error_code"]) and err["message"]


@pytest.mark.parametrize("name", NAMES)
def test_no_arguments_never_fails_with_a_crash(name, capsys, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOTATO_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HOTATO_STORE", str(tmp_path / "hotato.db"))
    monkeypatch.setenv("HOTATO_NO_BROWSER", "1")
    served = []
    if name == "ui":
        # `hotato ui` with no arguments starts the console and serves until
        # stopped; stub the server so the contract (no crash) is what is tested.
        from hotato import localui
        monkeypatch.setattr(localui, "serve", lambda *a, **k: served.append(a) or 0)
    try:
        rc = cli.main([name])
    except SystemExit as stop:
        rc = stop.code
    capsys.readouterr()
    assert rc in (0, 2, None), f"hotato {name} with no arguments exited {rc}"


def test_import_is_registered_and_keeps_the_contract(capsys):
    # restored in 2.x: `hotato import VENDOR` runs instead of printing its 1.27 removal line
    assert "import" in NAMES
    out = _help(["import"], capsys)
    assert out.count("Exit codes:") == 1
    for vendor in ("bluejay", "roark", "coval", "vapi", "elevenlabs", "cekura"):
        assert vendor in out
