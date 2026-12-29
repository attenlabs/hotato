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
import re
from statistics import NormalDist
from typing import Any, Dict, List, Optional, Sequence, Tuple

__all__ = [
    "KIND", "VERSION", "wilson", "newcombe_diff", "mcnemar_exact",
    "compare_trials", "collect_trials", "run_ab", "render_text", "render_md",
]

KIND = "hotato.ab"
VERSION = 1

VERDICTS = ("b_better", "b_worse", "no_difference_detected", "no_trials", "not_judged")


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
    if excluded and not _still_wins(out["verdict"], a, b, keys, z):
        out["verdict"] = "not_judged"
    return out


def _still_wins(verdict: str, a: Dict[str, Optional[bool]], b: Dict[str, Optional[bool]],
                keys: Sequence[str], z: float) -> bool:
    """True when the winner still wins with every missing result counted against it."""
    if verdict not in ("b_better", "b_worse"):
        return False
    better = verdict == "b_better"
    ka = sum(better if a.get(k) is None else bool(a[k]) for k in keys)
    kb = sum((not better) if b.get(k) is None else bool(b[k]) for k in keys)
    _, lo, hi = newcombe_diff(ka, len(keys), kb, len(keys), z)
    return lo > 0 if better else hi < 0


# Caller checksum, saved expectation and altered-pin flag, for A/B only. A variant
# has its own expectation and those of every pin with its id.
_Inputs = Dict[str, Tuple[Optional[str], Any, Any]]


def collect_trials(contracts: str, replay: Dict[str, Any], variants: int = 0,
                   seed: Optional[int] = None, noise: Optional[Sequence[str]] = None,
                   pinned: Optional[List[dict]] = None, issues=None,
                   inputs: Optional[_Inputs] = None) -> Dict[str, Optional[bool]]:
    """Replay every pinned contract (and ``variants`` variants of each) against
    ``replay["target"]``; return ``{trial id: held, or None if not scorable}``.
    ``pinned`` collects measurements; ``inputs`` collects pairing evidence."""
    from . import contract as _contract
    from . import variants as _variants
    from .replay_hosted import HOSTED_KINDS

    hosted = replay["target"].get("kind") in HOSTED_KINDS
    trials: Dict[str, Optional[bool]] = {}

    def key(name: str) -> str:
        # Two contracts may share an id: each keeps its own trial.
        n, unique = 1, name
        while unique in trials:
            n += 1
            unique = f"{name}#{n}"
        return unique

    res = _contract.verify_contracts(contracts, replay=replay)
    for r in res["results"]:
        trial = key(f"{r['id']}/pinned")
        if inputs is not None:
            inputs[trial] = ((r.get("replay") or {}).get("caller_pcm_sha256"),
                             r["expect"], r.get("authenticity") == "tampered")
        usable = r.get("scorable", True) and not r.get("signal_issue")
        trials[trial] = bool(r["passed"]) if usable else None
        if not usable and issues is not None and not (r.get("replay") or {}).get("error"):
            issues.add(_no_result(r))
        if pinned is not None:
            pinned.append({**_measured(r), "trial": trial, "held": trials[trial]})
    if variants:
        vres = _variants.run_variants(contracts, replay, variants, seed=seed, noise=noise)
        for row in vres["variants"]:
            # A hosted call that never completed may be the vendor's outage, so it
            # says nothing about the agent. A local agent that dies did fail.
            scored = row.get("scored", True) and not (row.get("replay_failed") and hosted)
            if not scored and issues is not None:
                issues.add("variant: " + row.get("signal_issue", "no scorable replay"))
            name = f"{row['contract']}/{row['id']}"
            trial = key(name)
            trials[trial] = bool(row["held"]) if scored else None
            if inputs is not None:
                # The built PCM is common to both agents, before speakerphone echo.
                pins = [(r["expect"], r.get("authenticity") == "tampered")
                        for r in res["results"] if r["id"] == row["contract"]]
                inputs[trial] = (row.get("caller_sha256"), (row.get("expect"), [e for e, _ in pins]),
                                 [altered for _, altered in pins])
    return trials


