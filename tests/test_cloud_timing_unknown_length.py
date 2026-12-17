"""A fault sent without its length is unmeasured, never 0.00 seconds."""
from __future__ import annotations

import pytest

for _mod in ("fastapi", "sqlalchemy", "jinja2"):
    pytest.importorskip(_mod)

from hotato.cloud import timing  # noqa: E402


def block(*details, kind="talk-over"):
    return timing.build(
        incidents=[{"type": kind, "severity": "warning", "at_s": 5.0 + i, "detail": d}
                   for i, d in enumerate(details)],
        duration_s=60.0, replies=None)


def row(b, fault):
    return next(r for r in timing.fact_rows(b) if r["fault"] == fault)


def test_a_talk_over_without_a_length_has_no_seconds():
    b = block("the agent talked over the caller")
    assert b["talk_over_count"] == 1
    assert b["talk_over_s"] is b["talk_over_max_s"] is b["talk_over_rate"] is b["overlap_s"] is None
    assert row(b, timing.TALK_OVER)["value"] == "1, length not measured"


def test_one_unknown_length_leaves_the_total_unknown():
    assert block("overlap=0.50s", "no length here")["talk_over_s"] is None


def test_known_lengths_and_no_fault_read_as_before():
    b = block("overlap=0.50s", "overlap=0.25s")
    assert (b["talk_over_s"], b["talk_over_max_s"], b["talk_over_rate"]) == (0.75, 0.5, 0.75)
    none = block()
    assert (none["talk_over_count"], none["talk_over_s"], none["overlap_s"]) == (0, 0.0, 0.0)


def test_the_period_figure_leaves_the_unmeasured_call_out():
    known, unknown = block("overlap=0.60s"), block("no length")
    assert timing.summarize([known, unknown])["talk_over_s"] == 0.6
    assert timing.summarize([unknown])["talk_over_s"] is None


def test_dead_air_without_a_length_is_not_zero_seconds():
    b = block("a silence", kind="dead-air")
    assert b["dead_air_count"] == 1 and b["dead_air_longest_s"] is None
