"""hotato cloud, connect and alerts: a key is tested before it is saved, the backfill
and scoring start at once, the platform's webhook is set up through its API, a
recording can be uploaded, and the alert page shows history, a true fired count and
a test alert. Fully offline: vendor HTTP is a fake, recordings are the bundled WAVs."""

from __future__ import annotations

import json
import time
import urllib.error

import pytest

for _mod in ("fastapi", "sqlalchemy", "jinja2", "argon2", "cryptography", "httpx", "multipart"):
    pytest.importorskip(_mod)

from sqlalchemy import select  # noqa: E402

from hotato import monitor as _mon  # noqa: E402
from hotato.cloud import connections, jobs  # noqa: E402
from hotato.cloud import db as m  # noqa: E402
from hotato.cloud.app import create_app  # noqa: E402
from hotato.cloud.config import Settings  # noqa: E402
from tests.test_cloud_firstrun import SECRET, make_token, stored  # noqa: E402
from tests.test_cloud_monitor import Browser, Recording, add_member  # noqa: E402
from tests.test_monitor import BARGE, DEAD  # noqa: E402

SLACK = "https://chat.example.test/slack/T/B/x"


def make(vendor=None, probe=None, registrar=None, **kw):
    kw.setdefault("allow_signup", True)
    kw.setdefault("private_targets", True)
    app = create_app(Settings.from_env(secret=SECRET, database_url="sqlite://", **kw),
                     probe=probe or (lambda provider, key: (True, f"{provider} answered HTTP 200")),
                     job_runner=jobs.InlineJobRunner())
    if vendor is not None:
        app.state.monitor_lister, app.state.monitor_fetcher = vendor.lister, vendor.fetcher
    if registrar is not None:
        app.state.webhook_registrar = registrar
    return app


def conn_rows(app, pid):
    with app.state.sessions() as db:
        return list(db.scalars(select(m.Connection).where(m.Connection.project_id == pid)))


# ------------------------------------------------------------ sign-up and first page

def test_sign_in_and_sign_up_say_what_hotato_does_and_the_free_allowance():
    app = make(plans=True)
    for path in ("/login", "/signup"):
        page = Browser(app).c.get(path).text
        assert "finds the talk-over, missed interruptions, dead air and slow replies" in page
        assert "Free: 500 scored calls a month, no card." in page
    # no plans on a self-hosted install: no allowance is claimed
    assert "Free:" not in Browser(make()).c.get("/signup").text


def test_the_allowance_comes_from_the_plan_table():
    from hotato.cloud import plans
    assert plans.PLANS["free"].scored_calls == 500


def test_first_page_leads_to_connect_as_the_one_next_step():
    app = make(plans=True)
    b = Browser(app).signup("o@example.com")
    page = b.c.get(f"/p/{b.pid}/onboarding").text
    assert "Next: connect your platform." in page and "Free: 500 scored calls a month" in page


# --------------------------------------------------------------------- connect

def test_a_rejected_key_is_not_saved_and_the_form_stays():
    app = make(probe=lambda p, k: (False, "Vapi rejected the key (HTTP 401)"))
    b = Browser(app).signup("o@example.com")
    p = f"/p/{b.pid}"
    r = b.post(f"{p}/onboarding/connection", {"provider": "vapi", "api_key": "bad"},
               form_page=f"{p}/onboarding")
    assert r.status_code == 400
    assert ("Vapi did not accept this key, so it was not saved: "
            "Vapi rejected the key (HTTP 401)") in r.text
    assert "key saved" not in r.text and conn_rows(app, b.pid) == []
    r = b.post(f"{p}/settings/connections", {"provider": "retell", "api_key": "bad"},
               form_page=f"{p}/settings")
    assert r.status_code == 400 and "was not saved" in r.text and conn_rows(app, b.pid) == []
    with app.state.sessions() as db:
        assert jobs.recent(db, b.pid, jobs.PULL) == []


def test_an_unreachable_platform_is_a_refusal_too():
    app = make(probe=lambda p, k: (False, "could not reach Vapi"))
    b = Browser(app).signup("o@example.com")
    r = b.post(f"/p/{b.pid}/settings/connections", {"provider": "vapi", "api_key": "k"},
               form_page=f"/p/{b.pid}/settings")
    assert r.status_code == 400 and "could not reach Vapi" in r.text and conn_rows(app, b.pid) == []


