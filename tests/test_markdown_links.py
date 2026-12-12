"""Every link from one of our Markdown files to another file in this repo resolves.

Pages removed in a release left links behind that sent readers to GitHub's
404 page. This walks every tracked ``*.md`` file (code fences skipped) and
checks two kinds of link: relative links such as ``[x](FIX.md)``, and
absolute links into this repo's main branch such as
``https://github.com/attenlabs/hotato/blob/main/docs/FIX.md``.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FENCE = re.compile(r"```.*?```", re.S)
RELATIVE = re.compile(r"\[[^\]]*\]\(([^)\s#]+)(?:#[^)]*)?\)")
ABSOLUTE = re.compile(
    r"https://github\.com/attenlabs/hotato/(?:blob|tree)/main/([^)\s\"'<>#]+)")
SKIP_PREFIXES = ("tests/fixtures/",)


def _markdown_files() -> list[str]:
    try:
        out = subprocess.run(
            ["git", "-C", str(ROOT), "ls-files", "*.md"],
            capture_output=True, text=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("not a git checkout")
    return [f for f in out.split() if not f.startswith(SKIP_PREFIXES)]


def _broken_links() -> list[str]:
    broken = []
    for rel in _markdown_files():
        path = ROOT / rel
        text = FENCE.sub("", path.read_text(encoding="utf-8", errors="replace"))
        for target in RELATIVE.findall(text):
            if re.match(r"[a-z][a-z0-9+.-]*:", target) or target.startswith("/"):
                continue
            if not (path.parent / target).exists():
                broken.append(f"{rel}: {target}")
        for target in ABSOLUTE.findall(text):
            if not (ROOT / target.rstrip(".,;:)")).exists():
                broken.append(f"{rel}: {target}")
    return broken


def test_every_markdown_link_into_the_repo_resolves():
    broken = _broken_links()
    assert not broken, "links to files that do not exist:\n" + "\n".join(broken)
