"""The ``hotato.optimize.v1`` document: assembly, files on disk, text view."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from .. import __version__

SCHEMA = "hotato.optimize.v1"
GOOD_OUTCOMES = ("improved", "nothing to fix")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def build_document(*, run_id: str, seed: int, started_at: str,
                   prompt: Optional[Dict[str, Any]],
                   turn_taking: Optional[Dict[str, Any]],
                   files: Dict[str, str]) -> Dict[str, Any]:
    outcomes = [s["outcome"] for s in (prompt, turn_taking) if s]
    return {
        "schema": SCHEMA, "tool": "hotato", "version": __version__,
        "run_id": run_id, "seed": seed,
        "started_at": started_at, "finished_at": now_iso(),
        "prompt": prompt, "turn_taking": turn_taking,
        "applied": False,
        "files": files,
        "exit_code": 0 if outcomes and all(o in GOOD_OUTCOMES for o in outcomes) else 1,
    }


def write_outputs(doc: Dict[str, Any], out_dir: str) -> Dict[str, str]:
    """Write the result files next to the audit log; returns name -> path."""
    os.makedirs(out_dir, exist_ok=True)
    files = dict(doc.get("files") or {})
    if doc.get("prompt"):
        p = doc["prompt"]
        files["best_prompt"] = os.path.join(out_dir, "best-prompt.txt")
        with open(files["best_prompt"], "w", encoding="utf-8") as fh:
            fh.write(p["best_prompt"])
        files["prompt_diff"] = os.path.join(out_dir, "prompt.diff")
        with open(files["prompt_diff"], "w", encoding="utf-8") as fh:
            fh.write(p["diff"])
    if doc.get("turn_taking"):
        t = doc["turn_taking"]
        files["best_settings"] = os.path.join(out_dir, "best-settings.json")
        with open(files["best_settings"], "w", encoding="utf-8") as fh:
            json.dump({"stack": t["stack"], "settings": t["best_settings"],
                       "changes": t["changes"], "basis": t["basis"]},
                      fh, indent=2, sort_keys=True)
            fh.write("\n")
    files["result"] = os.path.join(out_dir, "optimize.json")
    doc["files"] = files
    with open(files["result"], "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=2, sort_keys=True)
        fh.write("\n")
    return files


def _fmt(v: Any) -> str:
    if v is None:
        return "-"
    if isinstance(v, bool):
        return "yes" if v else "no"
    if isinstance(v, float):
        return f"{v:g}"
    return str(v)


def render_text(doc: Dict[str, Any]) -> str:
    out: List[str] = [f"hotato optimize  run {doc['run_id']}  seed {doc['seed']}", ""]
    p = doc.get("prompt")
    if p:
        b = p["budget"]
        out.append(f"Prompt search  target {p['target']}, {p['cases']} case(s), "
                   f"{b['used']}/{b['limit']} {b['unit']}, {p['proposals']} proposal(s); "
                   f"stopped: {p['stopped']}")
        accepted = sum(1 for c in p["candidates"] if c["status"] == "accepted")
        rejected = sum(1 for c in p["candidates"] if c["status"] == "rejected")
        out.append(f"  candidates: {accepted} accepted, {rejected} rejected; "
                   f"Pareto set: {', '.join(p['pareto_front'])}; best: {p['best']}")
        out.append(f"  mean pass rate: {p['current_mean_pass_rate']:g} -> "
                   f"{p['best_mean_pass_rate']:g}")
        w = max([len(c["case_id"]) for c in p["per_case"]] + [4])
        out.append(f"  {'case'.ljust(w)}  before  after  ")
        for c in p["per_case"]:
            out.append(f"  {c['case_id'].ljust(w)}  {c['before'].ljust(6)}  "
                       f"{c['after'].ljust(5)}  {c['status'] if c['status'] != 'unchanged' else ''}".rstrip())
        if p["diff"]:
            out.append("")
            out.extend("  " + line for line in p["diff"].rstrip("\n").splitlines())
        out.append(f"  outcome: {p['outcome']}")
        out.append("")
    t = doc.get("turn_taking")
    if t:
        b = t["budget"]
        out.append(f"Turn-taking search  stack {t['stack']}, {t['model']} model, "
                   f"{t['modelled']}/{t['cases']} case(s) modelled, "
                   f"{b['used']} setting(s) evaluated; stopped: {t['stopped']}")
        cur = ", ".join(f"{f['field']}={_fmt(t['current'][f['key']])}" for f in t["fields"])
        out.append(f"  current: {cur}")
        if t["changes"]:
            for ch in t["changes"]:
                out.append(f"  change: {ch['field']} {_fmt(ch['from'])} -> {_fmt(ch['to'])}")
        else:
            out.append("  change: none (no setting fixes a case without regressing another)"
                       if t["outcome"] == "no improvement" else "  change: none")
        out.append(f"  cases passing: {t['current_passes']} measured -> "
                   f"{t['best_passes']} predicted")
        w = max([len(c["id"]) for c in t["per_case"]] + [4])
        out.append(f"  {'case'.ljust(w)}  expect  measured  predicted")
        for c in t["per_case"]:
            out.append(f"  {c['id'].ljust(w)}  {c['expect'].ljust(6)}  "
                       f"{c['before'].ljust(8)}  {c['after'].ljust(9)}  "
                       f"{c['status'] if c['status'] != 'unchanged' else ''}".rstrip())
        for u in t["unmodelled"]:
            out.append(f"  unmodelled {u['id']}: {u['reason']}")
        for n in t["notes"]:
            out.append(f"  note: {n}")
        out.append(f"  {t['basis']}.")
        out.append(f"  outcome: {t['outcome']}")
        out.append("")
    out.append("Nothing was applied to any agent or platform.")
    files = doc.get("files") or {}
    if files:
        out.append("Wrote: " + ", ".join(files[k] for k in sorted(files)))
    return "\n".join(out) + "\n"
