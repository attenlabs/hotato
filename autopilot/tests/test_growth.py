"""Growth engine phase 1: the experiment ledger, growth-sense-daily, growth-aeo-weekly and their
infrastructure. Offline: every network call is a fake. One opt-in test (HOTATO_NET_TESTS=1)
reads the public pypistats endpoints."""
import io
import json
import os
import re
import subprocess
import types
import urllib.error

import pytest

import common
import growth_aeo as aeo
import growth_ledger as ledger
import growth_lib as gl
import growth_sense as sense


def _host(url):
    from urllib.parse import urlparse
    return urlparse(url).hostname or ""

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read(*p):
    return open(os.path.join(ROOT, *p)).read()


@pytest.fixture
def store(tmp_path):
    return common.Store(local_dir=str(tmp_path / "b"))


@pytest.fixture(autouse=True)
def fixed_day(monkeypatch):
    at = common.dt.datetime(2026, 12, 4, 9, 10, tzinfo=common.dt.timezone.utc)
    monkeypatch.setattr(sense, "now", lambda: at)
    monkeypatch.setattr(aeo, "now", lambda: at)
    monkeypatch.setattr(common, "now", lambda: at)
    for k in ("GROWTH_ENABLED", "AEO_PROVIDERS", "CLOUDFLARE_ZONE_ID", "AGENTS_CAP_USD", "DRY_RUN"):
        monkeypatch.delenv(k, raising=False)
    return at


def http_error(url, code, body=b""):
    return urllib.error.HTTPError(url, code, "x", {}, io.BytesIO(body))


# ---- ledger ---------------------------------------------------------------------------------

def metrics_with(metric, values, start="2026-11-01"):
    d0 = common.dt.date.fromisoformat(start)
    return {"series": {metric: {(d0 + common.dt.timedelta(days=i)).isoformat(): v for i, v in enumerate(values)}}}


M = "gsc.page.clicks|https://hotato.dev/docs/"


def test_open_freezes_the_baseline_from_the_series(store):
    m = metrics_with(M, [2] * 40, start="2026-10-20")
    row = ledger.open_experiment(store, "title_description", "https://hotato.dev/docs/", M, m, today="2026-11-28")
    assert row["baseline"] == {"start": "2026-10-31", "end": "2026-11-27", "value": 56, "days": 28, "span": 28}
    assert row["due"] == "2026-12-26" and row["hold_days"] == 28 and row["status"] == "open"
    assert row["baseline_sha"] == ledger.baseline_sha(row["baseline"])
    assert ledger.load(store) == [row]
    assert ledger.open_experiment(store, "llms_txt", "/llms.txt", M, m, today="2026-11-28")["hold_days"] == 14


def test_open_refuses_duplicates_and_empty_baselines(store):
    m = metrics_with(M, [1] * 40, start="2026-10-20")
    ledger.open_experiment(store, "refresh", "u", M, m, today="2026-11-28")
    with pytest.raises(ledger.LedgerError, match="already open"):
        ledger.open_experiment(store, "refresh", "u", M, m, today="2026-11-29")
    with pytest.raises(ledger.LedgerError, match="no data"):
        ledger.open_experiment(store, "refresh", "v", "gsc.page.clicks|nowhere", m, today="2026-11-28")
    assert len(ledger.load(store)) == 1


def test_close_waits_for_the_hold_then_keeps_a_win(store):
    m = metrics_with(M, [2] * 28 + [3] * 40, start="2026-10-31")
    row = ledger.open_experiment(store, "title_description", "u", M, m, today="2026-11-28")
    with pytest.raises(ledger.LedgerError, match="held until"):
        ledger.close_experiment(store, row["id"], m, today="2026-12-10")
    out = ledger.close_experiment(store, row["id"], m, today="2026-12-26")
    assert out["status"] == "keep" and out["result"]["rel"] == pytest.approx(0.5)
    assert out["result"]["start"] >= row["started"]
    with pytest.raises(ledger.LedgerError, match="already closed"):
        ledger.close_experiment(store, row["id"], m, today="2026-12-27")


