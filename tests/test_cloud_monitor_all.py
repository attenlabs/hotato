"""The console's scheduled monitor on every saved connection: each platform the
console saves a key for is pollable, a monitor on all connections pulls each in
turn from its own cursor through one rule state, a failing pull is a note, and a
project that never saved rules runs the four default rules.

Offline: provider pulls are a fake lister/fetcher per platform."""

from __future__ import annotations

import pytest

for _mod in ("fastapi", "sqlalchemy", "jinja2", "argon2", "cryptography", "httpx", "multipart"):
    pytest.importorskip(_mod)

from sqlalchemy import select  # noqa: E402

from hotato import capture as cap  # noqa: E402
from hotato.cloud import connections, monitoring  # noqa: E402
from hotato.cloud import db as m  # noqa: E402
from tests.monitor_fixtures import BARGE, DEAD, MONO, FakeVendor  # noqa: E402
from tests.test_cloud_monitor import (  # noqa: E402
    Browser,
    calls,
    make_app,
    monitor_row,
    now_utc,
    seed,
)


def _key(*parts: str) -> str:
    """A credential-shaped test value, built at runtime."""
    return ":".join(parts)


class PerStack:
    """One fake vendor per platform; records (stack, creds, since) per list."""

    def __init__(self, tmp_path, fail=()):
        self.tmp, self.by, self.lists, self.fail = tmp_path, {}, [], set(fail)

    def add(self, stack, cid, created, agent, wav):
        self.by.setdefault(stack, FakeVendor(self.tmp)).add(cid, created, agent, wav)

    def lister(self, stack, creds, since=None, limit=50):
        self.lists.append((stack, dict(creds), since))
        if stack in self.fail:
            raise RuntimeError(f"{stack} is down")
        return self.by.setdefault(stack, FakeVendor(self.tmp)).lister(stack, creds, since, limit)

    def fetcher(self, stack, ident, creds, dest, allow_mono=False):
        return self.by[stack].fetcher(stack, ident, creds, dest, allow_mono=allow_mono)


def _add_conn(app, pid, provider, key):
    with app.state.sessions() as db:
        db.add(m.Connection(project_id=pid, provider=provider,
                            secret_enc=app.state.vault.encrypt(key)))
        db.commit()


def _set_provider(app, pid, provider):
    with app.state.sessions() as db:
        db.get(m.ProjectMonitor, pid).provider = provider
        db.commit()


def _tick(app, vendor, now):
    return monitoring.run_due_monitors(now, state=app.state, lister=vendor.lister,
                                       fetcher=vendor.fetcher)


def test_every_console_platform_is_pollable():
    assert set(monitoring.PROVIDERS) == set(connections.PROVIDERS)
    assert set(monitoring.PROVIDERS) <= set(cap.LIST_STACKS)
    assert monitoring.creds_for("plivo", _key("AID", "tok")) == {"auth_id": "AID",
                                                                 "auth_token": "tok"}
    assert monitoring.creds_for("kore", _key("proj", "kk")) == {"project_id": "proj",
                                                                "api_key": "kk"}
    with pytest.raises(monitoring.MonitorError, match="AUTH_ID:AUTH_TOKEN"):
        monitoring.creds_for("plivo", "no-colon")


def test_all_connections_pull_in_turn_with_their_own_cursors(tmp_path):
    app = make_app()
    vapi_key = "-".join(("vk", "1"))
    _org, pid = seed(app, key=vapi_key, rules=[])
    plivo_key = _key("AID", "ptok")
    _add_conn(app, pid, "plivo", plivo_key)
    _set_provider(app, pid, monitoring.ALL)
    now = now_utc()
    t0 = monitoring._epoch(now)
    v = PerStack(tmp_path)
    v.add("vapi", "v1", t0 - 600, "a", BARGE)
    v.add("plivo", "p1", t0 - 300, "b", MONO)
    (res,) = _tick(app, v, now)
    assert res["status"] == "ok" and res["calls"] == 2
    assert [(s, c) for s, c, _since in v.lists] == [
        ("vapi", {"api_key": vapi_key}), ("plivo", {"auth_id": "AID", "auth_token": "ptok"})]
    rows = calls(app, pid)
    assert rows["v1"].stack == "vapi" and rows["p1"].stack == "plivo"
    assert rows["p1"].score is None                     # plivo is mono: best-effort
    row = monitor_row(app, pid)
    assert row.state["cursors"] == {"vapi": t0 - 600, "plivo": t0 - 300}
    assert row.cursor is None                           # the single-connection cursor is unused
    # the next run lists each connection from its own cursor
    later = now.replace(hour=now.hour + 2)
    v.lists.clear()
    _tick(app, v, later)
    assert [(s, since) for s, _c, since in v.lists] == [("vapi", t0 - 600), ("plivo", t0 - 300)]


