"""hotato cloud, the first ten minutes: the project nav, the setup steps a new
project opens on (pick a platform, paste its key, pull calls now), the sample
test, the Agents pages and the end-of-call webhook receiver.

Fully offline: provider pulls and agent lists are fakes injected on app.state,
recordings are the bundled example WAVs, and runs go to a stub executor."""

from __future__ import annotations

import datetime as dt
import re
import time

import pytest

for _mod in ("fastapi", "sqlalchemy", "jinja2", "argon2", "cryptography", "httpx", "multipart"):
    pytest.importorskip(_mod)

from sqlalchemy import func, select  # noqa: E402

from hotato.cloud import agents, connections, jobs, monitoring, schemas, simrun  # noqa: E402
from hotato.cloud import db as m  # noqa: E402
from hotato.cloud.app import create_app  # noqa: E402
from hotato.cloud.config import Settings  # noqa: E402
from tests.monitor_fixtures import BARGE, DEAD  # noqa: E402
from tests.test_cloud_monitor import Browser, Recording, add_member  # noqa: E402

SECRET = "test-secret-test-secret-test-secret"
TOKEN_RE = re.compile(r"hto_[A-Za-z0-9_\-]+")


class QueueOnly(simrun.RunExecutor):
    def __init__(self):
        self.submitted = []

    def submit(self, state, run_pk):
        self.submitted.append(run_pk)


def make_app(vendor=None, agents_by_provider=None, **kw):
    kw.setdefault("allow_signup", True)
    kw.setdefault("private_targets", True)
    kw.setdefault("database_url", "sqlite://")
    ex = QueueOnly()
    app = create_app(Settings.from_env(secret=SECRET, **kw),
                     probe=lambda provider, key: (True, f"{provider} answered HTTP 200"),
                     executor=ex, job_runner=jobs.InlineJobRunner())
    app.state.test_executor = ex
    if vendor is not None:
        app.state.monitor_lister, app.state.monitor_fetcher = vendor.lister, vendor.fetcher
    lists = agents_by_provider or {}

    def lister(provider, key):
        got = lists.get(provider, [])
        if isinstance(got, Exception):
            raise got
        return got

    app.state.agent_lister = lister
    return app


def owner(app):
    return Browser(app).signup("owner@example.com")


def save_key(b, provider="vapi", key="vk-1"):
    p = f"/p/{b.pid}"
    r = b.post(f"{p}/onboarding/connection", {"provider": provider, "api_key": key},
               form_page=f"{p}/onboarding")
    assert r.status_code == 303, r.text
    return r


def seed_key(b, provider="vapi", key="vk-1"):
    """A saved connection without the save route's test and backfill pull, for tests of
    what happens when no pull has run yet (webhook-only projects, retry queues)."""
    from hotato.cloud import db as _m
    with b.app.state.sessions() as db:
        db.add(_m.Connection(project_id=b.pid, provider=provider,
                             secret_enc=b.app.state.vault.encrypt(key)))
        db.commit()


def stored(app, pid):
    with app.state.sessions() as db:
        return {c.call_id: c for c in db.scalars(select(m.Call).where(m.Call.project_id == pid))}


def monitor_row(app, pid):
    with app.state.sessions() as db:
        return db.get(m.ProjectMonitor, pid)


def make_token(b):
    p = f"/p/{b.pid}"
    r = b.post(f"{p}/settings/tokens", {"name": "hook"}, form_page=f"{p}/settings")
    assert r.status_code == 200
    return TOKEN_RE.search(r.text).group(0)


# ------------------------------------------------------------------------ nav

