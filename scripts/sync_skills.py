#!/usr/bin/env python3
"""Mirror the Agent Skills in skills/ into the Claude Code plugin.

skills/<name>/ is the canonical copy (the layout `npx skills add` and other
Agent Skills installers read). A Claude Code plugin is copied into the plugin
cache on install, so it can only ship files inside its own directory: each
skill is therefore mirrored byte-identical to plugins/hotato/skills/<name>/.
The plugin's own `hotato` skill (core loop, kept current by
scripts/sync_core_loop.py) lives only in the plugin and is left untouched.

Usage:
    python3 scripts/sync_skills.py           # write the mirror
    python3 scripts/sync_skills.py --check   # exit 1 when the mirror is stale

tests/test_agent_native.py runs the same comparison.
"""

from __future__ import annotations

import argparse
import filecmp
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / "skills"
MIRROR = ROOT / "plugins" / "hotato" / "skills"
PLUGIN_ONLY = {"hotato"}


def skill_names() -> list:
    return sorted(p.name for p in SOURCE.iterdir()
                  if p.is_dir() and (p / "SKILL.md").is_file())


def _files(base: Path) -> list:
    return sorted(p.relative_to(base) for p in base.rglob("*")
                  if p.is_file() and "__pycache__" not in p.parts)


def drift() -> list:
    """Every difference between skills/ and the plugin mirror, as text."""
    problems = []
    names = skill_names()
    for name in names:
        src, dst = SOURCE / name, MIRROR / name
        src_files, dst_files = _files(src), (_files(dst) if dst.is_dir() else [])
        for rel in src_files:
            if rel not in dst_files:
                problems.append(f"missing in plugin: {name}/{rel}")
            elif not filecmp.cmp(src / rel, dst / rel, shallow=False):
                problems.append(f"differs: {name}/{rel}")
        for rel in dst_files:
            if rel not in src_files:
                problems.append(f"extra in plugin: {name}/{rel}")
    if MIRROR.is_dir():
        for p in MIRROR.iterdir():
            if p.is_dir() and p.name not in names and p.name not in PLUGIN_ONLY:
                problems.append(f"plugin skill with no source in skills/: {p.name}")
    return problems


def sync() -> None:
    for name in skill_names():
        dst = MIRROR / name
        if dst.exists():
            shutil.rmtree(dst)
        shutil.copytree(SOURCE / name, dst,
                        ignore=shutil.ignore_patterns("__pycache__"))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args(argv)
    if args.check:
        problems = drift()
        for line in problems:
            print(line)
        return 1 if problems else 0
    sync()
    return 0


if __name__ == "__main__":
    sys.exit(main())
