"""Read-models for the five workspace views (the ``?format=json`` payloads).

Each ``build_*`` function opens NOTHING and mutates NOTHING -- it takes an
already-open :class:`~hotato.fleet.registry.Registry` (and, for the inspector, an
:class:`~hotato.fleet.store.ArtifactStore`) and returns a plain, JSON-serialisable
dict. That dict is BOTH the machine API response and the input the HTML renderer
formats, so the JSON mirror and the page can never drift (agent-first, GOAL §6).

Honesty invariants are enforced HERE, at the data layer, so no renderer can
violate them:

* **No blended score** (invariant 1): every rollup is per-dimension counts only;
  nothing here computes a single composite quality number.
* **origin real|simulated is never merged** (invariant 5): every aggregate that
  spans conversations keeps ``real`` and ``simulated`` in separate buckets.
* **INCONCLUSIVE is first-class** (invariant 3): a dimension with inconclusive
  evaluations and no fail reports ``INCONCLUSIVE``, never a smoothed ``PASS``.
* **Sparse data is flagged, never smoothed** (GOAL §6): a small sample carries a
  ``low sample, N=k`` marker instead of a confident-looking rollup.
* **deterministic vs model-judged stay in separate lanes** (invariant 2): the
  inspector keeps assertion_runs' ``deterministic`` flag verbatim.

Reads use a large ``limit`` because a single-node workspace holds one team's
data; the registry's default ``limit=50`` is a CLI-ergonomics default, not a
correctness bound for an aggregate.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import sqlite3
import stat
from collections import OrderedDict
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .._stats import nearest_rank as _nearest_rank
from ..errors import open_regular as _open_regular
from ..failure_record import KIND as _FR_KIND
from ..failure_record import LANES as _FR_LANES
from ..failure_record import validate_record as _validate_record
from ..fleet.registry import Registry
from ..fleet.trend import _day as _utc_day  # reuse the exact UTC-day bucketing

__all__ = [
    "DIMENSIONS",
    "STATUSES",
    "ORIGINS",
    "store_root_for",
    "records_root_for",
    "build_release_readiness",
    "build_scenario_matrix",
    "build_conversation_inspector",
    "build_failure_clusters",
    "build_production_health",
    "build_records_list",
    "build_record_detail",
    "build_calls_feed",
    "build_call_detail",
    "build_console_trends",
    "build_review_queue",
    "flagged_call",
    "build_alerts_view",
    "build_monitor_view",
]

# The five conversation-QA dimensions (GPT Pro §2; never blended into one score).
DIMENSIONS = ("outcome", "policy", "conversation", "speech", "reliability")
# The three honest verdicts (invariant 3: INCONCLUSIVE is a real state).
STATUSES = ("PASS", "FAIL", "INCONCLUSIVE")
# The permanently-separate synthetic/real axis (invariant 5).
ORIGINS = ("real", "simulated", "fixture")

# A very large read bound: one team, one node -> pull the whole workspace for an
# aggregate rather than silently truncating at the CLI default of 50.
_ALL = 1_000_000
# Below this many conversations a rollup is flagged "low sample" rather than
# presented as a confident number (GOAL §6: sparse data flagged, never smoothed).
_SPARSE_N = 5


def store_root_for(home: str) -> str:
    """The content-addressed artifact store root for a registry ``home`` --
    ``<home>/artifacts``, mirroring :class:`hotato.fleet.api.FleetAPI`. The
    inspector resolves conversation evidence (manifest + transcript + trace)
    from here by digest."""
    import os

    return os.path.join(home, "artifacts")


# =========================================================================
# small shared helpers
# =========================================================================

def _row(x) -> Optional[dict]:
    """A ``get_*`` single row (``sqlite3.Row`` | ``None``) as a plain dict."""
    return dict(x) if x is not None else None


def _empty_dim_counts() -> "OrderedDict[str, Dict[str, int]]":
    return OrderedDict((d, {"PASS": 0, "FAIL": 0, "INCONCLUSIVE": 0}) for d in DIMENSIONS)


def _aggregate_status(counts: Dict[str, int]) -> Optional[str]:
    """Collapse per-status counts for ONE dimension to a single honest verdict:
    any FAIL -> FAIL; else any PASS with zero INCONCLUSIVE -> PASS; else any
    INCONCLUSIVE -> INCONCLUSIVE; else ``None`` (no evaluation on this
    dimension). Never upgrades an inconclusive dimension to PASS."""
    if counts.get("FAIL", 0) > 0:
        return "FAIL"
    if counts.get("PASS", 0) > 0 and counts.get("INCONCLUSIVE", 0) == 0:
        return "PASS"
    if counts.get("INCONCLUSIVE", 0) > 0:
        return "INCONCLUSIVE"
    return None


def _worst(statuses: List[Optional[str]]) -> Optional[str]:
    """The most severe status across dimensions, for a single cell headline
    (FAIL > INCONCLUSIVE > PASS > none). This is a per-cell worst-case, NOT a
    blended score -- it does not average or weight dimensions."""
    order = {"FAIL": 3, "INCONCLUSIVE": 2, "PASS": 1}
    best = None
    best_rank = 0
    for s in statuses:
        r = order.get(s or "", 0)
        if r > best_rank:
            best_rank, best = r, s
    return best


def _evals_by_dimension(evals: List[dict]) -> "OrderedDict[str, Dict[str, int]]":
    counts = _empty_dim_counts()
    for e in evals:
        d = e.get("dimension")
        s = e.get("status")
        if d in counts and s in ("PASS", "FAIL", "INCONCLUSIVE"):
            counts[d][s] += 1
    return counts


def _run_ids(runs: List[dict]) -> List[str]:
    return [r["run_id"] for r in runs if r.get("run_id")]


def _conversations_for_runs(reg: Registry, ws: str, runs: List[dict]) -> List[dict]:
    convs: List[dict] = []
    for rid in _run_ids(runs):
        convs.extend(reg.list_conversations(ws, run_id=rid, limit=_ALL))
    return convs


def _evals_for_conversations(reg: Registry, ws: str, convs: List[dict]) -> List[dict]:
    evals: List[dict] = []
    for c in convs:
        cid = c.get("conversation_id")
        if cid:
            evals.extend(reg.list_evaluations(ws, conversation_id=cid, limit=_ALL))
    return evals


def _origin_split(convs: List[dict]) -> "OrderedDict[str, int]":
    """Conversation counts per origin, real and simulated ALWAYS separate; any
    other/absent origin lands in its own bucket rather than being folded into
    real (invariant 5: never conflate synthetic with real)."""
    split: "OrderedDict[str, int]" = OrderedDict((o, 0) for o in ORIGINS)
    for c in convs:
        o = c.get("origin") or "unspecified"
        split[o] = split.get(o, 0) + 1
    return split


def _run_passes(reg: Registry, ws: str, run: dict) -> Optional[bool]:
    """Did a single run (one repetition) pass? A run passes only when it has at
    least one evaluation and EVERY evaluation is PASS -- an INCONCLUSIVE or FAIL
    makes it not-a-pass (invariant 3). Returns ``None`` when the run has no
    evaluation at all (unknown, not counted as pass or fail)."""
    convs = reg.list_conversations(ws, run_id=run["run_id"], limit=_ALL)
    evals = _evals_for_conversations(reg, ws, convs)
    if not evals:
        return None
    return all(e.get("status") == "PASS" for e in evals)


# =========================================================================
# View 1 -- Release readiness (home)
# =========================================================================

def _release_rollup(reg: Registry, ws: str, release_id: Optional[str]) -> dict:
    """Per-release rollup from suites/runs/conversations/evaluations: scenario +
    run counts, per-dimension PASS/FAIL/INCONCLUSIVE, inconclusive total, origin
    split (never merged), and a per-(scenario,dimension) status map used to diff
    against the previous release. Sparse data is flagged, not smoothed."""
    if not release_id:
        return {
            "release_id": None, "runs": 0, "scenarios": 0, "conversations": 0,
            "evaluations": 0, "dim_counts": _empty_dim_counts(),
            "failures_by_dimension": {d: 0 for d in DIMENSIONS},
            "inconclusive_total": 0, "origin_split": _origin_split([]),
            "sparse": False, "scenario_dim_status": {},
        }
    runs = reg.list_runs(ws, release_id=release_id, limit=_ALL)
    run_scn = {r["run_id"]: r.get("scenario_id") for r in runs}
    scenario_ids = sorted({s for s in run_scn.values() if s})
    convs = _conversations_for_runs(reg, ws, runs)
    conv_run = {c["conversation_id"]: c.get("run_id") for c in convs}
    evals = _evals_for_conversations(reg, ws, convs)
    dim_counts = _evals_by_dimension(evals)

    # per-(scenario, dimension) aggregate: conv -> run -> scenario
    per_key: Dict[tuple, Dict[str, int]] = {}
    for e in evals:
        cid = e.get("conversation_id")  # present on every evaluations row
        rid = conv_run.get(cid)
        scn = run_scn.get(rid)
        d = e.get("dimension")
        if not scn or d not in DIMENSIONS:
            continue
        key = (scn, d)
        bucket = per_key.setdefault(key, {"PASS": 0, "FAIL": 0, "INCONCLUSIVE": 0})
        if e.get("status") in bucket:
            bucket[e["status"]] += 1
    scenario_dim_status = {
        f"{scn}\t{d}": _aggregate_status(c) for (scn, d), c in per_key.items()
    }

    return {
        "release_id": release_id,
        "runs": len(runs),
        "scenarios": len(scenario_ids),
        "scenario_ids": scenario_ids,
        "conversations": len(convs),
        "evaluations": len(evals),
        "dim_counts": dim_counts,
        "failures_by_dimension": {d: dim_counts[d]["FAIL"] for d in DIMENSIONS},
        "inconclusive_total": sum(dim_counts[d]["INCONCLUSIVE"] for d in DIMENSIONS),
        "origin_split": _origin_split(convs),
        "sparse": 0 < len(convs) < _SPARSE_N,
        "sample_n": len(convs),
        "scenario_dim_status": scenario_dim_status,
    }


def _new_vs_fixed(current: dict, previous: dict) -> dict:
    """Diff the current vs previous release at (scenario, dimension) granularity.
    Only keys present in BOTH releases are diffed -- a scenario the previous
    release never ran is new coverage, not a regression, and is reported
    separately. Honest: no invented baseline."""
    cur = current.get("scenario_dim_status", {})
    prev = previous.get("scenario_dim_status", {})
    new_failures, fixed = [], []
    for key, cur_status in cur.items():
        prev_status = prev.get(key)
        if prev_status is None:
            continue  # no comparable prior result
        scn, dim = key.split("\t", 1)
        if cur_status == "FAIL" and prev_status == "PASS":
            new_failures.append({"scenario_id": scn, "dimension": dim})
        elif cur_status == "PASS" and prev_status == "FAIL":
            fixed.append({"scenario_id": scn, "dimension": dim})
    new_failures.sort(key=lambda x: (x["scenario_id"], x["dimension"]))
    fixed.sort(key=lambda x: (x["scenario_id"], x["dimension"]))
    return {"new_failures": new_failures, "fixed": fixed,
            "comparable": bool(prev)}


def build_release_readiness(reg: Registry, ws: str) -> dict:
    """The pre-ship home screen: the current release's rollup, required-suite
    completeness, failures by dimension, inconclusive count, and new-vs-fixed
    against the previous release. Everything per-dimension; nothing blended."""
    releases = reg.list_releases(ws, limit=_ALL)  # DESC created_at
    current = releases[0] if releases else None
    previous = releases[1] if len(releases) > 1 else None
    cur_id = current["release_id"] if current else None
    prev_id = previous["release_id"] if previous else None

    cur_rollup = _release_rollup(reg, ws, cur_id)
    prev_rollup = _release_rollup(reg, ws, prev_id)
    diff = _new_vs_fixed(cur_rollup, prev_rollup)

    # required-suite completeness for the current release
    suites = reg.list_suites(ws, limit=_ALL)
    required = [s for s in suites if s.get("required_for_release")]
    cur_scn = set(cur_rollup.get("scenario_ids", []))
    required_status = []
    for s in required:
        scns = reg.list_scenarios(ws, suite_id=s["suite_id"], limit=_ALL)
        total = len(scns)
        covered = sum(1 for sc in scns if sc["scenario_id"] in cur_scn)
        required_status.append({
            "suite_id": s["suite_id"],
            "name": s.get("name"),
            "inconclusive_policy": s.get("inconclusive_policy"),
            "scenarios": total,
            "covered": covered,
            "complete": total > 0 and covered == total,
        })
    all_required_complete = bool(required_status) and all(
        r["complete"] for r in required_status)

    return {
        "view": "release_readiness",
        "workspace": ws,
        "releases_total": len(releases),
        "current_release": _row(current),
        "previous_release": _row(previous),
        "current": cur_rollup,
        "previous": prev_rollup,
        "required_suites": required_status,
        "all_required_complete": all_required_complete,
        "new_failures": diff["new_failures"],
        "fixed": diff["fixed"],
        "comparable_to_previous": diff["comparable"],
    }


# =========================================================================
# View 2 -- Scenario matrix
# =========================================================================

def _scenario_release_cell(reg: Registry, ws: str, scenario_id: str,
                           release_id: Optional[str]) -> dict:
    """One (scenario x release) cell: per-dimension status + reliability
    (pass^k where repetitions exist). Reliability is the fraction of runs that
    fully passed -- an operational reliability measure, NOT a quality score."""
    if not release_id:
        return {"release_id": None, "reps": 0, "per_dim": {}, "agents": [],
                "aggregate": None, "reliability": None, "sparse": False}
    runs = reg.list_runs(ws, scenario_id=scenario_id, release_id=release_id, limit=_ALL)
    reps = len(runs)
    convs = _conversations_for_runs(reg, ws, runs)
    evals = _evals_for_conversations(reg, ws, convs)
    dim_counts = _evals_by_dimension(evals)
    per_dim = {d: _aggregate_status(dim_counts[d]) for d in DIMENSIONS}
    agents = sorted({c.get("agent_id") for c in convs if c.get("agent_id")})

    reliability = None
    if reps > 0:
        verdicts = [_run_passes(reg, ws, r) for r in runs]
        scored = [v for v in verdicts if v is not None]
        passed = sum(1 for v in scored if v)
        reliability = {
            "reps": reps,
            "scored": len(scored),
            "passed": passed,
            # pass^k in the operational sense: all k scored repetitions passed
            "pass_all": len(scored) > 0 and passed == len(scored),
            "rate": (passed / len(scored)) if scored else None,
        }
    return {
        "release_id": release_id,
        "reps": reps,
        "dim_counts": dim_counts,
        "per_dim": per_dim,
        "agents": agents,
        "aggregate": _worst([per_dim[d] for d in DIMENSIONS]),
        "reliability": reliability,
        "sparse": 0 < reps < 2,  # a single run cannot show reliability
    }


def build_scenario_matrix(reg: Registry, ws: str, *, agent: Optional[str] = None,
                          release: Optional[str] = None, suite: Optional[str] = None,
                          status: Optional[str] = None) -> dict:
    """Rows = scenarios, cols = current + previous release, per-dimension status
    and reliability. Filterable by agent / release / suite / status via query
    params. Nothing is blended across dimensions."""
    releases = reg.list_releases(ws, limit=_ALL)  # DESC created_at
    rel_ids = [r["release_id"] for r in releases]
    cur_id = release or (rel_ids[0] if rel_ids else None)
    # previous = the release created immediately before the current one
    prev_id = None
    if cur_id in rel_ids:
        i = rel_ids.index(cur_id)
        prev_id = rel_ids[i + 1] if i + 1 < len(rel_ids) else None

    scenarios = reg.list_scenarios(ws, suite_id=suite or None, limit=_ALL)
    want_status = status.upper() if status else None
    rows = []
    for scn in scenarios:
        sid = scn["scenario_id"]
        cur = _scenario_release_cell(reg, ws, sid, cur_id)
        prev = _scenario_release_cell(reg, ws, sid, prev_id)
        if agent and agent not in cur["agents"]:
            continue
        if want_status and cur["aggregate"] != want_status:
            continue
        rows.append({
            "scenario_id": sid,
            "suite_id": scn.get("suite_id"),
            "goal": scn.get("goal"),
            "current": cur,
            "previous": prev,
        })

    return {
        "view": "scenario_matrix",
        "workspace": ws,
        "current_release": cur_id,
        "previous_release": prev_id,
        "releases": rel_ids,
        "filters": {"agent": agent, "release": release, "suite": suite,
                    "status": want_status},
        "rows": rows,
        "row_count": len(rows),
    }


# =========================================================================
# View 3 -- Conversation inspector
# =========================================================================

def _looks_like_digest(s: Any) -> bool:
    return isinstance(s, str) and len(s) == 64 and all(
        c in "0123456789abcdef" for c in s)


def _parse_trace_bytes(data: bytes) -> Any:
    """Parse a trace child that may be a single JSON object OR JSONL (one span
    per line, ``voice_trace.jsonl``). Returns the parsed object/list; the
    renderer normalises + redacts."""
    text = data.decode("utf-8", "replace").strip()
    if not text:
        return []
    try:
        return json.loads(text)
    except ValueError:
        spans = []
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                spans.append(json.loads(line))
            except ValueError:
                continue
        return spans


# Manifests are tiny JSON; never JSON-parse a blob larger than this while
# resolving a rooted manifest's declared children (a large blob -- e.g. raw
# audio -- declares nothing).
_MANIFEST_SCAN_MAX_BYTES = 4 * 1024 * 1024


def _manifest_child_digests(store, digest: str) -> "set[str]":
    """The child artifact digests a manifest blob DECLARES: the ``sha256`` values
    of its ``artifacts`` map. Only small JSON blobs are parsed; a non-JSON or
    oversized blob declares nothing. Never raises."""
    try:
        if os.path.getsize(store.path_for(digest)) > _MANIFEST_SCAN_MAX_BYTES:
            return set()
    except OSError:
        return set()
    try:
        # Verified read: a manifest whose bytes no longer hash to its digest
        # (poisoned/bit-rot) declares no children rather than being trusted to
        # enumerate the reachable evidence set.
        man = store.get_json(digest, verify=True)
    except Exception:
        return set()
    if not isinstance(man, dict):
        return set()
    out: "set[str]" = set()
    for ref in (man.get("artifacts") or {}).values():
        sha = ref.get("sha256") if isinstance(ref, dict) else None
        if _looks_like_digest(sha):
            out.add(sha)
    return out


def evidence_digest_authorized(reg: Registry, ws: str, store, digest: str) -> bool:
    """Authorization gate for serving a content-addressed EVIDENCE blob by digest.
    True iff ``digest`` is reachable from a LIVE registry ROOT of workspace ``ws``:

      1. named directly by a workspace-scoped reference-edge row (registry root), or
      2. declared as a child artifact by a manifest that IS such a root -- one hop
         through the manifest's OWN ``artifacts`` map (e.g. the transcript/trace of
         a rooted conversation manifest).

    The content-addressed store is a SHARED blob pool keyed by digest, so blob
    presence is NEVER authority; and CAS lineage (the store's parent/child graph)
    is NEVER consulted -- an orphaned blob whose only root was deleted is
    unreachable. A non-digest string, or a workspace that never rooted the digest,
    is refused. (Existence of the blob is checked separately by the caller so an
    authorized-but-absent artifact is refused, never fabricated.)"""
    if store is None or not _looks_like_digest(digest):
        return False
    roots = reg.list_root_digests(ws)
    if digest in roots:
        return True
    # One transitive hop THROUGH a workspace-rooted manifest's declared artifacts.
    # This is registry authority (the row that names the manifest is scoped), not
    # CAS lineage: only artifacts the rooted manifest itself declares are trusted.
    for root in roots:
        if root == digest or not store.has(root):
            continue
        if digest in _manifest_child_digests(store, root):
            return True
    return False


def build_conversation_inspector(reg: Registry, ws: str, conversation_id: str,
                                 store=None) -> Optional[dict]:
    """One conversation = its manifest (origin + provenance + digests),
    transcript, trace spans (redaction respected downstream), per-dimension
    evaluations with rationale/citations, and reviewer decisions -- every number
    linking back to its source artifact digest (drill-to-evidence). Returns
    ``None`` when the conversation id is unknown (renders 404)."""
    conv = _row(reg.get_conversation(ws, conversation_id))
    if conv is None:
        return None
    run = _row(reg.get_run(ws, conv["run_id"])) if conv.get("run_id") else None
    scenario = _row(reg.get_scenario(ws, run["scenario_id"])) if run and run.get(
        "scenario_id") else None
    release = _row(reg.get_release(ws, run["release_id"])) if run and run.get(
        "release_id") else None

    # evaluations (per dimension) + their reviews
    evals = reg.list_evaluations(ws, conversation_id=conversation_id, limit=_ALL)
    eval_blocks = []
    for e in evals:
        reviews = reg.list_reviews(ws, evaluation_id=e["evaluation_id"], limit=_ALL)
        refs = _parse_json_field(e.get("evidence_refs"))
        eval_blocks.append({
            "evaluation_id": e["evaluation_id"],
            "evaluator_id": e.get("evaluator_id"),
            "dimension": e.get("dimension"),
            "status": e.get("status"),
            "evidence_refs": refs,
            "provenance": _parse_json_field(e.get("provenance")),
            "reviews": [dict(r) for r in reviews],
        })
    # assertion_runs carry the deterministic-vs-model lane + kind + reason
    araw = reg.list_assertion_runs(ws, conversation_id=conversation_id, limit=_ALL)
    assertion_runs = []
    for a in araw:
        assertion_runs.append({
            "assertion_run_id": a.get("assertion_run_id"),
            "assertion_id": a.get("assertion_id"),
            "kind": a.get("kind"),
            "dimension": a.get("dimension"),
            "deterministic": bool(a.get("deterministic")),
            "status": a.get("status"),
            "reason": a.get("reason"),
            "evidence_refs": _parse_json_field(a.get("evidence_refs")),
        })

    # resolve the conversation artifact (manifest + transcript + trace) by digest
    manifest = None
    transcript = None
    trace = None
    evidence_status = "none"
    digest = conv.get("artifact_digest")
    if digest and store is not None and _looks_like_digest(digest) and store.has(digest):
        try:
            # Verified read at the render boundary: a poisoned manifest blob is
            # treated as unresolved evidence, never rendered as authentic.
            manifest = store.get_json(digest, verify=True)
        except Exception:
            manifest = None
        if isinstance(manifest, dict):
            evidence_status = "resolved"
            children = manifest.get("artifacts") or {}
            for name, ref in children.items():
                csha = (ref or {}).get("sha256")
                if not (_looks_like_digest(csha) and store.has(csha)):
                    continue
                try:
                    raw = store.get_bytes(csha, verify=True)
                except Exception:
                    continue
                if name == "transcript":
                    transcript = _redact_transcript(
                        _parse_json_field(raw.decode("utf-8", "replace")))
                elif name == "trace":
                    trace = _redact_trace(_parse_trace_bytes(raw))
    elif digest:
        evidence_status = "unresolved"  # a digest is bound but not in this store

    return {
        "view": "conversation_inspector",
        "workspace": ws,
        "conversation": conv,
        "run": run,
        "scenario": scenario,
        "release": release,
        "origin": conv.get("origin"),
        "artifact_digest": digest,
        "evidence_status": evidence_status,
        "manifest": manifest if isinstance(manifest, dict) else None,
        "transcript": transcript,
        "trace": trace,
        "evaluations": eval_blocks,
        "assertion_runs": assertion_runs,
    }


_REDACTED = "[redacted]"
# Content-bearing fields a redacted span/segment might carry; all are scrubbed so
# redacted text can never reach the JSON mirror OR the HTML.
_SPAN_TEXT_FIELDS = ("text", "detail", "summary", "arguments", "result", "value")


def _redact_transcript(transcript: Any) -> Any:
    """Scrub the text of any transcript segment flagged ``redacted`` /
    ``text_redacted`` AT THE DATA LAYER, so the ``?format=json`` mirror is as safe
    as the HTML (redacted content never leaves the box in either surface)."""
    if isinstance(transcript, dict):
        out = dict(transcript)
        for key in ("segments", "utterances", "turns"):
            if isinstance(out.get(key), list):
                out[key] = [_redact_segment(s) for s in out[key]]
        return out
    if isinstance(transcript, list):
        return [_redact_segment(s) for s in transcript]
    return transcript


def _redact_segment(seg: Any) -> Any:
    if not isinstance(seg, dict):
        return seg
    if seg.get("redacted") or seg.get("text_redacted"):
        seg = dict(seg)
        if "text" in seg:
            seg["text"] = _REDACTED
    return seg


def _redact_trace(trace: Any) -> Any:
    """Scrub the content fields of any trace span flagged ``text_redacted`` at the
    data layer (invariant-preserving: the flag stays so the UI still labels it)."""
    if isinstance(trace, dict):
        out = dict(trace)
        for key in ("spans", "events"):
            if isinstance(out.get(key), list):
                out[key] = [_redact_span(s) for s in out[key]]
        return out
    if isinstance(trace, list):
        return [_redact_span(s) for s in trace]
    return trace


def _redact_span(sp: Any) -> Any:
    if not isinstance(sp, dict):
        return sp
    if sp.get("text_redacted"):
        sp = dict(sp)
        for f in _SPAN_TEXT_FIELDS:
            if f in sp:
                sp[f] = _REDACTED
    return sp


def _parse_json_field(v: Any) -> Any:
    if v in (None, ""):
        return None
    if isinstance(v, (dict, list)):
        return v
    try:
        return json.loads(v)
    except (ValueError, TypeError):
        return v  # opaque string; render as-is


# =========================================================================
# View 4 -- Failure clusters (by observable signature)
# =========================================================================

_ID_TOKEN = re.compile(r"\b(?:[0-9a-f]{8,}|[a-z]+[-_]?\d+|\d+)\b")
_WS = re.compile(r"\s+")


def _reason_class(reason: Optional[str]) -> str:
    """Normalise a failure reason to a short OBSERVABLE class: lowercase, strip
    concrete ids/digits/hex so ``cancel_appointment (appt_772) not called`` and
    ``... (appt_913) not called`` collapse to the same signature, then keep the
    leading words. This is a signature of what was OBSERVED, deliberately NOT a
    claimed root cause."""
    if not reason:
        return "unspecified"
    s = _ID_TOKEN.sub("#", reason.lower())
    s = _WS.sub(" ", s).strip()
    words = s.split(" ")
    return " ".join(words[:8]) or "unspecified"


def build_failure_clusters(reg: Registry, ws: str, *, dimension: Optional[str] = None,
                           kind: Optional[str] = None) -> dict:
    """Group FAILED evaluations + assertion_runs by observable failure signature
    = (dimension, assertion kind, reason-class), with counts and drill-through
    member lists. Labelled 'clusters by observable signature' -- never 'root
    cause' (GPT Pro §10 view 4)."""
    clusters: "OrderedDict[str, dict]" = OrderedDict()

    def _add(sig_dim, sig_kind, lane, reason_cls, member):
        key = f"{sig_dim}\t{sig_kind}\t{lane}\t{reason_cls}"
        c = clusters.get(key)
        if c is None:
            c = {"dimension": sig_dim, "kind": sig_kind, "lane": lane,
                 "reason_class": reason_cls, "count": 0, "members": []}
            clusters[key] = c
        c["count"] += 1
        c["members"].append(member)

    # failed assertion_runs: carry kind + reason + the deterministic lane
    for a in reg.list_assertion_runs(ws, dimension=dimension or None, limit=_ALL):
        if a.get("status") != "FAIL":
            continue
        if kind and a.get("kind") != kind:
            continue
        lane = "deterministic" if a.get("deterministic") else "model-judged"
        _add(a.get("dimension") or "unspecified", a.get("kind") or "assertion",
             lane, _reason_class(a.get("reason")), {
                 "conversation_id": a.get("conversation_id"),
                 "call_id": a.get("call_id"),
                 "assertion_id": a.get("assertion_id"),
                 "reason": a.get("reason"),
             })

    # failed evaluations without a per-assertion kind: cluster under "evaluation"
    if not kind or kind == "evaluation":
        for e in reg.list_evaluations(ws, dimension=dimension or None, limit=_ALL):
            if e.get("status") != "FAIL":
                continue
            prov = _parse_json_field(e.get("provenance"))
            reason = None
            if isinstance(prov, dict):
                reason = prov.get("reason") or prov.get("note")
            _add(e.get("dimension") or "unspecified", "evaluation",
                 (e.get("evaluator_id") or "evaluation"),
                 _reason_class(reason), {
                     "conversation_id": e.get("conversation_id"),
                     "evaluation_id": e.get("evaluation_id"),
                     "evaluator_id": e.get("evaluator_id"),
                 })

    ordered = sorted(clusters.values(),
                     key=lambda c: (-c["count"], c["dimension"], c["kind"]))
    return {
        "view": "failure_clusters",
        "workspace": ws,
        "label": "clusters by observable signature",
        "filters": {"dimension": dimension, "kind": kind},
        "clusters": ordered,
        "cluster_count": len(ordered),
        "failure_total": sum(c["count"] for c in ordered),
    }


# =========================================================================
# View 5 -- Suite health (CI-suite history from the fleet registry)
# =========================================================================

def _health_series_for(reg: Registry, ws: str, convs: List[dict]) -> dict:
    """Per-dimension failure rate over time for one ORIGIN bucket. Buckets by the
    conversation's UTC day (reusing trend.py's ``_day``); emits NO point for a
    day with no evaluated conversation, and marks a dimension 'not enough
    history' when fewer than 2 days carry data (mirrors trend.py honesty)."""
    # day -> dimension -> {"fail": n, "total": n}
    by_day: "OrderedDict[str, Dict[str, Dict[str, int]]]" = OrderedDict()
    conv_day = {}
    for c in convs:
        conv_day[c["conversation_id"]] = _utc_day(c.get("created_at"))
    evals = _evals_for_conversations(reg, ws, convs)
    for e in evals:
        day = conv_day.get(e.get("conversation_id"))
        d = e.get("dimension")
        if day is None or d not in DIMENSIONS:
            continue
        slot = by_day.setdefault(day, {})
        cell = slot.setdefault(d, {"fail": 0, "total": 0})
        cell["total"] += 1
        if e.get("status") == "FAIL":
            cell["fail"] += 1

    days = sorted(by_day)
    series = {}
    for d in DIMENSIONS:
        rows = []
        for day in days:
            cell = by_day[day].get(d)
            if not cell or cell["total"] == 0:
                continue  # no evaluated sample that day -> no fabricated point
            rows.append({"day": day, "total": cell["total"], "fail": cell["fail"],
                         "rate": cell["fail"] / cell["total"]})
        if len(rows) < 2:
            series[d] = {"enough_history": False, "days_with_data": len(rows),
                         "points": rows}
        else:
            series[d] = {"enough_history": True, "days_with_data": len(rows),
                         "points": rows}
    return series


def build_production_health(
    reg: Registry, ws: str, *, production_evidence: Optional[dict] = None
) -> dict:
    """Ingest counts, evaluated coverage, and per-dimension failure rates over
    time -- computed SEPARATELY for real and simulated conversations (invariant
    5: never merged), with trend.py's empty-day + not-enough-history honesty and
    NO blended quality number (GPT Pro §10 view 5)."""
    convs = reg.list_conversations(ws, limit=_ALL)
    # keep real / simulated (and any other origin) in separate buckets
    buckets: "OrderedDict[str, List[dict]]" = OrderedDict((o, []) for o in ORIGINS)
    for c in convs:
        buckets.setdefault(c.get("origin") or "unspecified", []).append(c)

    per_origin = OrderedDict()
    for origin, clist in buckets.items():
        evaluated = 0
        for c in clist:
            if reg.list_evaluations(ws, conversation_id=c["conversation_id"], limit=1):
                evaluated += 1
        per_origin[origin] = {
            "ingested": len(clist),
            "evaluated": evaluated,
            "coverage": (evaluated / len(clist)) if clist else None,
            "series": _health_series_for(reg, ws, clist) if clist else {},
        }

    releases = reg.list_releases(ws, limit=_ALL)
    markers = [{"release_id": r["release_id"], "day": _utc_day(r.get("created_at"))}
               for r in releases]
    days_present = sorted({_utc_day(c.get("created_at")) for c in convs
                           if c.get("created_at") is not None})

    model = {
        "view": "suite_health",
        "workspace": ws,
        "ingested_total": len(convs),
        "origins": per_origin,           # real / simulated separated
        "release_markers": markers,
        "days_of_history": len(days_present),
        "enough_history": len(days_present) >= 2,
    }
    # This is deliberately additive and remains outside every fleet aggregate.
    # The production schema has no workspace id, and the bridge opens a separate
    # DB read-only; assigning these sessions to ``ws`` or adding them to
    # ``ingested_total`` would silently conflate two storage authorities.
    if production_evidence is not None:
        model["production_evidence"] = production_evidence
    return model


# =========================================================================
# View 6 -- Failure records (read-only viewer over hotato.failure-record.v1)
# =========================================================================

# A record is addressed in the URL by a single, safe path segment (the on-disk
# directory or file name it lives under). Anything outside this alphabet, a bare
# ``.``/``..``, or a name with a separator is REJECTED (never sanitised) so a
# hostile id cannot select a file outside the records root.
_RECORD_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
# A share-safe Failure Record is small JSON (five lanes + evidence refs, never a
# payload/audio body). Cap the read so a stray large blob is never parsed here.
_RECORD_MAX_BYTES = 2 * 1024 * 1024


def records_root_for(home: str) -> str:
    """The read-only Failure Record directory for a registry ``home`` --
    ``<home>/records``. Each record is either ``<root>/<id>/failure-record.json``
    (the ``hotato record render --out`` layout) or a flat ``<root>/<id>.json``.
    The server only reads from here; it never creates or writes it."""
    return os.path.join(home, "records")


def _contained(root_real: str, candidate: str) -> Optional[str]:
    """The real path of ``candidate`` iff it resolves to a regular file strictly
    inside ``root_real`` (symlinks resolved). Returns ``None`` on any escape --
    a traversal id or a symlink pointing outside the records root is refused,
    never followed."""
    real = os.path.realpath(candidate)
    if real != root_real and not real.startswith(root_real + os.sep):
        return None
    if not os.path.isfile(real):
        return None
    return real


def _read_valid_record(path: str) -> Optional[Dict[str, Any]]:
    """Load ONE ``hotato.failure-record.v1`` from ``path`` if it is a small,
    well-formed, VALID record; otherwise ``None``. Validation runs the canonical
    :func:`validate_record` oracle (content address, five separate lanes, no
    aggregate score, share-safe privacy, no absolute paths) with no ``root`` so a
    portable record is accepted without its evidence files present. Nothing that
    fails to validate is ever shown."""
    try:
        if os.path.getsize(path) > _RECORD_MAX_BYTES:
            return None
        with _open_regular(path, "r", encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict) or doc.get("kind") != _FR_KIND:
        return None
    try:
        _validate_record(doc)
    except Exception:
        return None
    return doc


def _record_candidates(root: str, record_id: str) -> List[str]:
    return [
        os.path.join(root, record_id, "failure-record.json"),
        os.path.join(root, record_id + ".json"),
    ]


def _record_summary(record_id: str, doc: Dict[str, Any]) -> Dict[str, Any]:
    """The share-safe list row for one record: its URL-safe ref, content address,
    headline, subject, per-lane status (each separate, never blended), and the
    deterministic-gate/advisory statuses kept apart. Only fields the record
    already publishes -- no payload, no absolute path."""
    dims = doc.get("dimensions") or {}
    lane_status = OrderedDict(
        (lane, (dims.get(lane) or {}).get("status")) for lane in _FR_LANES)
    return {
        "record_id_ref": record_id,                     # URL routing id
        "record_id": doc.get("record_id"),              # content address
        "status": doc.get("status"),
        "headline": doc.get("headline"),
        "test_id": (doc.get("subject") or {}).get("test_id"),
        "origin": (doc.get("origin") or {}).get("kind"),
        "gate_status": (doc.get("gate") or {}).get("status"),
        "advisory_status": (doc.get("advisory") or {}).get("status"),
        "lane_status": lane_status,
    }


def build_records_list(home: str, ws: str) -> Dict[str, Any]:
    """List the validated Failure Records under ``<home>/records``. Reads the
    directory fresh on every call (read-only), skips anything that is not a
    small, valid ``hotato.failure-record.v1``, and never follows a symlink out of
    the root. An absent or empty directory yields an explicit empty list -- no
    record is ever fabricated."""
    root = records_root_for(home)
    records: List[Dict[str, Any]] = []
    if not os.path.isdir(root):
        return {"view": "failure_records", "workspace": ws,
                "records": records, "record_count": 0}
    root_real = os.path.realpath(root)
    try:
        names = sorted(os.listdir(root))
    except OSError:
        names = []
    seen: set = set()
    for name in names:
        full = os.path.join(root, name)
        if os.path.isdir(full):
            record_id = name
            path = os.path.join(full, "failure-record.json")
        elif name.endswith(".json"):
            record_id = name[:-5]
            path = full
        else:
            continue
        if record_id in seen or not _RECORD_ID_RE.match(record_id):
            continue
        real = _contained(root_real, path)
        if real is None:
            continue
        doc = _read_valid_record(real)
        if doc is None:
            continue
        seen.add(record_id)
        records.append(_record_summary(record_id, doc))
    records.sort(key=lambda r: r["record_id_ref"])
    return {"view": "failure_records", "workspace": ws,
            "records": records, "record_count": len(records)}


# =========================================================================
# View 7 -- Calls (the console feed over the derived score sidecar)
# =========================================================================

# The feed page is keyset-paginated from day one (I3): every page is one
# LIMIT-bounded query ordered by (last_event DESC, subject ASC); there is no
# OFFSET anywhere on this path.
_CALLS_DEFAULT_LIMIT = 50
_CALLS_MAX_LIMIT = 200
# The two evidence-clock provenance labels every feed timestamp carries (I5):
# a session's arrival stamp is the receiver's clock, never an evidence
# measurement; the per-hop ``at`` values come from evidence event timestamps.
_ARRIVAL_AUTHORITY = "received:arrival_clock"
_EVENT_AUTHORITY = "derived:event_timestamps"


def _console_paths(production_db: str) -> Tuple[str, str]:
    """``(production_path, console_path)`` for a selected evidence database."""
    from ..console_worker import default_console_path

    resolved = os.path.abspath(os.path.expanduser(production_db))
    return resolved, default_console_path(resolved)


def _open_console_ro(console_path: str, production_path: str) -> sqlite3.Connection:
    """Open the console sidecar READ-ONLY with the production evidence database
    ATTACHed read-only, so the calls feed is one SQL join across the two local
    sources with zero write capability.

    Discipline mirrors :mod:`hotato.serve.production_bridge`: both files must be
    regular files, both are opened ``mode=ro``, ``query_only`` is set, and the
    bridge's metadata-only authorizer is installed AFTER the attach -- it denies
    every write action (including any further ``ATTACH``) and refuses to read
    the production ``events.payload_json`` column, so this view can never touch
    payloads even by a future query mistake.  A sidecar or evidence database
    with a different schema version is refused (``ValueError``) with the
    rebuild instruction rather than rendered wrong.
    """
    from .production_bridge import _metadata_only_authorizer

    for label, path in (("console sidecar", console_path),
                        ("production database", production_path)):
        try:
            mode = os.lstat(path).st_mode
        except OSError as exc:
            raise ValueError(f"{label} is not readable: {path!r} ({exc})") from exc
        if not stat.S_ISREG(mode):
            raise ValueError(f"{label} must be a regular file: {path!r}")
    uri = Path(console_path).as_uri() + "?mode=ro"
    try:
        db = sqlite3.connect(uri, uri=True, timeout=5, isolation_level=None)
    except sqlite3.Error as exc:
        raise ValueError(f"could not open console sidecar read-only: {exc}") from exc
    db.row_factory = sqlite3.Row
    try:
        db.execute(
            "ATTACH DATABASE ? AS evidence",
            (Path(production_path).as_uri() + "?mode=ro",),
        )
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA busy_timeout=5000")
        db.set_authorizer(_metadata_only_authorizer)
        _verify_console_schema(db)
    except BaseException:
        db.close()
        raise
    return db


def _verify_console_schema(db: sqlite3.Connection) -> None:
    from ..console_store import SCHEMA_VERSION as _CONSOLE_SCHEMA_VERSION

    try:
        row = db.execute(
            "SELECT value FROM metadata WHERE key='console_schema_version'"
        ).fetchone()
    except sqlite3.Error as exc:
        raise ValueError("selected file is not a hotato console sidecar") from exc
    if row is None or row[0] != _CONSOLE_SCHEMA_VERSION:
        observed = None if row is None else row[0]
        raise ValueError(
            "console sidecar schema version " + repr(observed) + " does not "
            "match " + repr(_CONSOLE_SCHEMA_VERSION) + "; the sidecar is "
            "derived data -- regenerate it with hotato serve --production-db "
            "DB --rebuild-scores"
        )
    try:
        row = db.execute(
            "SELECT value FROM evidence.metadata "
            "WHERE key='production_schema_version'"
        ).fetchone()
    except sqlite3.Error as exc:
        raise ValueError(
            "selected database is not a hotato production evidence store"
        ) from exc
    if row is None or row[0] != "1":
        observed = None if row is None else row[0]
        raise ValueError(
            "unsupported production database schema version: " + repr(observed)
        )


def _window_epoch(value: Optional[str], label: str) -> Optional[float]:
    """A time-window bound as epoch seconds. Accepts epoch seconds or an
    RFC3339 timestamp; anything else is a refused usage error (400), never a
    silently ignored filter."""
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        pass
    from ..production import _parse_rfc3339

    try:
        return _parse_rfc3339(value).timestamp()
    except (TypeError, ValueError):
        raise ValueError(
            f"{label} must be epoch seconds or an RFC3339 timestamp, "
            f"got {value!r}"
        ) from None


def _decode_calls_cursor(cursor: Optional[str]) -> Optional[Tuple[float, str]]:
    if cursor is None:
        return None
    head, sep, subject = cursor.partition("~")
    if not sep:
        raise ValueError("invalid cursor: expected '<last_event>~<subject>'")
    try:
        return float(head), subject
    except ValueError:
        raise ValueError("invalid cursor: expected '<last_event>~<subject>'") from None


def _encode_calls_cursor(last_event: float, subject: str) -> str:
    return f"{last_event!r}~{subject}"


def _worst_dimension(dimensions: Any) -> Optional[Dict[str, Any]]:
    """The dimension with the largest measured magnitude -- a per-call worst
    case for the feed headline, NOT a blended score (each dimension keeps its
    own observation; nothing is averaged or weighted)."""
    best = None
    for kind in sorted(dimensions or {}):
        item = dimensions[kind]
        if not isinstance(item, dict):
            continue
        worst = item.get("worst_sec")
        if isinstance(worst, bool) or not isinstance(worst, (int, float)):
            continue
        if best is None or worst > best["worst_sec"]:
            best = {"dimension": kind, "worst_sec": worst}
    return best


def _candidate_total(dimensions: Any) -> int:
    total = 0
    for item in (dimensions or {}).values():
        if isinstance(item, dict) and isinstance(item.get("candidate_count"), int):
            total += item["candidate_count"]
    return total


def _round3(value: Optional[float]) -> Optional[float]:
    return None if value is None else round(value, 3)


def _call_latency(db: sqlite3.Connection, subject: str) -> Dict[str, Any]:
    """This call's per-hop latency summary from the sidecar's hop rows (PK-
    indexed by subject): nearest-rank p50/p95 over the hops that carry a
    latency, the evidence-clock timestamp of the first hop, and the set of
    declared authorities so a vendor-reported figure never hides behind the
    percentile (I5)."""
    rows = db.execute(
        "SELECT at,latency_ms,authority FROM latency_hops WHERE subject=? "
        "ORDER BY seq",
        (subject,),
    ).fetchall()
    values = [
        float(r["latency_ms"]) for r in rows if r["latency_ms"] is not None
    ]
    return {
        "hop_count": len(values),
        "p50_ms": _round3(_nearest_rank(values, 0.50)),
        "p95_ms": _round3(_nearest_rank(values, 0.95)),
        "authorities": sorted({r["authority"] for r in rows}),
        "first_event_at": rows[0]["at"] if rows else None,
        "method": "nearest-rank",
    }


def _lane_completeness(evidence_json: Any, required_json: Any) -> Dict[str, Any]:
    """Evidence-lane completeness for one session, through the bridge's own
    strict lane parser. A malformed manifest is a visible ``invalid`` marker on
    that row -- refused loudly, never smoothed into a completeness number."""
    from .production_bridge import ProductionBridgeError, _evidence, _required_lanes

    try:
        lanes = _evidence(evidence_json)
        required = _required_lanes(required_json)
    except ProductionBridgeError as exc:
        return {"status": "invalid", "detail": str(exc)}
    missing = [
        lane for lane in required if lanes[lane]["availability"] != "available"
    ]
    return {
        "status": "complete" if not missing else "incomplete",
        "required": len(required),
        "available_required": len(required) - len(missing),
        "missing": missing,
    }


def _calls_feed_shell(ws: str, filters: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "view": "calls_feed",
        "workspace": ws,
        "configured": False,
        "source": None,
        "sidecar": {"path": None, "present": False},
        "contracts": None,
        "filters": filters,
        "trends": None,
        "latency_distribution": None,
        "rows": [],
        "row_count": 0,
        "page": {"limit": filters["limit"], "cursor": filters["cursor"],
                 "next_cursor": None},
    }


def _contracts_protecting(reg: Optional[Registry], ws: str) -> Optional[Dict[str, Any]]:
    """The feed header's "N contracts protecting this agent" count (R9): a
    read-only ``COUNT(*)`` over the fleet registry's EXISTING ``contracts``
    table for this workspace -- the same table ``hotato fleet`` registration
    and the pin route write through, so the number is the store of record, not
    a parallel tally. ``None`` when the caller supplied no registry handle."""
    if reg is None:
        return None
    row = reg._one(
        "SELECT COUNT(*) AS c FROM contracts WHERE workspace_id=?", (ws,))
    count = int(dict(row)["c"]) if row is not None else 0
    return {
        "count": count,
        "source": "fleet-registry:contracts",
        "scope": "workspace",
    }


def build_calls_feed(ws: str, production_db: Optional[str], *,
                     reg: Optional[Registry] = None,
                     state: Optional[str] = None,
                     scorability: Optional[str] = None,
                     since: Optional[str] = None,
                     until: Optional[str] = None,
                     cursor: Optional[str] = None,
                     limit: Optional[str] = None) -> Dict[str, Any]:
    """The console call feed: the derived score sidecar (read-only) joined with
    the production evidence plane's session metadata, newest arrival first.

    SCORED, NOT_SCORABLE, and ERROR are all first-class rows -- a refused or
    errored session is never hidden and never shown as OK (I2). Filters (session
    ``state``, ``scorability``, ``since``/``until`` window) and the keyset
    ``cursor`` come from query params; a malformed filter or cursor raises
    ``ValueError`` (a 400, never a silently ignored filter). The trends block is
    computed over the whole filtered window with the same bounded queries.
    """
    try:
        page_limit = int(limit) if limit is not None else _CALLS_DEFAULT_LIMIT
    except (TypeError, ValueError):
        raise ValueError(f"limit must be an integer, got {limit!r}") from None
    if not 1 <= page_limit <= _CALLS_MAX_LIMIT:
        raise ValueError(f"limit must be 1..{_CALLS_MAX_LIMIT}")
    state = state.upper() if state else None
    scorability = scorability.upper() if scorability else None
    since_epoch = _window_epoch(since, "since")
    until_epoch = _window_epoch(until, "until")
    after = _decode_calls_cursor(cursor)
    filters = {"state": state, "scorability": scorability, "since": since,
               "until": until, "cursor": cursor, "limit": page_limit}

    model = _calls_feed_shell(ws, filters)
    if not production_db:
        return model
    production_path, console_path = _console_paths(production_db)
    model["configured"] = True
    model["contracts"] = _contracts_protecting(reg, ws)
    model["source"] = {
        "production_db": production_path,
        "console_db": console_path,
        "access": "sqlite-mode-ro",
    }
    model["sidecar"] = {"path": console_path,
                        "present": os.path.isfile(console_path)}
    if not model["sidecar"]["present"]:
        return model

    where = ["e.state != 'DELETED'"]
    params: List[Any] = []
    if state:
        where.append("e.state = ?")
        params.append(state)
    if scorability:
        where.append("s.state = ?")
        params.append(scorability)
    if since_epoch is not None:
        where.append("e.last_event >= ?")
        params.append(since_epoch)
    if until_epoch is not None:
        where.append("e.last_event <= ?")
        params.append(until_epoch)
    window_where, window_params = list(where), list(params)
    if after is not None:
        where.append(
            "(e.last_event < ? OR (e.last_event = ? AND s.subject > ?))"
        )
        params.extend([after[0], after[0], after[1]])

    db = _open_console_ro(console_path, production_path)
    try:
        picked = db.execute(
            "SELECT s.subject AS subject, s.state AS score_state, s.reason AS "
            "reason, s.session_state AS scored_session_state, s.event_count AS "
            "event_count, s.scorer_version AS scorer_version, s.config_sha256 "
            "AS config_sha256, s.dimensions_json AS dimensions_json, "
            "s.timing_json AS timing_json, e.state AS live_state, e.started AS "
            "started, e.ended AS ended, e.last_event AS last_event, "
            "e.evidence_json AS evidence_json, e.required_evidence_json AS "
            "required_evidence_json FROM scores s JOIN evidence.sessions e ON "
            "e.subject = s.subject WHERE " + " AND ".join(where) +
            " ORDER BY e.last_event DESC, s.subject ASC LIMIT ?",
            (*params, page_limit + 1),
        ).fetchall()
        has_more = len(picked) > page_limit
        picked = picked[:page_limit]
        model["rows"] = [_calls_feed_row(db, row) for row in picked]
        model["row_count"] = len(model["rows"])
        if has_more and picked:
            tail = picked[-1]
            model["page"]["next_cursor"] = _encode_calls_cursor(
                float(tail["last_event"]), tail["subject"])
        model["trends"] = _calls_trends(db, window_where, window_params)
        model["latency_distribution"] = _latency_distribution(
            db, window_where, window_params)
    finally:
        db.close()
    return model


def _calls_feed_row(db: sqlite3.Connection, row: sqlite3.Row) -> Dict[str, Any]:
    dimensions = _parse_json_field(row["dimensions_json"])
    timing = _parse_json_field(row["timing_json"])
    duration_ms = None
    if isinstance(timing, dict):
        end_to_end = timing.get("end_to_end_ms")
        if isinstance(end_to_end, (int, float)) and not isinstance(end_to_end, bool):
            duration_ms = float(end_to_end)
    latency = _call_latency(db, row["subject"])
    return {
        "subject": row["subject"],
        "score_state": row["score_state"],
        "reason": row["reason"],
        "session_state": row["live_state"],
        "scored_session_state": row["scored_session_state"],
        "event_count": row["event_count"],
        "scorer_version": row["scorer_version"],
        "config_sha256": row["config_sha256"],
        # evidence-clock anchor (first hop timestamp) beside the arrival stamp,
        # each labeled with its clock so neither masquerades as the other (I5)
        "evidence_time_at": latency["first_event_at"],
        "evidence_time_authority": _EVENT_AUTHORITY,
        "received_at": row["last_event"],
        "received_authority": _ARRIVAL_AUTHORITY,
        "duration_ms": duration_ms,
        "duration_authority": _EVENT_AUTHORITY if duration_ms is not None else None,
        "worst": _worst_dimension(dimensions),
        "candidate_total": _candidate_total(dimensions),
        "latency": latency,
        "evidence": _lane_completeness(row["evidence_json"],
                                       row["required_evidence_json"]),
    }


def _calls_trends(db: sqlite3.Connection, window_where: List[str],
                  window_params: List[Any]) -> Dict[str, Any]:
    """R8: volume, score-state split, candidate-moment share, and per-kind hop
    latency p50/p95 over the FILTERED window. Kinds are never pooled into one
    number (a model-hop latency and a turn duration are different measurements)
    and each kind states the declared authorities behind its values (I5)."""
    from ..console_store import SCORE_STATES

    joined = " AND ".join(window_where)
    states = {s: 0 for s in SCORE_STATES}
    for state_row in db.execute(
        "SELECT s.state, COUNT(*) FROM scores s JOIN evidence.sessions e ON "
        "e.subject = s.subject WHERE " + joined + " GROUP BY s.state",
        window_params,
    ):
        states[state_row[0]] = int(state_row[1])
    volume = sum(states.values())
    with_candidates = int(db.execute(
        "SELECT COUNT(*) FROM scores s JOIN evidence.sessions e ON "
        "e.subject = s.subject WHERE " + joined +
        " AND s.state = 'SCORED' AND s.reason IS NOT NULL",
        window_params,
    ).fetchone()[0])
    by_kind: Dict[str, Dict[str, Any]] = {}
    for hop in db.execute(
        "SELECT h.kind, h.latency_ms, h.authority FROM latency_hops h "
        "JOIN scores s ON s.subject = h.subject "
        "JOIN evidence.sessions e ON e.subject = h.subject "
        "WHERE " + joined + " AND h.latency_ms IS NOT NULL",
        window_params,
    ):
        slot = by_kind.setdefault(hop[0], {"values": [], "authorities": set()})
        slot["values"].append(float(hop[1]))
        slot["authorities"].add(hop[2])
    scored = states.get("SCORED", 0)
    # The same scored-call floor as the latency distribution panel: under it
    # the strip keeps each kind's count and withholds p50/p95.
    measured = scored >= LATENCY_MIN_SCORED_CALLS
    hop_latency = {
        kind: {
            "count": len(slot["values"]),
            "status": "MEASURED" if measured else "INCONCLUSIVE",
            "p50_ms": (_round3(_nearest_rank(slot["values"], 0.50))
                       if measured else None),
            "p95_ms": (_round3(_nearest_rank(slot["values"], 0.95))
                       if measured else None),
            "authorities": sorted(slot["authorities"]),
        }
        for kind, slot in sorted(by_kind.items())
    }
    return {
        "volume": volume,
        "states": states,
        "with_candidate_moments": with_candidates,
        "candidate_share": (with_candidates / scored) if scored else None,
        "hop_latency_ms": hop_latency,
        "method": "nearest-rank",
        "provenance": (
            "computed over the filtered window from the sidecar's evidence-"
            "derived rows; each hop kind keeps its own percentile and states "
            "its declared authorities; under %d scored calls p50/p95 are "
            "withheld (INCONCLUSIVE)" % LATENCY_MIN_SCORED_CALLS
        ),
    }


# The latency distribution panel (W2.5b): the five nearest-rank percentiles it
# reports, and the scored-call floor below which it reports INCONCLUSIVE and
# no percentile at all (a handful of calls is not a distribution).
LATENCY_PERCENTILES = (("p5", 0.05), ("p25", 0.25), ("p50", 0.50),
                       ("p75", 0.75), ("p95", 0.95))
LATENCY_MIN_SCORED_CALLS = 5


def _latency_distribution(db: sqlite3.Connection, window_where: List[str],
                          window_params: List[Any]) -> Dict[str, Any]:
    """W2.5b: the per-kind hop-latency distribution over the SCORED calls in
    the filtered window -- P5/P25/P50/P75/P95, nearest-rank, with ``n`` (hop
    values) and ``calls`` (scored calls contributing) beside every kind.

    Kinds are never pooled. Under :data:`LATENCY_MIN_SCORED_CALLS` scored
    calls the panel (and any kind with fewer contributing calls) is
    ``INCONCLUSIVE`` and carries NO percentile -- the counts are shown, the
    percentiles are withheld rather than read off a handful of values."""
    joined = " AND ".join(window_where)
    scored_calls = int(db.execute(
        "SELECT COUNT(*) FROM scores s JOIN evidence.sessions e ON "
        "e.subject = s.subject WHERE " + joined + " AND s.state = 'SCORED'",
        window_params,
    ).fetchone()[0])
    by_kind: Dict[str, Dict[str, Any]] = {}
    for hop in db.execute(
        "SELECT h.kind, h.latency_ms, h.authority, h.subject FROM latency_hops h "
        "JOIN scores s ON s.subject = h.subject "
        "JOIN evidence.sessions e ON e.subject = h.subject "
        "WHERE " + joined + " AND s.state = 'SCORED' "
        "AND h.latency_ms IS NOT NULL",
        window_params,
    ):
        slot = by_kind.setdefault(
            hop[0], {"values": [], "authorities": set(), "subjects": set()})
        slot["values"].append(float(hop[1]))
        slot["authorities"].add(hop[2])
        slot["subjects"].add(hop[3])
    panel_ok = scored_calls >= LATENCY_MIN_SCORED_CALLS
    kinds = {}
    for kind, slot in sorted(by_kind.items()):
        calls = len(slot["subjects"])
        ok = panel_ok and calls >= LATENCY_MIN_SCORED_CALLS
        item: Dict[str, Any] = {
            "status": "MEASURED" if ok else "INCONCLUSIVE",
            "n": len(slot["values"]),
            "calls": calls,
            "authorities": sorted(slot["authorities"]),
            "percentiles_ms": None,
        }
        if ok:
            item["percentiles_ms"] = {
                name: _round3(_nearest_rank(slot["values"], q))
                for name, q in LATENCY_PERCENTILES
            }
        kinds[kind] = item
    return {
        "status": "MEASURED" if panel_ok else "INCONCLUSIVE",
        "scored_calls": scored_calls,
        "min_scored_calls": LATENCY_MIN_SCORED_CALLS,
        "percentiles": [name for name, _q in LATENCY_PERCENTILES],
        "method": "nearest-rank",
        "kinds": kinds,
        "provenance": (
            "hop latencies of the SCORED calls in the filtered window; each "
            "kind keeps its own distribution and states its declared "
            "authorities; under %d scored calls no percentile is reported"
            % LATENCY_MIN_SCORED_CALLS
        ),
    }


def build_call_detail(ws: str, production_db: Optional[str],
                      subject: str) -> Optional[Dict[str, Any]]:
    """One call's full derived record: per-dimension observations (never
    blended), the ranked candidate moments with their measured magnitudes, the
    timing waterfall (turn spans + per-hop rows, each carrying its declared
    authority -- derived vs reported is rendered, never flattened), scorer
    version + config hash, the session's evidence-lane completeness, and the
    local audio reference when the evidence names one. Returns ``None`` (a 404)
    when the console is not configured, the sidecar is absent, or the subject
    has no derived record."""
    if not production_db or not subject:
        return None
    production_path, console_path = _console_paths(production_db)
    if not os.path.isfile(console_path):
        return None
    db = _open_console_ro(console_path, production_path)
    try:
        row = db.execute(
            "SELECT * FROM scores WHERE subject=?", (subject,)
        ).fetchone()
        if row is None:
            return None
        hops = db.execute(
            "SELECT seq,kind,at,latency_ms,authority,source,event_id "
            "FROM latency_hops WHERE subject=? ORDER BY seq",
            (subject,),
        ).fetchall()
        sess = db.execute(
            "SELECT state,started,ended,last_event,finalized_at,"
            "finalization_reason,event_count,evidence_json,"
            "required_evidence_json FROM evidence.sessions WHERE subject=?",
            (subject,),
        ).fetchone()
        latency = _call_latency(db, subject)
    finally:
        db.close()

    dimensions = _parse_json_field(row["dimensions_json"])
    candidates = _parse_json_field(row["candidates_json"])
    score = {
        "subject": row["subject"],
        "state": row["state"],
        "reason": row["reason"],
        "session_state": row["session_state"],
        "evidence_sha256": row["evidence_sha256"],
        "event_count": row["event_count"],
        "scorer_version": row["scorer_version"],
        "config_sha256": row["config_sha256"],
        "config": _parse_json_field(row["config_json"]),
        "dimensions": dimensions,
        "candidates": _ranked_candidates(candidates),
        "timing": _parse_json_field(row["timing_json"]),
        "audio": _parse_json_field(row["audio_json"]),
        "hops": [
            {
                "seq": hop["seq"],
                "kind": hop["kind"],
                "at": hop["at"],
                "latency_ms": hop["latency_ms"],
                "authority": hop["authority"],
                "source": hop["source"],
                "event_id": hop["event_id"],
            }
            for hop in hops
        ],
    }

    session = None
    if sess is not None:
        session = {
            "state": sess["state"],
            "started": sess["started"],
            "ended": sess["ended"],
            "last_event": sess["last_event"],
            "received_authority": _ARRIVAL_AUTHORITY,
            "finalized_at": sess["finalized_at"],
            "finalization_reason": sess["finalization_reason"],
            "event_count": sess["event_count"],
            "completeness": _lane_completeness(
                sess["evidence_json"], sess["required_evidence_json"]),
        }
        if sess["state"] in ("COMPLETE", "DEGRADED"):
            # R11: a finalized session is exportable as an offline-verifiable
            # regression candidate through the EXISTING production CLI path
            # (`ProductionStore.export_regression_candidate`, which itself
            # refuses a non-finalized session); the exact command for THIS
            # session and database is surfaced only where that path holds.
            session["export_regression"] = {
                "command": ("hotato production export-regression %s --out "
                            "regression/%s --db %s"
                            % (shlex.quote(subject), shlex.quote(subject),
                               shlex.quote(production_path))),
                "source": "production.export_regression_candidate",
            }
        from .production_bridge import ProductionBridgeError, _evidence, _required_lanes

        try:
            session["evidence"] = _evidence(sess["evidence_json"])
            session["required_evidence_lanes"] = _required_lanes(
                sess["required_evidence_json"])
        except ProductionBridgeError:
            session["evidence"] = None
            session["required_evidence_lanes"] = None

    return {
        "view": "call_detail",
        "workspace": ws,
        "subject": subject,
        "worst": _worst_dimension(dimensions),
        "score": score,
        "session": session,
        "latency": latency,
        "source": {
            "production_db": production_path,
            "console_db": console_path,
            "access": "sqlite-mode-ro",
        },
    }


# =========================================================================
# View 8 -- Trends (per-day tiles over the console sidecar)
# =========================================================================

_TRENDS_DEFAULT_DAYS = 14
_TRENDS_MAX_DAYS = 90
_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DAY_SEC = 86400
_FIRST_DAY_EPOCH = -62135596800  # 0001-01-01T00:00:00Z


def _trend_day(epoch: float) -> str:
    """UTC day (YYYY-MM-DD) of an epoch by date arithmetic, not time.gmtime:
    Windows refuses gmtime for any instant before 1970."""
    import datetime as _dt
    return (_dt.date(1970, 1, 1) + _dt.timedelta(days=int(epoch // _DAY_SEC))).isoformat()


def _day_start_epoch(day: str, label: str) -> int:
    """Midnight UTC of a ``YYYY-MM-DD`` day as epoch seconds; anything else is
    a refused usage error (400), never a silently substituted day."""
    import calendar
    import time as _time

    if not isinstance(day, str) or not _DAY_RE.match(day):
        raise ValueError(f"{label} must be a UTC day YYYY-MM-DD, got {day!r}")
    try:
        return calendar.timegm(_time.strptime(day, "%Y-%m-%d"))
    except ValueError:
        raise ValueError(f"{label} must be a UTC day YYYY-MM-DD, got {day!r}") from None


def _trends_shell(ws: str, window: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "view": "console_trends",
        "workspace": ws,
        "configured": False,
        "source": None,
        "sidecar": {"path": None, "present": False},
        "window": window,
        "day_authority": _ARRIVAL_AUTHORITY,
        "incident_kinds": [],
        "days": [],
        "days_with_data": 0,
        "latest_day_with_data": None,
        "definitions": {
            "calls_scored": "sessions whose derived score record is SCORED "
                            "(NOT_SCORABLE and ERROR are counted separately)",
            "incidents": "candidate moments the deterministic scorer surfaced "
                         "on that day's SCORED calls, counted per scan kind",
            "no_data": "a day with no score record reads no data (null in "
                       "JSON), never 0; incidents read no data on a day with "
                       "no SCORED call",
            "day": "UTC day of the session's arrival stamp",
        },
    }


def build_console_trends(ws: str, production_db: Optional[str], *,
                         days: Optional[str] = None,
                         end: Optional[str] = None,
                         now: Optional[float] = None) -> Dict[str, Any]:
    """W2.5a: per-day tiles over the console sidecar -- calls scored and
    incidents (scorer-surfaced candidate moments) by type, one tile per UTC
    day of the window, oldest first.

    A day with no score record carries ``has_data: false`` and ``null`` for
    every count: it reads "no data", never 0. A day with records but no
    SCORED call has ``calls_scored: 0`` (a measured count) and ``incidents:
    null`` (nothing was measured). ``days`` (1..90, default 14) and ``end``
    (``YYYY-MM-DD``, default the server's current UTC day) shape the window;
    a malformed value raises ``ValueError`` (a 400)."""
    import time as _time

    try:
        span = int(days) if days is not None else _TRENDS_DEFAULT_DAYS
    except (TypeError, ValueError):
        raise ValueError(f"days must be an integer, got {days!r}") from None
    if not 1 <= span <= _TRENDS_MAX_DAYS:
        raise ValueError(f"days must be 1..{_TRENDS_MAX_DAYS}")
    if end is not None:
        end_start = _day_start_epoch(end, "end")
        end_source = "query"
    else:
        clock = _time.time() if now is None else float(now)
        end_start = _day_start_epoch(_utc_day(clock), "end")
        end_source = "server_clock_utc"
    start = end_start - (span - 1) * _DAY_SEC
    if start < _FIRST_DAY_EPOCH:
        raise ValueError(f"end {end!r} with days={span} starts before "
                         "0001-01-01")
    try:
        day_list = [_trend_day(start + i * _DAY_SEC) for i in range(span)]
    except (OverflowError, OSError, ValueError):
        raise ValueError(f"end {end!r} with days={span} reaches outside the "
                         "representable calendar") from None
    window = {"days": span, "start": day_list[0], "end": day_list[-1],
              "end_source": end_source}

    model = _trends_shell(ws, window)
    if not production_db:
        return model
    production_path, console_path = _console_paths(production_db)
    model["configured"] = True
    model["source"] = {"production_db": production_path,
                       "console_db": console_path, "access": "sqlite-mode-ro"}
    model["sidecar"] = {"path": console_path,
                        "present": os.path.isfile(console_path)}
    if not model["sidecar"]["present"]:
        return model

    from ..console_store import SCORE_STATES

    db = _open_console_ro(console_path, production_path)
    try:
        rows = db.execute(
            "SELECT s.state AS state, s.dimensions_json AS dimensions_json, "
            "e.last_event AS last_event FROM scores s JOIN evidence.sessions e "
            "ON e.subject = s.subject WHERE e.state != 'DELETED' AND "
            "e.last_event >= ? AND e.last_event < ?",
            (start, end_start + _DAY_SEC),
        ).fetchall()
        latest = db.execute(
            "SELECT MAX(e.last_event) FROM scores s JOIN evidence.sessions e "
            "ON e.subject = s.subject WHERE e.state != 'DELETED'"
        ).fetchone()[0]
    finally:
        db.close()

    per_day: Dict[str, Dict[str, Any]] = {}
    kinds: set = set()
    for row in rows:
        day = _trend_day(float(row["last_event"]))
        slot = per_day.setdefault(day, {"states": {s: 0 for s in SCORE_STATES},
                                        "incidents": {}})
        slot["states"][row["state"]] = slot["states"].get(row["state"], 0) + 1
        if row["state"] != "SCORED":
            continue
        dimensions = _parse_json_field(row["dimensions_json"])
        for kind, item in (dimensions or {}).items():
            if not isinstance(item, dict):
                continue
            count = item.get("candidate_count")
            if isinstance(count, bool) or not isinstance(count, int):
                continue
            kinds.add(kind)
            slot["incidents"][kind] = slot["incidents"].get(kind, 0) + count

    ordered_kinds = sorted(kinds)
    tiles = []
    for day in day_list:
        slot = per_day.get(day)
        if slot is None:
            tiles.append({"day": day, "has_data": False, "calls": None,
                          "states": None, "calls_scored": None,
                          "incidents": None, "incident_total": None})
            continue
        scored = slot["states"].get("SCORED", 0)
        incidents = None
        if scored:
            incidents = {k: slot["incidents"].get(k, 0) for k in ordered_kinds}
        tiles.append({
            "day": day,
            "has_data": True,
            "calls": sum(slot["states"].values()),
            "states": slot["states"],
            "calls_scored": scored,
            "incidents": incidents,
            "incident_total": None if incidents is None else sum(incidents.values()),
        })
    model["incident_kinds"] = ordered_kinds
    model["days"] = tiles
    model["days_with_data"] = sum(1 for t in tiles if t["has_data"])
    model["latest_day_with_data"] = (
        None if latest is None else _trend_day(float(latest)))
    return model


# =========================================================================
# View 9 -- Review queue (flagged calls awaiting a human pass/fail label)
# =========================================================================

_REVIEW_DEFAULT_LIMIT = 50
_REVIEW_MAX_LIMIT = 200


def _flagged_rubrics(dimensions: Any) -> List[Dict[str, Any]]:
    """The scan kinds that flagged this call (candidate_count > 0), in kind
    order. Each is a rubric a reviewer can label pass or fail."""
    out = []
    for kind in sorted(dimensions or {}):
        item = dimensions[kind]
        if not isinstance(item, dict):
            continue
        count = item.get("candidate_count")
        if isinstance(count, bool) or not isinstance(count, int) or count <= 0:
            continue
        out.append({"rubric_id": kind, "candidate_count": count,
                    "worst_sec": item.get("worst_sec")})
    return out


def flagged_call(ws: str, production_db: Optional[str],
                 subject: str) -> Optional[Dict[str, Any]]:
    """One call's review-queue entry (score identity + flagged rubrics), or
    ``None`` when the console is not wired, the sidecar is absent, or the
    subject has no score record. A record that is not SCORED, or SCORED with
    no candidate moment, comes back with ``flagged: []``."""
    if not production_db or not subject:
        return None
    production_path, console_path = _console_paths(production_db)
    if not os.path.isfile(console_path):
        return None
    db = _open_console_ro(console_path, production_path)
    try:
        row = db.execute(
            "SELECT subject,state,reason,evidence_sha256,scorer_version,"
            "config_sha256,dimensions_json FROM scores WHERE subject=?",
            (subject,),
        ).fetchone()
    finally:
        db.close()
    if row is None:
        return None
    dimensions = _parse_json_field(row["dimensions_json"])
    return {
        "subject": row["subject"],
        "score_state": row["state"],
        "reason": row["reason"],
        "evidence_sha256": row["evidence_sha256"],
        "scorer_version": row["scorer_version"],
        "config_sha256": row["config_sha256"],
        "flagged": (_flagged_rubrics(dimensions)
                    if row["state"] == "SCORED" else []),
    }


def build_review_queue(ws: str, production_db: Optional[str], labels_dir: str,
                       *, limit: Optional[str] = None) -> Dict[str, Any]:
    """W2.6a: the human review queue -- SCORED calls the deterministic scorer
    flagged (at least one candidate moment), newest arrival first, each with
    the rubrics (scan kinds) that flagged it and every label already recorded
    for it from ``labels_dir`` (one JSON file per label; the queue only READS
    that directory here). Nothing on this path writes a label."""
    from .. import review_labels as _rl

    try:
        page_limit = int(limit) if limit is not None else _REVIEW_DEFAULT_LIMIT
    except (TypeError, ValueError):
        raise ValueError(f"limit must be an integer, got {limit!r}") from None
    if not 1 <= page_limit <= _REVIEW_MAX_LIMIT:
        raise ValueError(f"limit must be 1..{_REVIEW_MAX_LIMIT}")

    loaded = _rl.read_labels_tolerant(labels_dir)
    model: Dict[str, Any] = {
        "view": "review_queue",
        "workspace": ws,
        "configured": False,
        "source": None,
        "sidecar": {"path": None, "present": False},
        "labels": {
            "dir": labels_dir,
            "schema": _rl.SCHEMA,
            "count": len(loaded["labels"]),
            "unreadable": loaded["unreadable"],
            "calibrate": "hotato rubric calibrate --review-labels "
                         + shlex.quote(labels_dir),
        },
        "limit": page_limit,
        "flagged_total": 0,
        "rows": [],
        "row_count": 0,
        "labels_written_by": "POST /review/<subject>/label only (a person "
                             "submits the form); no view and no worker "
                             "writes a label",
    }
    if not production_db:
        return model
    production_path, console_path = _console_paths(production_db)
    model["configured"] = True
    model["source"] = {"production_db": production_path,
                       "console_db": console_path, "access": "sqlite-mode-ro"}
    model["sidecar"] = {"path": console_path,
                        "present": os.path.isfile(console_path)}
    if not model["sidecar"]["present"]:
        return model

    flagged_where = ("e.state != 'DELETED' AND s.state = 'SCORED' AND "
                     "s.reason IS NOT NULL")
    db = _open_console_ro(console_path, production_path)
    try:
        model["flagged_total"] = int(db.execute(
            "SELECT COUNT(*) FROM scores s JOIN evidence.sessions e ON "
            "e.subject = s.subject WHERE " + flagged_where).fetchone()[0])
        picked = db.execute(
            "SELECT s.subject AS subject, s.reason AS reason, "
            "s.evidence_sha256 AS evidence_sha256, s.dimensions_json AS "
            "dimensions_json, e.last_event AS last_event FROM scores s JOIN "
            "evidence.sessions e ON e.subject = s.subject WHERE "
            + flagged_where + " ORDER BY e.last_event DESC, s.subject ASC "
            "LIMIT ?",
            (page_limit,),
        ).fetchall()
    finally:
        db.close()

    by_subject: Dict[str, List[Dict[str, Any]]] = {}
    for label in loaded["labels"]:
        by_subject.setdefault(label["subject"], []).append(label)
    rows = []
    for row in picked:
        flagged = _flagged_rubrics(_parse_json_field(row["dimensions_json"]))
        if not flagged:
            continue
        labels = sorted(by_subject.get(row["subject"], []),
                        key=lambda lab: (lab["created_at"], lab["label_id"]))
        rows.append({
            "subject": row["subject"],
            "reason": row["reason"],
            "evidence_sha256": row["evidence_sha256"],
            "received_at": row["last_event"],
            "received_authority": _ARRIVAL_AUTHORITY,
            "flagged": flagged,
            "labels": labels,
            "label_count": len(labels),
        })
    model["rows"] = rows
    model["row_count"] = len(rows)
    return model


def _ranked_candidates(candidates: Any) -> List[Dict[str, Any]]:
    """The stored candidate list (already salience-ranked by the scorer) with a
    plain-English timing sentence added per candidate -- built only from the
    measured numbers the candidate already carries."""
    if not isinstance(candidates, list):
        return []
    from ..scan import candidate_plain_english

    out = []
    for item in candidates:
        if not isinstance(item, dict):
            continue
        enriched = dict(item)
        try:
            enriched["plain_english"] = candidate_plain_english(item)
        except Exception:
            enriched["plain_english"] = None
        out.append(enriched)
    return out


# =========================================================================
# View 6 (continued) -- one Failure Record by id
# =========================================================================


def build_record_detail(home: str, record_id: str) -> Optional[Dict[str, Any]]:
    """Resolve ONE Failure Record by its URL-safe ``record_id`` and return the
    validated canonical record dict, or ``None`` when the id is unsafe, escapes
    the records root, is absent, or fails validation. The returned dict is the
    canonical ``hotato.failure-record.v1`` -- the same object the JSON mirror and
    the HTML view both render (one record, one source of truth)."""
    if not _RECORD_ID_RE.match(record_id or ""):
        return None
    root = records_root_for(home)
    if not os.path.isdir(root):
        return None
    root_real = os.path.realpath(root)
    for candidate in _record_candidates(root, record_id):
        real = _contained(root_real, candidate)
        if real is None:
            continue
        doc = _read_valid_record(real)
        if doc is not None:
            return doc
    return None



# =========================================================================
# View 10 -- Alerts (production alert transitions + monitor alert log)
# =========================================================================

_ALERTS_DEFAULT_LIMIT = 200
_ALERTS_MAX_LIMIT = 10_000


def build_alerts_view(ws: str, production_db: Optional[str],
                      monitor_store: Optional[str], *,
                      limit: Optional[str] = None) -> Dict[str, Any]:
    """W2.5c: every stored alert transition, newest first, from the two places
    alerts are kept: the transitions ``hotato production alerts`` stores in
    the production evidence database (``--production-db``), and the
    FIRING / RESOLVED lines ``hotato monitor run`` appends to its store's
    ``alerts.jsonl`` (``--monitor-store``). Each source keeps its own rows and
    counts; a source that is not wired reads ``configured: false``, never an
    empty list presented as "no alerts". A malformed ``limit`` is a 400."""
    try:
        n = int(limit) if limit is not None else _ALERTS_DEFAULT_LIMIT
    except (TypeError, ValueError):
        raise ValueError(f"limit must be an integer, got {limit!r}") from None
    if not 1 <= n <= _ALERTS_MAX_LIMIT:
        raise ValueError(f"limit must be 1..{_ALERTS_MAX_LIMIT}")
    model: Dict[str, Any] = {
        "view": "alerts",
        "workspace": ws,
        "limit": n,
        "production": {"configured": False},
        "monitor": {"configured": False},
    }
    if production_db:
        from .production_bridge import read_alert_transitions

        prod = read_alert_transitions(production_db, limit=n)
        model["production"] = dict(prod, configured=True)
    if monitor_store:
        from ..monitor_trends import build_monitor_alerts

        mon = build_monitor_alerts(monitor_store, limit=n)
        model["monitor"] = dict(mon, configured=True)
    return model


# =========================================================================
# View 11 -- Monitor trends (per-day tiles + drift over a monitor store)
# =========================================================================

def build_monitor_view(ws: str, monitor_store: Optional[str], *,
                       days: Optional[str] = None, end: Optional[str] = None,
                       agent: Optional[str] = None,
                       now: Optional[float] = None) -> Dict[str, Any]:
    """Per-day tiles over the ``hotato monitor`` store (calls, Voice
    Stability Score, incidents by type, alerts fired) and the drift rules'
    status, the same model ``hotato monitor trends --format json`` prints."""
    if not monitor_store:
        return {"view": "monitor_trends", "workspace": ws, "configured": False}
    from ..monitor_trends import build_monitor_trends

    model = build_monitor_trends(monitor_store, days=days, end=end,
                                 agent=agent, now=now)
    model["workspace"] = ws
    model["configured"] = True
    return model
