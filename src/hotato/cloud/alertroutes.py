"""Alerts: the alerts page, rules, destinations, the test alert and the
monitor (schedule) form."""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session as DbSession

from . import db as m
from . import (
    monitoring,
    schemas,
)
from .deps import (
    ProjectCtx,
    base_ctx,
    csrf_guard,
    float_or_none,
    get_db,
    member_ctx,
    note_attempt,
    owner_ctx,
    pretty_json,
    project_ctx,
    public_base,
    redirect,
    render,
    require_user,
    throttled,
)
from .security import (
    sha256_hex,
)
from .settingsroutes import _settings_ctx
from .web import _monitor_conns, _monitor_row

router = APIRouter()


EXAMPLE_RULES = [{
    "id": "barge-in-spike",
    "when": {"incident_type": "barge_in", "severity_at_least": "high"},
    "window": {"calls": 20, "min_hits": 3},
    "channels": ["slack"],
    "cooldown_min": 60,
}, {
    "id": "low-score",
    "when": {"metric": "score", "op": "<", "value": 0.5},
    "window": None,
    "channels": ["webhook"],
    "cooldown_min": 30,
}]


# --------------------------------------------------------------------- alerts

def _rules_row(db, ctx):
    return db.get(m.ProjectRules, ctx.project.id)


def _alerts_ctx(request, ctx, user, db, **extra):
    row = _rules_row(db, ctx)
    mon = db.get(m.ProjectMonitor, ctx.project.id)
    saved = monitoring.load_destinations(request.app.state.vault, mon) if mon else {}
    st = mon.state if mon is not None and isinstance(mon.state, dict) else {}
    c = base_ctx(
        request, ctx, user, db, "alerts", text=pretty_json(row.rules if row else []),
        rules=row.rules if row else [], error=None, saved=request.query_params.get("saved"),
        example=pretty_json(EXAMPLE_RULES), base_url=str(request.base_url).rstrip("/"),
        mon=mon, mon_notes=st.get("notes") or [], schedules=schemas.SCHEDULE_LABELS,
        mon_conns=_monitor_conns(db, ctx.project.id), monitor_error=None,
        monitor_saved=request.query_params.get("monitor_saved"),
        dest_fields=schemas.DESTINATION_FIELDS, dest_set={k: bool(saved.get(k)) for k, _ in
                                                         schemas.DESTINATION_FIELDS},
        email_to=", ".join(saved.get("email_to") or []), smtp_ready=monitoring.smtp_ready(),
        dest_error=None, dest_saved=request.query_params.get("dest_saved"),
        webhook_signed=bool(saved.get("webhook_secret")), new_webhook_secret=None,
        channels=schemas.CHANNELS)
    c.update(rule_form_ctx())
    kind = (extra.get("rule_v") or {}).get("kind") or request.query_params.get("kind") or "metric"
    c["rule_kind"] = kind if kind in ("metric", "incident") else "metric"
    c.update(_alert_history_ctx(db, ctx, mon), tested=request.query_params.get("tested"))
    c.update(extra)
    return c


# ---- alerts: history, fired count, test alert, metric names (field E, gap 10/17)

FAULT_NAMES = {"any": "any fault", "barge-in": "missed interruption", "talk-over": "talk-over",
               "dead-air": "dead air", "latency-spike": "slow reply",
               "echo-suspected": "echo suspected"}
METRIC_LABELS = {
    "score": "Call score", "incident_count": "Faults found", "critical_count": "Critical faults",
    "warning_count": "Warning faults", "duration_s": "Call length (s)",
    "dead_air_s": "Longest dead air (s)", "latency_gap_s": "Longest silence before a reply (s)",
    "talk_over_s": "Longest talk-over (s)",
    # the timing metrics (cloud/timing.py, spec "Shared design decisions"); a rule can pick
    # one once the core monitor evaluates it (monitor.METRICS lists it)
    "reply_p50_s": "Reply time P50 (s)", "reply_p95_s": "Reply time P95 (s)",
    "reply_max_s": "Slowest reply (s)", "talk_over_rate": "Talk-over per call minute (s)",
}
TEST_ALERT_KEEP = 5
HISTORY_ROWS = 30


def metric_label(name: str) -> str:
    return METRIC_LABELS.get(name, name.replace("_", " "))


