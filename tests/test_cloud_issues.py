"""The issues inbox: faults grouped by agent and fault type, computed on read;
state, reopening, filters, honest scored and unscored counts, project scoping,
roles, the schema upgrade of an older database, deletion, and speed. Skips
cleanly without the cloud extra; no network."""

from __future__ import annotations

import datetime as dt
import re

import pytest

for _mod in ("fastapi", "sqlalchemy", "jinja2", "argon2", "cryptography", "httpx", "multipart"):
    pytest.importorskip(_mod)

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine, inspect, select, text  # noqa: E402

from hotato.cloud import db as m  # noqa: E402
from hotato.cloud import issues, jobs, timing  # noqa: E402
from hotato.cloud.app import create_app  # noqa: E402
from hotato.cloud.config import Settings  # noqa: E402

SECRET = "test-secret-test-secret-test-secret"
PW = "correct horse battery"
CSRF_RE = re.compile(r'name="csrf_token" value="([0-9a-f]+)"')
NOW = dt.datetime(2026, 12, 16, 12, 0)


class Browser:
    def __init__(self, app):
        self.app = app
        self.c = TestClient(app, follow_redirects=False)

    def csrf(self, path):
        return CSRF_RE.search(self.c.get(path).text).group(1)

    def post(self, path, data=None, form_page=None):
        data = dict(data or {})
        data.setdefault("csrf_token", self.csrf(form_page or path))
        return self.c.post(path, data=data)


@pytest.fixture()
def app(tmp_path):
    return create_app(Settings.from_env(secret=SECRET, database_url="sqlite://",
                                        allow_signup=True, artifact_dir=str(tmp_path / "art")),
                      job_runner=jobs.InlineJobRunner())


def signup(app, email="alice@example.com", org="Acme"):
    b = Browser(app)
    r = b.post("/signup", {"email": email, "password": PW, "org_name": org}, form_page="/signup")
    assert r.status_code == 303
    b.pid = re.search(r"/p/([0-9a-f]+)/", r.headers["location"]).group(1)
    return b


@pytest.fixture()
def alice(app):
    return signup(app)


def member(app, owner, role="member", email="carol@example.com"):
    p = f"/p/{owner.pid}"
    r = owner.post(f"{p}/settings/invites", {"role": role, "email": email},
                   form_page=f"{p}/settings")
    link = re.search(r"http://testserver(/invite/[A-Za-z0-9_\-]+)", r.text).group(1)
    b = Browser(app)
    assert b.post(link, {"email": email, "password": PW}, form_page=link).status_code == 303
    b.pid = owner.pid
    return b


def call(pid, cid, ts, *, agent="sales", faults=(), unscored=False, stack="vapi",
         err_schema=None, mono=False):
    incs = [{"type": t, "severity": "warning", "at_s": at, "detail": ""} for t, at in faults]
    tl = {"timing_error": {"schema": err_schema or timing.SCHEMA, "reason": "bad audio"}} \
        if unscored else {}
    return m.Call(project_id=pid, call_id=cid, stack=stack, agent_id=agent, ts=ts, started_at=ts,
                  scored_at=ts, duration_s=60.0, incidents=incs, score=None if mono else 0.9, alerts_fired=[],
                  n_incidents=len(incs), incident_types="," + ",".join(t for t, _ in faults) + ",",
                  timeline=tl)


def add(app, *calls):
    with app.state.sessions() as db:
        db.add_all(calls)
        db.commit()


def ago(**kw):
    return m.utcnow() - dt.timedelta(**kw)


def issue_id(app, pid, fault, agent="sales"):
    with app.state.sessions() as db:
        for it in issues.compute(db, pid)["issues"]:
            if it["fault"] == fault and it["agent_id"] == agent:
                return it["key"]
    raise AssertionError("no such issue")


# ---------------------------------------------------------------- grouping

