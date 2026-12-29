"""``hotato monitor``: production call monitoring with alerts.

Connect a Vapi, Retell, Twilio, Telnyx, ElevenLabs, Cartesia, Bland,
Synthflow, Millis, Ultravox, Vocode, Daily, Plivo, Genesys Cloud, Amazon
Connect, Dialogflow CX or Kore.ai account (``--all``: every saved connection),
or point it at the session folders a LiveKit or Pipecat agent writes; the
first pull scores the history window you choose, and every new call is fetched, checked with the autopsy
engine, written as one event file, and judged against your alert rules (a
threshold, an incident, a hit rate over a window, or drift of a metric's mean
against a baseline); a rule that fires posts to Slack, PagerDuty, Microsoft
Teams, a JSON webhook or email (SMTP with STARTTLS), and every FIRING and
RESOLVED transition is appended to ``<store>/alerts.jsonl``. A bad call becomes
a regression test with ``hotato monitor pin CALL_ID``; ``hotato monitor
promote`` groups the failing calls by agent and incident type and pins the
worst call of each group, once.

Everything here is a thin layer over machinery that already exists:

  * listing and fetching recordings, credentials and the mono policy are
    :mod:`hotato.capture`'s (``list_calls`` / ``fetch_one`` / ``resolve_creds``);
    LiveKit and Pipecat sessions come from :mod:`hotato.monitor_sessions`, a
    lister/fetcher pair over the folders their integrations write;
  * the per-call check is :func:`hotato.autopsy.run_autopsy`, unchanged;
  * delivery reuses :func:`hotato.notify.post_notification` (http(s) only,
    fail-open, URLs sanitised in every log line); email goes through
    :func:`send_email` with the same fail-open contract (one stderr line naming
    only the SMTP host, never a recipient, user or password);
  * pinning is :func:`hotato.pincmd.run_pin` against the envelopes this module
    keeps under ``<store>/autopsy``.

The store (one directory, ``--store``) holds::

    state.json            cursor, retry queue, call -> autopsy id index, rule state
    events/<call>.json    one ``hotato.monitorevent.v1`` document per call
    alerts.jsonl          one line per alert transition (FIRING / RESOLVED)
                          and per message sent later or given up
    audio/<stack>__<call>.wav
    autopsy/autopsy-<id>.{html,json}

A call is scored once: an existing event file means the call is done, so a
restart resumes from the cursor without rescoring. Alerting is at-least-once:
a crash between a send and the state commit can repeat that alert. The commit
includes the public event so a restart can finish publishing it without sending.

Nothing leaves the machine except (a) the vendor recording download the
capture adapters already make and (b) a POST to a destination you named with a
flag or an environment variable. A rule naming a channel with no destination is
refused before the first cycle. Audio, credentials and transcript text are
never part of a payload.
"""

from __future__ import annotations

import datetime
import json
import math
import os
import re
import smtplib
import ssl
import sys
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from email.message import EmailMessage
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import capture as _capture
from . import channels as _channels
from . import errors as _errors
from . import incident_actions as _rule
from . import notify as _notify
from ._advice import quote_path
from .monitor_sessions import SESSION_STACKS, SessionSource
from .signal_check import is_judged as _is_judged

__all__ = [
    "EVENT_SCHEMA",
    "STACKS",
    "SESSION_STACKS",
    "METRICS",
    "CHANNELS",
    "load_rules",
    "parse_every",
    "call_score",
    "Destinations",
    "SmtpSettings",
    "send_email",
    "send_notice",
    "Monitor",
    "run_monitor",
    "run_test_alert",
    "run_alert_preview",
    "preview_rules",
    "default_rules",
    "DEFAULT_RULES",
    "history_start",
    "StackStore",
    "run_monitor_pin",
    "run_monitor_promote",
    "render_promote_text",
    "missing_creds_message",
    "API_STACKS",
    "promote_candidates",
    "PROMOTE_INDEX",
]

EVENT_SCHEMA = "hotato.monitorevent.v1"
# Every stack with a verified list endpoint and a fetch adapter in
# hotato.capture. Vapi, Retell, Twilio and Telnyx recordings are two-channel;
# ElevenLabs, Cartesia, Bland, Synthflow and Millis export one combined channel
# (capture.MONO_STACKS), so they need --allow-mono and are scored best-effort
# with a null score. LiveKit and Pipecat have no vendor call API: their
# finished sessions are read from the folders the in-process integrations write
# (--sessions DIR).
# The platforms with a pull module (capture.PLATFORM_MODULES: Ultravox, Vocode,
# Daily, Plivo, Genesys Cloud, Amazon Connect, Dialogflow CX, Kore.ai) list and
# fetch through the same capture seam; all but Amazon Connect export one
# combined channel (capture.STACK_CHANNELS), so they also need --allow-mono.
API_STACKS = ("vapi", "retell", "twilio", "telnyx", "elevenlabs", "cartesia",
              "bland", "synthflow", "millis") + tuple(_capture.PLATFORM_MODULES)
STACKS = API_STACKS + SESSION_STACKS
CHANNELS = ("slack", "pagerduty", "webhook", "teams", "email")
METRICS = ("score", "incident_count", "critical_count", "warning_count",
           "dead_air_s", "latency_gap_s", "talk_over_s", "duration_s",
           "reply_p50_s", "reply_max_s")
# A metric rule may judge a statistic over its window of calls instead of one
# call: e.g. the P95 of each call's typical reply time over the last 50 calls.
STATS = ("mean", "p50", "p90", "p95", "p99", "max")
# A rate or statistic window judges nothing until it holds this many calls
# (or the whole window, when that is smaller), so one bad first call never pages.
DEFAULT_MIN_CALLS = 10
OPS = {"<": lambda a, b: a < b, ">": lambda a, b: a > b,
       ">=": lambda a, b: a >= b, "<=": lambda a, b: a <= b}
SEVERITIES = ("warning", "critical")
MAX_RULE_AGENTS = 100

# Per-call score: the Voice Stability Score for one call. The project's score
# is the share of dual-channel calls with zero critical incidents, times 100
# (scanfolder ``critical_free_call_rate``); for a single call that share is
# 100 (no critical incident) or 0. Averaged over calls it is the same number
# ``hotato <stack> health`` reports. Documented in docs/MONITOR.md.

# A recording that is not downloadable yet (the call may still be running) is
# retried each cycle; after this many attempts the call is recorded unscored.
MAX_FETCH_ATTEMPTS = 5
LATE_CALL_S = 3600  # each cycle lists again from this long before the newest call
MAX_ALERT_RETRIES = 32  # failed channel deliveries per store, for up to 24 hours

DEFAULT_COOLDOWN_MIN = 15
# The first pull's history window: how far back the first cycle lists calls
# when the store has no cursor yet ("skip" starts from now), and how many calls
# that one listing may take.
DEFAULT_BACKFILL = "7d"
DEFAULT_HISTORY_LIMIT = 1000
SKIP_HISTORY = "skip"
# How often the first pull saves its progress while it scores history.
HISTORY_CHECKPOINT = 25
PAGERDUTY_EVENTS_URL = "https://events.pagerduty.com/v2/enqueue"

ENV_SLACK = "HOTATO_SLACK_WEBHOOK_URL"
ENV_PAGERDUTY = "HOTATO_PAGERDUTY_ROUTING_KEY"
ENV_PAGERDUTY_URL = "HOTATO_PAGERDUTY_EVENTS_URL"
ENV_WEBHOOK = "HOTATO_MONITOR_WEBHOOK_URL"
ENV_TEAMS = "HOTATO_TEAMS_WEBHOOK_URL"
ENV_EMAIL_TO = "HOTATO_ALERT_EMAIL_TO"
ENV_SMTP_HOST = "HOTATO_SMTP_HOST"
ENV_SMTP_PORT = "HOTATO_SMTP_PORT"
ENV_SMTP_USER = "HOTATO_SMTP_USER"
ENV_SMTP_PASSWORD = "HOTATO_SMTP_PASSWORD"
ENV_SMTP_FROM = "HOTATO_SMTP_FROM"
DEFAULT_SMTP_PORT = 587
MAX_EMAIL_RECIPIENTS = 20
_EMAIL_RE = re.compile(r"^[^@\s,;<>]{1,64}@[^@\s,;<>]{1,255}\.[^@\s,;<>]{2,}$")


def _log(msg: str) -> None:
    sys.stderr.write(f"[monitor] {_errors.sanitize_destinations_in_text(msg)}\n")