def test_nav_order_matches_the_converged_layout():
    app = make_app(plans=True)
    b = owner(app)
    p = f"/p/{b.pid}"
    page = b.c.get(f"{p}/calls").text
    nav = page.split('<nav class="main"', 1)[1].split("</nav>", 1)[0]
    labels = re.findall(r">([A-Za-z ]+)</a>", nav)
    assert labels[:13] == ["Overview", "Agents", "Calls", "Issues", "Dashboards", "Trends",
                           "Scenarios", "Runs", "Evaluators", "Review", "Alerts", "Reports", "Settings"]
    for path in ("/?overview=1", "/agents", "/calls", "/issues", "/dashboards", "/trends", "/scenarios",
                 "/tests", "/evaluators", "/review", "/alerts", "/reports", "/settings"):
        assert f'href="{p}{path}"' in nav
    assert ">Tests<" not in nav
    assert b.c.get(f"{p}/tests").status_code == 200        # the Runs URL is unchanged
    assert 'aria-current="page">Runs' in b.c.get(f"{p}/tests").text
    assert 'aria-current="page">Agents' in b.c.get(f"{p}/agents").text
    assert 'aria-current="page">Trends' in b.c.get(f"{p}/trends").text


# ----------------------------------------------------------------- onboarding

def test_a_new_project_opens_on_the_setup_steps():
    app = make_app()
    b = owner(app)
    p = f"/p/{b.pid}"
    page = b.c.get(f"{p}/").text
    assert "1. Pick your platform" in page and "2. Paste your platform key" in page
    assert "3. Pull your calls" in page and "hotato cloud push" in page
    for key, label in connections.PROVIDERS.items():
        assert f'href="{p}/onboarding?provider={key}#key"' in page and f">{label}<" in page
    assert "Open the demo workspace" not in page          # no demo org on this server
    overview = b.c.get(f"{p}/?setup=skip").text
    assert "Latest turn-taking incidents" in overview and "Pull calls now" in overview
    # picking a tile opens step 2 for that platform
    page = b.c.get(f"{p}/onboarding?provider=twilio").text
    assert "2. Paste your Twilio key" in page and "ACCOUNT_SID:AUTH_TOKEN" in page
    # a project created from the projects page opens there too
    with app.state.sessions() as db:
        org_id = db.get(m.Project, b.pid).org_id
    r = b.post(f"/orgs/{org_id}/projects", {"name": "Second"}, form_page="/")
    assert r.status_code == 303 and r.headers["location"].endswith("/onboarding")


def test_demo_link_when_the_server_has_a_demo_org():
    app = make_app(demo_org="Demo")
    b = owner(app)
    page = b.c.get(f"/p/{b.pid}/").text
    assert 'href="/demo"' in page and "Open the demo workspace" in page


def test_save_and_test_the_key_from_the_setup_steps():
    app = make_app()
    b = owner(app)
    p = f"/p/{b.pid}"
    r = b.post(f"{p}/onboarding/connection", {"provider": "vapi", "api_key": "  "},
               form_page=f"{p}/onboarding")
    assert r.status_code == 400 and "Paste the Vapi private API key." in r.text
    r = b.post(f"{p}/onboarding/connection", {"provider": "twilio", "api_key": "nope"},
               form_page=f"{p}/onboarding")
    assert r.status_code == 400 and "A Twilio key is ACCOUNT_SID:AUTH_TOKEN" in r.text
    r = save_key(b, "vapi", "vk-secret-1")
    loc = r.headers["location"]       # the backfill pull started at once: the page follows it
    assert loc.startswith(f"{p}/onboarding?provider=vapi&job=") and loc.endswith("#pull")
    with app.state.sessions() as db:
        conn = db.scalar(select(m.Connection).where(m.Connection.project_id == b.pid))
        assert conn.provider == "vapi" and app.state.vault.decrypt(conn.secret_enc) == "vk-secret-1"
    page = b.c.get(f"{p}/onboarding?provider=vapi").text
    assert "vk-secret-1" not in page and "key saved" in page and "Pull calls now" in page
    assert "/ingest/vapi</pre>" in page and "Authorization: Bearer YOUR_API_TOKEN" in page
    assert "?token=" not in page and "Set up the webhook for me" in page
    seed_key(b, "retell", "rk-1")                       # the Retell page names its own signature
    assert "X-Retell-Signature" in b.c.get(f"{p}/onboarding?provider=retell").text
    r = b.post(f"{p}/onboarding/vapi/test", {}, form_page=f"{p}/onboarding")
    assert r.status_code == 303 and r.headers["location"] == f"{p}/onboarding?provider=vapi#key"
    assert "connected" in b.c.get(f"{p}/onboarding?provider=vapi").text
    # with a connection saved the Overview shows itself, with a way to the first calls
    page = b.c.get(f"{p}/").text
    assert "Latest turn-taking incidents" in page and f"{p}/onboarding#pull" in page