def test_faults_group_by_agent_and_type_and_count_calls_once(app, alice):
    add(app,
        call(alice.pid, "c1", ago(days=3), faults=[("talk-over", 4.2), ("talk-over", 9.0)]),
        call(alice.pid, "c2", ago(days=2), faults=[("talk-over", 7.5), ("dead-air", 12.0)]),
        call(alice.pid, "c3", ago(days=1), agent="support", faults=[("talk-over", 1.0)]),
        call(alice.pid, "c4", ago(hours=5)))   # clean call of "sales"
    with app.state.sessions() as db:
        got = {(i["agent_id"], i["fault"]): i for i in issues.compute(db, alice.pid)["issues"]}
    assert set(got) == {("sales", "talk-over"), ("sales", "dead-air"), ("support", "talk-over")}
    it = got[("sales", "talk-over")]
    assert it["n_calls"] == 2            # two talk-overs in c1 are one call
    assert it["measurable"] == 3 and it["unmeasured"] == 0   # c1, c2, c4 are sales
    assert [c["at_s"] for c in sorted(it["calls"], key=lambda c: c["ts"])] == [4.2, 7.5]
    page = alice.c.get(f"/p/{alice.pid}/issues").text
    assert "The agent talked over the caller" in page and "2 of 3 calls where this can be measured" in page
    assert "Long silence on the call" in page and "1 of 1 call where this can be measured" in page


def test_a_call_that_could_not_be_scored_is_not_clean_and_not_an_issue(app, alice):
    add(app,
        call(alice.pid, "c1", ago(days=1), faults=[("dead-air", 3.0)]),
        call(alice.pid, "c2", ago(days=1), unscored=True, faults=[("dead-air", 5.0)]),
        call(alice.pid, "c3", ago(days=1), unscored=True))
    with app.state.sessions() as db:
        data = issues.compute(db, alice.pid)
    (it,) = data["issues"]
    assert (it["n_calls"], it["measurable"], it["unmeasured"]) == (1, 1, 2)
    assert sum(v.unreadable for v in data["totals"].values()) == 2
    page = alice.c.get(f"/p/{alice.pid}/issues").text
    assert "1 of 1 call where this can be measured" in page
    assert "2 calls could not be read at all" in page


def test_yielded_interruption_and_echo_are_not_faults(app, alice):
    c = call(alice.pid, "c1", ago(days=1), faults=[("echo-suspected", 1.0)])
    c.incidents.append({"type": "barge-in", "severity": "info", "at_s": 2.0,
                        "detail": "agent went silent after 0.4s"})
    add(app, c)
    with app.state.sessions() as db:
        assert issues.compute(db, alice.pid)["issues"] == []


def test_weekly_trend_buckets(app, alice):
    add(app, call(alice.pid, "a", ago(days=1), faults=[("latency-spike", 1.0)]),
        call(alice.pid, "b", ago(days=2), faults=[("latency-spike", 1.0)]),
        call(alice.pid, "c", ago(days=9), faults=[("latency-spike", 1.0)]),
        call(alice.pid, "d", ago(days=200), faults=[("latency-spike", 1.0)]))
    with app.state.sessions() as db:
        (it,) = issues.compute(db, alice.pid)["issues"]
    assert it["weekly"][-1] + it["weekly"][-2] == 3 and it["weekly"][-2] >= 1
    assert sum(it["weekly"]) == 3 and it["n_calls"] == 4   # 200 days ago is outside 8 weeks


# ----------------------------------------------------------- state, reopening

def set_state(b, iid, state, note=""):
    return b.post(f"/p/{b.pid}/issues/{iid}", {"state": state, "note": note},
                  form_page=f"/p/{b.pid}/issues/{iid}")


def test_state_note_who_and_when(app, alice):
    add(app, call(alice.pid, "c1", ago(days=1), faults=[("talk-over", 2.0)]))
    iid = issue_id(app, alice.pid, "talk-over")
    r = set_state(alice, iid, "acknowledged", "Looking at the voice setting <b>x</b>")
    assert r.status_code == 303
    page = alice.c.get(f"/p/{alice.pid}/issues/{iid}").text
    assert "acknowledged by alice@example.com" in page
    assert "&lt;b&gt;x&lt;/b&gt;" in page and "<b>x</b>" not in page
    assert alice.c.get(f"/p/{alice.pid}/issues?state=acknowledged").text.count(f"/issues/{iid}") >= 1
    assert f"/issues/{iid}" not in alice.c.get(f"/p/{alice.pid}/issues?state=open").text
    assert set_state(alice, iid, "bogus").status_code == 400


