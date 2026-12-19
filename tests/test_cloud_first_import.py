"""hotato cloud, the first import: on connecting a platform the owner chooses how far
back it goes (7, 30, 90 days, a date, or none) and which agents. Offline: the vendor
is a fake that records what it was asked."""

from __future__ import annotations

import time

import pytest

for _mod in ("fastapi", "sqlalchemy", "jinja2", "argon2", "cryptography", "httpx", "multipart"):
    pytest.importorskip(_mod)

from sqlalchemy import select  # noqa: E402

from hotato.cloud import db as m  # noqa: E402
from hotato.cloud import monitoring  # noqa: E402
from tests.monitor_fixtures import BARGE, DEAD  # noqa: E402
from tests.test_cloud_connect import conn_rows, make  # noqa: E402
from tests.test_cloud_firstrun import stored  # noqa: E402
from tests.test_cloud_monitor import Browser, Recording, add_member  # noqa: E402

DAY = 86400


def vendor(tmp_path):
    v = Recording(tmp_path)
    now = time.time()
    v.add("new", now - 600, "asst-1", BARGE)
    v.add("d20", now - 20 * DAY, "asst-2", DEAD)
    v.add("d60", now - 60 * DAY, "asst-1", DEAD)
    return v


def connect(b, extra=None, page="onboarding"):
    p = f"/p/{b.pid}"
    data = {"provider": "vapi", "api_key": "vk-good", **(extra or {})}
    path = f"{p}/onboarding/connection" if page == "onboarding" else f"{p}/settings/connections"
    return b.post(path, data, form_page=f"{p}/{page}")


def test_the_default_import_still_reaches_back_seven_days(tmp_path, monkeypatch):
    instant = m.utcnow()
    now = monitoring._epoch(instant)
    monkeypatch.setattr(m, "utcnow", lambda: instant)
    monkeypatch.setattr(time, "time", lambda: now)
    v = vendor(tmp_path)
    app = make(vendor=v)
    b = Browser(app).signup("o@example.com")
    assert connect(b).status_code == 303
    assert set(stored(app, b.pid)) == {"new"}
    assert v.lists[0][2] == now - 7 * DAY


def test_thirty_days_reaches_a_call_twenty_days_old_and_not_sixty(tmp_path):
    v = vendor(tmp_path)
    app = make(vendor=v)
    b = Browser(app).signup("o@example.com")
    r = connect(b, {"import_window": "30d"})
    assert r.status_code == 303 and "job=" in r.headers["location"]
    assert set(stored(app, b.pid)) == {"new", "d20"}
    page = b.c.get(r.headers["location"]).text
    assert "Pulled 2 calls from Vapi" in page


def test_ninety_days_and_a_chosen_date(tmp_path):
    v = vendor(tmp_path)
    app = make(vendor=v)
    b = Browser(app).signup("o@example.com")
    connect(b, {"import_window": "90d"})
    assert set(stored(app, b.pid)) == {"new", "d20", "d60"}
    app2 = make(vendor=vendor(tmp_path))
    b2 = Browser(app2).signup("p@example.com")
    day = time.strftime("%Y-%m-%d", time.gmtime(time.time() - 30 * DAY))
    connect(b2, {"import_window": "custom", "import_since": day})
    assert set(stored(app2, b2.pid)) == {"new", "d20"}


@pytest.mark.parametrize("window,since", [
    ("custom", ""), ("custom", "next week"), ("custom", "2999-01-01"),
    ("custom", "2001-01-01"), ("forever", "")])
def test_a_bad_window_is_refused_and_the_key_is_not_saved(tmp_path, window, since):
    app = make(vendor=vendor(tmp_path))
    b = Browser(app).signup("o@example.com")
    r = connect(b, {"import_window": window, "import_since": since})
    assert r.status_code == 400 and 'role="alert"' in r.text
    assert conn_rows(app, b.pid) == [] and stored(app, b.pid) == {}


def test_skipping_the_history_starts_from_now(tmp_path, monkeypatch):
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    v = vendor(tmp_path)
    app = make(vendor=v)
    b = Browser(app).signup("o@example.com")
    r = connect(b, {"import_window": "skip"})
    assert r.status_code == 303 and "job=" not in r.headers["location"]
    assert stored(app, b.pid) == {} and v.lists == []
    with app.state.sessions() as db:
        mon = db.get(m.ProjectMonitor, b.pid)
        assert mon.cursor == now
        assert mon.schedule == "hourly" and mon.provider == "vapi"


def test_only_the_chosen_agents_are_imported(tmp_path):
    v = vendor(tmp_path)
    app = make(vendor=v)
    b = Browser(app).signup("o@example.com")
    connect(b, {"import_window": "90d", "import_agent": "asst-2"})
    assert set(stored(app, b.pid)) == {"d20"}


def test_the_first_import_says_when_it_hit_its_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(monitoring, "FIRST_IMPORT_LIMIT", 2)
    app = make(vendor=vendor(tmp_path))
    b = Browser(app).signup("o@example.com")
    r = connect(b, {"import_window": "90d"})
    page = b.c.get(r.headers["location"]).text
    assert "stopped at 2 calls" in page and "shorter window" in page
    assert len(stored(app, b.pid)) == 2


