"""docs/good-first-issues.md lists concrete tasks, each tied to its issue, and CONTRIBUTING.md links it."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOC = ROOT / "docs" / "good-first-issues.md"


def _tasks():
    text = DOC.read_text(encoding="utf-8")
    parts = re.split(r"^### \d+\. ", text, flags=re.M)[1:]
    return parts


def test_tasks_each_with_issue_where_what_done():
    tasks = _tasks()
    assert tasks, "the list has no tasks; add one or retire the page"
    numbers = [int(n) for n in re.findall(r"^### (\d+)\. ", DOC.read_text(encoding="utf-8"), re.M)]
    assert numbers == list(range(1, len(tasks) + 1)), f"tasks are not numbered 1..N: {numbers}"
    issues = []
    for body in tasks:
        m = re.search(r"- \*\*Issue:\*\* \[#(\d+)\]\(https://github\.com/attenlabs/hotato/issues/(\d+)\)", body)
        assert m and m.group(1) == m.group(2), f"task without a matching issue link: {body[:60]!r}"
        issues.append(m.group(1))
        assert "- **Where:**" in body
        assert "- **What:**" in body
        assert "- **Done when:**" in body
    assert len(set(issues)) == len(issues), "two tasks point at the same issue"


def test_files_named_under_where_exist():
    text = DOC.read_text(encoding="utf-8")
    for m in re.finditer(r"- \*\*Where:\*\*(.*?)- \*\*What:\*\*", text, re.S):
        for ref in re.findall(r"`([^`]+)`", m.group(1)):
            path = ref.split(" ")[0]
            if path.startswith("tests/test_") and path.endswith(".py"):
                continue  # a new test file the task asks for may not exist yet
            if "/" not in path and "." not in path:
                continue  # an identifier, not a path
            if path.startswith("-") or "(" in ref:
                continue  # a flag, or a path with a note after it
            assert (ROOT / path).exists(), f"{path} named in good-first-issues.md does not exist"


def test_contributing_links_the_list():
    text = (ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
    assert "docs/good-first-issues.md" in text
    assert DOC.is_file()
