"""The Atlas jobs: keep hotato.dev/atlas current with no person in the loop.

One script, four modes (the Cloud Run job passes the mode as its first argument):

  run      hotato-atlas, hourly. Collect, classify new reports on a time budget, run the
           propose/review loop, render the pages into a checkout of the exact site release that
           is live, check them against what is published, deploy, and confirm the live feed.
           Collection stays hourly; the deploy is skipped ("skipped: unchanged") when the render
           differs from the last verified deploy only in its data timestamp, and is forced at
           least every ATLAS_FORCE_PUBLISH_H (24) hours.
  recheck  hotato-atlas-recheck, daily. Re-checks the evidence behind every entry (store only).
  audit    hotato-atlas-audit, weekly. The adversarial audit over what is published (store only).
  cli      one-off owner commands against the cloud store (withdraw, merge, dispute, ...):
           `gcloud run jobs execute hotato-atlas-audit --args=cli,withdraw,<id>,--reason,<why>`.
           The next hourly run publishes the result.

Only `run` publishes, and it holds the writer lock (atlas_state.Lock) from the store read to the
confirmed deploy. Every mode that writes the store holds that lock, uploads only over the
generation it read, and passes the same shrink guard first, so two runs can never both write it
and an older render can never be deployed over a newer one (the publish manifest is written only
over the generation this run read, and records the store generation it shows).

The collector (the private hotato-atlas package) is used through its CLI and modules. Gemini on
Vertex AI is swapped in as its classifier and as its proposer and reviewer: two separate engine
instances with different names, and the store refuses a review by the proposer's own name.
"""
import datetime as dt
import gc
import hashlib
import json
import os
import random
import shutil
import signal
import sys
import tempfile
import time

from common import (HEARTBEAT_PREFIX, alert, debit, dry_run, env_float, heartbeat, main_guard, now,
                    read_secret, redact)
import atlas_collector as collector
import atlas_guard as guard
import atlas_site as site
import atlas_state as state
import insights
import runwatch
import vertex_models as models

RESOLVED = {"model": None}  # set by prepare() from gates/policy.json models.atlas
USAGE = {"calls": 0, "in": 0, "out": 0, "retries": 0}
JOBS = {"run": "atlas", "recheck": "atlas-recheck", "audit": "atlas-audit", "cli": "atlas-cli"}
MANIFEST_KEY = "atlas/published/manifest.json"
SKIPPED_UNCHANGED = "skipped: unchanged"  # render == the last verified deploy but for its data timestamp
STATUS_KEY = "atlas/status.json"
NEWEST_KEY = "atlas/newest.json"  # read by freshness.py
RETRYABLE = {408, 429, 500, 502, 503, 504}
# Each job's Cloud Run task timeout (infra/main.tf). The job stops itself before it: recheck stops
# fetching at the soft deadline and saves what it checked; at the hard deadline the watchdog logs
# the stage it was stuck in, releases the writer lock and exits non-zero.
TASK_TIMEOUT_S = {"run": 5400, "recheck": 5400, "audit": 3600, "cli": 5400}
SAVE_RESERVE_S = 1200  # soft deadline = timeout - this: the shrink-guard render and the save
HARD_MARGIN_S = 300    # hard deadline = timeout - this


def cfg(name, default):
    return os.environ.get(name, default)


def site_url():
    return cfg("ATLAS_SITE_URL", "https://hotato.dev").rstrip("/")


def _sha(b):
    return hashlib.sha256(b).hexdigest() if b else ""


# ---- Gemini as the collector's engine ------------------------------------------------

class GeminiEngine:
    """Implements atlas.distill.Engine: name + available() + run(prompt, context) -> raw text.
    Transient Vertex errors are retried with jittered backoff; anything else, or the run's
    spend cap, raises the collector's EngineUnavailable so the pass stops cleanly."""
    name = "gemini-vertex"

    def __init__(self, client=None, model=None, attempts=5, sleep=time.sleep):
        self.model = model or RESOLVED["model"] or cfg("ATLAS_GEMINI_MODEL", "gemini-2.5-flash")
        self._client, self.attempts, self.sleep = client, attempts, sleep

    def available(self):
        return True

    def _c(self):
        if self._client is None:
            from google import genai  # google-genai, Vertex mode (ADC of the job's service account)
            # a bounded wait per call: a request that never answers is a timeout (retried above)
            timeout_ms = int(env_float("ATLAS_GEMINI_TIMEOUT_S", 180) * 1000)
            self._client = genai.Client(vertexai=True, project=os.environ["GCP_PROJECT"],
                                        location=models.vertex_region(),
                                        http_options={"timeout": timeout_ms})
        return self._client

    def _config(self):
        conf = {"response_mime_type": "application/json", "temperature": 0}
        budget = cfg("ATLAS_THINKING_BUDGET", "0")
        if "flash" in self.model and budget != "":
            conf["thinking_config"] = {"thinking_budget": int(budget)}
        return conf

    def run(self, prompt, context):
        if over_run_cap():
            raise engine_unavailable()("this run reached ATLAS_RUN_MAX_USD")
        resp = None
        for i in range(self.attempts):
            try:
                resp = self._c().models.generate_content(model=self.model, contents=prompt,
                                                         config=self._config())
                break
            except Exception as exc:  # noqa: BLE001 - classify, then retry or stop
                code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
                transient = code in RETRYABLE or isinstance(exc, (TimeoutError, ConnectionError))
                if not transient or i == self.attempts - 1:
                    raise engine_unavailable()(
                        f"gemini call failed: {type(exc).__name__} {code or ''}".strip()) from exc
                USAGE["retries"] += 1
                self.sleep(min(60, 2 ** (i + 1)) + random.random())
        meta = getattr(resp, "usage_metadata", None)
        USAGE["calls"] += 1
        USAGE["in"] += int(getattr(meta, "prompt_token_count", 0) or 0)
        USAGE["out"] += int(getattr(meta, "candidates_token_count", 0) or 0) \
            + int(getattr(meta, "thoughts_token_count", 0) or 0)
        return resp.text or ""


