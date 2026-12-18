"""Scheduled production monitor, one per project.

A project picks a schedule (off, every hour, every 6 hours, every day) and one of
its saved connections, or all of them (every platform with a saved key: Vapi,
Retell, Twilio, Telnyx, ElevenLabs, Bland, Ultravox, Vocode, Daily, Plivo,
Genesys Cloud, Amazon Connect, Kore.ai). Each due run pulls the calls
created since the project's cursor (one cursor per connection when it polls
all of them), scores each recording with the autopsy
engine, stores it as a Call (the same row an ingested monitor event makes),
counts it as a scored call under the plan and evaluates the project's alert
rules, which post to the destinations the project saved: Slack, Microsoft Teams,
a JSON webhook, PagerDuty or email.

The machinery is :class:`hotato.monitor.Monitor`, unchanged: listing, fetching,
the fetch retry queue, scoring, rule windows, cooldowns and channel delivery.
This module gives it a database-backed store and the per-project settings.

One tick function, :func:`run_due_monitors`, runs every project whose next run
is due; a cron or a Cloud Run job calls it (``python -m hotato.cloud
monitor-tick``). A run is claimed atomically (its next run time moves forward
first), so two overlapping ticks never run one project twice, and the cursor
plus the Call rows make a repeated run pull nothing it already stored.

A Free organisation at its scored-call allowance is skipped: the run records
"limit", and one notice per month goes to the project's destinations, never an
alert per call or per run. Each stored call keeps its evidence (evidence.py):
the two-channel recording under the artifact root, the speech timeline and the
vendor transcript, under the workspace's retention settings; the autopsy files
live in a scratch directory removed after each run. Every alert transition is
an AlertEvent row (the project's alert log and its fired count).

Email alerts go through the operator's SMTP relay, so each organisation has a
daily cap on them (HOTATO_CLOUD_EMAIL_ALERTS_PER_DAY, default 200, 0 = none):
past it, email is skipped for that organisation until the UTC day ends, logged
once; Slack, Teams, webhook and PagerDuty are unaffected.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import socket
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple
from urllib.parse import urlsplit

from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session as DbSession

from .. import capture as _capture
from .. import errors as _errors
from .. import monitor as _mon
from . import connections, evidence, schemas, timing
from . import db as m
from .security import new_id
from .simcases import _host_is_private

# Every platform the console saves a key for whose calls hotato.capture can list
# and fetch. A project's monitor pulls one of them, or ALL its saved ones.
PROVIDERS = tuple(p for p in connections.PROVIDERS if p in _capture.LIST_STACKS)
ALL = "all"
MAX_CALLS_PER_RUN = 100
# Cloud rules use the ingest severities; the monitor compares warning and critical.
SEVERITY_FLOOR = {"info": "warning", "low": "warning", "medium": "warning",
                  "warning": "warning", "high": "critical", "critical": "critical"}
STATUSES = ("ok", "error", "limit", "skipped")
ENV_EMAIL_DAILY_CAP = "HOTATO_CLOUD_EMAIL_ALERTS_PER_DAY"
DEFAULT_EMAIL_DAILY_CAP = 200

log = logging.getLogger(__name__)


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


@dataclass
class MonitorState:
    """What a run needs: the app state has the same three attributes, so
    ``run_due_monitors(state=app.state)`` works inside the web process too."""
    settings: Any
    sessions: Callable[[], DbSession]
    vault: Any


def monitor_state(settings=None) -> MonitorState:
    """Settings from the environment, the database (schema ensured) and the vault:
    everything a tick needs without the web stack."""
    from .config import Settings
    from .security import Vault

    settings = settings or Settings.from_env()
    from .observability import configure_logging
    configure_logging(settings)
    engine = m.engine_for(settings)
    m.ensure_schema(engine)
    return MonitorState(settings, m.make_session_factory(engine), Vault(settings.secret))


def _naive_utc(t: Optional[dt.datetime]) -> Optional[dt.datetime]:
    if t is not None and t.tzinfo is not None:
        t = t.astimezone(dt.timezone.utc).replace(tzinfo=None)
    return t


def _epoch(t: dt.datetime) -> float:
    return t.replace(tzinfo=dt.timezone.utc).timestamp()


# ------------------------------------------------------------------ calls

def upsert_call(db: DbSession, project: m.Project, ev: dict, *, pk: Optional[str] = None,
                count_usage: bool = True, seen_at: Optional[dt.datetime] = None) -> bool:
    """Create or update the Call row of one validated monitor event
    (schemas.validate_event). A call seen for the first time gets one CallUsage
    row when ``count_usage``; a re-sent call updates its row and never counts
    twice. Returns True when the row was created."""
    row = db.scalar(select(m.Call).where(m.Call.project_id == project.id,
                                         m.Call.call_id == ev["call_id"]))
    created = row is None
    if created:
        row = m.Call(project_id=project.id, call_id=ev["call_id"])
        if pk:
            row.id = pk
        db.add(row)
        # no autoflush: the new row is not complete until its fields are set below
        with db.no_autoflush:
            counted = count_usage and db.scalar(select(m.CallUsage.id).where(
                m.CallUsage.project_id == project.id,
                m.CallUsage.call_id == ev["call_id"])) is None
        if counted:
            db.add(m.CallUsage(org_id=project.org_id, project_id=project.id,
                               call_id=ev["call_id"], first_seen_at=seen_at or m.utcnow()))
    row.stack, row.agent_id = ev["stack"], ev["agent_id"]
    row.started_at, row.scored_at = ev["started_at"], ev["scored_at"]
    row.ts = ev["started_at"] or ev["scored_at"]
    row.duration_s, row.score = ev["duration_s"], ev["score"]
    row.incidents, row.alerts_fired = ev["incidents"], ev["alerts_fired"]
    row.report_path = ev["report_path"]
    row.n_incidents = len(ev["incidents"])
    types = sorted({i["type"] for i in ev["incidents"]})
    row.incident_types = "," + ",".join(types) + "," if types else ","
    if ev.get("timing") is not None:
        # The producer measured the recording: keep its replies, rebuild the
        # faults from the call's own incidents (the ones the alert rules read).
        timing.store(row, timing.from_event(ev["timing"], ev["incidents"], ev["duration_s"]))
    db.flush()
    return created


def timing_for_scored(result: Optional[dict], wav: Optional[str]) -> Optional[dict]:
    """The timing block of a recording the app just scored (``result`` is
    ``hotato.autopsy.run_autopsy``'s on ``wav``), shaped as a monitor event's
    ``timing`` key; None when there is no recording or it cannot be measured
    (the call is stored without reply times, recomputed from its incidents).
    The hook every scoring path calls: the monitor below, a recording kept by
    an upload, a re-score."""
    if result is None or not wav or not os.path.isfile(wav):
        return None
    try:
        return timing.measure(wav, result)
    except Exception as exc:  # noqa: BLE001 - a call is stored even when timing fails
        log.warning("timing not measured for %s: %s: %s", os.path.basename(wav),
                    type(exc).__name__, exc)
        return None


def attach_timing(event: dict, result: Optional[dict], wav: Optional[str]) -> dict:
    """Put :func:`timing_for_scored` on a monitor event (before
    ``schemas.validate_event``) when it measures; returns the event."""
    block = timing_for_scored(result, wav)
    if block is not None:
        event["timing"] = json.loads(json.dumps(block))
    return event


TIMING_BACKFILL_LIMIT = 50   # recordings one periodic pass measures


def backfill_timing(state, limit: int = TIMING_BACKFILL_LIMIT) -> Dict[str, int]:
    """Measure the reply times of stored calls that keep a recording but carry
    no timing block (timing.backfill), at most ``limit`` a pass: the calls
    1.26.0 stored lost their block when their speech timeline was kept. The
    worker's monitor phase and ``monitor-tick`` run it; once every recording
    is measured (or marked as not measurable) a pass reads no rows."""
    from . import simrun

    settings = state.settings
    with state.sessions() as db:
        out = timing.backfill(db, simrun.artifact_root(settings), limit=limit,
                              resolve=lambda rel: simrun.audio_file(settings, rel),
                              unmeasured_only=True)
        db.commit()
    return out


# ------------------------------------------------------------------ rules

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


# ------------------------------------------------------------- destinations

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
        webhook_secrets=webhook_secrets(saved), public_only=not settings.private_targets)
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


# ------------------------------------------------------------------ store

class DbStore:
    """The store :class:`hotato.monitor.Monitor` writes to, over the database:
    a stored call is a Call row, the state is the ProjectMonitor row, an alert
    transition is an AlertEvent row. Audio and autopsy files are scored in
    ``work_dir``, a scratch directory the caller removes; with ``settings`` a
    stored call keeps its recording, timeline and transcript (evidence.keep).
    ``count_usage=False`` stores calls without plan usage. The demo also sets
    ``commit_each_call=False`` to publish the whole refresh in one transaction."""

    def __init__(self, db: DbSession, project: m.Project, row: m.ProjectMonitor,
                 work_dir: str, default_cursor: float, now: dt.datetime, *,
                 count_usage: bool = True, settings: Any = None, slot: Optional[str] = None,
                 progress: Optional[Callable[[int], None]] = None,
                 commit_each_call: bool = True):
        self.db, self.project, self.row, self.now = db, project, row, now
        if not commit_each_call and settings is not None:
            raise ValueError("keeping live evidence requires per-call commits")
        self.commit_each_call = commit_each_call
        self.progress = progress   # told how many calls this run has stored so far
        # a monitor polling every connection keeps one cursor and retry queue per
        # connection (state "cursors" / "pending_by"); the rule state is shared
        self.slot = slot
        self.count_usage, self.settings = count_usage, settings
        self.kept = {"recording": 0, "timeline": 0, "transcript": 0}
        self.alerts: List[dict] = []   # transitions of the call being stored
        self.root = self.events_dir = work_dir
        self.audio_dir = os.path.join(work_dir, "audio")
        self.autopsy_dir = os.path.join(work_dir, "autopsy")
        for d in (self.audio_dir, self.autopsy_dir):
            os.makedirs(d, exist_ok=True)
        self.default_cursor = default_cursor
        self.pks: Dict[str, str] = {}
        self.written = 0
        # call_id -> the timing block measured when the monitor scored it
        # (CloudMonitor._finish), written with the event
        self.timing_by_call: Dict[str, dict] = {}

    def has_event(self, call_id: str) -> bool:
        return self.db.scalar(select(m.Call.id).where(
            m.Call.project_id == self.project.id, m.Call.call_id == call_id)) is not None

    def pk_for(self, call_id: str) -> str:
        """The console id of a call's row: the stored one, else one reserved now
        so an alert can link to the row written right after it."""
        if call_id not in self.pks:
            self.pks[call_id] = self.db.scalar(select(m.Call.id).where(
                m.Call.project_id == self.project.id, m.Call.call_id == call_id)) or new_id()
        return self.pks[call_id]

    def load_state(self) -> dict:
        st = self.row.state if isinstance(self.row.state, dict) else {}
        if self.slot is None:
            cursor, pending = self.row.cursor, st.get("pending")
        else:
            cursor = (st.get("cursors") or {}).get(self.slot)
            pending = (st.get("pending_by") or {}).get(self.slot)
        cursor = cursor if cursor is not None else self.default_cursor
        # Deep copies: the monitor mutates the nested dicts in place, and an in-place
        # change to the loaded JSON would make SQLAlchemy see no change to save.
        return {"cursor": cursor, "index": {},
                "pending": json.loads(json.dumps(pending or {})),
                "rules": json.loads(json.dumps(st.get("rules") or {}))}

    def save_state(self, st: dict) -> None:
        old = self.row.state if isinstance(self.row.state, dict) else {}
        if self.slot is None:
            self.row.cursor = st["cursor"]
            new = dict(old, pending=st["pending"], rules=st["rules"])
        else:
            new = dict(old, rules=st["rules"],
                       cursors=dict(old.get("cursors") or {}, **{self.slot: st["cursor"]}),
                       pending_by=dict(old.get("pending_by") or {},
                                       **{self.slot: st["pending"]}))
        # a fresh object, so the JSON column is seen as changed
        self.row.state = json.loads(json.dumps(new))
        self._add_alerts()  # a resolve the end-of-run sweep logged

    def write_event(self, event: dict) -> str:
        doc = {k: v for k, v in event.items() if not k.startswith("_")}
        block = self.timing_by_call.pop(event.get("call_id"), None)
        if block is not None and "timing" not in doc:
            doc["timing"] = json.loads(json.dumps(block))
        doc["report_path"] = None  # the autopsy files are scratch, removed after the run
        ev = schemas.validate_event(doc)
        if self._past_calls_window(ev):
            # a backfilled call the workspace's retention already removes is not
            # stored, nor are its alert rows (they name the call)
            self.alerts = []
            return ev["call_id"]
        upsert_call(self.db, self.project, ev, pk=self.pks.get(ev["call_id"]),
                    count_usage=self.count_usage and bool(event.get("_analyzed")),
                    seen_at=self.now)
        self._add_alerts()  # after the call row: each names it
        if self.commit_each_call:
            self.db.commit()  # the call is stored whatever happens to its evidence
        else:
            self.db.flush()
        if self.settings is not None:
            self._keep(ev["call_id"], event)
        self.written += 1
        if self.progress is not None:
            self.progress(self.written)
        return ev["call_id"]

    def _past_calls_window(self, ev: dict) -> bool:
        return self._older_than_calls_days(ev["started_at"] or ev["scored_at"])

    def past_retention(self, started_at: str) -> bool:
        """True when a call that started at ``started_at`` (ISO 8601) is already
        past the workspace's calls retention: the monitor skips it before it
        scores it or evaluates a rule on it."""
        return self._older_than_calls_days(
            schemas.parse_ts({"t": started_at}, "t", "$", nullable=True))

    def _older_than_calls_days(self, ts: Optional[dt.datetime]) -> bool:
        if self.settings is None or ts is None:
            return False
        from . import retention

        pol = retention.policy(self.db, self.project.org_id)
        days = pol.calls_days if pol else None
        return bool(days) and ts < self.now - dt.timedelta(days=days)

    def _keep(self, call_id: str, event: dict) -> None:
        call = self.db.scalar(select(m.Call).where(m.Call.project_id == self.project.id,
                                                   m.Call.call_id == call_id))
        item = event.get("_item") if isinstance(event.get("_item"), dict) else {}
        wav = event.get("_wav") if event.get("_analyzed") else None
        kept: Dict[str, bool] = {}
        rel = evidence.recording_rel(self.project.id, call.id)
        try:
            kept = evidence.keep(self.settings, self.db, self.project, call, wav=wav,
                                 transcript=item.get("transcript"), now=self.now)
            self.db.commit()
        except Exception:  # noqa: BLE001 - evidence never loses the scored call
            if kept.get("recording"):  # keep() succeeded, the commit did not
                evidence.drop_recording(self.settings, rel)
            self.db.rollback()
            log.exception("call %s of project %s: evidence not kept", call_id, self.project.id)
            return
        for k, v in kept.items():
            self.kept[k] += int(v)

    def _add_alerts(self) -> None:
        """Add the buffered alert rows, each linked to its call's row only when
        that row exists: a resolve on a call the retention purge removed is
        logged without a link (never a made-up id the foreign key refuses)."""
        for row in self.alerts:
            if row.call_id:
                row.call_pk = self.db.scalar(select(m.Call.id).where(
                    m.Call.project_id == self.project.id, m.Call.call_id == row.call_id))
            self.db.add(row)
        self.alerts = []

    def append_alert(self, row: dict) -> None:
        """One alert transition (FIRING, with whether a destination took it, or
        RESOLVED) as an AlertEvent row, added with the call it fired on."""
        cid = str(row.get("call_id") or "")
        self.alerts.append(m.AlertEvent(
            project_id=self.project.id, at=self.now, state=str(row.get("state") or "")[:10],
            rule_id=str(row.get("rule_id") or "")[:200],
            agent_id=(str(row["agent_id"])[:200] if row.get("agent_id") else None),
            call_id=cid[:200], call_pk=None,   # set by _add_alerts
            delivered=row.get("delivered"), detail=str(row.get("detail") or "")[:500]))


class CloudMonitor(_mon.Monitor):
    """The monitor with the cloud's stacks, a console link per alert, and a cap
    on how many new calls one run takes."""

    stacks = PROVIDERS

    def __init__(self, *args, link_for: Callable[[str], str], room: Optional[int] = None,
                 email_room: Optional[int] = None, details: Optional[Callable] = None,
                 **kwargs):
        super().__init__(*args, **kwargs)
        self.link_for, self.room = link_for, room
        # the provider's call record, for its transcript (evidence.vendor_call);
        # None: calls keep the transcript their webhook carried, nothing more
        self.details = details
        self.unconfigured: set = set()
        # email alerts this run may still send (the org's daily cap); None = no cap
        self.email_room, self.email_sent, self.email_capped = email_room, 0, False
        base = self.lister

        def capped(stack, creds, since=None, limit=50):
            items = base(stack, creds, since=since, limit=limit)
            if self.room is None:
                return items
            fresh = [it for it in items if not self.store.has_event(it["id"])]
            fresh.sort(key=lambda it: it.get("created") or 0.0)  # oldest first
            return fresh[:max(0, self.room)]

        self.lister = capped

    def _finish(self, it, st, result, report, wav):
        if self.details is not None and "transcript" not in it:
            lines = evidence.fetch_transcript(self.stack, it["id"], self.creds, self.details)
            if lines:
                it = dict(it, transcript=lines)
        # The one place a monitored call is scored with its recording: measure
        # its timing here, while the recording is on disk.
        table = getattr(self.store, "timing_by_call", None)
        if table is not None:
            block = timing_for_scored(result, wav)
            if block is not None:
                table[it["id"]] = block
        return super()._finish(it, st, result, report, wav)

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


# -------------------------------------------------------------------- runs

class MonitorError(Exception):
    """A run cannot start (no connection, an undecryptable key): recorded as the
    run's error, never raised to the tick."""


class MonitorBusy(MonitorError):
    """An interactive caller cannot wait for the worker's lease."""


def _connections(db: DbSession, vault, project_id: str,
                 provider: Optional[str]) -> List[Tuple[str, str]]:
    """[(provider, decrypted key)] the run pulls from: the one the monitor
    names, else every saved connection (ALL, or no choice with several saved)."""
    rows = {c.provider: c for c in db.scalars(select(m.Connection).where(
        m.Connection.project_id == project_id, m.Connection.provider.in_(PROVIDERS)))}
    if provider and provider != ALL:
        row = rows.get(provider)
        if row is None:
            raise MonitorError(f"the {connections.PROVIDERS.get(provider, provider)} connection "
                               "was removed; save its key in Settings")
        picked = [row]
    elif not rows:
        raise MonitorError("no connection to pull from: save a voice platform key in Settings")
    else:
        picked = [rows[p] for p in PROVIDERS if p in rows]
    out = []
    for row in picked:
        try:
            out.append((row.provider, vault.decrypt(row.secret_enc)))
        except ValueError as exc:
            raise MonitorError(str(exc)) from None
    return out


def creds_for(provider: str, secret: str) -> dict:
    if provider == "twilio":
        try:
            sid, tok = connections.twilio_pair(secret)
        except ValueError as exc:
            raise MonitorError(str(exc)) from None
        return {"account_sid": sid, "auth_token": tok}
    if provider in connections._PLATFORM_PROVIDERS:
        try:
            return connections.split_key(provider, secret)
        except ValueError as exc:
            raise MonitorError(str(exc)) from None
    return {"api_key": secret}


def _record(row: m.ProjectMonitor, now: dt.datetime, status: str, *, calls: int = 0,
            alerts: int = 0, error: Optional[str] = None,
            notes: Optional[List[str]] = None) -> dict:
    row.last_run_at, row.last_status = now, status
    row.last_calls, row.last_alerts = calls, alerts
    row.last_error = error[:500] if error else None
    st = dict(row.state) if isinstance(row.state, dict) else {}
    st["notes"] = list(notes or [])
    row.state = st
    return {"project_id": row.project_id, "status": status, "calls": calls,
            "alerts": alerts, "error": row.last_error, "notes": st["notes"]}


def _safe_error(exc: BaseException, secret: Optional[str] = None) -> str:
    text = _errors.sanitize_destinations_in_text(str(exc) or type(exc).__name__)
    if secret:
        text = text.replace(secret, "<redacted>")
    return text


def _count_email(row: m.ProjectMonitor, org_id: str, day: str, mon: "CloudMonitor",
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


def _details_for(fetcher: Optional[Callable], details: Optional[Callable]) -> Optional[Callable]:
    """The transcript source: the one given, else the provider API when the
    recordings come from it too (no stand-in fetcher), else none."""
    if details is not None:
        return details
    return evidence.vendor_call if fetcher is None else None


def run_project(state, db: DbSession, row: m.ProjectMonitor, now: dt.datetime, *,
                lister: Optional[Callable] = None, fetcher: Optional[Callable] = None,
                resolver: Callable = socket.getaddrinfo, limit: int = MAX_CALLS_PER_RUN,
                backfill_s: Optional[float] = None, details: Optional[Callable] = None,
                assistants: Optional[List[str]] = None,
                progress: Optional[Callable[[int], None]] = None,
                first_import: bool = False) -> dict:
    """One monitor run of one project, recorded on ``row`` (the caller commits).
    Never raises for a vendor, key or delivery problem: that is the run's error.
    A row with no cursor yet starts ``backfill_s`` back (default one schedule
    interval); ``limit`` caps the calls one run lists. ``details`` fetches a
    call's provider record for its transcript (default: the provider API when
    ``fetcher`` is the real one).

    A monitor on ALL connections (or on none with several saved) pulls each
    saved connection in turn, each from its own cursor, through one rule state:
    a connection whose pull fails is a note, and the run is an error only when
    every pull failed.

    ``assistants`` keeps only those agents' calls; ``progress`` hears the count
    of calls stored so far; ``first_import`` adds the notes a chosen history
    window needs (what the window cut off)."""
    project = db.get(m.Project, row.project_id)
    settings = state.settings
    base = settings.public_url
    secrets: List[str] = []
    try:
        conns = _connections(db, state.vault, project.id, row.provider)
        secrets = [sec for _p, sec in conns]
        plans = [(provider, creds_for(provider, sec), sec) for provider, sec in conns]
        # the secret parts of a split key may reach an error text on their own
        secrets += [str(v) for _p, c, _s in plans for k, v in c.items()
                    if v and any(w in k for w in ("key", "secret", "token"))]
        dest, refused = build_destinations(settings, load_destinations(state.vault, row),
                                           resolver=resolver)
    except (MonitorError, ValueError) as exc:
        return _record(row, now, "error", error=_safe_errors(exc, secrets))
    multi = len(plans) > 1 or row.provider == ALL
    notes = [f"{dict(schemas.DESTINATION_FIELDS)[k]} reaches a loopback or private-network "
             "host and is not used" for k in refused]
    room = None
    rules_row = db.get(m.ProjectRules, project.id)
    rules, skipped = core_rules(rules_row.rules if rules_row else [])
    if rules_row is None:
        # a project that never saved rules runs the four default rules, sending
        # to the destinations it saved (none: each transition is an AlertEvent row)
        rules = _mon.default_rules(dest)
    notes += [f"rule {rid} is not evaluated by the monitor (unknown metric, severity or "
              "no channel)" for rid in skipped]
    interval = schemas.SCHEDULE_SECONDS.get(row.schedule, 3600)
    day, cap = f"{now:%Y-%m-%d}", email_daily_cap()
    emailed, cap_logged = email_sent_today(db, project.org_id, day)
    if settings is not None:
        try:
            with db.begin_nested():   # a failure undoes only the retry
                evidence.retry_uploads(settings, db, project.id)   # staged recordings
        except Exception:  # noqa: BLE001 - the rows stay staged for the next run
            log.exception("project %s: recording upload retry failed", project.id)
    calls = alerts = retry = 0
    errors: List[str] = []
    unconfigured: set = set()
    raw_listed: Dict[str, int] = {}
    if first_import:
        inner = lister or _capture.list_calls

        def lister(stack, creds, since=None, limit=50):  # noqa: F811 - counts what the platform returned
            got = inner(stack, creds, since=since, limit=limit)
            raw_listed[stack] = len(got)
            if since is not None:   # a platform that cannot filter by date still gets the window
                got = [i for i in got if i.get("created") is None or i["created"] >= since]
            return got
    for provider, creds, _secret in plans:
        with tempfile.TemporaryDirectory(prefix="hotato-monitor-") as work:
            store = DbStore(db, project, row, work, _epoch(now) - (backfill_s or interval), now,
                            settings=settings, slot=provider if multi else None,
                            progress=progress)
            mon = CloudMonitor(
                provider, store, rules, dest, creds=creds, limit=limit,
                allow_mono=_mon._is_mono(provider), assistants=assistants,
                lister=lister, fetcher=fetcher, clock=lambda: _epoch(now), room=room,
                email_room=max(0, cap - emailed), details=_details_for(fetcher, details),
                link_for=lambda cid, store=store: f"{base}/p/{project.id}/calls/{store.pk_for(cid)}")
            try:
                summary = mon.run_cycle()
            except Exception as exc:  # noqa: BLE001 - a vendor outage is this pull's error
                db.rollback()
                calls += store.written
                text = _safe_errors(exc, secrets)
                errors.append(f"{connections.PROVIDERS.get(provider, provider)}: {text}"
                              if multi else text)
                summary = None
        note = _count_email(row, project.org_id, day, mon, cap, cap_logged)
        if note and note not in notes:
            notes.append(note)
        emailed += mon.email_sent
        cap_logged = cap_logged or mon.email_capped
        if summary is None:
            continue
        if multi:
            db.commit()   # this connection's cursor and rule state, whatever the next does
        unconfigured |= mon.unconfigured
        calls += summary["scored"] + summary["unscored"]
        alerts += summary["alerts"]
        retry += summary["retry"]
        if first_import and raw_listed.get(provider, 0) >= limit:
            notes.append(f"the first import stopped at {limit} calls; older calls in the "
                         "window were left out. Choose a shorter window to reach them")
    notes += [f"a rule sends to {ch} but no {ch} destination is saved"
              for ch in sorted(unconfigured)]
    if retry:
        notes.append(f"{retry} call(s) have no recording yet; the next run "
                     "tries again")
    if errors and len(errors) == len(plans):
        return _record(row, now, "error", calls=calls, alerts=alerts,
                       error="; ".join(errors), notes=notes)
    notes += [f"pull failed: {e}" for e in errors]
    return _record(row, now, "ok", calls=calls, alerts=alerts, notes=notes)


def _safe_errors(exc: BaseException, secrets: List[str]) -> str:
    text = _safe_error(exc)
    for sec in sorted(secrets, key=len, reverse=True):  # the whole key before its parts
        if sec:
            text = text.replace(sec, "<redacted>")
    return text


def due_filter(now: dt.datetime):
    return (m.ProjectMonitor.schedule.in_(tuple(schemas.SCHEDULE_SECONDS)),
            or_(m.ProjectMonitor.next_run_at.is_(None), m.ProjectMonitor.next_run_at <= now))


RUN_LOCK_S = 900        # a project run's lock lapses on its own after this (holder died)
RUN_LOCK_POLL_S = 0.2


@contextmanager
def project_run_lock(state, project_id: str, ttl_s: float = RUN_LOCK_S, *,
                     wait: bool = True) -> Iterator[None]:
    """Hold the project's run lock (a db.WorkerLease named for the project) for
    the body: one monitor run of a project at a time, across threads and
    processes. Every run reads the alert rule state (cooldowns, windows, open
    incidents) at its start and writes it back at its end, so two overlapping
    runs (end-of-call webhooks seconds apart) would each judge a rule on the
    state from before the other fired, and both fire inside the cooldown. A
    run waits for the one before it; a lock whose holder died lapses after
    ``ttl_s``, so the wait is bounded."""
    from .worker import acquire, holder_id, release

    name, holder = f"monitor-run:{project_id}"[:40], holder_id()
    deadline = time.monotonic() + ttl_s + 5
    while True:
        try:
            if acquire(state.sessions, name, holder, ttl_s):
                break
        except OperationalError:   # SQLite busy with another writer: try again
            pass
        if not wait or time.monotonic() > deadline:
            raise MonitorBusy("another monitor run of this project holds its lock")
        time.sleep(RUN_LOCK_POLL_S)
    try:
        yield
    finally:
        release(state.sessions, name, holder)


def run_due_monitors(now: Optional[dt.datetime] = None, *, state=None,
                     lister: Optional[Callable] = None, fetcher: Optional[Callable] = None,
                     resolver: Callable = socket.getaddrinfo,
                     details: Optional[Callable] = None) -> List[dict]:
    """Run every project monitor that is due at ``now`` (naive UTC; default the
    current time). Each run is claimed first by moving its next run time one
    interval past ``now``, so overlapping ticks never run a project twice and a
    second tick at the same ``now`` does nothing. Returns one result per run."""
    state = state or monitor_state()
    now = _naive_utc(now) or m.utcnow()
    with state.sessions() as db:
        due = db.scalars(select(m.ProjectMonitor.project_id).where(*due_filter(now))
                         .order_by(m.ProjectMonitor.project_id)).all()
    results = []
    for pid in due:
        with state.sessions() as db:
            row = db.get(m.ProjectMonitor, pid)
            if row is None or row.schedule not in schemas.SCHEDULE_SECONDS:
                continue
            nxt = now + dt.timedelta(seconds=schemas.SCHEDULE_SECONDS[row.schedule])
            claimed = db.execute(
                update(m.ProjectMonitor)
                .where(m.ProjectMonitor.project_id == pid, *due_filter(now))
                .values(next_run_at=nxt)
                .execution_options(synchronize_session=False)).rowcount
            db.commit()
            if claimed != 1:
                continue  # another tick took it
            try:
                with project_run_lock(state, pid):
                    db.refresh(row)   # the rule state the run before this one wrote
                    res = run_project(state, db, row, now, lister=lister, fetcher=fetcher,
                                      resolver=resolver, details=details)
                    db.commit()
            except Exception as exc:  # noqa: BLE001 - one project never stops the tick
                db.rollback()
                row = db.get(m.ProjectMonitor, pid)
                res = _record(row, now, "error", error=_safe_error(exc))
            db.commit()
            results.append(res)
    return results


# ------------------------------------------------------------- run it now

PULL_NOW_LIMIT = 20
PULL_NOW_BACKFILL_S = 7 * 86400
_SHARED_STATE = ("rules", "email")  # what an off-row run writes back: alert windows, email cap


def run_now(state, db: DbSession, project_id: str, provider: str,
            now: Optional[dt.datetime] = None, *, items: Optional[List[dict]] = None,
            lister: Optional[Callable] = None, fetcher: Optional[Callable] = None,
            resolver: Callable = socket.getaddrinfo, limit: int = PULL_NOW_LIMIT,
            attempts: int = 0, details: Optional[Callable] = None,
            first: Optional[dict] = None, progress: Optional[Callable[[int], None]] = None) -> dict:
    """The scheduled monitor's run, started now for one saved connection: the
    "Pull calls now" button (``items`` None: list the calls since the cursor, a
    first pull reaching back 7 days for the newest ``limit``), or the calls an
    end-of-call webhook names (``items``: lister items, nothing listed).

    A pull from the connection the monitor uses (or the first pull, which makes
    it the monitor's connection) runs on the monitor's own row, so its cursor
    moves and its last run shows the pull. Any other run uses a scratch row that
    starts from the monitor's alert state and writes only that back (rule windows,
    cooldowns, the email count), so the monitor's cursor never moves past calls
    it has not listed; a webhook call whose recording is not ready joins the
    monitor's retry queue when the monitor pulls the same connection on a
    schedule. Otherwise such a call is named in the result's ``waiting`` list,
    for the caller to retry (jobs.py). ``attempts`` is how many fetches of the
    ``items`` already failed: the monitor stores the call unscored once its
    fetch attempts run out. Commits. Returns run_project's result.

    ``first`` is the first import's choice, ``{"since": "30d" | "YYYY-MM-DD",
    "agents": [ids]}``: it applies only while the connection has no cursor yet,
    reaches back that far (up to :data:`FIRST_IMPORT_LIMIT` calls) and keeps only
    those agents' calls. ``progress`` hears how many calls are stored so far.

    Runs of one project take turns (:func:`project_run_lock`), so each starts
    from the rule state the one before it wrote back."""
    now = _naive_utc(now) or m.utcnow()
    db.commit()   # nothing of the caller's is held open while this run waits its turn
    with project_run_lock(state, project_id):
        return _run_now(state, db, project_id, provider, now, items=items, lister=lister,
                        fetcher=fetcher, resolver=resolver, limit=limit, attempts=attempts,
                        details=details, first=first, progress=progress)


FIRST_IMPORT_LIMIT = 200
HISTORY_CHOICES = ("7d", "30d", "90d")


def import_since(window: str, custom: str, now: Optional[dt.datetime] = None) -> Optional[str]:
    """The first-import window a form chose, as the monitor's ``since`` text
    (``7d``, ``30d``, ``90d`` or ``YYYY-MM-DD``), or ``skip`` for no history.
    Anything else, a date in the future or one older than two years is a
    ValueError whose text is the sentence to show."""
    window = (window or "7d").strip().lower()
    if window == "skip":
        return "skip"
    if window in HISTORY_CHOICES:
        return window
    if window != "custom":
        raise ValueError("Pick 7, 30 or 90 days, a start date, or skip the history.")
    text = (custom or "").strip()
    try:
        epoch = _mon.history_start(text) if len(text) == 10 and text[4] == text[7] == "-" else None
    except ValueError:
        epoch = None
    if epoch is None:
        raise ValueError("Enter the start date as YYYY-MM-DD, a day that has passed.")
    if epoch < _epoch(now or m.utcnow()) - 2 * 365 * 86400:
        raise ValueError("The start date is more than two years back; pick a later one.")
    return text


def _run_now(state, db: DbSession, project_id: str, provider: str, now: dt.datetime, *,
             items, lister, fetcher, resolver, limit, attempts, details,
             first: Optional[dict] = None, progress=None) -> dict:
    real = db.get(m.ProjectMonitor, project_id, populate_existing=True)
    if real is None:
        try:
            db.add(m.ProjectMonitor(project_id=project_id, schedule="off", state={}))
            db.commit()
        except IntegrityError:  # a concurrent first run (Retell sends two end events) made it
            db.rollback()
        real = db.get(m.ProjectMonitor, project_id)
    if items is None and real.provider is None:
        real.provider, real.cursor = provider, None
    # a first-import choice on a connection that already imported runs on a scratch
    # row (no cursor): it lists that range again and stores only calls not stored yet
    if items is None and real.provider == provider and not (first and real.cursor is not None):
        row = real
    else:
        st = real.state if isinstance(real.state, dict) else {}
        row = m.ProjectMonitor(  # never added to the session: nothing of it is stored as is
            project_id=project_id, schedule="off", provider=provider, cursor=None,
            limit_notice=real.limit_notice, destinations_enc=real.destinations_enc,
            state=json.loads(json.dumps({k: st[k] for k in _SHARED_STATE if k in st})))
        if items is not None:
            fixed = [dict(it) for it in items]
            lister = lambda stack, creds, since=None, limit=50: [dict(i) for i in fixed]  # noqa: E731
            if attempts > 0:
                row.state = dict(row.state, pending={
                    it["id"]: {"attempts": int(attempts), "created": it.get("created"),
                               "agent_id": it.get("agent_id")} for it in fixed})
    db.commit()  # the monitor row outlives a vendor error's rollback inside the run
    extra: Dict[str, Any] = {}
    backfill_s = PULL_NOW_BACKFILL_S
    if first and items is None and row.cursor is None:
        # the first import's choice: how far back, how many calls, which agents
        try:
            start = _mon.history_start(first.get("since") or "7d")
        except ValueError:
            start = _epoch(now) - PULL_NOW_BACKFILL_S
        if start is not None:
            backfill_s = max(60.0, _epoch(now) - start)
        limit = FIRST_IMPORT_LIMIT
        extra = dict(assistants=[str(a) for a in (first.get("agents") or [])] or None,
                     first_import=True)
    res = run_project(state, db, row, now, lister=lister, fetcher=fetcher, resolver=resolver,
                      limit=limit, backfill_s=backfill_s, details=details, progress=progress,
                      **extra)
    res["waiting"] = []
    if extra and res.get("status") == "ok" and not res.get("calls"):
        # nothing was stored: the first import is not used up, so the person can choose again
        if row is real:
            real.cursor = None
            st_ = dict(real.state) if isinstance(real.state, dict) else {}
            if isinstance(st_.get("cursors"), dict):
                st_["cursors"] = {k: v for k, v in st_["cursors"].items() if k != provider}
            real.state = st_
        agents = extra.get("assistants")
        res["first_empty"] = True
        res["notes"] = list(res.get("notes") or []) + [
            "No call matched those agents in that range, so nothing was imported and the "
            "first import is still open: choose again." if agents else
            "No call was found in that range, so nothing was imported and the first "
            "import is still open: choose again."]
    if row is not real:
        real = db.get(m.ProjectMonitor, project_id) or real
        new = row.state if isinstance(row.state, dict) else {}
        merged = dict(real.state) if isinstance(real.state, dict) else {}
        merged.update({k: new[k] for k in _SHARED_STATE if k in new})
        monitored = real.provider == provider and real.schedule in schemas.SCHEDULE_SECONDS
        if monitored and new.get("pending"):
            merged["pending"] = dict(merged.get("pending") or {}, **new["pending"])
        elif new.get("pending"):
            stored = set(db.scalars(select(m.Call.call_id).where(
                m.Call.project_id == project_id, m.Call.call_id.in_(list(new["pending"])))))
            res["waiting"] = sorted(c for c in new["pending"] if c not in stored)
        real.state = json.loads(json.dumps(merged))  # a fresh object: seen as changed
        real.limit_notice = row.limit_notice
    db.commit()
    return res


WEBHOOK_PROVIDERS = ("vapi", "retell")
_VAPI_END = "end-of-call-report"
_RETELL_END = ("call_ended", "call_analyzed")


class WebhookError(ValueError):
    """A webhook body that is not the provider's documented shape."""


def webhook_item(provider: str, body: Any) -> Optional[dict]:
    """The call a provider's end-of-call webhook names, as a lister item
    (``{"id", "created", "agent_id", "transcript"?}``), or None for any other
    event the same URL receives (status updates, transcripts, call started).

    Vapi posts ``{"message": {"type": "end-of-call-report", "call": {"id",
    "assistantId", "createdAt"}, "artifact": {"messages"}}}``; Retell posts
    ``{"event": "call_ended" | "call_analyzed", "call": {"call_id", "agent_id",
    "start_timestamp", "transcript_object"}}``. The transcript the event carries
    rides on the item (evidence.py), so storing it needs no second request."""
    from ..capture import _as_epoch

    if not isinstance(body, dict):
        raise WebhookError("the body is not a JSON object")
    if provider == "vapi":
        msg = body.get("message")
        if not isinstance(msg, dict):
            raise WebhookError("a Vapi server message carries a message object")
        if msg.get("type") != _VAPI_END:
            return None
        call = msg.get("call") if isinstance(msg.get("call"), dict) else {}
        assistant = msg.get("assistant") if isinstance(msg.get("assistant"), dict) else {}
        cid = call.get("id")
        created = call.get("createdAt") or call.get("startedAt") or msg.get("startedAt")
        agent = call.get("assistantId") or assistant.get("id")
        lines = evidence.vapi_transcript(msg) or evidence.vapi_transcript(call)
    elif provider == "retell":
        if body.get("event") not in _RETELL_END:
            if not isinstance(body.get("event"), str):
                raise WebhookError("a Retell webhook carries an event name")
            return None
        call = body.get("call") if isinstance(body.get("call"), dict) else {}
        cid, created, agent = call.get("call_id"), call.get("start_timestamp"), call.get("agent_id")
        lines = evidence.retell_transcript(call)
    else:
        raise WebhookError(f"no webhook receiver for {provider}")
    if not isinstance(cid, str) or not cid.strip():
        raise WebhookError("the end-of-call event names no call id")
    item = {"id": cid.strip()[:200], "created": _as_epoch(created)}
    if agent:
        item["agent_id"] = str(agent)[:200]
    if lines:
        item["transcript"] = lines
    return item


# ---------------------------------------------------------------- alert log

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


def tick_summary(results: List[dict]) -> str:
    by: Dict[str, int] = {}
    for r in results:
        by[r["status"]] = by.get(r["status"], 0) + 1
    parts = ", ".join(f"{n} {s}" for s, n in sorted(by.items())) or "none due"
    return (f"monitor-tick: {len(results)} project run(s) ({parts}); "
            f"{sum(r['calls'] for r in results)} call(s) stored, "
            f"{sum(r['alerts'] for r in results)} alert(s) fired")
