"""Run the battery against every target, N repeats each, and aggregate.

For each target, scenario and repeat: capture the call (via the target's
adapter), keep the recording under ``<out>/captures/``, measure it
(:mod:`hotato.leaderboard.measure`), and record one run row. Per target and
scenario every metric is aggregated over its scored probes:

* durations (``*_sec``) -> ``median_sec``, ``p25_sec``, ``p75_sec``,
  ``iqr_sec`` (the spread), ``min_sec``, ``max_sec`` and ``n``;
* outcomes (booleans) -> ``rate`` = ``k / n``.

There is no blended score. Rows are ordered by the battery's first headline
column and every headline column carries its own rank. Every target row carries
a ``stamp`` with the run date, the hotato version, the battery version and the
sha256 of the target's published config, so each number names what produced it.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import re
import statistics
from typing import Any, Dict, List, Optional

from .. import __version__
from .._engine.score import ScoreConfig
from ..benchmark import _config_snapshot
from ..core import _stream_sha256
from . import battery as _battery
from . import measure as _measure
from . import sim as _sim
from . import targets as _targets

__all__ = ["RESULTS_SCHEMA", "DEFAULT_REPEATS", "run", "aggregate", "write_battery"]

RESULTS_SCHEMA = "hotato.leaderboard.results.v1"
DEFAULT_REPEATS = 5
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _canon_sha(obj: Any) -> str:
    text = json.dumps(obj, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _dump(path: str, obj: Any) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, indent=2, sort_keys=True)
        fh.write("\n")


def resolve_run_date(run_date: Optional[str]) -> str:
    if run_date is None:
        return _dt.datetime.now(_dt.timezone.utc).date().isoformat()
    if not isinstance(run_date, str) or not _DATE_RE.fullmatch(run_date):
        raise ValueError(f"run date must be YYYY-MM-DD, got {run_date!r}")
    _dt.date.fromisoformat(run_date)
    return run_date


def write_battery(out_dir: str, doc: Optional[Dict[str, Any]] = None) -> List[str]:
    """Write ``battery.json`` plus, per scenario, ``<id>/scenario.json`` (the
    battery entry with the agent setup and constants) and ``<id>/caller.wav``
    (the fixed-timeline caller stimulus). Returns the written paths."""
    doc = doc or _battery.battery()
    os.makedirs(out_dir, exist_ok=True)
    written = [os.path.join(out_dir, "battery.json")]
    _dump(written[0], doc)
    c = doc["constants"]
    for sc in doc["scenarios"]:
        d = os.path.join(out_dir, sc["id"])
        os.makedirs(d, exist_ok=True)
        stim = os.path.join(d, "caller.wav")
        timeline = _sim.write_stimulus(
            sc, stim, sample_rate=int(c["render_sample_rate"]),
            max_anchor_wait_sec=float(c["max_anchor_wait_sec"]))
        entry = dict(sc)
        entry["agent_setup"] = doc["agent_setup"]
        entry["constants"] = c
        entry["battery"] = {"id": doc["id"], "version": doc["version"]}
        entry["fixed_timeline_caller_sec"] = timeline["caller_segments"]
        sj = os.path.join(d, "scenario.json")
        _dump(sj, entry)
        written += [sj, stim]
    return written


def _num_stats(values: List[float]) -> Dict[str, Any]:
    vals = sorted(float(v) for v in values)
    if len(vals) >= 2:
        q1, _, q3 = statistics.quantiles(vals, n=4, method="inclusive")
    else:
        q1 = q3 = vals[0]
    return {
        "n": len(vals),
        "median_sec": round(statistics.median(vals), 3),
        "p25_sec": round(q1, 3),
        "p75_sec": round(q3, 3),
        "iqr_sec": round(q3 - q1, 3),
        "min_sec": round(vals[0], 3),
        "max_sec": round(vals[-1], 3),
    }


def _metric_agg(name: str, values: List[Any]) -> Dict[str, Any]:
    info = _battery.METRIC_INFO[name]
    base = {"metric": name, "unit": info["unit"], "better": info["better"]}
    if info["unit"] == "rate":
        bools = [bool(v) for v in values if v is not None]
        if not bools:
            return dict(base, n=0, k=0, rate=None)
        k = sum(bools)
        return dict(base, n=len(bools), k=k, rate=round(k / len(bools), 3))
    nums = [v for v in values if v is not None]
    if not nums:
        return dict(base, n=0, median_sec=None)
    return dict(base, **_num_stats(nums))


def aggregate(sc: Dict[str, Any], runs: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Aggregate one target's run rows for scenario ``sc``."""
    names: List[str] = []
    for p in sc["probes"]:
        for m in _battery.PROBE_METRICS[p["kind"]]:
            if m not in names:
                names.append(m)
    values: Dict[str, List[Any]] = {m: [] for m in names}
    statuses: Dict[str, int] = {}
    probe_not_scorable = 0
    for r in runs:
        statuses[r["status"]] = statuses.get(r["status"], 0) + 1
        for p in r.get("probes", []):
            if p["status"] != "scored":
                probe_not_scorable += 1
                continue
            for m, v in p["metrics"].items():
                values[m].append(v)
    return {
        "calls": len(runs),
        "calls_by_status": dict(sorted(statuses.items())),
        "probes_not_scorable": probe_not_scorable,
        "metrics": {m: _metric_agg(m, values[m]) for m in names},
    }


