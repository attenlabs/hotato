"""SQLAlchemy 2 models. Every tenant-owned row hangs off a Project, which hangs
off an Organisation; queries reach data only through ``access`` helpers that
join the caller's membership."""

from __future__ import annotations

import datetime as dt
from typing import Any, Optional

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    event,
    inspect,
    text,
)
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker
from sqlalchemy.pool import StaticPool

from .plans import LEGACY_PLAN
from .security import new_id


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


class Base(DeclarativeBase):
    pass


def _pk() -> Mapped[str]:
    return mapped_column(String(32), primary_key=True, default=new_id)


class User(Base):
    __tablename__ = "users"
    id: Mapped[str] = _pk()
    email: Mapped[str] = mapped_column(String(320), unique=True, index=True)
    pw_hash: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    # Password lockout (web.login): consecutive failures and the lock they set.
    failed_logins: Mapped[int] = mapped_column(Integer, default=0)
    locked_until: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)
    password_changed_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)


class Org(Base):
    __tablename__ = "orgs"
    id: Mapped[str] = _pk()
    name: Mapped[str] = mapped_column(String(200))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    # Set when an owner asks to delete the workspace: access stops now, the
    # daily job (access.purge_deletions) removes everything after this time.
    delete_after: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)


class Membership(Base):
    __tablename__ = "memberships"
    __table_args__ = (UniqueConstraint("org_id", "user_id"),)
    id: Mapped[str] = _pk()
    org_id: Mapped[str] = mapped_column(ForeignKey("orgs.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    # owner | member | viewer (read-only) | auditor (read-only plus the audit log)
    role: Mapped[str] = mapped_column(String(10))


class Invite(Base):
    __tablename__ = "invites"
    id: Mapped[str] = _pk()
    org_id: Mapped[str] = mapped_column(ForeignKey("orgs.id", ondelete="CASCADE"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    role: Mapped[str] = mapped_column(String(10))
    created_by: Mapped[str] = mapped_column(String(32))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    expires_at: Mapped[dt.datetime] = mapped_column(DateTime)
    used_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)


class Session(Base):
    __tablename__ = "sessions"
    id_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    expires_at: Mapped[dt.datetime] = mapped_column(DateTime)
    # Idle timeout, session list and SSO re-validation (deps.session_row).
    last_seen_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)
    ip: Mapped[str] = mapped_column(String(45), default="")
    user_agent: Mapped[str] = mapped_column(String(200), default="")
    method: Mapped[str] = mapped_column(String(12), default="password")  # password|email|sso|...
    mfa: Mapped[bool] = mapped_column(Boolean, default=False)   # a second factor was checked
    sso_org_id: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    sso_checked_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)
    sso_refresh_enc: Mapped[Optional[str]] = mapped_column(Text, nullable=True)


class LoginAttempt(Base):
    __tablename__ = "login_attempts"
    id: Mapped[str] = _pk()
    key: Mapped[str] = mapped_column(String(80), index=True)
    at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow, index=True)


class Project(Base):
    __tablename__ = "projects"
    id: Mapped[str] = _pk()
    org_id: Mapped[str] = mapped_column(ForeignKey("orgs.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    delete_after: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)


class ApiToken(Base):
    __tablename__ = "api_tokens"
    id: Mapped[str] = _pk()
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(100))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    hint: Mapped[str] = mapped_column(String(16))  # first characters, for recognition
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    last_used_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)
    revoked_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)
    # deps.TOKEN_SCOPES, comma separated. Tokens made before scopes existed
    # keep what they could do then (ingest and read).
    scopes: Mapped[str] = mapped_column(String(200), default="ingest,read")
    expires_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)
    created_by: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    last_used_ip: Mapped[Optional[str]] = mapped_column(String(45), nullable=True)
    rotated_to: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)


class Connection(Base):
    __tablename__ = "connections"
    __table_args__ = (UniqueConstraint("project_id", "provider"),)
    id: Mapped[str] = _pk()
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    provider: Mapped[str] = mapped_column(String(20))  # vapi | retell
    secret_enc: Mapped[str] = mapped_column(Text)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    last_test_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)
    last_test_ok: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    last_test_detail: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)
    # Vapi's "server URL secret" (X-Vapi-Secret), Vault-encrypted; when set,
    # the end-of-call webhook must carry it.
    webhook_secret_enc: Mapped[Optional[str]] = mapped_column(Text, nullable=True)


class TestRun(Base):
    __test__ = False
    __tablename__ = "test_runs"
    __table_args__ = (UniqueConstraint("project_id", "run_id"),
                      Index("ix_test_runs_project_started", "project_id", "started_at"))
    id: Mapped[str] = _pk()
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    run_id: Mapped[str] = mapped_column(String(200))
    started_at: Mapped[dt.datetime] = mapped_column(DateTime)
    finished_at: Mapped[dt.datetime] = mapped_column(DateTime)
    agent_stack: Mapped[str] = mapped_column(String(100))
    agent_id: Mapped[str] = mapped_column(String(200))
    judge_provider: Mapped[str] = mapped_column(String(100))
    judge_model: Mapped[str] = mapped_column(String(200))
    n_cases: Mapped[int] = mapped_column(Integer)
    pass_rate: Mapped[float] = mapped_column(Float)
    n_pass_all: Mapped[int] = mapped_column(Integer)
    received_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class TestCaseRow(Base):
    __tablename__ = "test_cases"
    __table_args__ = (UniqueConstraint("test_run_pk", "case_id"),)
    id: Mapped[str] = _pk()
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    test_run_pk: Mapped[str] = mapped_column(ForeignKey("test_runs.id", ondelete="CASCADE"), index=True)
    case_id: Mapped[str] = mapped_column(String(200))
    name: Mapped[str] = mapped_column(String(300))
    persona: Mapped[str] = mapped_column(Text)
    goal: Mapped[str] = mapped_column(Text)
    repeats: Mapped[int] = mapped_column(Integer)
    passed: Mapped[int] = mapped_column(Integer)
    pass_rate: Mapped[float] = mapped_column(Float)
    pass_all: Mapped[bool] = mapped_column(Boolean)
    criteria: Mapped[Any] = mapped_column(JSON)
    runs: Mapped[Any] = mapped_column(JSON)


