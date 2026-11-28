"""The README's first code example is a pytest test. Run it exactly as printed,
from the repo root, against the sample recording the repo ships."""
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _first_python_block():
    text = open(os.path.join(ROOT, "README.md"), encoding="utf-8").read()
    first_fence = re.search(r"```(\w*)\n", text)
    assert first_fence.group(1) == "python", "the first code block in README.md must be the pytest test"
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
