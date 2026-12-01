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
from . import turns
from .simcases import JUDGED_BY_MODEL, REPLIED

OPS = {"<=": operator.le, "<": operator.lt, ">=": operator.ge, ">": operator.gt,
       "==": operator.eq}
GROUPS = (("timing", "Timing metrics"), ("calls", "Call metrics"),
          ("checks", "Run checks"), ("assert_packs", "Assertion packs"),
          ("assert_kinds", "Assertion kinds"), ("rubric_packs", "Rubric packs"))
# Where a result shows: on production calls, on simulated test cases, or in the
# CLI only (it needs a transcript or trace the console does not hold).
APPLIES_LABELS = {"call": "Calls", "case": "Test runs", "cli": "CLI"}


def _metric(key, label, group, unit, applies, desc, op="<=", threshold=None, enabled=True):
    return {"key": key, "label": label, "group": group, "type": "metric", "unit": unit,
            "applies": applies, "description": desc, "op": op, "threshold": threshold,
            "enabled": enabled}


METRICS = (
    _metric("talk_over_s", "Talk-over", "timing", "s", ("call", "case"),
            "Seconds both voices were active at once."),
    _metric("longest_silence_s", "Longest silence", "timing", "s", ("call", "case"),
            "The longest stretch with neither voice active.", threshold=turns.DEAD_AIR_S),
    _metric("reply_latency_mean_ms", "Mean reply latency", "timing", "ms", ("case",),
            "Mean measured round trip from a caller turn to the agent's reply."),
    _metric("reply_latency_max_ms", "Slowest reply", "timing", "ms", ("case",),
            "The slowest measured reply of the call."),
    _metric("duration_s", "Call length", "timing", "s", ("call", "case"),
            "Length of the call."),
    _metric("critical_count", "Critical incidents", "calls", "", ("call",),
            "Critical barge-in, talk-over or dead-air moments the scanner found.",
            threshold=0.0),
    _metric("incident_count", "Incidents", "calls", "", ("call", "case"),
            "Every candidate moment the scanner found, any severity."),
    _metric("score", "Call score", "calls", "", ("call",),
            "The score the monitor stored for the call.", op=">="),
    _metric("tool_calls", "Tool calls", "calls", "", ("case",),
            "Tool calls the agent target reported.", op=">="),
)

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
    out = [dict(e) for e in METRICS]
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

def settings(db: DbSession, project_id: str) -> List[Dict[str, Any]]:
    """The catalogue with the project's saved settings applied."""
    row = db.get(m.ProjectEvaluators, project_id)
    saved = row.config if row is not None and isinstance(row.config, dict) else {}
    out = []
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


def call_metrics(call: m.Call) -> Dict[str, Any]:
    """The metric values a production call carries."""
    incs = [i for i in call.incidents or [] if isinstance(i, dict)]
    tl = call.timeline if isinstance(call.timeline, dict) else {}
    quiet = turns.silences(tl) if tl.get("caller_spans") is not None else None
    return {"score": call.score, "duration_s": call.duration_s,
            "incident_count": len(incs),
            "critical_count": sum(1 for i in incs if i.get("severity") == "critical"),
            "talk_over_s": _spans_total(tl, "talkover_spans"),
            "longest_silence_s": None if quiet is None else
            round(max((b - a for a, b in quiet), default=0.0), 3)}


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
            th = e["threshold"]
            verdict = "measured" if th is None else (
                "pass" if OPS[e["op"]](float(v), float(th)) else "fail")
            out.append({"key": e["key"], "label": e["label"], "value": v, "unit": e["unit"],
                        "rule": None if th is None else f"{e['op']} {th:g}",
                        "verdict": verdict, "detail": ""})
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