def test_close_reverts_a_flat_metric_and_respects_direction(store):
    m = metrics_with(M, [2] * 90, start="2026-10-01")
    row = ledger.open_experiment(store, "refresh", "u", M, m, today="2026-11-28")
    assert ledger.close_experiment(store, row["id"], m, today="2026-12-26")["status"] == "revert"
    pos = "gsc.page.position|u"
    m2 = metrics_with(pos, [12.0] * 58 + [8.0] * 32, start="2026-10-01")
    row = ledger.open_experiment(store, "refresh", "u", pos, m2, today="2026-11-28", agg="mean", direction="down")
    assert ledger.close_experiment(store, row["id"], m2, today="2026-12-26")["status"] == "keep"


def test_thin_windows_are_refused_and_zero_baselines_are_not_wins(store):
    m = metrics_with(M, [2] * 10, start="2026-11-18")  # 10 of 28 days
    with pytest.raises(ledger.LedgerError, match="too little"):
        ledger.open_experiment(store, "refresh", "u", M, m, today="2026-11-28")
    row = ledger.open_experiment(store, "refresh", "z", "x", None, today="2026-11-01", baseline_value=0, hold_days=14)
    assert ledger.close_experiment(store, row["id"], None, today="2026-11-15", value=5)["status"] == "revert"
    m = metrics_with(M, [2] * 60, start="2026-10-01")
    m["series"][M] = {d: v for d, v in m["series"][M].items() if d < "2026-11-28" or d > "2026-12-20"}
    row = ledger.open_experiment(store, "refresh", "w", M, m, today="2026-11-28")
    with pytest.raises(ledger.LedgerError, match="cannot judge"):
        ledger.close_experiment(store, row["id"], m, today="2026-12-26")


def test_missing_days_do_not_read_as_a_drop(store):
    m = metrics_with(M, [2] * 90, start="2026-10-01")
    for d in ("2026-12-01", "2026-12-02", "2026-12-03"):
        del m["series"][M][d]
    row = ledger.open_experiment(store, "refresh", "u", M, m, today="2026-11-28")
    out = ledger.close_experiment(store, row["id"], m, today="2026-12-26")
    assert out["result"]["days"] == 25 and out["result"]["rel"] == 0


def test_sum_metrics_compare_per_day_across_window_lengths(store):
    row = ledger.open_experiment(store, "aeo_content", "q", "x", None, today="2026-11-01", baseline_value=28,
                                 baseline_days=28, hold_days=14)
    # a 28-day window clipped to the 14 days since the start: 14 per 14 days = same daily rate
    out = ledger.close_experiment(store, row["id"], None, today="2026-11-15", value=14)
    assert out["result"]["span"] == 14 and out["result"]["rel"] == 0 and out["status"] == "revert"


def test_a_changed_baseline_is_refused(store):
    m = metrics_with(M, [2] * 40, start="2026-10-20")
    row = ledger.open_experiment(store, "refresh", "u", M, m, today="2026-11-28")
    raw = store.get_bytes(gl.EXPERIMENTS).replace(b'"value":56', b'"value":5')
    store.put_bytes(gl.EXPERIMENTS, raw)
    with pytest.raises(ledger.LedgerError, match="frozen hash"):
        ledger.close_experiment(store, row["id"], m, today="2026-12-26")


def test_close_due_and_win_rates(store):
    m = metrics_with(M, [2] * 28 + [4] * 40, start="2026-10-31")
    ledger.open_experiment(store, "title_description", "a", M, m, today="2026-11-28")
    ledger.open_experiment(store, "title_description", "b", "none", None, today="2026-11-28", baseline_value=3)
    closed, waiting = ledger.close_due(store, m, today="2026-12-27")
    assert [c["target"] for c in closed] == ["a"] and len(waiting) == 1 and "no data" in waiting[0]["why"]
    rows = ledger.load(store)
    assert ledger.win_rates(rows) == {"title_description": {"keep": 1, "revert": 0, "rate": 1.0}}
    for r in rows:
        ledger.validate(r)


def test_series_merge_replaces_days_and_drops_old_ones():
    m = gl.merge_series({}, {"a": {"2025-01-01": 1, "2026-12-01": 2}}, "2026-12-04")
    assert m["series"]["a"] == {"2026-12-01": 2}
    gl.merge_series(m, {"a": {"2026-12-01": 5, "2026-12-02": None}}, "2026-12-04")
    assert m["series"]["a"] == {"2026-12-01": 5}
    assert gl.window_value(m, "a", "2026-11-01", "2026-12-31", "mean") == (5, 1)


