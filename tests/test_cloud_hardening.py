"""Console hardening: heavy work runs as background jobs (one pull and one
test-set run in flight per project, a per-member rate limit, a cap on stored
test-set runs), the platform agent list is cached, the webhook token never
reaches the access log, a webhook call without a recording is retried, and a
scheduled run at the plan limit is skipped with its reason.

Fully offline: provider pulls are the fake vendors of test_cloud_monitor.
"""

from __future__ import annotations

import datetime as dt
import io
import logging
import os
import re
import time

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("sqlalchemy", minversion="2.0")

from sqlalchemy import func, select  # noqa: E402

from hotato.cloud import agents, jobs, simrun, testset  # noqa: E402
from hotato.cloud import db as m  # noqa: E402
from hotato.cloud import simcases as sc  # noqa: E402
from hotato.cloud.app import create_app  # noqa: E402
from hotato.cloud.config import Settings  # noqa: E402
from hotato.cloud.web import TokenRedactFilter, redact_token_query  # noqa: E402
from tests.test_cloud_callpage import event, keep_recording  # noqa: E402
from tests.test_cloud_firstrun import VAPI_END, make_token, save_key, seed_key, stored  # noqa: E402
from tests.test_cloud_monitor import Browser, Recording  # noqa: E402
from tests.test_cloud_scenarios import CUSTOM_CASE  # noqa: E402
from tests.test_monitor import BARGE, DEAD  # noqa: E402

SECRET = "test-secret-test-secret-test-secret"


class Held(jobs.JobRunner):
    """Queues jobs and never runs them, so a job stays in flight."""

    def __init__(self):
        self.submitted = []

    def submit(self, state, job_id, delay=0.0):
        self.submitted.append((job_id, delay))


def make_app(tmp_path, *, vendor=None, runner=None, agent_lister=None, **kw):
    kw.setdefault("allow_signup", True)
    kw.setdefault("private_targets", True)
    app = create_app(Settings.from_env(secret=SECRET, database_url="sqlite://",
                                       artifact_dir=str(tmp_path / "art"), **kw),
                     probe=lambda provider, key: (True, "ok"),
                     executor=simrun.InlineExecutor(),
                     job_runner=runner or jobs.InlineJobRunner())
    if vendor is not None:
        app.state.monitor_lister, app.state.monitor_fetcher = vendor.lister, vendor.fetcher
    if agent_lister is not None:
        app.state.agent_lister = agent_lister
    return app


def user_id(app, email="owner@example.com"):
    with app.state.sessions() as db:
        return db.scalar(select(m.User.id).where(m.User.email == email))


def job_rows(app, pid, kind=None):
    with app.state.sessions() as db:
        q = select(m.Job).where(m.Job.project_id == pid)
        if kind:
            q = q.where(m.Job.kind == kind)
        return list(db.scalars(q.order_by(m.Job.created_at)))


