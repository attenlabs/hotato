"""Scheduled reports: a daily or weekly summary of a project's calls, sent by
email and/or to a Slack incoming webhook.

A report is computed, never written by a model: how many calls came in, the
main faults with counts out of the calls where each could be measured (see
counting.py), the faults a call could not measure, what changed
against the period before, and a link to the calls behind every claim.

Pages (project members read; owners change, as with alert destinations):

    GET  /p/{pid}/reports                 the list, the create form, recent sends
    POST /p/{pid}/reports                 create
    GET  /p/{pid}/reports/{id}/preview    the exact report that would go out now
    POST /p/{pid}/reports/{id}/send       send it now (does not use up a period)
    POST /p/{pid}/reports/{id}/pause      pause or resume
    POST /p/{pid}/reports/{id}/delete     delete

Sending (``run_due``, one phase of worker.py):

- Each report has a time of day, in its own time zone (and a weekday for a
  weekly one). The latest such moment that has passed is the end of the period
  to send. One ReportDelivery row per (report, period end) is inserted first;
  the unique key means two workers, or a restart, can never send a period
  twice.
- A period missed while the server was down is sent once: only the latest
  period end is ever considered, never the ones before it. A new report, and a
  report resumed from a pause, start from the next period.
- A failed send is tried again after 5, 15 and 45 minutes (``MAX_ATTEMPTS``
  tries in all) and the error is shown on the page. A retry sends only to the
  people and the Slack address not reached yet.
- Daylight saving: the moment is the local clock time on that date. A time
  the clock skips (02:30 on the spring change) runs when the clock first passes
  it; a time it repeats (01:30 in autumn) runs once, at the first.
- People who get the email are chosen from the team, and the list is checked
  against the team again at every send: a person removed from it, or who lost
  access to the project, gets nothing more.
"""

from __future__ import annotations

import datetime as dt
import logging
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    select,
    update,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.orm import Session as DbSession
from sqlalchemy.orm.exc import StaleDataError

from . import agents as agents_mod
from . import counting, emailauth, monitoring, timing
from . import db as m
from .deps import (
    ProjectCtx,
    csrf_guard,
    effective_role,
    get_db,
    owner_ctx,
    project_ctx,
    redirect,
    render,
    require_user,
    user_projects,
)

log = logging.getLogger(__name__)
router = APIRouter()

CADENCES = {"daily": "Every day", "weekly": "Every week"}
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
MAX_REPORTS = 20
MAX_NAME = 120
MIN_COMPARE = 10            # scored calls needed in each period to compare them
TOP_FAULTS = 5
LINKS_PER_FAULT = 5
CALL_SCAN_LIMIT = 50000
MAX_ATTEMPTS = 4
RETRY_MINUTES = (5, 15, 45)  # the wait after the 1st, 2nd and 3rd failed try
SEND_NOW_GAP_S = 60         # a second "Send now" within this long is not sent
CLAIM_MINUTES = 10          # a worker that claimed a send and died is retried after this
COMMON_ZONES = (
    "UTC", "America/New_York", "America/Chicago", "America/Denver", "America/Los_Angeles",
    "America/Sao_Paulo", "Europe/London", "Europe/Paris", "Europe/Berlin", "Africa/Johannesburg",
    "Asia/Dubai", "Asia/Kolkata", "Asia/Singapore", "Asia/Tokyo", "Australia/Sydney",
    "Pacific/Auckland")
MAIL_HELP = ("Email is not set up on this server. Set HOTATO_SMTP_HOST and HOTATO_SMTP_FROM "
             "(and HOTATO_SMTP_USER and HOTATO_SMTP_PASSWORD if the mail server asks for a "
             "login), then restart it. Until then a report can go to Slack only.")


# ------------------------------------------------------------------- tables

class Report(m.Base):
    """One scheduled report of a project. ``agent_ids`` empty = every agent;
    ``recipients`` = user ids chosen from the team, empty = the whole team;
    ``slack_enc`` the Vault-encrypted Slack webhook address (as the alert
    destinations keep theirs); ``last_period_end`` the newest period already
    handed to the sender, so a new or resumed report starts at the next one."""
    __tablename__ = "scheduled_reports"
    id: Mapped[str] = m._pk()
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"),
                                            index=True)
    name: Mapped[str] = mapped_column(String(MAX_NAME))
    cadence: Mapped[str] = mapped_column(String(8), default="daily")
    weekday: Mapped[int] = mapped_column(Integer, default=0)       # Monday = 0, weekly only
    hour: Mapped[int] = mapped_column(Integer, default=9)
    tz: Mapped[str] = mapped_column(String(64), default="UTC")
    agent_ids: Mapped[Any] = mapped_column(JSON, default=list)
    email_on: Mapped[bool] = mapped_column(Boolean, default=True)
    recipients: Mapped[Any] = mapped_column(JSON, default=list)
    slack_enc: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    paused: Mapped[bool] = mapped_column(Boolean, default=False)
    last_period_end: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)
    last_manual_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)
    created_by: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=m.utcnow)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime, default=m.utcnow)