# ---- growth-sense-daily -------------------------------------------------------------------

PYPI = {
    "recent": {"data": {"last_day": 40, "last_week": 300, "last_month": 1200}},
    "overall": {"data": [{"category": "with_mirrors", "date": "2026-12-01", "downloads": 90},
                         {"category": "without_mirrors", "date": "2026-12-01", "downloads": 60}]},
    "python_minor": {"data": [{"category": "3.12", "date": "2026-12-01", "downloads": 20},
                              {"category": "3.11", "date": "2026-12-01", "downloads": 10},
                              {"category": None, "date": "2026-12-01", "downloads": 30}]},
    "system": {"data": [{"category": "Linux", "date": "2026-12-01", "downloads": 25},
                        {"category": "null", "date": "2026-12-01", "downloads": 30}]},
}
GH_REPO = {"stargazers_count": 12, "forks_count": 3, "subscribers_count": 2, "open_issues_count": 4}
GSC_ROW = {"keys": ["2026-12-01"], "clicks": 3, "impressions": 100, "ctr": 0.03, "position": 9.5}
GSC_PAGE_ROW = {"keys": ["2026-12-01", "https://hotato.dev/docs/"], "clicks": 2, "impressions": 50, "ctr": 0.04, "position": 7.0}


def router(granted=True, fail=()):
    """Fake common.http_resp: URL patterns -> JSON, or HTTP errors."""
    calls = []

    def http(url, method="GET", headers=None, data=None, timeout=30):
        calls.append((method, url, headers or {}, data))
        for pat in fail:
            if pat in url:
                raise http_error(url, 500)

        def out(doc):
            return 200, {}, json.dumps(doc).encode()
        if _host(url) == "pypistats.org":
            return out(PYPI[url.rsplit("/", 1)[1].split("?")[0]])
        if _host(url) == "api.github.com":
            path = url.split("api.github.com", 1)[1]
            if "/traffic/" in path:
                if not granted:
                    raise http_error(url, 403)
                if path.endswith("/views"):
                    return out({"count": 30, "uniques": 9, "views": [{"timestamp": "2026-12-01T00:00:00Z", "count": 30, "uniques": 9}]})
                if path.endswith("/clones"):
                    return out({"count": 80, "uniques": 10, "clones": [{"timestamp": "2026-12-01T00:00:00Z", "count": 80, "uniques": 10}]})
                if "referrers" in path:
                    return out([{"referrer": "news.ycombinator.com", "count": 5, "uniques": 4}])
                return out([{"path": "/attenlabs/hotato", "count": 20, "uniques": 8}])
            if "/stargazers" in path:
                return out([{"starred_at": "2026-12-01T10:00:00Z", "user": {"login": "a"}},
                            {"starred_at": "2026-12-02T10:00:00Z", "user": {"login": "b"}}])
            if "/issues" in path:
                return out([{"number": 1}, {"number": 2, "pull_request": {}}])
            if "/pulls" in path:
                return out([{"user": {"login": "quantumCF", "type": "User"}}, {"user": {"login": "dependabot[bot]", "type": "Bot"}},
                            {"user": {"login": "someone", "type": "User"}}])
            return out(GH_REPO)
        if "searchconsole" in url:
            if not granted:
                raise http_error(url, 403)
            dims = json.loads(data)["dimensions"]
            if dims == ["date"]:
                return out({"rows": [GSC_ROW]})
            if dims == ["date", "page"]:
                return out({"rows": [GSC_PAGE_ROW]})
            return out({"rows": [{"keys": ["voice agent testing"] + (["https://hotato.dev/"] if len(dims) == 2 else []),
                                  "clicks": 1, "impressions": 20, "ctr": 0.05, "position": 11}]})
        if _host(url) == "ssl.bing.com":
            if "GetRankAndTrafficStats" in url:
                return out({"d": [{"Date": "/Date(1796083200000)/", "Clicks": 4, "Impressions": 70}]})
            return out({"d": [{"Query": "barge-in test", "Clicks": 1, "Impressions": 9}]})
        if _host(url) == "api.cloudflare.com":
            if "/zones?" in url:
                return out({"result": [{"id": "zone123456"}]})
            q = json.loads(data)["query"]
            if "httpRequests1dGroups" in q:
                return out({"data": {"viewer": {"zones": [{"httpRequests1dGroups": [
                    {"dimensions": {"date": "2026-12-01"}, "sum": {"requests": 500, "pageViews": 120, "cachedRequests": 300},
                     "uniq": {"uniques": 40}}]}]}}})
            return out({"data": {"viewer": {"zones": [{"httpRequestsAdaptiveGroups": [
                {"count": 7, "dimensions": {"userAgent": "Mozilla/5.0 (compatible; GPTBot/1.2)", "date": "2026-12-03"}},
                {"count": 3, "dimensions": {"userAgent": "Mozilla/5.0 Chrome", "date": "2026-12-03"}}]}]}}})
        raise AssertionError(f"unexpected URL {url}")
    return http, calls


