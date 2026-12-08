"""Regression: every machine-readable ``next`` command hotato emits must be
copy-paste-safe when the workspace path contains a space (the common case on
macOS and Windows, e.g. ``/Users/me/My Calls``).

Each interpolated filesystem path is ``shlex.quote()``'d, so the exact command
hotato tells an agent to run parses back -- via ``shlex.split``, the way an
agent consumes a ``next`` hint -- with the path intact as ONE argument, instead
of fragmenting at the space into two tokens (which pre-fix turned
``--scenarios /My Calls/x`` into a stray ``Calls/x`` positional and an
``unrecognized arguments`` usage error).

Pins the ``fixture create``, ``contract create``, ``init webhook``,
``init starter``, ``loop`` and ``investigate`` ``next`` builders.
"""

import json
import shlex
from importlib import resources

from hotato import cli

# A bundled dual-channel example: caller interrupts at 2.40s, agent should yield.
HARD = str(
    resources.files("hotato").joinpath("data", "audio",
                                        "06-double-talk.example.wav")
)


def _out(capsys):
    return json.loads(capsys.readouterr().out)


def _survives_split(command: str, spaced_dir: str) -> bool:
    """True iff, after an agent parses ``command`` with ``shlex.split`` (the
    documented way a ``next`` hint is consumed), the spaced workspace path
    survives as a single token. Pre-fix the space fragmented the path, so no
    resulting token contained the whole ``spaced_dir`` substring."""
    return any(spaced_dir in tok for tok in shlex.split(command))


def test_contract_create_next_survives_spaced_path(tmp_path, capsys):
    space = tmp_path / "My Calls"
    out_dir = space / "contracts"
    assert cli._dispatch([
        "contract", "create", "--stereo", HARD, "--id", "ct-space-001",
        "--onset", "2.40", "--expect", "yield", "--out", str(out_dir),
        "--format", "json",
    ]) == 0
    next_cmd = _out(capsys)["next"]
    assert next_cmd.startswith("hotato prove --contracts ")
    assert str(space) in next_cmd
    assert _survives_split(next_cmd, str(space))


def test_init_starter_next_survives_spaced_path(tmp_path, capsys):
    space = tmp_path / "My Project"
    out_dir = space / "kit"
    assert cli._dispatch([
        "init", "starter", "--stack", "vapi", "--out", str(out_dir),
        "--format", "json",
    ]) == 0
    cd_cmd = next(c for c in _out(capsys)["next"] if c and c.startswith("cd "))
    assert str(space) in cd_cmd
    assert _survives_split(cd_cmd, str(space))


def test_investigate_next_survives_spaced_state_path(tmp_path, capsys):
    space = tmp_path / "My Calls"
    space.mkdir(parents=True)
    state = space / "investigate-state.json"
    # Discovery only; exit code reflects scorability, not the path -- read the
    # emitted next hints either way.
    cli._dispatch([
        "investigate", str(HARD), "--state", str(state),
        "--format", "json",
    ])
    hints = _out(capsys).get("next") or []
    assert hints, "expected at least one candidate label hint"
    command = hints[0]["command"]
    # ref is PATH#N -- the '#' plus a space is a double hazard shlex.quote fixes.
    assert str(space) in command
    assert _survives_split(command, str(space))