def engine_unavailable():
    """The collector's EngineUnavailable (a distill pass stops on it and keeps what it has)."""
    try:
        from atlas.distill import EngineUnavailable
        return EngineUnavailable
    except ImportError:  # the collector is not installed (this repository's own test run)
        return RuntimeError


def spent_usd():
    return (USAGE["in"] * env_float("ATLAS_USD_PER_MTOK_IN", 0.30)
            + USAGE["out"] * env_float("ATLAS_USD_PER_MTOK_OUT", 2.50)) / 1e6


def over_run_cap():
    return spent_usd() >= env_float("ATLAS_RUN_MAX_USD", 5.0)


def install_engine(cls=GeminiEngine):
    """The CLI's argparse accepts auto|stub|claude; `claude` is re-pointed at Gemini for the
    classifier, and the proposer/reviewer pair is built from two Gemini instances."""
    from atlas import distill
    distill.ENGINES["claude"] = cls
    try:
        from atlas import proposals
    except ImportError:
        return distill

    def resolve_agents(name="auto"):
        if name == "stub":
            return proposals.StubProposer(), proposals.StubReviewer()
        proposer, reviewer = cls(), cls(model=cfg("ATLAS_REVIEWER_MODEL", "") or None)
        proposer.name, reviewer.name = "gemini-proposer", "gemini-reviewer"
        return proposer, reviewer
    proposals.resolve_agents = resolve_agents
    return distill


def cli(argv):
    from atlas import cli as acli
    return acli.main(list(argv))


def charge(store, rec):
    """Book this run's model spend in the shared ledger (category agents)."""
    usd = round(spent_usd(), 4)
    rec["model_usage"] = dict(USAGE, usd=usd)
    if usd and not debit(store, "agents", usd, env_float("AGENTS_CAP_USD", 0)):
        alert("atlas_spend_cap", "WARNING", f"agents cap reached; ${usd} not booked")


# ---- the store under the writer lock ---------------------------------------------------

class CollectorFailed(RuntimeError):
    """The collector itself exited non-zero: a fault of the version that ran."""
    collector_fault = True


class Workdir:
    def __init__(self):
        self.tmp = tempfile.mkdtemp(prefix="atlas-run-")
        self.db = os.path.join(self.tmp, "atlas.db")
        self.before = os.path.join(self.tmp, "before.db")  # the store as this run read it
        self.cache = cfg("ATLAS_CACHE_DIR", "") or os.path.join(self.tmp, "cache")
        self.health = os.path.join(self.tmp, "health.json")
        self.feed = os.path.join(self.tmp, "feed")

    def base(self, db=None):
        # ATLAS_OFFLINE=1 (dry runs, tests): the collector reads its cache only, fetches nothing.
        offline = ["--offline"] if cfg("ATLAS_OFFLINE", "") == "1" else []
        return offline + ["--db", db or self.db, "--cache", self.cache, "--health", self.health]

    def keep_before(self):
        if os.path.exists(self.db):
            shutil.copyfile(self.db, self.before)


def locked(store, job, wait_s):
    """Take the writer lock, waiting at most wait_s. The lock is also released by the watchdog
    if the job reaches its hard deadline, so a stopped run never leaves it to its TTL."""
    lock = state.Lock(state.Objects(store), job, int(env_float("ATLAS_LOCK_TTL_S", 6000)))
    runwatch.stage("lock", wait_s=int(wait_s))
    held = lock.acquire(wait_s=wait_s, poll_s=30)
    if not held:
        runwatch.on_timeout(lock.release)
    return lock, held


# ---- the job's own time budget ----------------------------------------------------------

def task_timeout_s(mode):
    return env_float("ATLAS_TASK_TIMEOUT_S", TASK_TIMEOUT_S.get(mode, 3600))


def soft_deadline_s(mode):
    return env_float("ATLAS_SOFT_DEADLINE_S", task_timeout_s(mode) - SAVE_RESERVE_S)