def test_only_owners_save_keys_and_viewers_do_not_pull():
    app = make_app()
    b = owner(app)
    p = f"/p/{b.pid}"
    save_key(b)
    viewer = add_member(app, b.org_id, "viewer@example.com", "viewer")
    member = add_member(app, b.org_id, "member@example.com", "member")
    page = viewer.c.get(f"{p}/onboarding").text
    assert "An organisation owner saves platform keys." in page and "Pull calls now" not in page
    assert member.post(f"{p}/onboarding/connection", {"provider": "retell", "api_key": "k"},
                       form_page=f"{p}/onboarding").status_code == 403
    assert viewer.post(f"{p}/settings/connections/vapi/pull", {},
                       form_page=f"{p}/onboarding").status_code == 403


def test_pull_calls_now_scores_and_shows_the_first_calls(tmp_path, monkeypatch):
    v = Recording(tmp_path)
    # Both the default monitor cursor and an explicit first-import window
    # must use the same instant, even if the inline job runs much later.
    instant = m.utcnow()
    now = monitoring._epoch(instant)
    v.add("c1", now - 3 * 86400, "asst-1", BARGE)
    v.add("c2", now - 600, "asst-2", DEAD)
    v.add("old", now - 9 * 86400, "asst-1", DEAD)       # older than the first pull's 7 days
    app = make_app(vendor=v)
    b = owner(app)
    p = f"/p/{b.pid}"
    with monkeypatch.context() as freeze:
        freeze.setattr(m, "utcnow", lambda: instant)
        freeze.setattr(time, "time", lambda: now)
        r = save_key(b)                 # saving the key started the backfill pull
    assert r.status_code == 303 and "/onboarding?provider=vapi&job=" in r.headers["location"]
    r = b.c.get(r.headers["location"])
    assert r.status_code == 200, r.text
    assert "Pulled 2 calls from Vapi" in r.text and "Latest calls" in r.text
    assert "Open the latest call" in r.text
    stack, creds, since = v.lists[0]
    assert (stack, creds) == ("vapi", {"api_key": "vk-1"})
    assert since == now - monitoring.PULL_NOW_BACKFILL_S
    rows = stored(app, b.pid)
    assert set(rows) == {"c1", "c2"} and rows["c1"].agent_id == "asst-1"
    assert "barge-in" in rows["c1"].incident_types
    assert f'href="{p}/calls/{rows["c2"].id}"' in r.text   # newest first
    # the first pull makes this connection the monitor's, and scoring new calls is ON by default
    row = monitor_row(app, b.pid)
    assert (row.provider, row.schedule, row.last_status, row.last_calls) == ("vapi", "hourly", "ok", 2)
    assert row.cursor == pytest.approx(now - 600)
    # a second pull starts from the cursor: nothing new
    r = b.post(f"{p}/settings/connections/vapi/pull", {"back": "settings"},
               form_page=f"{p}/settings")
    assert r.status_code == 303 and "/settings?job=" in r.headers["location"]
    r = b.c.get(r.headers["location"])
    assert r.status_code == 200 and "Pulled 0 calls from Vapi" in r.text
    assert 'id="monitor"' in r.text                          # rendered on Settings
    assert v.lists[1][2] == pytest.approx(now - 600)
    assert v.fetches == ["c1", "c2"]
    # a platform without a saved key is refused
    assert b.post(f"{p}/settings/connections/retell/pull", {},
                  form_page=f"{p}/settings").status_code == 404


