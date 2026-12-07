"""Scheduled production monitor, one per project.

A project picks a schedule (off, every hour, every 6 hours, every day) and one of
its saved connections (Vapi, Retell or Twilio). Each due run pulls the calls
created since the project's cursor, scores each recording with the autopsy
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
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple

from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session as DbSession

from .. import errors as _errors
from .. import monitor as _mon
from . import alerting, connections, evidence, providers, schemas, timing, usage
from . import db as m
from .security import new_id

PROVIDERS = providers.names()   # the platforms a scheduled run pulls from (providers.py)
MAX_CALLS_PER_RUN = 100
STATUSES = ("ok", "error", "limit", "skipped")

# Rules, destinations, the email count and the alert log live in alerting.py;
# these names stay importable from here.
from .alerting import (  # noqa: E402,F401
    DEFAULT_EMAIL_DAILY_CAP,
    ENV_EMAIL_DAILY_CAP,
    SECRET_KEYS,
    SECRET_OVERLAP_HOURS,
    SEVERITY_FLOOR,
    URL_KEYS,
    alert_log,
    alerts_fired,
    build_destinations,
    core_rules,
    email_daily_cap,
    email_sent_today,
    load_destinations,
    public_url_ok,
    rotate_webhook_secret,
    save_destinations,
    smtp_ready,
    webhook_secrets,
)

log = logging.getLogger(__name__)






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



# ------------------------------------------------------------- destinations





















# ------------------------------------------------------------------ store

class DbStore:
    """The store :class:`hotato.monitor.Monitor` writes to, over the database:
    a stored call is a Call row, the state is the ProjectMonitor row, an alert
    transition is an AlertEvent row. Audio and autopsy files are scored in
    ``work_dir``, a scratch directory the caller removes; with ``settings`` a
    stored call keeps its recording, timeline and transcript (evidence.keep).
    ``count_usage=False`` stores calls without plan usage (the seeded demo)."""

    def __init__(self, db: DbSession, project: m.Project, row: m.ProjectMonitor,
                 work_dir: str, default_cursor: float, now: dt.datetime, *,
                 count_usage: bool = True, settings: Any = None):
        self.db, self.project, self.row, self.now = db, project, row, now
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
        cursor = self.row.cursor if self.row.cursor is not None else self.default_cursor
        # Deep copies: the monitor mutates the nested dicts in place, and an in-place
        # change to the loaded JSON would make SQLAlchemy see no change to save.
        return {"cursor": cursor, "index": {},
                "pending": json.loads(json.dumps(st.get("pending") or {})),
                "rules": json.loads(json.dumps(st.get("rules") or {}))}

    def save_state(self, st: dict) -> None:
        old = self.row.state if isinstance(self.row.state, dict) else {}
        self.row.cursor = st["cursor"]
        # a fresh object, so the JSON column is seen as changed
        self.row.state = json.loads(json.dumps(
            dict(old, pending=st["pending"], rules=st["rules"])))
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
        self.db.commit()  # the call is stored whatever happens to its evidence
        if self.settings is not None:
            self._keep(ev["call_id"], event)
        self.written += 1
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
        """Add the buffered alert rows (alerting.link_alert_rows)."""
        alerting.link_alert_rows(self.db, self.project.id, self.alerts)
        self.alerts = []

    def append_alert(self, row: dict) -> None:
        """One alert transition as an AlertEvent row (alerting.alert_row), added
        with the call it fired on."""
        self.alerts.append(alerting.alert_row(self.project.id, self.now, row))


class CloudMonitor(alerting.AlertingMonitor):
    """The monitor with the cloud's stacks and a cap on how many new calls one
    run takes (the Free plan's room). Rules, delivery and the email cap are
    alerting.AlertingMonitor's."""

    stacks = PROVIDERS

    def __init__(self, *args, room: Optional[int] = None, details: Optional[Callable] = None,
                 **kwargs):
        super().__init__(*args, **kwargs)
        self.room = room
        # the provider's call record, for its transcript (evidence.vendor_call);
        # None: calls keep the transcript their webhook carried, nothing more
        self.details = details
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


# -------------------------------------------------------------------- runs

class MonitorError(Exception):
    """A run cannot start (no connection, an undecryptable key): recorded as the
    run's error, never raised to the tick."""


def _connection(db: DbSession, vault, project_id: str,
                provider: Optional[str]) -> Tuple[str, str]:
    rows = {c.provider: c for c in db.scalars(select(m.Connection).where(
        m.Connection.project_id == project_id, m.Connection.provider.in_(PROVIDERS)))}
    if provider:
        row = rows.get(provider)
        if row is None:
            raise MonitorError(f"the {connections.PROVIDERS.get(provider, provider)} connection "
                               "was removed; save its key in Settings")
    elif len(rows) == 1:
        row = next(iter(rows.values()))
    elif not rows:
        raise MonitorError("no connection to pull from: save a Vapi, Retell or Twilio key "
                           "in Settings")
    else:
        raise MonitorError("several connections are saved: pick the one to monitor")
    try:
        return row.provider, vault.decrypt(row.secret_enc)
    except ValueError as exc:
        raise MonitorError(str(exc)) from None


def creds_for(provider: str, secret: str) -> dict:
    if provider == "twilio":
        try:
            sid, tok = connections.twilio_pair(secret)
        except ValueError as exc:
            raise MonitorError(str(exc)) from None
        return {"account_sid": sid, "auth_token": tok}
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


def _limit_text(project: m.Project, plan, used: int, lim: int) -> str:
    return (f"{project.name}: {used} of the {lim} scored calls the {plan.name} plan includes "
            "this month are used, so the scheduled monitor skips new calls until the plan "
            "renews next month or is upgraded.")




def _details_for(fetcher: Optional[Callable], details: Optional[Callable]) -> Optional[Callable]:
    """The transcript source: the one given, else the provider API when the
    recordings come from it too (no stand-in fetcher), else none."""
    if details is not None:
        return details
    return evidence.vendor_call if fetcher is None else None


def run_project(state, db: DbSession, row: m.ProjectMonitor, now: dt.datetime, *,
                lister: Optional[Callable] = None, fetcher: Optional[Callable] = None,
                resolver: Callable = socket.getaddrinfo, limit: int = MAX_CALLS_PER_RUN,
                backfill_s: Optional[float] = None, details: Optional[Callable] = None) -> dict:
    """One monitor run of one project, recorded on ``row`` (the caller commits).
    Never raises for a vendor, key or delivery problem: that is the run's error.
    A row with no cursor yet starts ``backfill_s`` back (default one schedule
    interval); ``limit`` caps the calls one run lists. ``details`` fetches a
    call's provider record for its transcript (default: the provider API when
    ``fetcher`` is the real one)."""
    project = db.get(m.Project, row.project_id)
    settings = state.settings
    base = settings.public_url
    bill = db.get(m.OrgBilling, project.org_id)
    if bill is not None and bill.status != "active":
        return _record(row, now, "skipped", error="the workspace is suspended")
    secret = None
    try:
        provider, secret = _connection(db, state.vault, project.id, row.provider)
        creds = creds_for(provider, secret)
        dest, refused = build_destinations(settings, load_destinations(state.vault, row),
                                           resolver=resolver)
    except (MonitorError, ValueError) as exc:
        return _record(row, now, "error", error=_safe_error(exc, secret))
    notes = [f"{dict(schemas.DESTINATION_FIELDS)[k]} reaches a loopback or private-network "
             "host and is not used" for k in refused]
    st = row.state if isinstance(row.state, dict) else {}
    pending = len(st.get("pending") or {})
    room = None
    plan = usage.plan_for(settings, db, project.org_id)
    if plan is not None and plan.hard_limits and plan.limit("scored_calls") is not None:
        lim = plan.limit("scored_calls")
        used = usage.usage_for(db, project.org_id, usage.current_period(now))["scored_calls"]
        room = lim - used - pending
        if room <= 0:
            period = f"{now:%Y-%m}"
            if row.limit_notice != period:
                sent = _mon.send_notice(dest, "Hotato monitor: plan limit reached",
                                        _limit_text(project, plan, used, lim),
                                        link=f"{base}{usage.UPGRADE_PATH}")
                if sent:  # marked only once delivered: a failed send is tried next run
                    row.limit_notice = period
                    notes.append("limit notice sent to " + ", ".join(sent))
                else:
                    notes.append("limit notice not delivered to any destination; the next "
                                 "run tries again")
            return _record(row, now, "limit", notes=notes,
                           error=f"plan limit reached: {used} of {lim} scored calls this month")
    rules_row = db.get(m.ProjectRules, project.id)
    rules, skipped = core_rules(rules_row.rules if rules_row else [])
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
    puller = providers.get(provider)   # a registered puller's functions, unless given
    if puller is not None:
        lister, fetcher = lister or puller.lister, fetcher or puller.fetcher
    with tempfile.TemporaryDirectory(prefix="hotato-monitor-") as work:
        store = DbStore(db, project, row, work, _epoch(now) - (backfill_s or interval), now,
                        settings=settings)
        mon = CloudMonitor(
            provider, store, rules, dest, creds=creds, limit=limit,
            lister=lister, fetcher=fetcher, clock=lambda: _epoch(now), room=room,
            email_room=max(0, cap - emailed), details=_details_for(fetcher, details),
            link_for=lambda cid: f"{base}/p/{project.id}/calls/{store.pk_for(cid)}")
        try:
            summary = mon.run_cycle()
        except Exception as exc:  # noqa: BLE001 - a vendor outage is this run's error
            db.rollback()
            note = alerting.count_email(row, project.org_id, day, mon, cap, cap_logged)
            return _record(row, now, "error", calls=store.written,
                           error=_safe_error(exc, secret), notes=notes + ([note] if note else []))
    note = alerting.count_email(row, project.org_id, day, mon, cap, cap_logged)
    if note:
        notes.append(note)
    notes += [f"a rule sends to {ch} but no {ch} destination is saved"
              for ch in sorted(mon.unconfigured)]
    if summary["retry"]:
        notes.append(f"{summary['retry']} call(s) have no recording yet; the next run "
                     "tries again")
    return _record(row, now, "ok", calls=summary["scored"] + summary["unscored"],
                   alerts=summary["alerts"], notes=notes)


def due_filter(now: dt.datetime):
    return (m.ProjectMonitor.schedule.in_(tuple(schemas.SCHEDULE_SECONDS)),
            or_(m.ProjectMonitor.next_run_at.is_(None), m.ProjectMonitor.next_run_at <= now))


RUN_LOCK_S = 900        # a project run's lock lapses on its own after this (holder died)
RUN_LOCK_POLL_S = 0.2
RUN_LOCK_RENEW_FRACTION = 3   # a live holder renews its lock every ttl / this
_held_locks = threading.local()   # the run locks this thread holds: name -> depth


def _renew_until(stop: threading.Event, sessions, name: str, holder: str, ttl_s: float,
                 every_s: float) -> None:
    """Keep renewing the lease while its run is alive, so a run longer than
    ``ttl_s`` keeps its turn; a renewal that fails (SQLite busy, a blip) is
    tried again at the next beat."""
    from .worker import acquire

    while not stop.wait(every_s):
        try:
            acquire(sessions, name, holder, ttl_s)
        except Exception:  # noqa: BLE001 - the next beat tries again
            log.debug("run lock %s: renewal failed, retrying", name, exc_info=True)


@contextmanager
def project_run_lock(state, project_id: str, ttl_s: float = RUN_LOCK_S) -> Iterator[None]:
    """Hold the project's run lock (a db.WorkerLease named for the project) for
    the body: one monitor run of a project at a time, across threads and
    processes. Every run reads the alert rule state (cooldowns, windows, open
    incidents) at its start and writes it back at its end, so two overlapping
    runs (end-of-call webhooks seconds apart) would each judge a rule on the
    state from before the other fired, and both fire inside the cooldown. A
    run waits for the one before it; a lock whose holder died lapses after
    ``ttl_s``, so the wait is bounded. While the body runs the lock is renewed
    every ``ttl_s / RUN_LOCK_RENEW_FRACTION``, so a long run keeps it. The lock
    is reentrant on one thread: a run that calls another path taking the same
    project's lock goes straight in."""
    from .worker import acquire, holder_id, release

    name = f"monitor-run:{project_id}"[:40]
    held = getattr(_held_locks, "depth", None)
    if held is None:
        held = _held_locks.depth = {}
    if held.get(name):
        held[name] += 1
        try:
            yield
        finally:
            held[name] -= 1
        return
    holder = holder_id()
    deadline = time.monotonic() + ttl_s + 5
    while True:
        try:
            if acquire(state.sessions, name, holder, ttl_s):
                break
        except OperationalError:   # SQLite busy with another writer: try again
            pass
        if time.monotonic() > deadline:
            raise MonitorError("another monitor run of this project holds its lock")
        time.sleep(RUN_LOCK_POLL_S)
    stop = threading.Event()
    beat = threading.Thread(target=_renew_until, name=f"run-lock-{project_id[:12]}",
                            args=(stop, state.sessions, name, holder, ttl_s,
                                  ttl_s / RUN_LOCK_RENEW_FRACTION), daemon=True)
    beat.start()
    held[name] = 1
    try:
        yield
    finally:
        held.pop(name, None)
        stop.set()
        beat.join(timeout=5)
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
            attempts: int = 0, details: Optional[Callable] = None) -> dict:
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

    Runs of one project take turns (:func:`project_run_lock`), so each starts
    from the rule state the one before it wrote back."""
    now = _naive_utc(now) or m.utcnow()
    db.commit()   # nothing of the caller's is held open while this run waits its turn
    with project_run_lock(state, project_id):
        return _run_now(state, db, project_id, provider, now, items=items, lister=lister,
                        fetcher=fetcher, resolver=resolver, limit=limit, attempts=attempts,
                        details=details)


def _run_now(state, db: DbSession, project_id: str, provider: str, now: dt.datetime, *,
             items, lister, fetcher, resolver, limit, attempts, details) -> dict:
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
    if items is None and real.provider == provider:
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
    res = run_project(state, db, row, now, lister=lister, fetcher=fetcher, resolver=resolver,
                      limit=limit, backfill_s=PULL_NOW_BACKFILL_S, details=details)
    res["waiting"] = []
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





def tick_summary(results: List[dict]) -> str:
    by: Dict[str, int] = {}
    for r in results:
        by[r["status"]] = by.get(r["status"], 0) + 1
    parts = ", ".join(f"{n} {s}" for s, n in sorted(by.items())) or "none due"
    return (f"monitor-tick: {len(results)} project run(s) ({parts}); "
            f"{sum(r['calls'] for r in results)} call(s) stored, "
            f"{sum(r['alerts'] for r in results)} alert(s) fired")
