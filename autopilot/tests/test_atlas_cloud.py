"""The Atlas pipeline in the cloud: state that survives corruption and races, a publish guard
that never ships a quietly smaller Atlas, deploys that follow the live site release, collector
versions that ship and roll back on their own, and the outside watch.

Every test runs offline: the state bucket is a local directory, the site is a temp git repo, and
wrangler, Cloudflare and Gemini are fakes."""
import datetime as dt
import hashlib
import importlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import textwrap

import pytest

import common
import atlas_collector as collector
import atlas_guard as guard
import atlas_site as site
import atlas_state as state
import atlas_watch as watch
import atlas_wheel as wheel

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
INFRA = os.path.join(ROOT, "infra")


def read(*p):
    return open(os.path.join(ROOT, *p)).read()


@pytest.fixture
def store(tmp_path):
    return common.Store(local_dir=str(tmp_path / "bucket"))


def make_db(path, entries=3):
    conn = sqlite3.connect(path)
    conn.executescript("CREATE TABLE reports(id TEXT); CREATE TABLE patterns(id TEXT);"
                       "CREATE TABLE mentions(id TEXT); CREATE TABLE checks(id TEXT);")
    conn.executemany("INSERT INTO patterns VALUES (?)", [(f"p{i}",) for i in range(entries)])
    conn.commit()
    conn.close()
    return path


# ---- state -------------------------------------------------------------------------

def test_writes_are_generation_checked(store):
    o = state.Objects(store)
    g1 = o.write("atlas/x", b"1", 0)
    with pytest.raises(state.Conflict):
        o.write("atlas/x", b"2", 0)  # "only if absent" on an existing object
    g2 = o.write("atlas/x", b"2", g1)
    with pytest.raises(state.Conflict):
        o.write("atlas/x", b"3", g1)  # someone else wrote since g1
    assert o.read("atlas/x") == (b"2", g2) and o.generations("atlas/x") == [g2, g1]


def test_lock_is_exclusive_expires_and_releases(store, monkeypatch):
    t = [dt.datetime(2026, 11, 27, 12, tzinfo=dt.timezone.utc)]
    monkeypatch.setenv("CLOUD_RUN_EXECUTION", "exec-a")
    a = state.Lock(state.Objects(store), "atlas", 600, at=lambda: t[0])
    assert a.try_acquire() is None
    monkeypatch.setenv("CLOUD_RUN_EXECUTION", "exec-b")
    b = state.Lock(state.Objects(store), "atlas-recheck", 600, at=lambda: t[0])
    assert b.try_acquire()["holder"] == "atlas"  # held
    t[0] += dt.timedelta(seconds=601)
    assert b.try_acquire() is None  # expired: taken over, with an alert
    monkeypatch.setenv("CLOUD_RUN_EXECUTION", "exec-a")
    a.release()  # a's generation is gone: it must not delete b's lock
    assert json.loads(state.Objects(store).read(state.LOCK_KEY)[0])["holder"] == "atlas-recheck"
    b.release()
    assert state.Objects(store).read(state.LOCK_KEY) == (None, 0)


def test_corrupt_store_is_restored_from_an_earlier_generation(store, tmp_path, capsys):
    o = state.Objects(store)
    good = make_db(str(tmp_path / "good.db"))
    g1 = o.write_file(state.DB_KEY, good, 0)
    o.write(state.DB_KEY, b"garbage, not sqlite", g1)
    path = str(tmp_path / "run.db")
    gen = state.fetch_db(store, path, "atlas")
    assert state.db_problem(path) is None and gen == o.generation(state.DB_KEY)
    assert "atlas_db_restored" in capsys.readouterr().out


def test_snapshot_is_the_second_line_of_restore(store, tmp_path):
    good = make_db(str(tmp_path / "good.db"))
    assert state.snapshot_daily(store, good)
    assert state.snapshot_daily(store, good) is None  # once per day
    path = str(tmp_path / "run.db")
    assert state.fetch_db(store, path, "atlas") > 0  # no live object at all: the snapshot
    assert state.db_problem(path) is None


def test_nothing_sound_fails_closed_unless_the_owner_allows_an_empty_start(store, tmp_path):
    with pytest.raises(state.StateError):
        state.fetch_db(store, str(tmp_path / "run.db"), "atlas")
    store.put_bytes(state.FLAG_PREFIX + "allow-empty-start", b"")
    assert state.fetch_db(store, str(tmp_path / "run.db"), "atlas") == 0


def test_an_unusable_store_is_never_uploaded(store, tmp_path):
    bad = tmp_path / "bad.db"
    bad.write_bytes(b"nope")
    with pytest.raises(state.StateError):
        state.save_db(store, str(bad), 0)
    empty = make_db(str(tmp_path / "empty.db"), entries=0)
    with pytest.raises(state.StateError, match="no entries"):
        state.save_db(store, empty, 0)


# ---- the publish guard ----------------------------------------------------------------

def feed(ids, reports=100, withdrawn=0, merged=0, as_of="2026-11-27T10:00:00Z"):
    return json.dumps({"data_as_of": as_of, "entries": [{"id": i} for i in ids],
                       "counts": {"reports": reports, "withdrawn": withdrawn, "merged": merged,
                                  "patterns": len(ids)}}).encode()


def pages(tmp_path, ids, name="pages", **kw):
    d = tmp_path / name
    d.mkdir()
    (d / "feed.json").write_bytes(feed(ids, **kw))
    (d / "index.html").write_text("<h1>Atlas</h1>")
    for i in ids:
        (d / i).mkdir()
        (d / i / "index.html").write_text(f"<h1>{i}</h1>")
    return str(d)


IDS = [f"AT-{i:03d}" for i in range(20)]


def test_guard_passes_growth_and_refuses_a_quiet_shrink(tmp_path):
    old = guard.manifest(pages(tmp_path, IDS))
    assert guard.check(guard.manifest(pages(tmp_path, IDS + ["AT-999"], "grew")), old) == (True, None, [])
    ok, kind, why = guard.check(guard.manifest(pages(tmp_path, IDS[:15], "shrunk")), old)
    assert not ok and kind == guard.SHRINK and "5 published entries would disappear" in why[0]


def test_withdrawals_and_merges_explain_removed_entries(tmp_path):
    old = guard.manifest(pages(tmp_path, IDS))
    new = guard.manifest(pages(tmp_path, IDS[:15], "w", withdrawn=3, merged=2))
    assert guard.check(new, old)[0]


def test_a_falling_report_count_is_a_shrink(tmp_path):
    old = guard.manifest(pages(tmp_path, IDS, reports=1000))
    ok, kind, _ = guard.check(guard.manifest(pages(tmp_path, IDS, "r", reports=800)), old)
    assert (ok, kind) == (False, guard.SHRINK)


def test_allow_shrink_lets_one_deliberate_shrink_through(tmp_path):
    old = guard.manifest(pages(tmp_path, IDS))
    assert guard.check(guard.manifest(pages(tmp_path, IDS[:10], "s")), old, allow_shrink=True)[0] is False
    new = guard.manifest(pages(tmp_path, IDS[:19], "t"))
    assert guard.check(new, old, allow_shrink=True)[0]


def test_broken_pages_are_a_structure_refusal(tmp_path):
    old = guard.manifest(pages(tmp_path, IDS))
    d = pages(tmp_path, IDS, "nofeed")
    os.remove(os.path.join(d, "feed.json"))
    ok, kind, why = guard.check(guard.manifest(d), old)
    assert (ok, kind) == (False, guard.STRUCTURE) and "feed.json" in why[0]
    ok, kind, why = guard.check(guard.manifest(pages(tmp_path, IDS, "pf")), old,
                                preflight_problems=["atlas/x/index.html: no <h1>"])
    assert (ok, kind) == (False, guard.STRUCTURE)


def test_first_publish_compares_with_the_live_feed(tmp_path):
    base = guard.baseline(None, feed(IDS))
    assert base["source"] == "live" and base["pages"] == len(IDS) + 2
    assert guard.check(guard.manifest(pages(tmp_path, IDS[:5])), base)[1] == guard.SHRINK
    assert guard.baseline(None, None) is None


def test_stylesheet_missing_from_the_site_is_caught(tmp_path):
    d = tmp_path / "site" / "atlas"
    d.mkdir(parents=True)
    (d / "index.html").write_text('<link rel="stylesheet" href="/assets/hotato.0123456789.css">')
    assert guard.stylesheet_problems(str(d), str(tmp_path / "site"))
    (tmp_path / "site" / "assets").mkdir()
    (tmp_path / "site" / "assets" / "hotato.0123456789.css").write_text("x")
    assert guard.stylesheet_problems(str(d), str(tmp_path / "site")) == []


def test_needs_deploy(tmp_path):
    new = guard.manifest(pages(tmp_path, IDS))
    assert guard.needs_deploy(new, None, "")[0]
    last = dict(new)
    assert guard.needs_deploy(new, last, new["feed_sha256"]) == (False, "live site already serves this render")
    assert guard.needs_deploy(new, last, "other")[0]  # a site deploy replaced our pages: redeploy


# ---- collector versions ------------------------------------------------------------------

def test_choices_prefer_the_candidate_and_skip_bad_versions():
    doc = {"candidate": "0.3.0", "current": "0.2.0", "bad": ["0.3.0"]}
    assert collector.choices(doc, "0.1.0") == [("0.2.0", "current"), ("0.1.0", "baked")]
    assert collector.choices({"candidate": "0.3.0", "current": "0.2.0"}, "0.2.0") == [
        ("0.3.0", "candidate"), ("0.2.0", "current")]
    assert collector.choices({"candidate": "../x"}, None) == []


def test_an_install_failure_gives_its_attempt_back_and_only_a_long_run_of_them_rolls_back(store, monkeypatch, capsys):
    store.put_json(collector.KEY, {"candidate": "9.9.9", "current": None})
    monkeypatch.setattr(collector, "baked", lambda: "0.2.0")
    monkeypatch.setattr(collector, "loaded_version", lambda: "0.2.0")
    monkeypatch.setenv("ATLAS_CANDIDATE_MAX_RUNS", "3")
    monkeypatch.setenv("ATLAS_CANDIDATE_MAX_INSTALL_FAILURES", "5")

    def boom(version, target):
        raise RuntimeError("index unreachable")
    for n in (1, 2, 3, 4):  # more than the run cap: an install failure is not an unsettled run
        assert collector.select(store, "atlas", install=boom) == {"version": "0.2.0", "role": "baked"}
        doc = store.get_json(collector.KEY)
        assert doc["candidate"] == "9.9.9" and doc["candidate_runs"] == 0 and not doc.get("bad")
        assert doc["install_failures"] == n
    assert collector.select(store, "atlas", install=boom)["role"] == "baked"
    doc = store.get_json(collector.KEY)
    assert doc["candidate"] is None and doc["bad"] == ["9.9.9"] and "did not install 5 times" in doc["bad_why"]["9.9.9"]
    assert "atlas_collector_rolled_back" in capsys.readouterr().out