def _now_iso(epoch: Optional[float] = None) -> str:
    t = time.time() if epoch is None else epoch
    return datetime.datetime.fromtimestamp(
        t, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_every(spec: str) -> float:
    """``5m`` / ``30s`` / ``1h`` -> seconds. A malformed value is a usage error."""
    m = re.fullmatch(r"\s*(\d+)\s*([smh])\s*", (spec or "").lower())
    if not m or int(m.group(1)) <= 0:
        raise ValueError(
            f"--every {spec!r} is not an interval; use e.g. 30s, 5m, 1h.")
    return int(m.group(1)) * {"s": 1, "m": 60, "h": 3600}[m.group(2)]


# --- rules -------------------------------------------------------------------

def load_rules(path: str) -> List[dict]:
    """Read and validate a rules file (a JSON list, or ``{"rules": [...]}``).
    Every problem is a ``ValueError`` naming the rule, so it exits 2 before any
    call is touched."""
    try:
        with _errors.open_regular(path, "r", encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError) as exc:
        raise ValueError(f"rules file {path!r} is not readable JSON ({exc})") from exc
    if isinstance(doc, dict):
        doc = doc.get("rules")
    if not isinstance(doc, list) or not doc:
        raise ValueError(
            f"rules file {path!r} must hold a non-empty list of rules "
            '(or {"rules": [...]}); see docs/MONITOR.md')
    rules, seen = [], set()
    for i, raw in enumerate(doc, 1):
        rules.append(_validate_rule(raw, i, seen))
    return rules


def _validate_rule(raw: Any, i: int, seen: set, *, need_channels: bool = True) -> dict:
    if not isinstance(raw, dict):
        raise ValueError(f"rule #{i} is not an object")
    rid = raw.get("id")
    if not isinstance(rid, str) or not rid.strip():
        raise ValueError(f"rule #{i} needs a non-empty string id")
    if rid in seen:
        raise ValueError(f"rule id {rid!r} appears twice")
    seen.add(rid)
    where = f"rule {rid!r}"
    when = raw.get("when")
    if not isinstance(when, dict):
        raise ValueError(f"{where} needs a when object")
    if "metric" in when:
        if when["metric"] not in METRICS:
            raise ValueError(
                f"{where}: unknown metric {when['metric']!r}; one of "
                f"{', '.join(METRICS)}")
        if when.get("op") not in OPS:
            raise ValueError(f"{where}: op must be one of {', '.join(OPS)}")
        v = when.get("value")
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise ValueError(f"{where}: value must be a number")
        norm_when = {"metric": when["metric"], "op": when["op"], "value": float(v)}
        if when.get("stat") is not None:
            if when["stat"] not in STATS:
                raise ValueError(f"{where}: stat must be one of {', '.join(STATS)}")
            norm_when["stat"] = when["stat"]
    elif "incident_type" in when:
        itype = when["incident_type"]
        if not isinstance(itype, str) or not itype:
            raise ValueError(f"{where}: incident_type must be a string "
                             '(a kind such as "dead-air", or "any")')
        sev = when.get("severity_at_least", "warning")
        if not isinstance(sev, str) or sev.lower() not in SEVERITIES:
            raise ValueError(f"{where}: severity_at_least must be one of "
                             f"{', '.join(SEVERITIES)}")
        norm_when = {"incident_type": itype.lower(),
                     "severity_at_least": sev.lower()}
    elif "drift" in when:
        norm_when = {"drift": _validate_drift(when["drift"], where)}
    else:
        raise ValueError(f"{where}: when needs a metric, an incident_type or "
                         "a drift object")
    window = raw.get("window")
    if window is not None and "drift" in norm_when:
        raise ValueError(f"{where}: a drift rule carries its own windows "
                         "(baseline_calls, recent_calls); drop window")
    norm_window = _validate_window(window, where, stat=norm_when.get("stat"))
    channels = raw.get("channels")
    if (not isinstance(channels, list) or (need_channels and not channels)
            or any(c not in CHANNELS for c in channels)):
        raise ValueError(f"{where}: channels must be a non-empty list drawn "
                         f"from {', '.join(CHANNELS)}")
    cooldown = raw.get("cooldown_min", DEFAULT_COOLDOWN_MIN)
    if isinstance(cooldown, bool) or not isinstance(cooldown, (int, float)) or cooldown < 0:
        raise ValueError(f"{where}: cooldown_min must be a number >= 0")
    out = {"id": rid, "when": norm_when, "window": norm_window,
           "channels": list(dict.fromkeys(channels)),
           "cooldown_min": float(cooldown)}
    # optional: only these agents' calls are judged; resolve false = an open
    # incident is never closed by the monitor (left out when it is the default)
    agents = raw.get("agents")
    if agents is not None:
        if (not isinstance(agents, list) or len(agents) > MAX_RULE_AGENTS
                or any(not isinstance(a, str) or not a.strip() for a in agents)):
            raise ValueError(f"{where}: agents must be a list of agent ids "
                             f"(at most {MAX_RULE_AGENTS})")
        if agents:
            out["agents"] = list(dict.fromkeys(a.strip() for a in agents))
    resolve = raw.get("resolve", True)
    if not isinstance(resolve, bool):
        raise ValueError(f"{where}: resolve must be true or false")
    if not resolve:
        out["resolve"] = False
    return out


def agent_in_scope(scope: List[str], stack: str, agent: Optional[str]) -> bool:
    """Whether a call from ``agent`` on platform ``stack`` is in a rule's agent
    list. An entry is ``"<platform>:<agent id>"`` (rules saved by the app's form,
    so one id on two platforms stay apart) or a bare agent id (earlier rules,
    which keep matching that id on any platform)."""
    if not agent:
        return False
    return agent in scope or f"{stack}:{agent}" in scope


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _validate_window(window: Any, where: str, *, stat: Optional[str]) -> Optional[dict]:
    """The rule's window over the agent's last ``calls`` calls, in one of three
    forms: ``min_hits`` (at least that many matching calls), ``min_rate`` (at
    least that share of the calls, 0..1) or, for a metric rule with a ``stat``,
    the statistic of the metric over the calls. A rate or statistic window
    judges nothing until it holds ``min_calls`` calls."""
    if window is None:
        if stat is not None:
            raise ValueError(f"{where}: a {stat} rule needs a window "
                             '({"calls": N}) to take the statistic over')
        return None
    if not isinstance(window, dict) or not _is_int(window.get("calls")) or window["calls"] < 1:
        raise ValueError(f"{where}: window needs integer calls >= 1 and "
                         "1 <= min_hits <= calls")
    unknown = set(window) - {"calls", "min_hits", "min_rate", "min_calls"}
    if unknown:
        raise ValueError(f"{where}: window has unknown field(s) {', '.join(sorted(unknown))}")
    calls = window["calls"]
    min_calls = window.get("min_calls", min(calls, DEFAULT_MIN_CALLS))
    if not _is_int(min_calls) or not 1 <= min_calls <= calls:
        raise ValueError(f"{where}: window min_calls must be an integer 1..calls")
    has_hits, has_rate = "min_hits" in window, "min_rate" in window
    if stat is not None:
        if has_hits or has_rate:
            raise ValueError(f"{where}: a {stat} rule is judged on the statistic; "
                             "drop min_hits and min_rate from its window")
        return {"calls": calls, "min_calls": min_calls}
    if has_rate:
        rate = window["min_rate"]
        if has_hits or isinstance(rate, bool) or not isinstance(rate, (int, float)) \
                or not 0 < rate <= 1:
            raise ValueError(f"{where}: window needs one of min_hits or min_rate "
                             "(a share of the calls, above 0 and at most 1)")
        return {"calls": calls, "min_rate": float(rate), "min_calls": min_calls}
    if "min_calls" in window:
        raise ValueError(f"{where}: min_calls goes with min_rate or a stat")
    hits = window.get("min_hits")
    if not _is_int(hits) or not 1 <= hits <= calls:
        raise ValueError(f"{where}: window needs integer calls >= 1 and "
                         "1 <= min_hits <= calls")
    return {"calls": calls, "min_hits": hits}


# The rules ``hotato monitor run`` keeps on when no --rules file is given, per
# agent, each over that agent's recent calls: talk-over in 20% or more of the
# last 20 calls, dead air in 10% or more of them, the P95 of each call's typical
# reply time over the last 50 calls above 2 s, and a critical fault (a failed
# check) in 25% or more of the last 20. Each judges nothing before 10 calls,
# pages at most once an hour, and resolves once it has not matched for an hour.
DEFAULT_RULES: Tuple[dict, ...] = (
    {"id": "talk-over-rate", "when": {"incident_type": "talk-over"},
     "window": {"calls": 20, "min_rate": 0.2}, "cooldown_min": 60},
    {"id": "dead-air", "when": {"incident_type": "dead-air"},
     "window": {"calls": 20, "min_rate": 0.1}, "cooldown_min": 60},
    {"id": "slow-reply-p95",
     "when": {"metric": "reply_p50_s", "stat": "p95", "op": ">", "value": 2.0},
     "window": {"calls": 50}, "cooldown_min": 60},
    {"id": "failed-call-rate", "when": {"metric": "critical_count", "op": ">=", "value": 1},
     "window": {"calls": 20, "min_rate": 0.25}, "cooldown_min": 60},
)


def default_rules(dest: Optional["Destinations"] = None) -> List[dict]:
    """The four prebuilt rules, sending to every destination ``dest`` has set
    (none set: each transition is still written to the alert log and the
    results store, so ``hotato monitor alerts`` and ``hotato ui`` show it)."""
    channels = [c for c in CHANNELS if dest is not None and dest.configured(c)]
    seen: set = set()
    return [_validate_rule(dict(json.loads(json.dumps(r)), channels=channels), i, seen,
                           need_channels=False)
            for i, r in enumerate(DEFAULT_RULES, 1)]


def history_start(spec: Optional[str]) -> Optional[float]:
    """The first pull's ``--since``: a duration back from now (``7d``, ``30d``,
    ``90d``, ``12h``), a date (``YYYY-MM-DD``, from 00:00 UTC), or ``skip`` (no
    history: the monitor starts from now). Returns the epoch cutoff, or None
    for ``skip``. A malformed value is a ``ValueError``."""
    text = (spec or DEFAULT_BACKFILL).strip().lower()
    if text in (SKIP_HISTORY, "now", "none"):
        return None
    m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", text)
    if m:
        try:
            day = datetime.datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)),
                                    tzinfo=datetime.timezone.utc)
        except ValueError:
            raise ValueError(f"--since {spec!r} is not a calendar date") from None
        if day.timestamp() > time.time():
            raise ValueError(f"--since {spec!r} is in the future")
        return day.timestamp()
    try:
        return _capture.since_epoch(text)
    except ValueError:
        raise ValueError(
            f"--since {_capture.short_repr(spec)} is not a history window; use a duration (7d, 30d, "
            "90d, 12h), a date (YYYY-MM-DD) or skip") from None


MAX_DRIFT_CALLS = 5000


def _validate_drift(raw: Any, where: str) -> dict:
    """``{"metric", "baseline_calls", "recent_calls", and exactly one of
    "delta" or "delta_pct"}``. The sign of the delta is the direction: -20
    fires when the recent mean falls 20 or more below the baseline mean, +2
    when it rises 2 or more above it."""
    if not isinstance(raw, dict):
        raise ValueError(f"{where}: drift must be an object")
    unknown = set(raw) - {"metric", "baseline_calls", "recent_calls", "delta",
                          "delta_pct"}
    if unknown:
        raise ValueError(f"{where}: drift has unknown field(s) "
                         f"{', '.join(sorted(unknown))}")
    metric = raw.get("metric")
    if metric not in METRICS:
        raise ValueError(f"{where}: drift metric must be one of "
                         f"{', '.join(METRICS)}")
    sizes = {}
    for key in ("baseline_calls", "recent_calls"):
        v = raw.get(key)
        if isinstance(v, bool) or not isinstance(v, int) or not 1 <= v <= MAX_DRIFT_CALLS:
            raise ValueError(f"{where}: drift {key} must be an integer "
                             f"1..{MAX_DRIFT_CALLS}")
        sizes[key] = v
    has_abs, has_pct = "delta" in raw, "delta_pct" in raw
    if has_abs == has_pct:
        raise ValueError(f"{where}: drift needs exactly one of delta (in the "
                         "metric's units) or delta_pct (percent of the "
                         "baseline mean)")
    key = "delta" if has_abs else "delta_pct"
    d = raw[key]
    if (isinstance(d, bool) or not isinstance(d, (int, float)) or d == 0
            or not math.isfinite(d)):
        raise ValueError(f"{where}: drift {key} must be a non-zero number "
                         "(its sign is the direction)")
    return {"metric": metric, "baseline_calls": sizes["baseline_calls"],
            "recent_calls": sizes["recent_calls"], "unit": key,
            "threshold": float(d)}


def _drift_update(spec: dict, value: Optional[float], rs: dict) -> Optional[bool]:
    """Append this call's metric value to the rule's per-agent series and
    judge drift. Returns True (drifted past the threshold), False (measured,
    within it) or None (no value on this call, or INCONCLUSIVE: the baseline
    or recent window is not full yet). The status is kept in ``rs["drift"]``
    for ``hotato monitor trends``."""
    need_b, need_r = spec["baseline_calls"], spec["recent_calls"]
    series = list(rs.get("series") or [])
    if value is not None:
        series.append(float(value))
        series = series[-(need_b + need_r):]
        rs["series"] = series
    recent = series[-need_r:] if len(series) >= need_r else []
    baseline = series[:-need_r] if len(series) > need_r else []
    status: Dict[str, Any] = {
        "metric": spec["metric"], "threshold": spec["threshold"],
        "unit": spec["unit"], "need_baseline": need_b, "need_recent": need_r,
        "n_baseline": len(baseline), "n_recent": len(recent),
        "baseline_mean": None, "recent_mean": None, "change": None,
    }
    result: Optional[bool] = None
    if len(baseline) < need_b or len(recent) < need_r:
        status["status"] = "INCONCLUSIVE"
    else:
        b = sum(baseline) / len(baseline)
        r = sum(recent) / len(recent)
        status["baseline_mean"], status["recent_mean"] = round(b, 4), round(r, 4)
        if spec["unit"] == "delta":
            change: Optional[float] = r - b
        else:
            change = None if b == 0 else (r - b) / abs(b) * 100.0
        if change is None:
            status["status"] = "INCONCLUSIVE"
            status["reason"] = ("the baseline mean is 0, so a percent change "
                                "is undefined")
        else:
            status["change"] = round(change, 4)
            t = spec["threshold"]
            result = change <= t if t < 0 else change >= t
            status["status"] = "DRIFTING" if result else "STEADY"
    rs["drift"] = status
    return None if value is None else result


def window_stat(stat: str, values: List[float]) -> Optional[float]:
    """``mean``, ``max`` or a percentile (``p95`` = nearest rank, always one of
    the measured values) of ``values``; None when there are none."""
    from . import _stats

    if not values:
        return None
    if stat == "mean":
        return sum(values) / len(values)
    if stat == "max":
        return max(values)
    return _stats.nearest_rank(values, int(stat[1:]) / 100.0)


def _stat_update(rule: dict, value: float, rs: dict) -> bool:
    """Add this call's metric value to the rule's per-agent window and judge
    the window's statistic. Before the window holds ``min_calls`` values the
    rule judges nothing (False). The observation is kept in ``rs["observed"]``
    for the alert text."""
    when, window = rule["when"], rule["window"]
    vals = ((rs.get("values") or []) + [value])[-window["calls"]:]
    rs["values"] = vals
    stat = window_stat(when["stat"], vals) if len(vals) >= window["min_calls"] else None
    rs["observed"] = {"value": None if stat is None else round(stat, 4), "calls": len(vals)}
    return stat is not None and bool(OPS[when["op"]](stat, when["value"]))


# --- per-call measurement ----------------------------------------------------

def call_score(incidents: List[dict]) -> float:
    """Voice Stability Score of one dual-channel call: 100 with no critical
    incident, else 0 (the per-call form of the critical-free call share)."""
    return 0.0 if any(i["severity"] == "critical" for i in incidents) else 100.0


def _num(d: dict, *keys: str) -> Optional[float]:
    for k in keys:
        v = d.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return float(v)
    return None


def _rule_severity(rule: dict) -> str:
    sev = str((rule.get("when") or {}).get("severity_at_least") or "").lower()
    return "critical" if sev == "critical" else "warning"


def _event_incidents(result: dict) -> Tuple[List[dict], Dict[str, Optional[float]]]:
    """Map autopsy incidents to the event shape and collect the timing maxima
    the rule metrics read."""
    out = []
    dead_air = latency = talk_over = 0.0
    for inc in result["incidents"]:
        kind = inc["kind_key"]
        m = inc.get("measurements") or {}
        gap = _num(m, "gap_sec", "trailing_silence_sec", "silence_sec")
        over = _num(m, "overlap_sec")
        if kind == "dead-air" and gap is not None:
            dead_air = max(dead_air, gap)
        if kind in ("dead-air", "latency-spike") and gap is not None:
            latency = max(latency, gap)
        if kind in ("barge-in", "talk-over") and over is not None:
            talk_over = max(talk_over, over)
        out.append({**{k: inc[k] for k in _rule.PIN_FLAGS if k in inc},
                    "type": kind, "severity": inc["severity"].lower(),
                    "at_s": float(inc["t_sec"]),
                    "detail": str(inc.get("detail") or "")})
    extra: Dict[str, Optional[float]] = {"dead_air_s": dead_air, "latency_gap_s": latency,
                                         "talk_over_s": talk_over}
    # the call's reply times, from the autopsy scorecard (two-channel calls only)
    reply = ((result.get("scorecard") or {}).get("reply_time") or {})
    extra["reply_p50_s"] = _num(reply, "typical_sec")
    extra["reply_max_s"] = _num(reply, "slowest_sec")
    return out, extra