class ReportDelivery(m.Base):
    """One send of a report. ``kind`` scheduled | manual. The unique key is what
    keeps a scheduled period from going out twice. ``status``: pending (to send,
    or to try again at ``next_attempt_at``) | sent | failed | skipped.
    ``emailed``: the addresses already reached; ``slack_done``: Slack took it."""
    __tablename__ = "report_deliveries"
    __table_args__ = (UniqueConstraint("report_id", "period_end", "kind"),
                      Index("ix_report_deliveries_due", "status", "next_attempt_at"))
    id: Mapped[str] = m._pk()
    report_id: Mapped[str] = mapped_column(ForeignKey("scheduled_reports.id", ondelete="CASCADE"),
                                           index=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(10), default="scheduled")
    period_start: Mapped[dt.datetime] = mapped_column(DateTime)
    period_end: Mapped[dt.datetime] = mapped_column(DateTime)
    status: Mapped[str] = mapped_column(String(10), default="pending")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)
    emailed: Mapped[Any] = mapped_column(JSON, default=list)
    slack_done: Mapped[bool] = mapped_column(Boolean, default=False)
    last_error: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=m.utcnow)
    sent_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)


# --------------------------------------------------------------------- time

def zone(name: str) -> dt.tzinfo:
    if name.upper() in ("UTC", "ETC/UTC", "GMT"):
        return dt.timezone.utc
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        raise ValueError(f"{name[:60]!r} is not a time zone name such as Europe/London") from None


def _check_zone(rep: Report) -> None:
    try:
        zone(rep.tz)
    except ValueError as exc:
        raise HTTPException(400, f"Time zone unavailable: {rep.tz}") from exc


def occurrence(rep: Report, day: dt.date) -> dt.datetime:
    """The moment (naive UTC) the report's time of day falls on ``day`` in its zone."""
    local = dt.datetime(day.year, day.month, day.day, rep.hour, tzinfo=zone(rep.tz))
    return local.astimezone(dt.timezone.utc).replace(tzinfo=None)


def _step(rep: Report) -> int:
    return 7 if rep.cadence == "weekly" else 1


def latest_end(rep: Report, now: dt.datetime) -> Tuple[dt.date, dt.datetime]:
    """(local date, UTC moment) of the newest scheduled time at or before ``now``."""
    aware = now.replace(tzinfo=dt.timezone.utc).astimezone(zone(rep.tz))
    day = aware.date() + dt.timedelta(days=1)
    for _ in range(10):
        day -= dt.timedelta(days=1)
        if rep.cadence == "weekly" and day.weekday() != rep.weekday:
            continue
        at = occurrence(rep, day)
        if at <= now:
            return day, at
    raise RuntimeError("no schedule time found")  # unreachable: a week always has one


def period_of(rep: Report, now: dt.datetime) -> Tuple[dt.datetime, dt.datetime, dt.datetime]:
    """(start of the period before, start, end) of the newest finished period.
    Tiled on local dates, so a 23 or 25 hour day (clock change) leaves no gap."""
    day, end = latest_end(rep, now)
    step = dt.timedelta(days=_step(rep))
    return occurrence(rep, day - 2 * step), occurrence(rep, day - step), end


def local_label(t: dt.datetime, tz: str) -> str:
    return (t.replace(tzinfo=dt.timezone.utc).astimezone(zone(tz))
            .strftime("%a %d %b %Y %H:%M"))


# ------------------------------------------------------------------ content

def period_calls(db: DbSession, pid: str, agents: List[str], a: dt.datetime, b: dt.datetime):
    """The judged calls of the period (counting.Row), newest first. THE one
    place that decides what a call counts as: the report and the list behind
    each of its numbers both read it, and so does the issues page."""
    yield from counting.rows(db, pid, start=a, end=b, agents=agents, limit=CALL_SCAN_LIMIT)


def _stats(db: DbSession, pid: str, agents: List[str], a: dt.datetime, b: dt.datetime) -> dict:
    tally = counting.Tally()
    faults: Dict[str, Dict[str, Any]] = {f: {"examples": []} for f in timing.FAULTS}
    unmeasured_examples: List[Tuple[str, str]] = []
    for row in period_calls(db, pid, agents, a, b):
        tally.add(row)
        if len(row.measured) < len(timing.FAULTS) and len(unmeasured_examples) < LINKS_PER_FAULT:
            unmeasured_examples.append((row.pk, row.call_id))
        for f in row.found:
            if len(faults[f]["examples"]) < LINKS_PER_FAULT:
                faults[f]["examples"].append((row.pk, row.call_id))
    return {"tally": tally, "faults": faults, "unmeasured_examples": unmeasured_examples}


