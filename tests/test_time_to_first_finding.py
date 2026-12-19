"""scripts/time_to_first_finding.py follows the README's quickstart to its first
finding. When the README was reshaped into numbered steps (each with its own
indented ```bash fence) the script kept reading only the first fence, ran
``pip install hotato`` alone, and reported ``seconds_to_first_finding: null``
on every main push for two days. These tests run the script's own README walk,
so a README edit that stops the path from reaching a finding fails here."""
import importlib.util
import json
import os
import shlex
import shutil
import sys

from tests._hang import run_process

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "scripts", "time_to_first_finding.py")
README = os.path.join(ROOT, "README.md")


def _script():
    spec = importlib.util.spec_from_file_location("time_to_first_finding", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_quickstart_commands_span_every_numbered_step():
    cmds = _script().readme_commands(README)
    assert cmds[0] == "uv tool install hotato", cmds
    # more than the install: the fences under the numbered steps are read too
    assert any(c.startswith("hotato ") for c in cmds), cmds


def test_readme_commands_reads_indented_fences_in_order(tmp_path):
    readme = tmp_path / "README.md"
    readme.write_text(
        "# x\n\n```bash\nnot quickstart\n```\n\n## Quickstart\n\n"
        "1. **Install.**\n\n   ```bash\n   pip install hotato\n   ```\n\n"
        "2. **Demo.**\n\n   ```bash\n   hotato check --demo   # a note\n   ```\n\n"
        "   ```text\n   output\n   ```\n\n## Next\n\n```bash\nhotato later\n```\n",
        encoding="utf-8")
    assert _script().readme_commands(str(readme)) == [
        "pip install hotato", "hotato check --demo"]


def test_readme_first_run_path_reaches_a_finding(tmp_path):
    """The script's walk over the README quickstart, with hotato run from this
    checkout instead of a fresh install, reports a finding, and does so before
    any step that needs the reader's own recording or API key."""
    mod = _script()
    cmds = mod.readme_commands(README)
    env = dict(os.environ)
    env["PYTHONPATH"] = os.path.join(ROOT, "src")
    main = "import sys; from hotato.cli import main; sys.exit(main(sys.argv[1:]))"

    def argv_of(cmd):
        argv = shlex.split(cmd)
        if argv[:2] in (["pip", "install"], ["pipx", "install"]) or argv[:3] == ["uv", "tool", "install"]:
            return [sys.executable, "-c", "pass"]  # hotato is on PYTHONPATH
        assert argv[0] == "hotato", cmd
        return [sys.executable, "-c", main] + argv[1:]

    w = mod.walk(cmds, argv_of, str(tmp_path), env)
    ran = [s["command"] for s in w["steps"]]
    assert w["first"] is not None, (
        "the README quickstart no longer reaches a first finding; ran: %r" % ran)
    assert mod.FINDING.search(w["first_line"]), w["first_line"]
    assert all(s["exit_code"] == 0 for s in w["steps"]), w["steps"]
    assert not any("your-call" in c or "scan" in c.split() for c in ran), ran


# What the wheel build reads. The script runs from a copy of these, so its
# in-tree build never races another test's build of the checkout.
_BUILD_INPUTS = ["pyproject.toml", "MANIFEST.in", "README.md", "README.pypi.md",
                 "LICENSE", "NOTICE", "THIRD-PARTY-NOTICES.md", "LICENSES", "src",
                 os.path.join("scripts", "time_to_first_finding.py")]


def test_script_end_to_end_reports_a_first_finding(tmp_path):
    """The measurement exactly as the workflow runs it: wheel, fresh venv,
    README commands. A null result exits 1 and fails here."""
    tree = tmp_path / "checkout"
    skip = shutil.ignore_patterns("__pycache__", "*.egg-info", "build")
    for rel in _BUILD_INPUTS:
        src, dst = os.path.join(ROOT, rel), tree / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if os.path.isdir(src):
            shutil.copytree(src, dst, ignore=skip)
        else:
            shutil.copy2(src, dst)
    out = tmp_path / "ttff.json"
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    r = run_process(
        [sys.executable, str(tree / "scripts" / "time_to_first_finding.py"),
         "--out", str(out)],
        cwd=str(tree), env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    d = json.loads(out.read_text(encoding="utf-8"))
    assert d["seconds_to_first_finding"] is not None, d
    assert d["steps"][0]["command"] == "uv tool install hotato", d["steps"]
    assert len(d["steps"]) >= 2, d["steps"]