def _col_key(col: Dict[str, Any]) -> str:
    return f"{col['scenario']}.{col['metric']}"


def _sort_value(agg: Dict[str, Any]) -> Optional[float]:
    return agg.get("rate") if agg.get("unit") == "rate" else agg.get("median_sec")


def _rank(rows: List[Dict[str, Any]], key: str) -> List[str]:
    scored = [r for r in rows if _sort_value(r["headline"][key]) is not None]
    better = scored[0]["headline"][key]["better"] if scored else "lower"
    sign = -1.0 if better == "higher" else 1.0
    scored.sort(key=lambda r: (sign * _sort_value(r["headline"][key]), r["id"]))
    unscored = sorted((r for r in rows if _sort_value(r["headline"][key]) is None),
                      key=lambda r: r["id"])
    return [r["id"] for r in scored] + [r["id"] for r in unscored]


def _order(rows: List[Dict[str, Any]], columns: List[Dict[str, Any]]) -> List[str]:
    """Rows ordered by the headline columns in turn: the first column decides,
    each next one breaks a tie; a missing value sorts after every present one."""
    def key(r):
        parts = []
        for c in columns:
            v = _sort_value(r["headline"][c["key"]])
            sign = -1.0 if c["better"] == "higher" else 1.0
            parts.append((1, 0.0) if v is None else (0, sign * v))
        return (parts, r["id"])
    return [r["id"] for r in sorted(rows, key=key)]


