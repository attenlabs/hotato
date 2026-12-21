"""The report's seconds formatter never crashes on a timing that is not a number."""

import math

import pytest

from hotato.report import _s


@pytest.mark.parametrize("value, shown", [
    (1.234, "1.23s"), (0, "0.00s"), (2, "2.00s"), ("1.5", "1.50s"),
    (None, "n/a"), ("n/a", "n/a"), ("", "n/a"), ([], "n/a"), ({}, "n/a"),
    (True, "n/a"), (math.nan, "n/a"), (math.inf, "n/a"), ("inf", "n/a"),
])
def test_seconds(value, shown):
    assert _s(value) == shown