def list_calls(db: DbSession, pid: str, agents: List[str], a: dt.datetime, b: dt.datetime,
               kind: str):
    """The calls behind one number: kind is a fault name, ``unmeasured`` (a
    call that could not measure every fault; ``unscored`` is the old name) or
    ``all``."""
    fault = {v: k for k, v in timing.FAULT_KEYS.items()}.get(kind)
    for row in period_calls(db, pid, agents, a, b):
        if (kind == "all" or (kind in ("unmeasured", "unscored")
                              and len(row.measured) < len(timing.FAULTS))
                or (fault and fault in row.found)):
            yield row


def _pct(n: int, of: int) -> str:
    return f"{100 * n / of:.0f}%" if of else "-"


def build(db: DbSession, rep: Report, project: m.Project, now: dt.datetime,
          base_url: str = "") -> Dict[str, Any]:
    """The report for the newest finished period at ``now``, as data. Every
    figure is counted from the stored calls; no text is generated."""
    prev_start, start, end = period_of(rep, now)
    agents = list(rep.agent_ids or [])
    cur = _stats(db, project.id, agents, start, end)
    prev = _stats(db, project.id, agents, prev_start, start)
    ct, pt = cur["tally"], prev["tally"]
    base = f"{base_url}/p/{project.id}"
    span = f"start={start:%Y-%m-%dT%H:%M:%S}&end={end:%Y-%m-%dT%H:%M:%S}"

    def list_link(kind: str) -> str:
        return f"{base}/reports/{rep.id}/calls?kind={quote(kind)}&{span}"

    def call_link(pk: str) -> str:
        return f"{base}/calls/{pk}"

    def comparable(f: str) -> bool:
        return ct.can[f] >= MIN_COMPARE and pt.can[f] >= MIN_COMPARE

    can_compare = ct.calls >= MIN_COMPARE and pt.calls >= MIN_COMPARE
    rows = []
    for f in sorted(timing.FAULTS, key=lambda k: (-ct.found[k], k)):
        n = ct.found[f]
        if not n:
            continue
        pn = pt.found[f]
        row = {"fault": f, "calls": n, "of": ct.can[f], "pct": _pct(n, ct.can[f]),
               "before_calls": pn, "before_of": pt.can[f],
               "before_pct": _pct(pn, pt.can[f]),
               "links": [(call_id, call_link(pk)) for pk, call_id in cur["faults"][f]["examples"]],
               "name": timing.fault_words(f), "list_link": list_link(timing.FAULT_KEYS[f]),
               "change": None}
        if comparable(f):
            d = 100 * n / ct.can[f] - 100 * pn / pt.can[f]
            row["change"] = "up" if d >= 1 else "down" if d <= -1 else "same"
            row["change_points"] = round(abs(d))
        rows.append(row)
    gone = [f for f in timing.FAULTS if comparable(f) and not ct.found[f] and pt.found[f]]
    return {
        "name": rep.name, "project": project.name, "cadence": rep.cadence,
        "start": start, "end": end, "tz": rep.tz,
        "label": f"{local_label(start, rep.tz)} to {local_label(end, rep.tz)} ({rep.tz})",
        "agents": agents, "total": ct.calls, "unreadable": ct.unreadable,
        "measured": [{"fault": f, "name": timing.fault_words(f), "found": ct.found[f],
                      "can": ct.can[f], "text": counting.of_text(ct.found[f], ct.can[f])}
                     for f in timing.FAULTS],
        "not_measured": [{"fault": g["fault"], "name": timing.fault_words(g["fault"]),
                          "calls": g["calls"]} for g in counting.gaps(ct)],
        "unmeasured_links": [(c, call_link(pk)) for pk, c in cur["unmeasured_examples"]],
        "unmeasured_list": list_link("unmeasured"),
        "faults": rows[:TOP_FAULTS], "more_faults": max(0, len(rows) - TOP_FAULTS),
        "gone": [timing.fault_words(f) for f in gone],
        "before": {"total": pt.calls},
        "can_compare": can_compare, "min_compare": MIN_COMPARE,
        "calls_link": list_link("all"),
    }