def run(targets: List[Dict[str, Any]], out_dir: str, *, repeats: int = DEFAULT_REPEATS,
        run_date: Optional[str] = None, scenarios: Optional[List[str]] = None,
        progress=None) -> Dict[str, Any]:
    """Run the battery and write ``<out_dir>/results.json``. Returns the results."""
    if isinstance(repeats, bool) or not isinstance(repeats, int) or repeats < 1:
        raise ValueError(f"repeats must be an integer >= 1, got {repeats!r}")
    date = resolve_run_date(run_date)
    doc = _battery.battery()
    constants = doc["constants"]
    wanted = list(dict.fromkeys(scenarios or [s["id"] for s in doc["scenarios"]]))
    unknown = sorted(set(wanted) - {s["id"] for s in doc["scenarios"]})
    if unknown:
        raise ValueError(f"unknown scenario id(s) {unknown}; the battery has {_battery.scenario_ids()}")
    cfg = ScoreConfig()
    score_config = _config_snapshot(cfg)

    os.makedirs(out_dir, exist_ok=True)
    battery_dir = os.path.join(out_dir, "battery")
    write_battery(battery_dir, doc)

    stamp_base = {
        "run_date": date,
        "hotato_version": __version__,
        "battery_id": doc["id"],
        "battery_version": doc["version"],
        "battery_sha256": _battery.battery_sha256(doc),
        "score_config_sha256": _canon_sha(score_config),
        "repeats": repeats,
    }
    rows = []
    for target in targets:
        cfg_sha = _targets.config_sha256(target)
        all_runs: Dict[str, List[Dict[str, Any]]] = {}
        for sid in wanted:
            sc = _battery.get_scenario(doc, sid)
            cap_dir = os.path.join(out_dir, "captures", target["id"], sid)
            os.makedirs(cap_dir, exist_ok=True)
            runs = []
            for rep in range(1, repeats + 1):
                wav = os.path.join(cap_dir, f"r{rep:02d}.wav")
                if os.path.exists(wav):
                    os.remove(wav)
                got = _targets.capture(
                    target, sc, rep, wav, battery_version=doc["version"],
                    constants=constants,
                    scenario_json=os.path.join(battery_dir, sid, "scenario.json"),
                    stimulus_wav=os.path.join(battery_dir, sid, "caller.wav"))
                row: Dict[str, Any] = {"scenario": sid, "repeat": rep}
                if got["status"] != "captured":
                    row.update(status=got["status"], reason=got.get("reason"), probes=[])
                else:
                    row["recording"] = os.path.relpath(wav, out_dir).replace(os.sep, "/")
                    row["recording_sha256"] = _stream_sha256(wav)
                    m = _measure.measure_capture(
                        sc, wav, constants=constants,
                        caller_channel=target["caller_channel"],
                        agent_channel=target["agent_channel"], cfg=cfg)
                    row.update(m)
                runs.append(row)
                if progress:
                    progress(target["id"], sid, rep, row["status"])
            all_runs[sid] = runs
        per_scenario = {sid: aggregate(_battery.get_scenario(doc, sid), runs)
                        for sid, runs in all_runs.items()}
        headline = {}
        for col in doc["headline"]:
            if col["scenario"] in per_scenario:
                headline[_col_key(col)] = per_scenario[col["scenario"]]["metrics"][col["metric"]]
        flat = [r for sid in wanted for r in all_runs[sid]]
        rows.append({
            "id": target["id"],
            "label": target["label"],
            "platform": target["platform"],
            "config_rule": target["config_rule"],
            "origin": "simulated" if target["adapter"]["kind"] == "synthetic" else "captured",
            "config": _targets.public_config(target),
            "stamp": dict(stamp_base, config_sha256=cfg_sha),
            "calls": {
                "total": len(flat),
                "scored": sum(1 for r in flat if r["status"] == "scored"),
                "not_scorable": sum(1 for r in flat if r["status"] == "not_scorable"),
                "missing": sum(1 for r in flat if r["status"] == "missing"),
                "capture_failed": sum(1 for r in flat if r["status"] == "capture_failed"),
            },
            "headline": headline,
            "scenarios": per_scenario,
            "runs": flat,
        })

    columns = []
    for col in doc["headline"]:
        if col["scenario"] not in wanted:
            continue
        info = _battery.METRIC_INFO[col["metric"]]
        sc = _battery.get_scenario(doc, col["scenario"])
        columns.append({"key": _col_key(col), "scenario": col["scenario"],
                        "scenario_title": sc["title"], "metric": col["metric"],
                        "label": info["label"], "unit": info["unit"],
                        "better": info["better"]})
    ranking = {c["key"]: _rank(rows, c["key"]) for c in columns}
    order = _order(rows, columns)
    by_id = {r["id"]: r for r in rows}
    for r in rows:
        r["ranks"] = {}
        for c in columns:
            mine = _sort_value(r["headline"][c["key"]])
            if mine is None:
                continue
            # Competition ranking: equal values share a rank (1, 1, 3).
            sign = -1.0 if c["better"] == "higher" else 1.0
            better = sum(1 for o in rows
                         if _sort_value(o["headline"][c["key"]]) is not None
                         and sign * _sort_value(o["headline"][c["key"]]) < sign * mine)
            r["ranks"][c["key"]] = better + 1

    results = {
        "schema": RESULTS_SCHEMA,
        "tool": "hotato",
        "run": dict(stamp_base, scenarios=wanted),
        "score_config": score_config,
        "battery": {
            "id": doc["id"], "version": doc["version"],
            "agent_setup": doc["agent_setup"], "constants": constants,
            "scenarios": [{"id": s["id"], "title": s["title"], "what": s["what"],
                           "probes": s["probes"]}
                          for s in doc["scenarios"] if s["id"] in wanted],
        },
        "columns": columns,
        "ranking": ranking,
        "order": order,
        "targets": [by_id[i] for i in order],
    }
    _dump(os.path.join(out_dir, "results.json"), results)
    return results
