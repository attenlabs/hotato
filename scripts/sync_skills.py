#!/usr/bin/env python3
"""Mirror the Agent Skills in skills/ into the Claude Code plugin.

skills/<name>/SKILL.md is the source (the layout Agent Skills installers read).
A Claude Code plugin ships only files inside its own directory, so each skill
is copied byte-identical to plugins/hotato/skills/<name>/.

    python3 scripts/sync_skills.py           # write the mirror
    python3 scripts/sync_skills.py --check   # exit 1 when the mirror is stale
"""
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / "skills"
MIRROR = ROOT / "plugins" / "hotato" / "skills"


def _tree(base: Path) -> dict:
    return {p.relative_to(base): p.read_bytes() for p in sorted(base.rglob("*"))
            if p.is_file() and "__pycache__" not in p.parts} if base.is_dir() else {}


def main(argv) -> int:
    if _tree(SOURCE) == _tree(MIRROR):
        return 0
    if "--check" in argv:
        print("plugins/hotato/skills differs from skills/: run scripts/sync_skills.py",
              file=sys.stderr)
        return 1
    shutil.rmtree(MIRROR, ignore_errors=True)
    shutil.copytree(SOURCE, MIRROR, ignore=shutil.ignore_patterns("__pycache__"))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