def test_finished_inconclusive_runs_never_roll_a_candidate_back(store, monkeypatch, fake_atlas):
    # A five-hour Cloudflare or GitHub outage: every run finishes, none can publish.
    import atlas_job as job
    store.put_json(collector.KEY, {"candidate": "0.3.0", "current": "0.2.0"})
    monkeypatch.setattr(collector, "baked", lambda: "0.2.0")
    loaded = {"v": None}
    monkeypatch.setattr(collector, "loaded_version", lambda: loaded["v"])
    monkeypatch.setattr(collector, "activate", lambda target: None)
    monkeypatch.setenv("ATLAS_CANDIDATE_MAX_RUNS", "3")

    def install(version, target):
        loaded["v"] = version

    def run(store_, rec):
        rec["collector"] = collector.select(store_, "atlas", install=install)
        return "store only"
    for _ in range(5):
        rec = {}
        assert job.settle_after(store, rec, run) == "store only"
        assert rec["collector"]["role"] == "candidate" and rec["collector_settled"] == "unsettled"
        doc = store.get_json(collector.KEY)
        assert doc["candidate"] == "0.3.0" and doc["candidate_runs"] == 0 and not doc.get("bad")

    def crashes(store_, rec):  # an infrastructure exception also finishes the run: refunded
        rec["collector"] = collector.select(store_, "atlas", install=install)
        raise state.Conflict("lost a race")
    with pytest.raises(state.Conflict):
        job.settle_after(store, {}, crashes)
    assert store.get_json(collector.KEY)["candidate_runs"] == 0


def test_a_run_killed_before_it_settles_is_counted_and_rolled_back(store, monkeypatch):
    # OOM, the Cloud Run timeout or SIGKILL: no settle() ever runs. The attempt was counted
    # before the run started, so the cap still rolls the candidate back.
    store.put_json(collector.KEY, {"candidate": "0.3.0", "current": "0.2.0"})
    monkeypatch.setattr(collector, "baked", lambda: "0.2.0")
    loaded = {"v": None}
    monkeypatch.setattr(collector, "loaded_version", lambda: loaded["v"])

    def install(version, target):
        loaded["v"] = version
    monkeypatch.setattr(collector, "activate", lambda target: None)
    monkeypatch.setenv("ATLAS_CANDIDATE_MAX_RUNS", "2")
    assert collector.select(store, "atlas", install=install)["role"] == "candidate"   # killed
    assert collector.select(store, "atlas", install=install)["role"] == "candidate"   # killed again
    loaded["v"] = "0.2.0"
    assert collector.select(store, "atlas", install=install) == {"version": "0.2.0", "role": "current"}
    assert "0.3.0" in store.get_json(collector.KEY)["bad"]


def test_only_the_hourly_run_tries_the_candidate(store, monkeypatch):
    store.put_json(collector.KEY, {"candidate": "0.3.0", "current": "0.2.0"})
    monkeypatch.setattr(collector, "baked", lambda: "0.2.0")
    monkeypatch.setattr(collector, "loaded_version", lambda: "0.2.0")
    assert collector.select(store, "atlas-recheck", allow_candidate=False)["role"] == "current"
    assert not store.get_json(collector.KEY).get("candidate_runs")


def test_settle_promotes_clean_rejects_faults_and_keeps_inconclusive(store):
    store.put_json(collector.KEY, {"candidate": "0.3.0", "current": "0.2.0", "candidate_runs": 1})
    cand = {"version": "0.3.0", "role": "candidate"}
    assert collector.settle(store, cand, "inconclusive") == "unsettled"
    assert store.get_json(collector.KEY)["candidate"] == "0.3.0"
    assert collector.settle(store, cand, "clean") == "promoted"
    doc = store.get_json(collector.KEY)
    assert doc["current"] == "0.3.0" and doc["candidate"] is None and doc["candidate_runs"] == 0
    collector.offer(store, "0.4.0", "c" * 40)
    assert collector.settle(store, {"version": "0.4.0", "role": "candidate"}, "fault", why="x") == "rejected"
    doc = store.get_json(collector.KEY)
    assert doc["current"] == "0.3.0" and "0.4.0" in doc["bad"]
    collector.offer(store, "0.4.0")  # offer() never brings a rejected version back
    assert store.get_json(collector.KEY)["candidate"] is None
    assert collector.settle(store, {"version": "0.3.0", "role": "current"}, "fault") is None


def test_exceptions_are_classified_by_where_they_come_from():
    class ServiceUnavailable(Exception):
        pass
    assert collector.verdict_for_exception(ServiceUnavailable("503")) == "inconclusive"
    assert collector.verdict_for_exception(state.Conflict("gen")) == "inconclusive"
    assert collector.verdict_for_exception(site.RepoAccessError("no")) == "inconclusive"
    assert collector.verdict_for_exception(ConnectionResetError()) == "inconclusive"

    def raised(code, filename):
        try:
            exec(compile(code, filename, "exec"), {})
        except Exception as exc:  # noqa: BLE001
            return exc
    inside = raised("raise KeyError('x')", "/usr/local/lib/python3.12/site-packages/atlas/publish.py")
    assert collector.verdict_for_exception(inside) == "fault"  # the collector's own code
    ours = raised("raise KeyError('x')", "/app/autopilot/jobs/atlas_job.py")
    assert collector.verdict_for_exception(ours) == "inconclusive"  # this repository's code

    class Exit(RuntimeError):
        collector_fault = True
    assert collector.verdict_for_exception(Exit()) == "fault"


def test_a_rolled_back_version_is_reoffered_only_after_a_clean_rebuild_of_the_same_commit(store, monkeypatch):
    monkeypatch.setenv("ATLAS_CANDIDATE_MAX_REOFFERS", "1")
    c = "a" * 40
    collector.offer(store, "0.4.0", c)
    collector.reject(store, "0.4.0", "a transient fault")
    assert "main is at" in collector.reoffer(store, "0.4.0", "b" * 40)  # a different commit
    assert collector.reoffer(store, "0.4.0", c) is None
    doc = store.get_json(collector.KEY)
    assert doc["candidate"] == "0.4.0" and "0.4.0" not in doc["bad"] and doc["reoffers"]["0.4.0"] == 1
    collector.reject(store, "0.4.0", "again")
    assert "already re-offered" in collector.reoffer(store, "0.4.0", c)


def test_runtime_install_never_puts_a_credential_on_the_command_line(monkeypatch):
    seen = {}

    def run(argv, **kw):
        seen["argv"] = argv

        class CP:
            returncode = 0
            stderr = ""
        return CP
    monkeypatch.setenv("GCP_PROJECT", "proj")
    collector.pip_install("0.2.0", "/tmp/x", run=run)
    argv = " ".join(seen["argv"])
    assert "--keyring-provider import" in argv and "@" not in argv.split("--index-url")[1].split()[0]


# ---- the site: follow the live release --------------------------------------------------

def test_live_source_reads_the_production_deployment(monkeypatch):
    project = {"production_branch": "main", "canonical_deployment": {
        "id": "d1", "created_on": "2026-11-26T10:00:00Z",
        "deployment_trigger": {"metadata": {"commit_hash": "a" * 40, "branch": "main"}}}}
    monkeypatch.setattr(site, "cf_get", lambda path, token: project)
    live = site.live_source("t", "acct", "hotato-site")
    assert live == {"production_branch": "main", "commit": "a" * 40, "deployment_id": "d1",
                    "created_on": "2026-11-26T10:00:00Z"}


def test_checkout_refuses_a_deployment_without_a_full_commit(tmp_path):
    with pytest.raises(site.SiteError, match="no full source commit"):
        site.checkout("o/site", "", str(tmp_path / "x"), "tok")


def test_git_credential_travels_in_the_environment_only():
    env = site.git_env("secret-token-value")
    assert all("secret-token-value" not in v for v in env.values())  # base64, in a header value
    assert env["GIT_CONFIG_KEY_0"] == "http.https://github.com/.extraheader"


def test_live_mismatch_is_detected(tmp_path):
    d = tmp_path / "s"
    d.mkdir()
    (d / "llms.txt").write_bytes(b"llms")
    (d / "index.html").write_text('<link rel="stylesheet" href="/assets/hotato.abcdef1234.css">')
    live = {"https://h/llms.txt": b"llms", "https://h/": b'href="/assets/hotato.abcdef1234.css"'}
    assert site.live_mismatches(str(d), "https://h", live.get) == []
    live["https://h/"] = b'href="/assets/hotato.9999999999.css"'
    assert site.live_mismatches(str(d), "https://h", live.get) == ["the live home page links a different stylesheet"]


GEN_LLMS = """import sys
sys.stdout.write(open("llms.txt").read().replace("README.md", "[README.md](https://raw/README.md)"))
"""


def _site_with_generator(tmp_path, gen=GEN_LLMS):
    d = tmp_path / "s"
    (d / "tools").mkdir(parents=True)
    (d / "llms.txt").write_bytes(b"See README.md\n")
    (d / "tools" / "gen_llms.py").write_text(gen)
    (d / "index.html").write_text('<link rel="stylesheet" href="/assets/hotato.abcdef1234.css">')
    return d


def test_live_check_compares_the_served_llms_txt_not_the_committed_one(tmp_path):
    # The site's staging script ships gen_llms.py's output, so the committed file never matches.
    d = _site_with_generator(tmp_path)
    css = b'href="/assets/hotato.abcdef1234.css"'
    live = {"https://h/llms.txt": b"See [README.md](https://raw/README.md)\n", "https://h/": css}
    assert site.live_mismatches(str(d), "https://h", live.get) == []
    assert not any(p.name != "gen_llms.py" for p in (d / "tools").iterdir())  # nothing written
    live["https://h/llms.txt"] = b"See README.md\n"  # the committed form is not what ships
    assert site.live_mismatches(str(d), "https://h", live.get) == ["llms.txt differs from the live site"]