def render_text(d: Dict[str, Any], links: bool = True) -> str:
    """The report as plain text: the email body and the Slack message. With
    ``links`` False (the server has no public address, so a link would be a
    path nobody can open) every link is left out."""
    out = [f"{d['name']}", d["label"],
           "Agents: " + (", ".join(d["agents"]) if d["agents"] else "all"), ""]
    if not d["total"]:
        out.append("No calls came in during this period.")
        return "\n".join(out)
    out.append(f"Calls: {d['total']}")
    if d["unreadable"]:
        out.append(f"Calls whose recording could not be read: {d['unreadable']}")
    out.append("")
    if not d["faults"]:
        out.append(f"No faults were found in the {d['total']} calls.")
    else:
        out.append("Main faults (calls with the fault, out of calls where it can be measured):")
        for r in d["faults"]:
            line = f"- {r['name']}: {counting.of_text(r['calls'], r['of'])} ({r['pct']})"
            if r["change"] == "up":
                line += f", up {r['change_points']} points from {r['before_pct']}"
            elif r["change"] == "down":
                line += f", down {r['change_points']} points from {r['before_pct']}"
            elif r["change"] == "same":
                line += f", about the same as before ({r['before_pct']})"
            out.append(line)
            if links:
                out.append(f"  all of them: {r['list_link']}")
                out += [f"  {c}: {u}" for c, u in r["links"]]
        if d["more_faults"]:
            out.append(f"- and {d['more_faults']} more kind(s) of fault"
                       + (f": {d['calls_link']}" if links else ""))
    if d["not_measured"]:
        out.append("")
        out.append("Not measured, so not counted as clean:")
        for g in d["not_measured"]:
            out.append(f"- {g['name']}: {counting.unmeasured_text(g['calls'])}"
                       if g["calls"] != d["total"] else f"- {g['name']}: not measured")
        if links and d["unmeasured_links"]:
            out.append(f"  all of them: {d['unmeasured_list']}")
            out += [f"  {c}: {u}" for c, u in d["unmeasured_links"]]
    out.append("")
    if d["can_compare"]:
        out.append(f"Against the period before: {d['before']['total']} calls then, "
                   f"{d['total']} now.")
        if d["gone"]:
            out.append("No longer seen: " + ", ".join(d["gone"]) + ".")
    else:
        out.append(f"Too few calls to compare with the period before: {d['total']} now, "
                   f"{d['before']['total']} then. At least {d['min_compare']} calls "
                   "are needed in each period.")
    if links:
        out += ["", f"All calls of the period: {d['calls_link']}"]
    return "\n".join(out)


def subject_of(d: Dict[str, Any]) -> str:
    word = "Weekly" if d["cadence"] == "weekly" else "Daily"
    return " ".join(f"{word} report: {d['project']}: {d['name']}".split())[:200]


# ---------------------------------------------------------------- recipients

def team_members(db: DbSession, project: m.Project) -> List[Tuple[m.User, str]]:
    """(user, effective role) of everyone who can open the project now."""
    rows = db.execute(select(m.User, m.Membership.role)
                      .join(m.Membership, m.Membership.user_id == m.User.id)
                      .where(m.Membership.org_id == project.org_id)
                      .order_by(m.User.email)).all()
    out = []
    for u, role in rows:
        eff = effective_role(db, project.id, u.id, role)
        if eff != "none":
            out.append((u, eff))
    return out


def recipient_emails(db: DbSession, rep: Report, project: m.Project) -> List[str]:
    """The addresses the email goes to NOW: the chosen people (or the whole team)
    who are still on the team with access to the project."""
    chosen = set(rep.recipients or [])
    return [u.email for u, _ in team_members(db, project) if not chosen or u.id in chosen]


def mail_ready(settings) -> bool:
    return bool(settings.mail_outbox) or monitoring.smtp_ready()


def slack_url(vault, rep: Report) -> Optional[str]:
    return vault.decrypt(rep.slack_enc) if rep.slack_enc else None


# ------------------------------------------------------------------ sending

def _post_slack(settings, url: str, text: str, poster: Optional[Callable] = None) -> Optional[str]:
    """None when Slack took the message, else a short reason. The address is
    checked the way alert webhooks are: a private or loopback host is refused
    unless the server allows private targets."""
    from .. import notify
    try:
        notify.validate_notify_url(url)
    except ValueError:
        return "the Slack address is not an http or https address"
    if not settings.private_targets and not monitoring.public_url_ok(url):
        return "this server does not send to loopback or private-network hosts"
    # Slack reads <!channel>, <@user> and <link> in a message; a name is only text
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    if poster is not None:
        return None if poster(url, {"text": text}) else "Slack did not accept the message"
    why = notify.deliver_notification(url, {"text": text},
                                      public_only=not settings.private_targets)
    return None if why is None else f"Slack: {why}"[:300]


def _save(db: DbSession) -> bool:
    """Commit; False when the delivery or its report was deleted meanwhile."""
    try:
        db.commit()
        return True
    except (StaleDataError, IntegrityError):
        db.rollback()
        return False


