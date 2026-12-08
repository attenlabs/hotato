"""``hotato prove --ab``: the same pinned calls replayed against two agent
versions, and the pass-rate difference with a confidence interval.

One suite = the pinned contracts under a directory, each replayed once as
pinned and, with ``variants``, as N caller-timing variants
(:mod:`hotato.variants`). Both agents hear exactly the same caller audio (the
variant seed comes from the contract id), so every trial is a pair: did A hold
it, did B hold it.

What is reported (no model, no blended score):

* pass rate of A and of B over the trials both could be scored on;
* the difference B - A with a Newcombe hybrid-score interval (two independent
  Wilson intervals combined; a standard-library calculation);
* the discordant pairs (only A held, only B held) with the exact two-sided
  McNemar p-value, because the trials are paired;
* a one-word verdict: ``b_better`` or ``b_worse`` only when the interval
  excludes zero, else ``no_difference_detected``. A small suite rarely
  excludes zero; the report says how many trials it had.

Exit codes: 0 by default (it measures); ``--fail-on-worse`` exits 1 when B is
worse with the interval excluding zero; 2 for unusable input.
"""

from __future__ import annotations

import math
import os
from statistics import NormalDist
from typing import Any, Dict, List, Optional, Tuple

__all__ = [
    "KIND", "VERSION", "wilson", "newcombe_diff", "mcnemar_exact",
    "compare_trials", "collect_trials", "run_ab", "render_text", "render_md",
]

KIND = "hotato.ab"
VERSION = 1

VERDICTS = ("b_better", "b_worse", "no_difference_detected", "no_trials")


def _z(confidence: float) -> float:
    if not 0.5 <= confidence < 1:
        raise ValueError("--confidence must be at least 0.5 and below 1 (for example 0.95)")
    return NormalDist().inv_cdf(0.5 + confidence / 2)


def wilson(k: int, n: int, z: float = 1.959964) -> Tuple[float, float]:
    """The Wilson score interval for k successes in n trials."""
    if n <= 0:
        return (0.0, 1.0)
    p = k / n
    d = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / d
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (max(0.0, centre - half), min(1.0, centre + half))


def newcombe_diff(ka: int, na: int, kb: int, nb: int,
                  z: float = 1.959964) -> Tuple[float, float, float]:
    """(difference pB - pA, low, high): Newcombe's hybrid score interval."""
    pa, pb = ka / na, kb / nb
    la, ua = wilson(ka, na, z)
    lb, ub = wilson(kb, nb, z)
    d = pb - pa
    lo = d - math.sqrt((pb - lb) ** 2 + (ua - pa) ** 2)
    hi = d + math.sqrt((ub - pb) ** 2 + (pa - la) ** 2)
    return d, max(-1.0, lo), min(1.0, hi)


def mcnemar_exact(only_a: int, only_b: int) -> float:
    """Exact two-sided McNemar p-value from the discordant pair counts."""
    n = only_a + only_b
    if n == 0:
        return 1.0
    k = min(only_a, only_b)
    tail = sum(math.comb(n, i) for i in range(k + 1)) / 2 ** n
    return min(1.0, 2 * tail)


def compare_trials(a: Dict[str, Optional[bool]], b: Dict[str, Optional[bool]],
                   *, confidence: float = 0.95) -> Dict[str, Any]:
    """Pure: the A/B result from two ``{trial: held|None}`` maps (``None`` = the
    trial could not be scored). Only trials scored on BOTH sides count."""
    z = _z(confidence)
    keys = sorted(set(a) | set(b))
    both = [k for k in keys if a.get(k) is not None and b.get(k) is not None]
    excluded = [k for k in keys if k not in both]
    ka = sum(1 for k in both if a[k])
    kb = sum(1 for k in both if b[k])
    n = len(both)
    only_a = sum(1 for k in both if a[k] and not b[k])
    only_b = sum(1 for k in both if b[k] and not a[k])
    out: Dict[str, Any] = {
        "trials": n, "excluded": excluded, "confidence": confidence,
        "a": {"held": ka, "rate": None}, "b": {"held": kb, "rate": None},
        "only_a_held": only_a, "only_b_held": only_b,
        "mcnemar_p": round(mcnemar_exact(only_a, only_b), 6),
        "difference": None, "interval": None, "verdict": "no_trials",
    }
    if n == 0:
        return out
    d, lo, hi = newcombe_diff(ka, n, kb, n, z)
    out["a"]["rate"] = round(ka / n, 4)
    out["b"]["rate"] = round(kb / n, 4)
    out["a"]["interval"] = [round(x, 4) for x in wilson(ka, n, z)]
    out["b"]["interval"] = [round(x, 4) for x in wilson(kb, n, z)]
    out["difference"] = round(d, 4)
    out["interval"] = [round(lo, 4), round(hi, 4)]
    out["verdict"] = ("b_better" if lo > 0 else "b_worse" if hi < 0
                      else "no_difference_detected")
    return out


