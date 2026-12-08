"""One rule for every path that might open a browser.

A browser opens only for a person at an interactive terminal: stdin and stdout
both a TTY. Scripts, timers, CI and coding agents never get a window; the report
path or URL is printed instead. ``$HOTATO_NO_BROWSER`` (any non-empty value) or
``$CI`` set also means no browser. ``hotato ui`` and the
report-writing commands both ask here, so they cannot disagree.
"""
from __future__ import annotations

import os
import sys

__all__ = ["browser_disabled"]


def browser_disabled() -> bool:
    """``True`` when the environment says never to open a browser."""
    if os.environ.get("HOTATO_NO_BROWSER") or os.environ.get("CI"):
        return True
    try:
        return not (sys.stdin.isatty() and sys.stdout.isatty())
    except (AttributeError, ValueError):  # closed or replaced streams: not a person at a terminal
        return True
