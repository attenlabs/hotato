"""What the front-door commands print names only commands that are live.

The 1.26.0 walk saw ``check --rank`` print "hotato investigate" and suggest
``investigate label``, ``prove --before`` print "hotato compare:", and
``contract verify`` point at ``hotato drive``: the folded commands printed the
retired command's own banner. This runs the current commands on the bundled
calls and checks every ``hotato <command>`` they print against the retire table
(``hotato.retire``), with the flags that follow it on the same line (so
``hotato run --suite``, which stays live, passes).
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shlex

import pytest

from hotato import cli, retire
from hotato import investigate as _investigate

_CMD = re.compile(r"hotato ([a-z][a-z-]*)(?: ([a-z][a-z-]*))?")

# Printed text that names a retired command on purpose, with the reason.
# Empty on purpose. ``hotato run --suite ...`` (printed in help and error text
# as the way to save a run envelope) is NOT an exception: retire.EXEMPT_WITH_FLAG
# keeps ``run --suite`` live, so ``removed_row`` is False for it. Every other
# ``hotato run`` form (--stereo, --mono, --scenarios, --dump-frames, bare
# ``--format json``) is removed and must not be printed.
_ALLOWED = {
}


def _run(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            rc = cli._dispatch(argv)
        except SystemExit as exc:  # argparse --help
            rc = exc.code
    return rc, out.getvalue() + err.getvalue()


def _retired_mentions(text):
    found = []
    for line in text.splitlines():
        stripped = line.strip()
        # the "old -> new" map that --help epilogs print for retired commands
        if stripped.startswith("hotato ") and "->" in stripped:
            continue
        if any(a in line for a in _ALLOWED):
            continue
        for m in _CMD.finditer(line):
            words = [w for w in m.groups() if w]
            rest = line[m.end():]
            try:
                argv = shlex.split(rest, posix=True)
            except ValueError:
                argv = rest.split()
            if retire.removed_row(words + argv):
                found.append(m.group(0))
    return sorted(set(found))


@pytest.fixture(scope="module")
def workdir(tmp_path_factory):
    root = tmp_path_factory.mktemp("live-commands")
    prev = os.getcwd()
    os.chdir(root)
    os.environ.setdefault("HOTATO_NO_BROWSER", "1")
    try:
        yield root
    finally:
        os.chdir(prev)


_A = _investigate.demo_recording_path()
_DIR = os.path.dirname(_A)
_B = os.path.join(_DIR, "fd-02-backchannel-yielded.example.wav")

_FLOWS = [
    ["check"],
    ["check", "--demo"],
    ["check", _A],
    ["check", _A, "--rank"],
    ["check", _A, "--trust-only"],
    ["pin", "apx-6b6440627a76"],
    ["pin", "--promote", ".hotato/investigate-state.json#1", "--expect", "yield"],
    ["contract", "verify", "contracts"],
    ["prove", "--before", _A, "--after", _B],
    ["scan", "--from", "vapi", "--demo"],
    ["connect", "--setup", "livekit"],
    ["--help"],
    ["check", "--help"],
    ["scan", "--help"],
    ["pin", "--help"],
    ["prove", "--help"],
    ["test", "--help"],
    ["connect", "--help"],
    ["ui", "--help"],
]


def test_front_door_output_names_no_retired_command(workdir):
    bad = {}
    for argv in _FLOWS:
        _rc, text = _run(argv)
        hits = _retired_mentions(text)
        if hits:
            bad[" ".join(argv)] = hits
    assert bad == {}


def test_explain_diagnose_and_fix_plan_name_live_commands(workdir):
    rc, text = _run(["check", _A, "--onset", "1.0", "--expect", "yield",
                     "--format", "json"])
    (workdir / "r.json").write_text(text[text.index("{"):], encoding="utf-8")
    json.loads((workdir / "r.json").read_text(encoding="utf-8"))
    bad = {}
    for flag in ("--explain", "--diagnose", "--fix-plan"):
        _rc, out = _run(["check", flag, "r.json"])
        hits = _retired_mentions(out)
        if hits:
            bad[flag] = hits
    assert bad == {}


def test_pin_promote_defaults_its_id_and_folder(workdir):
    rc, text = _run(["check", _A, "--rank"])
    assert rc == 0 and "hotato pin --promote" in text
    ref = os.path.join(".hotato", "investigate-state.json") + "#1"
    rc, text = _run(["pin", "--promote", ref, "--expect", "hold"])
    assert rc == 0, text
    bundles = sorted(p.name for p in (workdir / "contracts").iterdir())
    # the id the retired `investigate label` gave the same moment
    assert any(b.startswith("fd-01-missed-interruption-example-")
               and b.endswith("s-hold.hotato") for b in bundles), bundles


def test_the_matcher_catches_a_retired_banner():
    assert _retired_mentions("hotato investigate [run 1]: x.wav") == ["hotato investigate"]
    assert _retired_mentions("hotato run --suite barge-in --format json") == []
    assert _retired_mentions("  hotato check ./call.wav --rank") == []


def test_check_help_declares_format():
    rc, out = _run(["check", "--help"])
    assert rc == 0
    assert "{text,json,csv,md}" in out