def pinned_owner(app):
    """An owner with one stored call whose barge-in can be pinned."""
    b = Browser(app).signup("owner@example.com")
    tok = make_token(b)
    r = b.c.post(f"/api/v1/projects/{b.pid}/events", json=[event(
        "vapi-500", incidents=[{"type": "barge-in", "severity": "critical", "at_s": 1.99,
                                "detail": "overlap"}])],
                 headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 201, r.text
    keep_recording(app, "vapi-500")
    with app.state.sessions() as db:
        b.call = db.scalar(select(m.Call.id).where(m.Call.call_id == "vapi-500"))
    return b


def pin(b):
    page = f"/p/{b.pid}/calls/{b.call}"
    return b.post(f"{page}/testset", {"expect": "yield", "at_s": "1.99"}, form_page=page)


# --------------------------------------------------------------- pull as a job

def test_pull_returns_at_once_and_a_second_click_shows_the_running_pull(tmp_path):
    v = Recording(tmp_path)
    v.add("c1", time.time() - 600, "asst-1", BARGE)
    held = Held()
    app = make_app(tmp_path, vendor=v, runner=held)
    b = Browser(app).signup("owner@example.com")
    p = f"/p/{b.pid}"
    save_key(b)
    r = b.post(f"{p}/settings/connections/vapi/pull", {"back": "onboarding"},
               form_page=f"{p}/onboarding")
    assert r.status_code == 303
    jid = re.search(r"job=([0-9a-f]+)", r.headers["location"]).group(1)
    assert v.lists == [] and held.submitted == [(jid, 0.0)]       # nothing ran in the request
    page = b.c.get(r.headers["location"]).text
    assert f'data-job="{p}/jobs/{jid}"' in page and "Pulling calls from Vapi" in page
    assert b.c.get(f"{p}/jobs/{jid}").json()["status"] == "queued"
    # a second click (from Settings) opens the same pull; nothing new is queued
    r = b.post(f"{p}/settings/connections/vapi/pull", {"back": "settings"},
               form_page=f"{p}/settings")
    assert r.status_code == 303 and f"job={jid}" in r.headers["location"]
    assert "already=1" in r.headers["location"] and len(held.submitted) == 1
    page = b.c.get(r.headers["location"]).text
    assert "A pull for this project was already running" in page
    assert f'data-job="{p}/jobs/{jid}"' in page
    assert len(job_rows(app, b.pid, jobs.PULL)) == 1
    # the worker runs it; the page now shows what it stored
    assert jobs.execute(app.state, jid) == "done"
    assert jobs.execute(app.state, jid) is None                  # claimed once only
    doc = b.c.get(f"{p}/jobs/{jid}").json()
    assert doc["status"] == "done" and doc["result"]["calls"] == 1
    page = b.c.get(f"{p}/onboarding?provider=vapi&job={jid}").text
    assert "Pulled 1 call from Vapi" in page and "data-job=" not in page
    assert set(stored(app, b.pid)) == {"c1"}
    # with nothing in flight, the next click starts a new pull
    r = b.post(f"{p}/settings/connections/vapi/pull", {}, form_page=f"{p}/onboarding")
    assert f"job={jid}" not in r.headers["location"] and len(held.submitted) == 2


def test_job_status_is_project_scoped_and_a_stopped_worker_frees_the_place(tmp_path):
    held = Held()
    app = make_app(tmp_path, vendor=Recording(tmp_path), runner=held)
    b = Browser(app).signup("owner@example.com")
    save_key(b)
    p = f"/p/{b.pid}"
    r = b.post(f"{p}/settings/connections/vapi/pull", {}, form_page=f"{p}/onboarding")
    jid = re.search(r"job=([0-9a-f]+)", r.headers["location"]).group(1)
    other = Browser(app).signup("other@example.com", org="Other")
    assert other.c.get(f"/p/{other.pid}/jobs/{jid}").status_code == 404
    assert other.c.get(f"{p}/jobs/{jid}").status_code in (403, 404)
    # a worker that died (a restart) leaves the job running; past the bound it fails
    with app.state.sessions() as db:
        job = db.get(m.Job, jid)
        job.status = "running"
        job.started_at = job.beat_at = m.utcnow() - dt.timedelta(seconds=jobs.STALE_RUNNING_S + 5)
        db.commit()
    doc = b.c.get(f"{p}/jobs/{jid}").json()
    assert doc["status"] == "failed" and "restarted" in doc["error"]
    r = b.post(f"{p}/settings/connections/vapi/pull", {}, form_page=f"{p}/onboarding")
    assert f"job={jid}" not in r.headers["location"]
    page = b.c.get(f"{p}/onboarding?provider=vapi&job={jid}").text
    assert "The pull stopped (error)" in page and "restarted" in page


# ----------------------------------------------------------- test set as a job

def test_run_test_set_is_a_job_and_a_second_click_shows_the_running_one(tmp_path):
    held = Held()
    app = make_app(tmp_path, runner=held)
    b = pinned_owner(app)
    p = f"/p/{b.pid}"
    r = pin(b)
    loc = r.headers["location"]
    assert "added=1" in loc and "job=" in loc
    jid = re.search(r"job=([0-9a-f]+)", loc).group(1)
    with app.state.sessions() as db:                             # the pin is kept, no run yet
        assert db.scalar(select(func.count()).select_from(m.TestSetItem)) == 1
        assert db.scalar(select(func.count()).select_from(m.TestRun)) == 0
    page = b.c.get(loc).text
    assert f'data-job="{p}/jobs/{jid}"' in page and "Re-measuring the test set" in page
    r = b.post(f"{p}/testset/run", {}, form_page=f"{p}/testset")
    assert r.status_code == 303 and f"job={jid}" in r.headers["location"]
    assert "already=1" in r.headers["location"] and len(held.submitted) == 1
    page = b.c.get(r.headers["location"]).text
    assert "A test-set run was already in progress" in page
    assert jobs.execute(app.state, jid) == "done"
    doc = b.c.get(f"{p}/jobs/{jid}").json()
    assert (doc["done"], doc["total"]) == (1, 1) and doc["result"]["n_cases"] == 1
    page = b.c.get(f"{p}/testset?job={jid}").text
    assert re.search(r"Run test-set-[0-9T]+-[0-9a-f]+</a>: 0 of 1 pass", page)
    assert "data-job=" not in page


def test_pin_while_a_run_is_in_flight_keeps_the_pin_and_says_so(tmp_path):
    held = Held()
    app = make_app(tmp_path, runner=held)
    b = pinned_owner(app)
    with app.state.sessions() as db:
        job, created = jobs.start(db, b.pid, None, jobs.TESTSET)
        assert created
    r = pin(b)
    loc = r.headers["location"]
    assert "added=1" in loc and f"job={job.id}" in loc and "already+in+progress" in loc
    with app.state.sessions() as db:
        assert db.scalar(select(func.count()).select_from(m.TestSetItem)) == 1


# ------------------------------------------------------------------ rate limit

def test_per_member_rate_limit_answers_with_a_plain_message(tmp_path):
    app = make_app(tmp_path, vendor=Recording(tmp_path))
    b = Browser(app).signup("owner@example.com")
    seed_key(b)
    p = f"/p/{b.pid}"
    uid = user_id(app)
    now = m.utcnow()
    with app.state.sessions() as db:
        for i in range(jobs.RATE_LIMIT):
            db.add(m.Job(project_id=b.pid, kind=jobs.PULL, status="done", created_by=uid,
                         created_at=now - dt.timedelta(seconds=60 * i)))
        db.commit()
    r = b.post(f"{p}/settings/connections/vapi/pull", {"back": "settings"},
               form_page=f"{p}/settings")
    assert r.status_code == 429
    msg = ("You started 6 pulls and test-set runs in the last 10 minutes, the most one "
           "member can start in that time. The next one can start in about 5 minutes.")
    assert msg in r.text
    r = b.post(f"{p}/settings/connections/vapi/pull", {}, form_page=f"{p}/onboarding")
    assert r.status_code == 429 and "You started 6 pulls" in r.text
    assert len(job_rows(app, b.pid, jobs.PULL)) == jobs.RATE_LIMIT  # nothing queued
    # another member of the organisation has a limit of their own
    with app.state.sessions() as db:
        jobs.check_rate(db, "someone-else")
        # jobs older than the window no longer count
        for j in db.scalars(select(m.Job)).all():
            j.created_at -= dt.timedelta(seconds=jobs.RATE_WINDOW_S)
        db.commit()
    r = b.post(f"{p}/settings/connections/vapi/pull", {}, form_page=f"{p}/onboarding")
    assert r.status_code == 303


def test_rate_limit_covers_test_set_runs_and_pins_still_land(tmp_path):
    app = make_app(tmp_path)
    b = pinned_owner(app)
    p = f"/p/{b.pid}"
    uid = user_id(app)
    with app.state.sessions() as db:
        for _ in range(jobs.RATE_LIMIT):
            db.add(m.Job(project_id=b.pid, kind=jobs.TESTSET, status="done", created_by=uid))
        db.commit()
    r = pin(b)
    assert "added=1" in r.headers["location"] and "job=" not in r.headers["location"]
    assert "You started 6 pulls and test-set runs" in b.c.get(r.headers["location"]).text
    r = b.post(f"{p}/testset/run", {}, form_page=f"{p}/testset")
    assert "You started 6 pulls and test-set runs" in b.c.get(r.headers["location"]).text
    with app.state.sessions() as db:
        assert db.scalar(select(func.count()).select_from(m.TestSetItem)) == 1
        assert db.scalar(select(func.count()).select_from(m.TestRun)) == 0


def test_rate_limited_message_counts_minutes():
    assert "about 1 minute." in jobs.RateLimited(6, 10).message
    assert "about 10 minutes." in jobs.RateLimited(6, 600).message


# ----------------------------------------------------------------- run pruning

def test_test_set_keeps_the_newest_runs_and_prunes_older_ones_with_files(tmp_path, monkeypatch):
    monkeypatch.setattr(testset, "KEEP_RUNS", 2)
    app = make_app(tmp_path)
    b = pinned_owner(app)
    p = f"/p/{b.pid}"
    assert "job=" in pin(b).headers["location"]                  # run 1
    with app.state.sessions() as db:
        (first,) = db.scalars(select(m.TestRun.id)).all()
        db.add(m.ReviewItem(project_id=b.pid, source="case", ref_pk="x", run_pk=first))
        db.commit()
    stray = os.path.join(os.path.realpath(app.state.settings.artifact_dir), b.pid, first)
    os.makedirs(stray)
    with open(os.path.join(stray, "note.txt"), "w") as fh:
        fh.write("x")
    for _ in range(2):                                           # runs 2 and 3
        r = b.post(f"{p}/testset/run", {}, form_page=f"{p}/testset")
        assert r.status_code == 303
    with app.state.sessions() as db:
        runs = db.scalars(select(m.TestRun).where(m.TestRun.agent_stack == testset.RUN_STACK)
                          ).all()
        assert len(runs) == 2 and first not in {r_.id for r_ in runs}
        assert db.scalar(select(func.count()).select_from(m.TestCaseRow).where(
            m.TestCaseRow.test_run_pk == first)) == 0
        assert db.scalar(select(func.count()).select_from(m.ReviewItem)) == 0
        last = jobs.latest(db, b.pid, jobs.TESTSET)
        assert last.result["pruned"] == 1                        # run 3 dropped run 1
    assert not os.path.exists(stray)
    assert "The newest 2 runs of the test set are kept" in b.c.get(f"{p}/testset").text


def test_prune_runs_orders_by_start_and_leaves_other_runs(tmp_path):
    app = make_app(tmp_path)
    b = Browser(app).signup("owner@example.com")
    t0 = dt.datetime(2026, 11, 1)
    with app.state.sessions() as db:
        for i in range(5):
            db.add(m.TestRun(project_id=b.pid, run_id=f"test-set-{i}", agent_stack=testset.RUN_STACK,
                             started_at=t0 + dt.timedelta(hours=i), finished_at=t0,
                             agent_id="x", judge_provider="j", judge_model="j", n_cases=0,
                             pass_rate=0.0, n_pass_all=0))
        db.add(m.TestRun(project_id=b.pid, run_id="sim-old", agent_stack="vapi", started_at=t0,
                         finished_at=t0, agent_id="a", judge_provider="j", judge_model="j",
                         n_cases=0, pass_rate=0.0, n_pass_all=0))
        # a pushed run labelled with the test set's stack is not the console's to prune
        db.add(m.TestRun(project_id=b.pid, run_id="pushed-1", agent_stack=testset.RUN_STACK,
                         started_at=t0, finished_at=t0, agent_id="a", judge_provider="j",
                         judge_model="j", n_cases=0, pass_rate=0.0, n_pass_all=0))
        db.commit()
        assert testset.prune_runs(app.state.settings, db, b.pid, keep=3) == 2
        left = sorted(db.scalars(select(m.TestRun.run_id)).all())
    assert left == ["pushed-1", "sim-old", "test-set-2", "test-set-3", "test-set-4"]


# ----------------------------------------------------------- agent list cache

def test_agents_page_reuses_the_cached_agent_list_until_refresh(tmp_path):
    asked = []

    def lister(provider, key):
        asked.append((provider, key))
        return [{"id": "asst-1", "name": "Front desk"}]

    app = make_app(tmp_path, agent_lister=lister)
    b = Browser(app).signup("owner@example.com")
    p = f"/p/{b.pid}"
    save_key(b)
    for _ in range(3):
        assert "Front desk" in b.c.get(f"{p}/agents").text
    assert "Front desk (asst-1)" in b.c.get(f"{p}/onboarding?provider=vapi").text
    assert asked == [("vapi", "vk-1")]                           # one platform call
    page = b.c.get(f"{p}/agents").text
    assert f'action="{p}/agents/refresh"' in page and "kept for 5 minutes" in page
    r = b.post(f"{p}/agents/refresh", {}, form_page=f"{p}/agents")
    assert r.status_code == 303 and r.headers["location"] == f"{p}/agents?refreshed=1"
    assert "Agent lists refreshed" in b.c.get(r.headers["location"]).text
    assert len(asked) == 2
    b.c.get(f"{p}/agents")
    assert len(asked) == 2
    # a replaced key is listed afresh
    save_key(b, key="vk-2")
    b.c.get(f"{p}/agents")
    assert asked[-1] == ("vapi", "vk-2")


def test_agent_list_cache_expires_and_keeps_errors_briefly():
    now = [0.0]
    calls = []

    def base(provider, key):
        calls.append(key)
        if key == "bad":
            raise ValueError("Vapi rejected the key (HTTP 401)")
        return [{"id": "a", "name": "A"}]

    cache = agents.AgentListCache(ttl_s=300, error_ttl_s=60, clock=lambda: now[0])
    cached = cache.lister(base)
    assert cached("vapi", "k") == [{"id": "a", "name": "A"}]
    now[0] = 299
    cached("vapi", "k")
    assert calls == ["k"]
    now[0] = 301
    cached("vapi", "k")
    assert calls == ["k", "k"]
    for _ in range(2):
        with pytest.raises(ValueError, match="rejected"):
            cached("vapi", "bad")
    assert calls.count("bad") == 1
    now[0] = 362
    with pytest.raises(ValueError):
        cached("vapi", "bad")
    assert calls.count("bad") == 2
    assert cache.forget([("vapi", "k"), ("vapi", "none")]) == 1


# ------------------------------------------------------------- webhook token

def test_webhook_token_is_redacted_from_the_access_log_line(tmp_path):
    app = make_app(tmp_path)
    assert app is not None                                       # create_app installs the filter
    buf = io.StringIO()
    handler = logging.StreamHandler(buf)
    handler.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
    access = logging.getLogger("uvicorn.access")
    old_level = access.level
    access.addHandler(handler)
    access.setLevel(logging.INFO)
    try:
        # the call uvicorn's protocol makes for each request
        access.info('%s - "%s %s HTTP/%s" %d', "203.0.113.9:50122", "POST",
                    "/p/abc/ingest/vapi?token=hto_SECRETsecret123&x=1", "1.1", 202)
        access.info("POST /p/abc/ingest/retell?token=hto_inline-secret HTTP/1.1")
    finally:
        access.removeHandler(handler)
        access.setLevel(old_level)
    line = buf.getvalue()
    assert "hto_SECRETsecret123" not in line and "hto_inline-secret" not in line
    assert "/p/abc/ingest/vapi?token=[redacted]&x=1" in line
    assert "/ingest/retell?token=[redacted] HTTP/1.1" in line
    assert sum(isinstance(f, TokenRedactFilter) for f in access.filters) == 1


def test_redact_token_query_values():
    assert redact_token_query("/a?token=abc") == "/a?token=[redacted]"
    assert redact_token_query("/a?x=1&token=abc&y=2") == "/a?x=1&token=[redacted]&y=2"
    assert redact_token_query("/a?mytoken=keep") == "/a?mytoken=keep"
    assert redact_token_query("/a?TOKEN=abc") == "/a?TOKEN=[redacted]"


def test_webhook_url_is_documented_with_the_header_form(tmp_path):
    app = make_app(tmp_path)
    b = Browser(app).signup("owner@example.com")
    save_key(b)
    page = b.c.get(f"/p/{b.pid}/settings").text
    assert f"/p/{b.pid}/ingest/vapi</pre>" in page and 'data-copy="wh-url-vapi"' in page
    assert "Authorization: Bearer YOUR_API_TOKEN" in page
    r = b.c.post(f"/p/{b.pid}/ingest/vapi", json=VAPI_END)
    assert r.status_code == 401 and "Authorization: Bearer" in r.json()["error"]


# ------------------------------------------------------------- webhook retry

def test_webhook_call_without_a_recording_is_retried_then_scored(tmp_path):
    v = Recording(tmp_path)
    v.add("vc-1", 1796040000.0, "asst-1", RuntimeError("recording not ready"))
    app = make_app(tmp_path, vendor=v)                           # a webhook-only project
    b = Browser(app).signup("owner@example.com")
    p = f"/p/{b.pid}"
    tok = make_token(b)
    seed_key(b)
    before = m.utcnow()
    r = b.c.post(f"{p}/ingest/vapi", json=VAPI_END, headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 202 and stored(app, b.pid) == {}
    first, retry = job_rows(app, b.pid, jobs.WEBHOOK)
    assert first.status == "done" and first.result["waiting"] == ["vc-1"]
    assert retry.status == "queued" and retry.attempt == 2
    wait = (retry.run_after - before).total_seconds()
    assert jobs.RETRY_DELAYS_S[0] - 5 <= wait <= jobs.RETRY_DELAYS_S[0] + 30
    assert jobs.run_due(app.state) == 0                          # not due yet
    v.add("vc-1", 1796040000.0, "asst-1", BARGE)                 # the recording is ready
    later = m.utcnow() + dt.timedelta(seconds=jobs.RETRY_DELAYS_S[0] + 1)
    assert jobs.run_due(app.state, now=later) == 1
    rows = stored(app, b.pid)
    assert "barge-in" in rows["vc-1"].incident_types and v.fetches == ["vc-1", "vc-1"]
    assert [j.status for j in job_rows(app, b.pid, jobs.WEBHOOK)] == ["done", "done"]


def test_webhook_retries_are_bounded_and_the_call_is_stored_unscored(tmp_path):
    v = Recording(tmp_path)
    v.add("vc-1", 1796040000.0, "asst-1", RuntimeError("recording not ready"))
    app = make_app(tmp_path, vendor=v)
    b = Browser(app).signup("owner@example.com")
    tok = make_token(b)
    seed_key(b)
    assert b.c.post(f"/p/{b.pid}/ingest/vapi", headers={"Authorization": f"Bearer {tok}"}, json=VAPI_END).status_code == 202
    for _ in range(10):
        if not jobs.run_due(app.state, now=m.utcnow() + dt.timedelta(hours=1)):
            break
    rows = job_rows(app, b.pid, jobs.WEBHOOK)
    assert [j.attempt for j in rows] == [1, 2, 3, 4, 5] and all(j.status == "done" for j in rows)
    assert len(v.fetches) == 5 and sum(jobs.RETRY_DELAYS_S) == 1800
    call = stored(app, b.pid)["vc-1"]
    assert call.score is None                                    # stored, not scored


def test_webhook_call_whose_fetch_raises_is_retried_not_lost(tmp_path, monkeypatch):
    from hotato.cloud import monitoring

    held = Held()
    app = make_app(tmp_path, vendor=Recording(tmp_path), runner=held)
    b = Browser(app).signup("owner@example.com")
    tok = make_token(b)
    save_key(b)
    assert b.c.post(f"/p/{b.pid}/ingest/vapi", headers={"Authorization": f"Bearer {tok}"}, json=VAPI_END).status_code == 202
    (first,) = job_rows(app, b.pid, jobs.WEBHOOK)

    def boom(*a, **kw):
        raise RuntimeError("database went away")

    monkeypatch.setattr(monitoring, "run_now", boom)
    assert jobs.execute(app.state, first.id) == "done"
    done, retry = job_rows(app, b.pid, jobs.WEBHOOK)
    assert "database went away" in done.result["error"]
    assert retry.status == "queued" and retry.attempt == 2


def test_sweep_leaves_just_due_jobs_to_their_own_worker(tmp_path):
    held = Held()
    app = make_app(tmp_path, runner=held)
    b = Browser(app).signup("owner@example.com")
    now = m.utcnow()
    with app.state.sessions() as db:
        fresh = jobs.enqueue(db, b.pid, jobs.WEBHOOK, {})
        orphan = jobs.enqueue(db, b.pid, jobs.WEBHOOK, {}, attempt=2,
                              run_after=now - dt.timedelta(seconds=jobs.SWEEP_GRACE_S + 5))
        orphan.created_at = now - dt.timedelta(seconds=600)
        db.commit()
        fresh_id, orphan_id = fresh.id, orphan.id
    assert jobs.sweep(app.state, now=now) == 1
    assert [j for j, _ in held.submitted] == [orphan_id]
    later = now + dt.timedelta(seconds=jobs.SWEEP_GRACE_S + 1)
    assert jobs.sweep(app.state, now=later) == 2
    assert fresh_id in [j for j, _ in held.submitted]


def test_same_webhook_call_is_queued_once_while_waiting(tmp_path):
    held = Held()
    app = make_app(tmp_path, vendor=Recording(tmp_path), runner=held)
    b = Browser(app).signup("owner@example.com")
    tok = make_token(b)
    save_key(b)
    for _ in range(3):
        r = b.c.post(f"/p/{b.pid}/ingest/vapi", json=VAPI_END,
                     headers={"Authorization": f"Bearer {tok}"})
        assert r.status_code == 202 and r.json()["queued"] is True
    assert len(job_rows(app, b.pid, jobs.WEBHOOK)) == 1


def test_a_monitored_connection_keeps_the_monitor_retry_queue(tmp_path):
    v = Recording(tmp_path)
    v.add("vc-1", 1796040000.0, "asst-1", RuntimeError("recording not ready"))
    app = make_app(tmp_path, vendor=v)
    b = Browser(app).signup("owner@example.com")
    tok = make_token(b)
    seed_key(b)
    with app.state.sessions() as db:
        db.add(m.ProjectMonitor(project_id=b.pid, schedule="hourly", provider="vapi",
                                cursor=99.0, state={}))
        db.commit()
    assert b.c.post(f"/p/{b.pid}/ingest/vapi", headers={"Authorization": f"Bearer {tok}"}, json=VAPI_END).status_code == 202
    (only,) = job_rows(app, b.pid, jobs.WEBHOOK)                 # no retry job of its own
    assert only.result["waiting"] == []
    with app.state.sessions() as db:
        assert db.get(m.ProjectMonitor, b.pid).state["pending"]["vc-1"]["attempts"] == 1


# --------------------------------------------------- scheduled run, plan limit

def _due_schedule(app, pid, uid, now):
    with app.state.sessions() as db:
        spec = sc.spec_from_case(dict(CUSTOM_CASE))
        row = m.Scenario(project_id=pid)
        for k in sc.CASE_KEYS + ("kind", "persona_ref"):
            setattr(row, k, spec[k])
        db.add(row)
        db.add(m.Connection(project_id=pid, provider="retell",
                            secret_enc=app.state.vault.encrypt("k")))
        db.flush()
        db.add(m.ScenarioSchedule(project_id=pid, cadence="hourly", scenario_ids=[row.id],
                                  target={"kind": "retell", "agent_id": "a", "label": "a"},
                                  max_duration_s=60, created_by=uid,
                                  next_run_at=now - dt.timedelta(minutes=1)))
        db.commit()


def test_scheduled_run_at_the_plan_limit_is_skipped_and_listed(tmp_path):
    app = make_app(tmp_path, plans=True)
    b = Browser(app).signup("owner@example.com")
    with app.state.sessions() as db:
        org_id = db.get(m.Project, b.pid).org_id
        bill = db.get(m.OrgBilling, org_id)
        if bill is None:
            db.add(m.OrgBilling(org_id=org_id, external_id="self:x", plan="free"))
        else:
            bill.plan = "free"
        db.add(m.SimUsage(org_id=org_id, project_id=b.pid, run_id="seed", seconds=3600.0))
        db.commit()
    now = m.utcnow()
    _due_schedule(app, b.pid, user_id(app), now)
    with app.state.sessions() as db:
        assert simrun.queue_due_schedules(db, now, settings=app.state.settings) == []
        assert db.scalar(select(func.count()).select_from(m.SimRun)) == 0   # no empty run
        sched = db.get(m.ScenarioSchedule, b.pid)
        assert sched.last_error.startswith("Skipped at the plan limit: the Free plan's 60 "
                                           "simulation minutes this month are used")
        assert sched.next_run_at == now + dt.timedelta(hours=1)  # the next interval stands
        (skip,) = jobs.recent(db, b.pid, jobs.SCHEDULE, "skipped")
        assert skip.error == sched.last_error
    page = b.c.get(f"/p/{b.pid}/tests").text
    assert "Skipped scheduled runs" in page and "Skipped at the plan limit" in page
    # the worker's own path (drain) applies the same test at the next interval
    with app.state.sessions() as db:
        db.get(m.ScenarioSchedule, b.pid).next_run_at = m.utcnow() - dt.timedelta(minutes=1)
        db.commit()
    assert simrun.drain(app.state) == 0
    with app.state.sessions() as db:
        assert len(jobs.recent(db, b.pid, jobs.SCHEDULE, "skipped")) == 2
        assert db.scalar(select(func.count()).select_from(m.SimRun)) == 0


def test_scheduled_run_with_minutes_left_still_queues(tmp_path):
    app = make_app(tmp_path, plans=True)
    b = Browser(app).signup("owner@example.com")
    now = m.utcnow()
    _due_schedule(app, b.pid, user_id(app), now)
    with app.state.sessions() as db:
        assert len(simrun.queue_due_schedules(db, now, settings=app.state.settings)) == 1
        assert jobs.recent(db, b.pid, jobs.SCHEDULE) == []
    assert "Skipped scheduled runs" not in b.c.get(f"/p/{b.pid}/tests").text


def test_run_due_deletes_old_finished_jobs(tmp_path):
    app = make_app(tmp_path)
    b = Browser(app).signup("owner@example.com")
    old = m.utcnow() - dt.timedelta(days=jobs.KEEP_DAYS + 1)
    with app.state.sessions() as db:
        db.add(m.Job(project_id=b.pid, kind=jobs.PULL, status="done", created_at=old))
        db.add(m.Job(project_id=b.pid, kind=jobs.PULL, status="done"))
        db.commit()
    jobs.run_due(app.state)
    assert len(job_rows(app, b.pid)) == 1


def test_dead_call_fixture_is_scorable():
    assert os.path.isfile(DEAD) and os.path.isfile(BARGE)
