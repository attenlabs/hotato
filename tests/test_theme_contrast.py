"""The report palette keeps its text readable (src/hotato/theme.py).

Stdlib only. The ratio is the WCAG 2.x contrast ratio: relative luminance of
each sRGB colour, then (lighter + 0.05) / (darker + 0.05). AA for body text is
4.5:1.
"""

from __future__ import annotations

import pytest

from hotato import theme

AA = 4.5


def _channel(value: int) -> float:
    c = value / 255
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def _luminance(hex_colour: str) -> float:
    h = hex_colour.lstrip("#")
    r, g, b = (_channel(int(h[i:i + 2], 16)) for i in (0, 2, 4))
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast(fg: str, bg: str) -> float:
    hi, lo = sorted((_luminance(fg), _luminance(bg)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def test_contrast_formula_matches_the_wcag_reference_points():
    assert contrast("#000000", "#ffffff") == pytest.approx(21.0)
    assert contrast("#ffffff", "#000000") == pytest.approx(21.0)
    assert contrast("#777777", "#777777") == pytest.approx(1.0)
    # #767676 on white is the classic lightest grey that still passes AA.
    assert contrast("#767676", "#ffffff") == pytest.approx(4.54, abs=0.01)


def test_body_text_is_readable_on_every_report_background():
    pairs = {
        f"{fg_name} on {bg_name}": contrast(getattr(theme, fg_name), getattr(theme, bg_name))
        for fg_name in ("INK", "MUTED")
        for bg_name in ("GROUND", "SURFACE")
    }
    summary = ", ".join(f"{name} {ratio:.2f}:1" for name, ratio in pairs.items())
    failing = [name for name, ratio in pairs.items() if ratio < AA]
    assert not failing, f"below {AA}:1: {', '.join(failing)} (all four: {summary})"


@pytest.mark.parametrize("fg, bg", [
    # the two tightest pairs the theme docstring names
    ("RED", "SURFACE_2"),
    ("MUTED", "BORDER"),
    # text on a filled accent (an ember button, a PASS or FAIL chip)
    ("ON_ACCENT", "EMBER"),
    ("ON_ACCENT", "GREEN"),
    ("ON_ACCENT", "RED"),
])
def test_named_tight_pairs_clear_aa(fg, bg):
    ratio = contrast(getattr(theme, fg), getattr(theme, bg))
    assert ratio >= AA, f"{fg} on {bg} is {ratio:.2f}:1, below {AA}:1"
