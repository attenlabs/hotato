"""The growth experiment ledger: growth/experiments.jsonl in the state bucket, one JSON object
per line, one line per experiment.

Every growth action is an experiment: a metric, a baseline frozen the day it opens, a hold
period, then keep or revert. Schema (schema 1):

  id            "exp-<YYYYMMDD>-<kind>-<6 hex>"
  kind          what kind of change (title_description, internal_links, structured_data,
                llms_txt, new_page, refresh, aeo_content, ...); win rates are tallied per kind
  target        the URL or item the change touches
  metric        a daily series key in growth/metrics.json, e.g. "gsc.page.clicks|<url>"
  agg           how the window is folded: sum (compared per day), mean or last
  direction     "up" (higher is better) or "down" (e.g. search position)
  min_rel_lift  the relative move the metric must make to be kept (0.05 = 5 %)
  baseline      {"start", "end", "value", "days"}: the window before the change, frozen at open
  baseline_sha  sha256 of the canonical baseline; a close refuses a row whose baseline changed
  hold_days     days to wait before judging (28 for search changes, 14 for answer engines)
  started, due  ISO days
  status        "open", "keep" or "revert"
  result        null while open; at close {"start", "end", "value", "days", "delta", "rel",
                "closed", "reason"}
  note          free text (the item or PR it came from)

Writes go through Store.update_bytes (generation precondition), so the planner and the judge
can run at the same time without losing a line.
"""
import datetime as dt
import hashlib
import json
import secrets

from growth_lib import EXPERIMENTS, window_value

SCHEMA = 1
STATUSES = ("open", "keep", "revert")
DIRECTIONS = ("up", "down")
AGGS = ("sum", "mean", "last")
DEFAULT_HOLD = 28
MIN_COVERAGE = 0.8  # a window needs data on at least this share of its days to be judged
KIND_HOLD = {"title_description": 28, "internal_links": 28, "structured_data": 28, "new_page": 28,
             "refresh": 28, "readme_answer": 28, "pypi_metadata": 28, "llms_txt": 14, "aeo_content": 14}


class LedgerError(ValueError):
    pass


