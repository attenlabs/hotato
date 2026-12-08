#!/usr/bin/env python3
"""List the flaky tests CI recorded in recent runs that tests/QUARANTINE.md does not list yet.

CI runs pytest with one rerun; a test that passed only on its rerun is written to
the run's `flakes-*` artifacts (tests/conftest.py, pytest_terminal_summary).
This reads those artifacts with the GitHub CLI and prints one table row per new
flake, ready to paste into tests/QUARANTINE.md with its owner.

    python3 scripts/flakes.py [--runs 30] [--repo attenlabs/hotato]
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def gh(*args: str) -> str:
    return subprocess.run(["gh", *args], check=True, capture_output=True, text=True).stdout


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--runs", type=int, default=30)
    ap.add_argument("--repo", default="attenlabs/hotato")
    a = ap.parse_args(argv)
    runs = json.loads(gh("run", "list", "-R", a.repo, "-w", "tests", "-L", str(a.runs),
                         "--json", "databaseId,createdAt"))
    with open(os.path.join(ROOT, "tests", "QUARANTINE.md"), encoding="utf-8") as fh:
        listed = fh.read()
    first: dict[str, str] = {}
    for run in sorted(runs, key=lambda r: r["createdAt"]):
        with tempfile.TemporaryDirectory() as d:
            r = subprocess.run(["gh", "run", "download", str(run["databaseId"]), "-R", a.repo,
                                "-p", "flakes-*", "-D", d], capture_output=True, text=True)
            if r.returncode != 0:
                continue  # no flakes artifact in this run
            for dirpath, _, files in os.walk(d):
                for f in files:
                    with open(os.path.join(dirpath, f), encoding="utf-8") as fh:
                        for line in fh:
                            node = line.strip()
                            if node and node not in first:
                                first[node] = run["createdAt"][:10]
    new = {n: d for n, d in first.items() if n not in listed}
    for node, day in sorted(new.items(), key=lambda x: x[1]):
        print(f"| `{node}` | {day} | (owner) | CI rerun passed |")
    print(f"{len(first)} flaky test(s) in the last {len(runs)} runs; {len(new)} not yet in tests/QUARANTINE.md",
          file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
