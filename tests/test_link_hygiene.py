"""No Markdown link directly followed by a closing parenthesis.

Written as "(see [X](Y))." the link ends in "))", and scrapers and some
renderers take the trailing ")" or ")." into the URL. Put the link in its own
sentence instead: "Details: [X](Y)."
"""
import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FILES = ["README.md", "README.pypi.md", "CONTRIBUTING.md"]
PATTERN = re.compile(r"\]\([^)\s]+\)\)")


def test_no_link_is_followed_by_a_closing_parenthesis():
    hits = []
    for rel in FILES:
        with open(os.path.join(ROOT, rel), encoding="utf-8") as fh:
            for n, line in enumerate(fh, 1):
                if PATTERN.search(line):
                    hits.append(f"{rel}:{n}: {line.strip()}")
    assert not hits, "\n".join(hits)