class SimRun(Base):
    """Execution state of a test run started from the console ("Run test"). The
    TestRun row it hangs off holds the summary the Tests pages already show; a
    pushed run has no SimRun row. ``status``: queued | running | done | failed."""
    __tablename__ = "sim_runs"
    test_run_pk: Mapped[str] = mapped_column(
        ForeignKey("test_runs.id", ondelete="CASCADE"), primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"),
                                            index=True)
    status: Mapped[str] = mapped_column(String(12), default="queued", index=True)
    target: Mapped[Any] = mapped_column(JSON)   # {"kind", "label", ...}; never a secret
    config: Mapped[Any] = mapped_column(JSON)   # personas, probes, count, max_duration_s
    created_by: Mapped[str] = mapped_column(String(32))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    started_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)
    seconds: Mapped[float] = mapped_column(Float, default=0.0)
    error: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)


class SimCase(Base):
    """One simulated call of a console run, 1:1 with its TestCaseRow. ``status``:
    queued | running | passed | failed | error | blocked (the plan had no minutes
    left when its turn came)."""
    __tablename__ = "sim_cases"
    __table_args__ = (Index("ix_sim_cases_run_seq", "test_run_pk", "seq"),)
    test_case_pk: Mapped[str] = mapped_column(
        ForeignKey("test_cases.id", ondelete="CASCADE"), primary_key=True)
    test_run_pk: Mapped[str] = mapped_column(ForeignKey("test_runs.id", ondelete="CASCADE"))
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"),
                                            index=True)
    seq: Mapped[int] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(10))       # persona | probe
    ref: Mapped[str] = mapped_column(String(200))       # persona id or probe id
    status: Mapped[str] = mapped_column(String(12), default="queued")
    seconds: Mapped[float] = mapped_column(Float, default=0.0)
    audio_path: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    metrics: Mapped[Any] = mapped_column(JSON, default=dict)
    timeline: Mapped[Any] = mapped_column(JSON, default=list)
    error: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    started_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)


class Call(Base):
    __tablename__ = "calls"
    __table_args__ = (UniqueConstraint("project_id", "call_id"),
                      Index("ix_calls_project_ts", "project_id", "ts"))
    id: Mapped[str] = _pk()
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    call_id: Mapped[str] = mapped_column(String(200))
    stack: Mapped[str] = mapped_column(String(100))
    agent_id: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    started_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)
    ts: Mapped[dt.datetime] = mapped_column(DateTime)  # started_at, else scored_at
    scored_at: Mapped[dt.datetime] = mapped_column(DateTime)
    duration_s: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    score: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    incidents: Mapped[Any] = mapped_column(JSON)
    alerts_fired: Mapped[Any] = mapped_column(JSON)
    report_path: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # The call's recording under the artifact root and its two-track timeline
    # (evidence.py: every scored call keeps both, under the workspace's retention;
    # the demo seed sets its own).
    audio_path: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    timeline: Mapped[Any] = mapped_column(JSON, nullable=True)
    # why a scored call has no recording, for the call page (evidence.py)
    evidence_note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    n_incidents: Mapped[int] = mapped_column(Integer, default=0)
    incident_types: Mapped[str] = mapped_column(Text, default=",")  # ",a,b," for filtering
    # When the reply-time backfill (timing.backfill) last looked at this call's
    # recording: measured, marked unmeasurable, or found missing. NULL = not yet,
    # so a periodic pass reads only new or changed calls (an index, not a scan of
    # every timeline). A new recording or timeline clears it (_recheck_timing).
    timing_checked_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True,
                                                                      index=True)


@event.listens_for(Call.audio_path, "set")
@event.listens_for(Call.timeline, "set")
def _recheck_timing(target, value, oldvalue, initiator):  # noqa: ANN001
    """A call whose recording or timeline changes is looked at again by the
    reply-time backfill."""
    target.timing_checked_at = None


class AlertEvent(Base):
    """One alert transition of a project's rules (monitoring.DbStore.append_alert):
    ``state`` FIRING (``delivered``: a destination took it) or RESOLVED, on the
    call ``call_id`` (``call_pk``: its row; the rows go with the call). The alert
    log and the fired count read these; a new table, so create_all adds it."""
    __tablename__ = "alert_events"
    __table_args__ = (Index("ix_alert_events_project_at", "project_id", "at"),)
    id: Mapped[str] = _pk()
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    state: Mapped[str] = mapped_column(String(10))
    rule_id: Mapped[str] = mapped_column(String(200))
    agent_id: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    call_id: Mapped[str] = mapped_column(String(200))
    call_pk: Mapped[Optional[str]] = mapped_column(
        ForeignKey("calls.id", ondelete="CASCADE"), nullable=True, index=True)
    delivered: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    detail: Mapped[str] = mapped_column(String(500), default="")


