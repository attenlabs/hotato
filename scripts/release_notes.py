#!/usr/bin/env python3
"""Print one version's section of CHANGELOG.md, for a GitHub Release body.

    python3 scripts/release_notes.py 1.24.0                  # from ./CHANGELOG.md
    python3 scripts/release_notes.py v1.24.0 --changelog F   # from another copy
    git show v1.23.0:CHANGELOG.md | python3 scripts/release_notes.py 1.23.0 --changelog -

Exit 1 when the changelog has no "## [<version>]" heading. Stdlib only.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def notes(changelog: str, version: str) -> str:
    version = version[1:] if version.startswith("v") else version
    heading = re.compile(r"^## \[(?P<v>[^\]]+)\]", re.M)
    marks = list(heading.finditer(changelog))
    for i, m in enumerate(marks):
        if m.group("v") == version:
            end = marks[i + 1].start() if i + 1 < len(marks) else len(changelog)
            body = changelog[m.end():end]
            # drop the rest of the heading line (" - 2026-12-01") and link refs
            body = body.split("\n", 1)[1] if "\n" in body else ""
            body = re.sub(r"(?m)^\[[^\]]+\]: \S+\s*$", "", body)
            return body.strip() + "\n"
    raise LookupError(f"no '## [{version}]' section in the changelog")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("version", help="1.24.0 or v1.24.0")
    ap.add_argument("--changelog", default=str(REPO_ROOT / "CHANGELOG.md"),
                    help="changelog path, or - for stdin")
    args = ap.parse_args(argv)
    text = sys.stdin.read() if args.changelog == "-" else Path(args.changelog).read_text(encoding="utf-8")
    try:
        sys.stdout.write(notes(text, args.version))
    except LookupError as exc:
        print(exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
