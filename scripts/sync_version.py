#!/usr/bin/env python3
"""Carry pyproject.toml's version to every lockstep site.

release-please bumps the version in pyproject.toml (and CHANGELOG.md) on its
release pull request; this script carries it to the other places that name the
current release, the same edit every release commit before it made by hand.
The previous version is read from server.json, which only this script writes,
and only exact, whole-version matches of it are replaced, so historical
mentions of other versions ("since v1.4.0") stay as they are.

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
    "docs/CI.md",
    "docs/GETTING-STARTED.md",
    "docs/TRUST-GALLERY.md",
    ".claude-plugin/marketplace.json",
    "plugins/hotato/.claude-plugin/plugin.json",
    "deploy/helm/hotato/Chart.yaml",
    "examples/livekit-starter/.github/workflows/hotato.yml",
    "examples/pipecat-starter/.github/workflows/hotato.yml",
    "packages/hotato-mcp/pyproject.toml",
    "packages/hotato-mcp/registry/mcp-so.json",
    "packages/hotato-mcp/registry/smithery.yaml",
    "packages/hotato-mcp/src/hotato_mcp/__init__.py",
]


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
    rx = re.compile(r"(?<![\d.])" + re.escape(old) + r"(?!\.?\d)")
    stale = []
    # server.json holds the previous version, so it is written last: a run that dies part
    # way can simply be run again
    for rel in SITES[1:] + SITES[:1]:
        path = ROOT / rel
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        out, n = rx.subn(new, text)
        if n:
            stale.append(f"{rel} ({n})")
            if "--check" not in argv:
                path.write_text(out, encoding="utf-8")
    verb = "lag" if "--check" in argv else "moved"
    print(f"{old} -> {new}: {len(stale)} file(s) {verb}: " + ", ".join(stale))
    return 1 if ("--check" in argv and stale) else 0


if __name__ == "__main__":
    sys.exit(main())