class PendingEvidence(Base):
    """A kept recording the artifact bucket refused (evidence.publish_recording):
    its bytes wait here, so any instance or the worker uploads it on the
    project's next monitor run (evidence.retry_uploads) and deletes the row. A
    new table, so create_all adds it."""
    __tablename__ = "pending_evidence"
    id: Mapped[str] = _pk()
    project_id: Mapped[str] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    call_pk: Mapped[str] = mapped_column(ForeignKey("calls.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(300))   # the path under the artifact root
    size: Mapped[int] = mapped_column(Integer)
    data: Mapped[bytes] = mapped_column(LargeBinary, deferred=True)
    created: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class ProjectRules(Base):
    __tablename__ = "project_rules"
    project_id: Mapped[str] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True)
    rules: Mapped[Any] = mapped_column(JSON)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    updated_by: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)


class ProjectMonitor(Base):
    """The scheduled production monitor of one project (monitoring.py) and its
    alert destinations. ``schedule``: schemas.MONITOR_SCHEDULES. ``cursor`` is the
    newest call creation time (epoch seconds) already pulled; ``state`` holds the
    fetch retry queue and per-rule alert state. ``destinations_enc`` is the
    Vault-encrypted JSON of schemas.validate_destinations."""
    __tablename__ = "project_monitors"
    project_id: Mapped[str] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True)
    schedule: Mapped[str] = mapped_column(String(10), default="off", index=True)
    provider: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    cursor: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    state: Mapped[Any] = mapped_column(JSON, default=dict)
    destinations_enc: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    next_run_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)
    last_run_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)
    last_status: Mapped[Optional[str]] = mapped_column(String(12), nullable=True)
    last_calls: Mapped[int] = mapped_column(Integer, default=0)
    last_alerts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    limit_notice: Mapped[Optional[str]] = mapped_column(String(7), nullable=True)  # "YYYY-MM"
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    updated_by: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)


class OrgBilling(Base):
    """Hosted billing state of one organisation. Self-hosted installs never write
    a row, so nothing below applies to them. A row comes from the operator API, or
    from self-serve signup when plans are on (HOTATO_CLOUD_PLANS)."""
    __tablename__ = "org_billing"
    org_id: Mapped[str] = mapped_column(
        ForeignKey("orgs.id", ondelete="CASCADE"), primary_key=True)
    # Stripe subscription id; a self-serve org with no subscription yet holds
    # SELF_SERVE_PREFIX + org id until POST /api/admin/v1/orgs/{id}/plan links one.
    external_id: Mapped[str] = mapped_column(String(200), unique=True)
    customer_id: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    status: Mapped[str] = mapped_column(String(20), default="active")  # active | suspended
    # plans.PLANS key. Added after the table shipped: ensure_schema adds it to an
    # existing database (rows already there get plans.LEGACY_PLAN).
    plan: Mapped[str] = mapped_column(String(20), default="free", server_default="free")
    period_start: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)
    period_end: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class CallUsage(Base):
    """One row the first time a call reaches an organisation: what usage counts.
    Re-sending a call updates the Call row and never adds a second usage row."""
    __tablename__ = "call_usage"
    __table_args__ = (UniqueConstraint("project_id", "call_id"),
                      Index("ix_call_usage_org_seen", "org_id", "first_seen_at"))
    id: Mapped[str] = _pk()
    org_id: Mapped[str] = mapped_column(ForeignKey("orgs.id", ondelete="CASCADE"))
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    call_id: Mapped[str] = mapped_column(String(200))
    first_seen_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class SimUsage(Base):
    """Simulated-call seconds of one test run, recorded the first time the run
    reaches an organisation (``first_seen_at`` places it in a usage period).
    Re-sending the run updates ``seconds`` and never adds a second row."""
    __tablename__ = "sim_usage"
    __table_args__ = (UniqueConstraint("project_id", "run_id"),
                      Index("ix_sim_usage_org_seen", "org_id", "first_seen_at"))
    id: Mapped[str] = _pk()
    org_id: Mapped[str] = mapped_column(ForeignKey("orgs.id", ondelete="CASCADE"))
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    run_id: Mapped[str] = mapped_column(String(200))
    seconds: Mapped[float] = mapped_column(Float, default=0.0)
    first_seen_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


# --------------------------------------------- scenarios, evaluators, review

class Scenario(Base):
    """One saved test scenario of a project: the fields of a ``hotato test run``
    case file (sim_test.parse_case), so YAML export and import round-trip with
    the CLI. ``kind``: scenario | redteam. ``persona_ref`` names the shipped
    persona or red-team probe whose scripted caller the console drives; None
    means a custom persona, whose goal lines are the caller's script."""
    __tablename__ = "scenarios"
    __table_args__ = (UniqueConstraint("project_id", "name"),)
    id: Mapped[str] = _pk()
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"),
                                            index=True)
    kind: Mapped[str] = mapped_column(String(10), default="scenario")
    name: Mapped[str] = mapped_column(String(200))
    persona_ref: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    persona: Mapped[str] = mapped_column(Text)
    goal: Mapped[str] = mapped_column(Text)
    success_criteria: Mapped[Any] = mapped_column(JSON, default=list)   # expected outcome
    forbidden: Mapped[Any] = mapped_column(JSON, default=list)
    expected_tool_calls: Mapped[Any] = mapped_column(JSON, default=list)
    max_turns: Mapped[int] = mapped_column(Integer, default=12)
    repeat: Mapped[int] = mapped_column(Integer, default=1)
    variables: Mapped[Any] = mapped_column(JSON, default=dict)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    updated_by: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)


