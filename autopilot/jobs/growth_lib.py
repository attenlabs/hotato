"""Shared plumbing for the growth engine jobs (growth-sense-daily, growth-aeo-weekly, later the
planner and the judge). Design: Vault note "hotato growth engine" (4 Dec 2026); every loop is
sense -> decide -> act -> measure -> keep or revert.

State bucket layout (all under growth/):

  growth/raw/<YYYY-MM-DD>/<source>.json   one dated raw pull per source (growth_sense)
  growth/metrics.json                     the rolled-up view: latest values, source status and
                                          daily series {metric: {day: value}} the ledger reads
  growth/baseline/<source>.json           each source's day-one baseline: written the first day
                                          the source answers, never replaced
  growth/experiments.jsonl                the experiment ledger (growth_ledger)
  growth/aeo/...                          answer-engine panel runs (growth_aeo)

Kill switches, read before any work: the global flags/kill (common.run_job), flags/kill-growth
(every growth job) and flags/kill-<job> (that job only). GROWTH_ENABLED=0 stops them too.
"""
import datetime as dt
import json
import os

from common import alert

PREFIX = "growth/"
RAW = PREFIX + "raw/"
METRICS = PREFIX + "metrics.json"
BASELINE = PREFIX + "baseline/"
EXPERIMENTS = PREFIX + "experiments.jsonl"
KILL_FAMILY = "flags/kill-growth"
SERIES_KEEP_DAYS = 400

# Source status words. A source that is not set up yet is "not_granted": recorded, never an error.
OK, NOT_GRANTED, ERROR = "ok", "not_granted", "error"


def enabled():
    return os.environ.get("GROWTH_ENABLED", "1").strip().lower() not in ("0", "false", "no", "off")


def kill_key(job):
    return f"flags/kill-{job}"


def stopped(store, job):
    """-> reason string when this growth job must not run, else None. Alerts once per skip."""
    if not enabled():
        return "GROWTH_ENABLED is off"
    for key in (KILL_FAMILY, kill_key(job)):
        if store.exists(key):
            why = (store.get_bytes(key) or b"").decode("utf-8", "replace")[:200]
            alert("kill_switch", "WARNING", f"{job} skipped: {key} is set ({why})", job)
            return f"{key} is set"
    return None


def day(at):
    return at.strftime("%Y-%m-%d")


# ---- daily series in growth/metrics.json -------------------------------------------------

def merge_series(metrics, points, today, keep_days=SERIES_KEEP_DAYS):
    """points: {metric: {day: value}}. Later pulls replace a day's value (sources revise recent
    days). Days older than keep_days before `today` are dropped. Mutates and returns metrics."""
    series = metrics.setdefault("series", {})
    horizon = (dt.date.fromisoformat(today) - dt.timedelta(days=keep_days)).isoformat()
    for name, by_day in points.items():
        cur = series.setdefault(name, {})
        for d, v in by_day.items():
            if v is None or not isinstance(d, str):
                continue
            cur[d] = v
        for d in [d for d in cur if d < horizon]:
            del cur[d]
    return metrics


def window_value(metrics, metric, start, end, agg="sum"):
    """Aggregate a daily series over [start, end] (ISO days, inclusive).
    -> (value, days_with_data). value is None when no day in the window has data."""
    by_day = (metrics or {}).get("series", {}).get(metric, {})
    vals = [v for d, v in sorted(by_day.items()) if start <= d <= end and isinstance(v, (int, float))]
    if not vals:
        return None, 0
    if agg == "sum":
        out = sum(vals)
    elif agg == "mean":
        out = sum(vals) / len(vals)
    elif agg == "last":
        out = vals[-1]
    else:
        raise ValueError(f"unknown agg {agg!r}")
    return round(out, 6), len(vals)


def freeze_once(store, key, doc):
    """Write doc at key only if the key does not exist yet. -> the stored document (the earlier
    one when it was already frozen). Safe under concurrent runs (generation precondition)."""
    if store.exists(key):
        return store.get_json(key)
    body = json.dumps(doc, indent=2, sort_keys=True).encode()
    stored = store.update_bytes(key, lambda old: old if old else body)
    return json.loads(stored)
