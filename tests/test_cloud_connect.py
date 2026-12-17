"""hotato cloud, connect and alerts: a key is tested before it is saved, the backfill
and scoring start at once, the platform's webhook is set up through its API, a
recording can be uploaded, and the alert page shows history, a true fired count and
a test alert. Fully offline: vendor HTTP is a fake, recordings are the bundled WAVs."""

from __future__ import annotations

import json
import re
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
from tests.monitor_fixtures import BARGE, DEAD  # noqa: E402
from tests.test_cloud_firstrun import SECRET, make_token, stored  # noqa: E402
from tests.test_cloud_monitor import Browser, Recording, add_member  # noqa: E402

SLACK = "https://chat.example.test/slack/T/B/x"


@pytest.fixture(autouse=True)
def _no_vendor_calls(monkeypatch):
    """Saving a connection starts a first pull: without a stand-in it would ask the real
    platform. A test that looks at the calls puts its own urlopen in place."""
    def refuse(*_a, **_kw):
        raise urllib.error.URLError("no network in tests")
    monkeypatch.setattr("urllib.request.urlopen", refuse)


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





def test_first_page_leads_to_connect_as_the_one_next_step():
    app = make(plans=True)
    b = Browser(app).signup("o@example.com")
    page = b.c.get(f"/p/{b.pid}/onboarding").text
    assert "Next: connect your platform." in page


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


def test_every_saved_platform_starts_its_first_pull(tmp_path):
    # every platform the console saves a key for has a pull (hotato.capture), so
    # saving one starts its first pull as the three original ones always did;
    # ElevenLabs exports one mixed channel, so its calls are stored best-effort
    v = Recording(tmp_path)
    v.add("e1", time.time() - 600, "agent-1", DEAD)
    app = make(vendor=v)
    b = Browser(app).signup("o@example.com")
    r = b.post(f"/p/{b.pid}/settings/connections", {"provider": "elevenlabs", "api_key": "xi-1"},
               form_page=f"/p/{b.pid}/settings")
    assert r.status_code == 303 and "job=" in r.headers["location"]
    assert [c.provider for c in conn_rows(app, b.pid)] == ["elevenlabs"]
    assert v.lists and v.lists[0][:2] == ("elevenlabs", {"api_key": "xi-1"})
    assert set(stored(app, b.pid)) == {"e1"}


# ----------------------------------------------------------------------- webhook

def test_set_up_the_webhook_for_me_uses_the_registrar_and_reports_each_agent():
    calls = []

    def registrar(provider, key, url, token=None, **kw):
        calls.append((provider, key, url, bool(token)))
        return {"updated": ["Front desk"],
                "skipped": [("Billing", "already sends to another webhook URL")],
                "failed": [("Old", "Vapi answered HTTP 500")]}

    app = make(registrar=registrar, public_url="https://app.example.com")
    b = Browser(app).signup("o@example.com")
    p = f"/p/{b.pid}"
    b.post(f"{p}/settings/connections", {"provider": "vapi", "api_key": "vk"},
           form_page=f"{p}/settings")
    r = b.post(f"{p}/settings/connections/vapi/webhook/register", {"back": "onboarding", "confirm_account": "1"},
               form_page=f"{p}/onboarding")
    assert r.status_code == 200
    assert calls == [("vapi", "vk", f"https://app.example.com/p/{b.pid}/ingest/vapi", True)]
    assert "Webhook set on 1 agent: Front desk" in r.text
    assert "Left alone: Billing" in r.text and "Old: Vapi answered HTTP 500" in r.text
    with app.state.sessions() as db:       # the header token exists, ingest-scoped, not revoked
        toks = list(db.scalars(select(m.ApiToken).where(m.ApiToken.project_id == b.pid)))
    assert [(t.name, t.scopes, t.revoked_at) for t in toks] == [("vapi webhook", "ingest", None)]