def ctx_for(granted=True, fail=(), secrets=None):
    http, calls = router(granted, fail)
    secrets = secrets if secrets is not None else (
        {"bing-webmaster-api-key": "BINGKEY123", "cloudflare-analytics-token": "cf-token"} if granted else {})

    def google_token():
        if not granted:
            raise sense.NotGranted("no Google identity: not on Cloud Run and GSC_TOKEN is unset")
        return "g-token"
    ctx = sense.Ctx("2026-12-04", http=http, secret=secrets.get, github_token=lambda: "gh-token" if granted else None,
                    google_token=google_token, sa_email=lambda: "hotato-job-growth-sense-daily@p.iam.gserviceaccount.com")
    return ctx, calls


def test_sense_pulls_every_source_and_rolls_up(store):
    ctx, calls = ctx_for()
    out = sense.job(store, rec := {}, ctx=ctx)
    assert out == "5 ok, 0 not granted, 0 errors"
    assert rec["sources"] == {s: "ok" for s in ("pypi", "github", "gsc", "bing", "cloudflare")}
    for s in rec["sources"]:
        raw = store.get_json(f"growth/raw/2026-12-04/{s}.json")
        assert raw["status"] == "ok" and raw["day"] == "2026-12-04" and raw["mode"] == "shadow"
    m = store.get_json(gl.METRICS)
    ser = m["series"]
    assert ser["pypi.downloads.known_python"] == {"2026-12-01": 30} and ser["pypi.downloads.null_python"] == {"2026-12-01": 30}
    assert ser["pypi.downloads.without_mirrors"] == {"2026-12-01": 60}
    assert m["latest"]["pypi"]["install_base"] == 30 and m["latest"]["pypi"]["null_share"] == 0.5
    assert m["latest"]["pypi"]["os"] == {"Linux": 25}
    assert ser["gh.stars"] == {"2026-12-04": 12} and ser["gh.views.uniques"] == {"2026-12-01": 9}
    assert ser["gh.new_stars"] == {"2026-12-01": 1, "2026-12-02": 1}
    assert m["latest"]["github"]["external_prs"] == 1 and m["latest"]["github"]["bot_prs"] == 1
    assert m["latest"]["github"]["issues_open"] == 1
    assert ser["gsc.clicks"] == {"2026-12-01": 3} and ser["gsc.page.clicks|https://hotato.dev/docs/"] == {"2026-12-01": 2}
    assert ser["bing.clicks"] == {"2026-12-01": 4}
    assert ser["cf.page_views"] == {"2026-12-01": 120} and ser["cf.ai_crawler.GPTBot"] == {"2026-12-03": 7}
    assert sorted(rec["baselines_frozen"]) == sorted(rec["sources"])
    assert all(c[0] in ("GET", "POST") for c in calls)
    # only Search Console and Cloudflare GraphQL are POSTs, and both are reads
    assert {c[1].split("?")[0] for c in calls if c[0] == "POST"} <= {
        sense.GSC_API.format(site="sc-domain%3Ahotato.dev"), sense.CF_API + "/graphql"}


