"""Strict validation of the artifacts the app ingests.

Required fields and types are enforced exactly; an unknown ``schema`` string is
rejected. Extra keys are kept out of the stored shape (only the documented
fields are copied), so a newer producer adding a field does not break ingest.
Every function raises :class:`SchemaError` with a path-qualified message.
"""

from __future__ import annotations

import datetime as dt
import math
from typing import Any, Optional

from ..incident_actions import PIN_FLAGS

TESTRUN_SCHEMA = "hotato.testrun.v1"
EVENT_SCHEMA = "hotato.monitorevent.v1"
SEVERITIES = ("info", "low", "medium", "warning", "high", "critical")
CHANNELS = ("slack", "pagerduty", "webhook", "teams", "email")
# Scheduled production monitor (monitoring.py): how often a project pulls new calls.
MONITOR_SCHEDULES = ("off", "hourly", "6h", "daily")
SCHEDULE_LABELS = {"off": "Off", "hourly": "Every hour", "6h": "Every 6 hours",
                   "daily": "Every day"}
SCHEDULE_SECONDS = {"hourly": 3600, "6h": 6 * 3600, "daily": 24 * 3600}
# Alert destinations a project saves: (field, label). Secrets are stored encrypted.
DESTINATION_FIELDS = (("slack_url", "Slack incoming-webhook URL"),
                      ("teams_url", "Microsoft Teams incoming-webhook URL"),
                      ("webhook_url", "JSON webhook URL"),
                      ("pagerduty_key", "PagerDuty routing key"))
OPS = ("<", "<=", ">", ">=", "==", "!=")
MAX_STR = 20000

# The four fault names of the app (timing.py holds their definitions). An alert
# rule may name a fault by its key or its name; it is stored as the engine's
# incident type, the value the monitor matches on Call.incidents[].type.
FAULT_KEYS = ("talk-over", "missed-interruption", "dead-air", "slow-reply")
FAULT_LABELS = {"talk-over": "Talk-over", "missed-interruption": "Missed interruption",
                "dead-air": "Dead air", "slow-reply": "Slow reply"}
RULE_INCIDENT_TYPES = {"talk-over": "talk-over", "missed-interruption": "barge-in",
                       "missed interruption": "barge-in", "barge-in": "barge-in",
                       "dead-air": "dead-air", "dead air": "dead-air",
                       "slow-reply": "latency-spike", "slow reply": "latency-spike",
                       "latency-spike": "latency-spike", "any": "any"}
# Stored incident type -> fault key (echo-suspected is a caveat, no fault).
INCIDENT_FAULT_KEY = {"talk-over": "talk-over", "barge-in": "missed-interruption",
                      "dead-air": "dead-air", "latency-spike": "slow-reply"}
# The per-call alert metrics (monitor.METRICS) in the fault vocabulary. "score"
# is the retired stability score: an existing rule on it keeps working, the
# rule form no longer offers it.
METRIC_LABELS = {
    "talk_over_s": "Longest talk-over or missed interruption (s)",
    "dead_air_s": "Longest dead air (s)",
    "latency_gap_s": "Longest slow reply or dead air (s)",
    "critical_count": "Critical faults",
    "warning_count": "Warning faults",
    "incident_count": "Faults and caveats, any severity",
    "duration_s": "Call length (s)",
    "score": "Stability score (retired)",
}
RETIRED_METRICS = ("score",)


class SchemaError(ValueError):
    pass


def _fail(path: str, msg: str):
    raise SchemaError(f"{path}: {msg}")


def _obj(v: Any, path: str) -> dict:
    if not isinstance(v, dict):
        _fail(path, "must be an object")
    return v


def _get(o: dict, key: str, path: str, *, nullable: bool = False):
    if key not in o:
        _fail(f"{path}.{key}", "is required")
    v = o[key]
    if v is None and not nullable:
        _fail(f"{path}.{key}", "must not be null")
    return v


def _str(o, key, path, *, nullable=False, max_len=MAX_STR) -> Optional[str]:
    v = _get(o, key, path, nullable=nullable)
    if v is None:
        return None
    if not isinstance(v, str):
        _fail(f"{path}.{key}", "must be a string")
    if len(v) > max_len:
        _fail(f"{path}.{key}", f"is longer than {max_len} characters")
    return v