def hard_deadline_s(mode):
    return env_float("ATLAS_HARD_DEADLINE_S", task_timeout_s(mode) - HARD_MARGIN_S)


class BudgetSpent(BaseException):
    """Raised from inside the collector's per-report loop when the recheck's time is up. A
    BaseException, so the loop's own `except Exception` (one bad report must not stop the pass)
    lets it through and the pass stops between two reports."""


class RecheckIncomplete(RuntimeError):
    """The recheck stopped at its time budget. What it checked is saved; the run fails so the
    Cloud Run retry (or the next night) carries on from there."""


def _parse_ts(value):
    try:
        return dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def reusable(fetcher, url, max_age_s, at=None):
    """A cached answer for `url` fetched within max_age_s, else None. Only definitive answers
    (2xx, 404, 410) are reused, never a rate-limit or server error. The check that cites it keeps
    the time of the real fetch (fetched_at), so a reused answer is never presented as newer."""
    if max_age_s <= 0 or getattr(fetcher, "offline", False):
        return None
    path_for, read = getattr(fetcher, "cache_path_for", None), getattr(fetcher, "_read_cache", None)
    if not (path_for and read):
        return None
    try:
        with open(path_for(url), encoding="utf-8") as fh:  # the small envelope first
            env = json.load(fh)
    except (OSError, ValueError):
        return None
    status = env.get("status") or 0
    fetched = _parse_ts(env.get("fetched_at"))
    if not fetched or not (200 <= status < 300 or status in (404, 410)):
        return None
    if fetched.tzinfo is None:
        fetched = fetched.replace(tzinfo=dt.timezone.utc)
    age = ((at or now()) - fetched).total_seconds()
    if not 0 <= age <= max_age_s:
        return None
    try:
        return read(url)
    except Exception:  # noqa: BLE001 - an unreadable cache entry is fetched again
        return None


def budgeted_fetches(budget_s, resume_s, mono=time.monotonic):
    """Wrap the collector's PoliteFetcher.get for one pass: count fetches for the progress
    line, reuse an answer fetched within resume_s (so a retry resumes instead of starting
    over), and raise BudgetSpent once budget_s has passed. -> a function that restores it."""
    try:
        from atlas import http as H
    except ImportError:  # no collector installed (this repository's own tests)
        return lambda: None
    orig = H.PoliteFetcher.get
    stop_at = mono() + budget_s

    def get(self, url, *args, **kwargs):
        if mono() >= stop_at:
            raise BudgetSpent(f"time budget of {int(budget_s)}s spent")
        hit = reusable(self, url, resume_s)
        if hit is not None:
            runwatch.count("reused")
            return hit
        runwatch.count("fetched")
        return orig(self, url, *args, **kwargs)
    H.PoliteFetcher.get = get

    def restore():
        H.PoliteFetcher.get = orig
    return restore


def run_collector(w, rec, argv, budget_s=None):
    """One collector command. With budget_s (recheck), the pass stops between two reports
    when the time is up. -> (exit code, stopped early)."""
    runwatch.stage(argv[0], budget_s=None if budget_s is None else int(budget_s))
    if budget_s is None:
        return cli(w.base() + list(argv)), False
    restore = budgeted_fetches(budget_s, env_float("ATLAS_RECHECK_RESUME_S", 20 * 3600))
    try:
        return cli(w.base() + list(argv)), False
    except BudgetSpent as exc:
        rec["stopped"] = str(exc)
        return 0, True
    finally:
        restore()
        gc.collect()  # finalize the collector's abandoned sqlite connection before the file is read
        rec["fetches"] = {"fetched": runwatch.counter("fetched"), "reused": runwatch.counter("reused")}
        runwatch.say("collector done", stopped=bool(rec.get("stopped")))


def prepare(store, rec, job, models_needed=True, candidate=False, github=False):
    rec["collector"] = collector.select(store, job, allow_candidate=candidate)
    if models_needed:
        RESOLVED["model"] = rec["model"] = models.resolve("atlas")
    install_engine()
    if github and not os.environ.get("GITHUB_TOKEN"):
        tok = read_secret("github-bot-token")  # raises GitHub's rate limit for evidence checks
        if tok:
            os.environ["GITHUB_TOKEN"] = tok


def distill_on_budget(w, rec, budget_s, chunk):
    """Classify pending reports in chunks until the queue is empty, the time budget is spent,
    the run spend cap is reached, or the engine stops answering."""
    from atlas import distill as D, store as S
    conn = S.connect(w.db)
    engine = D.resolve_engine("claude")
    start, done, rounds, errors = time.monotonic(), 0, 0, []
    try:
        while time.monotonic() - start < budget_s and not over_run_cap():
            res = D.run_distill(conn, engine, limit=chunk,
                                now=now().replace(microsecond=0).isoformat().replace("+00:00", "Z"))
            rounds += 1
            done += res.classified + res.unclassified
            errors += list(res.errors)[:3]
            if res.considered < chunk or (res.errors and not res.classified):
                break
    finally:
        conn.close()
    rec["distill"] = {"rounds": rounds, "processed": done, "seconds": int(time.monotonic() - start),
                      "errors": [redact(e)[:200] for e in errors[:5]]}
    return done