def read_alert_history(db, project_id: str, limit: int = HISTORY_ROWS):
    """(history rows, fired total) for a project: the ONE place the alert page
    reads what monitoring recorded. Today that is each call's ``alerts_fired`` rule
    ids (no delivery status, no resolves). When builder A's monitoring.alert_log() /
    alerts_fired() (AlertEvent rows with a delivered flag and FIRING/RESOLVED) is
    merged, replace this function's body with those reads; the template needs only
    the keys below ("state" and "delivered" are shown when present)."""
    rows = db.execute(select(m.Call.id, m.Call.call_id, m.Call.agent_id, m.Call.stack,
                             m.Call.scored_at, m.Call.alerts_fired)
                      .where(m.Call.project_id == project_id)
                      .order_by(m.Call.scored_at.desc())).all()
    history, total = [], 0
    for pk, call_id, agent, stack, at, fired in rows:
        rules = [str(r) for r in (fired if isinstance(fired, list) else [])]
        total += len(rules)
        for rid in rules:
            if len(history) < limit:
                history.append({"pk": pk, "call_id": call_id, "agent": agent, "stack": stack,
                                "at": at, "rule": rid, "state": "FIRING", "delivered": None})
    return history, total


def _alert_history_ctx(db, ctx, mon) -> dict:
    history, total = read_alert_history(db, ctx.project.id)
    st = mon.state if mon is not None and isinstance(mon.state, dict) else {}
    return {"history": history, "fired_total": total,
            "test_alerts": list(reversed(st.get("alert_tests") or [])),
            "metric_label": metric_label, "fault_names": FAULT_NAMES,
            "tested": None}


@router.post("/p/{pid}/alerts/test", dependencies=[Depends(csrf_guard)])
def alert_test(request: Request, ctx: ProjectCtx = Depends(owner_ctx),
               user=Depends(require_user), db: DbSession = Depends(get_db)):
    """Send one clearly marked test alert to every channel the project has saved
    (not PagerDuty, which pages a person), so a destination is proven before a
    real fault needs it. The outcome per channel is recorded on the page."""
    if throttled(db, f"alert-test:{ctx.project.id}", 6, 10):
        raise HTTPException(429, "Six test alerts in ten minutes is the most; wait a little.")
    note_attempt(db, f"alert-test:{ctx.project.id}")
    from .. import monitor as _mon
    row = _monitor_row(db, ctx.project.id)
    dest, _refused = monitoring.build_destinations(request.app.state.settings,
                                                   monitoring.load_destinations(
                                                       request.app.state.vault, row))
    channels = [c for c in schemas.CHANNELS if c != "pagerduty" and dest.configured(c)]
    rule = {"id": "test-alert", "when": {"metric": "score", "op": "<", "value": 50.0},
            "window": None, "channels": channels, "cooldown_min": 0.0}
    event = {"call_id": "test-call", "stack": "hotato", "agent_id": "Test agent", "score": 0.0,
             "started_at": None, "duration_s": 60.0, "alerts_fired": [], "scored_at": None,
             "incidents": [{"type": "talk-over", "severity": "critical", "at_s": 12.4,
                            "detail": "This is a test alert from hotato; no call was scored."}]}
    link = f"{public_base(request)}/p/{ctx.project.id}/alerts"
    sent, failed = [], []
    for ch in channels:
        try:
            if ch == "webhook":   # the JSON webhook carries test:true and the marker in its text
                from .. import notify as _notify
                payload = _notify.build_payload(
                    kind="monitor-alert",
                    text="[TEST] hotato monitor: this is a test alert, no call was scored",
                    counts={"incidents": 1}, artifacts={"report": link}, rule_id=rule["id"],
                    call_id=event["call_id"], stack=event["stack"], agent_id=event["agent_id"],
                    score=event["score"], started_at=None, incidents=event["incidents"],
                    test=True)
                ok = _notify.post_notification(dest.webhook_url, payload,
                                               secrets=dest.webhook_secrets)
            else:
                ok = _mon._send_channel(dest, ch, rule, event, link, prefix="[TEST] ")
        except Exception:  # noqa: BLE001 - one broken channel never hides the others
            ok = False
        (sent if ok else failed).append(ch)
    st = dict(row.state) if isinstance(row.state, dict) else {}
    st["alert_tests"] = (list(st.get("alert_tests") or []) + [{
        "at": m.utcnow().strftime("%Y-%m-%d %H:%M UTC"), "sent": sent, "failed": failed,
        "none": not channels}])[-TEST_ALERT_KEEP:]
    row.state = json.loads(json.dumps(st))
    row.updated_at, row.updated_by = m.utcnow(), user.id
    db.commit()
    return redirect(f"/p/{ctx.project.id}/alerts?tested=1#history")