def test_resolved_reopens_only_for_a_later_call(app, alice):
    add(app, call(alice.pid, "old", ago(days=3), faults=[("dead-air", 2.0)]))
    iid = issue_id(app, alice.pid, "dead-air")
    set_state(alice, iid, "resolved")
    with app.state.sessions() as db:
        (it,) = issues.compute(db, alice.pid)["issues"]
    assert it["state"] == "resolved" and not it["reopened"]
    assert "Opened again" not in alice.c.get(f"/p/{alice.pid}/issues").text
    # a call that started before the resolution arrives late: stays resolved
    add(app, call(alice.pid, "late-old", ago(days=2), faults=[("dead-air", 2.0)]))
    with app.state.sessions() as db:
        assert issues.compute(db, alice.pid)["issues"][0]["state"] == "resolved"
    # a call that started after it: open again, and it says so
    add(app, call(alice.pid, "new", m.utcnow() + dt.timedelta(seconds=5),
                  faults=[("dead-air", 2.0)]))
    with app.state.sessions() as db:
        (it,) = issues.compute(db, alice.pid)["issues"]
    assert it["state"] == "open" and it["reopened"] and it["stored_state"] == "resolved"
    page = alice.c.get(f"/p/{alice.pid}/issues").text
    assert "Opened again" in page
    assert f"/issues/{iid}" in alice.c.get(f"/p/{alice.pid}/issues?state=open").text
    assert "It was resolved, then the fault showed up" in alice.c.get(
        f"/p/{alice.pid}/issues/{iid}").text


# ---------------------------------------------------------------- filters

def test_filters_sort_and_empty_states(app, alice):
    pid = alice.pid
    assert "No calls yet" in alice.c.get(f"/p/{pid}/issues").text
    add(app, call(pid, "ok", ago(days=1)))
    assert "No faults found" in alice.c.get(f"/p/{pid}/issues").text
    add(app,
        call(pid, "a1", ago(days=20), agent="sales", faults=[("talk-over", 1.0)]),
        call(pid, "a2", ago(days=19), agent="sales", faults=[("talk-over", 1.0)]),
        call(pid, "b1", ago(days=1), agent="support", faults=[("latency-spike", 1.0)]))
    body = alice.c.get(f"/p/{pid}/issues").text
    assert body.index("talked over the caller</a>") < body.index("Silence of 2 to 5 s on the call</a>")  # more calls first
    body = alice.c.get(f"/p/{pid}/issues?sort=recent").text
    assert body.index("Silence of 2 to 5 s on the call</a>") < body.index("talked over the caller</a>")
    only = alice.c.get(f"/p/{pid}/issues?agent=a:support").text
    assert "Silence of 2 to 5 s on the call" in only and "talked over the caller</a>" not in only
    only = alice.c.get(f"/p/{pid}/issues?fault=talk-over").text
    assert "talked over the caller</a>" in only and "Silence of 2 to 5 s on the call</a>" not in only
    since = (m.utcnow() - dt.timedelta(days=5)).strftime("%Y-%m-%d")
    only = alice.c.get(f"/p/{pid}/issues?since={since}").text
    assert "Silence of 2 to 5 s on the call</a>" in only and "talked over the caller</a>" not in only
    assert "No issues match these filters" in alice.c.get(
        f"/p/{pid}/issues?fault=dead-air").text
    assert "It was ignored" in alice.c.get(f"/p/{pid}/issues?since=yesterday").text


def test_agent_names_are_escaped(app, alice):
    add(app, call(alice.pid, "c1", ago(days=1), agent="<script>alert(1)</script>",
                  faults=[("talk-over", 1.0)]))
    page = alice.c.get(f"/p/{alice.pid}/issues").text
    assert "<script>alert(1)" not in page and "&lt;script&gt;" in page


# ------------------------------------------------- scoping, roles, csrf, audit

