"""growth-sense-daily: the sense step of the growth engine. Read-only pulls, once a day, from
every place that says how people and agents find hotato:

  pypi        pypistats.org (public): downloads with and without mirrors, by Python version and
              OS. Rows with no Python version ("null") are mirrors, CI and bots; the rest is the
              install base. Both are kept, never added together.
  github      the hotato repository: stars (with timestamps), forks, watchers, open issues,
              external and bot pull requests (public); traffic views, clones, referrers and
              paths (need a token with Administration: read; otherwise "not_granted").
  gsc         Google Search Console: queries, pages, query x page, daily totals and daily
              per-page numbers, with the job's own Google identity (webmasters.readonly).
  bing        Bing Webmaster Tools: query, page and daily traffic stats (secret
              bing-webmaster-api-key).
  cloudflare  Cloudflare GraphQL analytics for the hotato.dev zone: daily requests, page views,
              uniques, and requests from AI crawlers by user agent (secret
              cloudflare-analytics-token).

A source that is not set up yet records status "not_granted" with the reason and the run goes
on; a source that fails records "error" and raises growth_source_error (WARNING). Neither fails
the job. Each pull is stored as growth/raw/<day>/<source>.json; growth/metrics.json gets the
latest values, every source's status and the daily series the experiment ledger reads. The day a
source first answers, its numbers are frozen as growth/baseline/<source>.json.

The job writes only the state bucket and makes no outward write in any mode, so shadow and live
behave the same; the mode is recorded on every file.
"""
import datetime as dt
import json
import os
import re
import sys
import urllib.error
import urllib.parse

import common
from common import alert, main_guard, now, redact
import growth_lib as gl

JOB = "growth-sense-daily"
UA = "hotato-autopilot-growth"
AI_CRAWLERS = ("GPTBot", "OAI-SearchBot", "ChatGPT-User", "ClaudeBot", "Claude-User", "Claude-SearchBot",
               "anthropic-ai", "PerplexityBot", "Perplexity-User", "Google-Extended", "GoogleOther",
               "Applebot-Extended", "Bytespider", "CCBot", "Amazonbot", "meta-externalagent", "cohere-ai",
               "DuckAssistBot", "MistralAI-User", "YouBot")
GSC_SCOPE = "https://www.googleapis.com/auth/webmasters.readonly"
GSC_API = "https://searchconsole.googleapis.com/webmasters/v3/sites/{site}/searchAnalytics/query"
BING_API = "https://ssl.bing.com/webmaster/api.svc/json/{method}?siteUrl={site}&apikey={key}"
CF_API = "https://api.cloudflare.com/client/v4"


def env(name, default):
    return os.environ.get(name, "").strip() or default


class NotGranted(Exception):
    """The source is not set up for this job yet (no secret, no permission, not verified)."""


class Ctx:
    """What a source may use. Every field is injectable for tests."""

    def __init__(self, today, http=None, secret=None, github_token=None, google_token=None, sa_email=None):
        self.today = today
        self.http = http or common.http_resp
        self.secret = secret or common.read_secret
        self.github_token = github_token or (lambda: common.get_github_token(required=False))
        self.google_token = google_token or _google_token
        self.sa_email = sa_email or _sa_email

    def get_json(self, url, headers=None, method="GET", payload=None, timeout=45):
        h = {"User-Agent": UA, "Accept": "application/json", **(headers or {})}
        data = None
        if payload is not None:
            data = json.dumps(payload).encode()
            h["Content-Type"] = "application/json"
        _, _, body = self.http(url, method, h, data, timeout)
        text = body.decode("utf-8", "replace") if isinstance(body, bytes) else body
        if text.lstrip().startswith("<"):
            raise ValueError(f"HTML instead of JSON from {url.split('?')[0]}")
        return json.loads(text)