@router.get("/p/{pid}/alerts")
def alerts(request: Request, ctx: ProjectCtx = Depends(project_ctx),
           user=Depends(require_user), db: DbSession = Depends(get_db)):
    return render(request, "alerts.html", **_alerts_ctx(request, ctx, user, db))


@router.post("/p/{pid}/alerts", dependencies=[Depends(csrf_guard)])
def alerts_save(request: Request, rules_json: str = Form(""),
                ctx: ProjectCtx = Depends(member_ctx), user=Depends(require_user),
                db: DbSession = Depends(get_db)):
    err, rules = None, None
    if len(rules_json) > 200_000:
        err = "The rules are larger than 200 KB."
    else:
        try:
            rules = schemas.validate_rules(json.loads(rules_json or "[]"))
        except json.JSONDecodeError as exc:
            err = f"That is not valid JSON: {exc.msg} (line {exc.lineno})."
        except schemas.SchemaError as exc:
            err = str(exc)
    if err:
        return render(request, "alerts.html", 400, **_alerts_ctx(
            request, ctx, user, db, text=rules_json, rules=[], error=err, saved=None))
    row = _rules_row(db, ctx)
    if row is None:
        row = m.ProjectRules(project_id=ctx.project.id, rules=rules)
        db.add(row)
    row.rules, row.updated_at, row.updated_by = rules, m.utcnow(), user.id
    db.commit()
    return redirect(f"/p/{ctx.project.id}/alerts?saved=1")


def _revoke_webhook_tokens(db, vault, row: m.ProjectMonitor) -> None:
    """Revoke the platform webhook header tokens stored on a monitor row's state, so
    clearing that state never leaves a live token nobody can find."""
    st = row.state if isinstance(row.state, dict) else {}
    for enc in (st.get("webhook_tokens") or {}).values():
        try:
            raw = vault.decrypt(enc)
        except ValueError:
            continue
        for tok in db.scalars(select(m.ApiToken).where(
                m.ApiToken.project_id == row.project_id,
                m.ApiToken.token_hash == sha256_hex(raw), m.ApiToken.revoked_at.is_(None))):
            tok.revoked_at = m.utcnow()


@router.post("/p/{pid}/settings/monitor", dependencies=[Depends(csrf_guard)])
@router.post("/p/{pid}/alerts/monitor", dependencies=[Depends(csrf_guard)])
def monitor_save(request: Request, schedule: str = Form("off"), provider: str = Form(""),
                 ctx: ProjectCtx = Depends(owner_ctx), user=Depends(require_user),
                 db: DbSession = Depends(get_db)):
    """The project's scheduled monitor: how often it runs and which connection it
    pulls from. A new schedule is due at the next tick; a new connection starts
    from a fresh cursor."""
    conns = [p for p, _ in _monitor_conns(db, ctx.project.id)]
    provider = provider.strip()
    err = None
    if schedule not in schemas.MONITOR_SCHEDULES:
        err = "Pick a schedule from the list."
    elif provider and provider not in conns:
        err = "Pick one of the saved connections."
    elif schedule != "off" and not provider and not conns:
        err = "Save a Vapi, Retell or Twilio key in Settings first; the monitor pulls calls from it."
    elif schedule != "off" and not provider and len(conns) > 1:
        err = "Several connections are saved: pick the one to monitor."
    if err:
        return render(request, "settings.html", 400, **_settings_ctx(
            request, ctx, user, db, monitor_error=err))
    row = _monitor_row(db, ctx.project.id)
    provider = provider or (conns[0] if len(conns) == 1 else None)
    if provider != row.provider:
        _revoke_webhook_tokens(db, request.app.state.vault, row)  # the state below is wiped
        row.provider, row.cursor, row.state = provider, None, {}
        row.next_run_at = None
    if schedule != row.schedule:
        row.schedule, row.next_run_at = schedule, None
    row.updated_at, row.updated_by = m.utcnow(), user.id
    db.commit()
    return redirect(f"/p/{ctx.project.id}/settings?monitor_saved=1#monitor")


