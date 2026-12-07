"""hotato cloud, the scheduled production monitor: the tick, the per-project
cursor, plan usage and the Free-plan limit notice, alert delivery to stub
webhooks and a stub SMTP relay, and the console settings.

Fully offline: provider pulls are a fake lister/fetcher copying bundled example
recordings, webhooks go to a local HTTP receiver, and SMTP is a stub class."""

from __future__ import annotations

import datetime as dt
import re

import pytest

for _mod in ("fastapi", "sqlalchemy", "jinja2", "argon2", "cryptography", "httpx", "multipart"):
    pytest.importorskip(_mod)

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import func, select  # noqa: E402

from hotato import monitor as mon  # noqa: E402
from hotato.cloud import db as m  # noqa: E402
from hotato.cloud import monitoring, schemas  # noqa: E402
from hotato.cloud.app import create_app  # noqa: E402
from hotato.cloud.config import Settings  # noqa: E402
from tests.test_monitor import BARGE, DEAD, FakeSMTP, FakeVendor, Receiver  # noqa: E402

SECRET = "test-secret-test-secret-test-secret"
PW = "correct horse battery"
CSRF_RE = re.compile(r'name="csrf_token" value="([0-9a-f]+)"')
CONSOLE = "https://console.example"
SMTP_ENV = ("HOTATO_SMTP_HOST", "HOTATO_SMTP_PORT", "HOTATO_SMTP_USER",
            "HOTATO_SMTP_PASSWORD", "HOTATO_SMTP_FROM")


@pytest.fixture(autouse=True)
def _no_smtp_env(monkeypatch):
    for k in SMTP_ENV:
        monkeypatch.delenv(k, raising=False)


@pytest.fixture
def rx():
    r = Receiver()
    yield r
    r.close()


def make_app(**kw):
    kw.setdefault("allow_signup", True)
    kw.setdefault("private_targets", True)   # the stub receiver listens on 127.0.0.1
    return create_app(Settings.from_env(secret=SECRET, database_url="sqlite://", **kw),
                      probe=lambda provider, key: (True, "ok"))   # keys are tested on save


def now_utc():
    """A fixed mid-month tick time: later ticks a few hours on stay in one plan period."""
    return dt.datetime(2026, 11, 10, 12, 0)


def seed(app, *, provider="vapi", key="vk-1", schedule="hourly", rules=None, dest=None,
         plan=None, status="active", name="Default"):
    """One org with one project, a saved connection, rules, destinations and a
    monitor row; returns (org_id, project_id)."""
    with app.state.sessions() as db:
        org = m.Org(name="Acme")
        db.add(org)
        db.flush()
        proj = m.Project(org_id=org.id, name=name)
        db.add(proj)
        db.flush()
        if provider:
            db.add(m.Connection(project_id=proj.id, provider=provider,
                                secret_enc=app.state.vault.encrypt(key)))
        if rules is not None:
            db.add(m.ProjectRules(project_id=proj.id, rules=schemas.validate_rules(rules)))
        row = m.ProjectMonitor(project_id=proj.id, schedule=schedule, provider=provider,
                               state={})
        if dest:
            monitoring.save_destinations(app.state.vault, row,
                                         schemas.validate_destinations(dest))
        db.add(row)
        if plan or status != "active":
            db.add(m.OrgBilling(org_id=org.id, external_id=m.SELF_SERVE_PREFIX + org.id,
                                plan=plan or "free", status=status))
        db.commit()
        return org.id, proj.id


def fill_usage(app, org_id, pid, n, at):
    with app.state.sessions() as db:
        for i in range(n):
            db.add(m.CallUsage(org_id=org_id, project_id=pid, call_id=f"seed-{i}",
                               first_seen_at=at))
        db.commit()


def monitor_row(app, pid):
    with app.state.sessions() as db:
        return db.get(m.ProjectMonitor, pid)


def calls(app, pid):
    with app.state.sessions() as db:
        return {c.call_id: c for c in db.scalars(select(m.Call).where(m.Call.project_id == pid))}


def usage_count(app, org_id):
    with app.state.sessions() as db:
        return db.scalar(select(func.count()).select_from(m.CallUsage).where(
            m.CallUsage.org_id == org_id))


class Recording(FakeVendor):
    """FakeVendor that also records every list call (stack, creds, since)."""

    def __init__(self, tmp_path):
        super().__init__(tmp_path)
        self.lists = []

    def lister(self, stack, creds, since=None, limit=50):
        self.lists.append((stack, dict(creds), since))
        return super().lister(stack, creds, since=since, limit=limit)