def deliver(state, delivery_id: str, now: Optional[dt.datetime] = None, *,
            poster: Optional[Callable] = None) -> str:
    """Send one claimed delivery and record the outcome. Returns its status.
    Each address is written down as reached right after its own send, so a
    crash part-way never mails the same people again. A report deleted during
    the send ends the send quietly (status ``gone``)."""
    now = now or m.utcnow()
    settings = state.settings
    with state.sessions() as db:
        dv = db.get(ReportDelivery, delivery_id)
        rep = db.get(Report, dv.report_id) if dv else None
        project = db.get(m.Project, dv.project_id) if dv else None
        if dv is None or rep is None or project is None:
            return "gone"
        org = db.get(m.Org, project.org_id)
        if org is None or org.delete_after or project.delete_after:
            dv.status, dv.last_error = "skipped", "deletion scheduled"
            return dv.status if _save(db) else "gone"
        if dv.kind == "scheduled" and rep.paused:
            dv.status, dv.last_error = "skipped", "the report was paused"
            return dv.status if _save(db) else "gone"
        d = build(db, rep, project, dv.period_end if dv.kind == "scheduled" else now,
                  settings.public_url)
        text, subject = render_text(d, links=bool(settings.public_url)), subject_of(d)
        errors: List[str] = []
        done = set(dv.emailed or [])

        def still_there() -> bool:
            return db.scalar(select(Report.id).where(Report.id == rep.id)) is not None

        if rep.email_on:
            if not mail_ready(settings):
                errors.append("email is not set up on this server")
            else:
                for addr in recipient_emails(db, rep, project):
                    if addr in done:
                        continue
                    if not still_there():
                        return "gone"
                    if emailauth.send(settings, addr, subject, text):
                        done.add(addr)
                        dv.emailed = sorted(done)
                        if not _save(db):
                            return "gone"
                    else:
                        errors.append("the mail server did not take a message")
        if rep.slack_enc and not dv.slack_done:
            if not still_there():
                return "gone"
            why = _post_slack(settings, slack_url(state.vault, rep) or "", text, poster)
            if why:
                errors.append(why)
            else:
                dv.slack_done = True
                if not _save(db):
                    return "gone"
        if not errors:
            dv.status, dv.last_error, dv.sent_at = "sent", None, now
            dv.next_attempt_at = None
        else:
            _record_failure(dv, now, "; ".join(dict.fromkeys(errors)))
        return dv.status if _save(db) else "gone"


def _record_failure(dv: ReportDelivery, now: dt.datetime, reason: str) -> None:
    dv.last_error = reason[:500]
    if dv.kind == "manual" or dv.attempts >= MAX_ATTEMPTS:
        dv.status, dv.next_attempt_at = "failed", None
    else:
        wait = RETRY_MINUTES[min(dv.attempts, len(RETRY_MINUTES)) - 1]
        dv.status = "pending"
        dv.next_attempt_at = now + dt.timedelta(minutes=wait)


def _try_delivery(state, did: str, now: dt.datetime, poster=None) -> str:
    try:
        return deliver(state, did, now, poster=poster)
    except Exception as exc:  # noqa: BLE001 - one report never stops the others
        log.exception("report delivery %s failed", did)
        # deliver's session may have rolled back. Preserve any recipients
        # already committed and don't overwrite a newer worker's claim.
        with state.sessions() as db:
            dv = db.get(ReportDelivery, did, with_for_update=True)
            if not dv or dv.status != "pending" or dv.next_attempt_at != now + dt.timedelta(minutes=CLAIM_MINUTES):
                return "gone"
            _record_failure(dv, now, f"Delivery failed ({type(exc).__name__}); check the worker log")
            return dv.status if _save(db) else "gone"


def _claim(db: DbSession, delivery_id: str, now: dt.datetime) -> bool:
    """Take a delivery for this worker: moving its next try forward is the claim,
    so two workers never send the same one."""
    n = db.execute(update(ReportDelivery)
                   .where(ReportDelivery.id == delivery_id, ReportDelivery.status == "pending",
                          ReportDelivery.attempts < MAX_ATTEMPTS,
                          ReportDelivery.next_attempt_at <= now)
                   .values(next_attempt_at=now + dt.timedelta(minutes=CLAIM_MINUTES),
                           attempts=ReportDelivery.attempts + 1)
                   .execution_options(synchronize_session=False)).rowcount
    db.commit()
    return n == 1


def queue_due(db: DbSession, now: dt.datetime) -> int:
    """Insert the delivery of every report whose newest period has not been
    handed to the sender. Returns how many were queued; commits."""
    queued = 0
    for rep in db.scalars(select(Report).where(Report.paused.is_(False))).all():
        try:
            _day, end = latest_end(rep, now)
        except ValueError:     # a zone this server no longer knows
            log.error("Report %s: time zone %r unavailable; check the server time-zone database",
                      rep.id, rep.tz)
            continue
        if rep.last_period_end is not None and end <= rep.last_period_end:
            continue
        start = period_of(rep, now)[1]
        db.add(ReportDelivery(report_id=rep.id, project_id=rep.project_id, kind="scheduled",
                              period_start=start, period_end=end, status="pending",
                              next_attempt_at=now))
        try:
            db.flush()
            queued += 1
        except IntegrityError:        # another worker queued this period first
            db.rollback()
        else:
            db.execute(update(Report).where(Report.id == rep.id)
                       .where((Report.last_period_end.is_(None)) | (Report.last_period_end < end))
                       .values(last_period_end=end).execution_options(synchronize_session=False))
            db.commit()
    return queued