# ---- the shrink guard, before any store is saved ---------------------------------------

def render_feed(w, db=None, out=None):
    """The feed alone (no site needed): what the shrink check compares, before the store is saved."""
    return cli(w.base(db) + ["publish", "--out", out or w.feed, "--no-pages"])


def baseline_for(store, w):
    """What the new store is compared with -> (manifest or None, source).
    Our last deploy, else the feed the live site serves, else the store as this run read it
    (rendered here). None only when there is no earlier store at all (an owner-allowed empty
    start); every other gap is a refusal, never a skipped check."""
    base = guard.baseline(store.get_json(MANIFEST_KEY), site.fetch_url(f"{site_url()}/atlas/feed.json"))
    if base:
        return base, base.get("source", "published")
    if not os.path.exists(w.before):
        return None, "empty start"
    tmp = os.path.join(w.tmp, "before-copy.db")
    shutil.copyfile(w.before, tmp)  # the collector may migrate the file it reads
    out = os.path.join(w.tmp, "feed-before")
    if render_feed(w, db=tmp, out=out):
        return None, "unavailable"
    prev = guard.manifest(out)
    if not prev.get("feed_ok"):
        return None, "unavailable"
    return dict(prev, source="previous store"), "previous store"


def guard_store(store, rec, w, job):
    """Render the feed of the new store and compare it with the baseline. -> (refusal outcome
    or None, allow_shrink flag consumed)."""
    rc = render_feed(w)
    rec.setdefault("stages", {})["feed"] = rc
    if rc:
        raise CollectorFailed(f"atlas publish --no-pages exited {rc}")
    new = guard.manifest(w.feed)
    base, source = baseline_for(store, w)
    rec["baseline"] = source
    if base is None and source != "empty start":
        alert("atlas_guard_no_baseline", "ERROR",
              "nothing to compare the new store with (no published manifest, the live feed did not "
              "answer, and the previous store did not render); the store is kept as it was", job)
        set_status(store, publish="refused", refused=["no baseline for the shrink check"])
        return "refused", False
    allow = state.flag(store, "allow-shrink")
    ok, kind, why = guard.check(new, base, allow_shrink=allow)
    if not ok and kind == guard.SHRINK:
        key = state.quarantine(store, w.db, "; ".join(why[:3]))
        rec["guard"] = {"kind": kind, "problems": why[:10], "quarantined": key, "baseline": source}
        alert("atlas_guard_shrink", "ERROR",
              f"the new store would drop published records; kept the old one, quarantined {key}: "
              f"{'; '.join(why[:3])}. Deliberate? set atlas/flags/allow-shrink", job)
        set_status(store, publish="refused", refused=why[:5])
        return "shrink refused", allow
    # The flag is consumed only by a save that needed it: a run that would have passed anyway
    # (a recheck, an unchanged hourly run) leaves it for the shrink it was set for (4 Dec 2026).
    used = allow and not guard.check(new, base, allow_shrink=False)[0]
    return None, used


# ---- publishing ----------------------------------------------------------------------

def site_tree(rec, w):
    """Check out the live site release. -> (dir, live) or (None, reason)."""
    repo = cfg("ATLAS_SITE_REPO", "")
    if not repo:
        return None, "no site repository configured (atlas_site_repo)"
    token = read_secret(site.CF_TOKEN_SECRET)
    if not token:
        return None, "no cloudflare-pages-token"
    try:
        acct = site.account_id(token)
        live = site.live_source(token, acct, cfg("ATLAS_PAGES_PROJECT", "hotato-site"))
        gh, kind = site.repo_token(repo)
        rec["site_credential"] = kind
        tree = site.checkout(repo, live["commit"], os.path.join(w.tmp, "site"), gh)
    except site.RepoAccessError as exc:
        alert("atlas_repo_access", "ERROR", f"pages not published: {exc}", rec.get("job_name"))
        return None, str(exc)
    except site.SiteError as exc:
        return None, str(exc)
    bad = site.live_mismatches(tree, site_url(), site.fetch_url)
    if bad:
        return None, f"live site does not match commit {live['commit'][:12]}: " + "; ".join(bad)
    live.update(account=acct, token=token)
    return tree, live


def render_pages(w, tree):
    """The pages, into the site checkout, with that checkout's own chrome."""
    return cli(w.base() + ["publish", "--out", w.feed, "--site-repo", tree,
                           "--pages", os.path.join(tree, "atlas"), "--shell-from-site"])


def preflight(pages, tree):
    from atlas import deploy as DEP
    return DEP.preflight(pages, tree).get("problems", [])


def confirm_live(url, want_sha, attempts=10, sleep=time.sleep):
    got = None
    for i in range(attempts):
        got = _sha(site.fetch_url(url))
        if got == want_sha:
            return True, got
        if i < attempts - 1:
            sleep(30)
    return False, got


