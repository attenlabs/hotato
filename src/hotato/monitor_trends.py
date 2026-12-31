"""Trends and alerts over a ``hotato monitor`` store.

Two read-only views of the directory ``hotato monitor run`` writes
(``--store``), shared by the command line (``hotato monitor trends`` /
``hotato monitor alerts``) and the local workspace (``hotato serve
--monitor-store DIR``: ``/monitor`` and ``/alerts``), so the text, the JSON
and the page are built from one model and cannot disagree:

  * :func:`build_monitor_trends`: one tile per UTC day (calls, scored calls,
    the Voice Stability Score over that day's dual-channel calls, incidents by
    type, alerts fired), plus the status of every drift rule the monitor has
    evaluated (baseline and recent means, the change, or INCONCLUSIVE while the
    baseline is still short);
  * :func:`build_monitor_alerts`: every alert transition (FIRING, RESOLVED)
    the monitor recorded in ``alerts.jsonl``, newest first, and the rules that
    are open now.

A day with no monitored call reads "no data" (``null`` in JSON), never 0.
Nothing here writes, and nothing here leaves the machine.
"""

from __future__ import annotations

import datetime
import json
import os
import re
import time
from typing import Any, Dict, List, Optional

from . import errors as _errors

__all__ = [
    "ALERTS_FILE",
    "TRENDS_DEFAULT_DAYS",
    "TRENDS_MAX_DAYS",
    "read_events",
    "read_alert_log",
    "build_monitor_trends",
    "build_monitor_alerts",
    "render_trends_text",
    "render_alerts_text",
]

ALERTS_FILE = "alerts.jsonl"
TRENDS_DEFAULT_DAYS = 14
TRENDS_MAX_DAYS = 90
_DAY_SEC = 86400
_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MAX_EVENT_BYTES = 4 * 1024 * 1024
_MAX_ALERT_LOG_BYTES = 64 * 1024 * 1024
_DEFAULT_ALERT_LIMIT = 200
_MAX_ALERT_LIMIT = 10_000


def _store_paths(store: str) -> Dict[str, str]:
    root = os.path.abspath(store)
    return {"root": root, "events": os.path.join(root, "events"),
            "state": os.path.join(root, "state.json"),
            "alerts": os.path.join(root, ALERTS_FILE)}


def _require_store(store: str) -> Dict[str, str]:
    p = _store_paths(store)
    if not os.path.isdir(p["events"]):
        raise ValueError(
            f"{store!r} is not a monitor store (no events/ folder); point "
            "--store at the directory hotato monitor run writes.")
    return p


def _parse_iso(value: Any) -> Optional[float]:
    if not isinstance(value, str) or not value:
        return None
    s = value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value
    try:
        dt = datetime.datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.timestamp()