def test_another_projects_member_cannot_see_or_change_an_issue(app, alice):
    add(app, call(alice.pid, "c1", ago(days=1), faults=[("talk-over", 1.0)]))
    iid = issue_id(app, alice.pid, "talk-over")
    eve = signup(app, "eve@example.com", "Other")
    assert eve.c.get(f"/p/{alice.pid}/issues").status_code == 404
    assert eve.c.get(f"/p/{alice.pid}/issues/{iid}").status_code == 404
    r = eve.c.post(f"/p/{alice.pid}/issues/{iid}", data={
        "state": "resolved", "csrf_token": eve.csrf(f"/p/{eve.pid}/issues")})
    assert r.status_code == 404
    # her own project has no such issue even with the same id
    assert eve.c.get(f"/p/{eve.pid}/issues/{iid}").status_code == 404
    assert eve.c.post(f"/p/{eve.pid}/issues/{iid}", data={
        "state": "resolved", "csrf_token": eve.csrf(f"/p/{eve.pid}/issues")}).status_code == 404
    with app.state.sessions() as db:
        assert db.scalars(select(issues.IssueState)).all() == []


def test_a_viewer_reads_but_cannot_change_state(app, alice):
    add(app, call(alice.pid, "c1", ago(days=1), faults=[("talk-over", 1.0)]))
    iid = issue_id(app, alice.pid, "talk-over")
    vic = member(app, alice, role="viewer", email="vic@example.com")
    page = vic.c.get(f"/p/{alice.pid}/issues/{iid}")
    assert page.status_code == 200 and 'name="state"' not in page.text
    assert vic.c.get(f"/p/{alice.pid}/issues").status_code == 200
    assert set_state(vic, iid, "resolved").status_code == 403
    with app.state.sessions() as db:
        assert db.scalars(select(issues.IssueState)).all() == []
    mem = member(app, alice, role="member", email="mo@example.com")
    assert set_state(mem, iid, "acknowledged").status_code == 303


def test_login_and_csrf_are_required_and_the_change_is_audited(app, alice):
    add(app, call(alice.pid, "c1", ago(days=1), faults=[("talk-over", 1.0)]))
    iid = issue_id(app, alice.pid, "talk-over")
    anon = TestClient(app, follow_redirects=False)
    assert anon.get(f"/p/{alice.pid}/issues").status_code == 303
    assert anon.post(f"/p/{alice.pid}/issues/{iid}", data={"state": "resolved"}).status_code in (
        303, 403)
    assert alice.c.post(f"/p/{alice.pid}/issues/{iid}", data={"state": "resolved"}).status_code == 403
    with app.state.sessions() as db:
        assert db.scalars(select(issues.IssueState)).all() == []
        before = db.query(m.AuditEvent).count()
    assert set_state(alice, iid, "resolved").status_code == 303
    with app.state.sessions() as db:
        new = db.query(m.AuditEvent).order_by(m.AuditEvent.seq).all()[before:]
        mine = [a for a in new if a.action.startswith("issues.")]
        print([(a.action, a.target) for a in new])
        assert len(mine) == 1 and mine[0].target["issue_id"] == iid


# ------------------------------------------------ upgrade and deletion

def test_an_older_database_gains_the_table_and_keeps_its_data(tmp_path):
    url = f"sqlite:///{tmp_path / 'old.db'}"
    eng = create_engine(url)
    tables = [t for t in m.Base.metadata.sorted_tables if t.name != "issue_states"]
    m.Base.metadata.create_all(eng, tables=tables)
    with eng.begin() as c:
        c.execute(text("INSERT INTO users (id, email, pw_hash, created_at, failed_logins) VALUES "
                       "('u1', 'old@example.com', 'x', '2026-01-01', 0)"))
    assert "issue_states" not in inspect(eng).get_table_names()
    m.ensure_schema(eng)
    m.ensure_schema(eng)   # twice: nothing changes
    assert "issue_states" in inspect(eng).get_table_names()
    with eng.connect() as c:
        assert c.execute(text("SELECT email FROM users")).scalar() == "old@example.com"