def test_live_check_fails_closed_when_the_generator_fails(tmp_path):
    d = _site_with_generator(tmp_path, gen="raise SystemExit(3)\n")
    live = {"https://h/llms.txt": b"See README.md\n", "https://h/": b'href="/assets/hotato.abcdef1234.css"'}
    assert site.live_mismatches(str(d), "https://h", live.get) == [
        "llms.txt: the served form could not be built from this checkout"]


STAGE = """#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
STAGE="$(mktemp -d)"
cp -r atlas index.html "$STAGE/"
{refuse}
echo "stage: $(find "$STAGE" -type f | wc -l) files"
npx wrangler pages deploy "$STAGE" --project-name {project} --commit-dirty=true "$@"
"""


def site_repo(tmp_path, refuse="", project="hotato-site"):
    d = tmp_path / "site"
    (d / "tools").mkdir(parents=True)
    (d / "atlas").mkdir()
    (d / "atlas" / "feed.json").write_text("{}")
    (d / "index.html").write_text("home")
    (d / "tools" / "stage-deploy.sh").write_text(STAGE.format(refuse=refuse, project=project))
    fake = tmp_path / "wrangler"
    fake.write_text(f"#!/bin/sh\necho \"$@\" > {tmp_path}/wrangler.args\n"
                    "env | grep -c CLOUDFLARE_API_TOKEN >> " + f"{tmp_path}/wrangler.args\n"
                    "echo 'https://abc123.hotato-site.pages.dev'\n")
    fake.chmod(0o755)
    return str(d), str(fake)


DEPLOY = dict(token="cf-token-value", account="acct", project="hotato-site", branch="main",
              commit="b" * 40, message="atlas data as of x")


def test_deploy_runs_the_sites_own_staging_with_the_live_branch_and_commit(tmp_path):
    d, fake = site_repo(tmp_path)
    res = site.deploy(d, wrangler=fake, sleep=lambda s: None, **DEPLOY)
    args = (tmp_path / "wrangler.args").read_text()
    assert res["url"] == "https://abc123.hotato-site.pages.dev"
    assert "--project-name hotato-site" in args and f"--branch main --commit-hash {'b' * 40}" in args
    assert "cf-token-value" not in args  # the token is in the environment, never an argument


def test_deploy_shim_refuses_another_project(tmp_path):
    d, fake = site_repo(tmp_path, project="someone-else")
    with pytest.raises(site.DeployRefused):
        site.deploy(d, wrangler=fake, sleep=lambda s: None, **DEPLOY)
    assert not (tmp_path / "wrangler.args").exists()


def test_a_staging_refusal_is_not_retried(tmp_path):
    d, fake = site_repo(tmp_path, refuse='echo "stage: files not tracked by git" >&2; exit 1')
    slept = []
    with pytest.raises(site.DeployRefused):
        site.deploy(d, wrangler=fake, sleep=slept.append, **DEPLOY)
    assert slept == []


# ---- the hourly job's publish step -----------------------------------------------------------

@pytest.fixture
def fake_atlas(tmp_path, monkeypatch):
    pkg = tmp_path / "fakepkg" / "atlas"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("__version__ = '0.2.0'\n")
    (pkg / "distill.py").write_text("class EngineUnavailable(RuntimeError):\n    pass\nENGINES = {'claude': object}\n")
    (pkg / "proposals.py").write_text("class StubProposer:\n    name='stub-proposer'\n"
                                      "class StubReviewer:\n    name='stub-reviewer'\n"
                                      "def resolve_agents(name='auto'):\n    return None, None\n")
    (pkg / "deploy.py").write_text("def preflight(pages, site):\n    return {'ok': True, 'problems': []}\n")
    saved = {k: v for k, v in sys.modules.items() if k == "atlas" or k.startswith("atlas.")}
    for k in saved:
        del sys.modules[k]
    monkeypatch.syspath_prepend(str(tmp_path / "fakepkg"))
    importlib.invalidate_caches()
    yield
    for k in [k for k in sys.modules if k == "atlas" or k.startswith("atlas.")]:
        del sys.modules[k]
    sys.modules.update(saved)


def test_gemini_retries_transient_errors_then_stops_cleanly(fake_atlas):
    import atlas_job as job

    class Busy(Exception):
        code = 429

    class Denied(Exception):
        code = 403
    calls = []

    class R:
        text = "{}"

        class usage_metadata:
            prompt_token_count, candidates_token_count, thoughts_token_count = 1000, 100, 50

    class C:
        class models:
            @staticmethod
            def generate_content(**kw):
                calls.append(kw)
                if len(calls) == 1:
                    raise Busy()
                if kw["contents"] == "deny":
                    raise Denied()
                return R
    e = job.GeminiEngine(client=C, model="gemini-x-flash", sleep=lambda s: None)
    assert e.run("p", {}) == "{}" and job.USAGE["retries"] >= 1
    assert calls[-1]["config"]["thinking_config"] == {"thinking_budget": 0}
    from atlas.distill import EngineUnavailable
    with pytest.raises(EngineUnavailable):
        e.run("deny", {})


def test_proposer_and_reviewer_are_separate_gemini_engines(fake_atlas):
    import atlas_job as job
    job.install_engine()
    from atlas import distill, proposals
    p, r = proposals.resolve_agents("claude")
    assert distill.ENGINES["claude"] is job.GeminiEngine
    assert isinstance(p, job.GeminiEngine) and isinstance(r, job.GeminiEngine)
    assert p is not r and p.name != r.name and "claude" not in p.name + r.name
    assert type(proposals.resolve_agents("stub")[0]).__name__ == "StubProposer"


def git_tree(path):
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t", GIT_COMMITTER_NAME="t",
               GIT_COMMITTER_EMAIL="t@t")
    (path / "index.html").write_text("home")
    (path / "sitemap_index.xml").write_text("<sitemapindex/>")
    for args in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "site"]):
        subprocess.run(["git", *args], cwd=path, env=env, check=True, capture_output=True)
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=path, text=True).strip()


def publish_setup(tmp_path, monkeypatch, store, live_feed):
    import atlas_job as job
    tree = tmp_path / "tree"
    tree.mkdir()
    commit = git_tree(tree)
    shutil_pages = pages(tree, IDS, "atlas")
    calls = {"deploy": 0, "heartbeats": []}
    served = {"feed": live_feed}

    def fetch(url):
        return served["feed"]
    monkeypatch.setattr(job.site, "fetch_url", fetch)

    def deploy(tree_dir, **kw):
        calls["deploy"] += 1
        calls["kw"] = kw
        served["feed"] = open(os.path.join(shutil_pages, "feed.json"), "rb").read()
        return {"url": "https://x.hotato-site.pages.dev"}
    monkeypatch.setattr(job.site, "deploy", deploy)
    monkeypatch.setattr(job, "heartbeat", lambda s, j, *a: calls["heartbeats"].append(j))
    live = {"commit": commit, "production_branch": "main", "token": "t", "account": "a",
            "deployment_id": "d1"}
    calls["live"] = dict(live)
    monkeypatch.setattr(job.site, "live_source", lambda token, acct, project: dict(calls["live"]))
    return job, str(tree), live, calls


def test_publish_deploys_confirms_and_records(tmp_path, monkeypatch, store, fake_atlas):
    monkeypatch.setenv("DRY_RUN", "0")
    job, tree, live, calls = publish_setup(tmp_path, monkeypatch, store, feed(IDS[:18]))
    rec = {}
    assert job.publish(store, rec, None, tree, live, "atlas", sleep=lambda s: None) == "deployed"
    assert calls["deploy"] == 1 and calls["kw"]["branch"] == "main" and calls["kw"]["commit"] == live["commit"]
    assert calls["heartbeats"] == ["atlas-publish"]
    m = store.get_json(job.MANIFEST_KEY)
    assert m["verified"] and m["live_commit"] == live["commit"]
    assert store.get_json(job.NEWEST_KEY)["ts"] == "2026-11-27T10:00:00Z"  # freshness.py reads it
    # the next hour, nothing changed: no deploy, still a publish heartbeat
    assert job.publish(store, {}, None, tree, live, "atlas", sleep=lambda s: None) == "current"
    assert calls["deploy"] == 1 and calls["heartbeats"] == ["atlas-publish", "atlas-publish"]


def test_content_digest_masks_only_the_data_timestamp(tmp_path):
    a = guard.manifest(pages(tmp_path, IDS, "a", as_of="2026-12-03T14:04:04Z"))
    b = guard.manifest(pages(tmp_path, IDS, "b", as_of="2026-12-03T15:04:11Z"))
    assert a["digest"] != b["digest"]  # the plain digest moves every hourly collect
    assert a["content_digest"] == b["content_digest"]
    c = guard.manifest(pages(tmp_path, IDS, "c", reports=101, as_of="2026-12-03T15:04:11Z"))
    assert c["content_digest"] != a["content_digest"]  # a count a reader sees changed
    assert a["digest"] == guard.digest_dir(str(tmp_path / "a"))  # same method as the manifest


def test_needs_deploy_skips_a_timestamp_only_change_and_forces_a_daily_publish(tmp_path):
    at = dt.datetime(2026, 12, 3, 15, 5, tzinfo=dt.timezone.utc)
    last = dict(guard.manifest(pages(tmp_path, IDS, "a", as_of="2026-12-03T14:04:04Z")),
                deployed="2026-12-03T14:08:50+00:00", verified=True)
    new = guard.manifest(pages(tmp_path, IDS, "b", as_of="2026-12-03T15:04:11Z"))
    assert guard.needs_deploy(new, last, last["feed_sha256"], at=at) == (False, guard.UNCHANGED)
    # the live feed is not our last deploy (a site release replaced it): deploy
    assert guard.needs_deploy(new, last, "other", at=at) == (True, "render changed")
    # an unverified last deploy is never trusted to be live
    assert guard.needs_deploy(new, dict(last, verified=False), last["feed_sha256"], at=at)[0]
    # 24 h after the last deploy: deploy whatever changed, also an identical render
    late = dt.datetime(2026, 12, 4, 14, 8, 50, tzinfo=dt.timezone.utc)
    go, why = guard.needs_deploy(new, last, last["feed_sha256"], at=late)
    assert go and why.startswith("daily publish: the last deploy was 24.0 h ago")
    assert guard.needs_deploy(last, last, last["feed_sha256"], at=late)[0]
    assert not guard.needs_deploy(new, last, last["feed_sha256"], at=late, force_h=30)[0]
    # a manifest written before content_digest existed: deploy once, then skips work
    legacy = {k: v for k, v in last.items() if k != "content_digest"}
    assert guard.needs_deploy(new, legacy, last["feed_sha256"], at=at) == (True, "render changed")
    future = dict(last, deployed="2026-12-05T00:00:00+00:00")  # a clock fault never stops publishing
    assert guard.needs_deploy(new, future, last["feed_sha256"], at=at)[0]
    assert guard.needs_deploy(new, dict(last, deployed=""), last["feed_sha256"], at=at)[1] == \
        "daily publish: the last deploy names no time"


