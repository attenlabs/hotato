"""Evaluators: the catalogue of what hotato measures and checks, the per-project
settings (on or off, a pass/fail rule for each metric) and the results the call
and case pages show.

Nothing here measures anything new. A metric evaluator reads a number the
scorer or the runner already stored (a call's incidents and timeline, a
simulated case's metrics); a check evaluator groups the verdicts a run already
recorded; an assertion kind, assertion pack or rubric pack names what the CLI
runs over a transcript or trace (``hotato assert run``, ``hotato rubric run``).
A result is computed from stored data on every page view, so a changed
threshold applies to every call at once and never rewrites a stored result.
"""

from __future__ import annotations

import functools
import math
import operator
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session as DbSession

from . import db as m
from . import timing, turns
from .simcases import JUDGED_BY_MODEL, REPLIED

OPS = {"<=": operator.le, "<": operator.lt, ">=": operator.ge, ">": operator.gt,
       "==": operator.eq}
GROUPS = (("timing", "Timing metrics"), ("calls", "Call metrics"),
          ("checks", "Run checks"), ("assert_packs", "Assertion packs"),
          ("assert_kinds", "Assertion kinds"), ("rubric_packs", "Rubric packs"))
# Where a result shows: on production calls, on simulated test cases, or in the
# CLI only (it needs a transcript or trace the console does not hold).
APPLIES_LABELS = {"call": "Calls", "case": "Test runs", "cli": "CLI"}


def _metric(key, label, group, unit, applies, desc, op="<=", threshold=None, enabled=True,
            show=None, measured_only=False, glossary=None):
    """``show``: the metric key whose value is displayed when it differs from
    the one the rule is judged on. ``measured_only``: never judged (a saved
    threshold is ignored), so it cannot give a second verdict on a fault."""
    out = {"key": key, "label": label, "group": group, "type": "metric", "unit": unit,
           "applies": applies, "description": desc, "op": op, "threshold": threshold,
           "enabled": enabled}
    if show:
        out["show"] = show
    if measured_only:
        out["measured_only"] = True
    if glossary:  # the timing.GLOSSARY entry: the panel's tooltip and "?" link
        out["glossary"] = glossary
    return out


# Production calls: the four faults and reply time, read from the call's timing
# block (timing.py), the one source every page uses. Default rules are the
# CLI's own bars, so a call passes here exactly when `hotato check` finds no
# critical incident of that fault on the same recording.
TIMING_METRICS = (
    _metric("reply_p50_s", "Reply time P50", "timing", "s", ("call",),
            timing.GLOSSARY["reply_p50"]["definition"], glossary="reply_p50"),
    _metric("reply_p95_s", "Reply time P95", "timing", "s", ("call",),
            timing.GLOSSARY["reply_p95"]["definition"], glossary="reply_p95"),
    # Slow reply: judged on the CLI's latency spikes (timing.slow_reply_count),
    # showing the page's slowest reply, so the panel, the fact rows and
    # `hotato check` give one verdict and one number.
    _metric("slow_reply_count", "Slow reply", "timing", "", ("call",),
            timing.GLOSSARY["slow_reply"]["definition"], threshold=0.0,
            show="slowest_reply_s", glossary="slow_reply"),
    # The slowest reply as a figure (the same number the slow-reply row shows),
    # never a verdict of its own. The key stays for saved settings.
    _metric("reply_max_s", "Reply time: max", "timing", "s", ("call",),
            timing.GLOSSARY["reply_max"]["definition"], measured_only=True,
            glossary="reply_max"),
    _metric("talk_over_max_s", "Talk-over: longest", "timing", "s", ("call",),
            timing.GLOSSARY["talk_over"]["definition"],
            threshold=timing.TALK_OVER_CRITICAL_S, glossary="talk_over"),
    _metric("missed_interruption_max_s", "Missed interruption: longest", "timing", "s",
            ("call",), timing.GLOSSARY["missed_interruption"]["definition"],
            threshold=timing.TALK_OVER_CRITICAL_S, glossary="missed_interruption"),
    _metric("dead_air_longest_s", "Dead air: longest", "timing", "s", ("call",),
            timing.GLOSSARY["dead_air"]["definition"], op="<", threshold=timing.DEAD_AIR_S,
            glossary="dead_air"),
    _metric("talk_over_rate", "Talk-over rate", "timing", "s/min", ("call",),
            timing.GLOSSARY["talk_over_rate"]["definition"], glossary="talk_over_rate"),
)

