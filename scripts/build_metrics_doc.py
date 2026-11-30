#!/usr/bin/env python3
"""Build docs/metrics.md from the metric catalog (``hotato.catalog``).

The page is generated, never hand-edited: ``hotato.catalog.render_markdown``
renders the catalog the CLI prints with ``hotato metrics``. Stdlib only and
deterministic; tests/test_catalog.py asserts the committed file equals this
script's output.

Usage:
    python3 scripts/build_metrics_doc.py           # writes docs/metrics.md
    python3 scripts/build_metrics_doc.py --check   # exit 1 if it would change
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT = REPO_ROOT / "docs" / "metrics.md"


def build() -> str:
    sys.path.insert(0, str(REPO_ROOT / "src"))
    try:
        from hotato import catalog
    finally:
        sys.path.pop(0)
    return catalog.render_markdown(catalog.catalog())


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT, help="output path")
    ap.add_argument("--check", action="store_true",
                    help="verify --out is up to date; exit 1 if it would change")
    args = ap.parse_args(argv)
    content = build()
    if args.check:
        current = args.out.read_text(encoding="utf-8") if args.out.exists() else None
        if current != content:
            print(f"{args.out} is stale; run scripts/build_metrics_doc.py", file=sys.stderr)
            return 1
        print(f"{args.out} is up to date.")
        return 0
    args.out.write_text(content, encoding="utf-8")
    print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