def test_no_agent_updated_revokes_the_token_and_retell_needs_none():
    app = make(registrar=lambda *a, **k: {"updated": [], "skipped": [], "failed": []},
               public_url="https://app.example.com")
    b = Browser(app).signup("o@example.com")
    p = f"/p/{b.pid}"
    b.post(f"{p}/settings/connections", {"provider": "vapi", "api_key": "vk"},
           form_page=f"{p}/settings")
    b.post(f"{p}/settings/connections/vapi/webhook/register", {"back": "settings", "confirm_account": "1"},
           form_page=f"{p}/settings")
    with app.state.sessions() as db:
        (t,) = db.scalars(select(m.ApiToken).where(m.ApiToken.project_id == b.pid))
        assert t.revoked_at is not None
    seen = []
    app.state.webhook_registrar = lambda prov, key, url, token=None, **kw: seen.append((prov, token)) or \
        {"updated": ["A"], "skipped": [], "failed": []}
    b.post(f"{p}/settings/connections", {"provider": "retell", "api_key": "rk"},
           form_page=f"{p}/settings")
    b.post(f"{p}/settings/connections/retell/webhook/register",
           {"back": "settings", "confirm_account": "1"},
           form_page=f"{p}/settings")
    assert seen == [("retell", None)]


def test_a_local_server_gets_the_copy_paste_fallback_not_a_vendor_call():
    called = []
    app = make(registrar=lambda *a, **k: called.append(a))
    b = Browser(app).signup("o@example.com")
    p = f"/p/{b.pid}"
    b.post(f"{p}/settings/connections", {"provider": "vapi", "api_key": "vk"},
           form_page=f"{p}/settings")
    r = b.post(f"{p}/settings/connections/vapi/webhook/register",
               {"back": "onboarding", "confirm_account": "1"}, form_page=f"{p}/onboarding")
    assert called == [] and "not reachable from the internet" in r.text
    assert 'data-copy="wh-url-vapi"' in r.text and f"/p/{b.pid}/ingest/vapi</pre>" in r.text


class FakeVendorApi:
    """Stands in for urllib.request.urlopen with routes: (method, path) -> body."""

    def __init__(self, routes):
        self.routes, self.patches, self.seen = routes, [], []

    def __call__(self, req, timeout=None):
        from urllib.parse import urlsplit
        u = urlsplit(req.full_url)
        method = req.get_method()
        self.seen.append((method, u.path + (f"?{u.query}" if u.query else "")))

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
        if method == "PATCH":
            self.patches.append((req.full_url, json.loads(req.data), dict(req.header_items())))
            if "boom" in req.full_url:
                raise urllib.error.HTTPError(req.full_url, 500, "x", {}, None)
            return R({})
        body = self.routes.get((method, u.path))
        if callable(body):
            body = body(u.query)
        if body is None:
            raise urllib.error.HTTPError(req.full_url, 404, "x", {}, None)
        return R(body)


INGEST = "https://x.test/p/1/ingest/vapi"


def test_register_webhook_vapi_keeps_other_fields_and_the_default_message_list(monkeypatch):
    api = FakeVendorApi({
        ("GET", "/assistant"): [
            {"id": "a1", "name": "Front desk",
             "server": {"url": "", "timeoutSeconds": 20, "credentialId": "cred"}},
            {"id": "a3", "name": "Narrow", "serverMessages": ["transcript"]},
            {"id": "a2", "name": "Other", "server": {"url": "https://elsewhere.test/hook"}},
            {"id": "boom", "name": "Broken"},
            {"id": "a1", "name": "dup"}],
        ("GET", "/org"): {"id": "o1"}, ("GET", "/phone-number"): []})
    monkeypatch.setattr("urllib.request.urlopen", api)
    out = connections.register_webhook("vapi", "vk", INGEST, token="hto_t")
    assert out["updated"] == ["Front desk", "Narrow"]
    assert out["skipped"] == [("Other", "already sends to another webhook URL")]
    assert out["failed"] == [("Broken", "Vapi answered HTTP 500")]
    url, body, headers = api.patches[0]
    assert url == "https://api.vapi.ai/assistant/a1"
    assert body["server"] == {"url": INGEST, "timeoutSeconds": 20, "credentialId": "cred",
                              "headers": {"Authorization": "Bearer hto_t"}}
    # unset serverMessages: Vapi's documented default list plus end-of-call-report, never narrowed
    assert body["serverMessages"] == list(connections.VAPI_DEFAULT_SERVER_MESSAGES)
    assert "end-of-call-report" in body["serverMessages"] and len(body["serverMessages"]) > 5
    assert api.patches[1][1]["serverMessages"] == ["transcript", "end-of-call-report"]
    assert "vk" in headers["Authorization"]                      # sent to the vendor only


