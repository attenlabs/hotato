"""The README quickstart leads with the bundled-sample check -> pin -> prove
loop; its pytest example follows. Both run exactly as printed, from the repo
root, against the sample recording the repo ships."""
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _first_python_block():
    text = open(os.path.join(ROOT, "README.md"), encoding="utf-8").read()
    return re.search(r"```python\n(.*?)```", text, re.S).group(1)


def test_readme_first_example_is_five_lines():
    code = _first_python_block().strip().splitlines()
    assert len(code) == 5, code


def test_readme_snippet_runs_and_passes(tmp_path):
    code = _first_python_block()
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


def _first_bash_block():
    text = open(os.path.join(ROOT, "README.md"), encoding="utf-8").read()
    # skip a leading ```text art block: it is a banner, not an example
    text = re.sub(r"\A```text\n.*?```\n", "", text, count=1, flags=re.S)
    first_fence = re.search(r"```(\w*)\n", text)
    assert first_fence.group(1) == "bash", "the first code block in README.md is the check/pin/prove loop"
    return re.search(r"```bash\n(.*?)```", text, re.S).group(1)


def test_readme_first_example_is_check_pin_prove_on_the_bundled_sample(tmp_path):
    cmds = [ln.split("#")[0].split() for ln in _first_bash_block().strip().splitlines()]
    cmds = [c for c in cmds if c and c[0] == "hotato"]
    assert [c[1] for c in cmds] == ["check", "pin", "prove"], cmds
    assert cmds[0][2:] == ["--demo"]
    env = dict(os.environ)
    env["PYTHONPATH"] = os.path.join(ROOT, "src")

    def run(args):
        return subprocess.run(
            [sys.executable, "-c", "import sys; from hotato.cli import main; sys.exit(main(sys.argv[1:]))"] + args,
            cwd=tmp_path, env=env, capture_output=True, text=True)

    r = run(cmds[0][1:])
    assert r.returncode == 0, r.stdout + r.stderr
    # the id printed in the README is the one the bundled sample produces
    assert cmds[1][2] in r.stdout, (cmds[1][2], r.stdout)
    r = run(cmds[1][1:])
    assert r.returncode == 0, r.stdout + r.stderr
    r = run(cmds[2][1:])
    assert r.returncode == 1, r.stdout + r.stderr


def test_readme_leads_with_the_measured_edge():
    text = open(os.path.join(ROOT, "README.md"), encoding="utf-8").read()
    assert text.index("What hotato measures that others don't") < text.index("## What it does")
    assert "median error between measured caller-onset and the human word-alignment label is **20 ms**" in text
