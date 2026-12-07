"""One rule for every path that might open a browser.

``$HOTATO_NO_BROWSER`` (any non-empty value) or ``$CI`` set means no browser is
opened: the report path or URL is printed instead. ``hotato ui`` and the
report-writing commands both ask here, so they cannot disagree.
"""
from __future__ import annotations

import os

__all__ = ["browser_disabled"]


def browser_disabled() -> bool:
    """``True`` when the environment says never to open a browser."""
    return bool(os.environ.get("HOTATO_NO_BROWSER") or os.environ.get("CI"))
