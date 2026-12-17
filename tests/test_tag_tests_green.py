"""scripts/tag_tests_green.py: a release goes out only from its tag, with green tests."""
import importlib.util
import os

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORKFLOWS = os.path.join(ROOT, ".github", "workflows")
_spec = importlib.util.spec_from_file_location(
    "tag_tests_green", os.path.join(ROOT, "scripts", "tag_tests_green.py"))
gate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gate)

SHA, TAG = "a" * 40, "v2.7.1"


def run(status="completed", conclusion="success", **kw):
    return {"head_sha": SHA, "head_branch": TAG, "event": "push", "status": status,
            "conclusion": conclusion, "created_at": "2026-12-17T10:00:00Z",
            "html_url": "https://example.test/1", **kw}


def ask(*answers, wait=0.0):
    """check() with one answer a poll and a clock that only the sleep moves."""
    left, clock = list(answers), [0.0]

    def get():
        got = left.pop(0) if len(left) > 1 else left[0]
        if isinstance(got, Exception):
            raise got
        return got

    def sleep(s):
        clock[0] += s
    return gate.check(get, SHA, TAG, wait, sleep=sleep, now=lambda: clock[0])


def test_only_a_tag_of_the_asked_version_counts():
    assert gate.release_tag("refs/tags/v2.7.1", "2.7.1") == "v2.7.1"
    for ref in ("refs/heads/main", "refs/heads/v2.7.1", "refs/tags/nightly", ""):
        with pytest.raises(SystemExit):
            gate.release_tag(ref, "2.7.1")
    with pytest.raises(SystemExit):
        gate.release_tag("refs/tags/v2.7.0", "2.7.1")


def test_asked_once_only_a_finished_green_run_passes():
    assert ask([run()]) == 0
    for runs in ([], [run(conclusion="failure")], [run(conclusion="cancelled")],
                 [run(status="in_progress", conclusion=None)]):
        assert ask(runs) == 1


def test_runs_of_another_commit_branch_or_event_do_not_count():
    for other in ({"head_sha": "b" * 40}, {"head_branch": "main"}, {"event": "pull_request"}):
        assert ask([run(**other)]) == 1


def test_the_newest_run_decides():
    older = run(created_at="2026-12-17T09:00:00Z")
    assert ask([older, run(conclusion="failure")]) == 1
    assert ask([run(conclusion="failure", created_at="2026-12-17T09:00:00Z"), run()]) == 0


def test_waiting_ends_with_the_run_or_with_the_time():
    busy = [run(status="in_progress", conclusion=None)]
    assert ask([], busy, RuntimeError("502"), [run()], wait=3600) == 0
    assert ask(busy, [run(conclusion="failure")], wait=3600) == 1
    assert ask(busy, wait=3600) == 1


@pytest.mark.parametrize("name, needs", [
    ("publish-pypi-oidc.yml", 'scripts/tag_tests_green.py --version "$REQUESTED_VERSION"'),
    ("release.yml", "scripts/tag_tests_green.py --wait "),
])
def test_both_release_workflows_ask(name, needs):
    path = os.path.join(WORKFLOWS, name)
    if not os.path.exists(path):
        pytest.skip("no workflow files present (minimal sdist?)")
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    assert needs in text and "actions: read" in text