@router.post("/p/{pid}/alerts/destinations", dependencies=[Depends(csrf_guard)])
async def destinations_save(request: Request, ctx: ProjectCtx = Depends(owner_ctx),
                            user=Depends(require_user), db: DbSession = Depends(get_db)):
    """Where the project's alerts go. A secret field left blank keeps the saved
    value; its "remove" box clears it. Email recipients are replaced as typed."""
    form = await request.form()
    field = lambda k: str(form.get(k) or "").strip()  # noqa: E731
    row = _monitor_row(db, ctx.project.id)
    vault, settings = request.app.state.vault, request.app.state.settings
    merged = dict(monitoring.load_destinations(vault, row))
    for key, _ in schemas.DESTINATION_FIELDS:
        if field(f"clear_{key}"):
            merged.pop(key, None)
        elif field(key):
            merged[key] = field(key)
    merged["email_to"] = field("email_to")
    err = None
    try:
        dest = schemas.validate_destinations(merged)
    except schemas.SchemaError as exc:
        where, _, msg = str(exc).partition(": ")
        labels = dict(schemas.DESTINATION_FIELDS, email_to="Email recipients")
        err = f"{labels.get(where[2:], 'Destinations')}: {msg}."
    else:
        if not settings.private_targets:
            for key in monitoring.URL_KEYS:
                if dest.get(key) and not monitoring.public_url_ok(
                        dest[key], resolver=lambda _h, _p: []):
                    err = (f"{dict(schemas.DESTINATION_FIELDS)[key]}: this server does not "
                           "send to loopback or private-network hosts.")
    if err:
        db.rollback()
        return render(request, "alerts.html", 400, **_alerts_ctx(
            request, ctx, user, db, dest_error=err))
    for key in monitoring.SECRET_KEYS:      # the signing secret survives a save
        if dest.get("webhook_url") and merged.get(key):
            dest[key] = merged[key]
    new_secret = None
    if dest.get("webhook_url") and not dest.get("webhook_secret"):
        new_secret = monitoring.rotate_webhook_secret(dest)
    monitoring.save_destinations(vault, row, dest)
    row.updated_at, row.updated_by = m.utcnow(), user.id
    db.commit()
    if new_secret:
        return render(request, "alerts.html", **_alerts_ctx(
            request, ctx, user, db, new_webhook_secret=new_secret))
    return redirect(f"/p/{ctx.project.id}/alerts?dest_saved=1")


@router.post("/p/{pid}/alerts/destinations/webhook-secret", dependencies=[Depends(csrf_guard)])
def webhook_secret_rotate(request: Request, ctx: ProjectCtx = Depends(owner_ctx),
                          user=Depends(require_user), db: DbSession = Depends(get_db)):
    """A new signing secret for the JSON webhook, shown once. Deliveries carry
    a signature under both the new and the previous secret for a day."""
    row = _monitor_row(db, ctx.project.id)
    vault = request.app.state.vault
    saved = dict(monitoring.load_destinations(vault, row))
    if not saved.get("webhook_url"):
        raise HTTPException(409, "save a JSON webhook URL first")
    new_secret = monitoring.rotate_webhook_secret(saved)
    monitoring.save_destinations(vault, row, saved)
    row.updated_at, row.updated_by = m.utcnow(), user.id
    db.commit()
    return render(request, "alerts.html", **_alerts_ctx(
        request, ctx, user, db, new_webhook_secret=new_secret))


@router.get("/p/{pid}/alerts/monitor")
def monitor_moved(ctx: ProjectCtx = Depends(project_ctx)):
    return redirect(f"/p/{ctx.project.id}/settings#monitor")


# ------------------------------------------------------- alert rules as a form

RULE_INCIDENT_TYPES = ("any", "barge-in", "talk-over", "dead-air", "latency-spike",
                       "echo-suspected")