def _exclude_changed(ta, tb, a: _Inputs, b: _Inputs) -> List[str]:
    """Discard both results before the worst-case check, not just the denominator."""
    issues = set()
    for trial in a.keys() & b.keys():
        caller_a, expect_a, altered_a = a[trial]
        caller_b, expect_b, altered_b = b[trial]
        reasons = []
        if altered_a != altered_b:      # altered before both runs: the same test for both
            reasons.append("pair: the pin was altered between the two runs")
        if expect_a != expect_b:
            reasons.append("pair: the saved expectation changed")
        if caller_a and caller_b and caller_a != caller_b:
            reasons.append("pair: the caller audio changed")
        if reasons:
            ta[trial] = tb[trial] = None
            issues.update(reasons)
    return sorted(issues)


def _no_result(r: Dict[str, Any]) -> Optional[str]:
    """Why one replayed contract has no usable result, in fixed words that name
    nothing private; None when it has one."""
    if r.get("authenticity") == "tampered":
        return "the pin was altered"
    if r.get("signal_issue"):
        return r["signal_issue"]
    if r.get("scorable") is False:
        failed = str(r.get("not_scorable_reason") or "").startswith("replay failed")
        if "not talking at the caller onset" in (r.get("not_scorable_reason") or ""):
            return "agent not talking at the caller onset"
        return "the replay failed" if failed else "the call could not be scored"
    if not r.get("verdict_eligible", True):
        return "the score was refused"
    if (r.get("assertions") or {}).get("exit_code") == 2:
        return "a check saved with it could not be decided"
    return None


def _measured(r: Dict[str, Any]) -> Dict[str, Any]:
    """The result and timings of one replayed contract, for the before/after
    view only: the pass rates above keep their own rule. ``passed`` is None, and
    ``no_result`` says why, when nothing usable was measured. A check saved in
    the contract that fails makes it not passed."""
    m, why = r["measurement"], _no_result(r)
    checks = None
    if r.get("assertions"):
        undecided = r["assertions"]["summary"]["deterministic"]["inconclusive"]
        checks = ("fail" if r["assertions"]["exit_code"] == 1
                  else "not decided" if undecided else "pass")
    return {
        "trial": f"{r['id']}/pinned",
        "expect": r["expect"],
        "passed": None if why else bool(r["passed"]) and checks != "fail",
        "no_result": why,
        "other_checks": None if why else checks,
        "did_yield": None if why else m["did_yield"],
        "seconds_to_yield": None if why else m["seconds_to_yield"],
        "talk_over_sec": None if why else m["talk_over_sec"],
        "caller_pcm_sha256": (r.get("replay") or {}).get("caller_pcm_sha256"),
    }


def _pair_pinned(a: List[dict], b: List[dict]) -> List[Dict[str, Any]]:
    """Both agents ran the same contracts in the same order, so calls pair by
    position: two contracts that share an id stay two calls. Nothing is paired
    when the contracts changed between the two runs."""
    if [(r["trial"], r["expect"]) for r in a] != [(r["trial"], r["expect"]) for r in b]:
        return []
    out = []
    for ra, rb in zip(a, b):
        heard = [r["caller_pcm_sha256"] for r in (ra, rb)]
        out.append({
            "trial": ra["trial"], "expect": ra["expect"],
            "same_caller_audio": heard[0] == heard[1] if all(heard) else None,
            **{side: {k: v for k, v in r.items() if k not in ("trial", "expect", "caller_pcm_sha256")}
               for side, r in (("a", ra), ("b", rb))},
        })
    return out


def _replay_opts(target: str, out_dir: str, pace: Optional[str],
                 allow_remote: bool, max_calls: Optional[int] = None) -> Dict[str, Any]:
    from . import replay as _replay

    return {
        "target": _replay.parse_target(target, allow_remote=allow_remote),
        "out_dir": out_dir, "seed": None,
        "frame_ms": _replay.DEFAULT_FRAME_MS,
        "pace": pace or "lockstep", "timeout": None,
        "max_calls": max_calls,
    }


_LABEL_MAX = 72


def _shorten(text: str) -> str:
    """Keep the head and the tail (where a version flag usually sits)."""
    if len(text) <= _LABEL_MAX:
        return text
    keep = _LABEL_MAX - 3
    head = keep // 3
    return text[:head] + "..." + text[len(text) - (keep - head):]


# A label goes into ab.json, ab.md and CI comments, so it shows only the words
# where the two commands differ (shared words, where a key usually sits, never
# appear), and a differing word that looks like a credential is masked.
_SECRET_PARTS = {"key", "apikey", "token", "secret", "password", "passwd", "pwd", "pass",
                 "auth", "authorization", "credential", "credentials", "bearer", "cookie",
                 "sig", "signature", "private", "pw"}