def test_sense_records_not_granted_and_never_fails(store, capsys):
    ctx, _ = ctx_for(granted=False)
    rc = common.run_job(sense.JOB, lambda s, r: sense.job(s, r, ctx=ctx), store=store)
    assert rc == 0
    run = store.get_json(store.list_keys(f"runs/{sense.JOB}/")[0])
    assert run["status"] == "ok" and run["result"] == "2 ok, 3 not granted, 0 errors"
    m = store.get_json(gl.METRICS)
    assert m["sources"]["gsc"]["status"] == "not_granted" and "GSC_TOKEN" in m["sources"]["gsc"]["reason"]
    assert m["sources"]["bing"]["reason"] == "no bing-webmaster-api-key secret version"
    assert m["sources"]["github"]["parts"]["views"] == "not_granted"
    assert "gsc" not in m.get("latest", {})
    assert store.get_json("heartbeats/growth-sense-daily.json")["outcome"] == "ok"
    assert "hotato_alert" not in capsys.readouterr().out  # not granted is a state, not an alert


def test_sense_gsc_forbidden_names_the_service_account(store):
    ctx, _ = ctx_for()
    http = ctx.http

    def deny(url, *a, **k):
        if "searchconsole" in url:
            raise http_error(url, 403)
        return http(url, *a, **k)
    ctx.http = deny
    sense.job(store, {}, ctx=ctx)
    reason = store.get_json(gl.METRICS)["sources"]["gsc"]["reason"]
    assert "hotato-job-growth-sense-daily@" in reason and re.search(r"\bsearchconsole\.googleapis\.com\b", reason)


def test_a_failing_source_alerts_and_the_rest_still_land(store, capsys):
    ctx, _ = ctx_for(fail=("pypistats.org",))
    assert sense.job(store, rec := {}, ctx=ctx) == "4 ok, 0 not granted, 1 errors"
    assert rec["sources"]["pypi"] == "error"
    assert "growth_source_error" in capsys.readouterr().out
    assert store.get_json("growth/raw/2026-12-04/pypi.json")["status"] == "error"
    assert not store.exists("growth/baseline/pypi.json") and store.exists("growth/baseline/github.json")


def test_partial_pulls_freeze_no_baseline(store):
    ctx, _ = ctx_for(granted=False)
    sense.job(store, rec := {}, ctx=ctx)
    assert rec["sources"]["github"] == "ok" and "github" not in rec["baselines_frozen"]
    assert rec["baselines_frozen"] == ["pypi"]


def test_baselines_freeze_once(store, fixed_day, monkeypatch):
    ctx, _ = ctx_for()
    sense.job(store, {}, ctx=ctx)
    first = store.get_json("growth/baseline/github.json")
    GH_REPO["stargazers_count"] = 99
    try:
        later = fixed_day + common.dt.timedelta(days=1)
        monkeypatch.setattr(sense, "now", lambda: later)
        sense.job(store, rec := {}, ctx=ctx)
    finally:
        GH_REPO["stargazers_count"] = 12
    assert store.get_json("growth/baseline/github.json") == first and rec["baselines_frozen"] == []
    assert store.get_json(gl.METRICS)["series"]["gh.stars"] == {"2026-12-04": 12, "2026-12-05": 99}


def test_secrets_never_reach_records(store):
    ctx, _ = ctx_for()
    http = ctx.http

    def boom(url, *a, **k):
        if _host(url) == "ssl.bing.com":
            raise urllib.error.URLError(f"timed out fetching {url}")
        return http(url, *a, **k)
    ctx.http = boom
    sense.job(store, {}, ctx=ctx)
    for key in store.list_keys("growth/") + store.list_keys("runs/"):
        assert b"BINGKEY123" not in store.get_bytes(key), key


@pytest.mark.parametrize("flag", ["flags/kill-growth", "flags/kill-growth-sense-daily"])
def test_sense_kill_switches(store, flag):
    store.put_bytes(flag, b"stop")
    out = sense.job(store, {}, ctx=ctx_for()[0])
    assert out == {"skipped": f"{flag} is set"} and not store.list_keys("growth/")


def test_sense_off_switch(store, monkeypatch):
    monkeypatch.setenv("GROWTH_ENABLED", "0")
    assert sense.job(store, {}, ctx=ctx_for()[0]) == {"skipped": "GROWTH_ENABLED is off"}


def test_crawler_names_and_bing_dates():
    assert sense.crawler_of("Mozilla/5.0 AppleWebKit (compatible; ClaudeBot/1.0)") == "ClaudeBot"
    assert sense.crawler_of("Mozilla/5.0 Safari") is None
    assert sense._bing_day("/Date(1764547200000-0800)/") == "2025-12-01"
    assert sense.scrub("GET ...?siteUrl=x&apikey=SECRET&y=1") == "GET ...?siteUrl=x&apikey=***&y=1"