def _google_token(scope=GSC_SCOPE):
    """Access token for the job's own service account with the given scope (Cloud Run metadata
    server). Off Cloud Run: GSC_TOKEN from the environment (a person's local run), else none."""
    if not common.on_gcp():
        tok = os.environ.get("GSC_TOKEN", "").strip()
        if tok:
            return tok
        raise NotGranted("no Google identity: not on Cloud Run and GSC_TOKEN is unset")
    url = ("http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token?scopes="
           + urllib.parse.quote(scope, safe=""))
    _, _, body = common.http_resp(url, headers={"Metadata-Flavor": "Google"}, timeout=10)
    return json.loads(body)["access_token"]


def _sa_email():
    if not common.on_gcp():
        return "the job's service account"
    try:
        _, _, body = common.http_resp(
            "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/email",
            headers={"Metadata-Flavor": "Google"}, timeout=10)
        return body.decode().strip()
    except Exception:  # noqa: BLE001 - only used in a message
        return "the job's service account"


def _code(exc):
    return getattr(exc, "code", None)


_KEY_IN_URL = re.compile(r"(?i)(apikey=)[^&\s'\"]+")


def scrub(text):
    """common.redact plus API keys carried in a query string (Bing)."""
    return _KEY_IN_URL.sub(r"\1***", redact(text))


# ---- PyPI ----------------------------------------------------------------------------------

MIRROR_CATEGORY = "null"


def _by_day(rows, want=None):
    out = {}
    for r in rows or []:
        if not isinstance(r, dict) or not r.get("date"):
            continue
        cat = MIRROR_CATEGORY if r.get("category") is None else str(r.get("category"))
        if want is not None and not want(cat):
            continue
        out[r["date"]] = out.get(r["date"], 0) + int(r.get("downloads") or 0)
    return out


def _cat_totals(rows):
    out = {}
    for r in rows or []:
        if isinstance(r, dict):
            cat = MIRROR_CATEGORY if r.get("category") is None else str(r.get("category"))
            out[cat] = out.get(cat, 0) + int(r.get("downloads") or 0)
    return out


def pull_pypi(ctx):
    pkg = env("PYPI_PACKAGE", "hotato")
    base = f"https://pypistats.org/api/packages/{pkg}"
    raw = {k: ctx.get_json(f"{base}/{k}") for k in ("recent", "overall", "python_minor", "system")}
    overall = raw["overall"].get("data", [])
    pm = raw["python_minor"].get("data", [])
    known = _by_day(pm, lambda c: c != MIRROR_CATEGORY)
    null = _by_day(pm, lambda c: c == MIRROR_CATEGORY)
    py_tot, os_tot = _cat_totals(pm), _cat_totals(raw["system"].get("data", []))
    real = sum(v for k, v in py_tot.items() if k != MIRROR_CATEGORY)
    noise = py_tot.get(MIRROR_CATEGORY, 0)
    points = {
        "pypi.downloads.without_mirrors": _by_day(overall, lambda c: c == "without_mirrors"),
        "pypi.downloads.with_mirrors": _by_day(overall, lambda c: c == "with_mirrors"),
        "pypi.downloads.known_python": known,
        "pypi.downloads.null_python": null,
    }
    latest = {
        "recent": raw["recent"].get("data", {}),
        "install_base": real, "null_python": noise,
        "null_share": round(noise / max(real + noise, 1), 3),
        "python_versions": dict(sorted(((k, v) for k, v in py_tot.items() if k != MIRROR_CATEGORY), key=lambda kv: -kv[1])),
        "os": dict(sorted(((k, v) for k, v in os_tot.items() if k != MIRROR_CATEGORY), key=lambda kv: -kv[1])),
    }
    return {"status": gl.OK, "raw": raw, "points": points, "latest": latest}


# ---- GitHub --------------------------------------------------------------------------------

GH = "https://api.github.com"


def _gh_get(ctx, path, token, accept="application/vnd.github+json"):
    h = {"Accept": accept, "X-GitHub-Api-Version": "2022-11-28"}
    if token:
        h["Authorization"] = f"Bearer {token}"
    return ctx.get_json(GH + path, h)


