"""Insights: at most one technical article a week on hotato.dev/atlas/notes/, built only from
public Atlas records (the live feed at hotato.dev/atlas/feed.json).

  daily   hotato-insights-daily. ZERO model calls. Diffs the live feed against the last pass,
          scores what is new (new failure modes, recorded fixes, report spikes, threshold
          crossings, stack spikes) and appends candidates to insights/candidates.json.
  weekly  hotato-insights-weekly. If the week's unpublished candidates clear the bar: ONE draft
          call and ONE review call (Gemini on Vertex, the Atlas client). Fail-closed gates, then
          the note is stored in insights/notes/. The hourly Atlas job renders stored notes into
          its site checkout (overlay()) and deploys them through its own guarded publish path.

State lives in the state bucket under insights/. INSIGHTS_ENABLED=0 stops both jobs; the global
kill switch and DRY_RUN apply through common.run_job (shadow: the draft is saved under
insights/drafts/, nothing is queued for the site).
"""
import datetime as dt
import html
import json
import os
import re
import sys

from common import alert, dry_run, env_float, main_guard, now

FEED_URL = "https://hotato.dev/atlas/feed.json"
SNAPSHOT, CANDIDATES, PUBLISHED = "insights/snapshot.json", "insights/candidates.json", "insights/published.json"
NOTES = "insights/notes/"
THRESHOLDS = (5, 10, 20, 50, 100)
KEEP_DAYS = 60


def enabled():
    return os.environ.get("INSIGHTS_ENABLED", "1").strip().lower() not in ("0", "false", "no", "off")


def site_url():
    return os.environ.get("ATLAS_SITE_URL", "https://hotato.dev").rstrip("/")


# ---- daily: deterministic scoring ------------------------------------------------------

def summarize(feed):
    """feed.json -> {atlas_id: compact record}."""
    out = {}
    for e in feed.get("entries", []):
        if not isinstance(e, dict) or not e.get("atlas_id") or e.get("withdrawn"):
            continue
        fixed = [h for h in e.get("status_history", []) if h.get("to") == "fixed"]
        out[e["atlas_id"]] = {
            "atlas_id": e["atlas_id"], "url": e.get("url", ""), "class": e.get("pattern_class", ""),
            "statement": e.get("statement", ""), "status": e.get("status", ""),
            "reports": int(e.get("report_count") or 0), "sources": int(e.get("independent_sources") or 0),
            "stacks": sorted(e.get("stacks") or []), "first_reported": (e.get("first_reported") or "")[:10],
            "last_reported": (e.get("last_reported") or "")[:10],
            "fix": ({"date": (fixed[-1].get("evidence_date") or "")[:10], "url": fixed[-1].get("evidence_url", "")}
                    if fixed else None),
            "refs": [r["url"] for r in e.get("references", []) if r.get("url")][:6]}
    return out