def test_register_webhook_vapi_skips_assistants_a_phone_number_server_serves(monkeypatch):
    api = FakeVendorApi({
        ("GET", "/org"): {"id": "o1"},
        ("GET", "/assistant"): [{"id": "a1", "name": "Front desk"},
                                {"id": "a2", "name": "Billing"}],
        ("GET", "/phone-number"): [{"id": "p1", "assistantId": "a1",
                                    "server": {"url": "https://other.test/vapi"}}]})
    monkeypatch.setattr("urllib.request.urlopen", api)
    out = connections.register_webhook("vapi", "vk", INGEST, token="t")
    assert out["updated"] == ["Billing"]
    assert [n for n, _ in out["skipped"]] == ["Front desk"]
    assert "phone number" in out["skipped"][0][1]
    # a phone-number server URL that names no assistant could serve any of them: none is changed
    api = FakeVendorApi({("GET", "/org"): {"id": "o1"},
                         ("GET", "/assistant"): [{"id": "a1", "name": "A"}],
                         ("GET", "/phone-number"): [{"id": "p1",
                                                     "server": {"url": "https://other.test/v"}}]})
    monkeypatch.setattr("urllib.request.urlopen", api)
    out = connections.register_webhook("vapi", "vk", INGEST, token="t")
    assert out["updated"] == [] and api.patches == []


def _retell_pages(query):
    if "pagination_key=k2" in query:
        return {"items": [{"agent_id": "ag2", "agent_name": "Has", "channel": "voice"}],
                "has_more": False}
    return {"items": [{"agent_id": "ag1", "agent_name": "Support", "channel": "voice"},
                      {"agent_id": "chat1", "agent_name": "Chat", "channel": "chat"}],
            "pagination_key": "k2", "has_more": True}


def test_register_webhook_retell_uses_v2_list_with_pagination_and_reads_each_agent(monkeypatch):
    api = FakeVendorApi({
        ("POST", "/v2/list-agents"): _retell_pages,
        ("GET", "/get-agent/ag1"): {"agent_id": "ag1", "webhook_events": ["call_ended"]},
        ("GET", "/get-agent/ag2"): {"agent_id": "ag2", "webhook_url": "https://other.test"}})
    monkeypatch.setattr("urllib.request.urlopen", api)
    out = connections.register_webhook("retell", "rk", "https://x.test/p/1/ingest/retell")
    assert out["updated"] == ["Support"] and [s[0] for s in out["skipped"]] == ["Has"]
    assert ("POST", "/v2/list-agents?limit=100") in api.seen
    assert any("pagination_key=k2" in p for _, p in api.seen)
    assert not any(p.startswith("/list-agents") for _, p in api.seen)   # the removed endpoint
    assert not any(p.startswith("/get-agent/chat1") for _, p in api.seen)  # chat agents skipped
    url, body, _ = api.patches[0]
    assert url == "https://api.retellai.com/update-agent/ag1"
    assert body == {"webhook_url": "https://x.test/p/1/ingest/retell",
                    "webhook_events": ["call_ended", "call_analyzed"]}


def test_list_agents_for_retell_posts_v2_and_follows_pages(monkeypatch):
    api = FakeVendorApi({("POST", "/v2/list-agents"): lambda q: (
        {"items": [{"agent_id": "b", "agent_name": "B"}], "has_more": False} if "kk" in q else
        {"items": [{"agent_id": "a", "agent_name": "A"}], "pagination_key": "kk",
         "has_more": True})})
    monkeypatch.setattr("urllib.request.urlopen", api)
    assert connections.list_agents("retell", "rk") == [{"id": "a", "name": "A"},
                                                       {"id": "b", "name": "B"}]


def test_register_webhook_refuses_a_rejected_key_and_unknown_platform(monkeypatch):
    def deny(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 401, "x", {}, None)
    monkeypatch.setattr("urllib.request.urlopen", deny)
    with pytest.raises(ValueError, match="rejected the key"):
        connections.register_webhook("vapi", "bad", "https://x.test/i")
    with pytest.raises(ValueError):
        connections.register_webhook("twilio", "k", "https://x.test/i")