def _maintainers():
    return {s.strip().lower() for s in env("GROWTH_MAINTAINERS", "quantumCF").split(",") if s.strip()}


def _is_bot(user):
    login = (user or {}).get("login") or ""
    return (user or {}).get("type") == "Bot" or login.endswith("[bot]")


def pull_github(ctx):
    repo = common.repo()
    try:
        token = ctx.github_token()
    except Exception as exc:  # noqa: BLE001 - public reads still work
        token = None
        alert("growth_source_error", "WARNING", f"github token: {type(exc).__name__}: {exc}", JOB)
    meta = _gh_get(ctx, f"/repos/{repo}", token)
    parts, raw, points, latest = {"repo": gl.OK}, {"repo": {k: meta.get(k) for k in (
        "stargazers_count", "forks_count", "subscribers_count", "open_issues_count", "pushed_at")}}, {}, {}
    today = ctx.today
    latest.update(stars=meta.get("stargazers_count"), forks=meta.get("forks_count"),
                  watchers=meta.get("subscribers_count"))
    for k, name in (("stars", "gh.stars"), ("forks", "gh.forks"), ("watchers", "gh.watchers")):
        if isinstance(latest[k], int):
            points[name] = {today: latest[k]}

    def part(name, fn):
        try:
            raw[name] = fn()
            parts[name] = gl.OK
        except urllib.error.HTTPError as exc:
            if _code(exc) in (401, 403, 404):
                parts[name] = gl.NOT_GRANTED
                raw[name] = {"reason": f"HTTP {_code(exc)}" + ("" if token else " (no token)")}
            else:
                parts[name] = gl.ERROR
                raw[name] = {"reason": f"HTTP {_code(exc)}"}
        except Exception as exc:  # noqa: BLE001 - one part never stops the others
            parts[name] = gl.ERROR
            raw[name] = {"reason": redact(f"{type(exc).__name__}: {exc}")[:200]}

    # traffic: push access (fine-grained: Administration read) or it answers 403
    for t in ("views", "clones"):
        part(t, lambda t=t: _gh_get(ctx, f"/repos/{repo}/traffic/{t}", token))
    part("referrers", lambda: _gh_get(ctx, f"/repos/{repo}/traffic/popular/referrers", token))
    part("paths", lambda: _gh_get(ctx, f"/repos/{repo}/traffic/popular/paths", token))
    for t in ("views", "clones"):
        if parts[t] == gl.OK:
            for row in raw[t].get(t, []):
                d = (row.get("timestamp") or "")[:10]
                if d:
                    points.setdefault(f"gh.{t}.count", {})[d] = row.get("count", 0)
                    points.setdefault(f"gh.{t}.uniques", {})[d] = row.get("uniques", 0)
            latest[f"{t}_14d"] = {"count": raw[t].get("count"), "uniques": raw[t].get("uniques")}
    if parts["referrers"] == gl.OK:
        latest["referrers"] = [{"referrer": r.get("referrer"), "count": r.get("count"), "uniques": r.get("uniques")}
                               for r in raw["referrers"]][:20]
    if parts["paths"] == gl.OK:
        latest["paths"] = [{"path": r.get("path"), "count": r.get("count"), "uniques": r.get("uniques")}
                           for r in raw["paths"]][:20]

    def stars():
        out, pages = [], int(env("GROWTH_STAR_PAGES", "10"))
        for p in range(1, pages + 1):
            rows = _gh_get(ctx, f"/repos/{repo}/stargazers?per_page=100&page={p}", token,
                           accept="application/vnd.github.star+json")
            out += [{"starred_at": r.get("starred_at"), "login": (r.get("user") or {}).get("login")} for r in rows]
            if len(rows) < 100:
                break
        return out
    part("star_events", stars)
    if parts["star_events"] == gl.OK:
        per_day = {}
        for e in raw["star_events"]:
            d = (e.get("starred_at") or "")[:10]
            if d:
                per_day[d] = per_day.get(d, 0) + 1
        points["gh.new_stars"] = per_day

    part("issues", lambda: _gh_get(ctx, f"/repos/{repo}/issues?state=open&per_page=100", token))
    if parts["issues"] == gl.OK:
        latest["issues_open"] = sum(1 for i in raw["issues"] if "pull_request" not in i)
        raw["issues"] = {"open_non_pr": latest["issues_open"]}
        points["gh.issues_open"] = {today: latest["issues_open"]}
    part("pulls", lambda: _gh_get(ctx, f"/repos/{repo}/pulls?state=all&per_page=100", token))
    if parts["pulls"] == gl.OK:
        mains = _maintainers()
        users = [p.get("user") or {} for p in raw["pulls"]]
        latest["external_prs"] = sum(1 for u in users if not _is_bot(u) and (u.get("login") or "").lower() not in mains)
        latest["bot_prs"] = sum(1 for u in users if _is_bot(u))
        raw["pulls"] = {"external": latest["external_prs"], "bot": latest["bot_prs"], "sampled": len(users)}
    status = gl.OK
    return {"status": status, "parts": parts, "raw": raw, "points": points, "latest": latest}


