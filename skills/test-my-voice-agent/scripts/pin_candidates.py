#!/usr/bin/env python3
"""List the incidents in hotato autopsy envelopes and the pin command for each
pinnable one.

Usage:
    python3 pin_candidates.py hotato-output/autopsy-*.json
    hotato check call.wav --format json | python3 pin_candidates.py -

Input: one or more autopsy envelopes (what `hotato check --format json` prints,
or the autopsy-<id>.json files it stores under hotato-output/). Output: one
line per incident, plus `hotato pin <ref>` for BARGE-IN and TALK-OVER
incidents on two-channel calls (the kinds `hotato pin` accepts). Pass --json for
a machine-readable list. Stdlib only; reads files, writes nothing.
"""

from __future__ import annotations

import json
import sys

# The scan kinds `hotato pin` accepts (hotato.pincmd.EXPECT_BY_SCAN_KIND); a
# test in the hotato repo keeps this set equal to the package's own.
PINNABLE_SCAN_KINDS = {"overlap_while_agent_talking", "agent_start_during_caller"}


def rows(doc: dict) -> list:
    out = []
    if not isinstance(doc, dict) or doc.get("kind") != "autopsy":
        return out
    stereo = doc.get("mode") == "stereo"
    for inc in doc.get("incidents") or []:
        pinnable = stereo and inc.get("scan_kind") in PINNABLE_SCAN_KINDS
        out.append({
            "ref": inc.get("id"),
            "source": doc.get("source"),
            "kind": inc.get("kind"),
            "severity": inc.get("severity"),
            "t_sec": inc.get("t_sec"),
            "plain_english": inc.get("plain_english"),
            "pinnable": pinnable,
            "pin_command": f"hotato pin {inc.get('id')} --format json" if pinnable else None,
        })
    return out


def main(argv: list) -> int:
    as_json = "--json" in argv
    paths = [a for a in argv if a != "--json"]
    if not paths:
        print(__doc__.strip(), file=sys.stderr)
        return 2
    found = []
    for path in paths:
        if path == "-":
            doc = json.load(sys.stdin)
        else:
            with open(path, encoding="utf-8") as fh:
                doc = json.load(fh)
        found.extend(rows(doc))
    if as_json:
        print(json.dumps(found, indent=2))
        return 0
    for r in found:
        print(f"{r['ref']}  {r['severity']:<8} {r['kind']:<14} t={r['t_sec']}s  "
              f"{r['source']}: {r['plain_english']}")
        if r["pin_command"]:
            print(f"    {r['pin_command']}")
    if not found:
        print("no incidents in the given envelopes")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