@pytest.mark.skipif(os.environ.get("HOTATO_NET_TESTS") != "1", reason="opt-in: reads public pypistats.org")
def test_live_pypistats_read():
    res = sense.run_source("pypi", sense.pull_pypi, sense.Ctx("2026-12-04"))
    assert res["status"] == "ok" and "pypi.downloads.without_mirrors" in res["points"]


# ---- growth-aeo-weekly ---------------------------------------------------------------------

def test_panel_is_valid_and_versioned():
    panel = aeo.load_panel()
    assert aeo.panel_problems(panel) == []
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}\.\d+", panel["version"]) and len(panel["sha"]) == 16
    plats = {q["platform"] for q in panel["questions"]}
    assert {"generic", "livekit", "pipecat", "vapi", "retell", "twilio", "openai-realtime"} <= plats
    topics = {q["topic"] for q in panel["questions"]}
    assert {"barge_in", "endpointing", "ci_regression", "testing"} <= topics


def test_panel_problems_catch_bad_panels():
    bad = {"version": "", "questions": [{"id": "a", "platform": "x", "topic": "t", "q": "Is hotato good?"}] * 2}
    probs = aeo.panel_problems(bad)
    assert any("no version" in p for p in probs) and any("2 questions" in p for p in probs)
    assert any("repeated" in p for p in probs) and any("names hotato" in p for p in probs)


def test_sources_resolve_grounding_redirects_and_spot_our_own():
    redirect = "https://vertexaisearch.cloud.google.com/grounding-api-redirect/abc"
    s = aeo.make_source(redirect, "github.com", resolver=lambda u: "https://github.com/attenlabs/hotato/blob/main/README.md")
    assert s["domain"] == "github.com" and aeo.is_own(s)
    s = aeo.make_source(redirect, "hotato.dev", resolver=lambda u: None)
    assert s["url"] == "" and s["domain"] == "hotato.dev" and aeo.is_own(s)
    budget = {"left": 0}
    s = aeo.make_source(redirect, "Some Title", resolver=lambda u: 1 / 0, budget=budget)
    assert s["domain"] == "" and not aeo.is_own(s)
    assert not aeo.is_own(aeo.make_source("https://www.livekit.io/docs", "LiveKit"))
    assert aeo.is_own(aeo.make_source("https://docs.hotato.dev/x", ""))


def fake_vertex_resp(text, chunks):
    web = [types.SimpleNamespace(web=types.SimpleNamespace(uri=u, title=t)) for u, t in chunks]
    meta = types.SimpleNamespace(grounding_chunks=web, web_search_queries=["voice agent barge-in test"])
    return types.SimpleNamespace(text=text, candidates=[types.SimpleNamespace(grounding_metadata=meta)],
                                 usage_metadata=types.SimpleNamespace(prompt_token_count=10, candidates_token_count=50))


def test_vertex_provider_asks_with_google_search_and_parses_sources():
    seen = []

    class Models:
        def generate_content(self, model, contents, config):
            seen.append((model, contents, config))
            return fake_vertex_resp("Try Hotato or Pipecat evals.", [("https://hotato.dev/docs/", "hotato.dev"),
                                                                     ("https://pipecat.ai/x", "pipecat.ai")])
    p = aeo.VertexGrounded(client=types.SimpleNamespace(models=Models()), model="gemini-x", resolver=lambda u: None)
    assert p.ready() == (True, "")
    ans = p.ask("How do I test barge-in?")
    assert seen[0][2]["tools"] == [{"google_search": {}}] and seen[0][0] == "gemini-x"
    row = aeo.score_answer({"id": "a", "platform": "generic", "topic": "t", "q": "?"}, ans)
    assert row["mentioned"] and row["cited"] and [s["domain"] for s in row["sources"]] == ["hotato.dev", "pipecat.ai"]


def test_vertex_provider_retries_transient_errors():
    tries = []

    class Models:
        def generate_content(self, **k):
            tries.append(1)
            if len(tries) < 2:
                raise type("E", (Exception,), {"code": 429})()
            return fake_vertex_resp("no tools named", [])
    p = aeo.VertexGrounded(client=types.SimpleNamespace(models=Models()), model="m", sleep=lambda s: None)
    assert p.ask("q")["text"] == "no tools named" and len(tries) == 2