_TOKEN_PREFIX = re.compile(r"^(sk-|sk_|pk_|rk_|ghp_|gho_|ghs_|github_pat_|xox[abpors]-|AKIA|hto_|eyJ)")
_MASK = "REDACTED"


_SECRET_ROOTS = ("pass", "pwd", "secret", "apikey", "credential")


def _names_a_secret(text: str) -> bool:
    low = text.lower()
    return any(r in low.replace("_", "").replace("-", "") for r in _SECRET_ROOTS) or \
        any(part in _SECRET_PARTS for part in re.split(r"[^a-z0-9]+", low) if part)


def _looks_secret(word: str) -> bool:
    if _TOKEN_PREFIX.match(word) or "://" in word or re.search(r"(?i)\b(bearer|basic)\s", word):
        return True
    parts = word.split("=")
    if len(parts) > 1 and any(_names_a_secret(p.lstrip("-")) for p in parts[:-1]):
        return True
    if ":" in word and _names_a_secret(word.split(":", 1)[0]):
        return True
    # a long mixed letters-and-digits run reads as a key, not a setting
    return bool(re.search(r"[A-Za-z0-9_\-]{20,}", word)) and bool(re.search(r"\d", word)) \
        and bool(re.search(r"[A-Za-z]", word)) and "/" not in word


def _diff_words(a: List[str], b: List[str]) -> Tuple[List[str], List[str]]:
    """The words of each command that the other lacks, each with the flag before
    it for context. A value after a flag that names a secret is masked."""
    import difflib

    def side(words: List[str], lo: int, hi: int) -> List[str]:
        out: List[str] = []
        # The name of an option only: "--token=KEY" or "-pKEY" holds its value.
        if lo > 0 and re.fullmatch(r"-[A-Za-z]|--[A-Za-z][A-Za-z0-9_-]*", words[lo - 1]) \
                and not _looks_secret(words[lo - 1]) and not words[lo].startswith("-"):
            out.append(words[lo - 1])
        for k in range(lo, hi):
            w = words[k]
            prev = words[k - 1] if k > 0 else ""
            is_value = prev.startswith("-") and not w.startswith("--")
            if prev.lower() in ("bearer", "basic") or (prev == "--" and k > 1 and _names_a_secret(words[k - 2])):
                out.append(_MASK)
                continue
            # a one-letter flag says nothing about its value: show only a short,
            # numeric or path-like value after it
            opaque = (is_value and re.fullmatch(r"-[A-Za-z]", prev) is not None
                      and len(w) > 6 and not re.fullmatch(r"[\d.]+", w) and "/" not in w
                      and "." not in w)
            secret_value = is_value and (_names_a_secret(prev) or opaque)
            out.append(_MASK if secret_value or _looks_secret(w) else w)
        return out

    da: List[str] = []
    db: List[str] = []
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if op != "equal":
            da += side(a, i1, i2) if i2 > i1 else []
            db += side(b, j1, j2) if j2 > j1 else []
    return da, db


def agent_labels(target_a: Dict[str, Any], target_b: Dict[str, Any]) -> Tuple[str, str]:
    """Labels that tell the two agent versions apart. A ``cmd:`` target's replay
    display is only its executable (``cmd:python``), the same for two versions of
    one agent, so each label adds the words where its command differs from the
    other's: ``cmd:python ... --v1`` against ``cmd:python ... --v2``."""
    import shlex

    if target_a.get("kind") != "cmd" or target_b.get("kind") != "cmd":
        return target_a["display"], target_b["display"]
    a, b = list(target_a["argv"]), list(target_b["argv"])
    da, db = _diff_words(a, b)

    def label(argv: List[str], diff: List[str], tag: str) -> str:
        base = "cmd:" + os.path.basename(argv[0])
        text = base + (" ... " + " ".join(shlex.quote(w) for w in diff) if diff else "")
        return _shorten(text) + ("" if diff and diff != [_MASK] * len(diff) else f" ({tag})")

    la, lb = label(a, da, "A"), label(b, db, "B")
    if la == lb:
        la, lb = la + " (A)", lb + " (B)"
    return la, lb