def set_status(store, **kw):
    store.update_json(STATUS_KEY, lambda d: dict(d, **kw, updated=now().isoformat()), {})


def read_manifest(store):
    raw, gen = state.Objects(store).read(MANIFEST_KEY)
    return (json.loads(raw) if raw else None), gen


def write_manifest(store, doc, gen):
    return state.Objects(store).write(MANIFEST_KEY, json.dumps(doc, indent=2, sort_keys=True).encode(), gen)


def held_back(store, job, why):
    """A deploy this run must not make, because something newer or different now owns the
    site. Not a fault of the render: the next run starts over."""
    alert("atlas_publish_superseded", "WARNING", f"not deployed: {why}", job)
    set_status(store, publish="superseded", superseded=why[:300])
    return "superseded"


def publish(store, rec, w, tree, live, job, sleep=time.sleep, db_gen=0, lock=None):
    """Structure guard, then deploy. The store is already saved and the writer lock is held
    (run() holds it from the store read to here), so no other run deploys in between. -> outcome."""
    pages = os.path.join(tree, "atlas")
    new = guard.manifest(pages)
    old, mgen = read_manifest(store)
    live_feed = site.fetch_url(f"{site_url()}/atlas/feed.json")
    ok, kind, why = guard.check(new, guard.baseline(old, live_feed),
                                preflight_problems=preflight(pages, tree),
                                css_problems=guard.stylesheet_problems(pages, tree),
                                allow_shrink=True)  # shrink was decided before the store was saved
    try:
        outside = site.changes_outside_atlas(tree, live["commit"])
    except site.SiteError as exc:
        outside = [f"git cannot list the changes: {exc}"]
    if outside:
        ok, kind = False, guard.STRUCTURE
        why = [f"the render changed files outside atlas/: {', '.join(outside[:5])}"] + list(why)
    if not ok:
        rec["guard"] = {"kind": kind, "problems": why[:10]}
        alert("atlas_guard_structure", "ERROR", f"publish refused: {'; '.join(why[:5])}", job)
        set_status(store, publish="refused", refused=why[:5])
        return "refused"
    if old and int(old.get("db_generation") or 0) > int(db_gen or 0):
        return held_back(store, job, f"a newer store (generation {old['db_generation']}) is already "
                                     f"published; this run rendered generation {db_gen}")
    go, reason = guard.needs_deploy(new, old, _sha(live_feed), at=now(),
                                    force_h=env_float("ATLAS_FORCE_PUBLISH_H", guard.FORCE_PUBLISH_H))
    rec["deploy_reason"] = reason
    if not go:
        # The live site serves this render, or one that differs only in its data timestamp (the
        # last deploy is under ATLAS_FORCE_PUBLISH_H old). Either way the published pages are
        # current: the publish heartbeat (read by require_recent_publish) is refreshed, so a quiet
        # day never reads as a dead job, and the forced daily deploy keeps the dates true.
        heartbeat(store, "atlas-publish", "ok", rec.get("mode"))
        if reason == guard.UNCHANGED:
            set_status(store, publish="unchanged", live_commit=live["commit"], checked_as_of=new["as_of"],
                       last_deploy=old.get("deployed", ""))
            return SKIPPED_UNCHANGED
        set_status(store, publish="current", live_commit=live["commit"], as_of=new["as_of"])
        return "current"
    if dry_run():
        rec["would_deploy"] = {"commit": live["commit"], "entries": len(new["entries"])}
        set_status(store, publish="shadow", live_commit=live["commit"])
        return "shadow"
    project = cfg("ATLAS_PAGES_PROJECT", "hotato-site")
    # Last checks, right before the deploy: the same site release is still live, nobody
    # published since this run read the manifest, and this run still holds the writer lock.
    try:
        now_live = site.live_source(live["token"], live["account"], project)
    except site.SiteError as exc:
        return held_back(store, job, f"the live deployment cannot be re-read: {exc}")
    if not site.same_deployment(live, now_live):
        return held_back(store, job, f"the live site changed since the checkout "
                                     f"({live['commit'][:12]} -> {now_live.get('commit', '')[:12]})")
    if state.Objects(store).generation(MANIFEST_KEY) != mgen:
        return held_back(store, job, "another run published while this one rendered")
    if lock is not None and not lock.still_held():
        return held_back(store, job, "this run no longer holds the writer lock")
    msg = f"atlas data as of {new['as_of'] or 'unknown'} on site {live['commit'][:12]}"
    try:  # only feeds IndexNow's changed-URL list: nothing here may touch the deploy
        old_sitemap = site.fetch_url(f"{site_url()}/atlas/sitemap.xml")
    except Exception:
        old_sitemap = None
    try:
        res = site.deploy(tree, token=live["token"], account=live["account"], project=project,
                          branch=live["production_branch"], commit=live["commit"], message=msg,
                          wrangler=cfg("ATLAS_WRANGLER", "wrangler"), sleep=sleep)
    except site.SiteError as exc:
        alert("atlas_publish_failed", "ERROR", str(exc), job)
        set_status(store, publish="failed", error=redact(exc)[:300])
        return "failed"
    landed, _ = confirm_live(f"{site_url()}/atlas/feed.json", new["feed_sha256"], sleep=sleep)
    try:
        write_manifest(store, dict(new, deployed=now().isoformat(), live_commit=live["commit"],
                                   deployment=res.get("url", ""), verified=landed, db_generation=db_gen),
                       mgen)
    except state.Conflict:
        alert("atlas_publish_superseded", "ERROR",
              "deployed, but another run wrote the publish manifest meanwhile; the next run re-checks", job)
        return "superseded"
    if not landed:
        alert("atlas_live_mismatch", "ERROR",
              "deployed, but the live feed is not this render after 5 minutes; the next run retries", job)
        set_status(store, publish="unverified", live_commit=live["commit"])
        return "unverified"
    store.put_json(NEWEST_KEY, {"ts": new["as_of"] or now().isoformat(), "deployed": now().isoformat()})
    rec["indexnow"] = indexnow(pages, old_sitemap, job)
    heartbeat(store, "atlas-publish", "ok", rec.get("mode"))
    set_status(store, publish="deployed", live_commit=live["commit"], as_of=new["as_of"],
               entries=len(new["entries"]), last_deploy=now().isoformat())
    return "deployed"