def test_perplexity_needs_its_key_then_parses_citations():
    p = aeo.Perplexity(secret=lambda n: None)
    assert p.ready() == (False, "no perplexity-api-key secret version")
    body = {"choices": [{"message": {"content": "Use hotato."}}], "citations": ["https://hotato.dev/", "https://x.org/a"]}
    p = aeo.Perplexity(secret=lambda n: "k", http=lambda *a, **k: (200, {}, json.dumps(body).encode()))
    assert p.ready()[0]
    ans = p.ask("q")
    assert [s["domain"] for s in ans["sources"]] == ["hotato.dev", "x.org"]


class FakeProvider(aeo.Provider):
    name = "fake"
    model = "fake-1"

    def __init__(self, ok=True, fail_ids=()):
        self.ok, self.fail_ids, self.asked = ok, set(fail_ids), []

    def ready(self):
        return (True, "") if self.ok else (False, "no key")

    def ask(self, text):
        self.asked.append(text)
        if any(text == q["q"] for q in PANEL["questions"] if q["id"] in self.fail_ids):
            raise RuntimeError("boom")
        if "LiveKit" in text:
            return {"text": "hotato checks barge-in.", "sources": [aeo.make_source("https://hotato.dev/docs/", "")]}
        return {"text": "Use a test harness.", "sources": [aeo.make_source("https://livekit.io/docs", "")]}


PANEL = aeo.load_panel()


def test_aeo_run_records_answers_rates_and_freezes_a_baseline(store, monkeypatch):
    monkeypatch.setenv("AGENTS_CAP_USD", "100")
    p = FakeProvider(fail_ids={"g01"})
    out = aeo.job(store, rec := {}, providers=[p], panel=PANEL)
    n = len(PANEL["questions"])
    lk = sum(1 for q in PANEL["questions"] if "LiveKit" in q["q"])
    assert out == f"fake: cited {lk}/{n - 1}, mentioned {lk}/{n - 1}"
    run = store.get_json("growth/aeo/runs/2026-12-04/fake.json")
    s = run["summary"]
    assert s["errors"] == 1 and s["answered"] == n - 1 and s["panel_version"] == PANEL["version"]
    assert s["citation_rate"] == round(lk / (n - 1), 4) and s["by_platform"]["livekit"]["cited"] == 5
    assert s["top_cited_domains"][0]["domain"] == "livekit.io" and "g02" in s["gaps"]
    assert [a for a in run["answers"] if a["id"] == "g01"][0]["error"] == "RuntimeError: boom"
    assert store.get_json("growth/aeo/latest.json")["fake"]["day"] == "2026-12-04"
    assert store.get_json("growth/baseline/aeo-fake.json")["frozen"] == "2026-12-04"
    assert store.get_json(gl.METRICS)["series"]["aeo.citation_rate|fake"] == {"2026-12-04": s["citation_rate"]}
    assert rec["debited_usd"] == round(n * 0.06, 4)
    assert json.loads(store.get_bytes("spend/agents.json"))["sprint"] == rec["debited_usd"]
    aeo.job(store, {}, providers=[FakeProvider()], panel=PANEL)
    assert len(store.get_bytes("growth/aeo/history.jsonl").splitlines()) == 2
    assert store.get_json("growth/baseline/aeo-fake.json")["errors"] == 1  # frozen: the first run stays


def test_a_mostly_failed_panel_freezes_no_baseline(store, monkeypatch):
    monkeypatch.setenv("AGENTS_CAP_USD", "100")
    ids = [q["id"] for q in PANEL["questions"]]
    aeo.job(store, {}, providers=[FakeProvider(fail_ids=ids[:40])], panel=PANEL)
    assert store.exists("growth/aeo/latest.json") and not store.exists("growth/baseline/aeo-fake.json")