def _day(epoch: float) -> str:
    return (datetime.date(1970, 1, 1)
            + datetime.timedelta(days=int(epoch // _DAY_SEC))).isoformat()


def _iso(epoch: Optional[float]) -> Optional[str]:
    if epoch is None:
        return None
    return datetime.datetime.fromtimestamp(
        epoch, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _read_json(path: str, limit: int) -> Any:
    with _errors.open_regular(path, "r", encoding="utf-8") as fh:
        text = fh.read(limit + 1)
    if len(text) > limit:
        raise ValueError("too large")
    return json.loads(text)


def read_events(store: str) -> Dict[str, Any]:
    """Every readable ``hotato.monitorevent.v1`` file in the store, sorted by
    call time (``started_at``, else ``scored_at``), plus the count of files
    that could not be read (named, never silently dropped)."""
    p = _require_store(store)
    events: List[dict] = []
    unreadable: List[str] = []
    for name in sorted(os.listdir(p["events"])):
        if not name.endswith(".json") or name.startswith("."):
            continue
        path = os.path.join(p["events"], name)
        try:
            doc = _read_json(path, _MAX_EVENT_BYTES)
        except (OSError, ValueError):
            unreadable.append(name)
            continue
        if (not isinstance(doc, dict) or doc.get("schema") != "hotato.monitorevent.v1"
                or not isinstance(doc.get("call_id"), str)):
            unreadable.append(name)
            continue
        doc["_at"] = _parse_iso(doc.get("started_at")) or _parse_iso(doc.get("scored_at"))
        events.append(doc)
    events.sort(key=lambda e: (e["_at"] is None, e["_at"] or 0.0, e["call_id"]))
    return {"events": events, "unreadable": unreadable}


def _read_state(p: Dict[str, str]) -> dict:
    try:
        st = _read_json(p["state"], _MAX_EVENT_BYTES * 4)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise ValueError(f"{p['state']!r} is not readable JSON ({exc})") from exc
    return st if isinstance(st, dict) else {}


def read_alert_log(store: str) -> List[dict]:
    """The alert transitions in ``alerts.jsonl``, oldest first. A store
    written before the log existed derives FIRING rows from each event's
    ``alerts_fired`` (``derived: true``), so its history still shows."""
    p = _require_store(store)
    rows: List[dict] = []
    if os.path.isfile(p["alerts"]):
        with _errors.open_regular(p["alerts"], "r", encoding="utf-8") as fh:
            text = fh.read(_MAX_ALERT_LOG_BYTES)
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue  # a torn last line after a crash
            if isinstance(row, dict) and row.get("rule_id"):
                rows.append(row)
        return rows
    for ev in read_events(store)["events"]:
        for rid in ev.get("alerts_fired") or []:
            rows.append({"at": ev.get("scored_at"), "state": "FIRING",
                         "rule_id": rid, "agent_id": ev.get("agent_id"),
                         "call_id": ev["call_id"], "stack": ev.get("stack"),
                         "detail": None, "derived": True})
    rows.sort(key=lambda r: (_parse_iso(r.get("at")) or 0.0))
    return rows


def _drift_rows(state: dict) -> List[dict]:
    out = []
    for key, rs in sorted((state.get("rules") or {}).items()):
        if not isinstance(rs, dict) or not isinstance(rs.get("drift"), dict):
            continue
        rid, _, agent = key.partition("|")
        d = rs["drift"]
        out.append({"rule_id": rid, "agent_id": agent or None,
                    "status": d.get("status"), "metric": d.get("metric"),
                    "baseline_mean": d.get("baseline_mean"),
                    "recent_mean": d.get("recent_mean"),
                    "change": d.get("change"), "threshold": d.get("threshold"),
                    "n_baseline": d.get("n_baseline"),
                    "n_recent": d.get("n_recent"),
                    "need_baseline": d.get("need_baseline"),
                    "need_recent": d.get("need_recent"),
                    "open": bool(rs.get("open"))})
    return out


def _window(days: Optional[Any], end: Optional[str], now: Optional[float]) -> Dict[str, Any]:
    try:
        span = int(days) if days is not None else TRENDS_DEFAULT_DAYS
    except (TypeError, ValueError):
        raise ValueError(f"days must be an integer, got {days!r}") from None
    if not 1 <= span <= TRENDS_MAX_DAYS:
        raise ValueError(f"days must be 1..{TRENDS_MAX_DAYS}")
    if end is not None:
        if not isinstance(end, str) or not _DAY_RE.match(end):
            raise ValueError(f"end must be a UTC day YYYY-MM-DD, got {end!r}")
        try:
            end_date = datetime.date.fromisoformat(end)
        except ValueError:
            raise ValueError(f"end must be a UTC day YYYY-MM-DD, got {end!r}") from None
        end_source = "query"
    else:
        clock = time.time() if now is None else float(now)
        end_date = datetime.date.fromisoformat(_day(clock))
        end_source = "clock_utc"
    try:
        day_list = [(end_date - datetime.timedelta(days=span - 1 - i)).isoformat()
                    for i in range(span)]
    except OverflowError:
        raise ValueError("the window reaches outside the calendar") from None
    return {"days": span, "start": day_list[0], "end": day_list[-1],
            "end_source": end_source, "_list": day_list}


def build_monitor_trends(store: str, *, days: Optional[Any] = None,
                         end: Optional[str] = None, agent: Optional[str] = None,
                         now: Optional[float] = None) -> Dict[str, Any]:
    """Per-day tiles over a monitor store, oldest first, and the drift rules'
    current status. ``days`` 1..90 (default 14); ``end`` a ``YYYY-MM-DD`` UTC
    day (default today); ``agent`` keeps one agent's calls. A malformed value
    is a ``ValueError`` (exit 2 / HTTP 400)."""
    p = _require_store(store)
    window = _window(days, end, now)
    day_list = window.pop("_list")
    read = read_events(store)
    per_day: Dict[str, Dict[str, Any]] = {}
    kinds: set = set()
    undated = 0
    for ev in read["events"]:
        if agent is not None and ev.get("agent_id") != agent:
            continue
        if ev["_at"] is None:
            undated += 1
            continue
        d = _day(ev["_at"])
        if d not in day_list:
            continue
        slot = per_day.setdefault(d, {"calls": 0, "scored": 0, "dual_scored": 0,
                                      "score_sum": 0.0, "critical": 0,
                                      "incidents": {}, "alerts_fired": 0})
        slot["calls"] += 1
        analyzed = ev.get("report_path") is not None or ev.get("score") is not None \
            or bool(ev.get("incidents"))
        if analyzed:
            slot["scored"] += 1
        if isinstance(ev.get("score"), (int, float)) and not isinstance(ev["score"], bool):
            slot["dual_scored"] += 1
            slot["score_sum"] += float(ev["score"])
        for inc in ev.get("incidents") or []:
            k = str(inc.get("type"))
            kinds.add(k)
            slot["incidents"][k] = slot["incidents"].get(k, 0) + 1
            if inc.get("severity") == "critical":
                slot["critical"] += 1
        slot["alerts_fired"] += len(ev.get("alerts_fired") or [])
    kind_list = sorted(kinds)
    tiles = []
    totals = {"calls": 0, "scored": 0, "dual_scored": 0, "score_sum": 0.0,
              "alerts_fired": 0}
    for d in day_list:
        slot = per_day.get(d)
        if slot is None:
            tiles.append({"day": d, "has_data": False, "calls": None,
                          "scored": None, "voice_stability_score": None,
                          "dual_scored": None, "critical_incidents": None,
                          "incidents": None, "alerts_fired": None})
            continue
        for k in ("calls", "scored", "dual_scored", "score_sum", "alerts_fired"):
            totals[k] += slot[k]
        vss = (round(slot["score_sum"] / slot["dual_scored"], 1)
               if slot["dual_scored"] else None)
        tiles.append({"day": d, "has_data": True, "calls": slot["calls"],
                      "scored": slot["scored"], "voice_stability_score": vss,
                      "dual_scored": slot["dual_scored"],
                      "critical_incidents": (slot["critical"] if slot["scored"] else None),
                      "incidents": ({k: slot["incidents"].get(k, 0) for k in kind_list}
                                    if slot["scored"] else None),
                      "alerts_fired": slot["alerts_fired"]})
    window_vss = (round(totals["score_sum"] / totals["dual_scored"], 1)
                  if totals["dual_scored"] else None)
    drift = _drift_rows(_read_state(p))
    if agent is not None:
        drift = [r for r in drift if r["agent_id"] == agent]
    return {
        "view": "monitor_trends",
        "schema": "hotato.monitortrends.v1",
        "store": p["root"],
        "agent": agent,
        "window": window,
        "incident_kinds": kind_list,
        "days": tiles,
        "days_with_data": sum(1 for t in tiles if t["has_data"]),
        "totals": {"calls": totals["calls"], "scored": totals["scored"],
                   "dual_scored": totals["dual_scored"],
                   "voice_stability_score": window_vss,
                   "alerts_fired": totals["alerts_fired"]},
        "drift": drift,
        "undated_events": undated,
        "unreadable_events": read["unreadable"],
        "definitions": {
            "voice_stability_score": "mean of the per-call scores of the day's "
                                     "dual-channel calls (100 = no critical "
                                     "incident), so the share of those calls "
                                     "with no critical incident, times 100",
            "no_data": "a day with no monitored call reads no data (null), "
                       "never 0",
            "drift": "a drift rule compares the mean of a metric over the "
                     "last N calls with the mean over the baseline calls "
                     "before them, per agent; INCONCLUSIVE until both "
                     "windows are full",
            "day": "UTC day of the call's start (else the time it was scored)",
        },
    }


def _limit(value: Optional[Any]) -> int:
    try:
        n = int(value) if value is not None else _DEFAULT_ALERT_LIMIT
    except (TypeError, ValueError):
        raise ValueError(f"limit must be an integer, got {value!r}") from None
    if not 1 <= n <= _MAX_ALERT_LIMIT:
        raise ValueError(f"limit must be 1..{_MAX_ALERT_LIMIT}")
    return n


def build_monitor_alerts(store: str, *, limit: Optional[Any] = None,
                         rule: Optional[str] = None,
                         state: Optional[str] = None) -> Dict[str, Any]:
    """The alert transitions the monitor recorded, newest first, and the
    rules open now (per rule and agent)."""
    p = _require_store(store)
    n = _limit(limit)
    if state is not None and state not in ("FIRING", "RESOLVED"):
        raise ValueError("state must be FIRING or RESOLVED")
    rows = read_alert_log(store)
    if rule is not None:
        rows = [r for r in rows if r.get("rule_id") == rule]
    if state is not None:
        rows = [r for r in rows if r.get("state") == state]
    total = len(rows)
    rows = list(reversed(rows))[:n]
    st = _read_state(p)
    open_now = []
    for key, rs in sorted((st.get("rules") or {}).items()):
        if isinstance(rs, dict) and rs.get("open"):
            rid, _, agent = key.partition("|")
            if rule is None or rid == rule:
                open_now.append({"rule_id": rid, "agent_id": agent or None,
                                 "last_fired": _iso(rs.get("last_fired"))})
    return {
        "view": "monitor_alerts",
        "schema": "hotato.monitoralerts.v1",
        "store": p["root"],
        "filters": {"rule": rule, "state": state, "limit": n},
        "total": total,
        "returned": len(rows),
        "truncated": total > len(rows),
        "transitions": rows,
        "open": open_now,
        "log": ALERTS_FILE if os.path.isfile(p["alerts"]) else None,
    }


# --- text --------------------------------------------------------------------

def _fmt(v: Any, nd: str = "no data") -> str:
    if v is None:
        return nd
    if isinstance(v, float):
        return f"{v:g}"
    return str(v)


def render_trends_text(m: Dict[str, Any]) -> str:
    w = m["window"]
    lines = [f"hotato monitor trends: {w['start']} .. {w['end']} "
             f"({m['days_with_data']} of {w['days']} days with calls)"
             + (f", agent {m['agent']}" if m["agent"] else "")]
    t = m["totals"]
    lines.append(f"  window: {t['calls']} calls, {t['scored']} scored, Voice "
                 f"Stability Score {_fmt(t['voice_stability_score'], 'n/a')}"
                 f" over {t['dual_scored']} dual-channel calls, "
                 f"{t['alerts_fired']} alert(s) fired")
    kinds = m["incident_kinds"]
    for tile in m["days"]:
        if not tile["has_data"]:
            lines.append(f"  {tile['day']}  no data")
            continue
        inc = ", ".join(f"{k} {tile['incidents'][k]}" for k in kinds
                        if tile["incidents"] and tile["incidents"][k]) or "none"
        lines.append(
            f"  {tile['day']}  calls {tile['calls']}  score "
            f"{_fmt(tile['voice_stability_score'], 'n/a')}  incidents: {inc}"
            f"  alerts {tile['alerts_fired']}")
    if m["drift"]:
        lines.append("  drift rules:")
        for r in m["drift"]:
            who = r["agent_id"] or "all agents"
            if r["status"] == "INCONCLUSIVE":
                lines.append(
                    f"    {r['rule_id']} ({who}): INCONCLUSIVE, "
                    f"{r['n_baseline']} of {r['need_baseline']} baseline and "
                    f"{r['n_recent']} of {r['need_recent']} recent calls so far")
            else:
                lines.append(
                    f"    {r['rule_id']} ({who}): {r['status']}, {r['metric']} "
                    f"{_fmt(r['baseline_mean'])} -> {_fmt(r['recent_mean'])} "
                    f"(change {_fmt(r['change'])}, threshold "
                    f"{_fmt(r['threshold'])})")
    if m["unreadable_events"]:
        lines.append(f"  {len(m['unreadable_events'])} event file(s) could not "
                     "be read and are not counted")
    return "\n".join(lines)


def render_alerts_text(m: Dict[str, Any]) -> str:
    lines = [f"hotato monitor alerts: {m['returned']} of {m['total']} "
             "transition(s), newest first"]
    if m["open"]:
        lines.append("  open now: " + ", ".join(
            f"{o['rule_id']} ({o['agent_id'] or 'all agents'})" for o in m["open"]))
    else:
        lines.append("  open now: none")
    for r in m["transitions"]:
        call = f" call {r['call_id']}" if r.get("call_id") else ""
        detail = f": {r['detail']}" if r.get("detail") else ""
        if r.get("state") in ("RETRIED", "GAVE_UP"):
            detail = f": {r.get('channel')}, {r.get('reason')}"
        lines.append(f"  {r.get('at') or '?'}  {r['state']:<8} {r['rule_id']}"
                     f" ({r.get('agent_id') or 'all agents'}){call}{detail}")
    return "\n".join(lines)