# The keys prompt2tests mirrors (_METRIC_KEYS): a generated suite may name them.
METRICS = (
    # On a call, the talk-over fault's seconds (timing.py); on a simulated case,
    # the case's measured both-talking seconds.
    _metric("talk_over_s", "Talk-over", "timing", "s", ("call", "case"),
            "Seconds of talk-over: on a call, the seconds the agent spoke over a caller "
            "who had the floor; on a simulated case, seconds both voices were active."),
    _metric("longest_silence_s", "Longest silence", "timing", "s", ("case",),
            "The longest stretch with neither voice active.", threshold=turns.DEAD_AIR_S),
    _metric("reply_latency_mean_ms", "Mean reply latency (simulated)", "timing", "ms",
            ("case",), "Mean measured round trip from a scripted caller turn to the agent's "
                       "reply, in a simulated run."),
    _metric("reply_latency_max_ms", "Slowest reply latency (simulated)", "timing", "ms",
            ("case",), "The slowest measured round trip of a simulated run."),
    _metric("duration_s", "Call length", "timing", "s", ("call", "case"),
            "Length of the call."),
    _metric("critical_count", "Critical incidents", "calls", "", ("call",),
            "Critical talk-over, missed interruption or dead-air moments the scanner found.",
            threshold=0.0),
    _metric("incident_count", "Incidents", "calls", "", ("call", "case"),
            "Every candidate moment the scanner found, any severity."),
    # Retired: the 0-100 stability score only repeated the critical-incident
    # verdict. Off by default and never given a value, so it shows no result;
    # the key stays while prompt2tests still lists it.
    _metric("score", "Stability score (retired)", "calls", "", ("call",),
            "Retired: use Critical incidents.", op=">=", enabled=False),
    _metric("tool_calls", "Tool calls", "calls", "", ("case",),
            "Tool calls the agent target reported.", op=">="),
)
RETIRED = ("score",)

CHECKS = (
    {"key": "check:turn_taking", "label": "Turn-taking verdict", "match": turns.CRITERION + ":",
     "description": "Whether the agent yielded, held or re-prompted as the persona expects, "
                    "measured on the recording."},
    {"key": "check:replied", "label": "Agent replied", "match": REPLIED,
     "description": "Every scripted caller turn got a reply."},
    {"key": "check:tool_call", "label": "Expected tool calls", "match": "tool_call:",
     "description": "Each tool call a scenario expects was reported by the target, "
                    "with the expected arguments."},
    {"key": "check:judged", "label": "Expected outcome and must-not lines",
     "match": ("expected outcome:", "must not:"),
     "description": "A scenario's plain-language lines; " + JUDGED_BY_MODEL + "."},
)


def catalogue() -> List[Dict[str, Any]]:
    """Every evaluator, in page order, with its default setting."""
    return [dict(e) for e in _catalogue()]


@functools.lru_cache(maxsize=1)
def _catalogue() -> tuple:
    from .. import assert_, assert_packs, rubric
    out = [dict(e) for e in TIMING_METRICS + METRICS]
    for c in CHECKS:
        out.append({"key": c["key"], "label": c["label"], "group": "checks", "type": "check",
                    "applies": ("case",), "description": c["description"], "match": c["match"],
                    "enabled": True, "op": None, "threshold": None, "unit": ""})
    for p in assert_packs.list_entries():
        out.append({"key": f"assert_pack:{p['name']}", "label": p.get("title") or p["name"],
                    "group": "assert_packs", "type": "check", "applies": ("case", "cli"),
                    "description": p.get("description") or "", "match": f"{p['name']}:",
                    "enabled": True, "op": None, "threshold": None, "unit": "",
                    "kinds": p.get("kinds") or [],
                    "cli": f"hotato assert run --pack {p['name']} --transcript call.json"})
    for k in assert_.KINDS:
        out.append({"key": f"assert_kind:{k}", "label": k.replace("_", " "),
                    "group": "assert_kinds", "type": "cli", "applies": ("cli",),
                    "description": "A deterministic assertion kind of assertions.yaml.",
                    "enabled": True, "op": None, "threshold": None, "unit": "",
                    "cli": "hotato assert run --assertions assertions.yaml "
                           "--transcript call.json"})
    for p in rubric.rubric_pack_entries():
        out.append({"key": f"rubric_pack:{p['name']}", "label": p.get("title") or p["name"],
                    "group": "rubric_packs", "type": "cli", "applies": ("cli",),
                    "description": p.get("description") or "", "enabled": False,
                    "op": None, "threshold": None, "unit": "",
                    "cli": f"hotato rubric run --pack {p['name']} --transcript call.json"})
    return tuple(out)