def _metrics(event: dict, extra: Dict[str, Optional[float]]) -> Dict[str, Optional[float]]:
    inc = event["incidents"]
    scored = event["score"] is not None or bool(inc) or extra.get("scored")
    m: Dict[str, Optional[float]] = {
        "score": event["score"],
        "incident_count": float(len(inc)) if scored else None,
        "critical_count": float(sum(i["severity"] == "critical" for i in inc)) if scored else None,
        "warning_count": float(sum(i["severity"] == "warning" for i in inc)) if scored else None,
        "duration_s": event["duration_s"],
        "dead_air_s": extra.get("dead_air_s") if scored else None,
        "latency_gap_s": extra.get("latency_gap_s") if scored else None,
        "talk_over_s": extra.get("talk_over_s") if scored else None,
        "reply_p50_s": extra.get("reply_p50_s") if scored else None,
        "reply_max_s": extra.get("reply_max_s") if scored else None,
    }
    return m



def yielded(inc: dict) -> bool:
    """True for a barge-in the agent yielded to (it went quiet within the search
    window): a handled interruption, not a missed one, so no rule fires on it."""
    from . import scan as _scan

    return inc.get("type") == "barge-in" and _scan.says_yielded(str(inc.get("detail") or ""))


def _hit(rule: dict, event: dict, metrics: Dict[str, Optional[float]]) -> Optional[bool]:
    """True/False, or None when the call carries no data for this rule (an
    unscored call, or a score on a mono call): neither a hit nor a clear. An
    incident rule never matches an interruption the agent yielded to."""
    when = rule["when"]
    if "drift" in when:
        return None  # judged against the rule's own series in Monitor._evaluate
    if "metric" in when:
        v = metrics.get(when["metric"])
        if v is None:
            return None
        return bool(OPS[when["op"]](v, when["value"]))
    if not event["_analyzed"]:
        return None
    floor = SEVERITIES.index(when["severity_at_least"])
    for inc in event["incidents"]:
        if when["incident_type"] not in ("any", inc["type"]) or yielded(inc):
            continue
        if SEVERITIES.index(inc["severity"]) >= floor:
            return True
    return False


# --- destinations and delivery ----------------------------------------------

def parse_email_list(value: Any) -> List[str]:
    """Recipients from a list or a comma/semicolon/whitespace separated string,
    de-duplicated in order. A malformed address is a ``ValueError`` (a usage
    error), so a typo is caught before the first cycle, not at the first alert."""
    if value is None:
        return []
    parts = value if isinstance(value, (list, tuple)) else re.split(r"[,;\s]+", str(value))
    out: List[str] = []
    for raw in parts:
        addr = str(raw).strip()
        if not addr:
            continue
        if not _EMAIL_RE.match(addr):
            raise ValueError(f"{addr[:80]!r} is not an email address")
        if addr.lower() not in (a.lower() for a in out):
            out.append(addr)
    if len(out) > MAX_EMAIL_RECIPIENTS:
        raise ValueError(f"at most {MAX_EMAIL_RECIPIENTS} email recipients")
    return out


@dataclass(frozen=True)
class SmtpSettings:
    """The SMTP relay email alerts go through. Every send upgrades the
    connection with STARTTLS (certificate verified) before any login or
    message; a server without STARTTLS is a failed delivery, never a plain-text
    send. The password never appears in a log line or a payload."""

    host: str = ""
    port: int = DEFAULT_SMTP_PORT
    user: str = ""
    password: str = ""
    sender: str = ""
    timeout: float = 15.0

    @classmethod
    def from_env(cls) -> "SmtpSettings":
        raw_port = (os.environ.get(ENV_SMTP_PORT) or "").strip()
        try:
            port = int(raw_port) if raw_port else DEFAULT_SMTP_PORT
        except ValueError:
            raise ValueError(f"{ENV_SMTP_PORT} must be a port number") from None
        return cls(host=(os.environ.get(ENV_SMTP_HOST) or "").strip(), port=port,
                   user=(os.environ.get(ENV_SMTP_USER) or "").strip(),
                   password=os.environ.get(ENV_SMTP_PASSWORD) or "",
                   sender=(os.environ.get(ENV_SMTP_FROM) or "").strip())

    @property
    def configured(self) -> bool:
        return bool(self.host and self.sender)


def _one_line(text: str, limit: int = 200) -> str:
    """A header-safe single line (no CR/LF, so nothing can inject a header)."""
    return " ".join(str(text).split())[:limit]


def send_email(smtp: SmtpSettings, to: List[str], subject: str, body: str) -> bool:
    """Send one plain-text email. Fail-open like :func:`hotato.notify.
    post_notification`: any SMTP, TLS or network problem is one stderr line
    naming only the relay host and returns ``False``; it never raises."""
    if not (smtp.configured and to):
        return False
    msg = EmailMessage()
    msg["From"] = _one_line(smtp.sender, 320)
    msg["To"] = ", ".join(to)
    msg["Subject"] = _one_line(subject)
    msg.set_content(body)
    try:
        with smtplib.SMTP(smtp.host, smtp.port, timeout=smtp.timeout) as srv:
            srv.ehlo()
            srv.starttls(context=ssl.create_default_context())
            srv.ehlo()
            if smtp.user:
                srv.login(smtp.user, smtp.password)
            srv.send_message(msg)
        return True
    except Exception as exc:  # noqa: BLE001 - fail-open by design, like the webhooks
        detail = type(exc).__name__
        code = getattr(exc, "smtp_code", None)
        if code:
            detail += f" {code}"
        sys.stderr.write(f"[notify] smtp {_one_line(smtp.host, 100)}:{smtp.port}: "
                         f"delivery failed, continuing ({detail})\n")
        return False


class Destinations:
    """Where alerts go. Each is explicit: a flag, else its environment
    variable (``use_env=False`` turns the environment off, so a hosted tenant
    only ever reaches the destinations it saved). A destination never appears
    in a log line or a payload."""

    def __init__(self, slack_url: Optional[str] = None,
                 pagerduty_key: Optional[str] = None,
                 webhook_url: Optional[str] = None,
                 pagerduty_url: Optional[str] = None,
                 report_url_base: Optional[str] = None,
                 teams_url: Optional[str] = None,
                 email_to: Any = None,
                 smtp: Optional[SmtpSettings] = None,
                 use_env: bool = True,
                 webhook_secrets: Optional[List[str]] = None,
                 public_only: bool = False):
        env = os.environ.get if use_env else (lambda _k: None)
        self.slack_url = slack_url or env(ENV_SLACK) or None
        self.pagerduty_key = pagerduty_key or env(ENV_PAGERDUTY) or None
        self.webhook_url = webhook_url or env(ENV_WEBHOOK) or None
        self.teams_url = teams_url or env(ENV_TEAMS) or None
        self.email_to = parse_email_list(email_to or env(ENV_EMAIL_TO))
        self.smtp = smtp if smtp is not None else (
            SmtpSettings.from_env() if use_env else SmtpSettings())
        self.pagerduty_url = (pagerduty_url or env(ENV_PAGERDUTY_URL)
                              or PAGERDUTY_EVENTS_URL)
        self.report_url_base = report_url_base
        # a hosted server never sends to its own machine or private network
        self.public_only = bool(public_only)
        # JSON webhook deliveries carry a Hotato-Signature header under these
        self.webhook_secrets = [s for s in (webhook_secrets or []) if s] or None
        for url in (self.slack_url, self.webhook_url, self.teams_url, self.pagerduty_url):
            if url:
                _notify.validate_notify_url(url)

    def post(self, url: str, payload: Dict[str, Any], **kw: Any) -> bool:
        """:func:`hotato.notify.post_notification` under this server's rule on
        private addresses. Every webhook delivery goes through here."""
        if self.public_only:
            kw["public_only"] = True
        return _notify.post_notification(url, payload, **kw)

    def configured(self, channel: str) -> bool:
        return bool({"slack": self.slack_url, "pagerduty": self.pagerduty_key,
                     "webhook": self.webhook_url, "teams": self.teams_url,
                     "email": self.email_to and self.smtp.configured}[channel])

    def require(self, rules: List[dict]) -> None:
        for r in rules:
            for ch in r["channels"]:
                if not self.configured(ch):
                    flag = {"slack": f"--slack-webhook-url or {ENV_SLACK}",
                            "pagerduty": f"--pagerduty-routing-key or {ENV_PAGERDUTY}",
                            "webhook": f"--webhook-url or {ENV_WEBHOOK}",
                            "teams": f"--teams-webhook-url or {ENV_TEAMS}",
                            "email": (f"--email-to or {ENV_EMAIL_TO}, plus "
                                      f"{ENV_SMTP_HOST} and {ENV_SMTP_FROM}")}[ch]
                    raise ValueError(
                        f"rule {r['id']!r} sends to {ch} but no destination is "
                        f"set; pass {flag}.")


def _report_ref(dest: Destinations, report_path: Optional[str]) -> Optional[str]:
    if not report_path:
        return None
    if dest.report_url_base:
        return dest.report_url_base.rstrip("/") + "/" + os.path.basename(report_path)
    return report_path


def _describe_hit(rule: dict, event: dict) -> str:
    w = rule["when"]
    if "drift" in w:
        d = w["drift"]
        unit = "%" if d["unit"] == "delta_pct" else ""
        what = (f"{d['metric']} mean over the last {d['recent_calls']} calls "
                f"moved {d['threshold']:+g}{unit} or more from the "
                f"{d['baseline_calls']} calls before them")
        obs = (event.get("_drift") or {}).get(rule["id"])
        if obs and obs.get("change") is not None:
            what += (f" ({obs['baseline_mean']:g} -> {obs['recent_mean']:g}, "
                     f"change {obs['change']:+g}{unit})")
        return what
    win = rule.get("window") or {}
    seen = (event.get("_observed") or {}).get(rule["id"]) or {}
    if "metric" in w and w.get("stat"):
        what = (f"{w['stat'].upper()} of {w['metric']} over the last {win['calls']} "
                f"calls {w['op']} {w['value']:g}")
        if seen.get("value") is not None:
            what += f" (now {seen['value']:g} over {seen['calls']} calls)"
        return what
    if "metric" in w:
        what = f"{w['metric']} {w['op']} {w['value']:g}"
    else:
        what = (f"{w['incident_type']} incident, {w['severity_at_least']} or worse")
        what = _channels.assumption(event.get("advice_withheld")) + what
    if "min_rate" in win:
        what += (f" in at least {win['min_rate'] * 100:g}% of the last "
                 f"{win['calls']} calls")
        if seen.get("calls"):
            what += f" (now {seen['hits']} of {seen['calls']})"
    elif win:
        what += (f" in at least {win['min_hits']} of the last "
                 f"{win['calls']} calls")
    return what


def _incident_lines(event: dict, limit: int = 5) -> List[str]:
    notice = event.get("advice_withheld")
    assumption = _channels.assumption(notice)
    lines = [notice] if notice else []
    for i in event["incidents"][:limit]:
        lines.append(f"{assumption}{i['severity'].upper()} {i['type']} at {i['at_s']:.1f}s: "
                     f"{i['detail']}")
    extra = len(event["incidents"]) - limit
    if extra > 0:
        lines.append(f"... and {extra} more")
    return lines


def slack_message(rule: dict, event: dict, ref: Optional[str],
                  prefix: str = "") -> dict:
    """A readable Block Kit message: what fired, which call, the score, the
    incidents, and where the report lives."""
    score = "n/a" if event["score"] is None else f"{event['score']:g}"
    agent = event.get("agent_id") or "unknown agent"
    head = f"{prefix}Hotato alert: {rule['id']}"
    blocks = [
        {"type": "header", "text": {"type": "plain_text", "text": head[:150]}},
        {"type": "section", "text": {"type": "mrkdwn", "text": (
            f"*Rule:* {_describe_hit(rule, event)}\n*Call:* `{event['call_id']}` "
            f"on {event['stack']} ({agent})")}},
        {"type": "section", "fields": [
            {"type": "mrkdwn", "text": f"*Score*\n{score} / 100"},
            {"type": "mrkdwn", "text": f"*Incidents*\n{len(event['incidents'])}"},
        ]},
    ]
    lines = _incident_lines(event)
    if lines:
        blocks.append({"type": "section", "text": {
            "type": "mrkdwn", "text": "\n".join(f"- {l}" for l in lines)[:2900]}})
    if ref:
        blocks.append({"type": "context", "elements": [
            {"type": "mrkdwn", "text": f"Report: {ref}"}]})
    return {"text": f"{head} on call {event['call_id']} (score {score})",
            "blocks": blocks}