def indexnow(pages, old_sitemap, job, submit=None):
    """After a confirmed deploy, tell IndexNow which Atlas URLs changed. Never raises and never
    changes the deploy outcome: a failure is an alert. -> a short record for the run log."""
    try:
        key = site.indexnow_key()
        if not site.indexnow_enabled(key):
            return "off"
        with open(os.path.join(pages, "sitemap.xml"), "rb") as fh:
            new_xml = fh.read()
        urls = site.changed_urls(old_sitemap, new_xml, index_url=f"{site_url()}/atlas/",
                                 feed_url=f"{site_url()}/atlas/feed.json")
        res = (submit or site.indexnow_submit)(urls, key, site_url())
        return f"submitted {res['submitted']}"
    except Exception as exc:  # alert only, whatever went wrong
        alert("atlas_indexnow_failed", "WARNING", f"IndexNow submission failed: {exc}", job)
        return "failed"


# ---- modes ---------------------------------------------------------------------------

def run(store, rec, job="atlas"):
    """The hourly run. The writer lock is held from before the store is read until the deploy
    is confirmed, so two runs never interleave a store save and a deploy."""
    rec["job_name"] = job
    lock, held = locked(store, job, wait_s=int(env_float("ATLAS_LOCK_WAIT_S", 120)))
    if held:
        if held.get("holder") in STORE_ONLY_HOLDERS:
            return republish(store, rec, job, held)
        rec["skipped"] = f"store busy: {held.get('holder')} since {held.get('acquired')}"
        return rec["skipped"]
    try:
        runwatch.stage("prepare")
        prepare(store, rec, job, candidate=True, github=True)
        w = Workdir()
        runwatch.stage("fetch store")
        gen = state.fetch_db(store, w.db, job)
        w.keep_before()
        runwatch.stage("collect")
        rec["stages"] = {"collect": cli(w.base() + ["collect", "--limit", cfg("ATLAS_COLLECT_LIMIT", "25")])}
        runwatch.stage("distill")
        distill_on_budget(w, rec, env_float("ATLAS_DISTILL_BUDGET_S", 2400),
                          int(env_float("ATLAS_DISTILL_CHUNK", 40)))
        rec["stages"]["coverage"] = cli(w.base() + ["coverage"])
        if not over_run_cap():
            runwatch.stage("propose and review")
            limit = cfg("ATLAS_IMPROVE_LIMIT", "40")
            rec["stages"]["propose"] = cli(w.base() + ["propose", "--agents", "claude", "--limit", limit])
            rec["stages"]["review"] = cli(w.base() + ["review", "--agents", "claude", "--limit", limit])
            cli(w.base() + ["coverage"])
        runwatch.stage("guard")
        refused, allow = guard_store(store, rec, w, job)
        if refused:
            return refused
        runwatch.stage("save")
        try:
            gen = state.save_db(store, w.db, gen)
        except state.Conflict:
            alert("atlas_db_conflict", "ERROR", "atlas.db changed under this run; its changes are dropped", job)
            return "conflict"
        if allow:
            state.clear_flag(store, "allow-shrink")
        state.snapshot_daily(store, w.db)
        set_status(store, last_run=now().isoformat(), collector=rec["collector"]["version"])
        return render_and_publish(store, rec, w, job, gen, lock)
    finally:
        lock.release()
        runwatch.forget(lock.release)
        charge(store, rec)