def score(prev, cur, day):
    """Candidates from two snapshots. Pure. Each: kind, ids, score, detail, day."""
    out = []
    for i, r in cur.items():
        p = prev.get(i)
        if p is None:
            out.append(dict(kind="new_pattern", ids=[i], score=3 + (2 if r["reports"] >= 3 else 0),
                            detail={"reports": r["reports"]}))
            continue
        if r["status"] == "fixed" and p["status"] != "fixed" and r["fix"] and r["fix"]["url"]:
            out.append(dict(kind="fix_recorded", ids=[i], score=6 + min(r["reports"], 6),
                            detail={"reports": r["reports"], "fix_date": r["fix"]["date"]}))
        d = r["reports"] - p["reports"]
        if d >= max(3, p["reports"] // 4):
            out.append(dict(kind="report_spike", ids=[i], score=min(10, 3 + d // 2),
                            detail={"before": p["reports"], "after": r["reports"], "added": d}))
        for t in THRESHOLDS:
            if p["reports"] < t <= r["reports"]:
                out.append(dict(kind="threshold", ids=[i], score=4, detail={"threshold": t, "reports": r["reports"]}))
    for s in sorted({s for r in cur.values() for s in r["stacks"]}):
        tot = lambda snap: sum(r["reports"] for r in snap.values() if s in r["stacks"])
        d = tot(cur) - tot(prev)
        if prev and d >= 5:
            ids = [i for i, r in cur.items() if s in r["stacks"] and r["reports"] > prev.get(i, {}).get("reports", 0)]
            out.append(dict(kind="stack_spike", ids=sorted(ids)[:6], score=min(10, 3 + d // 3),
                            detail={"stack": s, "added": d, "total": tot(cur)}))
    for c in out:
        c["day"] = day
        c["key"] = c["kind"] + ":" + ",".join(c["ids"]) + ":" + json.dumps(c["detail"].get("stack", c["detail"].get("threshold", "")))
    return out


def daily(store, rec, fetch=None):
    if not enabled():
        rec["skipped"] = "INSIGHTS_ENABLED is off"
        return rec["skipped"]
    import atlas_site
    raw = (fetch or atlas_site.fetch_url)(f"{site_url()}/atlas/feed.json")
    try:
        cur = summarize(json.loads(raw))
    except (ValueError, TypeError):
        cur = {}
    if not cur:
        alert("insights_feed_unreadable", "WARNING", "the live Atlas feed did not parse; nothing scored", "insights-daily")
        return "no feed"
    prev = store.get_json(SNAPSHOT)
    day = now().strftime("%Y-%m-%d")
    cands = score(prev["records"], cur, day) if prev else []   # first pass is a baseline only
    store.put_json(SNAPSHOT, {"day": day, "records": cur})
    if cands:
        def add(d):
            horizon = (now() - dt.timedelta(days=KEEP_DAYS)).strftime("%Y-%m-%d")
            d["items"] = [c for c in d.get("items", []) if c["day"] >= horizon] + cands
            return d
        store.update_json(CANDIDATES, add, {"items": []})
    rec["candidates_added"] = len(cands)
    return f"{len(cands)} candidates"


# ---- weekly: select, draft, gate, review, store ----------------------------------------

def select(items, published, today, min_total=None, min_items=2, days=7):
    """-> (chosen candidates, total) when the week clears the bar, else ([], total)."""
    min_total = env_float("INSIGHTS_MIN_SCORE", 10) if min_total is None else min_total
    horizon = (dt.date.fromisoformat(today) - dt.timedelta(days=days)).isoformat()
    used = set(published.get("topics", []))
    fresh, seen = [], set()
    for c in sorted(items, key=lambda c: -c["score"]):
        if c["day"] >= horizon and c["key"] not in used and c["key"] not in seen:
            seen.add(c["key"])
            fresh.append(c)
    top = fresh[:5]
    total = sum(c["score"] for c in top)
    return (top if total >= min_total and len(top) >= min_items else []), total


def build_facts(chosen, cur, today):
    ids = []
    for c in chosen:
        ids += [i for i in c["ids"] if i not in ids]
    return {"as_of": today, "site": "https://hotato.dev",
            "events": [{k: c[k] for k in ("kind", "ids", "detail", "day")} for c in chosen],
            "records": [cur[i] for i in ids if i in cur]}


NUM_RE = re.compile(r"\d+(?:\.\d+)?")
URL_RE = re.compile(r"https?://[^\s)\]\"'<>]+")
WORDS = re.compile(r"\b(two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|dozen|twenty|thirty|forty|fifty|hundred|thousand|half)\b", re.I)
BANNED = [
    (re.compile(r"\b(real|really|honest|honestly|actual|actually|genuine|genuinely|authentic)\b", re.I), "vouching word"),
    (re.compile(r"coming soon|roadmap|not yet|stay tuned|we will|we plan|planned|upcoming|in the future|will soon", re.I), "roadmap text"),
    (re.compile(r"\b(customers?|clients?)\b", re.I), "customer reference"),
    (re.compile(r"\b(benchmarks?|architecture|weights|our (model|models|engine|detector|classifier)|hotato'?s (model|engine|detector|internals)|internal(ly)?|proprietary|unpublished)\b", re.I), "internals"),
]


def norm_num(s):
    return str(float(s)).rstrip("0").rstrip(".") if "." in s else str(int(s))


def article_text(a):
    parts = [a.get("title", ""), a.get("summary", "")]
    for s in a.get("sections", []):
        parts.append(s.get("heading", ""))
        parts += [p.get("text", "") for p in s.get("paragraphs", [])]
    return "\n".join(parts)


def gate_problems(a, facts, published):
    """Every deterministic gate. [] means the article may go to review."""
    if not isinstance(a, dict) or not isinstance(a.get("sections"), list) or not a["sections"]:
        return ["article is not the expected structure"]
    bad = []
    text, blob = article_text(a), json.dumps(facts)
    ids = {r["atlas_id"] for r in facts["records"]}
    allowed_nums = {norm_num(n) for n in NUM_RE.findall(blob)}
    for n in sorted(set(NUM_RE.findall(text.replace(",", "")))):
        if norm_num(n) not in allowed_nums:
            bad.append(f"number {n} is not in the facts")
    if WORDS.search(text):
        bad.append(f"spelled-out number {WORDS.search(text).group(0)!r}: use digits that appear in the facts")
    allowed_urls = {u for u in URL_RE.findall(blob)}
    for u in URL_RE.findall(text):
        u = u.rstrip(".,;")
        if not (u in allowed_urls or re.match(r"https://hotato\.dev(/|$)", u)):
            bad.append(f"link {u} is not hotato.dev or a source in the facts")
    if re.search(r"[<>]", text):
        bad.append("markup in text")
    for rx, why in BANNED:
        m = rx.search(text)
        if m:
            bad.append(f"{why}: {m.group(0)!r}")
    paras = [p for s in a["sections"] for p in s.get("paragraphs", [])]
    if not paras or len(a.get("title", "")) < 8 or not a.get("summary"):
        bad.append("missing title, summary or paragraphs")
    for p in paras:
        c = p.get("cites")
        if not c or not set(c) <= ids:
            bad.append(f"paragraph without a valid Atlas citation: {p.get('text', '')[:50]!r}")
    return bad + dupe_problems(a, published)


def words(s):
    return {w for w in re.findall(r"[a-z]{4,}", s.lower())}


def slugify(title):
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", title.lower())).strip("-")[:60].strip("-")


def dupe_problems(a, published):
    slug = slugify(a.get("title", ""))
    if not slug:
        return ["title gives no slug"]
    bad = []
    for n in published.get("notes", []):
        w1, w2 = words(a["title"] + " " + a.get("summary", "")), words(n["title"] + " " + n.get("summary", ""))
        if n["slug"] == slug:
            bad.append(f"slug {slug} is already published")
        elif w1 and w2 and len(w1 & w2) / len(w1 | w2) > 0.6:
            bad.append(f"too close to published note {n['slug']}")
    return bad


DRAFT_PROMPT = """You write a short technical article for engineers who run voice agents, from the structured facts below and nothing else.
Rules: use only the facts; every paragraph needs "cites", a non-empty list of atlas_id values from the facts; write numbers as digits that appear in the facts; no spelled-out numbers; no markup; no links except the source or hotato.dev URLs in the facts; no marketing, no praise, no claims about any tool's internals, no customers, no predictions, no roadmap. Explain the recurring failure pattern, what fixed it when a fix is recorded, and where the reports spike by stack. 3 to 5 sections, plain sentences.
Return JSON: {{"title": str, "summary": str (one sentence), "sections": [{{"heading": str, "paragraphs": [{{"text": str, "cites": [atlas_id]}}]}}]}}
FACTS:
{facts}"""
REVIEW_PROMPT = """You review a draft article against its facts. Verdict "pass" only if every claim is stated in the facts and cited to the right record, nothing is invented or inferred beyond them, and there is no promotional tone. Otherwise "fail".
Return JSON: {{"verdict": "pass"|"fail", "problems": [str]}}
FACTS:
{facts}
ARTICLE:
{article}"""


def ask(engine, prompt):
    raw = engine.run(prompt, None)
    try:
        return json.loads(raw)
    except (ValueError, TypeError):
        m = re.search(r"\{.*\}", raw or "", re.S)
        return json.loads(m.group(0)) if m else None


def engines():
    import atlas_job as aj
    aj.RESOLVED["model"] = aj.models.resolve("atlas")
    d, r = aj.GeminiEngine(), aj.GeminiEngine(model=aj.cfg("ATLAS_REVIEWER_MODEL", "") or None)
    d.name, r.name = "insights-drafter", "insights-reviewer"
    return d, r


def weekly(store, rec, make_engines=None, fetch=None):
    if not enabled():
        rec["skipped"] = "INSIGHTS_ENABLED is off"
        return rec["skipped"]
    today = now().strftime("%Y-%m-%d")
    published = store.get_json(PUBLISHED, {"topics": [], "notes": []})
    chosen, total = select((store.get_json(CANDIDATES) or {}).get("items", []), published, today)
    rec["week_score"] = total
    if not chosen:
        rec["skipped"] = f"nothing worth sharing this week (score {total})"
        return rec["skipped"]
    import atlas_site
    cur = summarize(json.loads((fetch or atlas_site.fetch_url)(f"{site_url()}/atlas/feed.json") or "{}"))
    facts = build_facts(chosen, cur, today)
    if not facts["records"]:
        rec["skipped"] = "the chosen records are not in the live feed"
        return rec["skipped"]
    drafter, reviewer = (make_engines or engines)()
    try:
        fj = json.dumps(facts, indent=1)
        article = ask(drafter, DRAFT_PROMPT.format(facts=fj))
        problems = gate_problems(article, facts, published)
        verdict = None
        if not problems:
            verdict = ask(reviewer, REVIEW_PROMPT.format(facts=fj, article=json.dumps(article, indent=1)))
            if not (isinstance(verdict, dict) and verdict.get("verdict") == "pass" and not verdict.get("problems")):
                problems = ["reviewer: " + json.dumps(verdict)[:300]]
    finally:
        try:
            import atlas_job as aj
            aj.charge(store, rec)
        except Exception:  # noqa: BLE001 - spend booking must not hide the outcome
            pass
    if problems:
        rec["refused"] = problems[:8]
        alert("insights_refused", "WARNING", "no article published: " + "; ".join(problems[:4]), "insights-weekly")
        return "refused"
    slug = slugify(article["title"])
    note = {"slug": slug, "title": article["title"], "summary": article["summary"], "date": today,
            "sections": article["sections"], "records": [r["atlas_id"] for r in facts["records"]]}
    if dry_run():
        store.put_json(f"insights/drafts/{slug}.json", note)
        rec["would_publish"] = slug
        return "shadow"
    store.put_json(NOTES + slug + ".json", note)
    def add(d):
        d["topics"] = sorted(set(d.get("topics", [])) | {c["key"] for c in chosen})
        d["notes"] = d.get("notes", []) + [{"slug": slug, "title": note["title"], "summary": note["summary"], "date": today}]
        return d
    store.update_json(PUBLISHED, add, {"topics": [], "notes": []})
    alert("insights_published", "WARNING", f"new Atlas note queued for hotato.dev/atlas/notes/{slug}/ "
          f"(the hourly Atlas job deploys it): {note['title']}", "insights-weekly")
    rec["published"] = slug
    return "published"


# ---- rendering into the site checkout (called by the hourly Atlas job) -------------------

def _shell(donor, title, desc, canonical, main):
    h = donor
    h = re.sub(r"<title>.*?</title>", "<title>%s | Hotato</title>" % html.escape(title), h, 1, re.S)
    h = re.sub(r'<meta name="description"[^>]*>', '<meta name="description" content="%s">' % html.escape(desc, True), h, 1)
    h = re.sub(r'<link rel="canonical"[^>]*>', '<link rel="canonical" href="%s">' % canonical, h, 1)
    h = re.sub(r'<meta property="og:[^>]*>\n?|<meta name="twitter:[^>]*>\n?|<script type="application/ld\+json">.*?</script>\n?', "", h, flags=re.S)
    return re.sub(r'<main id="main">.*?</main>', lambda m: '<main id="main">\n%s\n</main>' % main, h, 1, re.S)


def _article_main(note, urls):
    e = html.escape
    secs = []
    for s in note["sections"]:
        ps = "".join("<p>%s <span class=\"ct\">%s</span></p>" % (
            e(p["text"]), " ".join('<a href="%s">%s</a>' % (e(urls.get(c, "/atlas/")), e(c)) for c in p["cites"]))
            for p in s["paragraphs"])
        secs.append('<section><h2>%s</h2>%s</section>' % (e(s["heading"]), ps))
    return ('<header class="section-head"><nav class="crumb" aria-label="Breadcrumb"><a href="/">Home</a>'
            '<span class="sep" aria-hidden="true">/</span><a href="/atlas/">Failure atlas</a>'
            '<span class="sep" aria-hidden="true">/</span><a href="/atlas/notes/">Notes</a></nav>'
            '<div><h1>%s</h1><p class="ct">%s</p></div><p class="lede">%s</p></header>\n%s'
            % (e(note["title"]), e(note["date"]), e(note["summary"]), "\n".join(secs)))


def overlay(store, tree, rec=None):
    """Write every stored note into tree/atlas/notes/, link the index from the Atlas index and
    list them in the Atlas sitemap. Notes are source-of-truth in the bucket, so each hourly render
    keeps them. -> number of notes. Never raises into the Atlas run."""
    try:
        import atlas_state
        keys = atlas_state.list_keys(store, NOTES)
        notes = sorted((store.get_json(k) for k in keys if k.endswith(".json")), key=lambda n: n["date"], reverse=True)
        if not notes:
            return 0
        atlas = os.path.join(tree, "atlas")
        donor = open(os.path.join(atlas, "index.html"), encoding="utf-8").read()
        feed = json.load(open(os.path.join(atlas, "feed.json")))
        urls = {e["atlas_id"]: e.get("url", "") for e in feed.get("entries", []) if e.get("atlas_id")}
        base = site_url()
        for n in notes:
            d = os.path.join(atlas, "notes", n["slug"])
            os.makedirs(d, exist_ok=True)
            open(os.path.join(d, "index.html"), "w", encoding="utf-8").write(
                _shell(donor, n["title"], n["summary"], f"{base}/atlas/notes/{n['slug']}/", _article_main(n, urls)))
        rows = "".join('<li><a href="/atlas/notes/%s/">%s</a> <span class="ct">%s</span><br>%s</li>' % (
            n["slug"], html.escape(n["title"]), n["date"], html.escape(n["summary"])) for n in notes)
        idx = ('<header class="section-head"><nav class="crumb" aria-label="Breadcrumb"><a href="/">Home</a>'
               '<span class="sep" aria-hidden="true">/</span><a href="/atlas/">Failure atlas</a>'
               '<span class="sep" aria-hidden="true">/</span><span>Notes</span></nav>'
               '<div><h1>Atlas notes</h1></div><p class="lede">What the public reports in the Atlas show about recurring '
               'voice agent failures, what fixed them, and where they spike by stack.</p></header>'
               '<section><ul>%s</ul></section>' % rows)
        open(os.path.join(atlas, "notes", "index.html"), "w", encoding="utf-8").write(
            _shell(donor, "Atlas notes", "Articles built from public Atlas records.", f"{base}/atlas/notes/", idx))
        p = os.path.join(atlas, "index.html")
        if "/atlas/notes/" not in donor:
            link = '<p class="ct"><a href="/atlas/notes/">Atlas notes</a>: %d articles from the records</p>\n' % len(notes)
            open(p, "w", encoding="utf-8").write(donor.replace("</main>", link + "</main>", 1))
        sm = os.path.join(atlas, "sitemap.xml")
        if os.path.exists(sm):
            x = open(sm, encoding="utf-8").read()
            add = "".join(f"  <url><loc>{base}/atlas/notes/{s}/</loc></url>\n" for s in ["", *[n["slug"] for n in notes]])
            open(sm, "w", encoding="utf-8").write(x.replace("</urlset>", add + "</urlset>", 1))
        return len(notes)
    except Exception as exc:  # noqa: BLE001 - a bad note must not stop the Atlas deploy
        alert("insights_overlay_failed", "WARNING", f"notes not rendered: {type(exc).__name__}: {exc}"[:300])
        return 0


def main(argv=None):
    mode = (argv or sys.argv[1:] or ["daily"])[0]
    if mode not in ("daily", "weekly"):
        raise SystemExit("usage: insights.py daily|weekly")
    main_guard(f"insights-{mode}", daily if mode == "daily" else weekly)


if __name__ == "__main__":
    main()