def tick(app, vendor, now, **kw):
    return monitoring.run_due_monitors(now, state=app.state, lister=vendor.lister,
                                       fetcher=vendor.fetcher, **kw)


RULES = [
    {"id": "talk-over", "when": {"incident_type": "barge_in", "severity_at_least": "high"},
     "window": None, "channels": ["teams"], "cooldown_min": 0},
    {"id": "low-score", "when": {"metric": "score", "op": "<", "value": 50},
     "window": None, "channels": ["webhook"], "cooldown_min": 0},
]


# ------------------------------------------------------------------ the tick

def test_tick_pulls_scores_stores_and_fires_rules(tmp_path, rx):
    app = make_app(public_url=CONSOLE + "/")
    org_id, pid = seed(app, rules=RULES,
                       dest={"teams_url": rx.url + "/teams", "webhook_url": rx.url + "/hook"})
    now = now_utc()
    t0 = monitoring._epoch(now)
    v = Recording(tmp_path)
    v.add("c1", t0 - 600, "a1", BARGE)
    v.add("c2", t0 - 300, "a2", DEAD)
    (res,) = tick(app, v, now)
    assert res["status"] == "ok" and res["calls"] == 2 and res["error"] is None
    assert v.fetches == ["c1", "c2"]                              # oldest first
    assert v.lists[0] == ("vapi", {"api_key": "vk-1"}, t0 - 3600)  # one interval back
    rows = calls(app, pid)
    assert set(rows) == {"c1", "c2"}
    assert rows["c1"].score == 0.0 and rows["c1"].stack == "vapi" and rows["c1"].agent_id == "a1"
    assert rows["c1"].report_path is None                         # scratch files are gone
    assert "barge-in" in rows["c1"].incident_types
    assert rows["c1"].alerts_fired == ["talk-over", "low-score"]
    assert "low-score" in rows["c2"].alerts_fired
    assert res["alerts"] == sum(len(r.alerts_fired) for r in rows.values())
    # usage: one scored call each, stamped with the tick time
    assert usage_count(app, org_id) == 2
    # Teams card links to the stored call's console page
    cards = rx.bodies("/teams")
    first = cards[0]
    assert first["@type"] == "MessageCard" and first["title"] == "Hotato alert: talk-over"
    assert first["potentialAction"][0]["targets"][0]["uri"] == (
        f"{CONSOLE}/p/{pid}/calls/{rows['c1'].id}")
    hooks = rx.bodies("/hook")
    assert {h["call_id"] for h in hooks} == {"c1", "c2"}
    assert hooks[0]["kind"] == "monitor-alert" and hooks[0]["artifacts"]["report"].startswith(
        f"{CONSOLE}/p/{pid}/calls/")
    row = monitor_row(app, pid)
    assert (row.last_status, row.last_calls, row.last_alerts) == ("ok", 2, res["alerts"])
    assert row.last_run_at == now and row.last_error is None
    assert row.cursor == t0 - 300
    assert row.next_run_at == now + dt.timedelta(hours=1)
    assert row.state["pending"] == {}


def test_tick_is_idempotent_by_claim_and_cursor(tmp_path):
    app = make_app()
    _, pid = seed(app)
    now = now_utc()
    t0 = monitoring._epoch(now)
    v = Recording(tmp_path)
    v.add("c1", t0 - 600, None, DEAD)
    assert [r["calls"] for r in tick(app, v, now)] == [1]
    # the same tick again (or an overlapping one): nothing is due
    assert tick(app, v, now) == []
    assert tick(app, v, now + dt.timedelta(minutes=30)) == []
    # the next interval lists from the cursor and stores nothing twice
    (res,) = tick(app, v, now + dt.timedelta(minutes=61))
    assert res["status"] == "ok" and res["calls"] == 0
    assert v.lists[-1][2] == t0 - 600
    v.add("c2", t0 + 120, None, DEAD)
    (res,) = tick(app, v, now + dt.timedelta(minutes=125))
    assert res["calls"] == 1 and v.fetches == ["c1", "c2"]
    assert set(calls(app, pid)) == {"c1", "c2"}