# ---- Google Search Console ---------------------------------------------------------------

def _gsc_rows(payload, dims):
    out = []
    for r in payload.get("rows", []) or []:
        keys = r.get("keys") or []
        row = {d: (keys[i] if i < len(keys) else None) for i, d in enumerate(dims)}
        row.update(clicks=r.get("clicks", 0), impressions=r.get("impressions", 0),
                   ctr=round(r.get("ctr", 0.0), 5), position=round(r.get("position", 0.0), 2))
        out.append(row)
    return out


def pull_gsc(ctx):
    site = env("GSC_SITE", "sc-domain:hotato.dev")
    days, lag = int(env("GSC_DAYS", "28")), int(env("GSC_LAG", "3"))
    end = dt.date.fromisoformat(ctx.today) - dt.timedelta(days=lag)
    start = end - dt.timedelta(days=days - 1)
    recent = end - dt.timedelta(days=int(env("GSC_RECENT_DAYS", "10")) - 1)
    token = ctx.google_token()
    url = GSC_API.format(site=urllib.parse.quote(site, safe=""))
    hdr = {"Authorization": f"Bearer {token}"}

    def q(dims, since, limit):
        body = {"startDate": since.isoformat(), "endDate": end.isoformat(), "dimensions": dims,
                "rowLimit": limit, "dataState": "all"}
        return _gsc_rows(ctx.get_json(url, hdr, "POST", body), dims)
    try:
        raw = {
            "range": {"start": start.isoformat(), "end": end.isoformat()},
            "queries": q(["query"], start, 250),
            "pages": q(["page"], start, 250),
            "query_page": q(["query", "page"], start, 1000),
            "daily": q(["date"], start, 100),
            "daily_page": q(["date", "page"], recent, 5000),
        }
    except urllib.error.HTTPError as exc:
        if _code(exc) in (401, 403, 404):
            raise NotGranted(f"Search Console answered HTTP {_code(exc)} for {site}: add {ctx.sa_email()} as a "
                             "user (Restricted is enough) on the property, and enable searchconsole.googleapis.com")
        raise
    points = {}
    raw["daily"] = [r for r in raw["daily"] if r.get("date")]
    raw["daily_page"] = [r for r in raw["daily_page"] if r.get("date") and r.get("page")]
    for r in raw["daily"]:
        for m in ("clicks", "impressions", "ctr", "position"):
            points.setdefault(f"gsc.{m}", {})[r["date"]] = r[m]
    for r in raw["daily_page"]:
        for m in ("clicks", "impressions", "position"):
            points.setdefault(f"gsc.page.{m}|{r['page']}", {})[r["date"]] = r[m]
    clicks = sum(r["clicks"] for r in raw["daily"])
    impr = sum(r["impressions"] for r in raw["daily"])
    latest = {"site": site, "range": raw["range"], "clicks": clicks, "impressions": impr,
              "ctr": round(clicks / impr, 5) if impr else 0.0,
              "top_queries": raw["queries"][:20], "top_pages": raw["pages"][:20]}
    return {"status": gl.OK, "raw": raw, "points": points, "latest": latest}