def collect_trials(contracts: str, replay: Dict[str, Any], variants: int = 0,
                   seed: Optional[int] = None) -> Dict[str, Optional[bool]]:
    """Replay every pinned contract (and ``variants`` variants of each) against
    ``replay["target"]``; return ``{trial id: held, or None if not scorable}``."""
    from . import contract as _contract
    from . import variants as _variants

    trials: Dict[str, Optional[bool]] = {}
    res = _contract.verify_contracts(contracts, replay=replay)
    for r in res["results"]:
        if r.get("scorable") is False:
            trials[f"{r['id']}/pinned"] = None
        else:
            trials[f"{r['id']}/pinned"] = bool(r["passed"])
    if variants:
        vres = _variants.run_variants(contracts, replay, variants, seed=seed)
        for row in vres["variants"]:
            scored = row.get("scored", True)
            trials[f"{row['contract']}/{row['id']}"] = bool(row["held"]) if scored else None
    return trials


def _replay_opts(target: str, out_dir: str, pace: Optional[str],
                 allow_remote: bool) -> Dict[str, Any]:
    from . import replay as _replay

    return {
        "target": _replay.parse_target(target, allow_remote=allow_remote),
        "out_dir": out_dir, "seed": None,
        "frame_ms": _replay.DEFAULT_FRAME_MS,
        "pace": pace or "lockstep", "timeout": _replay.DEFAULT_TIMEOUT_SEC,
    }


def run_ab(contracts: str, agent_a: str, agent_b: str, *, variants: int = 0,
           seed: Optional[int] = None, confidence: float = 0.95,
           out_dir: str = "hotato-ab", pace: Optional[str] = None,
           allow_remote: bool = False) -> Dict[str, Any]:
    """Run the suite against both agents and return the ``hotato.ab`` result.
    Raises ``ValueError`` (CLI exit 2) for an unusable input, before any run."""
    if variants < 0:
        raise ValueError("--variants must be 0 or more")
    _z(confidence)
    if not os.path.isdir(contracts):
        raise ValueError(f"--contracts {contracts!r} is not a directory of pinned contracts")
    ra = _replay_opts(agent_a, os.path.join(out_dir, "replay-a"), pace, allow_remote)
    rb = _replay_opts(agent_b, os.path.join(out_dir, "replay-b"), pace, allow_remote)
    ta = collect_trials(contracts, ra, variants, seed)
    tb = collect_trials(contracts, rb, variants, seed)
    res = compare_trials(ta, tb, confidence=confidence)
    res.update({
        "kind": KIND, "version": VERSION,
        "agent_a": ra["target"]["display"], "agent_b": rb["target"]["display"],
        "variants_per_contract": variants,
        "trial_results": [{"trial": k, "a": ta.get(k), "b": tb.get(k)}
                          for k in sorted(set(ta) | set(tb))],
        "note": ("the same pinned calls (and the same caller variants) were "
                 "replayed against both agents; B - A is the pass-rate "
                 "difference, the interval is Newcombe's hybrid score "
                 "interval, mcnemar_p the exact paired test. "
                 "no_difference_detected is not proof of equality."),
    })
    return res


def _pct(x: Optional[float]) -> str:
    return "n/a" if x is None else f"{100 * x:.1f}%"


def render_text(res: Dict[str, Any]) -> str:
    c = int(round(res["confidence"] * 100))
    lines = [f"hotato prove --ab: A {res['agent_a']}  vs  B {res['agent_b']}"]
    if not res["trials"]:
        lines.append("no trial could be scored on both agents: nothing to compare.")
        return "\n".join(lines) + "\n"
    a, b = res["a"], res["b"]
    n = res["trials"]
    lines.append(f"  A held {a['held']} of {n} ({_pct(a['rate'])})")
    lines.append(f"  B held {b['held']} of {n} ({_pct(b['rate'])})")
    lo, hi = res["interval"]
    lines.append(f"  B - A = {100 * res['difference']:+.1f} points  "
                 f"({c}% interval {100 * lo:+.1f} to {100 * hi:+.1f})")
    lines.append(f"  only A held: {res['only_a_held']}   only B held: "
                 f"{res['only_b_held']}   McNemar p = {res['mcnemar_p']}")
    verdict = {
        "b_better": "B is better: the interval is above zero.",
        "b_worse": "B is worse: the interval is below zero.",
        "no_difference_detected": ("no difference detected: the interval "
                                   "includes zero (not proof the agents are equal)."),
    }[res["verdict"]]
    lines.append(f"  {verdict}")
    if res["excluded"]:
        lines.append(f"  {len(res['excluded'])} trial(s) could not be scored on both agents and are left out.")
    return "\n".join(lines) + "\n"


def render_md(res: Dict[str, Any]) -> str:
    c = int(round(res["confidence"] * 100))
    out: List[str] = [f"# A/B: {res['agent_a']} vs {res['agent_b']}", ""]
    if not res["trials"]:
        return "\n".join(out + ["No trial could be scored on both agents.", ""])
    lo, hi = res["interval"]
    out += [
        f"Verdict: **{res['verdict']}**", "",
        "| | held | rate |", "|---|---|---|",
        f"| A | {res['a']['held']} of {res['trials']} | {_pct(res['a']['rate'])} |",
        f"| B | {res['b']['held']} of {res['trials']} | {_pct(res['b']['rate'])} |", "",
        f"B - A = {100 * res['difference']:+.1f} points, {c}% interval "
        f"{100 * lo:+.1f} to {100 * hi:+.1f}. Only A held: {res['only_a_held']}; "
        f"only B held: {res['only_b_held']}; McNemar p = {res['mcnemar_p']}.", "",
        res["note"], "",
    ]
    return "\n".join(out)