def test_retry_counts_and_rule_state_persist_across_ticks(tmp_path, rx):
    """Nested monitor state (fetch attempts, rule history) is saved every run, not
    only the first: a call with no recording is stored unscored after the last try."""
    app = make_app()
    _, pid = seed(app, rules=[{"id": "w", "when": {"metric": "score", "op": "<", "value": 50},
                               "window": {"calls": 3, "min_hits": 2}, "channels": ["webhook"],
                               "cooldown_min": 0}],
                  dest={"webhook_url": rx.url + "/hook"})
    now = now_utc()
    t0 = monitoring._epoch(now)
    v = Recording(tmp_path)
    v.add("late", t0 - 600, "a1", ValueError("no recording yet"))
    last = mon.MAX_FETCH_ATTEMPTS - 1
    for k in range(last):
        if k == last - 1:
            v.add("bad", t0 - 500, "a1", DEAD)                   # first hit of the window
        tick(app, v, now + dt.timedelta(minutes=61 * k))
        assert monitor_row(app, pid).state["pending"]["late"]["attempts"] == k + 1
    assert calls(app, pid)["bad"].alerts_fired == []             # 1 hit: below min_hits
    assert monitor_row(app, pid).state["rules"]["w|a1"]["history"] == [True]
    v.add("bad2", t0 - 400, "a1", DEAD)
    (res,) = tick(app, v, now + dt.timedelta(minutes=61 * last))
    rows = calls(app, pid)
    assert rows["late"].score is None and rows["late"].alerts_fired == []
    assert rows["bad2"].alerts_fired == ["w"]                    # 2 of the last 3 hit
    assert [b["call_id"] for b in rx.bodies("/hook")] == ["bad2"]
    row = monitor_row(app, pid)
    assert row.state["rules"]["w|a1"]["history"] == [True, True]
    assert row.state["pending"] == {}


def test_schedules_off_and_daily(tmp_path):
    app = make_app()
    _, off = seed(app, schedule="off")
    _, daily = seed(app, schedule="daily", name="Daily")
    now = now_utc()
    v = Recording(tmp_path)
    (res,) = tick(app, v, now)
    assert res["project_id"] == daily
    assert monitor_row(app, daily).next_run_at == now + dt.timedelta(days=1)
    assert monitor_row(app, off).last_run_at is None
    assert v.lists[0][2] == monitoring._epoch(now) - 86400


def test_twilio_connection_pulls_with_sid_and_token(tmp_path):
    app = make_app()
    sid = "AC" + "0" * 32
    seed(app, provider="twilio", key=f"{sid}:tok-1")
    v = Recording(tmp_path)
    (res,) = tick(app, v, now_utc())
    assert res["status"] == "ok"
    assert v.lists[0][:2] == ("twilio", {"account_sid": sid, "auth_token": "tok-1"})


# --------------------------------------------------------------- plan limits

def test_free_org_at_its_limit_is_skipped_with_one_notice(tmp_path, rx):
    app = make_app(plans=True, public_url=CONSOLE)
    org_id, pid = seed(app, plan="free", rules=RULES,
                       dest={"slack_url": rx.url + "/slack", "webhook_url": rx.url + "/hook",
                             "pagerduty_key": "PDKEY"})
    now = now_utc()
    fill_usage(app, org_id, pid, 500, now)
    v = Recording(tmp_path)
    v.add("c1", monitoring._epoch(now) - 60, None, DEAD)
    (res,) = tick(app, v, now)
    assert res["status"] == "limit" and res["calls"] == 0
    assert res["error"] == "plan limit reached: 500 of 500 scored calls this month"
    assert v.lists == [] and v.fetches == []             # no pull at all
    (slack,) = rx.bodies("/slack")
    assert slack["blocks"][0]["text"]["text"] == "Hotato monitor: plan limit reached"
    assert f"{CONSOLE}/billing" in slack["text"]
    (hook,) = rx.bodies("/hook")
    assert hook["kind"] == "monitor-notice"
    assert monitor_row(app, pid).limit_notice == f"{now:%Y-%m}"
    # later runs in the same month: still skipped, no second notice
    for h in (1, 2, 3):
        (res,) = tick(app, v, now + dt.timedelta(hours=h, minutes=1))
        assert res["status"] == "limit"
    assert len(rx.posts) == 2
    assert calls(app, pid) == {} and usage_count(app, org_id) == 500


