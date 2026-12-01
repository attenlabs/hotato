"""The prompt search space: a reflective, Pareto-keeping prompt optimizer.

The loop follows the GEPA recipe (reflective prompt evolution):

1. Score the agent's current prompt (the seed) on every case through the
   scenario runner ``hotato test run`` uses (``sim_test.run_case``).
2. Pick a parent from the Pareto set: the candidates that hold the best pass
   rate on at least one case and are not dominated on all of them. A parent is
   drawn with weight equal to the number of cases it leads, from a seeded RNG.
3. Show a reflection model the parent prompt, the failing runs' transcripts
   and the judge's per-criterion verdicts, and ask for targeted edits
   (``append`` / ``replace`` / ``delete``) instead of a rewrite.
4. Score the child on a minibatch (the parent's failing cases first). Only a
   child that beats its parent on the minibatch is scored on every case and
   joins the pool; every other child is logged as rejected.
5. Stop when every case passes, the rollout budget is spent, or the proposal
   limit is reached. Report the best candidate's prompt diff with before and
   after pass rates per case.

Nothing is applied to any agent: the output is a reviewable diff.
"""

from __future__ import annotations

import difflib
import json
import os
import random
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .. import rubric as _rubric
from .. import sim_test as _st
from ..errors import open_regular as _open_regular
from .audit import AuditLog, sha256_text

__all__ = [
    "load_prompt_cases", "apply_edits", "pareto_front", "run_prompt_search",
    "REFLECT_SYSTEM",
]

DEFAULT_BUDGET = 60
DEFAULT_MINIBATCH = 3
DEFAULT_MAX_PROPOSALS = 12
_CLIP = 400
_MAX_TURNS_SHOWN = 24

REFLECT_SYSTEM = (
    "You improve the system prompt of a customer-service voice agent. You get "
    "the current prompt, transcripts of simulated calls that failed, and the "
    "grader's verdict for each failed item. Propose the smallest targeted "
    "edits that make the agent meet the failed items without breaking what "
    "already passes. Keep every unrelated line as it is.\n"
    "Reply with only JSON: {\"rationale\": one or two sentences, \"edits\": "
    "[ {\"op\": \"append\", \"text\": \"new line(s)\"} | {\"op\": \"replace\", "
    "\"find\": \"exact text copied from the prompt\", \"with\": \"new text\"} | "
    "{\"op\": \"delete\", \"find\": \"exact text copied from the prompt\"} ]}."
)


# ---------------------------------------------------------------------------
# Cases
# ---------------------------------------------------------------------------

def _case_from_testrun(entry: Dict[str, Any], path: str) -> Dict[str, Any]:
    """Rebuild a runnable case from one ``hotato.testrun.v1`` case entry: its
    criterion names carry the success criteria, ``forbidden: X`` items and
    ``tool_call: NAME`` items verbatim."""
    criteria, forbidden, tools = [], [], []
    for c in entry.get("criteria") or []:
        name = str(c.get("name") or "").strip()
        if name.startswith("forbidden: "):
            forbidden.append(name[len("forbidden: "):])
        elif name.startswith("tool_call: "):
            tools.append(name[len("tool_call: "):])
        elif name:
            criteria.append(name)
    doc = {"name": entry.get("name") or entry.get("case_id") or "case",
           "persona": entry.get("persona"), "goal": entry.get("goal"),
           "success_criteria": criteria, "forbidden": forbidden,
           "expected_tool_calls": tools,
           "repeat": int(entry.get("repeats") or _st.DEFAULT_REPEAT)}
    case = _st.parse_case(doc, path)
    case["case_id"] = str(entry.get("case_id") or _st._slug(case["name"]))
    case["source"] = path
    return case


def load_prompt_cases(path: str) -> List[Dict[str, Any]]:
    """Case files (``hotato test run`` format: one file or a directory), or a
    ``hotato.testrun.v1`` result whose cases are rebuilt from the result."""
    if os.path.isfile(path) and path.lower().endswith(".json"):
        with _open_regular(path, "r", encoding="utf-8") as fh:
            try:
                doc = json.load(fh)
            except json.JSONDecodeError as exc:
                raise _st.SimError(f"{path}: not valid JSON ({exc})") from exc
        if isinstance(doc, dict) and doc.get("schema") == _st.SCHEMA:
            cases = [_case_from_testrun(c, path) for c in doc.get("cases") or []]
            if not cases:
                raise _st.SimError(f"{path}: the test-run result has no cases")
            return cases
    return _st.load_cases(path)