def test_an_hourly_run_with_only_a_new_timestamp_skips_the_deploy(tmp_path, monkeypatch, store, fake_atlas):
    monkeypatch.setenv("DRY_RUN", "0")
    job, tree, live, calls = publish_setup(tmp_path, monkeypatch, store, feed(IDS[:18]))
    clock = {"t": dt.datetime(2026, 12, 3, 14, 8, tzinfo=dt.timezone.utc)}
    monkeypatch.setattr(job, "now", lambda: clock["t"])
    assert job.publish(store, {}, None, tree, live, "atlas", sleep=lambda s: None) == "deployed"
    deployed = store.get_json(job.MANIFEST_KEY)["deployed"]
    # the next hour: a new collect moved data_as_of and nothing else
    feed_path = os.path.join(tree, "atlas", "feed.json")
    open(feed_path, "wb").write(feed(IDS, as_of="2026-12-03T15:04:11Z"))
    clock["t"] += dt.timedelta(hours=1)
    rec = {}
    assert job.publish(store, rec, None, tree, live, "atlas", sleep=lambda s: None) == "skipped: unchanged"
    assert calls["deploy"] == 1 and rec["deploy_reason"] == guard.UNCHANGED
    assert calls["heartbeats"] == ["atlas-publish", "atlas-publish"]  # a quiet hour is not a dead job
    status = store.get_json(job.STATUS_KEY)
    assert status["publish"] == "unchanged" and status["last_deploy"] == deployed
    assert store.get_json(job.MANIFEST_KEY)["deployed"] == deployed  # the manifest is untouched
    assert job.verdict("skipped: unchanged") == "clean"
    # a day after the deploy the same render is published anyway
    clock["t"] += dt.timedelta(hours=23)
    rec = {}
    assert job.publish(store, rec, None, tree, live, "atlas", sleep=lambda s: None) == "deployed"
    assert calls["deploy"] == 2 and rec["deploy_reason"].startswith("daily publish")
    # a reader-visible change deploys at once
    open(feed_path, "wb").write(feed(IDS, reports=120, as_of="2026-12-04T15:04:11Z"))
    clock["t"] += dt.timedelta(hours=1)
    assert job.publish(store, {}, None, tree, live, "atlas", sleep=lambda s: None) == "deployed"
    assert calls["deploy"] == 3


def test_publish_in_shadow_deploys_nothing(tmp_path, monkeypatch, store, fake_atlas):
    monkeypatch.setenv("DRY_RUN", "1")
    job, tree, live, calls = publish_setup(tmp_path, monkeypatch, store, feed(IDS))
    rec = {}
    assert job.publish(store, rec, None, tree, live, "atlas") == "shadow"
    assert calls["deploy"] == 0 and rec["would_deploy"]["entries"] == len(IDS)


def test_publish_refuses_broken_pages(tmp_path, monkeypatch, store, fake_atlas, capsys):
    monkeypatch.setenv("DRY_RUN", "0")
    job, tree, live, calls = publish_setup(tmp_path, monkeypatch, store, feed(IDS))
    os.remove(os.path.join(tree, "atlas", "feed.json"))
    assert job.publish(store, {}, None, tree, live, "atlas") == "refused"
    assert calls["deploy"] == 0 and "atlas_guard_structure" in capsys.readouterr().out
    assert store.get_json(job.STATUS_KEY)["publish"] == "refused"


def test_a_deploy_that_does_not_land_is_retried_next_run(tmp_path, monkeypatch, store, fake_atlas):
    monkeypatch.setenv("DRY_RUN", "0")
    job, tree, live, calls = publish_setup(tmp_path, monkeypatch, store, feed(IDS[:18]))
    monkeypatch.setattr(job.site, "deploy", lambda d, **kw: {"url": ""})  # live feed never changes
    assert job.publish(store, {}, None, tree, live, "atlas", sleep=lambda s: None) == "unverified"
    assert not store.get_json(job.MANIFEST_KEY)["verified"]
    rec = {}
    job.publish(store, rec, None, tree, live, "atlas", sleep=lambda s: None)
    assert rec["deploy_reason"] == "live feed differs from this render"


def test_publish_holds_back_when_the_live_site_moved_since_the_checkout(tmp_path, monkeypatch, store, fake_atlas):
    monkeypatch.setenv("DRY_RUN", "0")
    job, tree, live, calls = publish_setup(tmp_path, monkeypatch, store, feed(IDS[:18]))
    calls["live"]["deployment_id"], calls["live"]["commit"] = "d2", "e" * 40  # the owner shipped
    assert job.publish(store, {}, None, tree, live, "atlas", sleep=lambda s: None) == "superseded"
    assert calls["deploy"] == 0 and store.get_json(job.STATUS_KEY)["publish"] == "superseded"


def test_publish_refuses_a_tree_changed_outside_atlas(tmp_path, monkeypatch, store, fake_atlas, capsys):
    monkeypatch.setenv("DRY_RUN", "0")
    job, tree, live, calls = publish_setup(tmp_path, monkeypatch, store, feed(IDS[:18]))
    open(os.path.join(tree, "index.html"), "w").write("changed")   # a tracked file outside atlas/
    open(os.path.join(tree, "stray.txt"), "w").write("x")           # an untracked one
    open(os.path.join(tree, "sitemap_index.xml"), "w").write("<new/>")  # allowed
    assert job.publish(store, {}, None, tree, live, "atlas", sleep=lambda s: None) == "refused"
    out = capsys.readouterr().out
    assert calls["deploy"] == 0 and "index.html" in out and "stray.txt" in out and "sitemap_index" not in out
    assert site.changes_outside_atlas(tree, "f" * 40) == [f"HEAD is {live['commit'][:12]}, not the live commit ffffffffffff"]


def test_an_older_render_never_lands_over_a_newer_publish(tmp_path, monkeypatch, store, fake_atlas):
    monkeypatch.setenv("DRY_RUN", "0")
    job, tree, live, calls = publish_setup(tmp_path, monkeypatch, store, feed(IDS[:18]))
    job.write_manifest(store, {"digest": "x", "entries": IDS, "counts": {}, "pages": 22,
                               "feed_sha256": "x", "db_generation": 9}, 0)
    assert job.publish(store, {}, None, tree, live, "atlas", sleep=lambda s: None, db_gen=5) == "superseded"
    assert calls["deploy"] == 0


def test_a_publish_that_lands_meanwhile_stops_this_deploy(tmp_path, monkeypatch, store, fake_atlas):
    monkeypatch.setenv("DRY_RUN", "0")
    job, tree, live, calls = publish_setup(tmp_path, monkeypatch, store, feed(IDS[:18]))

    def reread(token, acct, project):  # another run writes the manifest between read and deploy
        job.write_manifest(store, {"digest": "y", "db_generation": 1}, state.Objects(store).generation(job.MANIFEST_KEY))
        return dict(calls["live"])
    monkeypatch.setattr(job.site, "live_source", reread)
    assert job.publish(store, {}, None, tree, live, "atlas", sleep=lambda s: None, db_gen=1) == "superseded"
    assert calls["deploy"] == 0


def test_publish_needs_the_writer_lock_to_still_be_ours(tmp_path, monkeypatch, store, fake_atlas):
    monkeypatch.setenv("DRY_RUN", "0")
    job, tree, live, calls = publish_setup(tmp_path, monkeypatch, store, feed(IDS[:18]))

    class Lost:
        def still_held(self):
            return False
    assert job.publish(store, {}, None, tree, live, "atlas", sleep=lambda s: None, lock=Lost()) == "superseded"
    assert calls["deploy"] == 0


# ---- the hourly run end to end (fake collector) ----------------------------------------------

def real_db(path, ids):
    conn = sqlite3.connect(path)
    conn.executescript("CREATE TABLE reports(id TEXT); CREATE TABLE patterns(id TEXT, withdrawn INT DEFAULT 0);"
                       "CREATE TABLE mentions(id TEXT); CREATE TABLE checks(id TEXT);")
    conn.executemany("INSERT INTO patterns(id) VALUES (?)", [(i,) for i in ids])
    conn.commit()
    conn.close()
    return path


class FakeCli:
    """The collector's CLI over the toy store: `publish` renders a feed of the store's patterns;
    `drop N` (any other command) deletes N patterns; a db listed in `broken` cannot render."""
    def __init__(self, drop=0):
        self.drop, self.broken, self.calls = drop, set(), []

    def __call__(self, argv):
        argv = list(argv)
        db = argv[argv.index("--db") + 1]
        sub = [a for a in argv if not a.startswith("--")]
        self.calls.append(argv)
        if "publish" in argv:
            if db in self.broken or os.path.basename(db) in self.broken:
                return 1
            out = argv[argv.index("--out") + 1]
            ids = [r[0] for r in sqlite3.connect(db).execute("SELECT id FROM patterns")]
            os.makedirs(out, exist_ok=True)
            open(os.path.join(out, "feed.json"), "wb").write(feed(ids))
            return 0
        if self.drop and any(c in argv for c in ("recheck", "collect", "audit", "withdraw")):
            conn = sqlite3.connect(db)
            for (i,) in list(conn.execute("SELECT id FROM patterns LIMIT ?", (self.drop,))):
                conn.execute("DELETE FROM patterns WHERE id = ?", (i,))
            conn.commit()
            conn.close()
        return 0


@pytest.fixture
def hourly(tmp_path, monkeypatch, store, fake_atlas):
    import atlas_job as job
    monkeypatch.setenv("DRY_RUN", "0")
    monkeypatch.setenv("ATLAS_LOCK_WAIT_S", "0")
    db = real_db(str(tmp_path / "seed.db"), IDS)
    state.save_db(store, db, 0)
    fake = FakeCli()
    monkeypatch.setattr(job, "cli", fake)
    monkeypatch.setattr(job, "prepare", lambda store, rec, j, **kw: rec.update(
        collector={"version": "0.3.0", "role": "candidate"}))
    monkeypatch.setattr(job, "distill_on_budget", lambda *a, **k: 0)
    monkeypatch.setattr(job.site, "fetch_url", lambda url: None)  # the live site does not answer
    return job, fake