def test_pull_from_another_connection_leaves_the_monitor_cursor(tmp_path):
    v = Recording(tmp_path)
    now = time.time()
    v.add("r1", now - 300, "agent_r", DEAD)
    app = make_app(vendor=v)
    b = owner(app)
    p = f"/p/{b.pid}"
    seed_key(b, "vapi")
    seed_key(b, "retell", "rk-1")
    with app.state.sessions() as db:
        db.add(m.ProjectMonitor(project_id=b.pid, schedule="hourly", provider="vapi",
                                cursor=123.0, state={"pending": {"x": {"attempts": 1}}}))
        db.commit()
    r = b.post(f"{p}/settings/connections/retell/pull", {"back": "settings"},
               form_page=f"{p}/settings")
    r = b.c.get(r.headers["location"])
    assert r.status_code == 200 and "Pulled 1 call from Retell" in r.text
    assert stored(app, b.pid)["r1"].stack == "retell"
    row = monitor_row(app, b.pid)
    assert (row.provider, row.cursor, row.schedule) == ("vapi", 123.0, "hourly")
    assert row.state["pending"] == {"x": {"attempts": 1}} and row.last_run_at is None


def test_pull_error_is_shown_and_the_monitor_row_survives(tmp_path):
    app = make_app()
    app.state.monitor_lister = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("vendor down"))
    b = owner(app)
    p = f"/p/{b.pid}"
    save_key(b)
    r = b.post(f"{p}/settings/connections/vapi/pull", {}, form_page=f"{p}/onboarding")
    r = b.c.get(r.headers["location"])
    assert r.status_code == 200 and "The pull stopped (error)" in r.text and "vendor down" in r.text
    row = monitor_row(app, b.pid)
    assert row is not None and row.last_status == "error" and row.provider == "vapi"


# ------------------------------------------------------------------ sample test

def test_run_a_sample_test_against_a_listed_agent():
    app = make_app(agents_by_provider={"vapi": [{"id": "asst-1", "name": "Front desk"}]})
    b = owner(app)
    p = f"/p/{b.pid}"
    save_key(b)
    page = b.c.get(f"{p}/onboarding?provider=vapi").text
    assert "Run a sample test" in page and '<option value="asst-1">Front desk (asst-1)</option>' in page
    r = b.post(f"{p}/onboarding/sample-run", {"provider": "vapi", "agent_id": "bad id!"},
               form_page=f"{p}/onboarding")
    assert r.status_code == 400 and "Enter the agent or assistant id" in r.text
    r = b.post(f"{p}/onboarding/sample-run", {"provider": "vapi", "agent_id": "asst-1"},
               form_page=f"{p}/onboarding")
    assert r.status_code == 303
    run_pk = r.headers["location"].rsplit("/", 1)[1]
    assert app.state.test_executor.submitted == [run_pk]
    with app.state.sessions() as db:
        sim = db.get(m.SimRun, run_pk)
        cfg, target = sim.config, sim.target
    cats = {pp["id"]: pp["category"] for pp in simrun.personas()}
    assert sorted(cats[x] for x in cfg["personas"]) == ["should_hold", "should_yield"]
    assert cfg["count"] == 1 and cfg["max_duration_s"] == simrun.DEFAULT_DURATION_S
    assert target["kind"] == "vapi" and target["agent_id"] == "asst-1"


def test_sample_test_without_a_dialable_platform_links_to_the_run_form():
    app = make_app(agents_by_provider={"vapi": ValueError("Vapi rejected the key (HTTP 401)")})
    b = owner(app)
    p = f"/p/{b.pid}"
    page = b.c.get(f"{p}/").text
    assert f'href="{p}/tests/new">Run a sample test' in page
    save_key(b)
    page = b.c.get(f"{p}/onboarding?provider=vapi").text
    assert 'name="agent_id" placeholder="assistant or agent id"' in page
    assert "The agent list could not be read: Vapi rejected the key (HTTP 401)" in page