def test_limit_notice_is_marked_only_once_delivered(tmp_path, rx, monkeypatch):
    app = make_app(plans=True)
    org_id, pid = seed(app, plan="free", dest={"webhook_url": rx.url + "/hook"})
    now = now_utc()
    fill_usage(app, org_id, pid, 500, now)
    v = Recording(tmp_path)
    tried = []
    monkeypatch.setattr(mon, "send_notice", lambda *a, **kw: tried.append(1) or [])
    (res,) = tick(app, v, now)
    assert res["status"] == "limit" and len(tried) == 1
    assert monitor_row(app, pid).limit_notice is None    # nothing accepted it
    assert any("not delivered" in n for n in res["notes"])
    monkeypatch.undo()
    (res,) = tick(app, v, now + dt.timedelta(hours=1, minutes=1))
    assert [b["kind"] for b in rx.bodies("/hook")] == ["monitor-notice"]
    assert monitor_row(app, pid).limit_notice == f"{now:%Y-%m}"
    assert "limit notice sent to webhook" in res["notes"]


def test_free_org_near_its_limit_takes_only_the_room_left(tmp_path, rx):
    app = make_app(plans=True)
    org_id, pid = seed(app, plan="free", dest={"webhook_url": rx.url + "/hook"})
    now = now_utc()
    t0 = monitoring._epoch(now)
    fill_usage(app, org_id, pid, 498, now)
    v = Recording(tmp_path)
    for i, cid in enumerate(("old", "mid", "new")):
        v.add(cid, t0 - 900 + 100 * i, None, DEAD)
    (res,) = tick(app, v, now)
    assert res["status"] == "ok" and res["calls"] == 2
    assert set(calls(app, pid)) == {"old", "mid"}          # the oldest calls, in order
    assert monitor_row(app, pid).cursor == t0 - 800         # "new" is pulled after an upgrade
    assert usage_count(app, org_id) == 500
    (res,) = tick(app, v, now + dt.timedelta(minutes=61))
    assert res["status"] == "limit"
    assert [b["kind"] for b in rx.bodies("/hook")] == ["monitor-notice"]


def test_pro_org_past_its_allowance_keeps_running(tmp_path):
    app = make_app(plans=True)
    org_id, pid = seed(app, plan="pro")
    now = now_utc()
    fill_usage(app, org_id, pid, 5000, now)
    v = Recording(tmp_path)
    v.add("c1", monitoring._epoch(now) - 60, None, DEAD)
    (res,) = tick(app, v, now)
    assert res["status"] == "ok" and res["calls"] == 1     # overage, never a stop


# ------------------------------------------------------------------- channels

def test_email_alert_through_the_stub_relay(tmp_path, monkeypatch):
    monkeypatch.setenv("HOTATO_SMTP_HOST", "smtp.example")
    monkeypatch.setenv("HOTATO_SMTP_USER", "alerts")
    monkeypatch.setenv("HOTATO_SMTP_PASSWORD", "SMTPSEKRET")
    monkeypatch.setenv("HOTATO_SMTP_FROM", "hotato@example.com")
    FakeSMTP.instances, FakeSMTP.fail_on = [], None
    monkeypatch.setattr(mon.smtplib, "SMTP", FakeSMTP)
    app = make_app(public_url=CONSOLE)
    _, pid = seed(app, rules=[{"id": "crit", "when": {"incident_type": "any",
                                                      "severity_at_least": "critical"},
                               "window": None, "channels": ["email"], "cooldown_min": 0}],
                  dest={"email_to": "ops@example.com"})
    v = Recording(tmp_path)
    v.add("c1", monitoring._epoch(now_utc()) - 60, "a1", BARGE)
    (res,) = tick(app, v, now_utc())
    assert res["alerts"] == 1
    (srv,) = FakeSMTP.instances
    assert srv.host == "smtp.example" and srv.port == mon.DEFAULT_SMTP_PORT
    assert [s[0] for s in srv.steps] == ["ehlo", "starttls", "ehlo", "login", "send"]
    (msg,) = srv.sent
    assert msg["To"] == "ops@example.com" and msg["Subject"] == "Hotato alert: crit on call c1"
    pk = calls(app, pid)["c1"].id
    assert f"Open in the console: {CONSOLE}/p/{pid}/calls/{pk}" in msg.get_content()


EMAIL_RULES = [{"id": "crit", "when": {"incident_type": "any", "severity_at_least": "critical"},
                "window": None, "channels": ["email", "webhook"], "cooldown_min": 0}]


def _smtp(monkeypatch):
    monkeypatch.setenv("HOTATO_SMTP_HOST", "smtp.example")
    monkeypatch.setenv("HOTATO_SMTP_FROM", "hotato@example.com")
    FakeSMTP.instances, FakeSMTP.fail_on = [], None
    monkeypatch.setattr(mon.smtplib, "SMTP", FakeSMTP)