def run_due(state, now: Optional[dt.datetime] = None, *, limit: int = 50,
            poster: Optional[Callable] = None) -> Dict[str, int]:
    """The worker phase: queue what is due, then send what is waiting."""
    now = now or m.utcnow()
    with state.sessions() as db:
        queued = queue_due(db, now)
        # A worker can die after claiming its last attempt. Reap only expired
        # claims, before applying the batch limit to the remaining work.
        # Older manual sends had no lease. Give them a full claim interval too.
        abandoned = (ReportDelivery.next_attempt_at.is_(None) &
                     (ReportDelivery.created_at <= now - dt.timedelta(minutes=CLAIM_MINUTES)))
        final = (ReportDelivery.attempts >= MAX_ATTEMPTS) | (ReportDelivery.kind == "manual")
        failed = db.execute(update(ReportDelivery).where(
            ReportDelivery.status == "pending",
            abandoned | (final & (ReportDelivery.next_attempt_at <= now))
        ).values(status="failed", next_attempt_at=None,
                 last_error="Final delivery attempt interrupted; receipt unknown")).rowcount
        db.commit()
        ids = db.scalars(select(ReportDelivery.id)
                         .where(ReportDelivery.status == "pending",
                                ReportDelivery.kind == "scheduled",
                                ReportDelivery.attempts < MAX_ATTEMPTS,
                                ReportDelivery.next_attempt_at <= now)
                         .order_by(ReportDelivery.next_attempt_at).limit(limit)).all()
    sent = 0
    for did in ids:
        with state.sessions() as db:
            if not _claim(db, did, now):
                continue
        status = _try_delivery(state, did, now, poster)
        sent += status == "sent"
        failed += status == "failed"
    return {"queued": queued, "sent": sent, "failed": failed}


# --------------------------------------------------------------------- pages

def _check_name(name: str) -> str:
    name = " ".join(name.split())
    if not name:
        raise ValueError("Give the report a name.")
    return name[:MAX_NAME]


def _parse(form, db: DbSession, ctx: ProjectCtx, settings) -> Dict[str, Any]:
    """The fields of a new report from the form, or ValueError with a plain message."""
    get = lambda k: str(form.get(k) or "").strip()  # noqa: E731
    cadence = get("cadence")
    if cadence not in CADENCES:
        raise ValueError("Pick daily or weekly.")
    try:
        hour, weekday = int(get("hour") or "9"), int(get("weekday") or "0")
    except ValueError:
        raise ValueError("The hour and the day must be numbers.") from None
    if not 0 <= hour <= 23 or not 0 <= weekday <= 6:
        raise ValueError("The hour must be 0 to 23 and the day Monday to Sunday.")
    tz = get("tz") or "UTC"
    zone(tz)
    members = {u.id for u, _ in team_members(db, ctx.project)}
    recipients = [r for r in form.getlist("recipients") if r in members]
    if len(recipients) != len(form.getlist("recipients")):
        raise ValueError("A person you picked is not on this project's team.")
    known = set(db.scalars(select(m.Call.agent_id).where(
        m.Call.project_id == ctx.project.id, m.Call.agent_id.is_not(None)).distinct().limit(500)))
    agents = [a for a in form.getlist("agents")]
    if any(a not in known for a in agents):
        raise ValueError("An agent you picked has no calls in this project.")
    email_on = bool(get("email_on"))
    if email_on and not mail_ready(settings):
        raise ValueError(MAIL_HELP)
    url = get("slack_url")
    if url:
        from .. import notify
        try:
            notify.validate_notify_url(url)
        except ValueError:
            raise ValueError("The Slack address must be an http:// or https:// address.") from None
        if len(url) > 2000:
            raise ValueError("The Slack address is too long.")
        if not settings.private_targets and not monitoring.public_url_ok(
                url, resolver=lambda _h, _p: []):
            raise ValueError("This server does not send to loopback or private-network hosts.")
    if not email_on and not url:
        raise ValueError("Choose email, a Slack address, or both.")
    return {"name": _check_name(get("name")), "cadence": cadence, "hour": hour,
            "weekday": weekday, "tz": tz, "agent_ids": agents, "recipients": recipients,
            "email_on": email_on, "slack": url}