def _vapi_app(**kw):
    app = make(public_url="https://app.example.com", **kw)
    b = Browser(app).signup("o@example.com")
    p = f"/p/{b.pid}"
    b.post(f"{p}/settings/connections", {"provider": "vapi", "api_key": "vk"},
           form_page=f"{p}/settings")
    return app, b, p, f"{p}/settings/connections/vapi/webhook/register"


def test_an_org_server_url_that_is_set_is_not_overwritten_and_the_page_says_so(monkeypatch):
    api = FakeVendorApi({("GET", "/org"): {"id": "o1", "server": {"url": "https://crm.example.test/v"}},
                         ("GET", "/assistant"): [{"id": "a1", "name": "Front desk"}],
                         ("GET", "/phone-number"): []})
    monkeypatch.setattr("urllib.request.urlopen", api)
    out = connections.register_webhook("vapi", "vk", INGEST, token="t")
    assert out["updated"] == [] and out["org_url_set"] is True and api.patches == []
    assert out["skipped"][0][0] == "Front desk" and "organization" in out["skipped"][0][1]
    # the same through the page, with Vapi's HTTP mocked (no registrar injected)
    app, b, p, url = _vapi_app()
    r = b.post(url, {"back": "onboarding"}, form_page=f"{p}/onboarding")
    assert r.status_code == 200 and "already sends this account's events to another server URL" in r.text
    assert "Webhook set on" not in r.text and "confirm_account" not in r.text
    assert api.patches == []


def test_an_unset_org_server_url_lets_the_set_up_proceed_without_a_checkbox(monkeypatch):
    api = FakeVendorApi({("GET", "/org"): {"id": "o1"},
                         ("GET", "/assistant"): [{"id": "a1", "name": "Front desk"}],
                         ("GET", "/phone-number"): []})
    monkeypatch.setattr("urllib.request.urlopen", api)
    app, b, p, url = _vapi_app()
    assert 'name="confirm_account"' not in b.c.get(f"{p}/onboarding?provider=vapi").text
    r = b.post(url, {"back": "onboarding"}, form_page=f"{p}/onboarding")
    assert "Webhook set on 1 agent: Front desk" in r.text and len(api.patches) == 1
    assert ("GET", "/org") in api.seen


@pytest.mark.parametrize("code", [401, 403])
def test_a_refused_org_read_falls_back_to_the_confirmation_checkbox(monkeypatch, code):
    def routes(q):
        raise urllib.error.HTTPError("https://api.vapi.ai/org", code, "x", {}, None)
    api = FakeVendorApi({("GET", "/assistant"): [{"id": "a1", "name": "Front desk"}],
                         ("GET", "/phone-number"): []})
    real = api.__call__

    def call(req, timeout=None):
        if req.full_url.endswith("/org"):
            raise urllib.error.HTTPError(req.full_url, code, "x", {}, None)
        return real(req, timeout)
    monkeypatch.setattr("urllib.request.urlopen", call)
    with pytest.raises(connections.OrgUnreadable):
        connections.register_webhook("vapi", "vk", INGEST, token="t")
    app, b, p, url = _vapi_app()
    r = b.post(url, {"back": "onboarding"}, form_page=f"{p}/onboarding")
    assert "did not show the organization" in r.text and 'name="confirm_account"' in r.text
    assert api.patches == []
    r = b.post(url, {"back": "onboarding", "confirm_account": "1"}, form_page=f"{p}/onboarding")
    assert "Webhook set on 1 agent: Front desk" in r.text and len(api.patches) == 1


def test_retell_still_asks_for_the_account_confirmation_first():
    seen = []
    app = make(registrar=lambda *a, **k: seen.append(a) or
               {"updated": ["A"], "skipped": [], "failed": []},
               public_url="https://app.example.com")
    b = Browser(app).signup("o@example.com")
    p = f"/p/{b.pid}"
    b.post(f"{p}/settings/connections", {"provider": "retell", "api_key": "rk"},
           form_page=f"{p}/settings")
    url = f"{p}/settings/connections/retell/webhook/register"
    r = b.post(url, {"back": "settings"}, form_page=f"{p}/settings")
    assert "does not let hotato read its account-wide webhook URL" in r.text and seen == []
    b.post(url, {"back": "settings", "confirm_account": "1"}, form_page=f"{p}/settings")
    assert len(seen) == 1