# ---------------------------------------------------------------------------
# Edits
# ---------------------------------------------------------------------------

def apply_edits(prompt: str, edits: Sequence[Any]) -> Tuple[str, List[dict], List[dict]]:
    """Apply targeted edits in order. ``replace``/``delete`` need ``find`` to
    occur exactly once in the current text; anything else is skipped with a
    reason (never guessed). Returns (new prompt, applied, skipped)."""
    text = prompt
    applied: List[dict] = []
    skipped: List[dict] = []
    for raw in edits or []:
        if not isinstance(raw, dict):
            skipped.append({"edit": raw, "reason": "not an object"})
            continue
        op = str(raw.get("op") or "").lower()
        if op == "append":
            add = str(raw.get("text") or "").strip()
            if not add:
                skipped.append({"edit": raw, "reason": "append with no text"})
                continue
            text = text.rstrip("\n") + "\n" + add + "\n"
            applied.append({"op": "append", "text": add})
        elif op in ("replace", "delete"):
            find = str(raw.get("find") or "")
            if not find:
                skipped.append({"edit": raw, "reason": f"{op} with no find text"})
                continue
            count = text.count(find)
            if count != 1:
                skipped.append({"edit": raw, "reason": (
                    "find text not in the prompt" if count == 0 else
                    f"find text occurs {count} times")})
                continue
            new = "" if op == "delete" else str(raw.get("with") or "")
            text = text.replace(find, new, 1)
            applied.append({"op": op, "find": find, **({"with": new} if op == "replace" else {})})
        else:
            skipped.append({"edit": raw, "reason": f"unknown op {op!r}"})
    return text, applied, skipped


# ---------------------------------------------------------------------------
# Pareto set
# ---------------------------------------------------------------------------

def pareto_front(candidates: Sequence[Dict[str, Any]], case_ids: Sequence[str]
                 ) -> List[Dict[str, Any]]:
    """Candidates that lead (tie for the best score on) at least one case and
    are not dominated (no other candidate scores >= on every case and > on
    one). Each returned entry carries ``leads``: the case ids it leads."""
    if not candidates:
        return []
    best = {cid: max(c["scores"][cid] for c in candidates) for cid in case_ids}
    leading = []
    for c in candidates:
        leads = [cid for cid in case_ids if c["scores"][cid] == best[cid]]
        if leads:
            leading.append((c, leads))

    def dominates(a, b):
        ge = all(a["scores"][k] >= b["scores"][k] for k in case_ids)
        gt = any(a["scores"][k] > b["scores"][k] for k in case_ids)
        return ge and gt

    out = []
    for c, leads in leading:
        if any(dominates(o, c) for o, _ in leading if o is not c):
            continue
        out.append({**c, "leads": leads})
    # identical score vectors: keep the earliest (the smaller change)
    seen, uniq = set(), []
    for c in out:
        key = tuple(c["scores"][k] for k in case_ids)
        if key in seen:
            continue
        seen.add(key)
        uniq.append(c)
    return uniq


# ---------------------------------------------------------------------------
# Reflection
# ---------------------------------------------------------------------------

def _clip(s: str, n: int = _CLIP) -> str:
    s = " ".join(str(s).split())
    return s if len(s) <= n else s[: n - 3] + "..."


def _feedback(case: Dict[str, Any], result: Dict[str, Any]) -> str:
    lines = [f"CASE {case['case_id']} -- goal: {_clip(case['goal'], 200)} "
             f"(passed {result['passed']}/{result['repeats']} runs)"]
    run = next((r for r in result["runs"] if not _st._run_passed(r)), None)
    if run is None:
        return "\n".join(lines)
    if run.get("error"):
        lines.append(f"  run error: {_clip(run['error'], 200)}")
    for v in run.get("verdicts") or []:
        if v["verdict"] != "pass":
            ev = f' [evidence: "{_clip(v["evidence"], 160)}"]' if v.get("evidence") else ""
            lines.append(f"  {v['verdict'].upper()}: {v['criterion']} -- "
                         f"{_clip(v.get('explanation') or '', 240)}{ev}")
    lines.append("  transcript:")
    for t in run["transcript"][-_MAX_TURNS_SHOWN:]:
        lines.append(f"    {t['role'].upper()}: {_clip(t['text'])}")
    if run.get("tool_calls"):
        lines.append("  tool calls: " + ", ".join(
            str(c.get("name")) for c in run["tool_calls"]))
    return "\n".join(lines)