def test_deleting_a_call_or_project_leaves_nothing_broken(app, alice):
    add(app, call(alice.pid, "c1", ago(days=1), faults=[("talk-over", 1.0)]),
        call(alice.pid, "c2", ago(days=1), faults=[("talk-over", 1.0)]))
    iid = issue_id(app, alice.pid, "talk-over")
    set_state(alice, iid, "acknowledged")
    with app.state.sessions() as db:
        db.delete(db.scalar(select(m.Call).where(m.Call.call_id == "c1")))
        db.commit()
    assert "1 of 1 call where this can be measured" in alice.c.get(f"/p/{alice.pid}/issues").text
    with app.state.sessions() as db:
        db.delete(db.scalar(select(m.Call).where(m.Call.call_id == "c2")))
        db.commit()
    assert alice.c.get(f"/p/{alice.pid}/issues").status_code == 200
    assert alice.c.get(f"/p/{alice.pid}/issues/{iid}").status_code == 404
    with app.state.sessions() as db:
        db.delete(db.get(m.Project, alice.pid))
        db.commit()
        assert db.scalars(select(issues.IssueState)).all() == []   # cascade


# --------------------------------------------------------------- speed

def bounded_compute(db, pid, calls, faults, monkeypatch):
    # A single totals pass and a single fault pass across ALL agents. Count
    # both queries and judgments so neither N+1 nor repeated row work hides.
    from sqlalchemy import event

    from hotato.cloud import counting

    queries = []
    judgments = 0
    judge = counting.judge

    def counted(call):
        nonlocal judgments
        judgments += 1
        return judge(call)

    def record(*args):
        queries.append(args[2])

    conn = db.connection()
    with monkeypatch.context() as patch:
        patch.setattr(counting, "judge", counted)
        event.listen(conn, "before_cursor_execute", record)
        try:
            data = issues.compute(db, pid)
        finally:
            event.remove(conn, "before_cursor_execute", record)
    # Two scans plus the issue states (there are no owners to look up).
    assert len(queries) <= 3, queries
    assert judgments == calls + faults
    assert sum(t.calls for t in data["totals"].values()) == calls
    return data


def test_five_thousand_calls_compute_fast(app, alice, monkeypatch):
    rows = []
    for i in range(5000):
        faults = [("talk-over", 1.0)] if i % 3 == 0 else [("latency-spike", 2.0)] if i % 7 == 0 else []
        rows.append(call(alice.pid, f"g{i}", ago(minutes=i * 40), agent=f"agent-{i % 12}",
                         faults=faults, unscored=(i % 50 == 0)))
    faults = sum(c.n_incidents > 0 for c in rows)
    add(app, *rows)
    with app.state.sessions() as db:
        data = bounded_compute(db, alice.pid, len(rows), faults, monkeypatch)
    assert len(data["issues"]) >= 12
    assert alice.c.get(f"/p/{alice.pid}/issues").status_code == 200


# ------------------------------------------------------------ follow-up fixes

def test_the_not_scored_note_follows_the_agent_filter(app, alice):
    add(app, call(alice.pid, "a", ago(days=1), agent="sales", faults=[("talk-over", 1.0)]),
        call(alice.pid, "b", ago(days=1), agent="support", unscored=True))
    assert "could not be read at all" in alice.c.get(f"/p/{alice.pid}/issues").text
    assert "could not be read at all" not in alice.c.get(f"/p/{alice.pid}/issues?agent=a:sales").text


def test_a_refused_state_change_keeps_the_typed_note(app, alice):
    add(app, call(alice.pid, "a", ago(days=1), faults=[("talk-over", 1.0)]))
    iid = issue_id(app, alice.pid, "talk-over")
    r = set_state(alice, iid, "bogus", "keep this words")
    assert r.status_code == 400 and "keep this words" in r.text


def test_an_error_of_an_older_schema_is_not_unscored(app, alice):
    add(app, call(alice.pid, "a", ago(days=1), faults=[("talk-over", 1.0)]),
        call(alice.pid, "old", ago(days=1), unscored=True, err_schema="0"),
        call(alice.pid, "new", ago(days=1), unscored=True))
    with app.state.sessions() as db:
        (it,) = issues.compute(db, alice.pid)["issues"]
    assert (it["measurable"], it["unmeasured"]) == (2, 1)


def test_an_agent_called_dash_stays_apart_from_calls_without_an_agent(app, alice):
    add(app, call(alice.pid, "a", ago(days=1), agent="-", faults=[("talk-over", 1.0)]),
        call(alice.pid, "b", ago(days=1), agent=None, faults=[("talk-over", 1.0)]))
    with app.state.sessions() as db:
        got = issues.compute(db, alice.pid)["issues"]
    assert len(got) == 2 and sorted(i["n_calls"] for i in got) == [1, 1]
    assert {i["measurable"] for i in got} == {1}