class ScenarioSchedule(Base):
    """A project's scheduled scenario run (simrun.queue_due_schedules):
    ``cadence`` is simrun.SCENARIO_CADENCES; ``target`` the run target (never a
    secret); ``scenario_ids`` the scenarios each run holds."""
    __tablename__ = "scenario_schedules"
    project_id: Mapped[str] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True)
    cadence: Mapped[str] = mapped_column(String(10), default="off", index=True)
    target: Mapped[Any] = mapped_column(JSON, default=dict)
    scenario_ids: Mapped[Any] = mapped_column(JSON, default=list)
    max_duration_s: Mapped[int] = mapped_column(Integer, default=180)
    next_run_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)
    last_run_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)
    last_run_pk: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    last_error: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    created_by: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class ProjectEvaluators(Base):
    """Per-project evaluator settings (evaluators.py): ``config`` maps an
    evaluator key to {"enabled": bool, "op": str, "threshold": float}; a key
    that is absent takes the catalogue default."""
    __tablename__ = "project_evaluators"
    project_id: Mapped[str] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True)
    config: Mapped[Any] = mapped_column(JSON, default=dict)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    updated_by: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)


class ReviewItem(Base):
    """A call or simulated case in the review queue. ``source``: call | case;
    ``ref_pk`` the Call id or TestCaseRow id. ``reason``: "manual" or
    "rule:<evaluator key>". A reviewer's label: ``correct`` (the measured result
    is right or wrong), ``expected`` (yield | hold), ``note``. ``fixture_id``
    names the regression fixture written from the label, when one was."""
    __tablename__ = "review_items"
    __table_args__ = (UniqueConstraint("project_id", "source", "ref_pk"),
                      Index("ix_review_items_project_status", "project_id", "status"))
    id: Mapped[str] = _pk()
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    source: Mapped[str] = mapped_column(String(10))
    ref_pk: Mapped[str] = mapped_column(String(32))
    run_pk: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    title: Mapped[str] = mapped_column(String(300), default="")
    reason: Mapped[str] = mapped_column(String(120), default="manual")
    status: Mapped[str] = mapped_column(String(10), default="open")   # open | done
    flagged_by: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    flagged_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    correct: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    expected: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    reviewed_by: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    reviewed_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)
    fixture_id: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    fixture_detail: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)


SELF_SERVE_PREFIX = "self:"

# Columns added to tables that already shipped: (table, column, DDL type and default).
# create_all never alters an existing table, so ensure_schema adds each one, once,
# guarded by inspection. The DDL default fills the rows that predate the column in
# the same single statement (no separate backfill to interrupt); the ORM always
# writes the column itself, so that default never reaches a new row. org_billing
# rows that predate plans came from the operator API, so they get LEGACY_PLAN
# (unlimited) and no paying tenant becomes limited by the upgrade.
ADDED_COLUMNS = (
    ("org_billing", "plan", f"VARCHAR(20) NOT NULL DEFAULT '{LEGACY_PLAN}'"),
    ("calls", "audio_path", "TEXT"),
    ("calls", "timeline", "JSON"),
    ("calls", "evidence_note", "TEXT"),
    # identity and access (deps, mfa, access, scim): every one nullable or with a
    # default that keeps what an existing row could do before.
    ("users", "failed_logins", "INTEGER NOT NULL DEFAULT 0"),
    ("users", "locked_until", "TIMESTAMP"),
    ("users", "password_changed_at", "TIMESTAMP"),
    ("orgs", "delete_after", "TIMESTAMP"),
    ("projects", "delete_after", "TIMESTAMP"),
    ("sessions", "last_seen_at", "TIMESTAMP"),
    ("sessions", "ip", "VARCHAR(45) NOT NULL DEFAULT ''"),
    ("sessions", "user_agent", "VARCHAR(200) NOT NULL DEFAULT ''"),
    ("sessions", "method", "VARCHAR(12) NOT NULL DEFAULT 'password'"),
    ("sessions", "mfa", "BOOLEAN NOT NULL DEFAULT FALSE"),
    ("sessions", "sso_org_id", "VARCHAR(32)"),
    ("sessions", "sso_checked_at", "TIMESTAMP"),
    ("sessions", "sso_refresh_enc", "TEXT"),
    ("api_tokens", "scopes", "VARCHAR(200) NOT NULL DEFAULT 'ingest,read'"),
    ("api_tokens", "expires_at", "TIMESTAMP"),
    ("api_tokens", "created_by", "VARCHAR(32)"),
    ("api_tokens", "last_used_ip", "VARCHAR(45)"),
    ("api_tokens", "rotated_to", "VARCHAR(32)"),
    ("connections", "webhook_secret_enc", "TEXT"),
    ("sso_connections", "recheck_minutes", "INTEGER"),
    ("audit_events", "pii_commit", "VARCHAR(64)"),
    ("calls", "timing_checked_at", "TIMESTAMP"),
)
# Indexes on ADDED_COLUMNS (create_all makes them on a new database; an older one
# gets them here): (index name, table, column).
ADDED_INDEXES = (
    ("ix_calls_timing_checked_at", "calls", "timing_checked_at"),
)


def _columns(engine, table: str) -> set:
    return {c["name"] for c in inspect(engine).get_columns(table)}


def ensure_schema(engine) -> list:
    """create_all, then add any ADDED_COLUMNS an older database lacks. Idempotent:
    a second run (or a second worker racing the first) changes nothing. Returns the
    ``table.column`` names it added."""
    Base.metadata.create_all(engine)
    added = []
    for table, column, ddl in ADDED_COLUMNS + models_ext.added_columns():
        if column in _columns(engine, table):
            continue
        try:
            with engine.begin() as conn:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}"))
        except DBAPIError:
            if column not in _columns(engine, table):
                raise
            continue  # another process added it between the inspection and the ALTER
        added.append(f"{table}.{column}")
    for name, table, column in ADDED_INDEXES + models_ext.added_indexes():
        with engine.begin() as conn:
            conn.execute(text(f"CREATE INDEX IF NOT EXISTS {name} ON {table} ({column})"))
    return added