def test_no_manifest_and_no_live_feed_compares_with_the_previous_store(hourly, store, capsys):
    job, fake = hourly
    fake.drop = 8  # the collector quietly loses 8 of 20 published entries
    rec = {}
    assert job.run(store, rec) == "shrink refused"
    assert rec["baseline"] == "previous store" and rec["guard"]["quarantined"]
    gens = state.Objects(store).generations(state.DB_KEY)
    assert len(gens) == 1  # the store was not saved


def test_no_baseline_at_all_fails_closed(hourly, store, capsys):
    job, fake = hourly
    fake.broken.add("before-copy.db")  # the previous store does not render either
    rec = {}
    assert job.run(store, rec) == "refused"
    assert "atlas_guard_no_baseline" in capsys.readouterr().out
    assert len(state.Objects(store).generations(state.DB_KEY)) == 1


def test_recheck_audit_and_owner_commands_pass_the_same_shrink_guard(hourly, store, monkeypatch):
    job, fake = hourly
    fake.drop = 8
    rec = {}
    assert job.db_only(store, rec, "atlas-recheck", ["recheck"], wait_s=0) == "shrink refused"
    assert len(state.Objects(store).generations(state.DB_KEY)) == 1
    fake.drop = 1  # within the slack: saved
    assert job.db_only(store, {}, "atlas-recheck", ["recheck"], wait_s=0) == "ok"
    assert len(state.Objects(store).generations(state.DB_KEY)) == 2


def test_the_writer_lock_is_held_through_the_deploy(hourly, store, monkeypatch, tmp_path):
    job, fake = hourly
    seen = {}
    monkeypatch.setattr(job, "site_tree", lambda rec, w: (str(tmp_path), {"commit": "c" * 40}))
    monkeypatch.setattr(job, "render_pages", lambda w, tree: 0)

    def publish(store_, rec, w, tree, live, j, db_gen=0, lock=None):
        seen["held"] = lock.still_held()
        seen["busy"] = watch.run_busy(store, common.now())
        seen["db_gen"] = db_gen
        return "deployed"
    monkeypatch.setattr(job, "publish", publish)
    assert job.run(store, {}) == "deployed"
    assert seen["held"] and seen["busy"]  # atlas-watch cannot start a second run mid-deploy
    assert seen["db_gen"] == state.Objects(store).generation(state.DB_KEY)
    assert state.Objects(store).read(state.LOCK_KEY) == (None, 0)  # released afterwards


def hold_lock(store, holder):
    state.Objects(store).write(state.LOCK_KEY, json.dumps(
        {"holder": holder, "execution": "other-exec", "acquired": "2026-12-03T03:31:52Z",
         "expires": (common.now() + dt.timedelta(hours=1)).isoformat()}).encode(), 0)


def test_a_store_busy_with_the_recheck_still_republishes_the_saved_store(hourly, store, monkeypatch, tmp_path):
    """3 Dec 2026: the nightly recheck held the writer lock for hours and every hourly run in that
    window skipped and exited 0, while a site release had put the 27 Aug pages back live."""
    job, fake = hourly
    hold_lock(store, "atlas-recheck")
    seen = {}
    monkeypatch.setattr(job, "site_tree", lambda rec, w: (str(tmp_path), {"commit": "c" * 40}))
    monkeypatch.setattr(job, "render_pages", lambda w, tree: 0)

    def publish(store_, rec, w, tree, live, j, db_gen=0, lock=None):
        seen.update(db_gen=db_gen, lock=lock, db=sqlite3.connect(w.db).execute(
            "SELECT count(*) FROM patterns").fetchone()[0])
        return "deployed"
    monkeypatch.setattr(job, "publish", publish)
    gens = state.Objects(store).generations(state.DB_KEY)
    rec = {}
    assert job.run(store, rec) == "busy: deployed"
    assert seen == {"db_gen": gens[0], "lock": None, "db": len(IDS)}  # the saved store, rendered
    assert not any(c in a for a in fake.calls for c in ("collect", "propose", "review"))
    assert state.Objects(store).generations(state.DB_KEY) == gens  # nothing saved
    assert json.loads(state.Objects(store).read(state.LOCK_KEY)[0])["holder"] == "atlas-recheck"  # untouched
    assert rec["busy"].startswith("atlas-recheck") and "skipped" not in rec
    assert job.verdict("busy: deployed") == "inconclusive"  # never promotes a candidate


def test_a_store_busy_with_another_hourly_run_is_a_skip_with_its_reason(hourly, store):
    job, fake = hourly
    hold_lock(store, "atlas")
    rec = {}
    out = job.run(store, rec)
    assert out == rec["skipped"] and out.startswith("store busy: atlas since") and fake.calls == []


def test_a_busy_store_that_does_not_read_back_is_reported_not_restored(hourly, store, monkeypatch):
    job, fake = hourly
    o = state.Objects(store)
    o.write(state.DB_KEY, b"garbage", o.generation(state.DB_KEY))
    hold_lock(store, "atlas-recheck")
    monkeypatch.setattr(job, "publish", lambda *a, **k: pytest.fail("must not publish"))
    rec = {}
    assert job.run(store, rec).startswith("store busy (atlas-recheck")
    assert "skipped" in rec and o.read(state.DB_KEY)[0] == b"garbage"  # no restore under another's lock


def publish_heartbeat(store, at):
    store.put_json(f"{common.HEARTBEAT_PREFIX}atlas-publish.json",
                   {"time": at.isoformat(), "outcome": "ok", "last_ok": at.isoformat()})


def test_a_run_fails_loudly_once_nothing_was_published_for_26_hours(store, monkeypatch):
    import atlas_job as job
    monkeypatch.setenv("DRY_RUN", "0")
    at = dt.datetime(2026, 12, 3, 4, tzinfo=dt.timezone.utc)
    store.put_json(job.MANIFEST_KEY, {"verified": True, "deployed": "2026-08-27T18:20:00+00:00"})
    publish_heartbeat(store, at - dt.timedelta(hours=25))
    rec = {}
    job.require_recent_publish(store, rec, "store busy: atlas-recheck", at=at)  # 25 h: still fine
    assert rec["last_publish"].startswith("2026-12-02T03:00")
    publish_heartbeat(store, at - dt.timedelta(hours=27))
    with pytest.raises(job.NotPublished, match=r"not been published for 27\.0 h.*store busy: atlas-recheck"):
        job.require_recent_publish(store, {}, "store busy: atlas-recheck", at=at)
    monkeypatch.setenv("ATLAS_PUBLISH_MAX_AGE_H", "30")
    job.require_recent_publish(store, {}, "x", at=at)


def test_a_verified_deploy_counts_when_the_heartbeat_file_is_missing(store, monkeypatch):
    import atlas_job as job
    monkeypatch.setenv("DRY_RUN", "0")
    at = dt.datetime(2026, 12, 3, 4, tzinfo=dt.timezone.utc)
    store.put_json(job.MANIFEST_KEY, {"verified": True, "deployed": "2026-12-03T03:08:34+00:00"})
    job.require_recent_publish(store, {}, "deployed", at=at)
    store.put_json(job.MANIFEST_KEY, {"verified": False, "deployed": "2026-12-03T03:08:34+00:00"})
    with pytest.raises(job.NotPublished, match="no confirmed publish on record"):
        job.require_recent_publish(store, {}, "unverified", at=at)


def test_bring_up_and_shadow_are_not_held_to_the_publish_limit(store, monkeypatch):
    import atlas_job as job
    monkeypatch.setenv("DRY_RUN", "0")
    rec = {}
    job.require_recent_publish(store, rec, "store only")  # nothing was ever published
    assert rec["last_publish"].startswith("never")
    store.put_json(job.MANIFEST_KEY, {"verified": True, "deployed": "2026-08-27T18:20:00+00:00"})
    monkeypatch.setenv("DRY_RUN", "1")
    job.require_recent_publish(store, {}, "shadow")


def test_a_skipping_hourly_run_exits_non_zero_once_the_pages_are_26_hours_old(hourly, store, monkeypatch, capsys):
    """End to end through the job wrapper: a run that skips, while nothing was published for 26 h,
    is a failed Cloud Run execution with the reason, not a quiet exit 0."""
    job, fake = hourly
    hold_lock(store, "atlas")
    publish_heartbeat(store, common.now() - dt.timedelta(hours=30))
    store.put_json(job.MANIFEST_KEY, {"verified": True, "deployed": "2026-08-27T18:20:00+00:00"})
    with pytest.raises(job.NotPublished):
        common.run_job("atlas", job.work_for("run"), store)
    out = capsys.readouterr().out
    assert "job_crash" in out and "not been published for 30" in out
    publish_heartbeat(store, common.now() - dt.timedelta(hours=1))
    assert common.run_job("atlas", job.work_for("run"), store) == 0  # a recent publish: a plain skip


@pytest.mark.parametrize("outcome,settled", [
    ("deployed", "promoted"), ("current", "promoted"), ("shadow", "promoted"),
    ("shrink refused", "rejected"), ("refused", "rejected"),
    ("conflict", "unsettled"), ("failed", "unsettled"), ("unverified", "unsettled"),
    ("store only", "unsettled"), ("superseded", "unsettled")])
def test_a_candidate_is_promoted_only_on_a_clean_published_or_current_run(store, fake_atlas, outcome, settled):
    import atlas_job as job
    store.put_json(collector.KEY, {"candidate": "0.3.0", "current": "0.2.0", "candidate_runs": 1})

    def fn(store_, rec):
        rec["collector"] = {"version": "0.3.0", "role": "candidate"}
        return outcome
    rec = {}
    assert job.settle_after(store, rec, fn) == outcome
    assert rec["collector_settled"] == settled
    doc = store.get_json(collector.KEY)
    assert (doc["current"] == "0.3.0") == (settled == "promoted")
    assert ("0.3.0" in (doc.get("bad") or [])) == (settled == "rejected")