def test_several_connections_and_no_choice_pull_all(tmp_path):
    app = make_app()
    _org, pid = seed(app, rules=[])
    _add_conn(app, pid, "retell", "-".join(("rk", "1")))
    _set_provider(app, pid, None)
    v = PerStack(tmp_path)
    (res,) = _tick(app, v, now_utc())
    assert res["status"] == "ok"
    assert [s for s, _c, _since in v.lists] == ["vapi", "retell"]


def test_a_failing_connection_is_a_note_and_the_others_still_run(tmp_path):
    app = make_app()
    _org, pid = seed(app, rules=[])
    _add_conn(app, pid, "retell", "-".join(("rk", "1")))
    _set_provider(app, pid, monitoring.ALL)
    now = now_utc()
    v = PerStack(tmp_path, fail={"retell"})
    v.add("vapi", "v1", monitoring._epoch(now) - 60, "a", BARGE)
    (res,) = _tick(app, v, now)
    assert res["status"] == "ok" and res["calls"] == 1
    assert any(n.startswith("pull failed: Retell: ") and "is down" in n for n in res["notes"])
    v2 = PerStack(tmp_path, fail={"vapi", "retell"})
    with app.state.sessions() as db:
        db.get(m.ProjectMonitor, pid).next_run_at = None
        db.commit()
    (res,) = _tick(app, v2, now)
    assert res["status"] == "error" and "Vapi: " in res["error"] and "Retell: " in res["error"]


def test_a_project_without_saved_rules_runs_the_default_rules(tmp_path):
    app = make_app()
    _org, pid = seed(app)                     # no ProjectRules row
    now = now_utc()
    t0 = monitoring._epoch(now)
    v = PerStack(tmp_path)
    for i in range(10):
        v.add("vapi", f"c{i}", t0 - 3000 + i * 60, "a", DEAD)
    (res,) = _tick(app, v, now)
    assert res["calls"] == 10
    with app.state.sessions() as db:
        events = db.scalars(select(m.AlertEvent).where(m.AlertEvent.project_id == pid)).all()
        fired = sorted(e.rule_id for e in events if e.state == "FIRING")
    assert "dead-air" in fired and "failed-call-rate" in fired
    assert all(e.delivered is None for e in events)      # no destination saved: recorded


def test_console_offers_all_connections_and_shows_the_default_rules(tmp_path):
    app = make_app()
    v = PerStack(tmp_path)   # the first pull each saved key starts stays offline
    app.state.monitor_lister, app.state.monitor_fetcher = v.lister, v.fetcher
    b = Browser(app).signup("owner@example.com")
    p = f"/p/{b.pid}"
    page = b.c.get(f"{p}/alerts").text
    assert "Default rules" in page and "talk-over-rate" in page and "slow-reply-p95" in page
    for provider, key in (("vapi", "-".join(("vk", "1"))), ("retell", "-".join(("rk", "1")))):
        assert b.post(f"{p}/settings/connections", {"provider": provider, "api_key": key},
                      form_page=f"{p}/settings").status_code == 303
    page = b.c.get(f"{p}/settings").text
    assert '<option value="all"' in page and "All saved connections" in page
    r = b.post(f"{p}/settings/monitor", {"schedule": "hourly", "provider": ""},
               form_page=f"{p}/settings")
    assert r.status_code == 303
    assert monitor_row(app, b.pid).provider == monitoring.ALL
    assert "Every saved connection" in b.c.get(f"{p}/settings").text
    assert b.post(f"{p}/settings/monitor", {"schedule": "hourly", "provider": "vapi"},
                  form_page=f"{p}/settings").status_code == 303
    assert monitor_row(app, b.pid).provider == "vapi"
    # saving rules of its own turns the defaults off
    assert b.post(f"{p}/alerts", {"rules_json": "[]"},
                  form_page=f"{p}/alerts").status_code in (200, 303)
    assert "Default rules" not in b.c.get(f"{p}/alerts").text