def _alert_fields(rule: dict, event: dict) -> List[Tuple[str, str]]:
    score = "n/a" if event["score"] is None else f"{event['score']:g}"
    agent = event.get("agent_id") or "unknown agent"
    return [("Rule", _describe_hit(rule, event)),
            ("Call", f"{event['call_id']} on {event['stack']} ({agent})"),
            ("Score", f"{score} / 100"),
            ("Incidents", str(len(event["incidents"])))]


def _is_link(ref: Optional[str]) -> bool:
    return bool(ref) and str(ref).lower().startswith(("https://", "http://"))


def teams_message(rule: dict, event: dict, ref: Optional[str],
                  prefix: str = "") -> dict:
    """A Microsoft Teams incoming-webhook message card with the same fields as
    the Slack message, and an Open button when the reference is a link."""
    head = f"{prefix}Hotato alert: {rule['id']}"
    critical = any(i["severity"] == "critical" for i in event["incidents"])
    section: Dict[str, Any] = {
        "activityTitle": head[:150],
        "facts": [{"name": k, "value": v} for k, v in _alert_fields(rule, event)],
        "markdown": False,
    }
    lines = _incident_lines(event)
    if lines:
        section["text"] = "\n\n".join(lines)[:2900]
    card: Dict[str, Any] = {
        "@type": "MessageCard",
        "@context": "https://schema.org/extensions",
        "summary": f"{head} on call {event['call_id']}"[:150],
        "themeColor": "C0392B" if critical else "E67E22",
        "title": head[:150],
        "sections": [section],
    }
    if _is_link(ref):
        card["potentialAction"] = [{"@type": "OpenUri", "name": "Open in hotato",
                                    "targets": [{"os": "default", "uri": ref}]}]
    elif ref:
        section["facts"].append({"name": "Report", "value": str(ref)})
    return card


def email_message(rule: dict, event: dict, ref: Optional[str],
                  prefix: str = "") -> Tuple[str, str]:
    """(subject, plain-text body): the alert summary and the console link."""
    head = f"{prefix}Hotato alert: {rule['id']}"
    subject = f"{head} on call {event['call_id']}"
    body = [head, ""]
    body += [f"{k}: {v}" for k, v in _alert_fields(rule, event)]
    lines = _incident_lines(event)
    if lines:
        body += ["", "Incidents:"] + [f"- {l}" for l in lines]
    if ref:
        body += ["", f"Open in the console: {ref}"]
    body += ["", "Sent by the hotato monitor for the alert rule above."]
    return _one_line(subject), "\n".join(body) + "\n"


def pagerduty_event(action: str, rule: dict, agent_id: Optional[str], key: str,
                    event: Optional[dict] = None, ref: Optional[str] = None,
                    source: str = "hotato-monitor") -> dict:
    body: Dict[str, Any] = {
        "routing_key": key,
        "event_action": action,
        "dedup_key": dedup_key(rule["id"], agent_id),
    }
    if action == "trigger" and event is not None:
        score = "n/a" if event["score"] is None else f"{event['score']:g}"
        sev = "critical" if any(i["severity"] == "critical"
                                for i in event["incidents"]) else "warning"
        body["payload"] = {
            "summary": (f"Hotato rule {rule['id']}: {_describe_hit(rule, event)} "
                        f"(call {event['call_id']}, score {score})")[:1024],
            "source": f"{source}:{event['stack']}",
            "severity": sev,
            "custom_details": {
                "call_id": event["call_id"], "agent_id": agent_id,
                "score": event["score"],
                "incidents": _incident_lines(event),
                "report": ref,
            },
        }
    return body


def dedup_key(rule_id: str, agent_id: Optional[str]) -> str:
    return f"hotato-{rule_id}-{agent_id or 'all-agents'}"


def _send_channel(dest: Destinations, channel: str, rule: dict, event: dict,
                  ref: Optional[str], prefix: str = "") -> bool:
    if channel == "slack":
        return dest.post(dest.slack_url,
                                         slack_message(rule, event, ref, prefix))
    if channel == "teams":
        return dest.post(dest.teams_url,
                                         teams_message(rule, event, ref, prefix))
    if channel == "email":
        subject, body = email_message(rule, event, ref, prefix)
        return send_email(dest.smtp, dest.email_to, subject, body)
    if channel == "pagerduty":
        return dest.post(
            dest.pagerduty_url,
            pagerduty_event("trigger", rule, event.get("agent_id"),
                            dest.pagerduty_key, event, ref))
    counts = {"incidents": len(event["incidents"])}
    payload = _notify.build_payload(
        kind="monitor-alert",
        text=(f"hotato monitor: rule {rule['id']} fired on call "
              f"{event['call_id']} ({_describe_hit(rule, event)})"),
        counts=counts,
        **({"advice_withheld": event["advice_withheld"]} if event.get("advice_withheld") else {}),
        artifacts={"report": ref} if ref else {},
        rule_id=rule["id"], call_id=event["call_id"], stack=event["stack"],
        agent_id=event.get("agent_id"), score=event["score"],
        started_at=event.get("started_at"), incidents=event["incidents"])
    return dest.post(dest.webhook_url, payload, secrets=dest.webhook_secrets)


NOTICE_CHANNELS = ("slack", "teams", "webhook", "email")


def send_notice(dest: Destinations, title: str, text: str, *, kind: str = "monitor-notice",
                link: Optional[str] = None) -> List[str]:
    """Post one operational notice (not an alert: no rule, no call) to every
    configured channel except PagerDuty, which pages a person. Same fail-open
    delivery as an alert. Returns the channels that accepted it."""
    sent = []
    for ch in NOTICE_CHANNELS:
        if not dest.configured(ch):
            continue
        if ch == "slack":
            ok = dest.post(dest.slack_url, {
                "text": f"{title}: {text}" + (f" {link}" if link else ""),
                "blocks": [{"type": "header", "text": {"type": "plain_text",
                                                       "text": title[:150]}},
                           {"type": "section", "text": {"type": "mrkdwn", "text": (
                               text + (f"\n{link}" if link else ""))[:2900]}}]})
        elif ch == "teams":
            card: Dict[str, Any] = {"@type": "MessageCard",
                                    "@context": "https://schema.org/extensions",
                                    "summary": title[:150], "title": title[:150],
                                    "text": text[:2900], "themeColor": "E67E22"}
            if _is_link(link):
                card["potentialAction"] = [{"@type": "OpenUri", "name": "Open in hotato",
                                            "targets": [{"os": "default", "uri": link}]}]
            ok = dest.post(dest.teams_url, card)
        elif ch == "webhook":
            ok = dest.post(dest.webhook_url, _notify.build_payload(
                kind=kind, text=f"{title}: {text}", counts={},
                artifacts={"console": link} if link else {}), secrets=dest.webhook_secrets)
        else:
            ok = send_email(dest.smtp, dest.email_to, title,
                            text + (f"\n\n{link}" if link else "") + "\n")
        if ok:
            sent.append(ch)
    return sent


# --- store -------------------------------------------------------------------

def _safe(ident: str) -> str:
    return _capture._safe_id(ident)


def _atomic_write(path: str, text: str) -> None:
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class Store:
    def __init__(self, root: str):
        self.root = os.path.abspath(root)
        self.events_dir = os.path.join(self.root, "events")
        self.audio_dir = os.path.join(self.root, "audio")
        self.autopsy_dir = os.path.join(self.root, "autopsy")
        self.state_path = os.path.join(self.root, "state.json")
        for d in (self.events_dir, self.audio_dir, self.autopsy_dir):
            os.makedirs(d, exist_ok=True)

    @contextmanager
    def writer(self):
        # The kernel releases the lock on close or process death. Never unlink
        # the file: two writers could otherwise lock different inodes.
        path = os.path.join(self.root, ".monitor.lock")
        try:
            lock = open(path, "a+b")
        except OSError as exc:
            raise ValueError(f"cannot write {path} ({type(exc).__name__}): the monitor "
                             "needs a store that this user may write to") from exc
        with lock as fh:
            try:
                if os.name == "nt":
                    import msvcrt

                    fh.seek(0)  # byte-range locks can extend beyond EOF
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except (BlockingIOError, PermissionError) as exc:
                raise ValueError(f"another monitor is working on this store ({self.root}): "
                                 "stop it, or give this one its own --store") from exc
            except OSError as exc:  # some network folders have no file locks
                _log(f"the store cannot be locked ({type(exc).__name__}): run only one "
                     "monitor on it")
            yield

    def event_path(self, call_id: str) -> str:
        return os.path.join(self.events_dir, f"{_safe(call_id)}.json")

    def has_event(self, call_id: str) -> bool:
        return os.path.isfile(self.event_path(call_id))

    def load_state(self) -> dict:
        try:
            with _errors.open_regular(self.state_path, "r", encoding="utf-8") as fh:
                st = json.load(fh)
            if isinstance(st, dict):
                st.setdefault("cursor", None)
                st.setdefault("pending", {})
                st.setdefault("index", {})
                st.setdefault("rules", {})
                return st
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as exc:
            raise ValueError(
                f"{self.state_path!r} is not readable JSON ({exc}); fix or "
                "delete it (deleting it rescans from --since).") from exc
        return {"cursor": None, "pending": {}, "index": {}, "rules": {}}

    def save_state(self, st: dict) -> None:
        _atomic_write(self.state_path, json.dumps(st, indent=2, sort_keys=True) + "\n")

    def write_event(self, event: dict) -> str:
        doc = {k: v for k, v in event.items() if not k.startswith("_")}
        path = self.event_path(event["call_id"])
        _atomic_write(path, json.dumps(doc, indent=2) + "\n")
        return path

    @property
    def alerts_path(self) -> str:
        return os.path.join(self.root, "alerts.jsonl")

    def append_alert(self, row: dict) -> None:
        """One line per alert transition, append-only (``hotato monitor
        alerts`` and the workspace ``/alerts`` page read it). Never holds a
        destination, a credential, audio or transcript text."""
        line = json.dumps(row, sort_keys=True, separators=(",", ":")) + "\n"
        with open(self.alerts_path, "a+b") as fh:
            end = fh.seek(0, os.SEEK_END)
            if end:
                fh.seek(end - 1)
                if fh.read(1) != b"\n":
                    # Inspect only the unterminated tail, in byte offsets: even
                    # its final UTF-8 character may be incomplete.
                    start = end
                    while start:
                        size = min(start, 4096)
                        start -= size
                        fh.seek(start)
                        pos = fh.read(size).rfind(b"\n")
                        if pos >= 0:
                            start += pos + 1
                            break
                    fh.seek(start)
                    try:
                        json.loads(fh.read().decode("utf-8"))
                    except ValueError:
                        fh.truncate(start)
                    else:
                        line = "\n" + line  # complete row, missing only its LF
            fh.write(line.encode("utf-8"))


# --- the monitor -------------------------------------------------------------