def run_ab(contracts: str, agent_a: str, agent_b: str, *, variants: int = 0,
           seed: Optional[int] = None, confidence: float = 0.95,
           out_dir: str = "hotato-ab", pace: Optional[str] = None,
           allow_remote: bool = False,
           max_calls: Optional[int] = None,
           noise: Optional[Sequence[str]] = None) -> Dict[str, Any]:
    """Run the suite against both agents and return the ``hotato.ab`` result.
    Raises ``ValueError`` (CLI exit 2) for an unusable input, before any run."""
    if variants < 0:
        raise ValueError("--variants must be 0 or more")
    if noise:
        from . import noise_scenes as _scenes
        noise = _scenes.parse(noise)
        if not variants:
            raise ValueError("--noise needs --variants N: scenes are applied to the variants")
    _z(confidence)
    if not os.path.isdir(contracts):
        raise ValueError(f"--contracts {contracts!r} is not a directory of pinned contracts")
    ra = _replay_opts(agent_a, os.path.join(out_dir, "replay-a"), pace, allow_remote, max_calls)
    rb = _replay_opts(agent_b, os.path.join(out_dir, "replay-b"), pace, allow_remote, max_calls)
    from .replay_hosted import reserve_calls
    from .variants import check_noise_target
    check_noise_target(noise, ra["target"])
    check_noise_target(noise, rb["target"])
    reserve_calls([ra, rb], contracts, variants)
    ra["compare_signals"] = rb["compare_signals"] = True
    pa: List[dict] = []
    pb: List[dict] = []
    ia: _Inputs = {}
    ib: _Inputs = {}
    issues_a, issues_b = set(), set()
    ta = collect_trials(contracts, ra, variants, seed, noise, pinned=pa, issues=issues_a, inputs=ia)
    tb = collect_trials(contracts, rb, variants, seed, noise, pinned=pb, issues=issues_b, inputs=ib)
    changed = _exclude_changed(ta, tb, ia, ib)
    for rows, trials in ((pa, ta), (pb, tb)):
        for row in rows:
            row["held"] = trials[row["trial"]]
    res = compare_trials(ta, tb, confidence=confidence)
    if issues_a or issues_b or changed:
        res["not_judged"] = [f"{side}: {why}" for side, issues in (("A", issues_a), ("B", issues_b))
                             for why in sorted(issues)] + changed
    a, b = ra["target"], rb["target"]
    if a["kind"] == b["kind"] == "cmd" and a["argv"] == b["argv"]:
        res["same_command"] = True
    label_a, label_b = agent_labels(a, b)
    res.update({
        "kind": KIND, "version": VERSION,
        "agent_a": label_a, "agent_b": label_b,
        "variants_per_contract": variants,
        **({"noise": list(noise)} if noise else {}),
        "trial_results": [{"trial": k, "a": ta.get(k), "b": tb.get(k)}
                          for k in sorted(set(ta) | set(tb))],
        "pinned": _pair_pinned(pa, pb),
        "note": ("only comparable trials scored on both agents count; B - A is the pass-rate "
                 "difference, the interval is Newcombe's hybrid score "
                 "interval, mcnemar_p the exact paired test. "
                 "no_difference_detected is not proof of equality."
                 + (" " + VARIANTS_NOTE if variants else "")),
    })
    return res


def _pct(x: Optional[float]) -> str:
    return "n/a" if x is None else f"{100 * x:.1f}%"


_ONE_CALL = "one call is too few to compare pass rates: pin more calls."
_SAME_COMMAND = "A and B use the same command."

#: The interval and the p-value count every trial as if it stood alone.
VARIANTS_NOTE = ("Variants of one call tend to pass or fail together, so the real uncertainty is larger "
                 "than this interval and p-value say: rely on many different calls, not on many variants.")


def _pinned_lines(res: Dict[str, Any]) -> List[str]:
    """What each agent did on the one pinned call. With more than one, the
    timings are in ab.json."""
    from .prove import measurement_line

    pinned = res.get("pinned") or []
    if len(pinned) != 1:
        return [f"pinned call {i}, {side.upper()}: no result: {pair[side]['no_result']}"
                for i, pair in enumerate(pinned, 1) for side in ("a", "b")
                if pair[side].get("no_result")]
    lines = []
    for side in ("a", "b"):
        one = pinned[0][side]
        said = f"no result: {one['no_result']}" if one["no_result"] else measurement_line(one)
        if one["other_checks"] in ("fail", "not decided"):
            said += ("; another check saved with it failed" if one["other_checks"] == "fail"
                     else "; another check saved with it could not be decided")
        lines.append(f"pinned call, {side.upper()}: {said}")
    return lines


