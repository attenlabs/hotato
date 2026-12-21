"""The per-stack examples (vapi, retell, twilio, pipecat) run offline.

Each example README has a "Try it offline" block of three `hotato` commands. The
test extracts that block and runs it from an empty directory against the checkout
(`PYTHONPATH=src`), so the documented first run cannot drift from the CLI.
"""

import os
import re
import shlex
import sys
from pathlib import Path

import pytest

from tests._hang import run_process

ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = ROOT / "examples"
STACKS = {
    "vapi": "vapi",
    "retell": "retell",
    "twilio": "twilio",
    "pipecat": "pipecat-eval",
}


def _offline_commands(readme):
    text = readme.read_text(encoding="utf-8")
    m = re.search(r"## Try it offline\s+```bash\n(.*?)```", text, re.S)
    assert m, f"{readme}: no 'Try it offline' bash block"
    return [ln.strip() for ln in m.group(1).splitlines() if ln.strip()]


def _hotato(args, cwd):
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT / "src") + os.pathsep + env.get("PYTHONPATH", "")
    return run_process(
        [sys.executable, "-m", "hotato", *args],
        cwd=cwd, env=env, capture_output=True, text=True,
    )


@pytest.mark.parametrize("stack", sorted(STACKS))
def test_readme_has_three_offline_commands_and_a_live_section(stack):
    readme = EXAMPLES / STACKS[stack] / "README.md"
    cmds = _offline_commands(readme)
    assert len(cmds) == 3
    assert cmds[0] == f"hotato connect --setup {stack}"
    text = readme.read_text(encoding="utf-8")
    assert "## With your" in text
    assert "export " in text.split("## With your", 1)[1] or stack == "pipecat"


@pytest.mark.parametrize("stack", sorted(STACKS))
def test_offline_path_runs(stack, tmp_path):
    cmds = _offline_commands(EXAMPLES / STACKS[stack] / "README.md")
    results = []
    for cmd in cmds:
        parts = shlex.split(cmd)
        assert parts[0] == "hotato"
        results.append(_hotato(parts[1:], tmp_path))

    setup, autopsy, pin = results
    assert setup.returncode == 0, setup.stderr
    assert setup.stdout.strip()

    # the bundled call carries one barge-in incident and a report file
    assert autopsy.returncode in (0, 1), autopsy.stderr
    assert "Did not stop when interrupted" in autopsy.stdout
    assert any((tmp_path / "hotato-output" / "local").glob("listen-*.html"))

    assert pin.returncode == 0, pin.stderr + pin.stdout
    assert "Traceback" not in pin.stderr


def test_every_stack_in_setup_has_an_example():
    # the four stacks the task names stay covered by a folder with a README
    for folder in STACKS.values():
        assert (EXAMPLES / folder / "README.md").is_file()
