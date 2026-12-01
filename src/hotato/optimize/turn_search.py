"""The turn-taking search space: platform interruption settings.

Where a platform exposes the interruption gate as numbers -- how long the
caller must speak (``interrupt_voice_seconds``) and how many words they must
say (``interrupt_min_words``) before the agent stops -- this search steps
through those settings with the bounded steps and documented bounds of the
fix-plan table (:data:`hotato.fixplan._KNOBS`) and ranks every setting
against the turn-taking cases.

Cases come from pinned contract bundles (each carries its human yield/hold
label, the measured outcome, the pass limits and the stored frame evidence the
caller's speech length is read from) or from a turn-cases JSON file.

Each setting is scored with the INTERRUPTION-GATE MODEL, a first-order model,
and its results are labelled predicted, never measured:

* the agent stops when the caller's speech meets the gate: the caller spoke
  for at least ``interrupt_voice_seconds`` and, when ``interrupt_min_words``
  is above zero, said at least that many words;
* a case is used only when the model reproduces its captured outcome at the
  capture-time settings; any other case is listed as unmodelled with the
  reason;
* time to yield and talk-over move one-for-one with ``interrupt_voice_seconds``
  around the measured value (the rest of the delay, such as audio flush and
  transport, is held at what was measured). For a case that did not stop at
  capture, that remainder is the median of the cases that did; with none, the
  timing is unknown.

A predicted improvement is a candidate for a re-drive (``hotato fix trial``,
``hotato drive``), never a verdict, and nothing is applied to any platform.
"""

from __future__ import annotations

import json
import os
import random
import statistics
from typing import Any, Dict, List, Optional, Tuple

from .. import contract as _contract
from .. import fixplan as _fixplan
from ..errors import open_regular as _open_regular
from .audit import AuditLog

__all__ = [
    "TURN_CASES_SCHEMA", "MODEL", "modelled_fields", "load_turn_cases",
    "cases_from_contracts", "predict", "run_turn_search",
]

TURN_CASES_SCHEMA = "hotato.optimize.turn-cases.v1"
MODEL = "interruption-gate"
GATE_KEYS = ("interrupt_voice_seconds", "interrupt_min_words")
DEFAULT_BUDGET = 500
_ONSET_SLACK_SEC = 0.05
_ONSET_SEARCH_SEC = 0.5
_DEFAULT_BRIDGE_SEC = 0.2


class TurnSearchError(ValueError):
    """Unusable turn-taking input (the CLI's exit-2 path)."""


# ---------------------------------------------------------------------------
# Search space from the fix-plan table
# ---------------------------------------------------------------------------

def modelled_fields(stack: str) -> List[Dict[str, Any]]:
    """The interruption-gate fields of ``stack`` in the fix-plan table, one
    entry per normalized key: platform field, step, bounds, basis."""
    knobs = _fixplan._KNOBS.get((stack or "").lower())
    if not knobs:
        return []
    out: Dict[str, Dict[str, Any]] = {}
    for intent in sorted(knobs):
        k = knobs[intent]
        where, key = k["source"]
        if where != "turn_taking" or key not in GATE_KEYS or key in out:
            continue
        out[key] = {"key": key, "field": k["field"], "step": k["step"],
                    "bounds": list(k["bounds"]), "basis": k["basis"]}
    return [out[k] for k in GATE_KEYS if k in out]


def _grid(field: Dict[str, Any]) -> List[float]:
    lo, hi = field["bounds"]
    step = field["step"]
    n = int(round((hi - lo) / step))
    vals = [round(lo + i * step, 3) for i in range(n + 1)]
    if isinstance(step, int):
        vals = [int(v) for v in vals]
    return vals


# ---------------------------------------------------------------------------
# Cases
# ---------------------------------------------------------------------------

def _num(v) -> Optional[float]:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return v


def _settings_from(doc: Any) -> Dict[str, Any]:
    """Gate settings from an inspect result, a stack-config snapshot, a
    ``turn_taking`` block, or a flat ``{key: value}`` object."""
    if not isinstance(doc, dict):
        return {}
    for path in (("config", "turn_taking"), ("turn_taking",), ("config",)):
        cur: Any = doc
        for p in path:
            cur = cur.get(p) if isinstance(cur, dict) else None
        if isinstance(cur, dict) and any(k in cur for k in GATE_KEYS):
            doc = cur
            break
    return {k: doc[k] for k in GATE_KEYS if _num(doc.get(k)) is not None}