def test_reruns_reuse_one_webhook_token_and_the_set_up_is_rate_limited():
    outcomes = iter([{"updated": ["A"], "skipped": [], "failed": [("B", "Vapi answered HTTP 500")]}] * 20)
    tokens = []

    def registrar(provider, key, url, token=None, **kw):
        tokens.append(token)
        return next(outcomes)

    app, b, p, url = _vapi_app(registrar=registrar)
    for _ in range(6):                     # some agents update, some fail: every run
        r = b.post(url, {"back": "settings"}, form_page=f"{p}/settings")
        assert r.status_code == 200
    with app.state.sessions() as db:
        toks = list(db.scalars(select(m.ApiToken).where(m.ApiToken.project_id == b.pid)))
    assert len(toks) == 1 and toks[0].revoked_at is None and len(set(tokens)) == 1
    r = b.post(url, {"back": "settings"}, form_page=f"{p}/settings")
    assert r.status_code == 429                                       # 6 per 10 minutes


def _paged(items):
    """A Vapi list endpoint: newest first, 100 a page, createdAtLt cursor."""
    def route(q):
        from urllib.parse import parse_qs
        cut = parse_qs(q).get("createdAtLt", [None])[0]
        rows = [i for i in items if cut is None or i["createdAt"] < cut]
        return rows[:100]
    return route


def test_vapi_lists_are_paged_so_a_phone_server_past_the_first_hundred_is_seen(monkeypatch):
    assistants = [{"id": f"a{i}", "name": f"A{i}", "createdAt": f"2026-12-05T10:00:0{i}.000Z"}
                  for i in range(5)]
    phones = [{"id": f"p{i}", "createdAt": f"2026-12-06T09:{59 - i // 60:02d}:{59 - i % 60:02d}.000Z"}
              for i in range(100)]
    phones.append({"id": "p-late", "assistantId": "a2", "createdAt": "2026-12-01T00:00:00.000Z",
                   "server": {"url": "https://other.test/v"}})
    api = FakeVendorApi({("GET", "/org"): {"id": "o"},
                         ("GET", "/assistant"): _paged(assistants),
                         ("GET", "/phone-number"): _paged(phones)})
    monkeypatch.setattr("urllib.request.urlopen", api)
    out = connections.register_webhook("vapi", "vk", INGEST, token="t")
    assert sorted(out["updated"]) == ["A0", "A1", "A3", "A4"]
    assert [n for n, _ in out["skipped"]] == ["A2"]        # served by a phone number on page two
    assert sum(p.startswith("/phone-number?") for _, p in api.seen) == 2
    assert any("createdAtLt" in p for _, p in api.seen if p.startswith("/phone-number?"))