def render_and_publish(store, rec, w, job, gen, lock):
    """The saved store `gen` (in w.db) -> pages in a checkout of the live site release -> deploy."""
    runwatch.stage("site checkout")
    tree, live = site_tree(rec, w)
    if not tree:
        rec["site"] = live
        alert("atlas_site_unavailable", "WARNING", f"pages not published: {live}", job)
        return "store only"
    runwatch.stage("pages")
    stages = rec.setdefault("stages", {})
    stages["pages"] = render_pages(w, tree)
    if stages["pages"]:
        # A site release the generator cannot dress (donor page, stylesheet): the store is fine.
        alert("atlas_guard_structure", "ERROR",
              f"pages not rendered into site {live['commit'][:12]} (atlas publish exited "
              f"{stages['pages']}; see the run log)", job)
        set_status(store, publish="refused", refused=["render into the live site release failed"])
        return "refused"
    try:  # stored notes ride along on every render; a notes fault never blocks the Atlas publish
        rec["notes"] = insights.overlay(store, tree)
    except Exception as e:
        rec["notes"] = f"skipped: {type(e).__name__}"
        alert("insights_overlay_failed", "WARNING", f"notes not rendered: {type(e).__name__}: {e}"[:300], job)
    runwatch.stage("publish")
    rec["publish"] = publish(store, rec, w, tree, live, job, db_gen=gen, lock=lock)
    return rec["publish"]


# Jobs that hold the writer lock but never deploy. While one of them holds it (the nightly recheck
# runs for hours), the hourly run still republishes the last saved store.
STORE_ONLY_HOLDERS = {"atlas-recheck", "atlas-audit", "atlas-cli"}


def republish(store, rec, job, held):
    """The store is busy with a job that only writes the store (recheck, audit, an owner command).
    No collect and no save: the last saved store is rendered into the live site release and deployed
    when the live pages are not it, so a site release that shipped the pages committed in the site
    repository is replaced within the hour even during the nightly recheck (until 3 Dec 2026 every
    hourly run in that window skipped, for up to four hours, and exited 0).

    The writer lock is not taken: the holder never deploys, the store is only read (a damaged
    store is reported, never restored from here), and publish() still refuses an older store than
    the one published, a manifest written meanwhile and a live release that moved."""
    rec["busy"] = f"{held.get('holder')} since {held.get('acquired')}"
    runwatch.say("store busy, republishing the saved store", holder=held.get("holder"))
    try:
        runwatch.stage("prepare")
        prepare(store, rec, job, models_needed=False, candidate=False)
        w = Workdir()
        runwatch.stage("fetch store")
        raw, gen = state.Objects(store).read(state.DB_KEY)
        with open(w.db, "wb") as fh:
            fh.write(raw or b"")
        problem = state.db_problem(w.db)
        if problem:
            rec["skipped"] = f"store busy ({rec['busy']}) and the saved store is {problem}"
            return rec["skipped"]
        out = render_and_publish(store, rec, w, job, gen, None)
    finally:
        charge(store, rec)
    return f"busy: {out}"


def db_only(store, rec, job, argv, wait_s, models_needed=False, github=False, deadline_s=None):
    """recheck, audit and owner commands: the store only, under the same lock and the same
    shrink guard as the hourly run (a deliberate shrink needs atlas/flags/allow-shrink).

    deadline_s (recheck): seconds since the job started by which the collector pass must stop.
    The pass stops between two reports, what it checked is guarded and saved like a full pass,
    and the run then fails with the reason (RecheckIncomplete), so it never runs into the Cloud
    Run timeout with nothing saved and nothing said."""
    if deadline_s is not None:
        wait_s = max(0, min(wait_s, deadline_s - runwatch.elapsed() - 600))
    lock, held = locked(store, job, wait_s=wait_s)
    if held:
        rec["skipped"] = f"store busy: {held.get('holder')} since {held.get('acquired')}"
        return rec["skipped"]
    stopped = False
    try:
        runwatch.stage("prepare")
        prepare(store, rec, job, models_needed=models_needed, github=github)
        w = Workdir()
        runwatch.stage("fetch store")
        gen = state.fetch_db(store, w.db, job)
        w.keep_before()
        budget = None if deadline_s is None else deadline_s - runwatch.elapsed()
        if budget is not None and budget < 60:
            raise RecheckIncomplete(f"no time left for atlas {argv[0]} after {int(runwatch.elapsed())}s "
                                    f"(waiting for the writer lock); nothing was changed")
        rc, stopped = run_collector(w, rec, argv, budget)
        rec["exit"] = rc
        if rc:
            raise CollectorFailed(f"atlas {argv[0]} exited {rc}")
        runwatch.stage("guard")
        refused, allow = guard_store(store, rec, w, job)
        if refused:
            return refused
        runwatch.stage("save")
        state.save_db(store, w.db, gen)
        if allow:
            state.clear_flag(store, "allow-shrink")
    finally:
        lock.release()
        runwatch.forget(lock.release)
        charge(store, rec)
    if stopped:
        raise RecheckIncomplete(
            f"atlas {argv[0]} stopped at its time budget ({rec['stopped']}) after "
            f"{rec['fetches']['fetched']} fetches and {rec['fetches']['reused']} reused answers; what it "
            f"checked is saved, and the retry or the next run reuses today's answers and carries on")
    runwatch.stage("done")
    return "ok"


