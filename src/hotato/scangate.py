"""``hotato scan DIRECTORY --against PREVIOUS``: the build-vs-build gate.

Two runs of the same kind of folder (the calls recorded against build A and
against build B) are matched call by call, by the recording's path inside the
folder. Per call and per incident kind:

  * worse   -- the CRITICAL count rose; or, with the count unchanged, the
               worst measured magnitude of the critical incidents (the
               incident's primary measurement: ``gap_sec`` for dead air,
               ``overlap_sec`` for talk-over and barge-in) rose by more than
               the tolerance;
  * better  -- the reverse (fewer critical incidents; or, with the count
               unchanged, a worst magnitude lower by more than the tolerance);
  * same    -- neither.

The count decides first: a build that removed an incident is better even
when the one left is longer. Magnitude differences are rounded to the
microsecond before the tolerance comparison, so a change of exactly the
tolerance is "same" whatever the starting value.

Only CRITICAL incidents decide worse or better. A change in the WARNING
incidents (count or worst magnitude beyond the tolerance) is reported on its
own and never moves the verdict or the exit code. A call present in only one
run is listed, never failed. Everything is read from the two runs' measured
numbers; no audio is re-scored here, and the same two inputs always give the
same output.
"""

from __future__ import annotations

import json
import os
from typing import List, Optional, Tuple

from .errors import open_regular as _open_regular

__all__ = ["DEFAULT_TOLERANCE_SEC", "load_previous", "compare_runs",
           "render_text"]

DEFAULT_TOLERANCE_SEC = 0.15

_KIND_ORDER = ("barge-in", "talk-over", "dead-air", "latency-spike",
               "echo-suspected")


MATCH_PREFIX = "name-sha256:"


def match_key(relative_name: str) -> str:
    """How a shared scan envelope names a call for ``--against``: a hash of
    its path inside the folder, so the file name itself never ships."""
    import hashlib
    return MATCH_PREFIX + hashlib.sha256(relative_name.encode("utf-8")).hexdigest()[:32]


def gate_calls(result: dict) -> List[dict]:
    """Keep refusals in the pairing set, not in the incident counts."""
    return list(result.get("calls") or []) + [
        {"source": r.get("match_key") or r["file"], "judged": False,
         "not_judged_reason": "recording refused: " + r.get("reason", "unusable input")}
        for r in result.get("refused") or []]


def load_previous(against: str, *, min_gap_sec: float, **channels) -> Tuple[dict, dict]:
    """Resolve ``--against`` into ``(calls_by_source, meta)``.

    ``against`` is either a scan summary envelope (the
    ``hotato-output/scan-<id>.json`` an earlier ``hotato scan DIRECTORY``
    wrote) or a folder of recordings, which is scanned here the same way
    (nothing is written for it). Raises ``ValueError`` (exit 2) for a path
    that is neither, a file that is not a scan summary envelope, or an
    envelope written before per-kind numbers were stored."""
    from . import scanfolder as _sf

    if os.path.isdir(against):
        result, _raw = _sf.run_scan_folder(against, min_gap_sec=min_gap_sec, **channels)
        meta = {"source": "folder", "directory": result["directory"],
                "id": result["id"], "policy_sha": result["policy_sha"]}
        return {c["source"]: c for c in gate_calls(result)}, meta
    if not os.path.isfile(against):
        raise ValueError(
            f"--against {against!r}: no such folder or scan envelope. Pass "
            "the folder of the earlier build's recordings, or the "
            "hotato-output/scan-<id>.json an earlier hotato scan wrote.")
    try:
        with _open_regular(against, "r", encoding="utf-8") as fh:
            doc = json.load(fh)
    except (ValueError, OSError) as exc:
        raise ValueError(
            f"--against {against!r} is not readable JSON: {exc}") from exc
    if not isinstance(doc, dict) or doc.get("kind") != "scan-summary":
        raise ValueError(
            f"--against {against!r} is not a hotato scan summary envelope "
            "(kind scan-summary). Pass the folder of the earlier build's "
            "recordings, or a hotato-output/scan-<id>.json.")
    calls = [c for c in (doc.get("calls") or []) if isinstance(c, dict)]
    if calls and not all(isinstance(c.get("kind_stats"), dict)
                         for c in calls):
        raise ValueError(
            f"--against {against!r} was written before per-kind numbers "
            "were stored in the envelope. Pass the earlier build's folder "
            "of recordings instead, or re-run hotato scan on it.")
    stored = doc.get("policy_sha")
    refused = [r for r in (doc.get("refused") or []) if isinstance(r, dict)]
    meta = {"source": "envelope", "directory": doc.get("directory"),
            "id": doc.get("id"), "policy_sha": stored,
            # Up to 2.11.1 a refused file was saved without its folder.
            "refused_names": sorted({r["file"] for r in refused
                                     if r.get("file") and not r.get("match_key")})}
    keyed = dict(doc, calls=calls, refused=[r for r in refused if r.get("match_key")])
    return {(c.get("match_key") or c["source"]): c for c in gate_calls(keyed)
            if c.get("match_key") or c.get("source")}, meta