def test_sample_form_uses_the_run_form_defaults():
    from hotato.cloud.web import sample_form

    raw = sample_form("retell", " ag ")
    form = simrun.parse_form(raw, lambda k: raw.get(k) or [], saved={"retell"}, private_ok=False)
    assert form["target"] == {"kind": "retell", "agent_id": "ag", "label": "ag"}
    assert form["count"] == 1 and len(form["personas"]) == 2 and form["probes"] == []


# ---------------------------------------------------------------------- agents

def test_agents_page_merges_platform_agents_calls_and_connections(tmp_path):
    v = Recording(tmp_path)
    now = time.time()
    v.add("c1", now - 600, "asst-1", BARGE)
    v.add("c2", now - 300, "asst-1", DEAD)
    v.add("c3", now - 200, None, DEAD)
    app = make_app(vendor=v, agents_by_provider={
        "vapi": [{"id": "asst-1", "name": "Front desk"}, {"id": "asst-9", "name": "Billing line"}],
        "retell": ValueError("could not reach Retell")})
    b = owner(app)
    p = f"/p/{b.pid}"
    empty = b.c.get(f"{p}/agents").text
    assert "Connect your platform" in empty and f"{p}/onboarding" in empty
    save_key(b, "vapi")
    save_key(b, "retell", "rk")
    save_key(b, "twilio", "AC" + "0" * 32 + ":tok")
    b.post(f"{p}/settings/connections/vapi/pull", {}, form_page=f"{p}/onboarding")
    page = b.c.get(f"{p}/agents").text
    assert "Retell agents could not be listed: could not reach Retell" in page
    names = re.findall(r'href="/p/[0-9a-f]+/agents/([a-z]+)/([^"]+)">([^<]+)</a>', page)
    assert names[:2] == [("vapi", "-", "No agent id"),        # newest call first
                         ("vapi", "asst-1", "Front desk")]
    assert ("vapi", "asst-9", "Billing line") in names         # listed, no calls yet
    assert ("twilio", "-", "Twilio connection") in names       # one row for the connection
    assert ("retell", "-", "Retell connection") in names
    row = page.split("Front desk", 1)[1].split("</tr>", 1)[0]
    assert '<td class="num">2</td>' in row and "%" not in row   # calls counted, no score shown
    # the agent page lists its calls
    page = b.c.get(f"{p}/agents/vapi/asst-1").text
    rows = stored(app, b.pid)
    assert f'href="{p}/calls/{rows["c1"].id}"' in page and f'href="{p}/calls/{rows["c2"].id}"' in page
    assert f'href="{p}/calls/{rows["c3"].id}"' not in page and "0%" in page
    assert "agent=asst-1" in page
    page = b.c.get(f"{p}/agents/vapi/-").text
    assert f'href="{p}/calls/{rows["c3"].id}"' in page and "No agent id" in page
    assert "from this agent's platform" in b.c.get(f"{p}/agents/vapi/asst-9").text
    assert b.c.get(f"{p}/agents/livekit/x").status_code == 404


def test_agent_stats_count_seven_days():
    app = make_app()
    b = owner(app)
    now = m.utcnow()

    def call(cid, agent, days_ago, score):
        t = (now - dt.timedelta(days=days_ago)).isoformat() + "Z"
        return schemas.validate_event({
            "schema": "hotato.monitorevent.v1", "call_id": cid, "stack": "vapi",
            "agent_id": agent, "started_at": t, "duration_s": 30.0, "score": score,
            "incidents": [], "alerts_fired": [], "report_path": None, "scored_at": t})

    with app.state.sessions() as db:
        project = db.get(m.Project, b.pid)
        for ev in (call("a", "x", 1, 100.0), call("b", "x", 2, 0.0), call("c", "x", 3, 100.0),
                   call("d", "x", 20, 0.0), call("e", None, 1, None)):
            monitoring.upsert_call(db, project, ev)
        db.commit()
        s = agents.stats(db, b.pid, now)
        one = agents.stats(db, b.pid, now, stack="vapi", agent_id=None, one=True)
    assert s[("vapi", "x")]["calls_7d"] == 3
    assert "pass_rate" not in s[("vapi", "x")]
    assert s[("vapi", "x")]["last_ts"] > now - dt.timedelta(days=1, minutes=1)
    assert list(one) == [("vapi", None)] and one[("vapi", None)]["calls_7d"] == 1
    page = b.c.get(f"/p/{b.pid}/agents").text
    assert "Pass rate" not in page and "tability" not in page


