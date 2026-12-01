#!/usr/bin/env python3
"""Map hotato incidents to the platform setting to change, from hotato's own
fix data.

Usage:
    python3 map_fixes.py check.json result.json [fixplan.json] [--json]

check.json    `hotato check call.wav --format json` (the incidents)
result.json   `hotato lab run --stereo call.wav ... --format json` (fix_map)
fixplan.json  `hotato lab plan result.json --format json` (optional)

Prints one row per incident with the fix_map entry for the scored event and
the plan's decision. Nothing here invents a setting: every value is copied
from those three files. Stdlib only; reads files, writes nothing.
"""

from __future__ import annotations

import json
import sys


def _load(path: str) -> dict:
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def build(check: dict, result: dict, plan: dict = None) -> dict:
    fixes = []
    for fix in result.get("fix_map") or []:
        knob = fix.get("knob") or {}
        fixes.append({
            "event_id": fix.get("event_id"),
            "fix_class": fix.get("fix_class"),
            "title": fix.get("title"),
            "stack": knob.get("stack"),
            "parameter": knob.get("parameter"),
            "direction": knob.get("direction"),
            "trade_off": knob.get("trade_off"),
        })
    incidents = [{
        "ref": inc.get("id"),
        "kind": inc.get("kind"),
        "severity": inc.get("severity"),
        "t_sec": inc.get("t_sec"),
        "measurements": inc.get("measurements"),
    } for inc in check.get("incidents") or []]
    summary = result.get("summary") or {}
    out = {
        "source": check.get("source"),
        "incidents": incidents,
        "scored_events": summary.get("events"),
        "failed_events": summary.get("failed"),
        "fixes": fixes,
    }
    if plan:
        out["plan"] = {
            "decision": plan.get("decision"),
            "finding": plan.get("finding"),
            "changes": plan.get("changes") or [],
            "required_verification": plan.get("required_verification") or [],
            "required_fixture_family": plan.get("required_fixture_family"),
            "risks": plan.get("risks") or [],
            "platform_mutation_performed": (plan.get("platform_mutation") or {}).get("performed"),
        }
    return out


def render(doc: dict) -> str:
    lines = [f"call: {doc['source']}"]
    for inc in doc["incidents"]:
        lines.append(f"  {inc['ref']}  {inc['severity']:<8} {inc['kind']:<14} "
                     f"t={inc['t_sec']}s  {inc['measurements']}")
    lines.append(f"scored events: {doc['scored_events']}  failed: {doc['failed_events']}")
    for fix in doc["fixes"]:
        lines.append(f"  [{fix['fix_class']}] {fix['title']}")
        if fix["fix_class"] == "config":
            lines.append(f"    setting:   {fix['parameter']} ({fix['stack']})")
            lines.append(f"    direction: {fix['direction']}")
            lines.append(f"    trade-off: {fix['trade_off']}")
    plan = doc.get("plan")
    if plan:
        lines.append(f"plan: {plan['decision']} ({plan['finding']})")
        for change in plan["changes"]:
            lines.append(f"    change: {json.dumps(change, sort_keys=True)}")
        for check in plan["required_verification"]:
            lines.append(f"    verify: {check}")
        if plan["required_fixture_family"]:
            lines.append(f"    add fixture: {plan['required_fixture_family']}")
    return "\n".join(lines)


def main(argv: list) -> int:
    as_json = "--json" in argv
    paths = [a for a in argv if a != "--json"]
    if len(paths) not in (2, 3):
        print(__doc__.strip(), file=sys.stderr)
        return 2
    check, result = _load(paths[0]), _load(paths[1])
    plan = _load(paths[2]) if len(paths) == 3 else None
    doc = build(check, result, plan)
    print(json.dumps(doc, indent=2) if as_json else render(doc))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
