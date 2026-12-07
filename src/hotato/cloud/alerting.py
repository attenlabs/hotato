"""Alerting: the project's alert rules, their state, alert delivery, the
alert history and the daily email count.

The monitor (monitoring.py) pulls, scores and stores calls; each scored call
goes to :func:`evaluate`, the one path from scoring to rules. The rule engine
itself is :class:`hotato.monitor.Monitor`'s (rule windows, cooldowns, open
incidents and the resolve sweep), unchanged; this module gives it the cloud's
delivery (a console link per alert, the organisation's daily email cap) and
the AlertEvent rows that are the project's alert log.

A run's rule state lives on the project's ProjectMonitor row and is read at the
run's start and written at its end, so monitor runs of one project take turns
(monitoring.project_run_lock).
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import socket
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.orm import Session as DbSession

from .. import monitor as _mon
from . import db as m
from .simcases import _host_is_private

log = logging.getLogger(__name__)


# ------------------------------------------------------------ the one seam

def evaluate(db: DbSession, project: m.Project, call: dict, *, metrics: dict, state: dict,
             monitor: "AlertingMonitor") -> List[str]:
    """Judge the project's rules on one scored call and deliver what fires.

    ``call`` is the scored call's monitor event (hotato.monitorevent.v1 shape),
    ``metrics`` the figures the rules read from it, ``state`` the run's rule
    state (windows, cooldowns, open incidents; written back by the run), and
    ``monitor`` the run that scored it (its rules, destinations and alert log).
    Returns the ids of the rules that fired and were delivered. Every path that
    turns a scored call into alerts comes through here."""
    return _mon.Monitor._evaluate(monitor, call, metrics, state)


class AlertingMonitor(_mon.Monitor):
    """The rule side of the cloud monitor: routes each scored call to
    :func:`evaluate`, and delivers with a console link per alert and a cap on
    the organisation's email alerts. ``link_for(call_id)`` is the console link;
    ``email_room`` the email alerts this run may still send (None = no cap)."""

    def __init__(self, *args, link_for: Callable[[str], str],
                 email_room: Optional[int] = None, **kwargs):
        super().__init__(*args, **kwargs)
        self.link_for = link_for
        self.unconfigured: set = set()
        self.email_room, self.email_sent, self.email_capped = email_room, 0, False

    def _evaluate(self, event: dict, metrics: dict, st: dict) -> List[str]:
        store = self.store
        return evaluate(getattr(store, "db", None), getattr(store, "project", None), event,
                        metrics=metrics, state=st, monitor=self)

    def _deliver(self, rule: dict, event: dict) -> bool:
        ref = self.link_for(event["call_id"])
        ok = False
        for ch in rule["channels"]:
            if not self.dest.configured(ch):
                self.unconfigured.add(ch)
                continue
            if ch == "email" and self.email_room is not None:
                if self.email_sent >= self.email_room:
                    self.email_capped = True  # over the org's daily cap: skip, others still go
                    continue
                self.email_sent += 1  # an attempt reaches the relay, delivered or not
            if _mon._send_channel(self.dest, ch, rule, event, ref):
                ok = True
        return ok


# ------------------------------------------------------------ alert history

def alert_row(project_id: str, now: dt.datetime, row: dict) -> m.AlertEvent:
    """One alert transition (FIRING, with whether a destination took it, or
    RESOLVED) as an AlertEvent row; its call link is set by
    :func:`link_alert_rows` once the call's row exists."""
    cid = str(row.get("call_id") or "")
    return m.AlertEvent(
        project_id=project_id, at=now, state=str(row.get("state") or "")[:10],
        rule_id=str(row.get("rule_id") or "")[:200],
        agent_id=(str(row["agent_id"])[:200] if row.get("agent_id") else None),
        call_id=cid[:200], call_pk=None,
        delivered=row.get("delivered"), detail=str(row.get("detail") or "")[:500])


def link_alert_rows(db: DbSession, project_id: str, rows: List[m.AlertEvent]) -> None:
    """Add alert rows, each linked to its call's row only when that row exists:
    a resolve on a call the retention purge removed is logged without a link
    (never a made-up id the foreign key refuses)."""
    for row in rows:
        if row.call_id:
            row.call_pk = db.scalar(select(m.Call.id).where(
                m.Call.project_id == project_id, m.Call.call_id == row.call_id))
        db.add(row)