CLEAN = {"deployed", "current", SKIPPED_UNCHANGED, "shadow"}  # published, already live, or would publish
FAULTS = {"shrink refused", "refused"}       # the render itself was refused


def verdict(outcome):
    """A run outcome -> clean / fault / inconclusive, for settling a candidate collector."""
    if outcome in CLEAN:
        return "clean"
    if outcome in FAULTS:
        return "fault"
    return "inconclusive"


def settle_after(store, rec, fn):
    """Promote, roll back or keep trying a candidate collector on the run's outcome."""
    try:
        out = fn(store, rec)
    except Exception as exc:
        if rec.get("collector"):
            v = collector.verdict_for_exception(exc)
            rec["collector_settled"] = collector.settle(
                store, rec["collector"], v, job="atlas", why=f"the run raised {type(exc).__name__}: {exc}"[:300])
        raise
    if rec.get("collector"):
        rec["collector_settled"] = collector.settle(store, rec["collector"], verdict(out), job="atlas",
                                                    why=f"run outcome: {out}")
    return out


class NotPublished(RuntimeError):
    """hotato.dev/atlas has not been published for longer than ATLAS_PUBLISH_MAX_AGE_H. The run
    fails (Cloud Run marks the execution failed, the job failure alert fires) whatever it did."""


def last_publish(store):
    """The latest confirmed publish -> aware datetime, or None when nothing was ever published.
    The atlas-publish heartbeat's last_ok (a deploy that landed, or a run that found the live site
    already serving its render), else a verified deploy in the publish manifest."""
    times = []
    hb = store.get_json(f"{HEARTBEAT_PREFIX}atlas-publish.json") or {}
    times.append(_parse_ts(hb.get("last_ok") or "") if isinstance(hb, dict) else None)
    m = store.get_json(MANIFEST_KEY) or {}
    if isinstance(m, dict) and m.get("verified"):
        times.append(_parse_ts(m.get("deployed") or ""))
    times = [t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc) for t in times if t]
    return max(times) if times else None


def require_recent_publish(store, rec, outcome, at=None):
    """Every hourly run, whatever its outcome (a skip included): fail loudly once nothing has been
    published for ATLAS_PUBLISH_MAX_AGE_H (26 h), so runs that exit 0 without publishing can never
    go on unseen. Shadow runs deploy nothing by design and are not held to it."""
    if dry_run():
        return
    limit_h = env_float("ATLAS_PUBLISH_MAX_AGE_H", 26)
    last = last_publish(store)
    if last is None:
        if store.get_json(MANIFEST_KEY) is None:
            rec["last_publish"] = "never (bring-up: nothing was ever published)"
            return
        age_h = None
    else:
        age_h = ((at or now()) - last).total_seconds() / 3600
        rec["last_publish"] = last.isoformat()
    if age_h is None or age_h > limit_h:
        since = "with no confirmed publish on record" if age_h is None else \
            f"for {age_h:.1f} h (last confirmed publish {last.isoformat()})"
        raise NotPublished(f"hotato.dev/atlas has not been published {since}; the limit is "
                           f"{limit_h:g} h. This run's outcome: {outcome}")


def hourly(store, rec):
    out = settle_after(store, rec, run)
    require_recent_publish(store, rec, out)
    return out


def work_for(mode, extra=()):
    if mode == "run":
        return hourly
    if mode in ("recheck", "audit"):
        # recheck makes one GitHub API call per stored issue (~2,700): without the token GitHub allows
        # 60 an hour, so the nightly pass hit its timeout every night and saved nothing (29 Nov 2026)
        return lambda store, rec: db_only(store, rec, JOBS[mode], [mode], wait_s=2700,
                                          github=(mode == "recheck"),
                                          deadline_s=soft_deadline_s(mode) if mode == "recheck" else None)
    if mode == "cli":
        if not extra:
            raise SystemExit("usage: atlas_job.py cli <atlas subcommand> [args]")
        return lambda store, rec: db_only(store, rec, JOBS[mode], extra, wait_s=600, models_needed=True)
    raise SystemExit(f"unknown mode {mode!r}; choose from {sorted(JOBS)}")


def _terminated(signum, frame):
    """SIGTERM (Cloud Run stopping the task): unwind, so `finally` releases the writer lock."""
    raise SystemExit(f"atlas job: stopped by signal {signum} in stage '{runwatch.STATE['stage']}'")


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    mode = argv[0] if argv else cfg("ATLAS_MODE", "run")
    name = JOBS.get(mode, "atlas")
    halt = runwatch.start(name, hard_deadline_s(mode),
                          every_s=env_float("ATLAS_PROGRESS_EVERY_S", 60))
    signal.signal(signal.SIGTERM, _terminated)
    runwatch.say("start", mode=mode, soft_deadline_s=int(soft_deadline_s(mode)),
                 hard_deadline_s=int(hard_deadline_s(mode)))
    try:
        main_guard(name, work_for(mode, argv[1:]))
    finally:
        halt()


if __name__ == "__main__":
    main()
