"""check and pin agree on the demo moment, or say why their numbers differ.

The 1.26.0 user-flow walk saw ``check --demo`` print a 2.48 s overlap and the
very next ``pin`` print talk_over=2.50 s for the same moment. They are two
measurements: check counts the overlap inside the caller's burst; the contract
counts talk-over from the caller's onset to the agent's yield or the search
window end (the number prove re-checks). pin now carries check's number and
prints the difference with its reason. The demo HTML report names the fault
kinds the same way, so a missed barge-in never reads as "0 talk-overs".
"""
from __future__ import annotations

import json
import os
import re

import pytest

from hotato import cli, pincmd

_DEMO_ID = "apx-6b6440627a76"


@pytest.fixture(scope="module")
def demo(tmp_path_factory):
    root = tmp_path_factory.mktemp("demo")
    prev = os.getcwd()
    os.chdir(root)
    try:
        assert cli.main(["check", "--demo"]) == 0
        result = pincmd.run_pin(_DEMO_ID, from_dir="hotato-output",
                                out_dir="contracts")
    finally:
        os.chdir(prev)
    return root, result


def _check_overlap(root) -> float:
    env = json.loads((root / "hotato-output" / ("autopsy-%s.json" % _DEMO_ID))
                     .read_text(encoding="utf-8"))
    return float(env["incidents"][0]["measurements"]["overlap_sec"])


def test_pin_carries_checks_number(demo):
    root, result = demo
    assert result["pin"]["check_overlap_sec"] == _check_overlap(root)


def test_pin_text_explains_a_differing_number(demo):
    root, result = demo
    check = _check_overlap(root)
    talk = result["contract"]["measurement"]["talk_over_sec"]
    text = pincmd.render_text(result)
    lines = text.splitlines()
    measured = next(i for i, ln in enumerate(lines) if ln.startswith("  measured:"))
    if abs(check - talk) < 0.1:
        assert "note:" not in text
    else:
        note = lines[measured + 1]
        assert note.startswith("  note:")
        assert "overlap=%.2fs" % check in note
        assert "talk_over=%.2fs" % talk in note
        assert "prove re-checks" in note


def test_pin_text_is_silent_when_the_numbers_agree(demo):
    _root, result = demo
    same = json.loads(json.dumps(result))
    same["pin"]["check_overlap_sec"] = same["contract"]["measurement"]["talk_over_sec"]
    assert "vs check:" not in pincmd.render_text(same)


def test_demo_report_names_the_fault_it_counts(demo):
    root, _result = demo
    html = (root / "hotato-output" / "local" / ("listen-%s.html" % _DEMO_ID)).read_text(
        encoding="utf-8")
    text = re.sub(r"<[^>]+>", " ", html)
    # the moment is a missed barge-in with check's own number ...
    assert "Missed barge-in" in text
    assert "2.48" in text
    # ... and the talk-over tile says what it counts instead of reading as a
    # contradiction ("talked over the caller: 0 times")
    assert "Agent talked over the caller" not in text
    assert "Agent cut in on the caller" in text
    assert "agent started first" not in text
    assert "the agent started while the caller was still talking" in text