def _timing_only(res: Dict[str, Any]) -> List[str]:
    """Say so when a pass rate counts a pinned call as held although either
    agent has no usable result for it, or this one failed another saved check."""
    counted = [p for p in res.get("pinned") or [] if p["trial"] not in res["excluded"]]
    sides = [(s, sum(1 for p in counted if p[s].get("held")
                     and (not p[s]["passed"] or p["a"]["passed"] is None or p["b"]["passed"] is None)))
             for s in ("a", "b")]
    odd = " and ".join(f"{n} for {s.upper()}" for s, n in sides if n)
    if not odd:
        return []
    return ["the pass rate looks at timing only. Pinned calls it counts as held although a usable "
            f"result is missing or another saved check failed: {odd}."]


def render_text(res: Dict[str, Any]) -> str:
    c = int(round(res["confidence"] * 100))
    lines = [f"hotato prove --ab: A {res['agent_a']}  vs  B {res['agent_b']}"]
    if res.get("same_command"):
        lines.append(_SAME_COMMAND)
    lines.extend("  Not judged: " + issue for issue in res.get("not_judged", [])
                 if ": variant:" in issue or issue.startswith("pair:"))
    if not res["trials"]:
        lines.append("no trial could be scored on both agents: nothing to compare.")
        lines += ["  " + x for x in _pinned_lines(res)]
        return "\n".join(lines) + "\n"
    a, b = res["a"], res["b"]
    n = res["trials"]
    lines.append(f"  A held {a['held']} of {n} ({_pct(a['rate'])})")
    lines.append(f"  B held {b['held']} of {n} ({_pct(b['rate'])})")
    lines += ["  " + x for x in _pinned_lines(res) + _timing_only(res)]
    lo, hi = res["interval"]
    lines.append(f"  B - A = {100 * res['difference']:+.1f} points  "
                 f"({c}% interval {100 * lo:+.1f} to {100 * hi:+.1f})")
    lines.append(f"  only A held: {res['only_a_held']}   only B held: "
                 f"{res['only_b_held']}   McNemar p = {res['mcnemar_p']}")
    verdict = {
        "not_judged": "No overall comparison: some trials were not judged.",
        "b_better": "B is better: the interval is above zero.",
        "b_worse": "B is worse: the interval is below zero.",
        "no_difference_detected": ("no difference detected: the interval "
                                   "includes zero (not proof the agents are equal)."),
    }[res["verdict"]]
    if n == 1 and res["verdict"] == "no_difference_detected":
        verdict = _ONE_CALL
    lines.append(f"  {verdict}")
    if res.get("variants_per_contract"):
        lines.append(f"  {VARIANTS_NOTE}")
    if res["excluded"]:
        lines.append(f"  {len(res['excluded'])} trial(s) could not be scored on both agents and are left out.")
    return "\n".join(lines) + "\n"


def render_md(res: Dict[str, Any]) -> str:
    c = int(round(res["confidence"] * 100))
    out: List[str] = [f"# A/B: {res['agent_a']} vs {res['agent_b']}", ""]
    if res.get("same_command"):
        out += [_SAME_COMMAND, ""]
    for issue in res.get("not_judged", []):
        out += ["Not judged: " + issue, ""]
    if not res["trials"]:
        return "\n".join(out + ["No trial could be scored on both agents.", *_pinned_lines(res), ""])
    lo, hi = res["interval"]
    out += [
        ("No overall comparison: some trials were not judged." if res["verdict"] == "not_judged"
         else f"Verdict: **{res['verdict']}**"), "",
        "| | held | rate |", "|---|---|---|",
        f"| A | {res['a']['held']} of {res['trials']} | {_pct(res['a']['rate'])} |",
        f"| B | {res['b']['held']} of {res['trials']} | {_pct(res['b']['rate'])} |", "",
        f"B - A = {100 * res['difference']:+.1f} points, {c}% interval "
        f"{100 * lo:+.1f} to {100 * hi:+.1f}. Only A held: {res['only_a_held']}; "
        f"only B held: {res['only_b_held']}; McNemar p = {res['mcnemar_p']}.", "",
        *([_ONE_CALL.capitalize(), ""] if res["trials"] == 1 else []),
        *[x for line in _timing_only(res) for x in (line[0].upper() + line[1:], "")],
        res["note"], "",
    ]
    return "\n".join(out)