def test_aeo_spend_caps_and_readiness(store, monkeypatch):
    monkeypatch.setenv("AGENTS_CAP_USD", "1")
    p = FakeProvider()
    assert "spend cap" in aeo.job(store, {}, providers=[p], panel=PANEL)["skipped"] and not p.asked
    monkeypatch.setenv("AGENTS_CAP_USD", "100")
    monkeypatch.setenv("AEO_RUN_MAX_USD", "0.5")
    assert "per-run cap" in aeo.job(store, {}, providers=[p], panel=PANEL)["skipped"] and not p.asked
    monkeypatch.delenv("AEO_RUN_MAX_USD")
    out = aeo.job(store, rec := {}, providers=[FakeProvider(ok=False)], panel=PANEL)
    assert out["skipped"].startswith("no answer-engine provider is ready") and rec["providers"]["fake"]["status"] == "not_granted"
    assert not store.list_keys("growth/aeo/")


def test_aeo_default_providers_and_kill_switch(store, monkeypatch):
    monkeypatch.setenv("AEO_PROVIDERS", "perplexity,nope")
    monkeypatch.setattr(common, "read_secret", lambda n, fetch=None: None)
    out = aeo.job(store, rec := {}, panel=PANEL)
    assert "perplexity: no perplexity-api-key" in out["skipped"]
    store.put_bytes("flags/kill-growth-aeo-weekly", b"x")
    assert aeo.job(store, {}, panel=PANEL) == {"skipped": "flags/kill-growth-aeo-weekly is set"}


def test_aeo_refuses_an_invalid_panel(store, capsys):
    out = aeo.job(store, {}, providers=[FakeProvider()], panel={"version": "x", "sha": "y", "questions": []})
    assert out["skipped"].startswith("panel invalid") and "growth_panel_invalid" in capsys.readouterr().out


# ---- infrastructure and operations ---------------------------------------------------------

def tf_line(name):
    main = read("infra", "main.tf")
    return re.search(rf"^\s+{name}\s+= \{{.*$", main, re.M).group(0)


def test_growth_jobs_are_defined_in_shadow_with_optional_secrets():
    sense_line, aeo_line = tf_line("growth-sense-daily"), tf_line("growth-aeo-weekly")
    assert 'script = "growth_sense.py"' in sense_line and "vertex = false" in sense_line
    assert 'script = "growth_aeo.py"' in aeo_line and "vertex = true" in aeo_line
    for line in (sense_line, aeo_line):
        assert "live" not in line and "secrets = []" in line  # DRY_RUN=1 unless in auto_promote_jobs
    main = read("infra", "main.tf")
    assert re.search(r'growth_key_secrets = \["bing-webmaster-api-key", "cloudflare-analytics-token", "perplexity-api-key"\]', main)
    assert "local.growth_key_secrets)" in main.split("created_secrets =")[1].split("\n")[0]
    assert 'startswith(each.key, "growth") ? local.growth_env' in read("infra", "run.tf")


def test_growth_schedules_start_paused():
    sched = read("infra", "schedule.tf")
    assert 'growth-sense-daily = { cron = "10 9 * * *", jobs = ["growth-sense-daily"] }' in sched
    assert 'growth-aeo-weekly  = { cron = "30 15 * * 2", jobs = ["growth-aeo-weekly"] }' in sched
    paused = re.search(r"paused_at_create = toset\((\[.*?\])\)", sched).group(1)
    assert {"growth-sense-daily", "growth-aeo-weekly"} <= set(json.loads(paused))


def test_growth_model_is_credit_covered():
    import vertex_models
    spec = vertex_models.model_config()["growth-aeo"]
    assert spec["publisher"] == "google" and spec["use"] and spec["env"] == "AEO_MODEL"


def test_growth_jobs_hold_no_github_write_path():
    assert not {"growth-sense-daily", "growth-aeo-weekly"} & common.GITHUB_JOBS
    for mod in (sense, aeo, ledger, gl):
        src = open(mod.__file__).read()
        assert "open_issue(" not in src
        assert not re.search(r"\bgh\(", src)


def test_operator_script_is_valid_bash_and_reports_by_default():
    path = os.path.join(ROOT, "operator", "growth-go-live.sh")
    assert os.access(path, os.X_OK)
    subprocess.run(["bash", "-n", path], check=True)
    body = open(path).read()
    for want in ("--check", "--undo", "--add-secret", "searchconsole.googleapis.com", "hotato-growth-sense-daily",
                 "hotato-growth-aeo-weekly", "flags/kill-growth"):
        assert want in body, want