class Monitor:
    """One monitored account. ``lister`` and ``fetcher`` default to the capture
    adapters; tests inject fakes."""

    stacks: Tuple[str, ...] = STACKS

    def __init__(self, stack: str, store: Store, rules: List[dict],
                 dest: Destinations, *, creds: Optional[dict] = None,
                 allow_mono: bool = False, backfill: str = DEFAULT_BACKFILL,
                 limit: int = 50, history_limit: int = DEFAULT_HISTORY_LIMIT,
                 assistants: Optional[List[str]] = None,
                 lister: Optional[Callable] = None,
                 fetcher: Optional[Callable] = None,
                 clock: Callable[[], float] = time.time,
                 results=None, results_run: Optional[int] = None):
        if stack not in self.stacks:
            raise ValueError(f"monitor supports {', '.join(self.stacks)}; got {stack!r}")
        self.stack, self.store, self.rules, self.dest = stack, store, rules, dest
        self.creds = creds or {}
        self.allow_mono = allow_mono
        self.backfill = backfill
        self.limit = max(1, int(limit))
        self.history_limit = max(1, int(history_limit))
        # only calls from these assistants (agents) are scored; None = every one
        self.assistants = set(assistants) if assistants else None
        self.lister = lister or _capture.list_calls
        self.fetcher = fetcher or _capture.fetch_one
        self.clock = clock
        # the shared SQLite results store (hotato.store), when the caller gives one
        self.results, self.results_run = results, results_run

    @staticmethod
    def _condition(rule):
        return [rule["when"], rule["window"]]  # already normalized by validation

    def _check_conditions(self, st):
        """Forget what calls said about a rule that now asks something else;
        returns its open incidents, for the caller to close."""
        known = st.setdefault("conditions", {})
        changed, still_open = {}, []
        for rule in self.rules:
            rid, condition = rule["id"], self._condition(rule)
            if rid in known and known[rid] != condition:
                changed[rid] = rule
            known[rid] = condition  # adopt unmarked legacy windows once
        if changed:
            for key, rs in list(st["rules"].items()):
                rid = key[:-1 - len(rs["agent"] or "")] if "agent" in rs else key.partition("|")[0]
                if rid in changed:
                    del st["rules"][key]
                    if rs.get("open") and changed[rid].get("resolve") is not False:
                        still_open.append((changed[rid], rs))
        return still_open

    # -- one cycle
    def run_cycle(self) -> dict:
        if isinstance(self.store, (Store, StackStore)):
            with self.store.writer():
                return self._run_cycle()
        return self._run_cycle()

    def _run_cycle(self) -> dict:
        st, still_open = self._load()
        # The atomic state replacement commits both the updated windows and
        # this event. Publishing it separately is idempotent, even under --all.
        committed = st.pop("committing_event", None)
        if committed and not self.store.has_event(committed["call_id"]):
            self.store.write_event(committed)
        previous = list(st.get("alert_retries", []))
        for rule, rs in still_open:
            event = {"call_id": rs.get("last_call") or "", "agent_id": rs.get("agent"),
                     "stack": self.stack}
            self._close(st, rule, rs, event, self.clock())
        if still_open:
            self.store.save_state(st)
        try:
            return self._pull(st, previous)
        except Exception:
            # The listing or one call broke the cycle: the waiting alerts go out all
            # the same, from the last saved state (st may hold half a call's windows).
            if previous:
                self._retry_alerts(self._load()[0], previous)
            raise

    def _load(self) -> Tuple[dict, list]:
        st, now = self.store.load_state(), self.clock()
        still_open = self._check_conditions(st)
        # A clock set back leaves times in the future: without this a pause between
        # two alerts would last until the clock is there again.
        for rs in st["rules"].values():
            for key in ("last_hit", "last_fired"):
                if rs.get(key, 0) > now:
                    rs[key] = now
        for job in st.get("alert_retries", []):
            job["queued"] = min(job["queued"], now)
        return st, still_open

    def _pull(self, st: dict, previous: List[dict]) -> dict:
        now = self.clock()
        since = st["cursor"]
        first = since is None
        limit = self.limit
        if first:
            # the first pull: the history window (--since), up to --history-limit calls
            since = history_start(self.backfill)
            if since is None:  # --since skip: no history, start from now
                st["cursor"] = now
                st["history"] = {"since": None, "listed": 0, "skipped": True, "floor": now}
                self._retry_alerts(st, previous)
                self._sweep(st, now)
                self.store.save_state(st)
                return {"listed": 0, "scored": 0, "unscored": 0, "retry": 0,
                        "alerts": 0, "events": [], "history": st["history"]}
            limit = max(self.limit, self.history_limit)
        else:
            # A store from before has no floor (skip kept none, history.since drops
            # fractions): never reach behind the cursor it had.
            floor = st.setdefault("history", {}).setdefault("floor", since)
            since = max(floor, since - LATE_CALL_S)
        options = {}
        if not first and isinstance(getattr(self.lister, "__self__", None), SessionSource):
            # Oldest first: sessions already handled must not fill the page. Those
            # that --assistant leaves out are listed once, to be counted.
            options["accept"] = lambda it: (
                (not self.assistants or it.get("agent_id") in self.assistants
                 or it["created"] > st["cursor"])
                and it["id"] not in st["pending"] and not self.store.has_event(it["id"]))
        items = self.lister(self.stack, self.creds, since=since, limit=limit, **options)
        if (not first and not options and len(items) >= limit
                and not any((it.get("created") or 0) > st["cursor"] for it in items)):
            # The last hour alone filled the page. A platform that lists the oldest
            # first would never show a newer call: ask from the cursor on too.
            have = {it["id"] for it in items}
            items = items + [it for it in self.lister(self.stack, self.creds,
                                                      since=st["cursor"], limit=limit)
                             if it["id"] not in have]
        if first and len(items) >= limit:
            _log(f"{len(items)} calls listed for the history window (the "
                 "--history-limit); older calls in the window are left out: raise "
                 "--history-limit or shorten --since")
        elif len(items) >= limit and all((it.get("created") or since) > st["cursor"]
                                         for it in items):
            _log(f"{len(items)} calls listed (the --limit); raise --limit or "
                 "shorten --every if calls are arriving faster than that")
        listed_all = items
        items = self._only_assistants(items, st["cursor"])
        todo: Dict[str, dict] = {}
        for it in items:
            if not self.store.has_event(it["id"]):
                todo[it["id"]] = dict(it)
        for cid, meta in st["pending"].items():
            if not self.store.has_event(cid):
                todo.setdefault(cid, {"id": cid, "created": meta.get("created"),
                                      "agent_id": meta.get("agent_id")})
        if not first:  # the look back lists the last hour again: count what is new
            items = [it for it in items if it["id"] in todo and it["id"] not in st["pending"]]
        order = sorted(todo.values(), key=lambda it: (it.get("created") or 0.0))
        summary = {"listed": len(items), "scored": 0, "unscored": 0,
                   "retry": 0, "alerts": 0, "events": []}
        newest = st["cursor"]
        if first:
            st["history"] = {"since": _now_iso(since), "floor": since, "listed": len(items),
                             "to_score": len(order),
                             "assistants": sorted(self.assistants or [])}
        for n, it in enumerate(order, 1):
            if first and n % HISTORY_CHECKPOINT == 0:
                # a long first pull saves its rule state as it goes; a restart
                # lists the window again and skips every call already scored
                self.store.save_state(st)
            res = self._handle(it, st)
            if res == "retry":
                summary["retry"] += 1
                continue
            if res == "skip":
                continue
            summary["scored" if res["_analyzed"] else "unscored"] += 1
            summary["alerts"] += len(res["alerts_fired"])
            summary["events"].append(res["call_id"])
        # the cursor moves past every listed call, kept or filtered out by
        # --assistant, and a first pull that listed nothing starts from now:
        # otherwise each tick of --every would list the whole history again
        for it in listed_all:
            c = it.get("created")
            if c is not None and (newest is None or c > newest):
                newest = c
        if newest is None and first:
            newest = now
        self._retry_alerts(st, previous)
        st["cursor"] = newest
        self._sweep(st, now)
        self.store.save_state(st)
        if first:
            summary["history"] = st["history"]
        return summary

    def _only_assistants(self, items: List[dict], cursor: Optional[float]) -> List[dict]:
        """The listed calls from the --assistant ids (all of them without one).
        A call whose listing names no assistant is left out, and counted, unless
        the list request itself was scoped to one of those assistants."""
        if not self.assistants:
            return items
        scoped = self.creds.get("agent_id")
        if scoped and str(scoped) in self.assistants:
            # the vendor list was already limited to this assistant
            items = [it if it.get("agent_id") else {**it, "agent_id": str(scoped)}
                     for it in items]
        keep = [it for it in items if it.get("agent_id") in self.assistants]
        # said once, not again for each repeat of the look back
        unnamed = sum(1 for it in items if not it.get("agent_id")
                      and (cursor is None or (it.get("created") or cursor) >= cursor))
        if unnamed:
            _log(f"{unnamed} listed {self.stack} call(s) name no assistant, so "
                 "--assistant leaves them out")
        return keep

    def _handle(self, it: dict, st: dict):
        cid = it["id"]
        if self._past_retention(it):
            # the store would not keep it (a backfilled call past the workspace's
            # calls retention): not fetched, not scored, no alert, no rule state
            st["pending"].pop(cid, None)
            return "skip"
        dest_wav = os.path.join(self.store.audio_dir, f"{self.stack}__{_safe(cid)}.wav")
        try:
            wav = self.fetcher(self.stack, cid, self.creds, dest_wav,
                               allow_mono=self.allow_mono)
        except Exception as exc:  # noqa: BLE001 - one bad call never stops the cycle
            meta = st["pending"].setdefault(cid, {"attempts": 0})
            meta["attempts"] += 1
            meta["created"] = it.get("created")
            meta["agent_id"] = it.get("agent_id")
            _log(f"{cid}: not fetched (attempt {meta['attempts']}/"
                 f"{MAX_FETCH_ATTEMPTS}): {exc}")
            if meta["attempts"] < MAX_FETCH_ATTEMPTS:
                return "retry"
            return self._finish(it, st, None, None, None)
        try:
            from . import autopsy as _autopsy

            # The side the fetch knows; else a platform call says it was assumed.
            known = _capture._known_caller(wav)
            sides = {}
            if known is not None or self.stack in _capture.PULL_STACKS:
                from .channels import platform_why

                caller = 0 if known is None else known
                source = "assumed" if known is None else "platform"
                sides = {"caller_channel": caller, "agent_channel": 1 - caller,
                         "channel_source": source,
                         "channel_note": platform_why(source, caller, self.stack,
                                                      monitor=True)}
            result, html = _autopsy.run_autopsy(wav, embed_audio=False, **sides)
        except ValueError as exc:
            _log(f"{cid}: not scorable: {exc}")
            return self._finish(it, st, None, None, None)
        apx = result["id"]
        report = os.path.join(self.store.autopsy_dir, f"autopsy-{apx}.html")
        envelope = os.path.join(self.store.autopsy_dir, f"autopsy-{apx}.json")
        result["report_path"], result["envelope_path"] = report, envelope
        _atomic_write(report, html)
        _autopsy.persist_envelope(result, _write_autopsy_json)
        st["index"][cid] = apx
        return self._finish(it, st, result, report, wav)

    def _finish(self, it, st, result, report, wav):
        cid = it["id"]
        created = it.get("created")
        unjudged = False
        if result is not None:
            incidents, extra = _event_incidents(result)
            mono = result.get("mode") == "mono"
            score = None if mono else call_score(incidents)
            if score and not _is_judged(result):
                # Too unclear to judge and no critical found: not a clean call.
                unjudged = True
                score = None
                _log(f"{cid}: {result['signal_check']['message']}")
            extra["scored"] = True
            duration = float(result["duration_sec"])
        else:
            incidents, extra, score, duration = [], {"scored": False}, None, None
        event = {
            "schema": EVENT_SCHEMA, "call_id": cid, "stack": self.stack,
            "agent_id": it.get("agent_id"),
            "started_at": (_now_iso(it.get("started", created))
                           if created is not None else None),
            "duration_s": duration, "score": score, "incidents": incidents,
            "alerts_fired": [], "report_path": report,
            "scored_at": _now_iso(self.clock()),
            "_analyzed": result is not None,
            "_unjudged": unjudged,
            # for a store that keeps the evidence (the hosted console's): the scored
            # recording, the autopsy result and the listed item; never written out
            "_wav": wav, "_result": result, "_item": dict(it),
        }
        notice = ((result or {}).get("channel_mapping") or {}).get("advice_withheld")
        if notice:
            event["advice_withheld"] = notice
        metrics = _metrics(event, extra)
        event["alerts_fired"] = self._evaluate(event, metrics, st)
        st["pending"].pop(cid, None)
        if isinstance(self.store, (Store, StackStore)):
            doc = {k: v for k, v in event.items() if not k.startswith("_")}
            self.store.save_state(dict(st, committing_event=doc))
        self.store.write_event(event)
        self._record_result(event)
        return event

    def _results_call(self, event: dict) -> int:
        return self.results.add_call(
            platform=self.stack, external_id=event["call_id"],
            started_at=event.get("started_at"), duration_s=event.get("duration_s"),
            audio_path=event.get("_wav"), agent=event.get("agent_id"),
            tags=("monitor",))

    def _record_result(self, event: dict) -> None:
        """Mirror the scored call into the shared results store so it shows in
        ``hotato ui`` trends. A store failure is logged, never fatal."""
        if self.results is None:
            return
        try:
            call = self._results_call(event)
            doc = {k: v for k, v in event.items() if not k.startswith("_")}
            ok = None
            if event.get("_analyzed"):
                ok = not any(i["severity"] == "critical" for i in event["incidents"])
                if ok and not _is_judged(event.get("_result") or {}):
                    ok = None
            self.results.add_result(self.results_run, call, doc, kind="monitor", ok=ok)
        except Exception as exc:  # noqa: BLE001 - the file store stays the record
            _log(f"results store not written ({type(exc).__name__}: {exc})")

    def _record_alert(self, state: str, rule: dict, event: dict) -> None:
        if self.results is None or state != "FIRING":
            return
        try:
            call = self._results_call(event)
            self.results.add_alert(
                rule["id"], _describe_hit(rule, event),
                severity=_rule_severity(rule), call_id=call, run_id=self.results_run,
                meta={"stack": event.get("stack"), "agent_id": event.get("agent_id"),
                      "score": event.get("score")})
        except Exception as exc:  # noqa: BLE001
            _log(f"results store not written ({type(exc).__name__}: {exc})")

    def _past_retention(self, it: dict) -> bool:
        check = getattr(self.store, "past_retention", None)
        when = it.get("started", it.get("created"))
        if check is None or when is None:
            return False
        return bool(check(_now_iso(when)))

    # -- rules
    def _evaluate(self, event: dict, metrics: dict, st: dict) -> List[str]:
        fired: List[str] = []
        now = self.clock()
        agent = event.get("agent_id")
        for rule in self.rules:
            if rule.get("agents") and not agent_in_scope(rule["agents"], self.stack, agent):
                continue  # a rule scoped to other agents never judges this call
            key = f"{rule['id']}|{agent or ''}"
            when, window = rule["when"], rule["window"]
            if window and "min_rate" in window and event.get("_unjudged"):
                continue  # neither a hit nor a clean call in the rate denominator
            if "drift" in when:
                spec = when["drift"]
                if metrics.get(spec["metric"]) is None:
                    continue  # no data on this call: the series is unchanged
                rs = st["rules"].setdefault(key, {})
                rs["agent"] = agent  # also identify an incomplete series
                hit = _drift_update(spec, metrics[spec["metric"]], rs)
                event.setdefault("_drift", {})[rule["id"]] = rs["drift"]
            elif when.get("stat"):
                value = metrics.get(when["metric"])
                if value is None:
                    continue  # no data on this call: the window is unchanged
                rs = st["rules"].setdefault(key, {})
                hit = _stat_update(rule, float(value), rs)
                event.setdefault("_observed", {})[rule["id"]] = dict(rs["observed"])
            else:
                hit = _hit(rule, event, metrics)
            if hit is None:
                continue
            rs = st["rules"].setdefault(key, {})
            if window and not when.get("stat"):
                hist = (rs.get("history") or []) + [bool(hit)]
                hist = hist[-window["calls"]:]
                rs["history"] = hist
                if "min_rate" in window:
                    rs["observed"] = {"hits": sum(hist), "calls": len(hist)}
                    event.setdefault("_observed", {})[rule["id"]] = dict(rs["observed"])
                    active = (len(hist) >= window["min_calls"]
                              and sum(hist) >= window["min_rate"] * len(hist) - 1e-9)
                    # A clean call can complete min_calls, or follow an alert that
                    # could not be sent: the share alone opens the incident.
                    if active and not rs.get("open"):
                        hit = True
                else:
                    active = sum(hist) >= window["min_hits"]
            else:
                active = bool(hit)
            if hit:
                rs["last_hit"] = now
            rs["clean"], rs["agent"], rs["last_call"] = not active, agent, event["call_id"]
            if active:
                cooled = (now - rs.get("last_fired", 0.0)) >= rule["cooldown_min"] * 60
                if hit and (not rs.get("open") or cooled):
                    # a rule with no channel (a default rule with no destination
                    # set) is recorded: the alert log and the results store
                    delivered = (self._dispatch(st, rule, event, now)
                                 if rule["channels"] else None)
                    self._log_transition("FIRING", rule, event, now, delivered)
                    if delivered or not rule["channels"]:
                        rs["last_fired"], rs["open"] = now, True
                        fired.append(rule["id"])
            elif rs.get("open") and self._quiet(rule, rs, now):
                self._close(st, rule, rs, event, now)
        return fired

    @staticmethod
    def _quiet(rule: dict, rs: dict, now: float) -> bool:
        """An open incident resolves once its rule has not matched for the
        cooldown: a rule that flaps (hit, clean, hit) inside it stays one open
        incident, not a resolve and a fresh page on every re-open."""
        if rule.get("resolve") is False:
            return False   # the rule asked to stay open until someone closes it
        last = rs.get("last_hit", rs.get("last_fired", 0.0))
        return (now - last) >= rule["cooldown_min"] * 60

    def _close(self, st: dict, rule: dict, rs: dict, event: dict, now: float) -> None:
        self._dispatch(st, rule, event, now, resolve=True)
        rs["open"] = False
        self._log_transition("RESOLVED", rule, event, now, None)

    def _sweep(self, st: dict, now: float) -> None:
        """Resolve each open incident whose last evaluated call was clean and
        whose cooldown has passed since its last hit, with no new call needed
        (a low-traffic agent would otherwise stay paged)."""
        rules = {r["id"]: r for r in self.rules}
        for key, rs in st["rules"].items():
            if "agent" not in rs:
                continue  # state from before the sweep: resolved by its next call
            rule = rules.get(key[:len(key) - len(rs["agent"] or "") - 1])
            if rule is None or not (rs.get("open") and rs.get("clean")):
                continue
            if self._quiet(rule, rs, now):
                event = {"call_id": rs.get("last_call") or "",
                         "agent_id": rs.get("agent"), "stack": self.stack}
                self._close(st, rule, rs, event, now)

    def _log_transition(self, state: str, rule: dict, event: dict, now: float,
                        delivered: Optional[bool]) -> None:
        self._record_alert(state, rule, event)
        append = getattr(self.store, "append_alert", None)
        if append is None:
            return  # a store without an alert log (the hosted console's)
        row = {"at": _now_iso(now), "state": state, "rule_id": rule["id"],
               "agent_id": event.get("agent_id"), "call_id": event["call_id"],
               "stack": event.get("stack"), "score": event.get("score"),
               "detail": _describe_hit(rule, event)}
        if delivered is not None:
            row["delivered"] = bool(delivered)
        try:
            append(row)
        except OSError as exc:
            _log(f"alert log not written ({type(exc).__name__}); alerts still sent")

    def _attempt(self, job: dict) -> bool:
        rule, event = job["rule"], job["event"]
        try:
            if job["resolve"]:
                return self._resolve(rule, event.get("agent_id"))
            if job["linked"] and not self.dest.report_url_base:
                event = dict(event, report_path=None)  # never fall back to a local path
            return self._deliver(rule, event)
        except Exception as exc:  # a transport can also raise instead of returning False
            _log(f"{job['channel']}: delivery failed ({type(exc).__name__})")
            return False

    def _retire(self, st, job, reason):
        st["alert_retries"].remove(job)
        if reason == "sent":
            self.store.save_state(st)  # acknowledge before logging or sending again
        event = job["event"]
        try:
            self.store.append_alert(dict(
                at=_now_iso(self.clock()), state="RETRIED" if reason == "sent" else "GAVE_UP",
                rule_id=job["rule"]["id"], agent_id=event.get("agent_id"),
                stack=event["stack"], call_id=event["call_id"], channel=job["channel"],
                reason=reason, delivered=reason == "sent", resolve=job["resolve"]))
        except OSError:
            _log("alert retry log not written")
        if reason in ("expired", "disabled"):
            self.store.save_state(st)  # even if the listing failed

    def _dispatch(self, st, rule, event, now, resolve=False):
        if not isinstance(getattr(self, "store", None), (Store, StackStore)):
            if resolve:
                return self._resolve(rule, event.get("agent_id"))
            return self._deliver(rule, event)  # hosted stores and preview
        # Freeze only the existing message inputs, not destinations, raw vendor
        # metadata, audio, or the autopsy envelope. Window observations change.
        fields = ("call_id", "agent_id", "stack", "started_at", "score", "incidents",
                  "advice_withheld", "report_path", "_drift", "_observed")
        snapshot = {k: event[k] for k in fields if k in event}
        queue = st.setdefault("alert_retries", [])
        ok = False
        for ch in rule["channels"]:
            if resolve and ch != "pagerduty":
                continue
            # Preserve next-hit delivery: the newest notification for this
            # incident/channel supersedes a stale page (including on resolve).
            for old in queue[:]:
                if (old["channel"] == ch and old["rule"]["id"] == rule["id"]
                        and old["event"].get("agent_id") == event.get("agent_id")):
                    self._retire(st, old, "superseded")
            job = dict(channel=ch, event=snapshot, rule=dict(rule, channels=[ch]), queued=now,
                       resolve=resolve, linked=bool(self.dest.report_url_base))
            if self._attempt(job):
                ok = True
            else:
                if len(queue) >= MAX_ALERT_RETRIES:
                    self._retire(st, queue[0], "capacity")
                queue.append(job)
        return ok

    def _retry_alerts(self, st, previous):
        queue = st.get("alert_retries", [])
        while previous:  # each one once in a cycle, also when the cycle breaks off here
            job = previous.pop(0)
            if job not in queue:
                continue
            now = self.clock()
            event, rid = job["event"], job["rule"]["id"]
            if now - job["queued"] >= 86400:
                self._retire(st, job, "expired")
            elif event["stack"] != self.stack:
                continue
            elif not any(r["id"] == rid and job["channel"] in r["channels"]
                         and self._condition(r) == self._condition(job["rule"])
                         and (not r.get("agents") or agent_in_scope(
                             r["agents"], self.stack, event.get("agent_id")))
                         for r in self.rules):
                self._retire(st, job, "disabled")
            elif self._attempt(job):
                # no row: a changed rule was closed, and its row with it
                rs = st["rules"].get(f"{rid}|{event.get('agent_id') or ''}")
                if rs and not job["resolve"] and rs.get("last_fired", -1) < job["queued"]:
                    rs["open"], rs["last_fired"] = True, now
                self._retire(st, job, "sent")

    def _deliver(self, rule: dict, event: dict) -> bool:
        ref = _report_ref(self.dest, event.get("report_path"))
        ok = False
        for ch in rule["channels"]:
            if _send_channel(self.dest, ch, rule, event, ref):
                ok = True
        return ok

    def _resolve(self, rule: dict, agent: Optional[str]) -> bool:
        if "pagerduty" in rule["channels"] and self.dest.pagerduty_key:
            return self.dest.post(
                self.dest.pagerduty_url,
                pagerduty_event("resolve", rule, agent, self.dest.pagerduty_key))
        return False