def test_a_crash_settles_by_where_it_came_from(store, fake_atlas):
    import atlas_job as job
    for exc, settled in ((job.CollectorFailed("atlas publish exited 2"), "rejected"),
                         (state.Conflict("lost a race"), "unsettled")):
        store.put_json(collector.KEY, {"candidate": "0.3.0", "current": "0.2.0"})

        def fn(store_, rec, exc=exc):
            rec["collector"] = {"version": "0.3.0", "role": "candidate"}
            raise exc
        rec = {}
        with pytest.raises(type(exc)):
            job.settle_after(store, rec, fn)
        assert rec["collector_settled"] == settled


# ---- read access to the private repositories ----------------------------------------------------

def test_repo_access_is_proven_and_the_repos_token_works_without_code_changes(monkeypatch):
    for n in ("ATLAS_REPOS_TOKEN", "GITHUB_APP_ID", "GITHUB_APP_PRIVATE_KEY", "GITHUB_APP_INSTALLATION_ID",
              "GITHUB_BOT_TOKEN"):
        monkeypatch.delenv(n, raising=False)
    readable = set()
    verify = lambda repo, tok: tok in readable  # noqa: E731
    monkeypatch.setenv("GITHUB_BOT_TOKEN", "bot")
    with pytest.raises(site.RepoAccessError) as e:
        site.repo_token("o/site", verify=verify)  # the bot token cannot read it, no App, no token
    msg = str(e.value)
    assert "atlas-repos-token: not set" in msg and "github-bot-token: cannot read it" in msg
    assert "install the GitHub App on o/site" in msg and "no code change" in msg
    monkeypatch.setenv("ATLAS_REPOS_TOKEN", "ro")  # the owner adds the secret: picked up as is
    readable.add("ro")
    assert site.repo_token("o/site", verify=verify) == ("ro", "repos-token")
    readable.discard("ro")
    readable.add("bot")  # a token that cannot read is skipped, not used
    assert site.repo_token("o/site", verify=verify) == ("bot", "pat")


def test_missing_repo_access_alerts_clearly_and_publishes_nothing(monkeypatch, fake_atlas, capsys, tmp_path):
    import atlas_job as job
    monkeypatch.setenv("ATLAS_SITE_REPO", "o/site")
    monkeypatch.setenv("CLOUDFLARE_PAGES_TOKEN", "cf")
    monkeypatch.setattr(job.site, "account_id", lambda t: "a")
    monkeypatch.setattr(job.site, "live_source", lambda t, a, p: {"commit": "c" * 40, "production_branch": "main"})

    def no_access(repo):
        raise site.RepoAccessError("no credential can read o/site (...)")
    monkeypatch.setattr(job.site, "repo_token", no_access)

    class W:
        tmp = str(tmp_path)
    tree, why = job.site_tree({"job_name": "atlas"}, W())
    assert tree is None and "no credential can read o/site" in why
    assert '"hotato_alert": "atlas_repo_access", "severity": "ERROR"' in capsys.readouterr().out


# ---- the watch ------------------------------------------------------------------------------

AT = dt.datetime(2026, 11, 27, 12, tzinfo=dt.timezone.utc)


def test_watch_assessment():
    f = feed(IDS, as_of="2026-11-27T10:00:00Z")
    m = {"feed_sha256": hashlib.sha256(f).hexdigest()}
    fresh = {"last_run": "2026-11-27T11:05:00+00:00"}
    assert watch.assess(fresh, m, f, AT) == []
    kinds = [k for k, *_ in watch.assess({"last_run": "2026-11-27T05:00:00+00:00"}, {"feed_sha256": "x"},
                                         feed(IDS, as_of="2026-11-25T00:00:00Z"), AT)]
    assert kinds == ["atlas_live_mismatch", "atlas_stale", "atlas_data_stale"]
    assert watch.assess(fresh, m, None, AT)[0][0] == "atlas_live_unreachable"


def test_watch_reruns_once_then_waits_out_the_cooldown(store, monkeypatch):
    monkeypatch.setattr(watch, "now", lambda: AT)
    started = []
    stale = feed(IDS, as_of="2026-11-20T00:00:00Z")
    rec = {}
    assert watch.work(store, rec, start=started.append, fetch=lambda u: stale) == "rerun"
    assert started == ["hotato-atlas"]
    assert watch.work(store, {}, start=started.append, fetch=lambda u: stale) == "cooldown"
    assert started == ["hotato-atlas"]


def test_watch_never_starts_a_run_while_one_holds_the_store(store, monkeypatch):
    monkeypatch.setattr(watch, "now", lambda: AT)
    state.Objects(store).write(state.LOCK_KEY, json.dumps(
        {"holder": "atlas", "expires": "2026-11-27T13:00:00Z"}).encode(), 0)
    started = []
    assert watch.work(store, {}, start=started.append, fetch=lambda u: None) == "alerted"
    assert watch.work(store, {}, start=started.append,
                      fetch=lambda u: feed(IDS, as_of="2026-11-20T00:00:00Z")) == "busy"
    assert started == []


# ---- the collector release job --------------------------------------------------------------

def test_wheel_contents_and_versions(tmp_path):
    import zipfile
    w = tmp_path / "hotato_atlas-0.3.0-py3-none-any.whl"
    with zipfile.ZipFile(w, "w") as z:
        for n in ("atlas/cli.py", "atlas/distill.py", "atlas/sitepages.py", "hotato_atlas-0.3.0.dist-info/METADATA"):
            z.writestr(n, "")
    assert wheel.wheel_problems(str(w), "0.3.0") == []
    with zipfile.ZipFile(w, "a") as z:
        z.writestr("tests/secret.txt", "")
    assert wheel.wheel_problems(str(w), "0.3.0") == ["tests/secret.txt"]
    index = b'<a href="hotato_atlas-0.2.0-py3-none-any.whl#sha256=1">x</a>'
    assert wheel.published_versions("t", fetch=lambda u: index) == {"0.2.0"}
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "hotato-atlas"\nversion = "0.3.0"\n')
    assert wheel.source_version(str(tmp_path)) == "0.3.0"


def test_wheel_job_does_nothing_without_a_configured_repository(store, monkeypatch):
    monkeypatch.delenv("ATLAS_COLLECTOR_REPO", raising=False)
    rec = {}
    assert "no collector repository" in wheel.work(store, rec)


def test_the_wheel_is_built_installed_and_tested_with_allow_listed_envs(tmp_path, monkeypatch):
    import zipfile
    for k, v in (("CLOUDFLARE_PAGES_TOKEN", "cf"), ("GITHUB_TOKEN", "gh"), ("GCP_PROJECT", "p"),
                 ("ATLAS_SITE_REPO", "o/site"), ("ATLAS_REPOS_TOKEN", "ro"), ("GOOGLE_APPLICATION_CREDENTIALS", "/k"),
                 ("HTTPS_PROXY", "http://proxy:3128")):
        monkeypatch.setenv(k, v)
    order = []

    def run(argv, cwd, timeout, env=None):
        joined = " ".join(argv)
        if " pip " in f" {joined} ":  # the build backend is the private repository's own code
            leaked = [k for k in env if k not in wheel.TEST_ENV_KEEP + wheel.BUILD_ENV_KEEP and k not in (
                "HOME", "TMPDIR", "PYTHONDONTWRITEBYTECODE", "PYTHONNOUSERSITE", "PYTEST_DISABLE_PLUGIN_AUTOLOAD",
                "PIP_DISABLE_PIP_VERSION_CHECK", "PIP_NO_INPUT")]
            assert leaked == [] and "PYTHONPATH" not in env and env["HTTPS_PROXY"] == "http://proxy:3128"
            assert not {"cf", "gh", "ro", "/k"} & set(env.values())
        if " pip wheel " in f" {joined} ":
            dist = argv[argv.index("-w") + 1]
            os.makedirs(dist, exist_ok=True)
            with zipfile.ZipFile(os.path.join(dist, "hotato_atlas-0.3.0-py3-none-any.whl"), "w") as z:
                for n in ("atlas/cli.py", "atlas/distill.py", "atlas/sitepages.py"):
                    z.writestr(n, "")
            order.append("build")
        elif " pip install " in f" {joined} ":
            order.append("install")
        elif "pytest" in argv:
            order.append("test")
            assert env["PYTHONPATH"].endswith("/src/src") and env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] == "1"
            leaked = [k for k in env if k not in wheel.TEST_ENV_KEEP and k not in (
                "HOME", "TMPDIR", "PYTHONPATH", "PYTHONDONTWRITEBYTECODE", "PYTHONNOUSERSITE",
                "PYTEST_DISABLE_PLUGIN_AUTOLOAD")]
            assert leaked == [] and "cf" not in env.values() and "gh" not in env.values()
        else:
            order.append("smoke")
            assert env["PYTHONPATH"].endswith("/pkg")
        return ""
    monkeypatch.setattr(wheel, "_run", run)
    wheel.build_and_test(str(tmp_path / "src"), "0.3.0", str(tmp_path))
    assert order == ["build", "install", "test", "smoke"]


def wheel_env(monkeypatch, version, commit):
    monkeypatch.setenv("ATLAS_COLLECTOR_REPO", "o/collector")
    monkeypatch.setattr(wheel.site, "repo_token", lambda repo: ("t", "app"))
    monkeypatch.setattr(wheel.site, "_git", lambda args, cwd, env: commit + "\n" if args[0] == "rev-parse" else "")
    monkeypatch.setattr(wheel, "source_version", lambda tree: version)
    shipped = []
    built = []
    kw = dict(token_fn=lambda: "gcp",
              build=lambda tree, v, work: (built.append(v) or os.path.join(work, "w.whl"), ""),
              ship=lambda w, v, tok: shipped.append(v))
    return kw, built, shipped


def test_wheel_job_uploads_a_new_version_and_records_its_commit(store, monkeypatch):
    kw, built, shipped = wheel_env(monkeypatch, "0.3.0", "a" * 40)
    rec = {}
    assert wheel.work(store, rec, fetch_index=lambda u: b"", **kw) == "offered 0.3.0"
    assert built == shipped == ["0.3.0"]
    doc = store.get_json(collector.KEY)
    assert doc["candidate"] == "0.3.0" and doc["offered"]["0.3.0"] == "a" * 40


