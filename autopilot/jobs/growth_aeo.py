"""growth-aeo-weekly: the answer-engine panel (AEO / GEO baseline and metric).

Once a week, every question in the versioned panel autopilot/growth/aeo_panel.json is asked to
each configured answer-engine provider. For each answer we record whether hotato is mentioned
(the word in the answer) and whether it is cited (a source on hotato.dev, the hotato repository
or its PyPI page), plus every cited source, so the gaps (questions where others are cited and we
are not) can become content items later. The citation rate is the GEO metric.

Providers are pluggable (PROVIDERS). Today only "vertex-gemini" runs: Gemini on Vertex AI with
Google Search grounding, paid by the project's credits, model from gates/policy.json
models.growth-aeo. A provider that needs a key ("perplexity": secret perplexity-api-key) records
"not_granted" until its key exists. AEO_PROVIDERS picks which run (comma separated).

Spend: before asking, the run debits its worst case (questions x providers x
AEO_USD_PER_QUESTION) against the agents ledger (AGENTS_CAP_USD) and refuses runs whose worst
case is above AEO_RUN_MAX_USD.

Stored (state bucket only, no outward write in any mode; the mode is recorded):
  growth/aeo/runs/<day>/<provider>.json   every answer, its sources and flags
  growth/aeo/latest.json                  the newest summary per provider
  growth/aeo/history.jsonl                one summary line per provider per run
  growth/baseline/aeo-<provider>.json     the first summary, frozen
  growth/metrics.json                     series aeo.mention_rate|<p>, aeo.citation_rate|<p>
"""
import concurrent.futures as cf
import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import common
from common import alert, debit, env_float, main_guard, now, redact
import growth_lib as gl

JOB = "growth-aeo-weekly"
MODEL_KEY = "growth-aeo"
PANEL = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "growth", "aeo_panel.json")
AEO = gl.PREFIX + "aeo/"
MENTION = re.compile(r"\bhotato\b", re.I)
OWN_DOMAINS = ("hotato.dev",)
OWN_URL_PARTS = ("github.com/attenlabs/hotato", "pypi.org/project/hotato")
REDIRECT_HOSTS = ("vertexaisearch.cloud.google.com",)


# ---- panel ---------------------------------------------------------------------------------

def load_panel(path=None):
    path = path or os.environ.get("AEO_PANEL") or PANEL
    raw = open(path, "rb").read()
    doc = json.loads(raw)
    doc["sha"] = hashlib.sha256(raw).hexdigest()[:16]
    return doc


def panel_problems(doc, lo=40, hi=60):
    """-> list of problems; empty when the panel is usable."""
    out = []
    qs = doc.get("questions") or []
    if not doc.get("version"):
        out.append("no version")
    if not lo <= len(qs) <= hi:
        out.append(f"{len(qs)} questions (want {lo} to {hi})")
    ids = [q.get("id") for q in qs]
    if len(set(ids)) != len(ids) or not all(ids):
        out.append("question ids are missing or repeated")
    for q in qs:
        if not (q.get("q") and q.get("platform") and q.get("topic")):
            out.append(f"{q.get('id')}: needs q, platform and topic")
        if MENTION.search(q.get("q", "")):
            out.append(f"{q.get('id')}: names hotato (the panel measures unprompted answers)")
    return out


# ---- sources -------------------------------------------------------------------------------

def domain_of(url):
    try:
        host = urllib.parse.urlsplit(url).hostname or ""
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


def is_own(src):
    dom = (src.get("domain") or "").lower()
    url = (src.get("url") or "").lower()
    return any(dom == d or dom.endswith("." + d) for d in OWN_DOMAINS) or any(p in url for p in OWN_URL_PARTS)