# ---- Bing Webmaster Tools ----------------------------------------------------------------

_MS_DATE = re.compile(r"/Date\((-?\d+)")


def _bing_day(v):
    m = _MS_DATE.search(str(v or ""))
    if not m:
        return str(v or "")[:10] or None
    return dt.datetime.fromtimestamp(int(m.group(1)) / 1000, dt.timezone.utc).strftime("%Y-%m-%d")


def pull_bing(ctx):
    key = ctx.secret("bing-webmaster-api-key")
    if not key:
        raise NotGranted("no bing-webmaster-api-key secret version")
    site = urllib.parse.quote(env("BING_SITE_URL", "https://hotato.dev/"), safe="")
    raw = {}
    for method in ("GetRankAndTrafficStats", "GetQueryStats", "GetPageStats"):
        try:
            doc = ctx.get_json(BING_API.format(method=method, site=site, key=urllib.parse.quote(key, safe="")))
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode("utf-8", "replace")[:300]
            except Exception:  # noqa: BLE001
                pass
            if _code(exc) in (401, 403) or re.search(r"NotAuthorized|InvalidApiKey|UserNotAuthorized|NotFound", body):
                raise NotGranted(f"Bing Webmaster answered HTTP {_code(exc)} for {method}: check the API key "
                                 "and that hotato.dev is verified in Bing Webmaster Tools")
            raise
        raw[method] = doc.get("d", []) if isinstance(doc, dict) else []
    points = {}
    for r in raw["GetRankAndTrafficStats"]:
        d = _bing_day(r.get("Date"))
        if d:
            points.setdefault("bing.clicks", {})[d] = r.get("Clicks", 0)
            points.setdefault("bing.impressions", {})[d] = r.get("Impressions", 0)

    def top(rows, key):
        agg = {}
        for r in rows:
            k = r.get(key)
            if k:
                a = agg.setdefault(k, {key.lower(): k, "clicks": 0, "impressions": 0})
                a["clicks"] += r.get("Clicks", 0)
                a["impressions"] += r.get("Impressions", 0)
        return sorted(agg.values(), key=lambda a: (-a["clicks"], -a["impressions"]))[:20]
    latest = {"top_queries": top(raw["GetQueryStats"], "Query"), "top_pages": top(raw["GetPageStats"], "Query"),
              "clicks": sum(points.get("bing.clicks", {}).values()),
              "impressions": sum(points.get("bing.impressions", {}).values())}
    return {"status": gl.OK, "raw": raw, "points": points, "latest": latest}


# ---- Cloudflare analytics ----------------------------------------------------------------

CF_DAILY = """query($zone: String!, $since: Date!, $until: Date!) {
  viewer { zones(filter: {zoneTag: $zone}) {
    httpRequests1dGroups(limit: 40, filter: {date_geq: $since, date_leq: $until}, orderBy: [date_ASC]) {
      dimensions { date } sum { requests pageViews cachedRequests } uniq { uniques } } } } }"""
CF_AGENTS = """query($zone: String!, $since: Time!, $until: Time!) {
  viewer { zones(filter: {zoneTag: $zone}) {
    httpRequestsAdaptiveGroups(limit: 1000, filter: {datetime_geq: $since, datetime_lt: $until}) {
      count dimensions { userAgent date } } } } }"""


def crawler_of(ua):
    low = (ua or "").lower()
    for name in AI_CRAWLERS:
        if name.lower() in low:
            return name
    return None