def test_the_job_counts_the_calls_stored_so_far(tmp_path):
    app = make(vendor=vendor(tmp_path))
    b = Browser(app).signup("o@example.com")
    connect(b, {"import_window": "90d"})
    with app.state.sessions() as db:
        job = db.scalars(select(m.Job)).first()
        assert job.progress["done"] == 3 and job.payload["since"] == "90d"
    doc = b.c.get(f"/p/{b.pid}/jobs/{job.id}").json()
    assert doc["done"] == 3


def test_choosing_agents_first_saves_the_key_and_waits(tmp_path):
    v = vendor(tmp_path)
    app = make(vendor=v)
    app.state.agent_lister = lambda provider, key: [
        {"id": "asst-1", "name": "Front desk"}, {"id": "asst-2", "name": "Billing"}]
    b = Browser(app).signup("o@example.com")
    p = f"/p/{b.pid}"
    page = b.c.get(f"{p}/onboarding?provider=vapi").text
    assert "Last 30 days" in page and "Let me choose agents" in page
    r = connect(b, {"import_window": "90d", "import_pick": "1"})
    assert r.status_code == 303 and "job=" not in r.headers["location"]
    assert len(conn_rows(app, b.pid)) == 1 and stored(app, b.pid) == {}
    with app.state.sessions() as db:
        assert db.get(m.ProjectMonitor, b.pid) is None or \
            db.get(m.ProjectMonitor, b.pid).schedule == "off"
    page = b.c.get(r.headers["location"]).text
    assert "Front desk" in page and "Billing" in page and "Start the first import" in page
    r = b.post(f"{p}/onboarding/import", {"provider": "vapi", "import_window": "90d",
                                          "import_agent": "asst-1"}, form_page=f"{p}/onboarding")
    assert r.status_code == 303 and "job=" in r.headers["location"]
    assert set(stored(app, b.pid)) == {"new", "d60"}
    page = b.c.get(r.headers["location"]).text
    assert "Start the first import" not in page


def test_a_platform_that_lists_no_agents_says_so(tmp_path):
    app = make(vendor=vendor(tmp_path))
    b = Browser(app).signup("o@example.com")
    page = b.c.get(f"/p/{b.pid}/onboarding?provider=bland").text
    assert "Last 90 days" in page and "Let me choose agents" not in page


def test_the_import_route_is_closed_to_other_projects_and_viewers(tmp_path):
    app = make(vendor=vendor(tmp_path))
    owner = Browser(app).signup("o@example.com")
    outsider = Browser(app).signup("x@example.com", org="Other")
    viewer = add_member(app, owner.org_id, "v@example.com", "viewer")
    connect(owner, {"import_window": "skip"})
    p = f"/p/{owner.pid}"
    body = {"provider": "vapi", "import_window": "30d"}
    assert outsider.post(f"{p}/onboarding/import", body,
                         form_page=f"/p/{outsider.pid}/onboarding").status_code == 404
    assert viewer.post(f"{p}/onboarding/import", body, form_page=f"{p}/onboarding").status_code == 403
    assert owner.c.post(f"{p}/onboarding/import", data=body).status_code == 403   # no CSRF token
    assert stored(app, owner.pid) == {}
    # and the owner can
    assert owner.post(f"{p}/onboarding/import", body, form_page=f"{p}/onboarding").status_code == 303


def test_after_a_skip_a_later_pull_takes_only_newer_calls(tmp_path):
    v = vendor(tmp_path)
    app = make(vendor=v)
    b = Browser(app).signup("o@example.com")
    p = f"/p/{b.pid}"
    connect(b, {"import_window": "skip"})
    r = b.post(f"{p}/settings/connections/vapi/pull", {"back": "settings"}, form_page=f"{p}/settings")
    assert r.status_code == 303 and stored(app, b.pid) == {}
    v.add("fresh", time.time() + 30, "asst-1", DEAD)
    b.post(f"{p}/settings/connections/vapi/pull", {"back": "settings"}, form_page=f"{p}/settings")
    assert set(stored(app, b.pid)) == {"fresh"}


def test_a_first_import_that_matches_no_agent_is_not_used_up(tmp_path):
    v = vendor(tmp_path)
    app = make(vendor=v)
    b = Browser(app).signup("o@example.com")
    r = connect(b, {"import_window": "90d", "import_agent": "nobody"})
    page = b.c.get(r.headers["location"]).text
    assert "No call matched those agents" in page and "Choose the range and agents again" in page
    assert stored(app, b.pid) == {}
    with app.state.sessions() as db:
        assert db.get(m.ProjectMonitor, b.pid).cursor is None
    p = f"/p/{b.pid}"
    r = b.post(f"{p}/onboarding/import", {"provider": "vapi", "import_window": "90d",
                                          "import_agent": "asst-2"}, form_page=f"{p}/onboarding")
    assert r.status_code == 303 and set(stored(app, b.pid)) == {"d20"}


def test_a_later_range_imports_the_older_calls_without_duplicates(tmp_path):
    v = vendor(tmp_path)
    app = make(vendor=v)
    b = Browser(app).signup("o@example.com")
    connect(b)                                     # first import: 7 days
    assert set(stored(app, b.pid)) == {"new"}
    with app.state.sessions() as db:
        cur = db.get(m.ProjectMonitor, b.pid).cursor
    r = connect(b, {"import_window": "90d"})
    assert r.status_code == 303
    assert set(stored(app, b.pid)) == {"new", "d20", "d60"}
    with app.state.sessions() as db:
        assert db.get(m.ProjectMonitor, b.pid).cursor == cur       # the monitor's cursor stays
        n = len(list(db.scalars(select(m.Call))))
    assert n == 3