# ------------------------------------------------------- rules, destinations,
# ------------------------------------------------------- email count, log

# Cloud rules use the ingest severities; the monitor compares warning and critical.
SEVERITY_FLOOR = {"info": "warning", "low": "warning", "medium": "warning",
                  "warning": "warning", "high": "critical", "critical": "critical"}


ENV_EMAIL_DAILY_CAP = "HOTATO_CLOUD_EMAIL_ALERTS_PER_DAY"
DEFAULT_EMAIL_DAILY_CAP = 200


def email_daily_cap() -> int:
    """Email alerts one organisation may send through the SMTP relay per UTC day
    (HOTATO_CLOUD_EMAIL_ALERTS_PER_DAY; unset or not a number = 200, 0 = none)."""
    raw = (os.environ.get(ENV_EMAIL_DAILY_CAP) or "").strip()
    try:
        return max(0, int(raw)) if raw else DEFAULT_EMAIL_DAILY_CAP
    except ValueError:
        return DEFAULT_EMAIL_DAILY_CAP


def email_sent_today(db: DbSession, org_id: str, day: str) -> Tuple[int, bool]:
    """(email alerts sent, cap already logged) for ``org_id`` on UTC ``day``,
    summed over its projects' monitor rows (each keeps its own day count)."""
    sent, capped = 0, False
    for st in db.scalars(select(m.ProjectMonitor.state)
                         .join(m.Project, m.Project.id == m.ProjectMonitor.project_id)
                         .where(m.Project.org_id == org_id)):
        e = st.get("email") if isinstance(st, dict) else None
        if isinstance(e, dict) and e.get("day") == day:
            sent += int(e.get("sent") or 0)
            capped = capped or bool(e.get("capped"))
    return sent, capped


def core_rules(raw: Any) -> Tuple[List[dict], List[str]]:
    """The project's saved rules (schemas.validate_rules shape) as the monitor's
    normalised rules. A rule the monitor cannot evaluate (an unknown metric or
    severity, no channel) is left out and its id returned in ``skipped``."""
    rules: List[dict] = []
    skipped: List[str] = []
    seen: set = set()
    for i, r in enumerate(raw if isinstance(raw, list) else [], 1):
        try:
            when = dict(r.get("when") or {})
            if "incident_type" in when:
                when["incident_type"] = str(when.get("incident_type") or "").replace("_", "-")
                sev = str(when.get("severity_at_least") or "warning").lower()
                when["severity_at_least"] = SEVERITY_FLOOR.get(sev, sev)
            rules.append(_mon._validate_rule(dict(r, when=when), i, seen))
        except (ValueError, TypeError, AttributeError):
            skipped.append(str(r.get("id")) if isinstance(r, dict) else f"#{i}")
    return rules, skipped


def load_destinations(vault, row: Optional[m.ProjectMonitor]) -> Dict[str, Any]:
    if row is None or not row.destinations_enc:
        return {}
    return json.loads(vault.decrypt(row.destinations_enc))


def save_destinations(vault, row: m.ProjectMonitor, dest: Dict[str, Any]) -> None:
    row.destinations_enc = vault.encrypt(json.dumps(dest, sort_keys=True)) if dest else None


def public_url_ok(url: str, resolver: Callable = socket.getaddrinfo) -> bool:
    """False when the URL's host is loopback or private, by name or by any
    address it resolves to (checked right before a run delivers to it)."""
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        return False
    if not host or host == "localhost" or host.endswith(".localhost") or _host_is_private(host):
        return False
    try:
        infos = resolver(host, port)
    except OSError:
        return False
    return not any(_host_is_private(str(i[4][0])) for i in infos)


URL_KEYS = ("slack_url", "teams_url", "webhook_url")


def build_destinations(settings, saved: Dict[str, Any], *,
                       resolver: Callable = socket.getaddrinfo) -> Tuple[_mon.Destinations, List[str]]:
    """The monitor's Destinations from what the project saved; never the server
    environment, except the SMTP relay. Without private targets a webhook URL
    that reaches a loopback or private host is dropped and its key returned."""
    refused, urls = [], {}
    for key in URL_KEYS:
        url = saved.get(key)
        if url and not settings.private_targets and not public_url_ok(url, resolver):
            refused.append(key)
            continue
        urls[key] = url
    dest = _mon.Destinations(
        slack_url=urls.get("slack_url"), teams_url=urls.get("teams_url"),
        webhook_url=urls.get("webhook_url"), pagerduty_key=saved.get("pagerduty_key"),
        email_to=saved.get("email_to"), smtp=_mon.SmtpSettings.from_env(), use_env=False,
        webhook_secrets=webhook_secrets(saved))
    return dest, refused