def _page(request: Request, ctx: ProjectCtx, user, db: DbSession, *, error=None, notice=None,
          values=None, status: int = 200):
    settings = request.app.state.settings
    reports = db.scalars(select(Report).where(Report.project_id == ctx.project.id)
                         .order_by(Report.created_at)).all()
    sends: Dict[str, List[ReportDelivery]] = {r.id: [] for r in reports}
    for dv in db.scalars(select(ReportDelivery).where(ReportDelivery.project_id == ctx.project.id)
                         .order_by(ReportDelivery.created_at.desc()).limit(200)):
        if dv.report_id in sends and len(sends[dv.report_id]) < 5:
            sends[dv.report_id].append(dv)
    from .. import errors as _errors
    now = m.utcnow()
    info = {}
    for r in reports:
        try:
            nxt = occurrence(r, latest_end(r, now)[0] + dt.timedelta(days=_step(r)))
            when = local_label(nxt, r.tz)
        except ValueError:
            when = None
        info[r.id] = {
            "slack_host": (_errors.sanitize_destination(slack_url(request.app.state.vault, r))
                           if r.slack_enc else None),
            "next": when,
            "people": len(recipient_emails(db, r, ctx.project)) if r.email_on else 0}
    team = team_members(db, ctx.project)
    agents = sorted(set(db.scalars(select(m.Call.agent_id).where(
        m.Call.project_id == ctx.project.id, m.Call.agent_id.is_not(None)).distinct().limit(500))))
    return render(
        request, "reports.html", status, agent_name=agents_mod.namer(request, db, ctx),
        user=user, ctx=ctx, project=ctx.project, org=ctx.org,
        section="reports", projects=user_projects(db, user), reports=reports, sends=sends,
        info=info, team=team, agents=agents, cadences=CADENCES, weekdays=WEEKDAYS,
        zones=COMMON_ZONES, mail_ready=mail_ready(settings), mail_help=MAIL_HELP,
        public_url=settings.public_url, error=error, notice=notice, max_attempts=MAX_ATTEMPTS,
        v=values or {"cadence": "daily", "hour": "9", "weekday": "0", "tz": "UTC",
                     "email_on": "1", "name": "", "agents": [], "recipients": []},
        at_limit=len(reports) >= MAX_REPORTS, max_reports=MAX_REPORTS,
        fmt_local=local_label)


def _report(db: DbSession, ctx: ProjectCtx, rid: str) -> Report:
    rep = db.scalar(select(Report).where(Report.id == rid, Report.project_id == ctx.project.id))
    if rep is None:
        raise HTTPException(404, "not found")
    return rep


@router.get("/p/{pid}/reports")
def reports_page(request: Request, ctx: ProjectCtx = Depends(project_ctx),
                 user=Depends(require_user), db: DbSession = Depends(get_db)):
    return _page(request, ctx, user, db, notice=request.query_params.get("notice", "")[:200])


@router.post("/p/{pid}/reports", dependencies=[Depends(csrf_guard)])
async def report_create(request: Request, ctx: ProjectCtx = Depends(owner_ctx),
                        user=Depends(require_user), db: DbSession = Depends(get_db)):
    form = await request.form()
    values = {k: str(form.get(k) or "") for k in
              ("name", "cadence", "hour", "weekday", "tz", "email_on")}
    values["agents"], values["recipients"] = form.getlist("agents"), form.getlist("recipients")
    n = len(db.scalars(select(Report.id).where(Report.project_id == ctx.project.id)).all())
    try:
        if n >= MAX_REPORTS:
            raise ValueError(f"A project can have {MAX_REPORTS} reports. Delete one first.")
        f = _parse(form, db, ctx, request.app.state.settings)
    except ValueError as exc:
        return _page(request, ctx, user, db, error=str(exc), values=values, status=400)
    rep = Report(project_id=ctx.project.id, name=f["name"], cadence=f["cadence"],
                 weekday=f["weekday"], hour=f["hour"], tz=f["tz"], agent_ids=f["agent_ids"],
                 recipients=f["recipients"], email_on=f["email_on"], created_by=user.id,
                 slack_enc=request.app.state.vault.encrypt(f["slack"]) if f["slack"] else None)
    rep.last_period_end = latest_end(rep, m.utcnow())[1]    # the first send is the next period
    db.add(rep)
    db.commit()
    return redirect(f"/p/{ctx.project.id}/reports?notice=created")


@router.get("/p/{pid}/reports/{rid}/preview")
def report_preview(rid: str, request: Request, ctx: ProjectCtx = Depends(project_ctx),
                   user=Depends(require_user), db: DbSession = Depends(get_db)):
    rep = _report(db, ctx, rid)
    _check_zone(rep)
    d = build(db, rep, ctx.project, m.utcnow(), request.app.state.settings.public_url)
    recipients = recipient_emails(db, rep, ctx.project) if rep.email_on else []
    return render(request, "reports.html", user=user, ctx=ctx, project=ctx.project, org=ctx.org,
                  agent_name=agents_mod.namer(request, db, ctx), section="reports",
                  projects=user_projects(db, user), preview=d, report=rep,
                  text=render_text(d, links=bool(request.app.state.settings.public_url)),
                  subject=subject_of(d),
                  # the people are named to owners only; others see how many
                  to=recipients if ctx.is_owner else [], to_count=len(recipients),
                  has_slack=bool(rep.slack_enc),
                  public_url=request.app.state.settings.public_url)