def _add_project(app, org_id, dest):
    with app.state.sessions() as db:
        proj = m.Project(org_id=org_id, name="Second")
        db.add(proj)
        db.flush()
        db.add(m.Connection(project_id=proj.id, provider="vapi",
                            secret_enc=app.state.vault.encrypt("vk-2")))
        db.add(m.ProjectRules(project_id=proj.id, rules=schemas.validate_rules(EMAIL_RULES)))
        row = m.ProjectMonitor(project_id=proj.id, schedule="hourly", provider="vapi", state={})
        monitoring.save_destinations(app.state.vault, row, schemas.validate_destinations(dest))
        db.add(row)
        db.commit()
        return proj.id


def test_email_alerts_are_capped_per_org_per_utc_day(tmp_path, rx, monkeypatch, caplog):
    _smtp(monkeypatch)
    monkeypatch.setenv(monitoring.ENV_EMAIL_DAILY_CAP, "3")
    app = make_app()
    dest = {"email_to": "ops@example.com", "webhook_url": rx.url + "/hook"}
    org_id, pid = seed(app, rules=EMAIL_RULES, dest=dest)
    pid2 = _add_project(app, org_id, dest)
    other_org, _ = seed(app, rules=EMAIL_RULES, dest=dest)   # another organisation
    now = now_utc()
    t0 = monitoring._epoch(now)
    v = Recording(tmp_path)
    for i in range(2):
        v.add(f"c{i}", t0 - 600 + i, "a1", BARGE)
    caplog.set_level("WARNING", logger="hotato.cloud.monitoring")
    res = {r["project_id"]: r for r in tick(app, v, now)}
    # three projects each alert twice; the org's two projects share a cap of 3 emails
    assert len(rx.bodies("/hook")) == 6                       # webhook unaffected
    assert len(FakeSMTP.instances) == 5                       # 3 for the org + 2 for the other
    assert res[pid]["alerts"] == 2 and res[pid2]["alerts"] == 2   # webhook still delivered
    capped = [r for r in (res[pid], res[pid2]) if any("daily cap of 3" in n for n in r["notes"])]
    assert len(capped) == 1
    logs = [r for r in caplog.records if "daily cap" in r.getMessage()]
    assert len(logs) == 1 and org_id in logs[0].getMessage()
    assert monitoring.email_sent_today(app.state.sessions(), org_id, f"{now:%Y-%m-%d}") == (3, True)
    assert monitoring.email_sent_today(app.state.sessions(), other_org,
                                       f"{now:%Y-%m-%d}")[0] == 2
    # later the same UTC day: no email for the org, logged once only
    v.add("c9", t0 + 60, "a1", BARGE)
    tick(app, v, now + dt.timedelta(hours=1, minutes=1))
    assert len(FakeSMTP.instances) == 6                       # only the other org's
    assert len([r for r in caplog.records if "daily cap" in r.getMessage()]) == 1
    # the next UTC day: email resumes
    v.add("c10", t0 + 12 * 3600, "a1", BARGE)
    tick(app, v, dt.datetime(2026, 11, 11, 0, 30))
    assert len(FakeSMTP.instances) == 6 + 3


def test_email_cap_env(monkeypatch):
    monkeypatch.delenv(monitoring.ENV_EMAIL_DAILY_CAP, raising=False)
    assert monitoring.email_daily_cap() == 200
    for raw, want in (("50", 50), ("0", 0), ("-4", 0), ("lots", 200), (" ", 200)):
        monkeypatch.setenv(monitoring.ENV_EMAIL_DAILY_CAP, raw)
        assert monitoring.email_daily_cap() == want


def test_a_rule_channel_without_a_destination_is_a_note(tmp_path):
    app = make_app()
    seed(app, rules=[{"id": "r", "when": {"metric": "score", "op": "<", "value": 50},
                      "window": None, "channels": ["slack"], "cooldown_min": 0},
                     {"id": "odd", "when": {"metric": "mood", "op": "<", "value": 1},
                      "window": None, "channels": ["slack"], "cooldown_min": 0}])
    v = Recording(tmp_path)
    v.add("c1", monitoring._epoch(now_utc()) - 60, None, DEAD)
    (res,) = tick(app, v, now_utc())
    assert res["status"] == "ok" and res["alerts"] == 0
    assert "a rule sends to slack but no slack destination is saved" in res["notes"]
    assert any(n.startswith("rule odd is not evaluated") for n in res["notes"])