def _canon(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


def baseline_sha(baseline):
    return hashlib.sha256(_canon(baseline).encode()).hexdigest()


def _parse(raw):
    rows = []
    for n, line in enumerate((raw or b"").decode().splitlines(), 1):
        if line.strip():
            try:
                rows.append(json.loads(line))
            except ValueError as exc:
                raise LedgerError(f"{EXPERIMENTS} line {n} is not JSON") from exc
    return rows


def _dump(rows):
    return "".join(_canon(r) + "\n" for r in rows).encode()


def load(store):
    return _parse(store.get_bytes(EXPERIMENTS))


def _iso(d):
    return d if isinstance(d, str) else d.isoformat()


def validate(row):
    """Raise LedgerError when a row does not fit the schema."""
    for k in ("id", "kind", "target", "metric", "started", "due"):
        if not isinstance(row.get(k), str) or not row[k]:
            raise LedgerError(f"{k} must be a non-empty string")
    if row.get("status") not in STATUSES:
        raise LedgerError(f"status must be one of {STATUSES}")
    if row.get("direction") not in DIRECTIONS:
        raise LedgerError(f"direction must be one of {DIRECTIONS}")
    if row.get("agg") not in AGGS:
        raise LedgerError(f"agg must be one of {AGGS}")
    if not isinstance(row.get("hold_days"), int) or row["hold_days"] < 1:
        raise LedgerError("hold_days must be a positive integer")
    b = row.get("baseline")
    if not isinstance(b, dict) or not isinstance(b.get("value"), (int, float)):
        raise LedgerError("baseline.value must be a number")
    if row.get("baseline_sha") != baseline_sha(b):
        raise LedgerError(f"{row['id']}: baseline does not match its frozen hash")
    if (row["status"] == "open") != (row.get("result") is None):
        raise LedgerError("result is set exactly when the experiment is closed")
    return row


def baseline_window(today, days):
    """The `days` full days before `today`: [today - days, today - 1]."""
    t = dt.date.fromisoformat(_iso(today))
    return (t - dt.timedelta(days=days)).isoformat(), (t - dt.timedelta(days=1)).isoformat()


def open_experiment(store, kind, target, metric, metrics=None, *, today, baseline_days=28, hold_days=None,
                    agg="sum", direction="up", min_rel_lift=0.05, baseline_value=None, note=""):
    """Open an experiment with its baseline frozen now. The baseline is the metric over the
    `baseline_days` days before today, read from growth/metrics.json (`metrics`), unless
    baseline_value is given (then the window is still recorded). Refuses a second open
    experiment on the same target and metric, and a baseline with no data."""
    today = _iso(today)
    start, end = baseline_window(today, baseline_days)
    if baseline_value is None:
        value, ndays = window_value(metrics, metric, start, end, agg)
        if value is None:
            raise LedgerError(f"no data for {metric} in {start}..{end}; cannot freeze a baseline")
        if ndays < MIN_COVERAGE * baseline_days:
            raise LedgerError(f"{metric} has data on {ndays} of {baseline_days} days in {start}..{end}; "
                              "too little to freeze a baseline")
    else:
        value, ndays = baseline_value, None
    hold = int(hold_days if hold_days is not None else KIND_HOLD.get(kind, DEFAULT_HOLD))
    baseline = {"start": start, "end": end, "value": value, "days": ndays, "span": baseline_days}
    row = {
        "schema": SCHEMA,
        "id": f"exp-{today.replace('-', '')}-{kind}-{secrets.token_hex(3)}",
        "kind": kind, "target": target, "metric": metric, "agg": agg, "direction": direction,
        "min_rel_lift": float(min_rel_lift), "baseline": baseline, "baseline_sha": baseline_sha(baseline),
        "hold_days": hold, "started": today,
        "due": (dt.date.fromisoformat(today) + dt.timedelta(days=hold)).isoformat(),
        "status": "open", "result": None, "note": note,
    }
    validate(row)

    def add(old):
        rows = _parse(old)
        for r in rows:
            if r["status"] == "open" and r["target"] == target and r["metric"] == metric:
                raise LedgerError(f"{r['id']} is already open on {target} / {metric}")
        return _dump(rows + [row])
    store.update_bytes(EXPERIMENTS, add)
    return row


def _rate(value, days, agg):
    """sum windows are compared per day with data, so a 14-day result can be judged against a
    28-day baseline and a missing day does not read as a drop."""
    return value / max(days, 1) if agg == "sum" else value


def _days(w):
    """Days a window's value covers: the days with data, or the span for a given value."""
    return w.get("days") or w.get("span") or 1


def judge(row, value, days):
    """-> (verdict, delta, rel). delta and rel are on the per-day rate for sum metrics.
    A zero baseline is never a keep on its own: there is nothing to compare a lift with."""
    base = _rate(row["baseline"]["value"], _days(row["baseline"]), row["agg"])
    cur = _rate(value, days, row["agg"])
    delta = cur - base
    rel = (delta / abs(base)) if base else 0.0
    gain = rel if row["direction"] == "up" else -rel
    verdict = "keep" if gain >= row["min_rel_lift"] else "revert"
    return verdict, round(delta, 6), round(rel, 6)


def is_due(row, today):
    return row["status"] == "open" and _iso(today) >= row["due"]


def close_experiment(store, exp_id, metrics=None, *, today, value=None, force=False, reason=""):
    """Judge one open experiment and record keep or revert. The result window has the
    baseline's length, ends yesterday and never starts before the change. Refuses before the
    hold ends unless force, and refuses a row whose frozen baseline no longer matches."""
    today = _iso(today)
    out = {}

    def fold(old):
        rows = _parse(old)
        hit = [r for r in rows if r["id"] == exp_id]
        if not hit:
            raise LedgerError(f"no experiment {exp_id}")
        r = hit[0]
        validate(r)
        if r["status"] != "open":
            raise LedgerError(f"{exp_id} is already closed ({r['status']})")
        if not force and not is_due(r, today):
            raise LedgerError(f"{exp_id} is held until {r['due']}")
        span = r["baseline"].get("span") or r["hold_days"]
        start, end = baseline_window(today, span)
        start = max(start, r["started"])
        if start > end:
            raise LedgerError(f"{exp_id} has no full day since it started on {r['started']}")
        span_now = (dt.date.fromisoformat(end) - dt.date.fromisoformat(start)).days + 1
        v, ndays = (value, None) if value is not None else window_value(metrics, r["metric"], start, end, r["agg"])
        if v is None:
            raise LedgerError(f"no data for {r['metric']} in {start}..{end}; cannot judge {exp_id}")
        if ndays is not None and ndays < MIN_COVERAGE * span_now:
            raise LedgerError(f"{r['metric']} has data on {ndays} of {span_now} days in {start}..{end}; "
                              f"cannot judge {exp_id} yet")
        verdict, delta, rel = judge(r, v, ndays or max(span_now, 1))
        r["status"] = verdict
        r["result"] = {"start": start, "end": end, "value": v, "days": ndays, "span": span_now,
                       "delta": delta, "rel": rel, "closed": today, "reason": reason or ("forced" if force else "hold ended")}
        validate(r)
        out.update(r)
        return _dump(rows)
    store.update_bytes(EXPERIMENTS, fold)
    return out


def close_due(store, metrics, *, today):
    """Close every open experiment whose hold has ended and that has data. -> (closed, waiting)."""
    closed, waiting = [], []
    for r in load(store):
        if is_due(r, today):
            try:
                closed.append(close_experiment(store, r["id"], metrics, today=today))
            except LedgerError as exc:
                waiting.append({"id": r["id"], "why": str(exc)})
    return closed, waiting


def win_rates(rows):
    """Keep rate per kind over closed experiments: {kind: {"keep", "revert", "rate"}}. The planner's prior."""
    out = {}
    for r in rows:
        if r["status"] in ("keep", "revert"):
            k = out.setdefault(r["kind"], {"keep": 0, "revert": 0})
            k[r["status"]] += 1
    for k in out.values():
        k["rate"] = round(k["keep"] / (k["keep"] + k["revert"]), 4)
    return out