def rule_form_ctx() -> dict:
    from .. import monitor as _mon
    return {"rule_metrics": _mon.METRICS, "rule_ops": tuple(_mon.OPS),
            "rule_incidents": RULE_INCIDENT_TYPES, "rule_severities": _mon.SEVERITIES,
            "rule_error": None, "rule_v": {"kind": "metric", "cooldown_min": "15",
                                           "channels": []}}


def parse_rule_form(form, existing: list) -> dict:
    """One alert rule from the form fields, in the saved-rules shape."""
    from .. import monitor as _mon
    kind = str(form.get("kind") or "metric")
    rid = str(form.get("rule_id") or "").strip()[:100]
    if kind == "metric":
        metric, op = str(form.get("metric") or ""), str(form.get("op") or "")
        if metric not in _mon.METRICS or op not in _mon.OPS:
            raise schemas.SchemaError("Pick a metric and an operator from the lists.")
        val = float_or_none(str(form.get("value") or ""))
        if val is None:
            raise schemas.SchemaError("The threshold is a number.")
        when = {"metric": metric, "op": op, "value": val}
        rid = rid or metric.replace("_", "-")
    elif kind == "incident":
        itype, sev = str(form.get("incident_type") or ""), str(form.get("severity") or "")
        if itype not in RULE_INCIDENT_TYPES or sev not in _mon.SEVERITIES:
            raise schemas.SchemaError("Pick an incident type and a severity from the lists.")
        when = {"incident_type": itype, "severity_at_least": sev}
        rid = rid or f"{itype}-{sev}"
    else:
        raise schemas.SchemaError("Pick a metric or an incident condition.")
    calls, hits = (str(form.get(k) or "").strip() for k in ("window_calls", "window_hits"))
    window = None
    if calls or hits:
        try:
            window = {"calls": int(calls), "min_hits": int(hits or 1)}
        except ValueError:
            raise schemas.SchemaError("The window is two whole numbers.") from None
    try:
        cooldown = int(str(form.get("cooldown_min") or "15"))
    except ValueError:
        raise schemas.SchemaError("The cooldown is a whole number of minutes.") from None
    chans = [c for c in form.getlist("channels") if c]
    if not chans:
        raise schemas.SchemaError("Pick at least one channel.")
    rule = {"id": rid, "when": when, "window": window, "channels": chans,
            "cooldown_min": cooldown}
    return schemas.validate_rules(list(existing) + [rule])[-1]


@router.post("/p/{pid}/alerts/rules", dependencies=[Depends(csrf_guard)])
async def alert_rule_add(request: Request, ctx: ProjectCtx = Depends(member_ctx),
                         user=Depends(require_user), db: DbSession = Depends(get_db)):
    form = await request.form()
    row = _rules_row(db, ctx)
    existing = list(row.rules) if row is not None and isinstance(row.rules, list) else []
    try:
        rule = parse_rule_form(form, existing)
    except schemas.SchemaError as exc:
        msg = str(exc)
        if msg.startswith("$["):
            msg = msg.split(": ", 1)[-1]
            msg = f"Rule: {msg[:1].upper()}{msg[1:]}."
        v = {k: str(form.get(k) or "") for k in (
            "kind", "rule_id", "metric", "op", "value", "incident_type", "severity",
            "window_calls", "window_hits", "cooldown_min")}
        v["channels"] = form.getlist("channels")
        return render(request, "alerts.html", 400, **_alerts_ctx(
            request, ctx, user, db, rule_error=msg, rule_v=v))
    if row is None:
        row = m.ProjectRules(project_id=ctx.project.id, rules=[])
        db.add(row)
    row.rules, row.updated_at, row.updated_by = existing + [rule], m.utcnow(), user.id
    db.commit()
    return redirect(f"/p/{ctx.project.id}/alerts?saved=1")


@router.post("/p/{pid}/alerts/rules/{rule_id}/delete", dependencies=[Depends(csrf_guard)])
def alert_rule_delete(rule_id: str, ctx: ProjectCtx = Depends(member_ctx),
                      user=Depends(require_user), db: DbSession = Depends(get_db)):
    row = _rules_row(db, ctx)
    if row is not None and isinstance(row.rules, list):
        row.rules = [r for r in row.rules if r.get("id") != rule_id]
        row.updated_at, row.updated_by = m.utcnow(), user.id
        db.commit()
    return redirect(f"/p/{ctx.project.id}/alerts?saved=1")