_LIST_MAX = 300
_MAX_SPAN = dt.timedelta(days=32)


def _when(value: str) -> dt.datetime:
    try:
        return dt.datetime.strptime(value, "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        raise HTTPException(404, "not found") from None


@router.get("/p/{pid}/reports/{rid}/calls")
def report_calls(rid: str, request: Request, kind: str = "all", start: str = "", end: str = "",
                 ctx: ProjectCtx = Depends(project_ctx), user=Depends(require_user),
                 db: DbSession = Depends(get_db)):
    """The calls behind one number of a report, for the period in the address:
    the same counting as the report, so it opens the same calls on any later day."""
    rep = _report(db, ctx, rid)
    _check_zone(rep)
    a, b = _when(start), _when(end)
    names = {timing.FAULT_KEYS[f]: timing.fault_words(f) for f in timing.FAULTS}
    names.update({"all": "All calls", "unmeasured": "Calls where a fault could not be measured"})
    kind = "unmeasured" if kind == "unscored" else kind
    if kind not in names or not a < b <= a + _MAX_SPAN:
        raise HTTPException(404, "not found")
    rows = []
    total = 0
    for row in list_calls(db, ctx.project.id, list(rep.agent_ids or []), a, b, kind):
        total += 1
        if len(rows) < _LIST_MAX:
            rows.append({"pk": row.pk, "call_id": row.call_id, "ts": row.ts,
                         "unmeasured": [timing.fault_words(f) for f in timing.FAULTS
                                        if f not in row.measured],
                         "unreadable": row.unreadable,
                         "faults": [timing.fault_words(f) for f in sorted(row.found)]})
    return render(request, "reports.html", user=user, ctx=ctx, project=ctx.project, org=ctx.org,
                  agent_name=agents_mod.namer(request, db, ctx), section="reports",
                  projects=user_projects(db, user), report=rep,
                  call_list=rows, call_total=total, list_title=names[kind],
                  list_label=f"{local_label(a, rep.tz)} to {local_label(b, rep.tz)} ({rep.tz})",
                  list_max=_LIST_MAX)


@router.post("/p/{pid}/reports/{rid}/send", dependencies=[Depends(csrf_guard)])
def report_send(rid: str, request: Request, ctx: ProjectCtx = Depends(owner_ctx),
                user=Depends(require_user), db: DbSession = Depends(get_db)):
    rep = _report(db, ctx, rid)
    _check_zone(rep)
    now = m.utcnow()
    start = period_of(rep, now)[1]
    # one press wins: moving last_manual_at is the claim, so two presses (or two
    # tabs) within a minute send once
    won = db.execute(update(Report).where(
        Report.id == rep.id,
        (Report.last_manual_at.is_(None))
        | (Report.last_manual_at <= now - dt.timedelta(seconds=SEND_NOW_GAP_S)))
        .values(last_manual_at=now).execution_options(synchronize_session=False)).rowcount
    db.commit()
    if won != 1:
        return redirect(f"/p/{ctx.project.id}/reports?notice=justsent")
    dv = ReportDelivery(report_id=rep.id, project_id=ctx.project.id, kind="manual",
                        period_start=start, period_end=now, status="pending", attempts=1,
                        next_attempt_at=now + dt.timedelta(minutes=CLAIM_MINUTES))
    db.add(dv)
    db.commit()
    status = _try_delivery(request.app.state, dv.id, now)
    return redirect(f"/p/{ctx.project.id}/reports?notice={'sent' if status == 'sent' else 'failed'}")


@router.post("/p/{pid}/reports/{rid}/pause", dependencies=[Depends(csrf_guard)])
def report_pause(rid: str, ctx: ProjectCtx = Depends(owner_ctx), user=Depends(require_user),
                 db: DbSession = Depends(get_db)):
    rep = _report(db, ctx, rid)
    rep.paused = not rep.paused
    if not rep.paused:      # resuming starts at the next period; the missed ones are not sent
        _check_zone(rep)
        rep.last_period_end = latest_end(rep, m.utcnow())[1]
    rep.updated_at = m.utcnow()
    db.commit()
    return redirect(f"/p/{ctx.project.id}/reports?notice={'paused' if rep.paused else 'resumed'}")


@router.post("/p/{pid}/reports/{rid}/delete", dependencies=[Depends(csrf_guard)])
def report_delete(rid: str, ctx: ProjectCtx = Depends(owner_ctx), user=Depends(require_user),
                  db: DbSession = Depends(get_db)):
    rep = _report(db, ctx, rid)
    db.delete(rep)
    db.commit()
    return redirect(f"/p/{ctx.project.id}/reports?notice=deleted")