def test_private_webhook_is_not_used_without_private_targets(tmp_path):
    app = make_app(private_targets=False)
    _, pid = seed(app, dest={"webhook_url": "http://127.0.0.1:9/hook"})
    (res,) = tick(app, Recording(tmp_path), now_utc())
    assert res["status"] == "ok"
    assert res["notes"] == ["JSON webhook URL reaches a loopback or private-network host "
                            "and is not used"]
    assert monitor_row(app, pid).state["notes"] == res["notes"]


# --------------------------------------------------------------------- errors

def test_vendor_error_is_recorded_redacted_and_other_projects_run(tmp_path):
    app = make_app()
    _, bad = seed(app, key="vk-SEKRET", name="Bad")
    _, good = seed(app, key="vk-good", name="Good")
    v = Recording(tmp_path)
    orig = v.lister

    def lister(stack, creds, since=None, limit=50):
        if creds["api_key"] == "vk-SEKRET":
            raise RuntimeError("list failed: https://api.vapi.ai/call?token=abc (vk-SEKRET)")
        return orig(stack, creds, since=since, limit=limit)

    now = now_utc()
    res = monitoring.run_due_monitors(now, state=app.state, lister=lister, fetcher=v.fetcher)
    by = {r["project_id"]: r for r in res}
    assert by[good]["status"] == "ok"
    assert by[bad]["status"] == "error"
    err = monitor_row(app, bad).last_error
    assert "list failed" in err and "vk-SEKRET" not in err and "token=abc" not in err
    assert monitor_row(app, bad).cursor is None
    # an erroring project waits for its next interval like any other: no retry storm
    assert monitoring.run_due_monitors(now + dt.timedelta(minutes=5), state=app.state,
                                       lister=lister, fetcher=v.fetcher) == []


def test_missing_connection_and_suspended_workspace(tmp_path):
    app = make_app()
    _, none = seed(app, provider=None, name="None")
    _, susp = seed(app, status="suspended", name="Suspended")
    res = {r["project_id"]: r for r in tick(app, Recording(tmp_path), now_utc())}
    assert res[none]["status"] == "error" and "no connection" in res[none]["error"]
    assert res[susp]["status"] == "skipped"


def test_core_rules_maps_cloud_severities_and_skips_what_it_cannot_evaluate():
    rules, skipped = monitoring.core_rules([
        {"id": "a", "when": {"incident_type": "barge_in", "severity_at_least": "high"},
         "window": {"calls": 5, "min_hits": 2}, "channels": ["teams"], "cooldown_min": 5},
        {"id": "b", "when": {"incident_type": "dead-air", "severity_at_least": "low"},
         "window": None, "channels": ["email"], "cooldown_min": 0},
        {"id": "c", "when": {"metric": "nope", "op": "<", "value": 1}, "window": None,
         "channels": ["slack"], "cooldown_min": 0},
        {"id": "d", "when": {"metric": "score", "op": "<", "value": 1}, "window": None,
         "channels": [], "cooldown_min": 0},
    ])
    assert [r["id"] for r in rules] == ["a", "b"] and skipped == ["c", "d"]
    assert rules[0]["when"] == {"incident_type": "barge-in", "severity_at_least": "critical"}
    assert rules[1]["when"]["severity_at_least"] == "warning"
    assert rules[0]["window"] == {"calls": 5, "min_hits": 2}


def test_monitor_tick_command(tmp_path, monkeypatch, capsys):
    from hotato.cloud.cli import main

    monkeypatch.setenv("HOTATO_CLOUD_SECRET", SECRET)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{tmp_path / 'tick.sqlite3'}")
    assert main(["monitor-tick"]) == 0
    assert capsys.readouterr().out.startswith("monitor-tick: 0 project run(s) (none due)")
    monkeypatch.delenv("HOTATO_CLOUD_SECRET")
    assert main(["monitor-tick"]) == 2


# -------------------------------------------------------------------- console

class Browser:
    def __init__(self, app):
        self.app = app
        self.c = TestClient(app, follow_redirects=False)

    def csrf(self, path="/login"):
        return CSRF_RE.search(self.c.get(path).text).group(1)

    def post(self, path, data, form_page=None):
        return self.c.post(path, data=dict(data, csrf_token=self.csrf(form_page or path)))

    def signup(self, email, org="Acme"):
        r = self.post("/signup", {"email": email, "password": PW, "org_name": org})
        assert r.status_code == 303, r.text
        self.pid = re.search(r"/p/([0-9a-f]+)/", r.headers["location"]).group(1)
        with self.app.state.sessions() as db:
            self.org_id = db.get(m.Project, self.pid).org_id
        return self

    def login(self, email):
        r = self.post("/login", {"email": email, "password": PW})
        assert r.status_code == 303, r.text
        return self