def test_an_accepted_key_is_saved_tested_backfilled_and_scoring_is_on(tmp_path):
    v = Recording(tmp_path)
    now = time.time()
    v.add("c1", now - 3600, "asst-1", BARGE)
    v.add("c2", now - 600, "asst-1", DEAD)
    app = make(vendor=v)
    b = Browser(app).signup("o@example.com")
    p = f"/p/{b.pid}"
    r = b.post(f"{p}/onboarding/connection", {"provider": "vapi", "api_key": "vk-good"},
               form_page=f"{p}/onboarding")
    assert r.status_code == 303 and "job=" in r.headers["location"]
    (c,) = conn_rows(app, b.pid)
    assert c.last_test_ok is True and "answered HTTP 200" in c.last_test_detail
    assert set(stored(app, b.pid)) == {"c1", "c2"}                 # no "Pull calls now" click
    with app.state.sessions() as db:
        mon = db.get(m.ProjectMonitor, b.pid)
        assert (mon.provider, mon.schedule, mon.last_calls) == ("vapi", "hourly", 2)
    page = b.c.get(r.headers["location"]).text
    assert "Pulled 2 calls from Vapi" in page and "connected" in page


def test_a_schedule_the_owner_chose_is_not_overridden(tmp_path):
    app = make(vendor=Recording(tmp_path))
    b = Browser(app).signup("o@example.com")
    p = f"/p/{b.pid}"
    with app.state.sessions() as db:
        db.add(m.ProjectMonitor(project_id=b.pid, schedule="daily", provider="vapi", state={}))
        db.commit()
    b.post(f"{p}/settings/connections", {"provider": "vapi", "api_key": "k"},
           form_page=f"{p}/settings")
    with app.state.sessions() as db:
        assert db.get(m.ProjectMonitor, b.pid).schedule == "daily"


def test_a_platform_without_a_pull_still_saves_after_its_test():
    app = make()
    b = Browser(app).signup("o@example.com")
    r = b.post(f"/p/{b.pid}/settings/connections", {"provider": "elevenlabs", "api_key": "xi-1"},
               form_page=f"/p/{b.pid}/settings")
    assert r.status_code == 303 and "job=" not in r.headers["location"]
    assert [c.provider for c in conn_rows(app, b.pid)] == ["elevenlabs"]


# ----------------------------------------------------------------------- webhook

def test_set_up_the_webhook_for_me_uses_the_registrar_and_reports_each_agent():
    calls = []

    def registrar(provider, key, url, token=None):
        calls.append((provider, key, url, bool(token)))
        return {"updated": ["Front desk"],
                "skipped": [("Billing", "already sends to another webhook URL")],
                "failed": [("Old", "Vapi answered HTTP 500")]}

    app = make(registrar=registrar, public_url="https://app.example.com")
    b = Browser(app).signup("o@example.com")
    p = f"/p/{b.pid}"
    b.post(f"{p}/settings/connections", {"provider": "vapi", "api_key": "vk"},
           form_page=f"{p}/settings")
    r = b.post(f"{p}/settings/connections/vapi/webhook/register", {"back": "onboarding"},
               form_page=f"{p}/onboarding")
    assert r.status_code == 200
    assert calls == [("vapi", "vk", f"https://app.example.com/p/{b.pid}/ingest/vapi", True)]
    assert "Webhook set on 1 agent: Front desk" in r.text
    assert "Left alone: Billing" in r.text and "Old: Vapi answered HTTP 500" in r.text
    with app.state.sessions() as db:       # the header token exists, ingest-scoped, not revoked
        toks = list(db.scalars(select(m.ApiToken).where(m.ApiToken.project_id == b.pid)))
    assert [(t.name, t.scopes, t.revoked_at) for t in toks] == [("vapi webhook", "ingest", None)]