def _reflection_message(prompt: str, failing: List[str], passing: List[str]) -> str:
    keep = ("\n\nCASES THAT PASS NOW (do not break them): " + ", ".join(passing)
            if passing else "")
    return (f"CURRENT PROMPT:\n<<<\n{prompt}\n>>>\n\nFAILED RUNS:\n"
            + "\n\n".join(failing) + keep)


def _parse_reflection(raw: str) -> Tuple[Optional[List[Any]], str, Optional[str]]:
    """(edits, rationale, rewrite). ``edits`` is None when the reply carries
    neither an edit list nor a full ``prompt`` rewrite."""
    try:
        doc = _rubric._extract_json(raw)
    except Exception:
        return None, "", None
    if isinstance(doc, list):
        return doc, "", None
    if not isinstance(doc, dict):
        return None, "", None
    rationale = str(doc.get("rationale") or "").strip()
    edits = doc.get("edits")
    if isinstance(edits, list):
        return edits, rationale, None
    if isinstance(doc.get("prompt"), str) and doc["prompt"].strip():
        return [], rationale, doc["prompt"].strip() + "\n"
    return None, rationale, None


# ---------------------------------------------------------------------------
# The loop
# ---------------------------------------------------------------------------

def _pass_label(result: Dict[str, Any]) -> str:
    return f"{result['passed']}/{result['repeats']}"