def make_engine(url: str, *, pool_size: Optional[int] = None,
                max_overflow: Optional[int] = None):
    """``pool_size`` / ``max_overflow`` (Settings.db_pool_size / db_max_overflow)
    bound the connections one process holds on a server database; None keeps
    SQLAlchemy's defaults. SQLite ignores them."""
    kw: dict = {"pool_pre_ping": True}
    if pool_size is not None:
        kw["pool_size"] = max(1, pool_size)
    if max_overflow is not None:
        kw["max_overflow"] = max(0, max_overflow)
    if url.startswith("sqlite"):
        kw = {"connect_args": {"check_same_thread": False}}
        if url in ("sqlite://", "sqlite:///:memory:"):
            kw["poolclass"] = StaticPool
    engine = create_engine(url, **kw)
    if url.startswith("sqlite"):
        @event.listens_for(engine, "connect")
        def _fk(dbapi_conn, _rec):  # noqa: ANN001
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()
    return engine


def engine_for(settings):
    """The engine for ``settings``: its database URL and connection pool size."""
    return make_engine(settings.database_url, pool_size=getattr(settings, "db_pool_size", None),
                       max_overflow=getattr(settings, "db_max_overflow", None))


def make_session_factory(engine):
    return sessionmaker(engine, expire_on_commit=False)


# ------------------------------------------------- call review and the test set
# Tables of the call page (comments.py) and the project's test set (testset.py).
# New tables only, so create_all adds them to an existing database.

class CallComment(Base):
    """One comment on a call, optionally anchored to a moment of it (``at_s``)."""
    __tablename__ = "call_comments"
    __table_args__ = (Index("ix_call_comments_call_created", "call_pk", "created_at"),)
    id: Mapped[str] = _pk()
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"),
                                            index=True)
    call_pk: Mapped[str] = mapped_column(ForeignKey("calls.id", ondelete="CASCADE"))
    author_id: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    author_email: Mapped[str] = mapped_column(String(320))
    body: Mapped[str] = mapped_column(Text)
    at_s: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)


class CallTag(Base):
    __tablename__ = "call_tags"
    __table_args__ = (UniqueConstraint("call_pk", "tag"),
                      Index("ix_call_tags_project_tag", "project_id", "tag"))
    id: Mapped[str] = _pk()
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    call_pk: Mapped[str] = mapped_column(ForeignKey("calls.id", ondelete="CASCADE"), index=True)
    tag: Mapped[str] = mapped_column(String(40))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class CallTranscript(Base):
    """The provider transcript a call arrived with. ``lines``: [{"role": caller |
    agent, "text", "t", "end"?}] in seconds from the call start; ``search`` is
    the lower-cased text the call list's search matches."""
    __tablename__ = "call_transcripts"
    call_pk: Mapped[str] = mapped_column(ForeignKey("calls.id", ondelete="CASCADE"),
                                         primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"),
                                            index=True)
    source: Mapped[str] = mapped_column(String(40), default="provider")
    lines: Mapped[Any] = mapped_column(JSON)
    search: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class TestSetItem(Base):
    """One pinned failure contract in a project's test set. ``bundle_path`` is
    the ``<id>.hotato`` directory under the artifact root; ``source_kind`` is
    call | case, and ``source_pk`` (+ ``source_run_pk`` for a case) points back
    at the call or test case it was pinned from."""
    __test__ = False
    __tablename__ = "test_set_items"
    __table_args__ = (UniqueConstraint("project_id", "contract_id"),)
    id: Mapped[str] = _pk()
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"),
                                            index=True)
    contract_id: Mapped[str] = mapped_column(String(120))
    name: Mapped[str] = mapped_column(String(300))
    source_kind: Mapped[str] = mapped_column(String(10))
    source_pk: Mapped[str] = mapped_column(String(32))
    source_run_pk: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    source_label: Mapped[str] = mapped_column(String(200))
    agent_id: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    incident_type: Mapped[str] = mapped_column(String(40))
    onset_s: Mapped[float] = mapped_column(Float)
    expect: Mapped[str] = mapped_column(String(5))
    bundle_path: Mapped[str] = mapped_column(Text)
    created_by: Mapped[str] = mapped_column(String(32))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


# ------------------------------------------------------------- background jobs
# Work that leaves the web request (jobs.py): "Pull calls now", test-set runs,
# webhook calls and their retries. A new table only, so create_all adds it.

class Job(Base):
    """One background job of a project. ``kind``: jobs.KINDS; ``status``:
    queued | running | done | failed | skipped. ``slot`` is
    ``<project id>:<kind>`` while a one-at-a-time job is queued or running and
    NULL otherwise; its unique index keeps one such job in flight per project
    on SQLite and Postgres alike (NULLs never collide). ``run_after`` holds a
    retry back until that time."""
    __tablename__ = "cloud_jobs"
    __table_args__ = (Index("ix_cloud_jobs_project_kind", "project_id", "kind", "created_at"),
                      Index("ix_cloud_jobs_status_run_after", "status", "run_after"),
                      Index("ix_cloud_jobs_creator", "created_by", "created_at"))
    id: Mapped[str] = _pk()
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(String(10), default="queued")
    slot: Mapped[Optional[str]] = mapped_column(String(64), unique=True, nullable=True)
    payload: Mapped[Any] = mapped_column(JSON, default=dict)
    result: Mapped[Any] = mapped_column(JSON, default=dict)
    progress: Mapped[Any] = mapped_column(JSON, default=dict)
    error: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    attempt: Mapped[int] = mapped_column(Integer, default=1)
    created_by: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    run_after: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)
    started_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)
    beat_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)


# ------------------------------------------------ OpenTelemetry traces (OTLP)
# Tables of the OTLP/HTTP receiver (otlp.py). New tables only, so create_all
# adds them to an existing database.