def test_no_agent_updated_revokes_the_token_and_retell_needs_none():
    app = make(registrar=lambda *a: {"updated": [], "skipped": [], "failed": []},
               public_url="https://app.example.com")
    b = Browser(app).signup("o@example.com")
    p = f"/p/{b.pid}"
    b.post(f"{p}/settings/connections", {"provider": "vapi", "api_key": "vk"},
           form_page=f"{p}/settings")
    b.post(f"{p}/settings/connections/vapi/webhook/register", {"back": "settings"},
           form_page=f"{p}/settings")
    with app.state.sessions() as db:
        (t,) = db.scalars(select(m.ApiToken).where(m.ApiToken.project_id == b.pid))
        assert t.revoked_at is not None
    seen = []
    app.state.webhook_registrar = lambda prov, key, url, token=None: seen.append((prov, token)) or \
        {"updated": ["A"], "skipped": [], "failed": []}
    b.post(f"{p}/settings/connections", {"provider": "retell", "api_key": "rk"},
           form_page=f"{p}/settings")
    b.post(f"{p}/settings/connections/retell/webhook/register", {"back": "settings"},
           form_page=f"{p}/settings")
    assert seen == [("retell", None)]


def test_a_local_server_gets_the_copy_paste_fallback_not_a_vendor_call():
    called = []
    app = make(registrar=lambda *a: called.append(a))
    b = Browser(app).signup("o@example.com")
    p = f"/p/{b.pid}"
    b.post(f"{p}/settings/connections", {"provider": "vapi", "api_key": "vk"},
           form_page=f"{p}/settings")
    r = b.post(f"{p}/settings/connections/vapi/webhook/register", {"back": "onboarding"},
               form_page=f"{p}/onboarding")
    assert called == [] and "not reachable from the internet" in r.text
    assert 'data-copy="wh-url-vapi"' in r.text and f"/p/{b.pid}/ingest/vapi</pre>" in r.text


class FakeVendorApi:
    """Stands in for urllib.request.urlopen: a list response and a PATCH recorder."""

    def __init__(self, listing):
        self.listing, self.patches = listing, []

    def __call__(self, req, timeout=None):
        class R:
            status = 200

            def __init__(s, body):
                s.body = body

            def read(s, n=-1):
                return json.dumps(s.body).encode()

            def __enter__(s):
                return s

            def __exit__(s, *a):
                return False
        if req.get_method() == "GET":
            return R(self.listing)
        self.patches.append((req.full_url, json.loads(req.data), dict(req.header_items())))
        if "boom" in req.full_url:
            raise urllib.error.HTTPError(req.full_url, 500, "x", {}, None)
        return R({})


def test_register_webhook_vapi_sets_server_url_header_and_end_of_call(monkeypatch):
    api = FakeVendorApi([
        {"id": "a1", "name": "Front desk"},
        {"id": "a2", "name": "Other", "server": {"url": "https://elsewhere.test/hook"}},
        {"id": "boom", "name": "Broken"},
        {"id": "a1", "name": "dup"}])
    monkeypatch.setattr("urllib.request.urlopen", api)
    out = connections.register_webhook("vapi", "vk", "https://x.test/p/1/ingest/vapi",
                                       token="hto_t")
    assert out["updated"] == ["Front desk"]
    assert out["skipped"] == [("Other", "already sends to another webhook URL")]
    assert out["failed"] == [("Broken", "Vapi answered HTTP 500")]
    url, body, headers = api.patches[0]
    assert url == "https://api.vapi.ai/assistant/a1"
    assert body["server"] == {"url": "https://x.test/p/1/ingest/vapi",
                              "headers": {"Authorization": "Bearer hto_t"}}
    assert "end-of-call-report" in body["serverMessages"]
    assert "vk" in headers["Authorization"]                      # sent to the vendor only


def test_register_webhook_retell_sets_webhook_url_and_keeps_events(monkeypatch):
    api = FakeVendorApi([
        {"agent_id": "ag1", "agent_name": "Support", "webhook_events": ["call_ended"]},
        {"agent_id": "ag2", "agent_name": "Has", "webhook_url": "https://other.test"}])
    monkeypatch.setattr("urllib.request.urlopen", api)
    out = connections.register_webhook("retell", "rk", "https://x.test/p/1/ingest/retell")
    assert out["updated"] == ["Support"] and [s[0] for s in out["skipped"]] == ["Has"]
    url, body, _ = api.patches[0]
    assert url == "https://api.retellai.com/update-agent/ag1"
    assert body == {"webhook_url": "https://x.test/p/1/ingest/retell",
                    "webhook_events": ["call_ended", "call_analyzed"]}


