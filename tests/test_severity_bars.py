"""The severity bars are behaviour, not just constants.

A mutation test on 9 Dec 2026 moved the talk-over bar from 0.815 s to 0.85 s
and every scoring, corpus and boundary test still passed: no bundled fixture
has an overlap between the two values. These tests put a synthetic moment on
each side of every bar, so a moved bar fails here by name, and pin the twin
constants that the code comments say "can never disagree".
"""

import pytest

from hotato import autopsy, investigate, turn_checks
from hotato.cloud import timing


def _overlap(kind, overlap_sec, went_silent=False):
    return {
        "t_sec": 2.0,
        "kind": kind,
        "durations": {"overlap_sec": overlap_sec},
        "agent_reaction": ({"went_silent_within_search": True, "after_sec": 0.5}
                           if went_silent else
                           {"went_silent_within_search": False}),
    }


def _gap(gap_sec):
    return {"t_sec": 2.0, "kind": "long_response_gap",
            "durations": {"gap_sec": gap_sec}}


def _severity(candidate):
    (incident,) = autopsy.incidents_from_candidates([candidate])
    return incident["severity"], incident["kind_key"]


def test_talk_over_bar_is_the_calibrated_value_everywhere():
    # 0.815 is the calibrated optimum (see investigate.YIELD_TALK_OVER_CEILING_SEC).
    # Changing it is a product decision: update this test, the calibration note
    # and the changelog together.
    assert autopsy.TALK_OVER_CRITICAL_SEC == 0.815
    assert investigate.YIELD_TALK_OVER_CEILING_SEC == autopsy.TALK_OVER_CRITICAL_SEC
    assert turn_checks.DEFAULT_LIMITS["max_talk_over_sec"] == 0.815
    assert turn_checks.DEFAULT_LIMITS["max_barge_in_overlap_sec"] == 0.815
    assert timing.TALK_OVER_CRITICAL_S == 0.815


def test_dead_air_bar_is_five_seconds_everywhere():
    assert autopsy.DEAD_AIR_CRITICAL_SEC == 5.0
    assert turn_checks.DEFAULT_LIMITS["max_dead_air_sec"] == 5.0


@pytest.mark.parametrize("kind,key", [
    ("agent_start_during_caller", "talk-over"),
    ("overlap_while_agent_talking", "barge-in"),
])
@pytest.mark.parametrize("overlap,expected", [
    (0.80, "WARNING"),
    (0.815, "WARNING"),   # the bar itself is not over the bar
    (0.83, "CRITICAL"),   # the 9 Dec mutant (bar at 0.85) rated this WARNING
    (0.86, "CRITICAL"),
])
def test_overlap_either_side_of_the_bar(kind, key, overlap, expected):
    assert _severity(_overlap(kind, overlap)) == (expected, key)


def test_barge_in_the_agent_yielded_to_is_never_critical():
    assert _severity(_overlap("overlap_while_agent_talking", 2.0,
                              went_silent=True))[0] == "WARNING"


@pytest.mark.parametrize("gap,expected", [
    (4.9, ("WARNING", "latency-spike")),
    (5.0, ("CRITICAL", "dead-air")),
    (5.1, ("CRITICAL", "dead-air")),
])
def test_response_gap_either_side_of_the_dead_air_bar(gap, expected):
    assert _severity(_gap(gap)) == expected