def load_settings(path: str) -> Dict[str, Any]:
    with _open_regular(path, "r", encoding="utf-8") as fh:
        try:
            doc = json.load(fh)
        except json.JSONDecodeError as exc:
            raise TurnSearchError(f"{path}: not valid JSON ({exc})") from exc
    s = _settings_from(doc)
    if not s:
        raise TurnSearchError(
            f"{path}: no interruption settings found (expected "
            f"{' / '.join(GATE_KEYS)}, as in `hotato inspect --format json`)")
    return s


def _caller_speech_sec(bundle: str, onset: Optional[float]) -> Optional[float]:
    """The caller's speech run from the event onset, read from the bundle's
    stored frame evidence (gaps up to the scorer's turn-end silence are
    bridged). None when no caller speech starts near the onset."""
    path = os.path.join(bundle, "evidence", "frames.jsonl")
    if onset is None or not os.path.isfile(path):
        return None
    frames, bridge, hop = [], _DEFAULT_BRIDGE_SEC, None
    with _open_regular(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
                if row.get("_meta"):
                    bridge = ((row.get("config") or {}).get("turn_end_silence_sec")
                              or _DEFAULT_BRIDGE_SEC)
                    hop = row.get("hop_sec")
                    continue
                frames.append((float(row["t_sec"]), bool(row.get("caller_active"))))
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                raise TurnSearchError(f"{path}: unreadable frame evidence ({exc})") from exc
    if not frames:
        return None
    hop = hop or (frames[1][0] - frames[0][0] if len(frames) > 1 else 0.01)
    start = next((t for t, a in frames if a and onset - _ONSET_SLACK_SEC <= t
                  <= onset + _ONSET_SEARCH_SEC), None)
    if start is None:
        return None
    end, last_active = start, start
    for t, a in frames:
        if t < start:
            continue
        if a:
            last_active = t
            end = t + hop
        elif t - last_active > bridge:
            break
    return round(end - start, 3)


def cases_from_contracts(path: str) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """One turn case per contract bundle under ``path``; returns (cases,
    the bundles' common stack or None)."""
    bundles = _contract.discover_bundles(path)
    if not bundles:
        raise TurnSearchError(f"{path!r} holds no contract bundles")
    cases, stacks = [], set()
    for b in bundles:
        c = _contract._load_contract(b)
        m = c.get("measurement") or {}
        pc = (c.get("policy") or {}).get("pass_conditions") or {}
        expect = (c.get("label") or {}).get("expected_behavior") or (
            "yield" if pc.get("yield") else "hold")
        stack = (c.get("source") or {}).get("stack")
        snap_path = os.path.join(b, "source", "stack_config_snapshot.json")
        snap: Dict[str, Any] = {}
        if os.path.isfile(snap_path):
            with _open_regular(snap_path, "r", encoding="utf-8") as fh:
                try:
                    snap = json.load(fh)
                except json.JSONDecodeError:
                    snap = {}
            stack = stack if stack and stack != "generic" else snap.get("stack")
        if stack and stack != "generic":
            stacks.add(stack)
        cases.append({
            "id": c.get("id") or os.path.basename(b),
            "expect": expect,
            "caller_speech_sec": _caller_speech_sec(b, (c.get("event") or {}).get("onset_sec")),
            "caller_words": None,
            "measured": {k: m.get(k) for k in ("did_yield", "seconds_to_yield", "talk_over_sec")},
            "verdict_eligible": m.get("verdict_eligible", True) is not False,
            "limits": {"max_time_to_yield_sec": pc.get("max_time_to_yield_sec"),
                       "max_talk_over_sec": pc.get("max_talk_over_sec")},
            "settings": _settings_from(snap),
            "source": b,
        })
    return cases, (sorted(stacks)[0] if len(stacks) == 1 else None)


def load_turn_cases(path: str) -> Tuple[List[Dict[str, Any]], Optional[str], Dict[str, Any]]:
    """A ``hotato.optimize.turn-cases.v1`` file: ``{schema, stack, settings,
    cases: [{id, expect, caller_speech_sec, caller_words?, measured:
    {did_yield, seconds_to_yield?, talk_over_sec?}, max_time_to_yield_sec?,
    max_talk_over_sec?, settings?}]}``. Returns (cases, stack, settings)."""
    with _open_regular(path, "r", encoding="utf-8") as fh:
        try:
            doc = json.load(fh)
        except json.JSONDecodeError as exc:
            raise TurnSearchError(f"{path}: not valid JSON ({exc})") from exc
    if not isinstance(doc, dict) or doc.get("schema") != TURN_CASES_SCHEMA:
        raise TurnSearchError(f"{path}: not a {TURN_CASES_SCHEMA} file")
    raw = doc.get("cases")
    if not isinstance(raw, list) or not raw:
        raise TurnSearchError(f"{path}: cases must be a non-empty list")
    cases = []
    for i, c in enumerate(raw):
        if not isinstance(c, dict) or c.get("expect") not in ("yield", "hold"):
            raise TurnSearchError(f"{path}: case {i} needs expect: yield|hold")
        m = c.get("measured")
        if not isinstance(m, dict) or not isinstance(m.get("did_yield"), bool):
            raise TurnSearchError(f"{path}: case {i} needs measured.did_yield (true/false)")
        words = c.get("caller_words")
        cases.append({
            "id": str(c.get("id") or f"case-{i}"),
            "expect": c["expect"],
            "caller_speech_sec": _num(c.get("caller_speech_sec")),
            "caller_words": words if isinstance(words, int) and not isinstance(words, bool) else None,
            "measured": {k: m.get(k) for k in ("did_yield", "seconds_to_yield", "talk_over_sec")},
            "verdict_eligible": True,
            "limits": {"max_time_to_yield_sec": _num(c.get("max_time_to_yield_sec")),
                       "max_talk_over_sec": _num(c.get("max_talk_over_sec"))},
            "settings": _settings_from(c.get("settings") or {}),
            "source": path,
        })
    stack = doc.get("stack")
    if stack is not None and not isinstance(stack, str):
        raise TurnSearchError(f"{path}: stack must be a string")
    return cases, stack, _settings_from(doc.get("settings") or {})


# ---------------------------------------------------------------------------
# The model
# ---------------------------------------------------------------------------

def _gate(case: Dict[str, Any], s: Dict[str, Any]) -> Optional[bool]:
    results = []
    v = s.get("interrupt_voice_seconds")
    if v is not None:
        sp = case.get("caller_speech_sec")
        results.append(None if sp is None else sp + 1e-9 >= v)
    w = s.get("interrupt_min_words")
    if w is not None and w > 0:
        cw = case.get("caller_words")
        results.append(None if cw is None else cw >= w)
    if any(r is False for r in results):
        return False
    if any(r is None for r in results):
        return None
    return True


def _passes(expect: str, did_yield, stty, talk_over, limits) -> Optional[bool]:
    if did_yield is None:
        return None
    if expect == "hold":
        return not did_yield
    if not did_yield:
        return False
    for value, lim in ((stty, limits.get("max_time_to_yield_sec")),
                       (talk_over, limits.get("max_talk_over_sec"))):
        if lim is None:
            continue
        if value is None:
            return None
        if value > lim + 1e-9:
            return False
    return True


def predict(case: Dict[str, Any], s: Dict[str, Any], residuals: Dict[str, Optional[float]]
            ) -> Dict[str, Any]:
    """The model's outcome for ``case`` under settings ``s``."""
    s0 = case["capture"]
    did = _gate(case, s)
    stty = talk = None
    words_bind = bool(s.get("interrupt_min_words") or s0.get("interrupt_min_words"))
    v, v0 = s.get("interrupt_voice_seconds"), s0.get("interrupt_voice_seconds")
    if did and not words_bind and v is not None and v0 is not None:
        m = case["measured"]
        if m["did_yield"] and m.get("seconds_to_yield") is not None:
            r_stty = m["seconds_to_yield"] - v0
        else:
            r_stty = residuals.get("seconds_to_yield")
        if m["did_yield"] and m.get("talk_over_sec") is not None:
            r_talk = m["talk_over_sec"] - v0
        else:
            r_talk = residuals.get("talk_over_sec")
        stty = None if r_stty is None else round(max(0.0, r_stty + v), 3)
        talk = None if r_talk is None else round(max(0.0, r_talk + v), 3)
    elif did and s == s0:
        stty, talk = case["measured"].get("seconds_to_yield"), case["measured"].get("talk_over_sec")
    return {"did_yield": did, "seconds_to_yield": stty, "talk_over_sec": talk,
            "passed": _passes(case["expect"], did, stty, talk, case["limits"])}


# ---------------------------------------------------------------------------
# The search
# ---------------------------------------------------------------------------

def _status(p: Optional[bool]) -> str:
    return "pass" if p else ("unknown" if p is None else "fail")


def run_turn_search(
    *,
    cases: List[Dict[str, Any]],
    stack: Optional[str],
    settings: Optional[Dict[str, Any]] = None,
    budget: int = DEFAULT_BUDGET,
    seed: int = 0,
    audit: Optional[AuditLog] = None,
) -> Dict[str, Any]:
    audit = audit or AuditLog()
    stack = (stack or "").lower() or None
    if not stack:
        raise TurnSearchError("the turn-taking search needs the stack: pass --stack "
                              "(the cases did not name one)")
    fields = modelled_fields(stack)
    if not fields:
        raise TurnSearchError(
            f"stack {stack!r} exposes no interruption setting in seconds or words "
            "that the offline gate model can rank (modelled: livekit, pipecat, "
            "vapi). Retell's sensitivity scales are unitless; re-drive a "
            "candidate there with `hotato fix trial`.")
    if budget < 1:
        raise TurnSearchError("--turn-budget must be >= 1")
    settings = dict(settings or {})
    notes: List[str] = []

    unmodelled: List[Dict[str, str]] = []
    usable: List[Dict[str, Any]] = []
    for c in cases:
        c = dict(c)
        c["capture"] = {**settings, **c.get("settings", {})}
        if not c.get("verdict_eligible", True) or c["measured"].get("did_yield") is None:
            unmodelled.append({"id": c["id"], "reason": "the contract has no measured "
                               "verdict (not scorable or channel check failed)"})
            continue
        usable.append(c)

    # Fields with no current value cannot be searched (no origin to step from).
    current: Dict[str, Any] = {}
    for f in list(fields):
        vals = {c["capture"].get(f["key"]) for c in usable} - {None}
        if f["key"] in settings:
            current[f["key"]] = settings[f["key"]]
        elif len(vals) == 1:
            current[f["key"]] = vals.pop()
        elif len(vals) > 1:
            raise TurnSearchError(
                f"the cases were captured with different {f['key']} values "
                f"({sorted(vals)}); pass --settings with the agent's current config")
        if f["key"] not in current:
            notes.append(f"{f['field']}: no current value (pass --settings), not searched")
            fields.remove(f)
    if any(f["key"] == "interrupt_min_words" for f in fields) and not any(
            c.get("caller_words") is not None for c in usable):
        notes.append("no case carries a caller word count, so the word-count "
                     "setting is held at its current value")
        fields = [f for f in fields if f["key"] != "interrupt_min_words"]
    current = {k: (round(v, 3) if isinstance(v, float) else v) for k, v in current.items()}
    if not fields:
        raise TurnSearchError("no interruption setting can be searched: " + "; ".join(notes)
                              + " (current values come from --settings, for example "
                              "`hotato inspect --format json` output)")

    modelled: List[Dict[str, Any]] = []
    for c in usable:
        for k in current:
            c["capture"].setdefault(k, current[k])
        g0 = _gate(c, c["capture"])
        if g0 is None:
            unmodelled.append({"id": c["id"], "reason": (
                "caller speech length unknown (no stored frame evidence near the onset)"
                if c.get("caller_speech_sec") is None else "caller word count unknown")})
        elif g0 != c["measured"]["did_yield"]:
            unmodelled.append({"id": c["id"], "reason": (
                "the caller met the interruption gate but the agent did not stop"
                if g0 else "the agent stopped before the interruption gate was met")
                + "; the captured outcome is not explained by these settings"})
        else:
            modelled.append(c)
    if not modelled:
        raise TurnSearchError("no case is explained by the interruption-gate model: "
                              + "; ".join(f"{u['id']}: {u['reason']}" for u in unmodelled))

    residuals: Dict[str, Optional[float]] = {}
    for key in ("seconds_to_yield", "talk_over_sec"):
        vals = [c["measured"][key] - c["capture"]["interrupt_voice_seconds"]
                for c in modelled if c["measured"]["did_yield"]
                and c["measured"].get(key) is not None
                and c["capture"].get("interrupt_voice_seconds") is not None]
        residuals[key] = round(statistics.median(vals), 3) if vals else None

    before = {}
    for c in modelled:
        m = c["measured"]
        before[c["id"]] = _passes(c["expect"], m["did_yield"], m.get("seconds_to_yield"),
                                  m.get("talk_over_sec"), c["limits"])

    # Settings grid ordered by distance (in steps) from the current value; a
    # seeded shuffle orders settings at equal distance.
    grids = {f["key"]: _grid(f) for f in fields}
    steps = {f["key"]: f["step"] for f in fields}
    combos: List[Dict[str, Any]] = [{}]
    for f in fields:
        combos = [{**c, f["key"]: v} for c in combos for v in grids[f["key"]]]

    def distance(s):
        return round(sum(abs(s[k] - current[k]) / steps[k] for k in s), 6)

    rng = random.Random(seed)
    by_d: Dict[float, List[Dict[str, Any]]] = {}
    for s in combos:
        by_d.setdefault(distance(s), []).append(s)
    ordered: List[Dict[str, Any]] = []
    for d in sorted(by_d):
        group = sorted(by_d[d], key=lambda s: [s[k] for k in sorted(s)])
        rng.shuffle(group)
        ordered.extend(group)
    origin = {k: current[k] for k in grids}
    ordered = [origin] + [s for s in ordered if s != origin]
    stopped = "every setting evaluated" if len(ordered) <= budget else "budget spent"
    ordered = ordered[:budget]

    evaluated = []
    for i, s in enumerate(ordered):
        full = {**current, **s}
        preds = {c["id"]: predict(c, full, residuals) for c in modelled}
        score = {cid: 1.0 if p["passed"] else 0.0 for cid, p in preds.items()}
        regress = [cid for cid in preds if before[cid] and not preds[cid]["passed"]]
        row = {"id": f"t{i}", "settings": s, "distance": distance(s),
               "passes": int(sum(score.values())), "regressions": regress,
               "scores": score, "predictions": preds}
        evaluated.append(row)
        audit.write("turn_setting", candidate=row["id"], settings=s,
                    distance=row["distance"], passes=row["passes"],
                    regressions=regress,
                    predictions={cid: {**p} for cid, p in preds.items()})

    ids = [c["id"] for c in modelled]
    from .prompt_search import pareto_front
    front = pareto_front(evaluated, ids)
    origin_row = evaluated[0]
    # Regressions are counted against the MEASURED outcome. When a case was
    # captured under other settings than the current ones, even the current
    # settings can predict a regression; with no regression-free setting the
    # current settings stay (outcome: no improvement).
    safe = [r for r in evaluated if not r["regressions"]]
    best = (sorted(safe, key=lambda r: (-r["passes"], r["distance"], int(r["id"][1:])))[0]
            if safe else origin_row)
    per_case = []
    for c in modelled:
        p = best["predictions"][c["id"]]
        b = before[c["id"]]
        status = ("fixed" if not b and p["passed"] else
                  "regressed" if b and not p["passed"] else "unchanged")
        per_case.append({
            "id": c["id"], "expect": c["expect"],
            "caller_speech_sec": c.get("caller_speech_sec"),
            "before": _status(b), "measured": c["measured"],
            "after": _status(p["passed"]), "predicted": p, "status": status,
        })
    changes = []
    for f in fields:
        if best["settings"][f["key"]] != current[f["key"]]:
            changes.append({"field": f["field"], "key": f["key"],
                            "from": current[f["key"]], "to": best["settings"][f["key"]],
                            "basis": f["basis"]})
    improved = any(p["status"] == "fixed" for p in per_case) and not any(
        p["status"] == "regressed" for p in per_case)
    outcome = ("improved" if improved else
               "nothing to fix" if all(before.values()) else "no improvement")
    audit.write("stop", search="turn_taking", reason=stopped, best=best["id"],
                outcome=outcome, changes=changes)
    return {
        "stack": stack, "model": MODEL, "seed": seed,
        "fields": [{k: f[k] for k in ("field", "key", "step", "bounds", "basis")}
                   for f in fields],
        "current": {k: current[k] for k in grids},
        "budget": {"unit": "settings", "limit": budget, "used": len(evaluated)},
        "stopped": stopped, "outcome": outcome,
        "residuals": residuals,
        "best": best["id"], "best_settings": best["settings"], "changes": changes,
        "current_passes": origin_row["passes"], "best_passes": best["passes"],
        "cases": len(cases), "modelled": len(modelled),
        "pareto_front": [{"id": r["id"], "settings": r["settings"], "passes": r["passes"],
                          "regressions": r["regressions"]} for r in front],
        "per_case": per_case, "unmodelled": unmodelled, "notes": notes,
        "required_verification": list(_fixplan.REQUIRED_VERIFICATION),
        "basis": ("predicted by the offline interruption-gate model from the measured "
                  "outcomes; confirm a change with a re-drive before relying on it"),
    }