def test_register_webhook_refuses_a_rejected_key_and_unknown_platform(monkeypatch):
    def deny(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 401, "x", {}, None)
    monkeypatch.setattr("urllib.request.urlopen", deny)
    with pytest.raises(ValueError, match="rejected the key"):
        connections.register_webhook("vapi", "bad", "https://x.test/i")
    with pytest.raises(ValueError):
        connections.register_webhook("twilio", "k", "https://x.test/i")


def test_public_webhook_base():
    ok = connections.public_webhook_base
    assert ok("https://app.hotato.dev") and not ok("http://127.0.0.1:8000")
    assert not ok("http://localhost:8000") and not ok("http://10.0.0.5")
    assert not ok("http://box.local")


# ------------------------------------------------------------------------ upload

def wav(path):
    with open(path, "rb") as fh:
        return fh.read()


def test_upload_scores_a_recording_like_any_call_and_lists_it():
    app = make()
    b = Browser(app).signup("o@example.com")
    p = f"/p/{b.pid}"
    assert "Choose recordings" in b.c.get(f"{p}/upload").text
    files = [("files", ("barge.wav", wav(BARGE), "audio/wav")),
             ("files", ("notes.txt", b"hello", "text/plain")),
             ("files", ("junk.wav", b"not a wav at all", "audio/wav"))]
    r = b.c.post(f"{p}/upload", data={"csrf_token": b.csrf(f"{p}/upload")}, files=files)
    assert r.status_code == 200, r.text
    assert "scored" in r.text and "barge.wav" in r.text
    assert "use one of" in r.text and "notes.txt" in r.text      # unsupported type named
    assert "junk.wav" in r.text and "not a recording hotato can score" in r.text
    rows = list(stored(app, b.pid).values())
    assert len(rows) == 1 and rows[0].stack == "upload" and rows[0].call_id.startswith("up-")
    assert "barge-in" in rows[0].incident_types and rows[0].score is not None
    with app.state.sessions() as db:
        assert db.scalar(select(m.CallUsage.id).where(m.CallUsage.project_id == b.pid)) is not None
        assert db.get(m.ProjectMonitor, b.pid).cursor is None    # the pull cursor never moved
    # the same file again is the same call
    r = b.c.post(f"{p}/upload", data={"csrf_token": b.csrf(f"{p}/upload")},
                 files=[("files", ("barge.wav", wav(BARGE), "audio/wav"))])
    assert "already uploaded" in r.text and len(stored(app, b.pid)) == 1


def test_upload_fires_the_projects_alert_rules_and_history_shows_it(monkeypatch):
    sent = []
    monkeypatch.setattr(_mon._notify, "post_notification",
                        lambda url, payload, **kw: sent.append(url) or True)
    app = make()
    b = Browser(app).signup("o@example.com")
    p = f"/p/{b.pid}"
    b.post(f"{p}/alerts/destinations", {"slack_url": SLACK}, form_page=f"{p}/alerts")
    b.post(f"{p}/alerts/rules", {"kind": "metric", "metric": "score", "op": "<", "value": "50",
                                 "channels": "slack", "cooldown_min": "0",
                                 "rule_id": "low-score"}, form_page=f"{p}/alerts")
    page = b.c.get(f"{p}/alerts").text
    assert "No alert has fired yet" in page and "Alerts fired, all calls" in page
    b.c.post(f"{p}/upload", data={"csrf_token": b.csrf(f"{p}/upload")},
             files=[("files", ("barge.wav", wav(BARGE), "audio/wav"))])
    assert sent
    page = b.c.get(f"{p}/alerts").text
    pk = next(iter(stored(app, b.pid).values())).id
    assert "low-score" in page and f"{p}/calls/{pk}" in page
    assert "<dt>Alerts fired, all calls</dt><dd>1</dd>" in page