def _write_autopsy_json(path: str, data: dict) -> None:
    _atomic_write(path, json.dumps(data, indent=2, sort_keys=True) + "\n")


# --- commands ---------------------------------------------------------------

def run_monitor(stack: Optional[str], *, every: str = "5m", once: bool = False,
                rules_path: Optional[str] = None, store: str = "hotato-monitor",
                api_key: Optional[str] = None, allow_mono: bool = False,
                since: str = DEFAULT_BACKFILL, limit: int = 50,
                dest: Optional[Destinations] = None, fmt: str = "text",
                max_cycles: Optional[int] = None,
                lister: Optional[Callable] = None,
                fetcher: Optional[Callable] = None,
                sessions: Optional[str] = None,
                account_sid: Optional[str] = None,
                auth_token: Optional[str] = None,
                agent_id: Optional[str] = None,
                model_id: Optional[str] = None,
                results=None, all_connections: bool = False,
                history_limit: int = DEFAULT_HISTORY_LIMIT,
                assistants: Optional[List[str]] = None,
                use_default_rules: bool = True) -> int:
    """``hotato monitor run``: one stack (``stack``), or with
    ``all_connections`` every stack saved with ``hotato connect``, each cycle
    polling them in turn into one store. Without ``rules_path`` the four
    prebuilt rules (:data:`DEFAULT_RULES`) are on unless ``use_default_rules``
    is False."""
    interval = parse_every(every)
    history_start(since)  # validate the window up front
    dest = dest or Destinations()
    if rules_path:
        rules = load_rules(rules_path)
    else:
        rules = default_rules(dest) if use_default_rules else []
    dest.require(rules)
    if all_connections:
        if stack:
            raise ValueError("pass --stack or --all, not both")
        plans = _connected_plans(allow_mono, sessions, lister, fetcher)
    else:
        stack = (stack or "").strip().lower()
        if stack not in STACKS:
            raise ValueError(f"monitor supports {', '.join(STACKS)}; got {stack!r}")
        if not agent_id and assistants and len(assistants) == 1 and \
                "agent_id" in _capture.CONNECT_SPECS.get(stack, {}).get("optional", ()):
            agent_id = assistants[0]  # the list endpoint can scope to that one agent
        plans = [_stack_plan(stack, allow_mono=allow_mono, sessions=sessions,
                             lister=lister, fetcher=fetcher, api_key=api_key,
                             account_sid=account_sid, auth_token=auth_token,
                             agent_id=agent_id, model_id=model_id)]
    label = "all" if all_connections else plans[0][0]
    root = Store(store)
    with root.writer():
        run_id = (results.start_run("monitor", label=label, meta={"every": every})
                  if results is not None else None)
        mons = []
        for st_name, creds, lst, fch in plans:
            view = StackStore(root, st_name) if all_connections else root
            mons.append(Monitor(st_name, view, rules, dest, creds=creds,
                                allow_mono=allow_mono, backfill=since, limit=limit,
                                history_limit=history_limit, assistants=assistants,
                                lister=lst, fetcher=fch, results=results,
                                results_run=run_id))
        try:
            return _monitor_loop(mons, interval, once, max_cycles, fmt)
        finally:
            if results is not None:
                try:
                    results.finish_run(run_id)
                except Exception as exc:  # noqa: BLE001
                    _log(f"results store not written ({type(exc).__name__}: {exc})")


def _is_mono(stack: str) -> bool:
    return stack in _capture.MONO_STACKS or _capture.STACK_CHANNELS.get(stack) == "mono"