def test_wheel_job_reoffers_a_rolled_back_version_after_a_clean_rebuild(store, monkeypatch):
    kw, built, shipped = wheel_env(monkeypatch, "0.3.0", "a" * 40)
    index = b'<a href="hotato_atlas-0.3.0-py3-none-any.whl#sha256=1">x</a>'
    collector.offer(store, "0.3.0", "a" * 40)
    collector.reject(store, "0.3.0", "Vertex was down")
    assert wheel.work(store, {}, fetch_index=lambda u: index, **kw) == "re-offered 0.3.0 after a clean rebuild"
    assert built == ["0.3.0"] and shipped == []  # tested again; the uploaded wheel is never replaced
    assert store.get_json(collector.KEY)["candidate"] == "0.3.0"
    collector.reject(store, "0.3.0", "again")
    assert "not re-offered" in wheel.work(store, {}, fetch_index=lambda u: index, **kw)
    assert built == ["0.3.0"]


def test_wheel_job_alerts_when_it_cannot_read_the_collector_repository(store, monkeypatch, capsys):
    monkeypatch.setenv("ATLAS_COLLECTOR_REPO", "o/collector")

    def no_access(repo):
        raise site.RepoAccessError("no credential can read o/collector")
    monkeypatch.setattr(wheel.site, "repo_token", no_access)
    with pytest.raises(site.RepoAccessError):
        wheel.work(store, {})
    assert "atlas_repo_access" in capsys.readouterr().out


# ---- upkeep -------------------------------------------------------------------------------------

def test_upkeep_asks_for_the_baked_collector_to_catch_up():
    import upkeep
    assert upkeep.atlas_pin('substitutions:\n  _ATLAS_VERSION: "0.2.0"\n') == "0.2.0"
    assert upkeep.atlas_pin_behind("0.2.0", {"current": "0.10.0"}) == "0.10.0"
    assert upkeep.atlas_pin_behind("0.2.0", {"current": "0.2.0"}) is None
    assert upkeep.atlas_pin_behind("0.2.0", None) is None


# ---- infrastructure ------------------------------------------------------------------------------

def tf_jobs():
    main = read("infra", "main.tf")
    block = main[main.index("job_specs = {"):main.index("job_defaults")]
    return re.findall(r"^\s{4}([a-z-]+)\s+=\s+\{ script", block, re.M), block


def test_every_job_is_scheduled_deployed_and_watched():
    jobs, _ = tf_jobs()
    assert {"atlas", "atlas-recheck", "atlas-audit", "atlas-watch", "atlas-wheel"} <= set(jobs)
    sched = read("infra", "schedule.tf")
    for j in jobs:
        assert re.search(rf'jobs = \["{j}"', sched) or j == "reviewer", j
    loop = re.search(r"for j in ([a-z -]+); do", read("build", "cloudbuild.yaml")).group(1).split()
    assert set(loop) == set(jobs)


def test_new_schedules_start_paused_and_stay_owner_controlled():
    sched = read("infra", "schedule.tf")
    assert 'paused_at_create = toset(["atlas-recheck", "atlas-audit", "atlas-watch", "atlas-wheel", "insights-daily", "insights-weekly", "bench", "growth-sense-daily", "growth-aeo-weekly"])' in sched
    assert "ignore_changes = [paused]" in sched


def test_workflow_waits_longer_than_the_longest_job():
    _, block = tf_jobs()
    longest = max(int(t) for t in re.findall(r"timeout = (\d+)", block))
    wait = int(re.search(r"timeout: (\d+)", read("infra", "workflow.yaml")).group(1))
    assert wait >= longest * (1 + 1) and wait < 86400  # one retry of the longest job fits


def test_lock_outlives_the_hourly_job():
    _, block = tf_jobs()
    atlas_timeout = int(re.search(r'atlas\s+= \{[^}]*timeout = (\d+)', block).group(1))
    ttl = int(re.search(r'ATLAS_LOCK_TTL_S\s+= "(\d+)"', read("infra", "main.tf")).group(1))
    assert ttl > atlas_timeout


def test_image_pins_wrangler_and_carries_rsync():
    docker = read("build", "Dockerfile.jobs")
    assert "wrangler@3.99.0" in docker and " rsync " in docker


def test_private_names_stay_out_of_the_repository():
    vars_tf = read("infra", "variables.tf")
    for v in ("atlas_site_repo", "atlas_collector_repo"):
        assert re.search(rf'variable "{v}" \{{\n  type        = string\n  default     = ""', vars_tf), v
    for p in ("jobs/atlas_job.py", "jobs/atlas_site.py", "jobs/atlas_wheel.py", "infra/main.tf", "RUNBOOK.md"):
        body = read(*p.split("/"))
        assert "/home/" not in body and not re.search(r"\b[0-9a-f]{32}\b", body), p


def test_only_the_wheel_job_can_upload_collector_versions():
    iam = read("infra", "iam.tf")
    writers = re.findall(r'role\s+= "roles/artifactregistry.writer"\n\s+member\s+= "serviceAccount:\$\{google_service_account\.([a-z_]+)(\["[a-z-]+"\])?', iam)
    assert sorted(writers) == sorted([("build", ""), ("job", '["atlas-wheel"]')])


def test_only_the_hourly_job_reads_the_pages_token():
    main = read("infra", "main.tf")
    _, block = tf_jobs()
    assert block.count("atlas_publish_secrets") == 1 and re.search(r"atlas\s+= \{[^}]*atlas_publish_secrets", block)
    assert '"cloudflare-pages-token"' not in main.split("atlas_repo_read_secrets =")[1].split("\n")[0]


def test_recheck_and_audit_get_no_repository_credentials():
    _, block = tf_jobs()
    line = re.search(r"^\s+atlas-audit\s+= \{.*$", block, re.M).group(0)
    assert "optional_secrets = []" in line and "secrets = []" in line
    # recheck clones nothing; it reads only the bot token, for GitHub's API rate limit (one call per
    # stored issue), never the clone credentials (GitHub App, atlas-repos-token)
    line = re.search(r"^\s+atlas-recheck\s+= \{.*$", block, re.M).group(0)
    assert 'optional_secrets = ["github-bot-token"]' in line and " secrets = []" in line
    assert "atlas_repo" not in line and "gh_app" not in line
    for j in ("atlas", "atlas-wheel"):
        line = re.search(rf"^\s+{j}\s+= \{{.*$", block, re.M).group(0)
        assert "atlas_repo_read_secrets" in line or "atlas_publish_secrets" in line, j


def test_recheck_reads_the_github_token_and_audit_does_not(hourly, store, monkeypatch):
    job, _ = hourly
    seen = []
    monkeypatch.setattr(job, "prepare", lambda *a, **k: seen.append(k.get("github", False)))
    monkeypatch.setattr(job, "cli", lambda argv: 0)
    job.work_for("recheck")(store, {})
    job.work_for("audit")(store, {})
    assert seen == [True, False]


def test_alert_routing_emails_only_what_the_owner_must_act_on():
    mon = read("infra", "monitoring.tf")
    policies = dict(re.findall(r'resource "google_monitoring_alert_policy" "(\w+)" \{\n(.*?)\n\}\n', mon, re.S))
    assert {"down", "job_failed", "workflow_failed", "job_alert", "heartbeat_missing", "atlas_publish_failed"} <= set(policies)
    owner = {n for n, b in policies.items() if "notification_channels = local.notify_owner" in b}
    lanes = {n for n, b in policies.items() if "notification_channels = local.notify_lanes" in b}
    assert owner == {"down", "killswitch_error", "atlas_publish_failed"}
    assert lanes == set(policies) - owner
    for name, body in policies.items():
        assert 'notification_prompts = ["OPENED"]' in body, name  # no RESOLVED notices
        assert re.search(r'documentation \{[^}]*subject\s+=', body, re.S), name
    assert 'type         = "pubsub"' in mon and 'message_retention_duration = "604800s"' in mon
    # One failure, one notice: job_alert leaves out what job_failed and atlas_publish_failed report.
    assert "NOT jsonPayload.hotato_alert=~\\\"${local.job_failure_kinds}\\\"" in policies["job_alert"]
    assert "unless on()" in policies["workflow_failed"]
    # A job that has never run raises no heartbeat alert (bare absent_over_time would).
    assert re.search(r'query\s+= "absent_over_time\(.*\) unless absent_over_time\(', policies["heartbeat_missing"])
    # Who pulls the lane subscription is set in hotato.tfvars, not in this repository.
    assert re.search(r'variable "lane_alert_readers" \{\n  type        = list\(string\)\n  default     = \[\]', read("infra", "variables.tf"))


@pytest.mark.parametrize("model", ["gemini-2.5-flash", "gemini-2.5-pro"])
def test_gemini_config_is_accepted_by_the_pinned_google_genai(model):
    # The job image pins google-genai in autopilot/requirements.txt. An old pin (1.2.0)
    # rejected thinking_budget, so every distill call failed in production while the
    # unit tests, which fake the client, passed. Build the real request config with the
    # installed library: the Cloud Build test step installs exactly the pinned version.
    types = pytest.importorskip("google.genai.types")
    import atlas_job as job
    types.GenerateContentConfig(**job.GeminiEngine(client=object(), model=model)._config())


def test_the_build_installs_the_job_requirements_before_testing():
    # Without this, the test above would skip in the build and guard nothing.
    root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    build = open(os.path.join(root, "autopilot", "build", "cloudbuild.yaml")).read()
    assert "-r autopilot/requirements.txt" in build


# ---- the nightly recheck stops on its own clock (1 Dec 2026) -----------------------------------
# hotato-atlas-recheck printed nothing for 90 minutes and was killed at the Cloud Run timeout every
# night: one fetch per stored report (~2,900, about 1.9 s each with the writes to the cache bucket)
# needs longer than the task is given, and nothing was saved. It now prints progress, stops between
# two reports at its soft deadline, saves what it checked, reuses today's answers on the retry, and
# fails with the reason.

FAKE_HTTP = '''
import json, os

class FetchResult:
    def __init__(self, url, status, body="", fetched_at="", from_cache=False):
        self.url, self.status, self.body, self.fetched_at, self.from_cache = url, status, body, fetched_at, from_cache

class PoliteFetcher:
    def __init__(self, cache_dir, offline=False):
        self.cache_dir, self.offline, self.network = cache_dir, offline, []

    def cache_path_for(self, url):
        return os.path.join(self.cache_dir, url.rsplit("/", 1)[-1] + ".json")

    def _read_cache(self, url):
        doc = json.load(open(self.cache_path_for(url)))
        return FetchResult(url, doc["status"], "cached", doc["fetched_at"], True)

    def get(self, url, robots_check=True, extra_headers=None):
        self.network.append(url)
        return FetchResult(url, 200, "fresh", "now")
'''