def add_member(app, org_id, email, role):
    from hotato.cloud.web import _create_account

    with app.state.sessions() as db:
        u = _create_account(db, email, PW)
        db.add(m.Membership(org_id=org_id, user_id=u.id, role=role))
        db.commit()
    return Browser(app).login(email)


def test_console_monitor_settings_and_last_run(tmp_path):
    app = make_app()
    b = Browser(app).signup("owner@example.com")
    p = f"/p/{b.pid}"
    page = b.c.get(f"{p}/alerts")
    assert page.status_code == 200 and "Scheduled monitor" in page.text
    # the controls live under Settings > Connections; Alerts shows the status
    assert f'action="{p}/alerts/monitor"' not in page.text and f"{p}/settings#monitor" in page.text
    page = b.c.get(f"{p}/settings").text
    assert 'id="monitor"' in page and f'action="{p}/settings/monitor"' in page
    # no connection yet (the old Alerts URL still accepts the form)
    r = b.post(f"{p}/alerts/monitor", {"schedule": "hourly", "provider": ""},
               form_page=f"{p}/settings")
    assert r.status_code == 400 and "Save a Vapi, Retell or Twilio key" in r.text
    assert b.post(f"{p}/settings/connections", {"provider": "vapi", "api_key": "vk-1"},
                  form_page=f"{p}/settings").status_code == 303
    assert b.post(f"{p}/settings/monitor", {"schedule": "weekly", "provider": ""},
                  form_page=f"{p}/settings").status_code == 400
    assert b.post(f"{p}/settings/monitor", {"schedule": "hourly", "provider": "retell"},
                  form_page=f"{p}/settings").status_code == 400
    r = b.post(f"{p}/settings/monitor", {"schedule": "hourly", "provider": ""},
               form_page=f"{p}/settings")
    assert r.status_code == 303 and r.headers["location"] == f"{p}/settings?monitor_saved=1#monitor"
    row = monitor_row(app, b.pid)
    assert (row.schedule, row.provider, row.next_run_at) == ("hourly", "vapi", None)
    page = b.c.get(f"{p}/settings?monitor_saved=1").text
    assert "Monitor settings saved." in page and "Every hour" in page
    assert "Every hour" in b.c.get(f"{p}/alerts").text
    r = b.c.get(f"{p}/alerts/monitor")
    assert r.status_code == 303 and r.headers["location"] == f"{p}/settings#monitor"
    # a run shows its time, calls, alerts and status
    now = now_utc()
    v = Recording(tmp_path)
    v.add("c1", monitoring._epoch(now) - 60, None, DEAD)
    (res,) = tick(app, v, now)
    page = b.c.get(f"{p}/alerts").text
    assert "Last run" in page and "Calls pulled" in page and "Alerts fired" in page
    assert '<dd>1</dd>' in page and ">ok<" in page
    # a vendor error is shown
    with app.state.sessions() as db:
        db.get(m.ProjectMonitor, b.pid).next_run_at = None
        db.commit()
    monitoring.run_due_monitors(now, state=app.state, fetcher=v.fetcher,
                                lister=lambda *a, **k: (_ for _ in ()).throw(
                                    RuntimeError("vendor down")))
    page = b.c.get(f"{p}/alerts").text
    assert "Error" in page and "vendor down" in page and ">error<" in page
    assert "vendor down" in b.c.get(f"{p}/settings").text
    # switching off keeps the history; a new connection starts from a fresh cursor
    assert b.post(f"{p}/alerts/monitor", {"schedule": "off", "provider": "vapi"},
                  form_page=f"{p}/settings").status_code == 303
    assert monitor_row(app, b.pid).schedule == "off"