def test_viewers_cannot_upload():
    app = make()
    o = Browser(app).signup("o@example.com")
    v = add_member(app, o.org_id, "v@example.com", "viewer")
    r = v.c.post(f"/p/{o.pid}/upload", data={"csrf_token": v.csrf(f"/p/{o.pid}/upload")},
                 files=[("files", ("a.wav", b"x", "audio/wav"))])
    assert r.status_code in (403, 404)


# ------------------------------------------------------------------------ alerts

def test_send_test_alert_marks_it_and_records_each_channel(monkeypatch):
    got = []

    def post(url, payload, **kw):
        got.append((url, json.dumps(payload)))
        return "bad.test" not in url
    monkeypatch.setattr(_mon._notify, "post_notification", post)
    app = make()
    b = Browser(app).signup("o@example.com")
    p = f"/p/{b.pid}"
    r = b.post(f"{p}/alerts/test", {}, form_page=f"{p}/alerts")
    assert r.status_code == 303 and got == []
    assert "nothing was sent" in b.c.get(f"{p}/alerts").text
    b.post(f"{p}/alerts/destinations", {"slack_url": SLACK, "teams_url": "https://bad.test/teams"},
           form_page=f"{p}/alerts")
    b.post(f"{p}/alerts/test", {}, form_page=f"{p}/alerts")
    assert len(got) == 2 and all("[TEST]" in body for _, body in got)
    page = b.c.get(f"{p}/alerts?tested=1").text
    assert "Test alert sent" in page
    assert "sent</span> slack" in page and "not delivered</span> teams" in page


def test_only_owners_send_test_alerts():
    app = make()
    o = Browser(app).signup("o@example.com")
    mem = add_member(app, o.org_id, "m@example.com", "member")
    r = mem.c.post(f"/p/{o.pid}/alerts/test",
                   data={"csrf_token": mem.csrf(f"/p/{o.pid}/alerts")})
    assert r.status_code in (403, 404)


def test_rule_form_uses_plain_names_and_percentile_metrics_appear_when_the_core_has_them(
        monkeypatch):
    app = make()
    b = Browser(app).signup("o@example.com")
    p = f"/p/{b.pid}"
    page = b.c.get(f"{p}/alerts").text
    assert "Longest dead air (s)" in page and "Reply time P95" not in page   # only what the monitor evaluates
    faults = b.c.get(f"{p}/alerts?kind=incident").text
    assert "missed interruption" in faults and "slow reply" in faults and "dead air" in faults
    monkeypatch.setattr(_mon, "METRICS", _mon.METRICS + ("reply_p95_s", "talk_over_rate"))
    assert "Reply time P95 (s)" in b.c.get(f"{p}/alerts").text
    r = b.post(f"{p}/alerts/rules", {"kind": "metric", "metric": "reply_p95_s", "op": ">",
                                     "value": "2.5", "channels": "slack", "cooldown_min": "15",
                                     "window_calls": "20", "window_hits": "10"},
               form_page=f"{p}/alerts")
    assert r.status_code == 303
    with app.state.sessions() as db:
        rules = db.get(m.ProjectRules, b.pid).rules
    assert rules[0]["when"] == {"metric": "reply_p95_s", "op": ">", "value": 2.5}
    assert "Reply time P95 (s) &gt; 2.5" in b.c.get(f"{p}/alerts").text


def test_token_creation_still_works_after_connect(tmp_path):
    app = make(vendor=Recording(tmp_path))
    b = Browser(app).signup("o@example.com")
    p = f"/p/{b.pid}"
    b.post(f"{p}/settings/connections", {"provider": "vapi", "api_key": "k"},
           form_page=f"{p}/settings")
    assert make_token(b).startswith("hto_")


def test_the_rule_form_shows_only_the_fields_of_the_chosen_kind():
    app = make()
    b = Browser(app).signup("o@example.com")
    p = f"/p/{b.pid}"
    metric = b.c.get(f"{p}/alerts").text
    assert 'id="r-metric"' in metric and 'id="r-itype"' not in metric
    fault = b.c.get(f"{p}/alerts?kind=incident").text
    assert 'id="r-itype"' in fault and 'id="r-metric"' not in fault
    assert 'name="kind" value="incident"' in fault
