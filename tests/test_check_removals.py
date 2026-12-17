"""scripts/check_removals.py: a public command leaves only after 90 days' notice. CI runs the
script itself in the lint job, which has the release tags."""
import datetime as dt
import importlib.util
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location(
    "hotato_check_removals", os.path.join(ROOT, "scripts", "check_removals.py"))
cr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cr)

LOG = """# Changelog

## [2.9.0](https://example.com) (2027-02-01)

### Deprecated
- `hotato ab` and `hotato monitor trends`: use `hotato prove`.

### Removed
- `hotato ui` is gone.

## [2.8.0] - 2027-01-01

### Deprecated
- `hotato ab`: use something else.
"""


def test_the_changelog_gives_the_first_date_of_each_notice():
    assert cr.deprecated(LOG) == {"ab": dt.date(2027, 1, 1), "prove": dt.date(2027, 2, 1),
                                  "monitor trends": dt.date(2027, 2, 1)}


def test_a_missing_command_needs_a_notice_of_90_days():
    noticed = cr.deprecated(LOG)
    before, now = {"ab", "ui", "check"}, {"check", "new"}
    day = dt.date(2027, 1, 1) + dt.timedelta(days=89)
    young = cr.problems(before, now, noticed, day)
    assert len(young) == 2 and "89 days" in young[0] and "`hotato ui`" in young[1]
    old = cr.problems(before, now, noticed, day + dt.timedelta(days=1))
    assert len(old) == 1 and "never listed" in old[0]
    assert cr.problems(now, now, {}, day) == []


def test_the_removals_of_2_0_0_would_have_failed():
    with open(os.path.join(ROOT, "CHANGELOG.md"), encoding="utf-8") as fh:
        noticed = cr.deprecated(fh.read())
    assert cr.problems({"fleet"}, set(), noticed, dt.date(2026, 12, 8))


def test_the_last_release_is_not_this_commit_and_not_a_newer_one():
    tags = ["v2.7.0", "v2.10.0", "v2.9.1", "pre-2.0", "v2"]
    assert cr.last_release(tags, [], "2.10.0") == "v2.10.0"
    assert cr.last_release(tags, ["v2.10.0"], "2.10.0") == "v2.9.1"
    assert cr.last_release(tags, [], "2.7.0") == "v2.7.0"
    assert cr.last_release([], [], "2.7.0") == ""


def test_only_public_commands_that_are_not_removed_count():
    man = {"subcommands": [
        {"name": "judge", "surface": "public",
         "subcommands": [{"name": "judge run"}, {"name": "judge old", "removed": {}}]},
        {"name": "record", "surface": "hidden", "subcommands": [{"name": "record render"}]}]}
    assert cr.public(man) == {"judge", "judge run"}
