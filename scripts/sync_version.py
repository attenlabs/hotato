#!/usr/bin/env python3
"""Carry pyproject.toml's version to every lockstep site.

A release pull request sets the version in pyproject.toml (and a CHANGELOG.md
section) by hand; this script carries it to the other places that name the
current release (docs/RELEASE-CHECKLIST.md, "The release path").
The previous version is read from server.json, which only this script writes,
and only exact, whole-version matches of it are replaced, so historical
mentions of other versions ("since v1.4.0") stay as they are. A sentence about
a past release also stays as written when it names the previous version itself
("Files saved by 2.11.1 or older", "until 2.11.1", "since v2.11.1"): that
number belongs to the sentence, not to the current release. The run lists the
files where it left such a sentence alone (tests/test_sync_version_history.py).

tests/test_version_lockstep.py checks the sites it can see; `make release-sync`
runs this, re-mints the Atlas records and rebuilds the generated files.

    python3 scripts/sync_version.py            # rewrite the sites
    python3 scripts/sync_version.py --check    # exit 1 if any site lags pyproject.toml
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SITES = [
    "server.json",
    "src/hotato/__init__.py",
    "CITATION.cff",
    "llms.txt",
    "README.md",
    "docs/BENCHMARK.md",
    "docs/CI.md",
    "ci/github_action.yml",
    "docs/GETTING-STARTED.md",
    "docs/TRUST-GALLERY.md",
    ".claude-plugin/marketplace.json",
    "plugins/hotato/.claude-plugin/plugin.json",
    "examples/livekit-starter/.github/workflows/hotato.yml",
    "examples/pipecat-starter/.github/workflows/hotato.yml",
    "packages/hotato-mcp/pyproject.toml",
    "packages/hotato-mcp/registry/mcp-so.json",
    "packages/hotato-mcp/registry/smithery.yaml",
    "packages/hotato-mcp/src/hotato_mcp/__init__.py",
]


# A sentence about a past release names that release for good, also when it is the
# release this run moves away from: "2.11.1 or older", "2.11.1 and earlier", "until 2.11.1",
# "before 2.11.1", "up to 2.11.1", "since v2.11.1". The words must stand right at the number.
_PAST_BEFORE = re.compile(r"\b(?:until|before|up\s+to|since)\s+(?:(?:hotato|version)\s+)?v?$", re.I)
_PAST_AFTER = re.compile(r"\s+(?:or|and)\s+(?:older|earlier)\b", re.I)


def _about_the_past(text: str, start: int, end: int) -> bool:
    return bool(_PAST_BEFORE.search(text[max(0, start - 32):start])
                or _PAST_AFTER.match(text[end:end + 24]))


def move(text: str, old: str, new: str) -> tuple[str, int, int]:
    """`text` with every pointer to release `old` moved to `new`; how many moved;
    how many mentions of `old` were left alone because they are about the past."""
    rx = re.compile(r"(?<![\d.])" + re.escape(old) + r"(?!\.?\d)")
    counts = [0, 0]

    def swap(m: re.Match) -> str:
        past = _about_the_past(text, m.start(), m.end())
        counts[past] += 1
        return m.group(0) if past else new

    return rx.sub(swap, text), counts[0], counts[1]


def pyproject_version() -> str:
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    m = re.search(r'(?m)^version\s*=\s*"([^"]+)"', text)
    if not m:
        raise SystemExit("sync_version: no version line in pyproject.toml")
    return m.group(1)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    new = pyproject_version()
    old = json.loads((ROOT / "server.json").read_text(encoding="utf-8"))["version"]
    if old == new:
        print(f"version {new}: every site already in step")
        return 0
    stale, left = [], []
    # server.json holds the previous version, so it is written last: a run that dies part
    # way can simply be run again
    for rel in SITES[1:] + SITES[:1]:
        path = ROOT / rel
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        out, n, kept = move(text, old, new)
        if kept:
            left.append(f"{rel} ({kept})")
        if n:
            stale.append(f"{rel} ({n})")
            if "--check" not in argv:
                path.write_text(out, encoding="utf-8")
    verb = "lag" if "--check" in argv else "moved"
    print(f"{old} -> {new}: {len(stale)} file(s) {verb}: " + ", ".join(stale))
    if left:
        print("left as written, a sentence about a past release: " + ", ".join(left))
    return 1 if ("--check" in argv and stale) else 0


if __name__ == "__main__":
    sys.exit(main())