def by_key() -> Dict[str, Dict[str, Any]]:
    return {e["key"]: e for e in catalogue()}


# ------------------------------------------------------------------ settings

def _carry_retired(saved: Dict[str, Any]) -> Dict[str, Any]:
    """Saved settings of metrics whose call scope moved to another key: a call
    threshold saved on longest_silence_s (now a case metric; on a call the
    measure is the dead air, dead_air_longest_s) judges dead_air_longest_s,
    unless that key has a threshold of its own saved."""
    old = saved.get("longest_silence_s")
    if not isinstance(old, dict) or old.get("threshold") is None:
        return saved
    new = saved.get("dead_air_longest_s")
    if isinstance(new, dict) and "threshold" in new:
        return saved
    carried = {"threshold": old["threshold"], "enabled": bool(old.get("enabled", True))}
    if old.get("op") in OPS:
        carried["op"] = old["op"]
    return dict(saved, dead_air_longest_s=dict(new or {}, **carried))


def settings(db: DbSession, project_id: str) -> List[Dict[str, Any]]:
    """The catalogue with the project's saved settings applied."""
    row = db.get(m.ProjectEvaluators, project_id)
    saved = row.config if row is not None and isinstance(row.config, dict) else {}
    out = []
    saved = _carry_retired(saved)
    for e in catalogue():
        s = saved.get(e["key"]) or {}
        e = dict(e, enabled=bool(s.get("enabled", e["enabled"])))
        if e["type"] == "metric":
            if s.get("op") in OPS:
                e["op"] = s["op"]
            if "threshold" in s:
                e["threshold"] = s["threshold"]
        out.append(e)
    return out


class FormError(ValueError):
    """An evaluator form field is invalid; the message names it."""


def parse_form(form) -> Dict[str, Dict[str, Any]]:
    """The evaluator form as the saved config: every evaluator's on/off box,
    and each metric's operator and threshold (blank = no threshold)."""
    out: Dict[str, Dict[str, Any]] = {}
    for e in catalogue():
        k = e["key"]
        s: Dict[str, Any] = {"enabled": bool(form.get(f"on:{k}"))}
        if e["type"] == "metric":
            op = str(form.get(f"op:{k}") or e["op"])
            if op not in OPS:
                raise FormError(f"{e['label']}: pick an operator from the list.")
            raw = str(form.get(f"th:{k}") or "").strip()
            try:
                th = float(raw) if raw else None
                if th is not None and not math.isfinite(th):
                    raise ValueError(raw)
            except ValueError:
                raise FormError(f"{e['label']}: the threshold is a number.") from None
            s.update(op=op, threshold=th)
        out[k] = s
    return out


def save(db: DbSession, project_id: str, config: Dict[str, Any], user_id: str) -> None:
    row = db.get(m.ProjectEvaluators, project_id)
    if row is None:
        row = m.ProjectEvaluators(project_id=project_id, config=config)
        db.add(row)
    row.config, row.updated_at, row.updated_by = config, m.utcnow(), user_id


# ------------------------------------------------------------------- results

def _spans_total(tl: Dict[str, Any], key: str) -> Optional[float]:
    spans = tl.get(key)
    if not isinstance(spans, list):
        return None
    return round(sum(float(b) - float(a) for a, b in spans), 3)


def _slowest(t: Dict[str, Any]) -> Optional[float]:
    v = t.get("slowest_reply_s")
    return t.get("reply_max_s") if v is None else v


def call_metrics(call: m.Call) -> Dict[str, Any]:
    """The metric values a production call carries, all from its timing block
    (measured on the recording, or recomputed from stored incidents)."""
    incs = [i for i in call.incidents or [] if isinstance(i, dict)]
    t = timing.call_timing(call)
    return {"duration_s": call.duration_s,
            "incident_count": len(incs),
            "critical_count": sum(1 for i in incs if i.get("severity") == "critical"),
            # the page's slowest reply (a reply that is a scanner gap reads it)
            "reply_max_s": _slowest(t), "slowest_reply_s": _slowest(t),
            "slow_reply_count": t.get("slow_reply_count"),
            **{k: t.get(k) for k in ("reply_p50_s", "reply_p95_s",
                                     "talk_over_s", "talk_over_max_s", "talk_over_rate",
                                     "missed_interruption_max_s", "dead_air_longest_s")}}