@pytest.fixture
def fake_http(fake_atlas, tmp_path):
    pkg = tmp_path / "fakepkg" / "atlas"
    (pkg / "http.py").write_text(FAKE_HTTP)
    importlib.invalidate_caches()
    from atlas import http as H
    return H


def recheck_loop(H, cache, urls, seen, db=None):
    """The collector's shape: one fetch per report, every Exception caught per report."""
    def run(argv):
        f = H.PoliteFetcher(cache)
        for u in urls:
            try:
                seen.append(f.get(u).body)
            except Exception:
                seen.append("error")
            if db:
                conn = sqlite3.connect(db)
                conn.execute("CREATE TABLE IF NOT EXISTS checks (url TEXT)")
                conn.execute("INSERT INTO checks VALUES (?)", (u,))
                conn.commit()
                conn.close()
        return 0
    return run


def test_the_budget_stops_the_collector_loop_between_two_reports(fake_http, tmp_path, monkeypatch):
    import atlas_job as job
    import runwatch
    runwatch.reset("atlas-recheck")
    t = [0.0]
    restore = job.budgeted_fetches(100, 0, mono=lambda: t[0])
    f, got = fake_http.PoliteFetcher(str(tmp_path)), []
    got.append(f.get("https://api.github.com/repos/o/r/issues/1").body)
    t[0] = 101
    with pytest.raises(job.BudgetSpent):
        try:  # the collector's per-report `except Exception` must not swallow it
            f.get("https://api.github.com/repos/o/r/issues/2")
        except Exception:
            pytest.fail("BudgetSpent was caught as an Exception")
    restore()
    assert got == ["fresh"] and runwatch.counter("fetched") == 1
    assert fake_http.PoliteFetcher.get.__name__ == "get" and "budgeted" not in fake_http.PoliteFetcher.get.__qualname__


def test_run_collector_reports_an_early_stop(fake_http, tmp_path, monkeypatch):
    import atlas_job as job
    import runwatch
    runwatch.reset("atlas-recheck")
    seen = []
    urls = [f"https://x/{i}" for i in range(5)]
    monkeypatch.setattr(job, "cli", recheck_loop(fake_http, str(tmp_path), urls, seen))
    w, rec = job.Workdir(), {}
    assert job.run_collector(w, rec, ["recheck"], budget_s=0) == (0, True)
    assert seen == [] and "time budget" in rec["stopped"]
    rec = {}
    assert job.run_collector(w, rec, ["recheck"], budget_s=3600) == (0, False)
    assert seen == ["fresh"] * 5 and rec["fetches"] == {"fetched": 5, "reused": 0}
    assert job.run_collector(w, {}, ["audit"]) == (0, False)  # no budget: the plain command


def envelope(cache, name, status, fetched_at):
    os.makedirs(cache, exist_ok=True)
    with open(os.path.join(cache, name + ".json"), "w") as fh:
        json.dump({"status": status, "fetched_at": fetched_at}, fh)


def test_only_a_recent_definitive_answer_is_reused(fake_http, tmp_path):
    import atlas_job as job
    cache = str(tmp_path / "cache")
    at = dt.datetime(2026, 12, 1, 6, 0, tzinfo=dt.timezone.utc)
    envelope(cache, "ok", 200, "2026-12-01T04:00:00Z")
    envelope(cache, "gone", 404, "2026-12-01T04:00:00Z")
    envelope(cache, "limited", 403, "2026-12-01T04:00:00Z")
    envelope(cache, "old", 200, "2026-11-30T04:00:00Z")
    envelope(cache, "future", 200, "2026-12-01T09:00:00Z")
    f = fake_http.PoliteFetcher(cache)
    hit = job.reusable(f, "https://x/ok", 20 * 3600, at=at)
    assert hit.from_cache and hit.fetched_at == "2026-12-01T04:00:00Z"  # the real fetch time is kept
    assert job.reusable(f, "https://x/gone", 20 * 3600, at=at).status == 404
    for name in ("limited", "old", "future", "missing"):
        assert job.reusable(f, f"https://x/{name}", 20 * 3600, at=at) is None, name
    assert job.reusable(f, "https://x/ok", 0, at=at) is None
    assert job.reusable(fake_http.PoliteFetcher(cache, offline=True), "https://x/ok", 20 * 3600, at=at) is None


def test_a_retry_reuses_todays_answers_and_fetches_only_the_rest(fake_http, tmp_path, monkeypatch):
    import atlas_job as job
    import runwatch
    runwatch.reset("atlas-recheck")
    cache = str(tmp_path / "cache")
    stamp = job.now().replace(microsecond=0).isoformat()
    for i in range(3):
        envelope(cache, str(i), 200, stamp)
    seen = []
    monkeypatch.setattr(job, "cli", recheck_loop(fake_http, cache, [f"https://x/{i}" for i in range(5)], seen))
    rec = {}
    assert job.run_collector(job.Workdir(), rec, ["recheck"], budget_s=3600) == (0, False)
    assert seen == ["cached"] * 3 + ["fresh"] * 2
    assert rec["fetches"] == {"fetched": 2, "reused": 3}


def test_a_recheck_out_of_time_saves_what_it_checked_and_fails_with_the_reason(hourly, store, fake_http,
                                                                             tmp_path, monkeypatch, capsys):
    job, _ = hourly
    import runwatch
    runwatch.reset("atlas-recheck")

    def stops_midway(argv):
        if "publish" in argv:
            return hourly[1](argv)
        db = argv[argv.index("--db") + 1]
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE IF NOT EXISTS checks_done (n INTEGER)")
        conn.execute("INSERT INTO checks_done VALUES (1)")
        conn.commit()
        conn.close()
        raise job.BudgetSpent("time budget of 10s spent")
    monkeypatch.setattr(job, "cli", stops_midway)
    rec = {}
    with pytest.raises(job.RecheckIncomplete) as err:
        job.db_only(store, rec, "atlas-recheck", ["recheck"], wait_s=0, deadline_s=3600)
    assert "stopped at its time budget" in str(err.value)
    assert len(state.Objects(store).generations(state.DB_KEY)) == 2  # the partial pass was saved
    saved = tmp_path / "saved.db"
    saved.write_bytes(state.Objects(store).read(state.DB_KEY)[0])
    assert sqlite3.connect(str(saved)).execute("SELECT count(*) FROM checks_done").fetchone() == (1,)
    assert state.Objects(store).read(state.LOCK_KEY)[0] is None  # the writer lock was released
    out = capsys.readouterr().out
    assert '"progress": "stage"' in out and '"stage": "recheck"' in out and '"stage": "save"' in out


def test_no_time_left_after_the_lock_changes_nothing_and_says_why(hourly, store, monkeypatch):
    job, _ = hourly
    import runwatch
    runwatch.reset("atlas-recheck")
    with pytest.raises(job.RecheckIncomplete) as err:
        job.db_only(store, {}, "atlas-recheck", ["recheck"], wait_s=2700, deadline_s=30)
    assert "no time left" in str(err.value)
    assert len(state.Objects(store).generations(state.DB_KEY)) == 1
    assert state.Objects(store).read(state.LOCK_KEY)[0] is None


def test_the_lock_wait_leaves_room_for_the_recheck(hourly, store, monkeypatch):
    job, _ = hourly
    import runwatch
    runwatch.reset("atlas-recheck")
    waits = []
    real = job.state.Lock.acquire
    monkeypatch.setattr(job.state.Lock, "acquire", lambda self, wait_s=0, poll_s=30: waits.append(wait_s) or real(self, 0))
    job.db_only(store, {}, "atlas-recheck", ["recheck"], wait_s=2700, deadline_s=1200)
    assert waits and waits[0] <= 600


def test_recheck_deadlines_sit_inside_the_task_timeout(monkeypatch):
    import atlas_job as job
    tf = read("infra", "main.tf")
    for mode, name in (("recheck", "atlas-recheck"), ("run", "atlas"), ("audit", "atlas-audit")):
        timeout = int(re.search(rf"^\s+{name}\s+= \{{.*?timeout = (\d+)", tf, re.M).group(1))
        assert job.task_timeout_s(mode) == timeout, mode
        assert job.soft_deadline_s(mode) < job.hard_deadline_s(mode) < timeout
    assert job.soft_deadline_s("recheck") == 4200 and job.hard_deadline_s("recheck") == 5100
    monkeypatch.setenv("ATLAS_SOFT_DEADLINE_S", "60")
    assert job.soft_deadline_s("recheck") == 60


def test_the_watchdog_names_the_stage_releases_the_lock_and_exits(capsys):
    import runwatch
    runwatch.reset("atlas-recheck")
    runwatch.stage("recheck")
    released, codes = [], []
    runwatch.on_timeout(lambda: released.append(True))
    runwatch.expire(5100, exit=codes.append, out=open(os.devnull, "w"))
    out = capsys.readouterr().out
    assert "job_deadline" in out and "stage 'recheck'" in out
    assert released == [True] and codes == [3]


def test_the_watchdog_thread_prints_progress_then_fires(capsys):
    import time as _t
    import runwatch
    codes = []
    halt = runwatch.start("atlas-recheck", hard_s=1.2, every_s=0.3, exit=codes.append)
    try:
        for _ in range(50):
            if codes:
                break
            _t.sleep(0.1)
    finally:
        halt()
    out = capsys.readouterr().out
    assert codes == [3] and '"progress": "alive"' in out and "job_deadline" in out


def test_sigterm_unwinds_so_the_lock_is_released():
    import atlas_job as job
    import runwatch
    runwatch.reset("atlas-recheck")
    runwatch.stage("recheck")
    with pytest.raises(SystemExit) as err:
        job._terminated(15, None)
    assert "signal 15" in str(err.value) and "recheck" in str(err.value)


def test_gemini_calls_carry_a_timeout(fake_atlas, monkeypatch):
    import types
    import atlas_job as job
    seen = {}

    class Client:
        def __init__(self, **kw):
            seen.update(kw)
    fake = types.ModuleType("google.genai")
    fake.Client = Client
    monkeypatch.setitem(sys.modules, "google.genai", fake)
    if "google" in sys.modules:
        monkeypatch.setattr(sys.modules["google"], "genai", fake, raising=False)
    else:
        pkg = types.ModuleType("google")
        pkg.genai = fake
        monkeypatch.setitem(sys.modules, "google", pkg)
    monkeypatch.setenv("GCP_PROJECT", "p")
    job.GeminiEngine(model="gemini-2.5-flash")._c()
    assert seen["http_options"] == {"timeout": 180000}