def _num(o, key, path, *, nullable=False, lo=None, hi=None) -> Optional[float]:
    v = _get(o, key, path, nullable=nullable)
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        _fail(f"{path}.{key}", "must be a finite number")
    if lo is not None and v < lo:
        _fail(f"{path}.{key}", f"must be >= {lo}")
    if hi is not None and v > hi:
        _fail(f"{path}.{key}", f"must be <= {hi}")
    return float(v)


def _int(o, key, path, *, lo=0) -> int:
    v = _get(o, key, path)
    if isinstance(v, bool) or not isinstance(v, int):
        _fail(f"{path}.{key}", "must be an integer")
    if v < lo:
        _fail(f"{path}.{key}", f"must be >= {lo}")
    return v


def _bool(o, key, path) -> bool:
    v = _get(o, key, path)
    if not isinstance(v, bool):
        _fail(f"{path}.{key}", "must be true or false")
    return v


def _list(o, key, path, *, nullable=False, max_len=100000):
    v = _get(o, key, path, nullable=nullable)
    if v is None:
        return None
    if not isinstance(v, list):
        _fail(f"{path}.{key}", "must be a list")
    if len(v) > max_len:
        _fail(f"{path}.{key}", f"has more than {max_len} items")
    return v


def parse_ts(o, key, path, *, nullable=False) -> Optional[dt.datetime]:
    """ISO 8601 to naive UTC."""
    s = _str(o, key, path, nullable=nullable, max_len=64)
    if s is None:
        return None
    try:
        t = dt.datetime.fromisoformat(s.strip().replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError:
        _fail(f"{path}.{key}", "must be an ISO 8601 timestamp")
    if t.tzinfo is not None:
        t = t.astimezone(dt.timezone.utc).replace(tzinfo=None)
    return t


def _schema(o, expected, path="$"):
    s = _get(o, "schema", path)
    if s != expected:
        _fail(f"{path}.schema", f"unknown schema {s!r}; this endpoint takes {expected!r}")


# ----------------------------------------------------------------- test run

def validate_testrun(body: Any) -> dict:
    p = "$"
    o = _obj(body, p)
    _schema(o, TESTRUN_SCHEMA)
    agent = _obj(_get(o, "agent", p), "$.agent")
    judge = _obj(_get(o, "judge", p), "$.judge")
    summary = _obj(_get(o, "summary", p), "$.summary")
    out = {
        "run_id": _str(o, "run_id", p, max_len=200),
        "started_at": parse_ts(o, "started_at", p),
        "finished_at": parse_ts(o, "finished_at", p),
        "agent": {"stack": _str(agent, "stack", "$.agent", max_len=100),
                  "id": _str(agent, "id", "$.agent", max_len=200)},
        "judge": {"provider": _str(judge, "provider", "$.judge", max_len=100),
                  "model": _str(judge, "model", "$.judge", max_len=200)},
        "summary": {"cases": _int(summary, "cases", "$.summary"),
                    "pass_rate": _num(summary, "pass_rate", "$.summary", lo=0, hi=1),
                    "pass_all": _int(summary, "pass_all", "$.summary")},
        "cases": [],
    }
    if not out["run_id"]:
        _fail("$.run_id", "must not be empty")
    seen = set()
    for i, c in enumerate(_list(o, "cases", p, max_len=5000)):
        cp = f"$.cases[{i}]"
        c = _obj(c, cp)
        case = {
            "case_id": _str(c, "case_id", cp, max_len=200),
            "name": _str(c, "name", cp, max_len=300),
            "persona": _str(c, "persona", cp),
            "goal": _str(c, "goal", cp),
            "repeats": _int(c, "repeats", cp, lo=0),
            "passed": _int(c, "passed", cp),
            "pass_rate": _num(c, "pass_rate", cp, lo=0, hi=1),
            "pass_all": _bool(c, "pass_all", cp),
            "criteria": [], "runs": [],
        }
        if case["case_id"] in seen:
            _fail(f"{cp}.case_id", "duplicate case_id in this run")
        seen.add(case["case_id"])
        for j, cr in enumerate(_list(c, "criteria", cp)):
            crp = f"{cp}.criteria[{j}]"
            cr = _obj(cr, crp)
            case["criteria"].append({"name": _str(cr, "name", crp, max_len=300),
                                     "pass_rate": _num(cr, "pass_rate", crp, lo=0, hi=1)})
        for j, r in enumerate(_list(c, "runs", cp)):
            case["runs"].append(_validate_case_run(r, f"{cp}.runs[{j}]"))
        out["cases"].append(case)
    return out


def _validate_case_run(r, p) -> dict:
    r = _obj(r, p)
    run = {"run_index": _int(r, "run_index", p), "transcript": [], "verdicts": [],
           "tool_calls": [], "error": _str(r, "error", p, nullable=True)}
    for k, t in enumerate(_list(r, "transcript", p)):
        tp = f"{p}.transcript[{k}]"
        t = _obj(t, tp)
        role = _str(t, "role", tp, max_len=20)
        if role not in ("caller", "agent"):
            _fail(f"{tp}.role", "must be 'caller' or 'agent'")
        run["transcript"].append({"role": role, "text": _str(t, "text", tp),
                                  "t": _num(t, "t", tp)})
    tc = _list(r, "tool_calls", p)
    # Tool calls are opaque to the app; keep them as JSON, bounded.
    run["tool_calls"] = tc
    for k, v in enumerate(_list(r, "verdicts", p)):
        vp = f"{p}.verdicts[{k}]"
        v = _obj(v, vp)
        verdict = _str(v, "verdict", vp, max_len=10)
        if verdict not in ("pass", "fail", "unknown"):
            _fail(f"{vp}.verdict", "must be 'pass', 'fail' or 'unknown'")
        run["verdicts"].append({
            "criterion": _str(v, "criterion", vp, max_len=300), "verdict": verdict,
            "confidence": _num(v, "confidence", vp, lo=0, hi=1),
            "evidence": _str(v, "evidence", vp), "explanation": _str(v, "explanation", vp)})
    return run


# ------------------------------------------------------------ monitor event

def validate_event(body: Any, path: str = "$") -> dict:
    o = _obj(body, path)
    _schema(o, EVENT_SCHEMA, path)
    ev = {
        "call_id": _str(o, "call_id", path, max_len=200),
        "stack": _str(o, "stack", path, max_len=100),
        "agent_id": _str(o, "agent_id", path, nullable=True, max_len=200),
        "started_at": parse_ts(o, "started_at", path, nullable=True),
        "duration_s": _num(o, "duration_s", path, nullable=True, lo=0),
        "score": _num(o, "score", path, nullable=True),
        "incidents": [], "alerts_fired": [],
        "report_path": _str(o, "report_path", path, nullable=True, max_len=2000),
        "scored_at": parse_ts(o, "scored_at", path),
    }
    if not ev["call_id"]:
        _fail(f"{path}.call_id", "must not be empty")
    for i, inc in enumerate(_list(o, "incidents", path, max_len=1000)):
        ip = f"{path}.incidents[{i}]"
        inc = _obj(inc, ip)
        ev["incidents"].append({
            "type": _str(inc, "type", ip, max_len=100),
            "severity": _str(inc, "severity", ip, max_len=50),
            "at_s": _num(inc, "at_s", ip), "detail": _str(inc, "detail", ip),
            # whether it may be pinned: without these a refused one is offered
            **{k: inc[k] for k in PIN_FLAGS if isinstance(inc.get(k), bool)}})
    for i, a in enumerate(_list(o, "alerts_fired", path, max_len=1000)):
        if not isinstance(a, str):
            _fail(f"{path}.alerts_fired[{i}]", "must be a string")
        ev["alerts_fired"].append(a[:200])
    if o.get("timing") is not None:
        ev["timing"] = validate_timing(o["timing"], f"{path}.timing")
    return ev


# The numbers of a timing block (timing.build); every one may be null.
TIMING_NUMBERS = ("duration_s", "reply_count", "reply_p50_s", "reply_p95_s", "reply_max_s",
                  "slow_reply_count", "talk_over_count", "talk_over_s", "talk_over_max_s",
                  "talk_over_rate", "missed_interruption_count", "missed_interruption_s",
                  "missed_interruption_max_s", "yielded_interruption_count", "overlap_s",
                  "dead_air_count", "dead_air_longest_s", "longest_silence_s",
                  "slowest_reply_s")


def validate_timing(body: Any, path: str = "$") -> dict:
    """A call's timing block (hotato.cloud.timing), as a producer that measured
    the recording sends it with the event (optional ``timing`` key). Only the
    documented fields are kept; the replies list is bounded."""
    from . import timing as _timing

    o = _obj(body, path)
    _schema(o, _timing.SCHEMA, path)
    out: dict = {"schema": _timing.SCHEMA, "source": "recording"}
    mode = _str(o, "mode", path, max_len=10) if "mode" in o else "stereo"
    if mode not in ("stereo", "mono"):
        _fail(f"{path}.mode", "must be 'stereo' or 'mono'")
    out["mode"] = mode
    for k in TIMING_NUMBERS:
        out[k] = _num(o, k, path, nullable=True, lo=0) if k in o else None
    replies = _list(o, "replies", path, nullable=True, max_len=10000) if "replies" in o else None
    if replies is not None:
        out["replies"] = []
        for i, r in enumerate(replies):
            rp = f"{path}.replies[{i}]"
            r = _obj(r, rp)
            reply = {"end_s": _num(r, "end_s", rp, nullable=True, lo=0)
                     if "end_s" in r else None,
                     "onset_s": _num(r, "onset_s", rp, nullable=True, lo=0)
                     if "onset_s" in r else None,
                     "reply_s": _num(r, "reply_s", rp, lo=0)}
            if r.get("gap_s") is not None:  # the scanner gap of the same silence
                reply["gap_s"] = _num(r, "gap_s", rp, lo=0)
            out["replies"].append(reply)
    else:
        out["replies"] = None
    # counts are integers on the stored shape
    for k in TIMING_NUMBERS:
        if k.endswith("_count") and out[k] is not None:
            if out[k] != int(out[k]):
                _fail(f"{path}.{k}", "must be a whole number")
            out[k] = int(out[k])
    # derived parts are rebuilt here, never trusted from the producer
    out["thresholds"] = {"slow_reply_s": _timing.SLOW_REPLY_S, "dead_air_s": _timing.DEAD_AIR_S,
                         "talk_over_critical_s": _timing.TALK_OVER_CRITICAL_S}
    out["faults"] = {_timing.TALK_OVER: out["talk_over_count"],
                     _timing.MISSED: out["missed_interruption_count"],
                     _timing.DEAD_AIR: out["dead_air_count"],
                     _timing.SLOW: out["slow_reply_count"]}
    out["events"] = []
    for i, e in enumerate(_list(o, "events", path, max_len=1000) if "events" in o else []):
        ep = f"{path}.events[{i}]"
        e = _obj(e, ep)
        fault = _str(e, "fault", ep, max_len=40)
        if fault not in _timing.FAULTS:
            _fail(f"{ep}.fault", "must be one of " + ", ".join(_timing.FAULTS))
        out["events"].append({
            "fault": fault, "type": _str(e, "type", ep, max_len=40) if "type" in e else "",
            "at_s": _num(e, "at_s", ep, nullable=True, lo=0),
            "size_s": _num(e, "size_s", ep, nullable=True, lo=0) if "size_s" in e else None,
            "end_s": _num(e, "end_s", ep, nullable=True, lo=0) if "end_s" in e else None,
            "severity": _str(e, "severity", ep, max_len=20) if "severity" in e else "",
            "yielded": False,
            "detail": _str(e, "detail", ep, max_len=500) if "detail" in e else ""})
    return out


def validate_events(body: Any, max_batch: int = 1000) -> list:
    if isinstance(body, list):
        if len(body) > max_batch:
            raise SchemaError(f"$: at most {max_batch} events per request")
        return [validate_event(b, f"$[{i}]") for i, b in enumerate(body)]
    return [validate_event(body)]


# -------------------------------------------------------------------- rules

def validate_rules(body: Any) -> list:
    if not isinstance(body, list):
        raise SchemaError("$: rules must be a list")
    if len(body) > 200:
        raise SchemaError("$: at most 200 rules")
    out, ids = [], set()
    for i, r in enumerate(body):
        p = f"$[{i}]"
        r = _obj(r, p)
        rule = {"id": _str(r, "id", p, max_len=100)}
        if not rule["id"]:
            _fail(f"{p}.id", "must not be empty")
        if rule["id"] in ids:
            _fail(f"{p}.id", "duplicate rule id")
        ids.add(rule["id"])
        when = _obj(_get(r, "when", p), f"{p}.when")
        wp = f"{p}.when"
        if "metric" in when:
            op = _str(when, "op", wp, max_len=3)
            if op not in OPS:
                _fail(f"{wp}.op", "must be one of " + ", ".join(OPS))
            rule["when"] = {"metric": _str(when, "metric", wp, max_len=100), "op": op,
                            "value": _num(when, "value", wp)}
            if when.get("stat") is not None:
                from .. import monitor as _mon
                stat = _str(when, "stat", wp, max_len=10)
                if stat not in _mon.STATS:
                    _fail(f"{wp}.stat", "must be one of " + ", ".join(_mon.STATS))
                rule["when"]["stat"] = stat
        elif "drift" in when:
            from .. import monitor as _mon
            d = _obj(when["drift"], f"{wp}.drift")
            try:
                _mon._validate_drift(d, f"rule {rule['id']!r}")
            except ValueError as exc:
                _fail(f"{wp}.drift", str(exc))
            rule["when"] = {"drift": {k: d[k] for k in (
                "metric", "baseline_calls", "recent_calls", "delta", "delta_pct") if k in d}}
        elif "incident_type" in when:
            sev = _str(when, "severity_at_least", wp, max_len=50)
            kind = _str(when, "incident_type", wp, max_len=100)
            kind = RULE_INCIDENT_TYPES.get(kind.strip().lower(), kind)
            rule["when"] = {"incident_type": kind, "severity_at_least": sev}
        else:
            _fail(wp, "needs {metric, op, value}, {incident_type, severity_at_least} or {drift}")
        win = _get(r, "window", p, nullable=True) if "drift" not in when else None
        stat = rule["when"].get("stat")
        if win is None:
            if stat:
                _fail(f"{p}.window", f"a {stat} rule needs a window of calls")
            rule["window"] = None
        elif stat:
            wn = f"{p}.window"
            win = _obj(win, wn)
            calls = _int(win, "calls", wn, lo=1)
            rule["window"] = {"calls": calls}
            if "min_calls" in win:
                mc = _int(win, "min_calls", wn, lo=1)
                if mc > calls:
                    _fail(f"{wn}.min_calls", "must not exceed calls")
                rule["window"]["min_calls"] = mc
        else:
            wn = f"{p}.window"
            win = _obj(win, wn)
            calls, hits = _int(win, "calls", wn, lo=1), _int(win, "min_hits", wn, lo=1)
            if hits > calls:
                _fail(f"{wn}.min_hits", "must not exceed calls")
            rule["window"] = {"calls": calls, "min_hits": hits}
        chans = _list(r, "channels", p, max_len=10)
        for j, ch in enumerate(chans):
            if ch not in CHANNELS:
                _fail(f"{p}.channels[{j}]", "must be one of " + ", ".join(CHANNELS))
        rule["channels"] = list(chans)
        rule["cooldown_min"] = _int(r, "cooldown_min", p, lo=0)
        if r.get("agents"):
            from .. import monitor as _mon
            ags = _list(r, "agents", p, max_len=_mon.MAX_RULE_AGENTS)
            if any(not isinstance(a, str) or not a.strip() or len(a) > 260 for a in ags):
                _fail(f"{p}.agents", "must be a list of agent ids")
            rule["agents"] = list(dict.fromkeys(a.strip() for a in ags))
        if "resolve" in r:
            if not isinstance(r["resolve"], bool):
                _fail(f"{p}.resolve", "must be true or false")
            if not r["resolve"]:
                rule["resolve"] = False
        out.append(rule)
    return out


# ------------------------------------------------------------- destinations

def validate_destinations(body: Any) -> dict:
    """The alert destinations of one project: three http(s) webhook URLs, a
    PagerDuty routing key and email recipients. Missing or empty = not set."""
    from .. import monitor as _monitor
    from .. import notify as _notify

    o = _obj(body, "$")
    out: dict = {}
    for key in ("slack_url", "teams_url", "webhook_url"):
        v = o.get(key)
        if v in (None, ""):
            continue
        v = _str(o, key, "$", max_len=2000).strip()
        try:
            _notify.validate_notify_url(v)
        except ValueError:
            _fail(f"$.{key}", "must be an http:// or https:// URL with a host")
        out[key] = v
    pd = o.get("pagerduty_key")
    if pd not in (None, ""):
        pd = _str(o, "pagerduty_key", "$", max_len=200).strip()
        if any(c.isspace() for c in pd):
            _fail("$.pagerduty_key", "must not contain spaces")
        out["pagerduty_key"] = pd
    try:
        emails = _monitor.parse_email_list(o.get("email_to"))
    except ValueError as exc:
        _fail("$.email_to", str(exc))
    if emails:
        out["email_to"] = emails
    return out