def _stack_plan(stack: str, *, allow_mono: bool, sessions: Optional[str],
                lister: Optional[Callable], fetcher: Optional[Callable],
                **flags: Optional[str]) -> Tuple[str, dict, Optional[Callable],
                                                 Optional[Callable]]:
    """(stack, credentials, lister, fetcher) for one stack, or a ValueError
    naming what is missing (a usage error before the first cycle)."""
    creds: dict = {}
    if stack in SESSION_STACKS:
        if lister is None or fetcher is None:
            if not sessions:
                raise ValueError(
                    f"monitor --stack {stack} reads finished sessions from a folder: "
                    "pass --sessions DIR, the out_dir your "
                    + ("HotatoReporter" if stack == "livekit" else "HotatoObserver")
                    + " writes (default hotato-output).")
            from . import monitor_sessions as _sessions

            src = _sessions.SessionSource(sessions)
            lister, fetcher = lister or src.lister, fetcher or src.fetcher
    elif sessions:
        raise ValueError(
            f"--sessions is for {' and '.join(SESSION_STACKS)}; {stack} calls are "
            "listed through its API.")
    if _is_mono(stack) and not allow_mono:
        raise ValueError(
            f"{stack} exports one combined channel: pass --allow-mono to score "
            "its calls best-effort (silence timing and incident rules; the "
            "per-call score is null).")
    if lister is None or fetcher is None:
        overrides = {k: v for k, v in flags.items() if v}
        try:
            creds = _capture.resolve_creds(stack, overrides or None)
        except ValueError as exc:
            raise ValueError(missing_creds_message(stack)) from exc
        need = _LIST_NEEDS.get(stack)
        if need and not creds.get(need):
            env = _capture.CONNECT_SPECS[stack]["env"][need]
            raise ValueError(
                f"monitor lists {stack} calls per {need.replace('_', ' ')}: pass "
                f"--{need.replace('_', '-')} or export {env}=..., or run "
                f"hotato connect {stack}.")
    return stack, creds, lister, fetcher


def _connected_plans(allow_mono: bool, sessions: Optional[str],
                     lister: Optional[Callable], fetcher: Optional[Callable]) -> list:
    """One plan per platform saved with ``hotato connect`` (or, with an
    injected lister, per platform it is asked about). A connection that cannot
    be polled as configured (a mono platform without --allow-mono, a missing
    agent or model id) is named on stderr and left out; none left is a usage
    error."""
    from . import connections as _connections

    if sessions:
        raise ValueError("--all polls the platforms saved with hotato connect; "
                         "monitor a LiveKit or Pipecat sessions folder with --stack")
    saved = [s for s in _connections.connected_stacks() if s in API_STACKS]
    if not saved:
        raise ValueError("--all found no saved connection: run hotato connect <platform> "
                         f"first (one of: {', '.join(API_STACKS)}), or pass --stack.")
    plans, left_out = [], []
    for st_name in saved:
        try:
            plans.append(_stack_plan(st_name, allow_mono=allow_mono, sessions=None,
                                     lister=lister, fetcher=fetcher))
        except ValueError as exc:
            left_out.append(st_name)
            _log(f"{st_name}: left out of --all: {exc}")
    if not plans:
        raise ValueError(f"--all can poll none of the saved connections "
                         f"({', '.join(left_out)}); see the lines above.")
    return plans


class StackStore:
    """One stack's view of a shared :class:`Store` (``monitor run --all``): the
    cursor, the fetch retry queue and the first-pull record are the stack's own
    (``state.json`` ``stacks.<stack>``); the events, rule state and alert log
    are shared, so ``monitor trends``, ``alerts`` and ``promote`` read one store."""

    _OWN = ("cursor", "pending", "history")

    def __init__(self, store: Store, stack: str):
        self._store, self.stack = store, stack

    def __getattr__(self, name: str):
        return getattr(self._store, name)

    def load_state(self) -> dict:
        st = self._store.load_state()
        own = (st.get("stacks") or {}).get(self.stack) or {}
        view = {k: v for k, v in st.items() if k not in self._OWN and k != "stacks"}
        view.update(cursor=own.get("cursor"), pending=own.get("pending") or {})
        if "history" in own:
            view["history"] = own["history"]
        return view

    def save_state(self, st: dict) -> None:
        full = self._store.load_state()
        full.pop("committing_event", None)  # shared, cleared by the next checkpoint
        stacks = dict(full.get("stacks") or {})
        stacks[self.stack] = {k: st[k] for k in self._OWN if k in st}
        full.update({k: v for k, v in st.items() if k not in self._OWN})
        full["stacks"] = stacks
        self._store.save_state(full)


def _monitor_loop(mons, interval, once, max_cycles, fmt) -> int:
    cycles = 0
    while True:
        cycles += 1
        for mon in mons:
            _one_cycle(mon, once, fmt)
        sys.stdout.flush()
        if once or (max_cycles is not None and cycles >= max_cycles):
            return 0
        try:
            time.sleep(interval)
        except KeyboardInterrupt:
            return 0


def _one_cycle(mon: "Monitor", once: bool, fmt: str) -> None:
    stack = mon.stack
    try:
        s = mon._run_cycle()  # run_monitor holds the lock across sleeps and stacks
    except ValueError:
        raise
    except Exception as exc:  # noqa: BLE001 - a flaky vendor API must not kill a daemon
        if once:
            raise
        _log(f"{stack}: cycle failed, will retry: {exc}")
        s = {"listed": 0, "scored": 0, "unscored": 0, "retry": 0,
             "alerts": 0, "events": [], "error": str(exc)}
    if fmt == "json":
        print(_errors.safe_json_dumps(
            dict(s, kind="monitor-cycle", stack=stack,
                 at=_now_iso(time.time())), indent=None))
        return
    hist = s.get("history")
    if hist and hist.get("skipped"):
        print(f"hotato monitor {stack}: history skipped (--since skip); "
              "new calls are scored from now")
    elif hist:
        print(f"hotato monitor {stack}: first pull, calls since {hist['since']}: "
              f"{hist['listed']} listed")
    print(f"hotato monitor {stack}: {s['listed']} listed, "
          f"{s['scored']} scored, {s['unscored']} unscored, "
          f"{s['retry']} waiting for a recording, "
          f"{s['alerts']} alert(s) fired -> {mon.store.events_dir}")


# The list endpoint of these stacks is scoped to one agent or model, so the
# id is required up front instead of failing on the first cycle.
_LIST_NEEDS = {"cartesia": "agent_id", "synthflow": "model_id"}

# The flag each credential field has on `monitor run` (and `<stack> health`).
_CRED_FLAGS = {"api_key": "--api-key", "account_sid": "--account-sid",
               "auth_token": "--auth-token"}


def missing_creds_message(stack: str, command: str = "monitor") -> str:
    """One actionable line for missing credentials: the flag, the
    environment variable and ``hotato connect`` for each required field."""
    spec = _capture.CONNECT_SPECS[stack]
    parts = []
    for f in spec["fields"]:
        flag = _CRED_FLAGS.get(f)
        env = spec["env"].get(f, "")
        parts.append((f"{flag} or " if flag else "") + f"export {env}=...")
    name = _capture.STACK_DISPLAY.get(stack, stack)
    noun = (f"a {name} API key" if list(spec["fields"]) == ["api_key"]
            else f"{name} credentials")
    return (f"{command} needs {noun}: {'; '.join(parts)}; or run "
            f"hotato connect {stack}.")



def _synthetic_event() -> dict:
    return {
        "schema": EVENT_SCHEMA, "call_id": "test-call-000", "stack": "test",
        "agent_id": "test-agent", "started_at": _now_iso(),
        "duration_s": 60.0, "score": 50.0,
        "incidents": [{"type": "dead-air", "severity": "critical", "at_s": 12.0,
                       "detail": "TEST ALERT: no real call; silence=6.00s from "
                                 "t=12.00s to t=18.00s"}],
        "alerts_fired": [], "report_path": None, "scored_at": _now_iso(),
    }


def run_test_alert(rules_path: str, *, dest: Optional[Destinations] = None,
                   fmt: str = "text") -> int:
    """Send one clearly labelled test alert per rule and channel, so the wiring
    is proven before a real call needs it. PagerDuty gets a trigger followed
    by an immediate resolve of the same test dedup key. Exit 0 when every send
    was delivered, 1 when any failed."""
    rules = load_rules(rules_path)
    dest = dest or Destinations()
    dest.require(rules)
    event = _synthetic_event()
    rows, ok_all = [], True
    for rule in rules:
        for ch in rule["channels"]:
            if ch == "slack":
                ok = dest.post(
                    dest.slack_url, slack_message(rule, event, None, "TEST: "))
            elif ch == "pagerduty":
                trule = dict(rule, id=f"test-{rule['id']}")
                ok = dest.post(
                    dest.pagerduty_url,
                    pagerduty_event("trigger", trule, event["agent_id"],
                                    dest.pagerduty_key, event))
                if ok:
                    ok = dest.post(
                        dest.pagerduty_url,
                        pagerduty_event("resolve", trule, event["agent_id"],
                                        dest.pagerduty_key))
            elif ch == "webhook":
                ok = _send_channel(dest, "webhook", rule, event, None)
            else:
                ok = _send_channel(dest, ch, rule, event, None, prefix="TEST: ")
            ok_all = ok_all and ok
            rows.append({"rule": rule["id"], "channel": ch, "delivered": ok})
    if fmt == "json":
        print(_errors.safe_json_dumps({"kind": "monitor-test-alert",
                                       "results": rows}, indent=2))
    else:
        for r in rows:
            print(f"  {r['rule']} -> {r['channel']}: "
                  f"{'delivered' if r['delivered'] else 'FAILED'}")
        print("hotato monitor test-alert: "
              + ("every test alert was delivered" if ok_all
                 else "at least one test alert failed (see the lines above)"))
    return 0 if ok_all else 1


# --- preview: what the rules would have fired on stored calls ---------------

class _PreviewMonitor(Monitor):
    """The rule engine of :class:`Monitor` replayed over stored events: the
    clock is each call's own time, nothing is sent and nothing is written."""

    def __init__(self, rules: List[dict]):  # noqa: D107 - no vendor, no store
        self.rules, self.stack, self.results = rules, "preview", None
        self.now = 0.0
        self.clock = lambda: self.now
        self.transitions: List[dict] = []

    def _deliver(self, rule: dict, event: dict) -> bool:
        return True

    def _resolve(self, rule: dict, agent: Optional[str]) -> None:
        return None

    def _log_transition(self, state: str, rule: dict, event: dict, now: float,
                        delivered: Optional[bool]) -> None:
        self.transitions.append({
            "state": state, "rule_id": rule["id"], "at": _now_iso(now),
            "call_id": event.get("call_id"), "agent_id": event.get("agent_id"),
            "stack": event.get("stack"), "detail": _describe_hit(rule, event)})


def _stored_envelope(store_root: str, event: dict, index: dict) -> Optional[dict]:
    """The autopsy envelope a stored event was scored from, when the store
    still has it (beside ``report_path``, else by the state's call index)."""
    paths = []
    if event.get("report_path"):
        paths.append(os.path.splitext(str(event["report_path"]))[0] + ".json")
    apx = index.get(event.get("call_id"))
    if isinstance(apx, str):
        paths.append(os.path.join(store_root, "autopsy", f"autopsy-{_safe(apx)}.json"))
    for path in paths:
        try:
            with _errors.open_regular(path, "r", encoding="utf-8") as fh:
                env = json.load(fh)
        except (OSError, ValueError):
            continue
        if isinstance(env, dict) and isinstance(env.get("incidents"), list):
            return env
    return None


def _stored_metrics(store_root: str, event: dict, index: dict) -> Dict[str, Optional[float]]:
    """The rule metrics of a stored call: from its autopsy envelope when the
    store kept it (every metric), else from the event alone (score, counts and
    length; the timing metrics read as no data)."""
    env = _stored_envelope(store_root, event, index)
    if env is not None:
        try:
            _inc, extra = _event_incidents(env)
            extra["scored"] = True
            event["_analyzed"] = True
            event["_unjudged"] = (event.get("score") is None and env.get("mode") != "mono"
                                  and not _is_judged(env))
            return _metrics(event, extra)
        except (KeyError, TypeError, ValueError):
            pass
    scored = event.get("score") is not None or bool(event.get("incidents"))
    event["_analyzed"] = scored
    return _metrics(event, {"scored": scored})