def _scored(call: dict) -> bool:
    # A real incident on an unclear call is not a complete incident count.
    if "judged" not in call:
        return True  # older summaries did not record signal eligibility
    return bool(call["judged"])


def _side(stats: Optional[dict], sev: str) -> dict:
    stats = stats or {}
    return {"count": int(stats.get(sev) or 0),
            "worst_sec": stats.get(sev + "_worst_sec")}


def _judge(prev: dict, cur: dict, tol: float) -> str:
    """worse / better / same for one kind's side-by-side, count first."""
    if cur["count"] != prev["count"]:
        return "worse" if cur["count"] > prev["count"] else "better"
    pw, cw = prev["worst_sec"], cur["worst_sec"]
    if pw is None or cw is None:
        return "same"
    diff = round(cw - pw, 6)
    if diff > tol:
        return "worse"
    if -diff > tol:
        return "better"
    return "same"


def compare_runs(current_calls: List[dict], previous: dict, meta: dict, *,
                 tolerance_sec: float = DEFAULT_TOLERANCE_SEC,
                 current_policy_sha: Optional[str] = None) -> dict:
    """The gate result. ``current_calls`` is this run's ``calls`` list,
    ``previous`` the earlier run's calls keyed by source."""
    if tolerance_sec < 0:
        raise ValueError(
            f"--tolerance must be >= 0 seconds; got {tolerance_sec}.")
    cur = {c["source"]: c for c in current_calls}
    if any(isinstance(k, str) and k.startswith(MATCH_PREFIX) for k in previous):
        # A shared envelope keys calls by a name hash: read it back as names.
        names = {match_key(n): n for n in cur}
        previous = {names.get(k, k): v for k, v in previous.items()}
    previous = dict(previous)
    for base in meta.get("refused_names") or []:
        refusal = {"judged": False, "not_judged_reason":
                   f"recording refused (the saved result names only {base})"}
        for name in [n for n in cur if n not in previous
                     and base in (n, os.path.basename(n))] or [base]:
            previous.setdefault(name, refusal)
    matched = sorted(set(cur) & set(previous))
    if not matched:
        raise ValueError(
            "no call matches by file name between the two runs, so there is "
            "nothing to compare. Both folders need recordings with the same "
            "names (paths inside the folder).")
    rows = []
    tally = {"worse": 0, "better": 0, "same": 0}
    reasons = {}
    warning_changed = 0
    silences_only = []
    for name in matched:
        for label, call in (("previous", previous[name]), ("current", cur[name])):
            if not _scored(call):
                reasons.setdefault(name, {})[label] = (
                    call.get("not_judged_reason") or "not judged")
        mono = [side[name].get("mode") == "mono" for side in (previous, cur)]
        if name not in reasons and any(mono):
            # One channel holds both voices: silences are measured, talk-over is not.
            if all(mono):
                silences_only.append(name)
            elif all("mode" in side[name] for side in (previous, cur)):
                reasons[name] = {("previous" if mono[0] else "current"):
                                 "one channel in this run, two in the other"}
        if name in reasons:
            continue
        pks = previous[name].get("kind_stats") or {}
        cks = cur[name].get("kind_stats") or {}
        kinds = []
        warns = []
        order = sorted(set(pks) | set(cks),
                       key=lambda k: (_KIND_ORDER.index(k)
                                      if k in _KIND_ORDER else 99, k))
        for k in order:
            p, c = _side(pks.get(k), "critical"), _side(cks.get(k), "critical")
            if p["count"] or c["count"]:
                kinds.append({"kind_key": k, "verdict": _judge(p, c,
                              tolerance_sec), "previous": p, "current": c})
            pw, cw = _side(pks.get(k), "warning"), _side(cks.get(k), "warning")
            if (pw["count"] or cw["count"]) and _judge(pw, cw,
                                                        tolerance_sec) != "same":
                warns.append({"kind_key": k, "previous": pw, "current": cw})
        verdicts = {x["verdict"] for x in kinds}
        verdict = ("worse" if "worse" in verdicts
                   else "better" if "better" in verdicts else "same")
        tally[verdict] += 1
        if warns:
            warning_changed += 1
        rows.append({"source": name, "verdict": verdict, "kinds": kinds,
                     "warning_changes": warns})
    only_cur = sorted(set(cur) - set(previous))
    only_prev = sorted(set(previous) - set(cur))
    overall = ("not_judged" if reasons else
               "worse" if tally["worse"] else
               "better" if tally["better"] else "same")
    prev_sha = meta.get("policy_sha")
    return {
        "kind": "scan-gate",
        "schema_version": "1",
        "against": {k: meta.get(k) for k in ("source", "directory", "id")},
        "tolerance_sec": tolerance_sec,
        "policy_match": (None if not (prev_sha and current_policy_sha)
                         else prev_sha == current_policy_sha),
        "result": overall,
        "tally": {**tally, "matched": len(matched),
                  "warning_changed": warning_changed,
                  "not_judged": len(reasons),
                  "only_in_current": len(only_cur),
                  "only_in_previous": len(only_prev)},
        "calls": rows,
        "not_judged": list(reasons),
        **({"reasons": reasons} if reasons else {}),
        **({"silences_only": silences_only} if silences_only else {}),
        "unmatched": {"only_in_current": only_cur,
                      "only_in_previous": only_prev},
    }


