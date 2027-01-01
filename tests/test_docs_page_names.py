"""A page the docs name in backticks has to exist.

A backticked name is not a link, so a link check never sees it: pages removed
in 2.0 stayed listed as further reading.
"""

import glob
import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Upper-case page names and the scenario walkthroughs. Lower-case names in the
# docs are mostly output files a command writes.
PAGE_NAME = re.compile(
    r"`((?:(?:\.\./|docs/)?[A-Z][A-Z0-9_-]*|(?:docs/)?scenarios/[a-z0-9-]+)\.md)`"
    # link text is left to the link itself, which may point at another path
    r"(?!\]\()"
)

# Written into the reader's own project by `hotato init`.
WRITTEN_BY_HOTATO = {"HOTATO.md"}


def _pages():
    pages = [os.path.join(ROOT, n)
             for n in ("README.md", "README.pypi.md", "AGENTS.md", "METHODOLOGY.md")]
    pages += glob.glob(os.path.join(ROOT, "docs", "*.md"))
    return sorted(pages)


def test_every_page_named_in_backticks_exists():
    missing = []
    for page in _pages():
        bases = (os.path.dirname(page), ROOT, os.path.join(ROOT, "docs"))
        with open(page, encoding="utf-8") as fh:
            for number, line in enumerate(fh, 1):
                for name in PAGE_NAME.findall(line):
                    if name in WRITTEN_BY_HOTATO:
                        continue
                    if not any(os.path.isfile(os.path.join(b, name)) for b in bases):
                        missing.append(
                            f"{os.path.relpath(page, ROOT)}:{number}: {name}")
    assert not missing, "named pages that do not exist:\n" + "\n".join(missing)
