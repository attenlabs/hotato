"""The documented quickstart replay command runs end to end: check --demo,
pin, then prove with the bundled stand-in agent (hotato.demo_agent)."""
import re
import shlex
import subprocess
import sys

from hotato import cli
from hotato.demo_agent import demo_replay_target

ROOT = __import__("pathlib").Path(__file__).resolve().parent.parent
DOCS = ["README.md", "README.pypi.md", "docs/GETTING-STARTED.md", "docs/REPLAY.md"]


def _pin_demo(tmp_path, monkeypatch, capsys):
    # the agent runs in a child process from tmp_path: an absolute source path
    monkeypatch.setenv("PYTHONPATH", str(ROOT / "src"))
    monkeypatch.chdir(tmp_path)
    assert cli.main(["check", "--demo"]) == 0
    out = capsys.readouterr().out
    apx = re.search(r"pin: (apx-[0-9a-f]{12})", out).group(1)
    assert cli.main(["pin", apx]) == 0
    return capsys.readouterr().out


def test_pin_hint_prints_a_runnable_command(tmp_path, monkeypatch, capsys):
    pin_out = _pin_demo(tmp_path, monkeypatch, capsys)
    assert "<command" not in pin_out
    line = next(ln for ln in pin_out.splitlines() if "--replay-agent" in ln and ln.strip().startswith("hotato prove"))
    argv = shlex.split(line.strip())
    assert argv[:2] == ["hotato", "prove"]
    target = argv[argv.index("--replay-agent") + 1]
    assert target == "demo"  # the short form README and guide type
    assert cli.main(argv[1:]) == 0  # the stand-in yields: green
    assert "PASS" in capsys.readouterr().out


def test_buggy_stand_in_stays_red(tmp_path, monkeypatch, capsys):
    _pin_demo(tmp_path, monkeypatch, capsys)
    rc = cli.main(["prove", "--contracts", "contracts",
                   "--replay-agent", demo_replay_target("--buggy")])
    assert rc == 1
    assert "FAIL" in capsys.readouterr().out


def test_documented_command_names_the_module():
    for rel in DOCS:
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert "python -m hotato.demo_agent --fixed" in text, rel


def test_demo_agent_outside_a_replay_refuses():
    r = subprocess.run([sys.executable, "-m", "hotato.demo_agent"],
                       capture_output=True, text=True, stdin=subprocess.DEVNULL)
    assert r.returncode == 2 and "replay target" in r.stderr