def test_console_destinations_keep_secrets_hidden(tmp_path):
    app = make_app()
    b = Browser(app).signup("owner@example.com")
    p = f"/p/{b.pid}"
    secret_url = "https://hooks.slack.example/T000/B000/secretpath"
    r = b.post(f"{p}/alerts/destinations",
               {"slack_url": secret_url, "pagerduty_key": "PDKEY", "email_to": "ops@example.com"},
               form_page=f"{p}/alerts")
    assert r.status_code == 303 and r.headers["location"].endswith("dest_saved=1")
    vault = app.state.vault
    assert monitoring.load_destinations(vault, monitor_row(app, b.pid)) == {
        "slack_url": secret_url, "pagerduty_key": "PDKEY", "email_to": ["ops@example.com"]}
    page = b.c.get(f"{p}/alerts?dest_saved=1").text
    assert "Destinations saved." in page and "secretpath" not in page and "PDKEY" not in page
    assert 'value="ops@example.com"' in page and "Remove the saved value" in page
    # blank secret fields keep what is saved; the email list is replaced as typed
    assert b.post(f"{p}/alerts/destinations", {"teams_url": "https://teams.example/hook",
                                               "email_to": "a@example.com, b@example.com"},
                  form_page=f"{p}/alerts").status_code == 303
    saved = monitoring.load_destinations(vault, monitor_row(app, b.pid))
    assert saved["slack_url"] == secret_url and saved["teams_url"] == "https://teams.example/hook"
    assert saved["email_to"] == ["a@example.com", "b@example.com"]
    # a remove box clears one; clearing everything leaves nothing stored
    assert b.post(f"{p}/alerts/destinations",
                  {"clear_slack_url": "1", "clear_teams_url": "1", "clear_pagerduty_key": "1",
                   "email_to": ""}, form_page=f"{p}/alerts").status_code == 303
    assert monitor_row(app, b.pid).destinations_enc is None
    # bad input is refused with the field named, and nothing changes
    r = b.post(f"{p}/alerts/destinations", {"teams_url": "ftp://teams.example/x"},
               form_page=f"{p}/alerts")
    assert r.status_code == 400 and "Microsoft Teams incoming-webhook URL" in r.text
    r = b.post(f"{p}/alerts/destinations", {"email_to": "ops@example.com, nope"},
               form_page=f"{p}/alerts")
    assert r.status_code == 400 and "Email recipients" in r.text
    assert monitor_row(app, b.pid).destinations_enc is None


def test_console_refuses_a_private_webhook_when_private_targets_are_off():
    app = make_app(private_targets=False)
    b = Browser(app).signup("owner@example.com")
    p = f"/p/{b.pid}"
    r = b.post(f"{p}/alerts/destinations", {"webhook_url": "http://127.0.0.1:8080/hook"},
               form_page=f"{p}/alerts")
    assert r.status_code == 400 and "loopback or private-network" in r.text
    r = b.post(f"{p}/alerts/destinations", {"webhook_url": "https://hooks.example.com/x"},
               form_page=f"{p}/alerts")
    assert r.status_code == 200 and "signing secret" in r.text   # shown once, on first save


def test_only_owners_change_the_monitor_and_destinations():
    app = make_app()
    owner = Browser(app).signup("owner@example.com")
    p = f"/p/{owner.pid}"
    for role in ("member", "viewer"):
        b = add_member(app, owner.org_id, f"{role}@example.com", role)
        page = b.c.get(f"{p}/alerts")
        assert page.status_code == 200 and "Scheduled monitor" in page.text
        assert f'action="{p}/alerts/monitor"' not in page.text
        assert f'action="{p}/settings/monitor"' not in b.c.get(f"{p}/settings").text
        for path in (f"{p}/alerts/monitor", f"{p}/settings/monitor"):
            assert b.post(path, {"schedule": "hourly", "provider": ""},
                          form_page=f"{p}/alerts").status_code == 403
        assert b.post(f"{p}/alerts/destinations", {"email_to": "x@example.com"},
                      form_page=f"{p}/alerts").status_code == 403
    assert monitor_row(app, owner.pid) is None


def test_off_row_runs_alert_through_the_saved_destinations(tmp_path, rx):
    """A webhook call (or a pull from another connection) runs on a scratch row;
    the project's saved destinations still receive its alerts."""
    app = make_app(public_url=CONSOLE + "/")
    _, pid = seed(app, rules=RULES, dest={"webhook_url": rx.url + "/hook"})
    now = now_utc()
    created = monitoring._epoch(now) - 60
    v = Recording(tmp_path)
    v.add("w1", created, "a1", DEAD)
    with app.state.sessions() as db:
        res = monitoring.run_now(app.state, db, pid, "vapi", now,
                                 items=[{"id": "w1", "created": created, "agent_id": "a1"}],
                                 fetcher=v.fetcher)
    assert res["status"] == "ok" and res["alerts"] >= 1, res
    assert "low-score" in calls(app, pid)["w1"].alerts_fired
    assert rx.bodies("/hook")
    assert monitor_row(app, pid).last_run_at is None             # the monitor's own row untouched