def _cf_graphql(ctx, token, query, variables):
    doc = ctx.get_json(f"{CF_API}/graphql", {"Authorization": f"Bearer {token}"}, "POST",
                       {"query": query, "variables": variables})
    errs = doc.get("errors") or []
    if errs:
        msg = "; ".join(str(e.get("message", e)) for e in errs)[:300]
        if re.search(r"not authori[sz]ed|authentication|permission|access", msg, re.I):
            raise NotGranted(f"Cloudflare analytics refused the token: {msg}")
        raise RuntimeError(f"Cloudflare GraphQL: {msg}")
    zones = ((doc.get("data") or {}).get("viewer") or {}).get("zones") or []
    if not zones:
        raise NotGranted("Cloudflare analytics returned no zone for the token (Zone Analytics: Read)")
    return zones[0]


def pull_cloudflare(ctx):
    token = ctx.secret("cloudflare-analytics-token")
    if not token:
        raise NotGranted("no cloudflare-analytics-token secret version")
    zone = env("CLOUDFLARE_ZONE_ID", "")
    if not zone:
        name = env("GROWTH_ZONE_NAME", "hotato.dev")
        try:
            found = ctx.get_json(f"{CF_API}/zones?name={urllib.parse.quote(name)}", {"Authorization": f"Bearer {token}"})
        except urllib.error.HTTPError as exc:
            if _code(exc) in (401, 403):
                raise NotGranted(f"Cloudflare answered HTTP {_code(exc)} to the zone lookup: set CLOUDFLARE_ZONE_ID "
                                 "or give the token Zone: Read")
            raise
        res = found.get("result") or []
        if not res:
            raise NotGranted(f"the token cannot see the zone {name}: set CLOUDFLARE_ZONE_ID or add Zone: Read")
        zone = res[0]["id"]
    today = dt.date.fromisoformat(ctx.today)
    try:
        daily = _cf_graphql(ctx, token, CF_DAILY, {"zone": zone, "since": (today - dt.timedelta(days=30)).isoformat(),
                                                   "until": (today - dt.timedelta(days=1)).isoformat()})
    except urllib.error.HTTPError as exc:
        if _code(exc) in (401, 403):
            raise NotGranted(f"Cloudflare GraphQL answered HTTP {_code(exc)}: the token needs Zone Analytics: Read")
        raise
    raw, points, parts = {"daily": daily.get("httpRequests1dGroups", [])}, {}, {"daily": gl.OK}
    for g in raw["daily"]:
        d = (g.get("dimensions") or {}).get("date")
        if d:
            points.setdefault("cf.requests", {})[d] = (g.get("sum") or {}).get("requests", 0)
            points.setdefault("cf.page_views", {})[d] = (g.get("sum") or {}).get("pageViews", 0)
            points.setdefault("cf.uniques", {})[d] = (g.get("uniq") or {}).get("uniques", 0)
    # AI crawlers by user agent: adaptive groups keep a short window on smaller plans, so a
    # refusal here is recorded and the daily totals still count.
    since = dt.datetime.combine(today - dt.timedelta(days=1), dt.time(), dt.timezone.utc)
    try:
        agents = _cf_graphql(ctx, token, CF_AGENTS, {"zone": zone, "since": since.strftime("%Y-%m-%dT%H:%M:%SZ"),
                                                     "until": (since + dt.timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")})
        crawl = {}
        for g in agents.get("httpRequestsAdaptiveGroups", []):
            bot = crawler_of((g.get("dimensions") or {}).get("userAgent"))
            d = (g.get("dimensions") or {}).get("date")
            if bot and d:
                crawl.setdefault(bot, {}).setdefault(d, 0)
                crawl[bot][d] += g.get("count", 0)
        raw["ai_crawlers"] = crawl
        for bot, by_day in crawl.items():
            points[f"cf.ai_crawler.{bot}"] = by_day
        parts["ai_crawlers"] = gl.OK
    except NotGranted as exc:
        parts["ai_crawlers"], raw["ai_crawlers"] = gl.NOT_GRANTED, {"reason": str(exc)[:300]}
    except Exception as exc:  # noqa: BLE001
        parts["ai_crawlers"], raw["ai_crawlers"] = gl.ERROR, {"reason": redact(f"{type(exc).__name__}: {exc}")[:300]}
    latest = {"zone": zone[:6] + "...", "requests_30d": sum(points.get("cf.requests", {}).values()),
              "page_views_30d": sum(points.get("cf.page_views", {}).values()),
              "ai_crawler_hits_1d": {b: sum(v.values()) for b, v in raw.get("ai_crawlers", {}).items()
                                     if isinstance(v, dict)} if parts["ai_crawlers"] == gl.OK else None}
    return {"status": gl.OK, "parts": parts, "raw": raw, "points": points, "latest": latest}


SOURCES = (("pypi", pull_pypi), ("github", pull_github), ("gsc", pull_gsc), ("bing", pull_bing),
           ("cloudflare", pull_cloudflare))


# ---- the job -------------------------------------------------------------------------------

def run_source(name, fn, ctx):
    """-> result dict with a status, never raises."""
    try:
        res = fn(ctx)
    except NotGranted as exc:
        res = {"status": gl.NOT_GRANTED, "reason": scrub(str(exc))[:400]}
    except Exception as exc:  # noqa: BLE001 - one source never fails the job
        code = _code(exc)
        why = scrub(f"{type(exc).__name__}: {exc}" + (f" (HTTP {code})" if code else ""))[:400]
        res = {"status": gl.ERROR, "reason": why}
        alert("growth_source_error", "WARNING", f"{name}: {why}", JOB)
    res["source"] = name
    return res


def fold_metrics(results, today, at, mode):
    def fn(m):
        m.setdefault("schema", 1)
        m["updated"], m["mode"] = at, mode
        for name, res in results.items():
            m.setdefault("sources", {})[name] = {"status": res["status"], "at": at, "reason": res.get("reason"),
                                                 "parts": res.get("parts")}
            if res["status"] == gl.OK:
                m.setdefault("latest", {})[name] = res.get("latest", {})
                gl.merge_series(m, res.get("points", {}), today)
        return m
    return fn


def job(store, rec, ctx=None):
    why = gl.stopped(store, JOB)
    if why:
        return {"skipped": why}
    at = now()
    today = gl.day(at)
    ctx = ctx or Ctx(today)
    ctx.today = today
    mode = "shadow" if common.dry_run() else "live"
    results = {}
    for name, fn in SOURCES:
        res = run_source(name, fn, ctx)
        res.update(day=today, pulled=at.isoformat(), mode=mode)
        store.put_json(f"{gl.RAW}{today}/{name}.json", res)
        results[name] = res
    store.update_json(gl.METRICS, fold_metrics(results, today, at.isoformat(), mode), {})
    frozen = []
    for name, res in results.items():
        if res["status"] == gl.OK and all(v == gl.OK for v in (res.get("parts") or {}).values()):
            doc = {"source": name, "frozen": today, "latest": res.get("latest", {}), "points": res.get("points", {})}
            if gl.freeze_once(store, f"{gl.BASELINE}{name}.json", doc)["frozen"] == today:
                frozen.append(name)
    rec["sources"] = {n: r["status"] for n, r in results.items()}
    rec["baselines_frozen"] = frozen
    counts = {s: sum(1 for r in results.values() if r["status"] == s) for s in (gl.OK, gl.NOT_GRANTED, gl.ERROR)}
    return f"{counts[gl.OK]} ok, {counts[gl.NOT_GRANTED]} not granted, {counts[gl.ERROR]} errors"


def main(argv=None):
    main_guard(JOB, job)


if __name__ == "__main__":
    main(sys.argv[1:])