class CallTrace(Base):
    """The OpenTelemetry spans a call received over OTLP (POST /v1/traces) and
    the per-stage latency computed from them. ``origin``: ``otlp`` when the
    trace created the call, ``attached`` when it joined a call already stored.
    ``spans`` holds otel_voice.flatten records (content attributes dropped);
    ``latency`` is latency_stages.compute over them."""
    __tablename__ = "call_traces"
    call_pk: Mapped[str] = mapped_column(ForeignKey("calls.id", ondelete="CASCADE"),
                                         primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"),
                                            index=True)
    origin: Mapped[str] = mapped_column(String(10), default="otlp")
    stack: Mapped[str] = mapped_column(String(100), default="otel")
    spans: Mapped[Any] = mapped_column(JSON, default=list)
    latency: Mapped[Any] = mapped_column(JSON, default=dict)
    n_spans: Mapped[int] = mapped_column(Integer, default=0)
    received_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class CallTraceId(Base):
    """A trace id already filed under a call, so a later batch of the same
    trace (an exporter sends a trace in several requests) joins that call."""
    __tablename__ = "call_trace_ids"
    __table_args__ = (UniqueConstraint("project_id", "trace_id"),)
    id: Mapped[str] = _pk()
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"))
    trace_id: Mapped[str] = mapped_column(String(64))
    call_pk: Mapped[str] = mapped_column(ForeignKey("calls.id", ondelete="CASCADE"), index=True)


# ------------------------------------------------------- sign-in by email link
# One row per link emailed by emailauth.py (sign-up or sign-in without a
# password). Only the SHA-256 of the token is stored; a link works once and
# for emailauth.LINK_MINUTES. A new table only, so create_all adds it.

class EmailLink(Base):
    __tablename__ = "email_links"
    id: Mapped[str] = _pk()
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    email: Mapped[str] = mapped_column(String(320), index=True)
    purpose: Mapped[str] = mapped_column(String(10))  # signup | login
    org_name: Mapped[str] = mapped_column(String(200), default="")
    next_path: Mapped[str] = mapped_column(String(500), default="/")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    expires_at: Mapped[dt.datetime] = mapped_column(DateTime)
    used_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)


# --------------------------------------------------------- enterprise controls
# Tables of the enterprise controls (audit.py, retention.py, oidc.py, redact.py,
# export.py). New tables only, so create_all adds them to an existing database.

class AuditEvent(Base):
    """One entry of a workspace's append-only audit log (audit.py): a sign-in,
    a sign-out or a data action. ``org_id`` is "" for an event that belongs to
    no workspace (a failed sign-in for an unknown email). ``seq`` numbers the
    workspace's entries from 1; ``hash`` is SHA-256 over the entry and the
    previous entry's hash, so an edited or removed entry breaks the chain.
    Rows are never updated or deleted: the ORM refuses it (audit.py) and the
    database triggers below refuse it on SQLite and Postgres."""
    __tablename__ = "audit_events"
    __table_args__ = (UniqueConstraint("org_id", "seq"),
                      Index("ix_audit_events_org_at", "org_id", "at"))
    id: Mapped[str] = _pk()
    org_id: Mapped[str] = mapped_column(String(32), default="")
    seq: Mapped[int] = mapped_column(Integer)
    at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    actor_kind: Mapped[str] = mapped_column(String(10))   # user | token | system | anonymous
    actor_id: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    actor_label: Mapped[str] = mapped_column(String(320), default="")
    action: Mapped[str] = mapped_column(String(80))
    target: Mapped[Any] = mapped_column(JSON, default=dict)
    status: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    ip: Mapped[str] = mapped_column(String(45), default="")
    user_agent: Mapped[str] = mapped_column(String(200), default="")
    prev_hash: Mapped[str] = mapped_column(String(64), default="")
    hash: Mapped[str] = mapped_column(String(64))
    # Entries written since personal-data retention: ip, actor_label and
    # user_agent are "" here and live in AuditPii; this SHA-256 commitment to
    # them is part of ``hash``, so pseudonymising AuditPii keeps the chain valid.
    pii_commit: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)


class AuditPii(Base):
    """The personal fields of one audit entry (audit.append). Mutable on
    purpose: audit.pseudonymise replaces them after the workspace's retention
    days. ``salt`` keeps the commitment from being guessed from a known email."""
    __tablename__ = "audit_pii"
    __table_args__ = (Index("ix_audit_pii_org_at", "org_id", "at"),)
    event_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    org_id: Mapped[str] = mapped_column(String(32), default="")
    at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    actor_id: Mapped[Optional[str]] = mapped_column(String(32), nullable=True, index=True)
    ip: Mapped[str] = mapped_column(String(45), default="")
    actor_label: Mapped[str] = mapped_column(String(320), default="")
    user_agent: Mapped[str] = mapped_column(String(200), default="")
    salt: Mapped[str] = mapped_column(String(32))
    pseudonymised_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)


_AUDIT_GUARD_SQLITE = (
    "CREATE TRIGGER IF NOT EXISTS audit_events_no_update BEFORE UPDATE ON audit_events "
    "BEGIN SELECT RAISE(ABORT, 'audit_events is append-only'); END",
    "CREATE TRIGGER IF NOT EXISTS audit_events_no_delete BEFORE DELETE ON audit_events "
    "BEGIN SELECT RAISE(ABORT, 'audit_events is append-only'); END",
)
_AUDIT_GUARD_POSTGRES = (
    "CREATE OR REPLACE FUNCTION hotato_audit_append_only() RETURNS trigger AS $$ "
    "BEGIN RAISE EXCEPTION 'audit_events is append-only'; END $$ LANGUAGE plpgsql",
    "CREATE TRIGGER audit_events_no_change BEFORE UPDATE OR DELETE ON audit_events "
    "FOR EACH ROW EXECUTE FUNCTION hotato_audit_append_only()",
    "CREATE TRIGGER audit_events_no_truncate BEFORE TRUNCATE ON audit_events "
    "FOR EACH STATEMENT EXECUTE FUNCTION hotato_audit_append_only()",
)