def run_prompt_search(
    *,
    prompt: str,
    cases: List[Dict[str, Any]],
    target_factory: Callable[[str], _st.AgentTarget],
    caller_llm: _st.LLM,
    judge_llm: _st.LLM,
    reflection_llm: _st.LLM,
    budget: int = DEFAULT_BUDGET,
    minibatch: int = DEFAULT_MINIBATCH,
    max_proposals: int = DEFAULT_MAX_PROPOSALS,
    repeat: Optional[int] = None,
    seed: int = 0,
    audit: Optional[AuditLog] = None,
    target_label: str = "",
    progress: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    if not prompt.strip():
        raise _st.SimError("the prompt is empty")
    if not cases:
        raise _st.SimError("no cases to optimize against")
    if budget < 1 or minibatch < 1 or max_proposals < 0:
        raise _st.SimError("--budget and --minibatch must be >= 1, "
                           "--max-proposals >= 0")
    audit = audit or AuditLog()
    rng = random.Random(seed)
    say = progress or (lambda _m: None)
    by_id = {c["case_id"]: c for c in cases}
    case_ids = [c["case_id"] for c in cases]
    reps = {cid: (repeat or by_id[cid]["repeat"]) for cid in case_ids}
    used = 0
    cache: Dict[Tuple[str, str], Dict[str, Any]] = {}
    first = [True]

    def evaluate(cand: Dict[str, Any], ids: Sequence[str]) -> None:
        nonlocal used
        sha = cand["prompt_sha256"]
        for cid in ids:
            if (sha, cid) in cache:
                res = cache[(sha, cid)]
            else:
                res = _st.run_case(by_id[cid], target_factory(cand["prompt"]),
                                   caller_llm, judge_llm, repeat=reps[cid],
                                   strict=first[0])
                first[0] = False
                used += reps[cid]
                cache[(sha, cid)] = res
                audit.write("evaluate", candidate=cand["id"], case_id=cid,
                            prompt_sha256=sha, passed=res["passed"],
                            repeats=res["repeats"], pass_rate=res["pass_rate"],
                            criteria=res["criteria"],
                            runs=[{"run_index": r["run_index"], "error": r["error"],
                                   "verdicts": r["verdicts"],
                                   "transcript": r["transcript"],
                                   "tool_calls": r["tool_calls"]} for r in res["runs"]],
                            rollouts_used=used)
            cand["scores"][cid] = res["pass_rate"]
            cand["passed"][cid] = _pass_label(res)

    def new_candidate(text: str, parent: Optional[str], origin: str,
                      edits: List[dict], rationale: str) -> Dict[str, Any]:
        return {"id": f"c{len(pool) + len(rejected)}", "parent": parent,
                "origin": origin, "prompt": text,
                "prompt_sha256": sha256_text(text), "edits": edits,
                "rationale": rationale, "scores": {}, "passed": {}}

    pool: List[Dict[str, Any]] = []
    rejected: List[Dict[str, Any]] = []
    seed_cost = sum(reps.values())
    if seed_cost > budget:
        raise _st.SimError(
            f"--budget {budget} is below the {seed_cost} rollouts one scoring "
            "of the current prompt over every case needs")
    seed_cand = new_candidate(prompt, None, "seed", [], "")
    audit.write("candidate", candidate="c0", origin="seed", parent=None,
                prompt=prompt, prompt_sha256=seed_cand["prompt_sha256"])
    say(f"scoring the current prompt on {len(case_ids)} case(s)")
    evaluate(seed_cand, case_ids)
    pool.append(seed_cand)

    proposals = 0
    stopped = None
    while True:
        front = pareto_front(pool, case_ids)
        if any(all(c["scores"][k] >= 1.0 for k in case_ids) for c in pool):
            stopped = "every case passes"
            break
        if proposals >= max_proposals:
            stopped = "proposal limit reached"
            break
        weights = [len(c["leads"]) for c in front]
        parent = rng.choices(front, weights=weights, k=1)[0]
        parent = next(c for c in pool if c["id"] == parent["id"])
        failing = sorted(k for k in case_ids if parent["scores"][k] < 1.0)
        passing = sorted(k for k in case_ids if parent["scores"][k] >= 1.0)
        mb = rng.sample(failing, min(minibatch, len(failing)))
        if len(mb) < minibatch and passing:
            mb += rng.sample(passing, min(minibatch - len(mb), len(passing)))
        mb_cost = sum(reps[k] for k in mb)
        if used + mb_cost > budget:
            stopped = "budget spent"
            break

        proposals += 1
        feedback = [_feedback(by_id[k], cache[(parent["prompt_sha256"], k)])
                    for k in mb if parent["scores"][k] < 1.0]
        message = _reflection_message(parent["prompt"], feedback, passing)
        try:
            raw = reflection_llm.chat(REFLECT_SYSTEM, [{"role": "user", "content": message}])
        except _st.SimError as exc:
            raise _st.LLMError(f"the reflection model failed: {exc}") from exc
        edits, rationale, rewrite = _parse_reflection(raw)
        audit.write("reflect", parent=parent["id"], minibatch=mb,
                    system=REFLECT_SYSTEM, message=message, response=raw)
        if rewrite is not None:
            new_text, applied, skipped = rewrite, [{"op": "rewrite"}], []
        else:
            new_text, applied, skipped = apply_edits(parent["prompt"], edits or [])
        child = new_candidate(new_text, parent["id"], "reflection", applied, rationale)
        if edits is None or not applied or sha256_text(new_text) in {
                c["prompt_sha256"] for c in pool}:
            reason = ("unparseable reply" if edits is None else
                      "no edit applied" if not applied else "same as a known candidate")
            child["status"], child["reason"] = "rejected", reason
            rejected.append(child)
            audit.write("reject", candidate=child["id"], parent=parent["id"],
                        reason=reason, skipped_edits=skipped)
            say(f"{child['id']}: rejected ({reason})")
            continue
        audit.write("candidate", candidate=child["id"], origin="reflection",
                    parent=parent["id"], prompt=new_text,
                    prompt_sha256=child["prompt_sha256"], edits=applied,
                    skipped_edits=skipped, rationale=rationale)
        evaluate(child, mb)
        child_mb = sum(child["scores"][k] for k in mb)
        parent_mb = sum(parent["scores"][k] for k in mb)
        if child_mb <= parent_mb:
            reason = (f"minibatch {child_mb:g} did not beat the parent's "
                      f"{parent_mb:g}")
            child["status"], child["reason"] = "rejected", reason
            rejected.append(child)
            audit.write("reject", candidate=child["id"], parent=parent["id"],
                        reason=reason, minibatch=mb)
            say(f"{child['id']}: rejected ({reason})")
            continue
        rest = [k for k in case_ids if k not in mb]
        rest_cost = sum(reps[k] for k in rest if (child["prompt_sha256"], k) not in cache)
        if used + rest_cost > budget:
            child["status"], child["reason"] = "rejected", "budget spent before full scoring"
            rejected.append(child)
            audit.write("reject", candidate=child["id"], parent=parent["id"],
                        reason=child["reason"])
            stopped = "budget spent"
            break
        evaluate(child, rest)
        child["status"] = "accepted"
        pool.append(child)
        audit.write("accept", candidate=child["id"], parent=parent["id"],
                    scores=child["scores"])
        say(f"{child['id']}: accepted (mean pass rate "
            f"{sum(child['scores'].values()) / len(case_ids):.2f})")

    return _summarize(pool, rejected, case_ids, by_id, seed_cand, stopped,
                      used, budget, proposals, seed, target_label, audit)


def _mean(c: Dict[str, Any], case_ids: Sequence[str]) -> float:
    return round(sum(c["scores"][k] for k in case_ids) / len(case_ids), 4)


def _summarize(pool, rejected, case_ids, by_id, seed_cand, stopped, used,
               budget, proposals, seed, target_label, audit) -> Dict[str, Any]:
    def regressions(c):
        return sum(1 for k in case_ids if c["scores"][k] < seed_cand["scores"][k])

    # The best candidate regresses no case against the current prompt (the
    # current prompt itself always qualifies); among those, the highest mean
    # pass rate, then the earliest (the smaller change).
    safe = [c for c in pool if regressions(c) == 0]
    best = sorted(safe, key=lambda c: (-_mean(c, case_ids), int(c["id"][1:])))[0]
    per_case = []
    for k in case_ids:
        b, a = seed_cand["scores"][k], best["scores"][k]
        status = ("fixed" if b < 1.0 <= a else "improved" if a > b else
                  "regressed" if a < b else "unchanged")
        per_case.append({"case_id": k, "name": by_id[k]["name"],
                         "before": seed_cand["passed"][k], "after": best["passed"][k],
                         "before_rate": b, "after_rate": a, "status": status})
    diff = "".join(difflib.unified_diff(
        seed_cand["prompt"].splitlines(keepends=True),
        best["prompt"].splitlines(keepends=True),
        fromfile="prompt (current)", tofile=f"prompt ({best['id']})"))
    front = pareto_front(pool, case_ids)
    improved = any(p["status"] in ("fixed", "improved") for p in per_case)
    regressed = any(p["status"] == "regressed" for p in per_case)
    all_passed_before = all(seed_cand["scores"][k] >= 1.0 for k in case_ids)
    outcome = ("improved" if improved and not regressed else
               "nothing to fix" if all_passed_before else "no improvement")
    audit.write("stop", search="prompt", reason=stopped, best=best["id"],
                rollouts_used=used, outcome=outcome)

    def public(c):
        out = {k: c[k] for k in ("id", "parent", "origin", "prompt_sha256", "edits",
                                 "rationale", "passed")}
        out["mean_pass_rate"] = _mean(c, case_ids) if len(c["scores"]) == len(case_ids) else None
        out["status"] = c.get("status", "seed" if c["origin"] == "seed" else "accepted")
        if c.get("reason"):
            out["reason"] = c["reason"]
        return out

    return {
        "target": target_label, "seed": seed,
        "cases": len(case_ids),
        "budget": {"unit": "rollouts", "limit": budget, "used": used},
        "proposals": proposals, "stopped": stopped, "outcome": outcome,
        "candidates": [public(c) for c in sorted(pool + rejected, key=lambda c: int(c["id"][1:]))],
        "pareto_front": [c["id"] for c in front],
        "best": best["id"], "best_prompt": best["prompt"],
        "current_mean_pass_rate": _mean(seed_cand, case_ids),
        "best_mean_pass_rate": _mean(best, case_ids),
        "diff": diff, "per_case": per_case,
    }