def _num(side: dict) -> str:
    if not side["count"]:
        return "0"
    w = side["worst_sec"]
    return f"{side['count']}" + (f" (worst {w:.2f}s)" if w is not None else "")


def render_text(gate: dict) -> str:
    t = gate["tally"]
    ag = gate["against"]
    lines = [
        f"  build gate vs {ag.get('directory') or ag.get('id')} "
        f"({ag['source']}): {t['worse']} worse, {t['better']} better, "
        f"{t['same']} same of {t['matched']} matched calls; "
        f"{t['warning_changed']} with warning changes (reported, never "
        f"gating); {t['only_in_current'] + t['only_in_previous']} unmatched; "
        f"tolerance {gate['tolerance_sec']:.2f}s",
    ]
    if t["not_judged"]:
        lines[0] = (f"  No overall comparison: {t['not_judged']} of "
                    f"{t['matched']} matched calls not judged.")
        if gate["calls"]:
            lines.append(f"  Judged pairs only: {t['worse']} worse, "
                         f"{t['better']} better, {t['same']} same")
    if gate.get("silences_only"):
        lines.append("  one channel, so only silences were compared, not talk-over: "
                     + ", ".join(gate["silences_only"]))
    if gate["policy_match"] is False:
        lines.append("  note: the two runs used different analysis policies "
                     "(--min-gap); thresholds differ between them")
    shown = [r for r in gate["calls"]
             if r["verdict"] != "same" or r["warning_changes"]]
    if shown:
        w = max(len(r["source"]) for r in shown)
        lines.append(f"  {'CALL':<{w}}  {'VERDICT':<7}  KIND          "
                     "PREVIOUS -> CURRENT")
        for r in shown:
            first = True
            for k in r["kinds"]:
                if k["verdict"] == "same":
                    continue
                lines.append(
                    f"  {r['source'] if first else '':<{w}}  "
                    f"{k['verdict']:<7}  {k['kind_key']:<13} "
                    f"critical {_num(k['previous'])} -> {_num(k['current'])}")
                first = False
            for k in r["warning_changes"]:
                lines.append(
                    f"  {r['source'] if first else '':<{w}}  "
                    f"{'warning':<7}  {k['kind_key']:<13} "
                    f"{_num(k['previous'])} -> {_num(k['current'])}")
                first = False
    if gate.get("not_judged"):
        lines.append("  not judged in one of the runs, so not compared: "
                     + ", ".join(gate["not_judged"]))
        for name, sides in gate.get("reasons", {}).items():
            for label, reason in sides.items():
                lines.append(f"    {name}, {label}: {reason}")
    for label, names in (("only in this run", gate["unmatched"]["only_in_current"]),
                         ("only in the earlier run",
                          gate["unmatched"]["only_in_previous"])):
        if names:
            shown = [("a call whose name is hashed (" + n[len(MATCH_PREFIX):][:12] + ")")
                     if n.startswith(MATCH_PREFIX) else n for n in names]
            lines.append(f"  unmatched, {label}: {', '.join(shown)}")
    lines.append(f"  gate: {gate['result'].upper()}")
    return "\n".join(lines)