def test_reseeding_the_demo_clears_issue_states(app, alice):
    from hotato.cloud import demoseed
    with app.state.sessions() as db:
        db.add(issues.IssueState(project_id=alice.pid, issue_key="k", state="resolved"))
        db.commit()
        demoseed._clear(db, alice.pid)
        db.commit()
        assert db.scalars(select(issues.IssueState)).all() == []


def test_the_table_stacks_on_a_phone_with_labels_and_no_swipe_note(app, alice):
    from hotato.cloud.style import APP_CSS
    assert "table.stacked td[data-label]::before" in APP_CSS
    add(app, call(alice.pid, "a", ago(days=1), faults=[("talk-over", 1.0)]))
    page = alice.c.get(f"/p/{alice.pid}/issues").text
    assert '<table class="stacked">' in page and "Swipe" not in page
    for label in ("Issue", "State", "Calls affected", "First seen", "Last seen",
                  "Last 8 weeks", "Calls"):
        assert f'data-label="{label}"' in page


def test_the_trend_reads_the_same_in_every_row(app, alice):
    add(app, call(alice.pid, "a", ago(days=1), faults=[("talk-over", 1.0)]),
        call(alice.pid, "b", ago(days=1), agent="x", faults=[("dead-air", 1.0)]),
        call(alice.pid, "c", ago(days=9), agent="x", faults=[("dead-air", 1.0)]))
    page = alice.c.get(f"/p/{alice.pid}/issues").text
    assert "this period" not in page
    assert len(re.findall(r"\d+ this week, \d+ last week", page)) == 2
    assert 'class="card filters top"' in page


def _seen(page):
    return re.search(r'name="seen" value="([^"]+)"', page).group(1)


def test_a_save_on_top_of_a_newer_one_is_refused_and_both_are_shown(app, alice):
    add(app, call(alice.pid, "c1", ago(days=1), faults=[("talk-over", 1.0)]))
    url = f"/p/{alice.pid}/issues/{issue_id(app, alice.pid, 'talk-over')}"
    first = _seen(alice.c.get(url).text)
    assert first == issues.NEVER_SET
    ok = alice.post(url, dict(state="acknowledged", note="mine: raised with the vendor", seen=first))
    assert ok.status_code == 303
    for stale in (first, "2020-01-01T00:00:00", "nonsense"):
        r = alice.post(url, dict(state="resolved", note="other text", seen=stale))
        assert r.status_code == 409
        assert "mine: raised with the vendor" in r.text and "other text" in r.text
    with app.state.sessions() as db:
        row = db.scalar(select(issues.IssueState))
        assert (row.state, row.note) == ("acknowledged", "mine: raised with the vendor")
    # the form that came back carries the newer version, so saving again replaces it
    assert alice.post(url, dict(state="resolved", note="other text", seen=_seen(r.text))).status_code == 303
    with app.state.sessions() as db:
        assert db.scalar(select(issues.IssueState)).state == "resolved"


def test_two_first_saves_at_once_never_fail_with_a_server_error(app, alice):
    add(app, call(alice.pid, "c1", ago(days=1), faults=[("talk-over", 1.0)]))
    key = issue_id(app, alice.pid, "talk-over")
    vals = dict(state="resolved", note="ours", updated_by=None, updated_at=m.utcnow())
    theirs = dict(state="open", note="theirs", updated_by=None, updated_at=m.utcnow())
    with app.state.sessions() as db:
        real_add, landed = db.add, []

        def add_late(row):              # the other person's first save lands just before ours
            if not landed:
                landed.append(1)
                db.rollback()
                with app.state.sessions() as other:
                    assert issues._store(other, alice.pid, key, issues.NEVER_SET, theirs)
            real_add(row)

        db.add = add_late
        assert issues._store(db, alice.pid, key, None, vals)   # no version given: last save wins
    with app.state.sessions() as db:
        assert issues._store(db, alice.pid, key, issues.NEVER_SET, theirs) is False
        assert [r.note for r in db.scalars(select(issues.IssueState))] == ["ours"]