def _audit_guards(target, connection, **_kw) -> None:  # noqa: ANN001
    """Created with the table (create_all's after_create), once."""
    stmts = {"sqlite": _AUDIT_GUARD_SQLITE,
             "postgresql": _AUDIT_GUARD_POSTGRES}.get(connection.dialect.name, ())
    for stmt in stmts:
        connection.exec_driver_sql(stmt)


event.listen(AuditEvent.__table__, "after_create", _audit_guards)


class OrgDataPolicy(Base):
    """A workspace's data controls. Retention (retention.py): rows older than
    the given number of days are purged by the daily job; NULL keeps them.
    ``calls_days`` removes calls with their transcripts, comments, tags,
    traces, review items and recordings; ``recordings_days`` removes only the
    recordings; ``transcripts_days`` only the transcripts; ``runs_days`` test
    runs with their cases and recordings. Usage rows (billing) are kept.
    Redaction (redact.py): ``redact_transcripts`` masks PII in transcripts as
    they are stored; ``redact_since`` is when it was turned on, and the purge
    job redacts the transcripts stored before then once
    (``redact_backfilled_at``)."""
    __tablename__ = "org_data_policies"
    org_id: Mapped[str] = mapped_column(
        ForeignKey("orgs.id", ondelete="CASCADE"), primary_key=True)
    calls_days: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    recordings_days: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    transcripts_days: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    runs_days: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    redact_transcripts: Mapped[bool] = mapped_column(Boolean, default=False)
    redact_since: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)
    redact_backfilled_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)
    last_purge_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)
    last_purge_result: Mapped[Any] = mapped_column(JSON, default=dict)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    updated_by: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)


class SsoConnection(Base):
    """A workspace's OpenID Connect sign-in (oidc.py). ``issuer`` is the IdP's
    issuer URL (its discovery document lives under it); the client secret is
    Vault-encrypted. ``enforce``: members whose email is on one of the
    workspace's verified domains sign in through SSO only (owners keep their
    password as a break-glass). ``jit``: a first SSO sign-in from a verified
    domain opens an account and joins the workspace as ``default_role``."""
    __tablename__ = "sso_connections"
    org_id: Mapped[str] = mapped_column(
        ForeignKey("orgs.id", ondelete="CASCADE"), primary_key=True)
    protocol: Mapped[str] = mapped_column(String(10), default="oidc")
    issuer: Mapped[str] = mapped_column(String(500))
    client_id: Mapped[str] = mapped_column(String(300))
    client_secret_enc: Mapped[str] = mapped_column(Text, default="")
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    enforce: Mapped[bool] = mapped_column(Boolean, default=False)
    jit: Mapped[bool] = mapped_column(Boolean, default=True)
    default_role: Mapped[str] = mapped_column(String(10), default="member")
    # Minutes between checks of an SSO session against the IdP (refresh token,
    # else a new sign-in); NULL = no re-check.
    recheck_minutes: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    last_test_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)
    last_test_ok: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    last_test_detail: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    updated_by: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)


class SsoDomain(Base):
    """An email domain a workspace claims for SSO. It counts once verified by a
    DNS TXT record (oidc.py); ``verified_domain`` is set then, and its unique
    index lets only one workspace hold a domain (NULLs never collide)."""
    __tablename__ = "sso_domains"
    __table_args__ = (UniqueConstraint("org_id", "domain"),)
    id: Mapped[str] = _pk()
    org_id: Mapped[str] = mapped_column(ForeignKey("orgs.id", ondelete="CASCADE"), index=True)
    domain: Mapped[str] = mapped_column(String(253))
    token: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    verified_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)
    verified_domain: Mapped[Optional[str]] = mapped_column(String(253), unique=True,
                                                           nullable=True)


class SsoIdentity(Base):
    """An IdP subject linked to an account, per workspace connection."""
    __tablename__ = "sso_identities"
    __table_args__ = (UniqueConstraint("org_id", "issuer", "subject"),)
    id: Mapped[str] = _pk()
    org_id: Mapped[str] = mapped_column(ForeignKey("orgs.id", ondelete="CASCADE"))
    issuer: Mapped[str] = mapped_column(String(500))
    subject: Mapped[str] = mapped_column(String(255))
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    email: Mapped[str] = mapped_column(String(320))
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    last_login_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)


class SsoLoginState(Base):
    """One SSO sign-in in flight: the OAuth ``state`` (only its hash is kept),
    the OIDC nonce and the PKCE verifier. Used once, for oidc.STATE_MINUTES.
    ``test_by``: the owner running "Test sign-in" (no session is opened)."""
    __tablename__ = "sso_login_states"
    state_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    org_id: Mapped[str] = mapped_column(ForeignKey("orgs.id", ondelete="CASCADE"))
    nonce: Mapped[str] = mapped_column(String(100))
    code_verifier: Mapped[str] = mapped_column(String(200))
    next_path: Mapped[str] = mapped_column(String(500), default="/")
    test_by: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    expires_at: Mapped[dt.datetime] = mapped_column(DateTime)


class WorkerLease(Base):
    """A named lease one worker holds while it runs a phase of the periodic
    work (worker.py), so overlapping worker runs skip that phase instead of
    piling onto it. ``expires_at`` bounds a lease whose holder died."""
    __tablename__ = "cloud_worker_leases"
    name: Mapped[str] = mapped_column(String(40), primary_key=True)
    holder: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[dt.datetime] = mapped_column(DateTime)


