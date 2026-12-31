"""The CI gate tests the agent: check -> pin -> the Action's own script.

A bad call is pinned (``hotato pin``), then ``ci/action/gate.py`` runs with the
composite Action's environment and the replay agent input. A fixed agent turns
the gate green, an unfixed agent, a very late yield and an agent that never
speaks stay red, and every failing contract is a GitHub ``::error`` annotation
on the contract file. Without a replay agent the gate re-scores the frozen
clip and says so.
"""

import os
import re
import sys

import pytest

from hotato import cli

from ._hang import run_process
from ._one import only
from .test_contract_replay import FAKE_AGENT, ROOT, _write_stereo

GATE = os.path.join(ROOT, "ci", "action", "gate.py")


@pytest.fixture(scope="module")
def repo(tmp_path_factory):
    """A consumer repo: one bad call, autopsied and pinned into contracts/."""
    ws = tmp_path_factory.mktemp("consumer")
    home = tmp_path_factory.mktemp("home")
    wav = _write_stereo(ws / "call.wav", [(2.0, 4.0)], [(0.3, 5.5)])
    old = os.getcwd()
    os.environ["HOTATO_HOME"] = str(home)
    os.chdir(ws)
    try:
        assert cli._dispatch(["check", "call.wav"]) == 0
        ref = only({ref for name in os.listdir("hotato-output")
                    for ref in re.findall(r"apx-[0-9a-f]{12}", name)})
        assert cli._dispatch(["pin", ref]) == 0
    finally:
        os.chdir(old)
    return ws, home


def _gate(repo, tmp_path, replay=None):
    ws, home = repo
    gh_out = tmp_path / "out.txt"
    gh_sum = tmp_path / "sum.md"
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("HOTATO_ACTION_", "GITHUB_"))}
    env["PYTHONPATH"] = os.path.join(ROOT, "src") + os.pathsep + env.get("PYTHONPATH", "")
    env.update(HOTATO_HOME=str(home), GITHUB_WORKSPACE=str(ws),
               GITHUB_OUTPUT=str(gh_out), GITHUB_STEP_SUMMARY=str(gh_sum),
               HOTATO_ACTION_VERSION="preinstalled",
               HOTATO_ACTION_CONTRACTS="contracts",
               HOTATO_ACTION_OUTPUT=f".hotato/{tmp_path.name}")
    if replay:
        env["HOTATO_ACTION_REPLAY_AGENT"] = f"cmd:{sys.executable} {FAKE_AGENT} {replay}"
    proc = run_process([sys.executable, GATE], env=env, cwd=str(ws),
                          capture_output=True, text=True)
    return proc, (gh_sum.read_text() if gh_sum.exists() else "")


def test_pin_saved_timing_limits(repo):
    import json
    ws, _ = repo
    bundle = only((ws / "contracts").glob("*.hotato"))
    pol = json.loads((bundle / "contract.json").read_text())["policy"]
    text = json.dumps(pol)
    assert pol["pass_conditions"].get("max_time_to_yield_sec") is not None, text


def test_fixed_agent_turns_the_gate_green(repo, tmp_path):
    proc, summ = _gate(repo, tmp_path, "--fixed")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "::error" not in proc.stdout
    assert "replayed" in summ
    assert proof_exists(repo, tmp_path)


@pytest.mark.parametrize("mode", ["--buggy", "--late", "--silent"])
def test_unfixed_late_or_silent_agent_stays_red(repo, tmp_path, mode):
    proc, _ = _gate(repo, tmp_path, mode)
    assert proc.returncode == 1, proc.stdout + proc.stderr
    errs = [ln for ln in proc.stdout.splitlines() if ln.startswith("::error")]
    assert errs and "file=contracts/" in errs[0] and "contract.json,line=1" in errs[0]


def test_frozen_gate_says_so_and_stays_red(repo, tmp_path):
    proc, summ = _gate(repo, tmp_path)
    assert proc.returncode == 1
    assert "FROZEN CLIP" in summ


def proof_exists(repo, tmp_path):
    """The Action ran ``hotato prove``: proof.json is in its output folder."""
    ws, _ = repo
    return any(f == "proof.json" for _, _, fs in os.walk(ws / ".hotato" / tmp_path.name)
               for f in fs)


def test_talk_over_only_failure_is_annotated_as_talk_over(tmp_path):
    import importlib.util
    import json
    spec = importlib.util.spec_from_file_location("gate_mod", GATE)
    gate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate)
    b = tmp_path / "contracts" / "x.hotato"
    b.mkdir(parents=True)
    (b / "contract.json").write_text(json.dumps({"policy": {"pass_conditions": {
        "yield": True, "max_talk_over_sec": 1.0, "max_time_to_yield_sec": 1.5}}}))
    row = {"id": "x", "dir": "contracts/x.hotato", "passed": False, "expect": "yield",
           "measurement": {"did_yield": True, "seconds_to_yield": 0.9,
                           "talk_over_sec": 1.2}}
    assert "talked over the caller for 1.20s" in gate._contract_failure_reason(row, str(tmp_path))
    row["measurement"]["seconds_to_yield"] = 1.8
    assert "yielded too late" in gate._contract_failure_reason(row, str(tmp_path))