def test_agent_stats_and_payload_parsing():
    assert connections.agents_from_payload("retell", [
        {"agent_id": "a", "agent_name": "One", "version": 1},
        {"agent_id": "a", "agent_name": "One", "version": 2},
        {"agent_id": "b"}, "junk"]) == [{"id": "a", "name": "One"}, {"id": "b", "name": ""}]
    assert connections.agents_from_payload("vapi", [{"id": "x", "name": "N"}]) == [
        {"id": "x", "name": "N"}]
    assert connections.agents_from_payload("twilio", {"anything": 1}) == []
    with pytest.raises(ValueError):
        connections.agents_from_payload("vapi", {"error": "nope"})
    assert connections.list_agents("twilio", "key") == []
    assert agents.ref(None) == "-" and agents.ref("a") == "a"


# --------------------------------------------------------------------- webhook

VAPI_END = {"message": {"type": "end-of-call-report", "endedReason": "customer-ended-call",
                        "call": {"id": "vc-1", "assistantId": "asst-1",
                                 "createdAt": "2026-11-30T12:00:00.000Z"}}}
RETELL_END = {"event": "call_ended", "call": {"call_id": "rc-1", "agent_id": "agent_r",
                                              "start_timestamp": 1796040000000}}


def test_webhook_item_shapes():
    it = monitoring.webhook_item("vapi", VAPI_END)
    assert it["id"] == "vc-1" and it["agent_id"] == "asst-1"
    assert it["created"] == pytest.approx(1796040000.0)
    it = monitoring.webhook_item("retell", RETELL_END)
    assert it == {"id": "rc-1", "created": 1796040000.0, "agent_id": "agent_r"}
    assert monitoring.webhook_item("retell", dict(RETELL_END, event="call_analyzed"))["id"] == "rc-1"
    assert monitoring.webhook_item("vapi", {"message": {"type": "status-update"}}) is None
    assert monitoring.webhook_item("retell", {"event": "call_started", "call": {}}) is None
    for provider, body in (("vapi", []), ("vapi", {"message": "x"}), ("retell", {"call": {}}),
                           ("vapi", {"message": {"type": "end-of-call-report", "call": {}}}),
                           ("twilio", {})):
        with pytest.raises(monitoring.WebhookError):
            monitoring.webhook_item(provider, body)


