"""scheduled-failure.yml: a red scheduled run opens one issue, a green one closes it. The
script runs here against a stand-in for GitHub's command line tool."""
import glob
import os
import shutil

import pytest

from tests._hang import run_process

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORKFLOWS = os.path.join(ROOT, ".github", "workflows")
PATH = os.path.join(WORKFLOWS, "scheduled-failure.yml")

if not os.path.exists(PATH):
    pytest.skip("no workflow files present (minimal sdist?)", allow_module_level=True)
yaml = pytest.importorskip("yaml")


def _load(path):
    with open(path, encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def test_every_scheduled_workflow_is_watched():
    scheduled = set()
    for path in glob.glob(os.path.join(WORKFLOWS, "*.yml")):
        doc = _load(path)
        on = doc.get("on", doc.get(True))   # YAML 1.1 reads the key `on` as true
        if isinstance(on, dict) and "schedule" in on:
            scheduled.add(doc["name"])
    doc = _load(PATH)
    watched = set(doc.get("on", doc.get(True))["workflow_run"]["workflows"])
    assert scheduled - {"truth check"} == watched   # the truth check keeps its own issue


FAKE = r"""#!/bin/bash
echo "$*" >> "$CALLS"
case "$1 $2" in
  "issue list") echo "$OPEN_ISSUE" ;;
  "issue create") echo "https://example.test/o/r/issues/41" ;;
  "issue edit") exit "${ASSIGN_EXIT:-0}" ;;
esac
"""


@pytest.mark.skipif(os.name == "nt" or shutil.which("bash") is None, reason="a bash script")
@pytest.mark.parametrize("conclusion, open_issue, expected, never", [
    ("failure", "", ["issue create --title Scheduled run failed: tests", "issue edit 41 --add-assignee"],
     ["issue comment", "issue close"]),
    ("timed_out", "7", ["issue comment 7"], ["issue create", "issue close"]),
    ("success", "7", ["issue close 7"], ["issue create", "issue comment"]),
    ("success", "", [], ["issue create", "issue comment", "issue close"]),
    ("cancelled", "7", [], ["issue create", "issue comment", "issue close"]),
])
@pytest.mark.parametrize("assign_exit", ["0", "1"])
def test_the_script(tmp_path, conclusion, open_issue, expected, never, assign_exit):
    step = _load(PATH)["jobs"]["issue"]["steps"][0]
    tool = tmp_path / "bin" / "gh"
    tool.parent.mkdir()
    tool.write_text(FAKE, encoding="utf-8")
    tool.chmod(0o755)
    calls = tmp_path / "calls"
    calls.write_text("", encoding="utf-8")
    env = {"PATH": f"{tool.parent}{os.pathsep}{os.environ['PATH']}", "CALLS": str(calls),
           "OPEN_ISSUE": open_issue, "ASSIGN_EXIT": assign_exit, "WORKFLOW": "tests",
           "CONCLUSION": conclusion, "RUN_URL": "https://example.test/run", "SHA": "a" * 40,
           "LABEL": step["env"]["LABEL"], "ASSIGNEE": step["env"]["ASSIGNEE"]}
    # as GitHub runs a `run:` step
    done = run_process(["bash", "-e", "-c", step["run"]], env=env, capture_output=True,
                          text=True)
    assert done.returncode == 0, done.stderr
    said = calls.read_text(encoding="utf-8")
    assert all(x in said for x in expected), said
    assert not any(x in said for x in never), said