def preview_rules(rules: List[dict], store: str) -> dict:
    """Replay every stored call of a monitor store, oldest first, through
    ``rules`` with fresh rule state, and report each FIRING and RESOLVED
    transition the monitor would have made. Cooldowns and auto-resolve run on
    the calls' own times. Sends nothing, writes nothing."""
    from . import monitor_trends as _trends

    data = _trends.read_events(store)
    root = os.path.abspath(store)
    try:
        index = _trends._read_state(_trends._store_paths(store)).get("index") or {}
    except ValueError:
        index = {}
    pm = _PreviewMonitor(rules)
    st: dict = {"rules": {}}
    replayed = 0
    for doc in data["events"]:
        event = {k: v for k, v in doc.items() if not k.startswith("_")}
        if not isinstance(event.get("incidents"), list):
            continue
        event.setdefault("score", None)
        event.setdefault("duration_s", None)
        metrics = _stored_metrics(root, event, index)
        pm.now = doc.get("_at") or pm.now
        pm._evaluate(event, metrics, st)
        pm._sweep(st, pm.now)
        replayed += 1
    per_rule = []
    for rule in rules:
        rows = [t for t in pm.transitions if t["rule_id"] == rule["id"]]
        fires = [t for t in rows if t["state"] == "FIRING"]
        per_rule.append({
            "rule": rule["id"], "describe": _describe_hit(rule, {}),
            "channels": rule["channels"], "would_fire": len(fires),
            "would_resolve": len(rows) - len(fires),
            "calls": [t["call_id"] for t in fires]})
    return {"kind": "monitor-alert-preview", "store": root, "calls": replayed,
            "unreadable": len(data["unreadable"]), "rules": per_rule,
            "transitions": pm.transitions}


def render_preview_text(model: dict) -> str:
    lines = [f"hotato monitor test-alert --preview: {model['calls']} stored call(s) "
             f"replayed from {model['store']}; nothing sent"]
    if model["unreadable"]:
        lines.append(f"  {model['unreadable']} event file(s) could not be read")
    for r in model["rules"]:
        lines.append(f"  {r['rule']}: {r['describe']}")
        if r["would_fire"]:
            shown = ", ".join(r["calls"][:5]) + (" ..." if len(r["calls"]) > 5 else "")
            lines.append(f"    would have fired {r['would_fire']} time(s) "
                         f"(calls {shown}), resolved {r['would_resolve']} time(s)")
        else:
            lines.append("    would not have fired")
    return "\n".join(lines)


def run_alert_preview(rules_path: Optional[str], *, store: str = "hotato-monitor",
                      fmt: str = "text", dest: Optional[Destinations] = None) -> int:
    """``hotato monitor test-alert --preview``: what the rules file (or, without
    one, the default rules) would have fired on the calls already in the
    store. Exit 0; a usage error (no store, a bad rules file) is a ValueError."""
    rules = load_rules(rules_path) if rules_path else default_rules(dest or Destinations())
    model = preview_rules(rules, store)
    print(_errors.safe_json_dumps(model, indent=2) if fmt == "json"
          else render_preview_text(model))
    return 0


def run_monitor_pin(call_id: str, *, store: str = "hotato-monitor",
                    incident: Optional[int] = None, out_dir: str = "contracts",
                    expect: Optional[str] = None,
                    contract_id: Optional[str] = None,
                    reviewer: Optional[str] = None, force: bool = False) -> dict:
    """Turn one monitored call into a failure contract through the existing pin
    path. ``incident`` is the 1-based rank; omitted pins the call's top
    critical incident."""
    from . import pincmd as _pincmd

    st = Store(store).load_state()
    apx = st["index"].get(call_id)
    if not apx:
        raise ValueError(
            f"call {call_id!r} has no scored recording in {store!r}; run "
            "hotato monitor run first, or check the id against the event "
            "files in <store>/events.")
    ref = apx if incident is None else f"{apx}#{int(incident)}"
    return _pincmd.run_pin(
        ref, from_dir=os.path.join(os.path.abspath(store), "autopsy"),
        out_dir=out_dir, expect=expect, contract_id=contract_id,
        reviewer=reviewer, force=force)


# --- promote: failing calls -> one pinned contract per cluster ---------------

PROMOTE_INDEX = "monitor-promoted.json"
PROMOTE_SCHEMA = "hotato.monitorpromote.v1"


# The incident kinds that carry a yield/hold decision a contract can pin
# (hotato pin refuses the silence-timing kinds and the echo caveat).
PINNABLE_TYPES = _rule.PINNABLE_KINDS


def _cluster_key(agent_id: Optional[str], incident_type: str) -> str:
    return f"{agent_id or 'all-agents'}/{incident_type}"


def promote_candidates(store: str, *, call_ids: Optional[List[str]] = None,
                       since: Optional[str] = None) -> dict:
    """Group the store's failing calls (a dual-channel call with at least one
    critical incident) by agent and by the type of the call's top critical
    pinnable incident (barge-in or talk-over: the kinds with a yield/hold
    decision), which is the incident promote pins. Each cluster lists its
    calls worst first: most critical incidents, then most incidents, then
    the longest call, then the newest. Calls that cannot become a contract
    are listed in ``skipped`` with the reason (a mono recording, only
    silence-timing critical incidents, no stored recording)."""
    from . import monitor_trends as _trends

    cutoff = _capture.since_epoch(since) if since else None
    wanted = set(call_ids or [])
    read = _trends.read_events(store)
    index = Store(store).load_state()["index"]
    clusters: Dict[str, dict] = {}
    skipped: List[dict] = []
    seen = set()
    for ev in read["events"]:
        cid = ev["call_id"]
        if wanted and cid not in wanted:
            continue
        seen.add(cid)
        if cutoff is not None and (ev["_at"] is None or ev["_at"] < cutoff):
            continue
        incidents = ev.get("incidents") or []
        crit = [i for i in incidents if i.get("severity") == "critical"]
        if not crit:
            if wanted:
                skipped.append({"call_id": cid, "reason": "no critical incident"})
            continue
        if ev.get("score") is None:
            skipped.append({"call_id": cid, "reason": (
                "mono recording: a contract needs the two-channel recording")})
            continue
        if not index.get(cid):
            skipped.append({"call_id": cid, "reason": "no scored recording in the store"})
            continue
        top = next(((n, i) for n, i in enumerate(incidents, 1)
                    if i.get("severity") == "critical"
                    and _rule.eligible_actions(_rule.normalize(i))), None)
        if top is None:
            kinds = sorted({str(i.get("type")) for i in crit})
            skipped.append({"call_id": cid, "reason": (
                f"critical incident(s) {', '.join(kinds)} carry no yield/hold "
                "decision to pin; the pinnable kinds are barge-in and "
                "talk-over")})
            continue
        rank, inc = top
        key = _cluster_key(ev.get("agent_id"), str(inc.get("type")))
        c = clusters.setdefault(key, {
            "cluster": key, "agent_id": ev.get("agent_id"),
            "incident_type": str(inc.get("type")), "calls": []})
        c["calls"].append({
            "call_id": cid, "incident": rank, "stack": ev.get("stack"),
            "started_at": ev.get("started_at"),
            "critical": len(crit), "incidents": len(incidents),
            "duration_s": ev.get("duration_s"), "_at": ev["_at"] or 0.0})
    for cid in sorted(wanted - seen):
        skipped.append({"call_id": cid, "reason": "not in the store"})
    out = []
    for key in sorted(clusters):
        c = clusters[key]
        c["calls"].sort(key=lambda r: (-r["critical"], -r["incidents"],
                                       -(r["duration_s"] or 0.0), -r["_at"],
                                       r["call_id"]))
        for r in c["calls"]:
            r.pop("_at", None)
        c["call_ids"] = [r["call_id"] for r in c["calls"]]
        c["ranks"] = {r["call_id"]: r["incident"] for r in c["calls"]}
        out.append(c)
    return {"clusters": out, "skipped": skipped,
            "unreadable_events": read["unreadable"]}


def _load_promote_index(path: str) -> dict:
    try:
        with _errors.open_regular(path, "r", encoding="utf-8") as fh:
            doc = json.load(fh)
    except FileNotFoundError:
        return {"schema": PROMOTE_SCHEMA, "clusters": {}}
    except (OSError, ValueError) as exc:
        raise ValueError(f"{path!r} is not readable JSON ({exc}); fix or move it "
                         "(moving it lets promote pin every cluster again)") from exc
    if (not isinstance(doc, dict) or doc.get("schema") != PROMOTE_SCHEMA
            or not isinstance(doc.get("clusters"), dict)):
        raise ValueError(f"{path!r} is not a {PROMOTE_SCHEMA} index")
    return doc


def run_monitor_promote(*, store: str = "hotato-monitor",
                        out_dir: str = "contracts",
                        call_ids: Optional[List[str]] = None,
                        since: Optional[str] = None, dry_run: bool = False,
                        reviewer: Optional[str] = None,
                        clock: Callable[[], float] = time.time) -> dict:
    """Promote live failing calls into pinned failure contracts: one contract
    per cluster (agent x top critical incident type), minted from the
    cluster's worst call through :func:`run_monitor_pin`, which keeps every
    pin refusal. When the worst call is refused (for example its recording
    fails the input-health gate) the next-worst is tried. The index
    ``OUT/monitor-promoted.json`` records cluster -> contract -> call ids, so
    a rerun skips a cluster already pinned and adds nothing; ``--dry-run``
    lists what would be pinned and writes nothing. ``hotato prove
    --contracts OUT`` runs the result."""
    if not os.path.isdir(os.path.join(os.path.abspath(store), "events")):
        raise ValueError(
            f"{store!r} is not a monitor store (no events/ folder); point "
            "--store at the directory hotato monitor run writes.")
    cand = promote_candidates(store, call_ids=call_ids, since=since)
    index_path = os.path.join(out_dir, PROMOTE_INDEX)
    index = _load_promote_index(index_path)
    rows: List[dict] = []
    changed = False
    for c in cand["clusters"]:
        row = {"cluster": c["cluster"], "agent_id": c["agent_id"],
               "incident_type": c["incident_type"], "calls": len(c["calls"]),
               "call_ids": c["call_ids"], "worst_call": c["call_ids"][0],
               "action": None, "contract_id": None, "bundle": None,
               "refusals": []}
        prior = index["clusters"].get(c["cluster"])
        if prior:
            row.update(action="already-pinned", contract_id=prior.get("contract_id"),
                       bundle=prior.get("bundle"), worst_call=prior.get("call_id"))
            rows.append(row)
            continue
        if dry_run:
            row["action"] = "would-pin"
            rows.append(row)
            continue
        for cid in c["call_ids"]:
            try:
                res = run_monitor_pin(cid, store=store, out_dir=out_dir,
                                      incident=c["ranks"][cid],
                                      reviewer=reviewer)
            except ValueError as exc:
                row["refusals"].append({"call_id": cid, "reason": str(exc)})
                continue
            row.update(action="pinned", worst_call=cid, contract_id=res["id"],
                       bundle=res.get("dir"), ref=res["pin"]["ref"])
            index["clusters"][c["cluster"]] = {
                "cluster": c["cluster"], "agent_id": c["agent_id"],
                "incident_type": c["incident_type"], "call_id": cid,
                "ref": res["pin"]["ref"], "contract_id": res["id"],
                "bundle": res.get("dir"), "call_ids": c["call_ids"],
                "promoted_at": _now_iso(clock())}
            changed = True
            break
        else:
            row["action"] = "refused"
        rows.append(row)
    if changed:
        _atomic_write(index_path, json.dumps(index, indent=2, sort_keys=True) + "\n")
    counts = {a: sum(1 for r in rows if r["action"] == a)
              for a in ("pinned", "would-pin", "already-pinned", "refused")}

    return {"kind": "monitor-promote", "schema": PROMOTE_SCHEMA,
            "store": os.path.abspath(store), "out_dir": out_dir,
            "index": index_path if (changed or os.path.isfile(index_path)) else None,
            "dry_run": dry_run, "clusters": rows, "skipped_calls": cand["skipped"],
            "unreadable_events": cand["unreadable_events"], "counts": counts,
            "prove": f"hotato prove --contracts {quote_path(out_dir)}"}


def render_promote_text(result: dict) -> str:
    c = result["counts"]
    head = ("hotato monitor promote (dry run): " if result["dry_run"]
            else "hotato monitor promote: ")
    lines = [head + f"{len(result['clusters'])} cluster(s) of failing calls; "
             f"{c['pinned']} pinned, {c['would-pin']} would pin, "
             f"{c['already-pinned']} already pinned, {c['refused']} refused"]
    for r in result["clusters"]:
        who = r["agent_id"] or "all agents"
        what = {"pinned": f"pinned {r['worst_call']} -> {r['contract_id']}",
                "would-pin": f"would pin {r['worst_call']}",
                "already-pinned": f"already pinned as {r['contract_id']}",
                "refused": "refused"}[r["action"]]
        lines.append(f"  {r['incident_type']} on {who}: {r['calls']} call(s); {what}")
        for ref in r["refusals"]:
            lines.append(f"    {ref['call_id']}: {ref['reason']}")
    for s in result["skipped_calls"]:
        lines.append(f"  skipped {s['call_id']}: {s['reason']}")
    if not result["clusters"]:
        lines.append("  no failing dual-channel calls to promote")
    if c["pinned"] or c["already-pinned"]:
        lines += ["", "gate CI on them:", f"  {result['prove']}"]
    return "\n".join(lines)