SECRET_OVERLAP_HOURS = 24


def webhook_secrets(saved: Dict[str, Any], now: Optional[dt.datetime] = None) -> List[str]:
    """The JSON webhook's signing secrets: the current one, plus the previous
    one for SECRET_OVERLAP_HOURS after a rotation."""
    out = [saved["webhook_secret"]] if saved.get("webhook_secret") else []
    until = saved.get("webhook_secret_prev_until")
    if saved.get("webhook_secret_prev") and until:
        now = now or m.utcnow()
        if dt.datetime.fromisoformat(until) > now:
            out.append(saved["webhook_secret_prev"])
    return out


def rotate_webhook_secret(saved: Dict[str, Any], now: Optional[dt.datetime] = None) -> str:
    """A new signing secret; the old one keeps signing alongside for a day."""
    from .security import new_secret_token
    now = now or m.utcnow()
    new = new_secret_token("whsec_")
    if saved.get("webhook_secret"):
        saved["webhook_secret_prev"] = saved["webhook_secret"]
        saved["webhook_secret_prev_until"] = (
            now + dt.timedelta(hours=SECRET_OVERLAP_HOURS)).isoformat()
    saved["webhook_secret"] = new
    return new


SECRET_KEYS = ("webhook_secret", "webhook_secret_prev", "webhook_secret_prev_until")


def smtp_ready() -> bool:
    try:
        return _mon.SmtpSettings.from_env().configured
    except ValueError:
        return False


def count_email(row: m.ProjectMonitor, org_id: str, day: str, mon: "AlertingMonitor",
                 cap: int, logged: bool) -> Optional[str]:
    """Add this run's email alerts to the row's count for ``day``; when the cap was
    hit, mark it and log once per organisation and day. Returns a run note."""
    if not (mon.email_sent or mon.email_capped):
        return None
    st = row.state if isinstance(row.state, dict) else {}
    e = st.get("email")
    e = dict(e) if isinstance(e, dict) and e.get("day") == day else {"day": day, "sent": 0}
    e["sent"] = int(e.get("sent") or 0) + mon.email_sent
    if mon.email_capped:
        e["capped"] = True
    row.state = json.loads(json.dumps(dict(st, email=e)))  # a fresh object: seen as changed
    if not mon.email_capped:
        return None
    if not logged:
        log.warning("email alerts for organisation %s reached the daily cap of %d; email "
                    "delivery is skipped until 00:00 UTC, other channels continue", org_id, cap)
    return (f"email alerts reached this organisation's daily cap of {cap}; email resumes "
            "at 00:00 UTC, other channels are unaffected")


def alert_log(db: DbSession, project_id: str, *, limit: int = 50,
              since: Optional[dt.datetime] = None) -> List[m.AlertEvent]:
    """The project's alert transitions, newest first: each FIRING (``delivered``
    says whether any destination took it) and RESOLVED, with the call it was
    evaluated on (``call_pk`` links to the call page)."""
    q = select(m.AlertEvent).where(m.AlertEvent.project_id == project_id)
    if since is not None:
        q = q.where(m.AlertEvent.at >= since)
    return list(db.scalars(q.order_by(m.AlertEvent.at.desc(), m.AlertEvent.id.desc())
                           .limit(limit)))


def alerts_fired(db: DbSession, project_id: str, since: Optional[dt.datetime] = None) -> int:
    """Alerts delivered for the project (FIRING rows a destination took), from
    every path that evaluates rules: scheduled runs, Pull calls now, webhooks."""
    from sqlalchemy import func
    q = select(func.count()).select_from(m.AlertEvent).where(
        m.AlertEvent.project_id == project_id, m.AlertEvent.state == "FIRING",
        m.AlertEvent.delivered.is_(True))
    if since is not None:
        q = q.where(m.AlertEvent.at >= since)
    return db.scalar(q) or 0