class _NoFollow(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def resolve_redirect(uri, timeout=10):
    """Grounding sources come as vertexaisearch redirect links; one HEAD without following
    gives the real URL (Location). -> the target URL or None."""
    req = urllib.request.Request(uri, method="HEAD", headers={"User-Agent": common.USER_AGENT})
    opener = urllib.request.build_opener(_NoFollow)
    try:
        with opener.open(req, timeout=timeout) as r:
            return r.headers.get("Location")
    except urllib.error.HTTPError as e:
        return e.headers.get("Location") if 300 <= e.code < 400 else None
    except (urllib.error.URLError, OSError, ValueError):
        return None


def make_source(uri, title, resolver=None, budget=None):
    """-> {"uri", "url", "title", "domain"}. url is the resolved target when uri is a grounding
    redirect (and the resolve budget allows), else uri. A redirect left unresolved takes its
    domain from the title, which Vertex sets to the source's domain."""
    url = uri or ""
    if domain_of(url) in REDIRECT_HOSTS:
        target = None
        if resolver and (budget is None or budget["left"] > 0):
            if budget is not None:
                budget["left"] -= 1
            target = resolver(url)
        url = target or ""
    dom = domain_of(url) if url else ""
    if not dom and title and re.fullmatch(r"[A-Za-z0-9.-]+\.[A-Za-z]{2,}", title.strip()):
        dom = title.strip().lower()
        dom = dom[4:] if dom.startswith("www.") else dom
    return {"uri": uri, "url": url, "title": title or "", "domain": dom}


# ---- providers -----------------------------------------------------------------------------

class Provider:
    """ready() -> (True, "") or (False, reason); ask(question_text) -> {"text", "sources",
    "queries", "model"}. ask may raise; the run records the error for that question."""
    name = "base"

    def ready(self):
        return False, "not implemented"

    def ask(self, text):
        raise NotImplementedError


def _attr(obj, *path):
    for p in path:
        if obj is None:
            return None
        obj = obj.get(p) if isinstance(obj, dict) else getattr(obj, p, None)
    return obj


class VertexGrounded(Provider):
    """Gemini on Vertex AI with the Google Search tool (google-genai, Vertex mode, the job's
    own identity). The model comes from gates/policy.json models.growth-aeo."""
    name = "vertex-gemini"

    def __init__(self, client=None, model=None, resolver=None, attempts=3, sleep=time.sleep):
        self._client, self.model, self.attempts, self.sleep = client, model, attempts, sleep
        self.resolver = resolver if resolver is not None else resolve_redirect
        self.budget = {"left": int(env_float("AEO_RESOLVE_MAX", 600))}

    def ready(self):
        if self.model is None:
            import vertex_models
            self.model = vertex_models.resolve(MODEL_KEY)  # raises ModelUnavailable (already alerted)
        return True, ""

    def _c(self):
        if self._client is None:
            from google import genai
            import vertex_models
            self._client = genai.Client(vertexai=True, project=os.environ["GCP_PROJECT"],
                                        location=vertex_models.vertex_region(),
                                        http_options={"timeout": int(env_float("AEO_TIMEOUT_S", 120) * 1000)})
        return self._client

    def ask(self, text):
        conf = {"tools": [{"google_search": {}}], "temperature": float(env_float("AEO_TEMPERATURE", 0.2))}
        resp = None
        for i in range(self.attempts):
            try:
                resp = self._c().models.generate_content(model=self.model, contents=text, config=conf)
                break
            except Exception as exc:  # noqa: BLE001 - retry transient, else raise
                code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
                if code not in (429, 500, 502, 503, 504) or i == self.attempts - 1:
                    raise
                self.sleep(min(30, 2 ** (i + 1)))
        cand = (_attr(resp, "candidates") or [None])[0]
        meta = _attr(cand, "grounding_metadata")
        sources, seen = [], set()
        for ch in _attr(meta, "grounding_chunks") or []:
            uri, title = _attr(ch, "web", "uri"), _attr(ch, "web", "title")
            if uri and uri not in seen:
                seen.add(uri)
                sources.append(make_source(uri, title, self.resolver, self.budget))
        usage = _attr(resp, "usage_metadata")
        return {"text": _attr(resp, "text") or "", "sources": sources, "model": self.model,
                "queries": list(_attr(meta, "web_search_queries") or []),
                "tokens": {"in": int(_attr(usage, "prompt_token_count") or 0),
                           "out": int(_attr(usage, "candidates_token_count") or 0)}}


class Perplexity(Provider):
    """Perplexity Sonar (chat completions API). Runs only once the secret perplexity-api-key has
    a version and "perplexity" is in AEO_PROVIDERS."""
    name = "perplexity"
    URL = "https://api.perplexity.ai/chat/completions"

    def __init__(self, secret=None, http=None):
        self.secret = secret or common.read_secret
        self.http = http or common.http_resp
        self.key = None
        self.model = os.environ.get("AEO_PERPLEXITY_MODEL", "sonar")

    def ready(self):
        self.key = self.secret("perplexity-api-key")
        return (True, "") if self.key else (False, "no perplexity-api-key secret version")

    def ask(self, text):
        body = json.dumps({"model": self.model, "messages": [{"role": "user", "content": text}]}).encode()
        _, _, raw = self.http(self.URL, "POST", {"Authorization": f"Bearer {self.key}",
                                                 "Content-Type": "application/json"}, body, 90)
        doc = json.loads(raw)
        urls = list(doc.get("citations") or []) or [r.get("url") for r in doc.get("search_results") or [] if r.get("url")]
        text_out = ((doc.get("choices") or [{}])[0].get("message") or {}).get("content", "")
        return {"text": text_out, "model": self.model, "queries": [],
                "sources": [make_source(u, "") for u in dict.fromkeys(urls)]}


PROVIDERS = {VertexGrounded.name: VertexGrounded, Perplexity.name: Perplexity}


def configured():
    names = [n.strip() for n in os.environ.get("AEO_PROVIDERS", "vertex-gemini").split(",") if n.strip()]
    return names or ["vertex-gemini"]


# ---- scoring -------------------------------------------------------------------------------

def score_answer(q, ans):
    own = [s for s in ans.get("sources", []) if is_own(s)]
    return {"id": q["id"], "platform": q["platform"], "topic": q["topic"], "q": q["q"],
            "mentioned": bool(MENTION.search(ans.get("text") or "")), "cited": bool(own),
            "sources": ans.get("sources", []), "queries": ans.get("queries", []),
            "text": (ans.get("text") or "")[:int(env_float("AEO_KEEP_CHARS", 6000))]}


def summarize(rows, provider, model, panel, day):
    ok = [r for r in rows if "error" not in r]
    n = len(ok)
    by_platform, domains = {}, {}
    for r in ok:
        p = by_platform.setdefault(r["platform"], {"n": 0, "mentioned": 0, "cited": 0})
        p["n"] += 1
        p["mentioned"] += r["mentioned"]
        p["cited"] += r["cited"]
        for dom in {s["domain"] for s in r["sources"] if s.get("domain")}:
            domains[dom] = domains.get(dom, 0) + 1
    others = sorted(((d, c) for d, c in domains.items() if not is_own({"domain": d})), key=lambda dc: (-dc[1], dc[0]))
    return {
        "day": day, "provider": provider, "model": model, "panel_version": panel["version"], "panel_sha": panel["sha"],
        "asked": len(rows), "answered": n, "errors": len(rows) - n,
        "mentioned": sum(r["mentioned"] for r in ok), "cited": sum(r["cited"] for r in ok),
        "mention_rate": round(sum(r["mentioned"] for r in ok) / n, 4) if n else None,
        "citation_rate": round(sum(r["cited"] for r in ok) / n, 4) if n else None,
        "by_platform": by_platform,
        "top_cited_domains": [{"domain": d, "answers": c} for d, c in others[:25]],
        "gaps": [r["id"] for r in ok if not r["cited"]],
    }


def ask_all(provider, questions, parallel=4):
    def one(q):
        try:
            return score_answer(q, provider.ask(q["q"]))
        except Exception as exc:  # noqa: BLE001 - one question never stops the panel
            return {"id": q["id"], "platform": q["platform"], "topic": q["topic"], "q": q["q"],
                    "error": redact(f"{type(exc).__name__}: {exc}")[:300]}
    with cf.ThreadPoolExecutor(max_workers=max(1, parallel)) as ex:
        return list(ex.map(one, questions))


# ---- the job -------------------------------------------------------------------------------

def job(store, rec, providers=None, panel=None):
    why = gl.stopped(store, JOB)
    if why:
        return {"skipped": why}
    panel = panel or load_panel()
    probs = panel_problems(panel)
    if probs:
        alert("growth_panel_invalid", "ERROR", "; ".join(probs)[:500], JOB)
        return {"skipped": "panel invalid: " + "; ".join(probs)[:200]}
    at = now()
    today = gl.day(at)
    mode = "shadow" if common.dry_run() else "live"
    if providers is None:
        providers = [PROVIDERS[n]() if n in PROVIDERS else None for n in configured()]
        unknown = [n for n, p in zip(configured(), providers) if p is None]
        if unknown:
            alert("growth_provider_unknown", "WARNING", f"AEO_PROVIDERS names unknown providers {unknown}", JOB)
        providers = [p for p in providers if p is not None]
    status, ready = {}, []
    for p in providers:
        ok, reason = p.ready()
        status[p.name] = {"status": gl.OK if ok else gl.NOT_GRANTED, "reason": reason or None}
        if ok:
            ready.append(p)
    rec["providers"] = status
    if not ready:
        return {"skipped": "no answer-engine provider is ready: " + ", ".join(f"{k}: {v['reason']}" for k, v in status.items())}
    qs = panel["questions"]
    worst = round(len(qs) * len(ready) * env_float("AEO_USD_PER_QUESTION", 0.06), 4)
    run_max = env_float("AEO_RUN_MAX_USD", 6)
    if worst > run_max:
        alert("growth_run_cap", "WARNING", f"worst case USD {worst} is above AEO_RUN_MAX_USD {run_max}", JOB)
        return {"skipped": f"worst case USD {worst} above the per-run cap {run_max}"}
    if not debit(store, "agents", worst, env_float("AGENTS_CAP_USD", 0)):
        return {"skipped": f"agents spend cap reached (needed USD {worst})"}
    rec["debited_usd"] = worst
    summaries = {}
    for p in ready:
        rows = ask_all(p, qs, int(env_float("AEO_PARALLEL", 4)))
        summ = summarize(rows, p.name, getattr(p, "model", None), panel, today)
        summ["mode"] = mode
        store.put_json(f"{AEO}runs/{today}/{p.name}.json", {"summary": summ, "answers": rows})
        store.append_jsonl(f"{AEO}history.jsonl", summ)
        if summ["answered"] and summ["errors"] <= len(rows) // 2:  # only a mostly answered run is a baseline
            gl.freeze_once(store, f"{gl.BASELINE}aeo-{p.name}.json", dict(summ, frozen=today))
        summaries[p.name] = summ
        if summ["errors"] > len(rows) // 2:
            alert("growth_aeo_errors", "WARNING", f"{p.name}: {summ['errors']} of {len(rows)} questions failed", JOB)

    def fold(d):
        d.update(summaries)
        return d
    store.update_json(f"{AEO}latest.json", fold, {})

    def metrics(m):
        pts = {}
        for name, s in summaries.items():
            for k in ("mention_rate", "citation_rate"):
                if s[k] is not None:
                    pts[f"aeo.{k}|{name}"] = {today: s[k]}
        return gl.merge_series(m, pts, today)
    store.update_json(gl.METRICS, metrics, {})
    rec["summary"] = {n: {k: s[k] for k in ("answered", "mention_rate", "citation_rate")} for n, s in summaries.items()}
    return "; ".join(f"{n}: cited {s['cited']}/{s['answered']}, mentioned {s['mentioned']}/{s['answered']}"
                     for n, s in summaries.items())


def main(argv=None):
    main_guard(JOB, job)


if __name__ == "__main__":
    main(sys.argv[1:])