# ------------------------------------------------------- identity and access
# Tables of mfa.py, access.py and scim.py. New tables only, so create_all adds them.

class UserMfa(Base):
    """A TOTP second factor (RFC 6238). ``enabled_at`` is NULL while enrolment
    waits for the first code. ``last_step`` refuses a code used before.
    ``recovery`` holds SHA-256 hashes of unused recovery codes."""
    __tablename__ = "user_mfa"
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"),
                                         primary_key=True)
    secret_enc: Mapped[str] = mapped_column(Text)
    enabled_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)
    last_step: Mapped[int] = mapped_column(Integer, default=0)
    recovery: Mapped[Any] = mapped_column(JSON, default=list)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class MfaChallenge(Base):
    """A password (or email-link) sign-in waiting for its second factor. The
    cookie holds the raw token; only its hash is kept. ``enrol_secret_enc``:
    the workspace requires MFA and the account has none yet, so the challenge
    enrols it."""
    __tablename__ = "mfa_challenges"
    id_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    method: Mapped[str] = mapped_column(String(12), default="password")
    next_path: Mapped[str] = mapped_column(String(500), default="/")
    enrol_secret_enc: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    expires_at: Mapped[dt.datetime] = mapped_column(DateTime)


class OrgAuthPolicy(Base):
    """A workspace's sign-in rules. ``require_mfa``: off | owners | all (password
    and email-link sign-ins; an SSO sign-in leaves the second factor to the IdP).
    ``idle_minutes`` / ``max_session_hours``: NULL = the server default. A person
    in several workspaces gets the strictest. ``audit_pii_days``: pseudonymise
    the IP, email and user agent of audit entries older than this (NULL = keep)."""
    __tablename__ = "org_auth_policies"
    org_id: Mapped[str] = mapped_column(ForeignKey("orgs.id", ondelete="CASCADE"),
                                        primary_key=True)
    require_mfa: Mapped[str] = mapped_column(String(10), default="off")
    idle_minutes: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    max_session_hours: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    audit_pii_days: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    last_pseudonymise_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    updated_by: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)


class ProjectRole(Base):
    """A per-project role that overrides a non-owner's workspace role for one
    project: viewer | member | auditor, or ``none`` (no access to it)."""
    __tablename__ = "project_roles"
    __table_args__ = (UniqueConstraint("project_id", "user_id"),)
    id: Mapped[str] = _pk()
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"),
                                            index=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    role: Mapped[str] = mapped_column(String(10))
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    updated_by: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)


class ScimToken(Base):
    """The bearer token an IdP provisions a workspace with (scim.py)."""
    __tablename__ = "scim_tokens"
    id: Mapped[str] = _pk()
    org_id: Mapped[str] = mapped_column(ForeignKey("orgs.id", ondelete="CASCADE"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    hint: Mapped[str] = mapped_column(String(16))
    created_by: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    last_used_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)
    revoked_at: Mapped[Optional[dt.datetime]] = mapped_column(DateTime, nullable=True)


class ScimUser(Base):
    """A SCIM User resource: one account as provisioned into one workspace.
    ``active`` false = deprovisioned: the membership is removed and kept here."""
    __tablename__ = "scim_users"
    __table_args__ = (UniqueConstraint("org_id", "user_id"),)
    id: Mapped[str] = _pk()
    org_id: Mapped[str] = mapped_column(ForeignKey("orgs.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    user_name: Mapped[str] = mapped_column(String(320))
    external_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    given_name: Mapped[str] = mapped_column(String(200), default="")
    family_name: Mapped[str] = mapped_column(String(200), default="")
    display_name: Mapped[str] = mapped_column(String(300), default="")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class ScimGroup(Base):
    """A SCIM Group. ``role``: the workspace role its members get (set by an
    owner on the Security page); NULL = the group grants nothing."""
    __tablename__ = "scim_groups"
    __table_args__ = (UniqueConstraint("org_id", "display_name"),)
    id: Mapped[str] = _pk()
    org_id: Mapped[str] = mapped_column(ForeignKey("orgs.id", ondelete="CASCADE"), index=True)
    display_name: Mapped[str] = mapped_column(String(300))
    external_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    role: Mapped[Optional[str]] = mapped_column(String(10), nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow)


class ScimGroupMember(Base):
    __tablename__ = "scim_group_members"
    __table_args__ = (UniqueConstraint("group_id", "scim_user_id"),)
    id: Mapped[str] = _pk()
    group_id: Mapped[str] = mapped_column(ForeignKey("scim_groups.id", ondelete="CASCADE"),
                                          index=True)
    scim_user_id: Mapped[str] = mapped_column(ForeignKey("scim_users.id", ondelete="CASCADE"),
                                              index=True)


class LlmUsage(Base):
    """One call to the language-model seam (llm.py): who asked, for what, on
    which model, and its token counts. No prompt or reply text is kept."""
    __tablename__ = "llm_usage"
    id: Mapped[str] = _pk()
    org_id: Mapped[Optional[str]] = mapped_column(String(32), nullable=True, index=True)
    project_id: Mapped[Optional[str]] = mapped_column(String(32), nullable=True, index=True)
    feature: Mapped[str] = mapped_column(String(40))
    provider: Mapped[str] = mapped_column(String(20))
    model: Mapped[str] = mapped_column(String(200), default="")
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0)
    ms: Mapped[int] = mapped_column(Integer, default=0)
    ok: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=utcnow, index=True)


# The build fields' own tables and columns (models_ext/f1.py ... f5.py), last,
# so each can subclass Base and reference every table above.
from . import models_ext  # noqa: E402
