"""The README quickstart is the five-step first run: install, the bundled-sample
check, then Find / Pin / Prove (check -> pin -> prove on it); its pytest example follows. Both run exactly as printed, from the repo
root, against the sample recording the repo ships."""
import importlib.util
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _pytest_example():
    """The block a reader saves as test_call.py: the only one that defines a test."""
    text = open(os.path.join(ROOT, "README.md"), encoding="utf-8").read()
    (code,) = [b for b in re.findall(r"```python\n(.*?)```", text, re.S) if "def test_" in b]
    return code


def test_readme_pytest_example_is_five_lines():
    code = _pytest_example().strip().splitlines()
    assert len(code) == 5, code


def test_readme_snippet_runs_and_passes(tmp_path):
    code = _pytest_example()
    test_file = tmp_path / "test_call.py"
    test_file.write_text(code, encoding="utf-8")
    env = dict(os.environ)
    env["PYTHONPATH"] = os.path.join(ROOT, "src")
    # The plugin loads through its pytest11 entry point, as for a user.
    # cwd is the repo root: the snippet's sample path is relative to it.
    r = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", str(test_file), "-q"],
        cwd=ROOT, env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "1 passed" in r.stdout


def _bash_blocks():
    text = open(os.path.join(ROOT, "README.md"), encoding="utf-8").read()
    # the first screen above "## Quickstart" carries its own one-line demo
    # command; the five-step first run starts at the Quickstart heading
    text = text[text.index("## Quickstart"):]
    first_fence = re.search(r"```(\w*)\n", text)
    assert first_fence.group(1) == "bash", "the first code block in README.md is the quickstart"
    return re.findall(r"```bash\n(.*?)```", text, re.S)


def _hotato_cmds(block):
    cmds = [ln.split("#")[0].split() for ln in block.strip().splitlines()]
    return [c for c in cmds if c and c[0] == "hotato"]


def _run(args, cwd):
    env = dict(os.environ)
    env["PYTHONPATH"] = os.path.join(ROOT, "src")
    return subprocess.run(
        [sys.executable, "-c", "import sys; from hotato.cli import main; sys.exit(main(sys.argv[1:]))"] + args,
        cwd=cwd, env=env, capture_output=True, text=True)


def test_readme_quickstart_installs_then_runs_the_bundled_demo(tmp_path):
    blocks = _bash_blocks()
    quick = blocks[0].strip().splitlines()
    assert quick[0].split("#")[0].split() == ["uv", "tool", "install", "hotato"], quick
    cmds = _hotato_cmds(blocks[1])
    assert cmds[0][1:] == ["check", "--demo", "--platform", "vapi"], cmds
    r = _run(cmds[0][1:], tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    # the demo shows a finding AND its "change this" line, as the README pastes it
    assert "first setting to check (vapi): " in r.stdout, r.stdout


def test_readme_loop_is_check_pin_prove_on_the_bundled_sample(tmp_path):
    # the five quickstart steps: install, the demo, find (own call or pull), pin, prove
    cmds = [c for b in _bash_blocks()[:6] for c in _hotato_cmds(b)]
    heads = [c[1] for c in cmds]
    assert heads == ["check", "check", "scan", "pin", "prove", "prove"], heads
    demo, pin, replay, prove = cmds[0], cmds[3], cmds[4], cmds[5]
    # the replay that passes comes first; the frozen re-score is the second option
    assert replay[-2:] == ["--replay-agent", "demo"] and "--replay-agent" not in prove
    assert demo[2:] == ["--demo", "--platform", "vapi"]
    r = _run(demo[1:], tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    # the id printed in the README is the one the bundled sample produces
    assert pin[2] in r.stdout, (pin[2], r.stdout)
    r = _run(pin[1:], tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    r = _run(replay[1:], tmp_path)
    assert r.returncode == 0, r.stdout + r.stderr
    r = _run(prove[1:], tmp_path)
    assert r.returncode == 1, r.stdout + r.stderr


def test_readme_names_the_measured_edge():
    text = open(os.path.join(ROOT, "README.md"), encoding="utf-8").read()
    assert text.index("## Quickstart") < text.index("## Measured, not guessed")
    assert "median error between measured caller-onset and the human word-alignment label is **20 ms**" in text


def test_readme_pasted_output_matches_a_real_run(tmp_path):
    # every line in the quickstart's ```text output blocks is a line the
    # command prints on the bundled call: pasted output, never invented
    text = open(os.path.join(ROOT, "README.md"), encoding="utf-8").read()
    quick = text[text.index("## Quickstart"):text.index("\n## ", text.index("## Quickstart") + 1)]
    pasted = [ln.strip() for b in re.findall(r"```text\n(.*?)```", quick, re.S)
              for ln in b.splitlines() if ln.strip()]
    assert pasted
    cmds = [c for b in _bash_blocks()[:6] for c in _hotato_cmds(b)]
    demo, pin, replay, prove = cmds[0], cmds[3], cmds[4], cmds[5]
    out = ""
    for c in (demo, pin, replay, prove):
        out += _run(c[1:], tmp_path).stdout
    # Windows prints native paths; the README pastes the POSIX form
    real = {ln.strip().replace("\\", "/") for ln in out.splitlines()}
    missing = [ln for ln in pasted if ln not in real]
    assert not missing, missing


def test_readme_states_the_verdict_limits_next_to_the_onset_figure():
    text = open(os.path.join(ROOT, "README.md"), encoding="utf-8").read()
    section = text[text.index("## Measured, not guessed"):]
    section = section[:section.index("\n## ", 3)]
    assert "real clips" in section and "measures as a yield" in section  # the figure: test_pause_rule.py
    assert "15 dB signal-to-noise and below" in section


def test_readme_workflow_labels_the_stand_in_agent():
    text = open(os.path.join(ROOT, "README.md"), encoding="utf-8").read()
    line = next(x for x in text.splitlines() if x.strip().startswith("replay-agent:"))
    assert "NOT your agent" in line and "hotato.demo_agent --fixed" in line
    assert "**Your agent goes here:**" in text


def test_the_action_takes_the_agent_of_the_copied_workflows(tmp_path, monkeypatch):
    # `replay-agent: demo` stood in both workflows while the Action refused it
    spec = importlib.util.spec_from_file_location(
        "gate_readme", os.path.join(ROOT, "ci", "action", "gate.py"))
    gate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate)
    (tmp_path / "contracts").mkdir()
    monkeypatch.setenv("GITHUB_WORKSPACE", str(tmp_path))
    monkeypatch.setenv("HOTATO_ACTION_CONTRACTS", "contracts")
    for name in ("README.md", os.path.join("docs", "GETTING-STARTED.md")):
        text = open(os.path.join(ROOT, name), encoding="utf-8").read()
        values = re.findall(r'^ +replay-agent: (?:"([^"]+)"|(\S+))', text, re.M)
        assert values, name
        for quoted, plain in values:
            monkeypatch.setenv("HOTATO_ACTION_REPLAY_AGENT", quoted or plain)
            assert gate.validate_inputs()["replay_agent"] == (quoted or plain)