def case_metrics(sim_case: Optional[m.SimCase]) -> Dict[str, Any]:
    """The metric values a simulated case carries."""
    if sim_case is None:
        return {}
    mt = sim_case.metrics if isinstance(sim_case.metrics, dict) else {}
    tl = sim_case.timeline if isinstance(sim_case.timeline, dict) else {}
    talk = mt.get("talk_over_seconds")
    if talk is None:
        talk = _spans_total(tl, "talkover_spans")
    return {"duration_s": mt.get("call_seconds"), "talk_over_s": talk,
            "longest_silence_s": mt.get("longest_silence_seconds"),
            "reply_latency_mean_ms": mt.get("reply_latency_mean_ms"),
            "reply_latency_max_ms": mt.get("reply_latency_max_ms"),
            "incident_count": mt.get("candidate_moments"),
            "tool_calls": mt.get("tool_calls")}


def _matches(criterion: str, match) -> bool:
    keys = match if isinstance(match, tuple) else (match,)
    return any(criterion == k or (k.endswith(":") and criterion.startswith(k)) for k in keys)


def evaluate(evals: List[Dict[str, Any]], applies: str, metrics: Dict[str, Any],
             verdicts: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    """The enabled evaluators' results for one call (``applies`` "call") or
    case ("case"). A metric with no stored value is left out; a metric with no
    threshold reads "measured". A check reads fail when any of its verdicts
    failed, pass when one passed and none failed, else unknown."""
    out = []
    for e in evals:
        if not e["enabled"] or applies not in e["applies"]:
            continue
        if e["type"] == "metric":
            v = metrics.get(e["key"])
            if v is None or isinstance(v, bool):
                continue
            th = None if e.get("measured_only") else e["threshold"]
            verdict = "measured" if th is None else (
                "pass" if OPS[e["op"]](float(v), float(th)) else "fail")
            shown, unit, detail = v, e["unit"], ""
            if e.get("show"):
                sv = metrics.get(e["show"])
                if sv is not None:
                    shown, unit = sv, "s"
                    n = int(v)
                    detail = f"{n} slow {'reply' if n == 1 else 'replies'}"
                    if n == 0 and float(sv) >= timing.DEAD_AIR_S:
                        # the slowest wait is a dead air, which is not a slow reply
                        detail += f" ({float(sv):.2f} s wait counted as dead air)"
            g = timing.GLOSSARY.get(e.get("glossary") or "")
            out.append({"key": e["key"], "label": e["label"], "value": shown, "unit": unit,
                        "rule": None if th is None else f"{e['op']} {th:g}",
                        "verdict": verdict, "detail": detail,
                        "glossary": e.get("glossary") if g else None,
                        "definition": g["definition"] if g else ""})
        elif e["type"] == "check" and verdicts:
            hits = [v for v in verdicts if _matches(str(v.get("criterion") or ""), e["match"])]
            if not hits:
                continue
            n = {k: sum(1 for v in hits if v.get("verdict") == k) for k in ("pass", "fail")}
            verdict = "fail" if n["fail"] else ("pass" if n["pass"] else "unknown")
            parts = [f"{n['pass']} pass", f"{n['fail']} fail"]
            if len(hits) - n["pass"] - n["fail"]:
                parts.append(f"{len(hits) - n['pass'] - n['fail']} not judged here")
            out.append({"key": e["key"], "label": e["label"], "value": None, "unit": "",
                        "rule": None, "verdict": verdict, "detail": ", ".join(parts)})
    return out


def failing(results: List[Dict[str, Any]]) -> List[str]:
    """The keys of the results that failed."""
    return [r["key"] for r in results if r["verdict"] == "fail"]


def case_verdicts(case: m.TestCaseRow) -> List[Dict[str, Any]]:
    runs = case.runs if isinstance(case.runs, list) else []
    return [v for r in runs if isinstance(r, dict) for v in (r.get("verdicts") or [])
            if isinstance(v, dict)]


def for_call(db: DbSession, project_id: str, call: m.Call) -> List[Dict[str, Any]]:
    return evaluate(settings(db, project_id), "call", call_metrics(call))


def for_case(db: DbSession, project_id: str, case: m.TestCaseRow,
             sim_case: Optional[m.SimCase]) -> List[Dict[str, Any]]:
    return evaluate(settings(db, project_id), "case", case_metrics(sim_case),
                    case_verdicts(case))