def test_vapi_assistant_list_follows_the_cursor_too(monkeypatch):
    items = [{"id": f"x{i}", "name": f"X{i}", "createdAt": f"2026-12-06T{i // 60:02d}:{i % 60:02d}:00.000Z"}
             for i in range(149, -1, -1)]
    api = FakeVendorApi({("GET", "/assistant"): _paged(items)})
    monkeypatch.setattr("urllib.request.urlopen", api)
    got = connections._vapi_all("/assistant", "vk", 5)
    assert len(got) == 150 and len({g["id"] for g in got}) == 150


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
    b.post(f"{p}/alerts/rules", {"kind": "metric", "metric": "critical_count", "op": ">=", "value": "1",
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
    assert "Reply time P95 is above 2.5 s on at least 10 of the last 20 calls" in b.c.get(f"{p}/alerts").text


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


def test_the_json_webhook_test_alert_is_marked_test(monkeypatch):
    got = []
    monkeypatch.setattr(_mon._notify, "post_notification",
                        lambda url, payload, **kw: got.append((url, payload)) or True)
    app = make()
    b = Browser(app).signup("o@example.com")
    p = f"/p/{b.pid}"
    b.post(f"{p}/alerts/destinations", {"webhook_url": "https://hook.example.test/in"},
           form_page=f"{p}/alerts")
    b.post(f"{p}/alerts/test", {}, form_page=f"{p}/alerts")
    ((_, payload),) = [g for g in got if "hook.example.test" in g[0]]
    assert payload["test"] is True and payload["text"].startswith("[TEST]")


def test_upload_is_a_plain_def_and_a_body_over_the_cap_is_refused(monkeypatch):
    import inspect

    from hotato.cloud import upload as up
    from hotato.cloud import web
    assert not inspect.iscoroutinefunction(web.upload_recordings)
    monkeypatch.setattr(up, "MAX_BODY_BYTES", 1000)
    app = make()
    b = Browser(app).signup("o@example.com")
    p = f"/p/{b.pid}"
    r = b.c.post(f"{p}/upload", data={"csrf_token": b.csrf(f"{p}/upload")},
                 files=[("files", ("big.wav", b"x" * 5000, "audio/wav"))])
    assert r.status_code == 413
    assert stored(app, b.pid) == {}


def test_every_project_page_has_a_trends_tab_that_opens_the_trends_page():
    app = make()
    b = Browser(app).signup("o@example.com")
    p = f"/p/{b.pid}"
    for page in ("/alerts", "/calls", "/agents", "/settings", "/trends"):
        nav = b.c.get(f"{p}{page}").text.split('<nav class="main"', 1)[1].split("</nav>", 1)[0]
        assert f'<a href="{p}/trends"' in nav and ">Trends</a>" in nav, page
    assert b.c.get(f"{p}/trends").status_code == 200


def test_changing_the_monitor_connection_revokes_the_stored_webhook_token():
    app, b, p, url = _vapi_app(registrar=lambda *a, **k: {"updated": ["A"], "skipped": [],
                                                           "failed": []})
    b.post(url, {"back": "settings"}, form_page=f"{p}/settings")
    with app.state.sessions() as db:
        (tok,) = db.scalars(select(m.ApiToken).where(m.ApiToken.project_id == b.pid))
        assert tok.revoked_at is None
        assert "webhook_tokens" in db.get(m.ProjectMonitor, b.pid).state
    b.post(f"{p}/settings/connections", {"provider": "retell", "api_key": "rk"},
           form_page=f"{p}/settings")
    r = b.post(f"{p}/settings/monitor", {"schedule": "hourly", "provider": "retell"},
               form_page=f"{p}/settings")
    assert r.status_code == 303
    with app.state.sessions() as db:
        (tok,) = db.scalars(select(m.ApiToken).where(m.ApiToken.project_id == b.pid))
        assert tok.revoked_at is not None
        assert "webhook_tokens" not in db.get(m.ProjectMonitor, b.pid).state


def test_an_uploaded_failure_keeps_its_recording_so_it_plays_and_pins():
    from hotato.cloud import timing

    app = make()
    b = Browser(app).signup("o@example.com")
    p = f"/p/{b.pid}"
    r = b.c.post(f"{p}/upload", data={"csrf_token": b.csrf(f"{p}/upload")},
                 files=[("files", ("barge.wav", wav(BARGE), "audio/wav"))])
    assert r.status_code == 200 and "scored" in r.text
    c = next(iter(stored(app, b.pid).values()))
    # the recording, its speech timeline and its reply times, like a pulled call
    assert c.audio_path and c.timeline["agent_spans"] and timing.current(c.timeline["timing"])
    audio = b.c.get(f"{p}/calls/{c.id}/audio")
    assert audio.status_code == 200 and audio.content == wav(BARGE)
    page = b.c.get(f"{p}/calls/{c.id}").text
    assert 'id="call-audio"' in page and "stored without one" not in page
    assert f'action="{p}/calls/{c.id}/testset"' in page
    form = re.search(r'name="csrf_token" value="([0-9a-f]+)"', page).group(1)
    r = b.c.post(f"{p}/calls/{c.id}/testset", data={"expect": "yield", "csrf_token": form})
    assert r.status_code == 303 and "added=1" in r.headers["location"], r.text