def test_webhook_queues_the_call_through_the_pull_path(tmp_path):
    v = Recording(tmp_path)
    v.add("vc-1", 1796040000.0, "asst-1", BARGE)
    v.add("rc-1", 1796040000.0, "agent_r", DEAD)
    app = make_app(vendor=v)
    b = owner(app)
    p = f"/p/{b.pid}"
    tok = make_token(b)
    hook = b.c                                    # the same client; the route reads no cookie
    assert hook.post(f"{p}/ingest/vapi", json=VAPI_END).status_code == 401
    assert hook.post(f"{p}/ingest/vapi", headers={"Authorization": "Bearer hto_nope"}, json=VAPI_END).status_code == 401
    assert hook.post(f"{p}/ingest/twilio", headers={"Authorization": f"Bearer {tok}"}, json={}).status_code == 404
    r = hook.post(f"{p}/ingest/vapi", headers={"Authorization": f"Bearer {tok}"}, json=VAPI_END)
    assert r.status_code == 409 and "save the Vapi key" in r.json()["error"]
    seed_key(b, "vapi")
    seed_key(b, "retell", "rk-1")
    with app.state.sessions() as db:
        db.add(m.ProjectMonitor(project_id=b.pid, schedule="hourly", provider="vapi",
                                cursor=99.0, state={}))
        db.commit()
    r = hook.post(f"{p}/ingest/vapi", headers={"Authorization": f"Bearer {tok}"}, json={"message": {"type": "transcript"}})
    assert r.status_code == 200 and r.json() == {"ok": True, "queued": False}
    assert hook.post(f"{p}/ingest/vapi", headers={"Authorization": f"Bearer {tok}"}, json={"message": 1}).status_code == 422
    assert hook.post(f"{p}/ingest/vapi", headers={"Authorization": f"Bearer {tok}"}, content=b"not json").status_code == 400
    r = hook.post(f"{p}/ingest/vapi", headers={"Authorization": f"Bearer {tok}"}, json=VAPI_END)
    assert r.status_code == 202 and r.json() == {"ok": True, "queued": True, "call_id": "vc-1"}
    rows = stored(app, b.pid)
    assert rows["vc-1"].stack == "vapi" and rows["vc-1"].agent_id == "asst-1"
    assert "barge-in" in rows["vc-1"].incident_types
    assert v.lists == [] and v.fetches == ["vc-1"]          # nothing listed, the one call fetched
    row = monitor_row(app, b.pid)
    assert (row.cursor, row.provider, row.last_run_at) == (99.0, "vapi", None)
    # a re-sent event stores and counts nothing twice
    assert hook.post(f"{p}/ingest/vapi", headers={"Authorization": f"Bearer {tok}"}, json=VAPI_END).status_code == 202
    assert v.fetches == ["vc-1"]
    with app.state.sessions() as db:
        assert db.scalar(select(func.count()).select_from(m.CallUsage).where(
            m.CallUsage.project_id == b.pid)) == 1
    # Retell, token in a header
    r = hook.post(f"{p}/ingest/retell", json=RETELL_END, headers={"X-Hotato-Token": tok})
    assert r.status_code == 202 and stored(app, b.pid)["rc-1"].agent_id == "agent_r"
    r = hook.post(f"{p}/ingest/retell", json=dict(RETELL_END, event="call_analyzed"),
                  headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 202 and v.fetches == ["vc-1", "rc-1"]
    # a token of another project gets 404
    other = Browser(app).signup("other@example.com", org="Other")
    other_tok = make_token(other)
    assert hook.post(f"{p}/ingest/vapi", headers={"Authorization": f"Bearer {other_tok}"}, json=VAPI_END).status_code == 404


def test_webhook_call_without_a_recording_joins_the_monitor_retry_queue(tmp_path):
    v = Recording(tmp_path)
    v.add("vc-1", 1796040000.0, "asst-1", RuntimeError("recording not ready"))
    app = make_app(vendor=v)
    b = owner(app)
    p = f"/p/{b.pid}"
    tok = make_token(b)
    seed_key(b, "vapi")
    with app.state.sessions() as db:
        db.add(m.ProjectMonitor(project_id=b.pid, schedule="hourly", provider="vapi",
                                cursor=99.0, state={}))
        db.commit()
    assert b.c.post(f"{p}/ingest/vapi", headers={"Authorization": f"Bearer {tok}"}, json=VAPI_END).status_code == 202
    assert stored(app, b.pid) == {}
    pending = monitor_row(app, b.pid).state["pending"]
    assert pending["vc-1"]["attempts"] == 1 and pending["vc-1"]["agent_id"] == "asst-1"


def test_login_says_how_to_get_back_in_after_a_forgotten_password():
    from fastapi.testclient import TestClient

    html = TestClient(make_app()).get("/login").text
    assert "Forgot your password?" in html
    assert "hotato cloud admin reset-user EMAIL --set-password" in html


def test_favicon_is_served_and_linked():
    from fastapi.testclient import TestClient

    c = TestClient(make_app())
    r = c.get("/favicon.ico")
    assert r.status_code == 200 and r.headers["content-type"].startswith("image/svg+xml")
    assert '<link rel="icon" href="/favicon.svg"' in c.get("/login").text


def test_empty_calls_page_offers_upload():
    b = owner(make_app())
    html = b.c.get(f"/p/{b.pid}/calls").text
    assert f'href="/p/{b.pid}/upload"' in html
