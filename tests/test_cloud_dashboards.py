"""Dashboards: widgets over the calls' figures, built by the team. The figure of
each point and row, the change since the period before, the calls behind every
link (the calls list holds exactly that many), roles, the first page, one shared
read of the calls, and speed. Skips cleanly without the cloud extra; no network."""

from __future__ import annotations

import datetime as dt
import html
import os
import re

import pytest

for _mod in ("fastapi", "sqlalchemy", "jinja2", "argon2", "cryptography", "httpx", "multipart"):
    pytest.importorskip(_mod)

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import inspect, select  # noqa: E402

from hotato.cloud import dashboards, jobs, timing  # noqa: E402
from hotato.cloud import db as m  # noqa: E402
from hotato.cloud.app import create_app  # noqa: E402
from hotato.cloud.config import Settings  # noqa: E402

SECRET = "test-secret-test-secret-test-secret"
PW = "correct horse battery"
CSRF_RE = re.compile(r'name="csrf_token" value="([0-9a-f]+)"')
TODAY = m.utcnow().replace(hour=12, minute=0, second=0, microsecond=0)


class Browser:
    def __init__(self, app):
        self.c = TestClient(app, follow_redirects=False)

    def post(self, path, data=None, form_page=None):
        data = dict(data or {})
        data.setdefault("csrf_token", CSRF_RE.search(self.c.get(form_page or path).text).group(1))
        return self.c.post(path, data=data)

    def get(self, path):
        return self.c.get(path)


@pytest.fixture()
def app(tmp_path):
    return create_app(Settings.from_env(secret=SECRET, database_url="sqlite://", allow_signup=True,
                                        artifact_dir=str(tmp_path / "art")),
                      job_runner=jobs.InlineJobRunner())


def signup(app, email="alice@example.com"):
    b = Browser(app)
    r = b.post("/signup", {"email": email, "password": PW, "org_name": "Acme"}, form_page="/signup")
    assert r.status_code == 303
    b.pid = re.search(r"/p/([0-9a-f]+)/", r.headers["location"]).group(1)
    return b


@pytest.fixture()
def alice(app):
    return signup(app)


def invited(app, owner, role, email):
    p = f"/p/{owner.pid}"
    r = owner.post(f"{p}/settings/invites", {"role": role, "email": email},
                   form_page=f"{p}/settings")
    link = re.search(r"http://testserver(/invite/[A-Za-z0-9_\-]+)", r.text).group(1)
    b = Browser(app)
    assert b.post(link, {"email": email, "password": PW}, form_page=link).status_code == 303
    b.pid = owner.pid
    return b


def call(pid, cid, ts, *, agent="sales", reply=None, talk=None, missed=0, mono=False):
    """A stored call whose timing block says exactly: one reply of ``reply`` s,
    ``talk`` s of talk-over (None on a mono recording), ``missed`` missed interruptions."""
    incs = []
    if talk:
        incs.append({"type": "talk-over", "severity": "warning", "at_s": 5.0, "size_s": talk,
                     "detail": f"overlap={talk}s"})
    for k in range(missed):
        incs.append({"type": "barge-in", "severity": "critical", "at_s": 10.0 + k, "size_s": 2.0,
                     "detail": "barge-in"})
    block = timing.build(incidents=incs, duration_s=60.0,
                         replies=None if reply is None else [{"end_s": 1.0, "onset_s": 1.0 + reply,
                                                              "reply_s": reply}],
                         mode="mono" if mono else "stereo", source="recording")
    return m.Call(project_id=pid, call_id=cid, stack="vapi", agent_id=agent, ts=ts, started_at=ts,
                  scored_at=ts, duration_s=60.0, incidents=incs, score=0.9, alerts_fired=[],
                  n_incidents=len(incs), incident_types="," + ",".join(i["type"] for i in incs) + ",",
                  timeline={"timing": block})


def add(app, *calls):
    with app.state.sessions() as db:
        db.add_all(calls)
        db.commit()


def day(n):
    return TODAY - dt.timedelta(days=n)


def make(b, name="Board", starter=False):
    r = b.post(f"/p/{b.pid}/dashboards", {"name": name, **({"starter": "1"} if starter else {})},
               form_page=f"/p/{b.pid}/dashboards")
    assert r.status_code == 303, r.text
    return r.headers["location"].split("?")[0].rsplit("/", 1)[1]


WIDGET = {"title": "", "kind": "series", "figure": "reply_p50_s", "stat": "median", "fault": "talk-over",
          "agent": "", "period": "7", "group": "day", "compare": "1", "limit": "", "width": "2"}


def add_widget(b, did, page=None, **kw):
    path = f"/p/{b.pid}/dashboards/{did}/widgets"
    return b.post(path, {**WIDGET, **kw}, form_page=page or f"{path}/new")


def widgets(app, did):
    with app.state.sessions() as db:
        return [(w.id, w.width, dict(w.config)) for w in dashboards.widgets_of(db, did)]


def total_of(b, link):
    """The number the calls list shows for a link of a dashboard."""
    r = b.get(html.unescape(link))
    assert r.status_code == 200
    return int(re.search(r"(\d+) calls? match", r.text).group(1))


def links_of(text):
    return [html.unescape(h) for h in re.findall(r'href="(/p/[0-9a-f]+/calls\?[^"]+)"', text)]


def link_counts(text):
    """(link, the number its own text says) for the links with a count in their words."""
    out = []
    for h, t in re.findall(r'<a href="(/p/[0-9a-f]+/calls\?[^"]+)"[^>]*>(?:Open the )?(\d+) calls?</a>', text):
        out.append((html.unescape(h), int(t)))
    return out


# ------------------------------------------------------------- the figures

def test_statistics_come_from_the_engines_percentile():
    vals = [1.0, 2.0, 3.0, 4.0, 10.0]
    assert dashboards.statistic(vals, "median", 0)[0] == timing._percentile(vals, 0.5) == 3.0
    assert dashboards.statistic(vals, "p95", 0)[0] == timing._percentile(vals, 0.95)
    assert dashboards.statistic(vals, "mean", 0)[0] == 4.0
    assert dashboards.statistic(vals, "max", 0)[0] == 10.0
    assert dashboards.statistic(vals, "count", 2.0) == (3.0, 3)
    assert dashboards.statistic(vals, "share", 2.0)[0] == 0.6
    assert dashboards.statistic([], "median", 0) == (None, 0)     # not measured, never 0


def test_figures_are_the_calls_list_metric_columns():
    from hotato.cloud import callview
    assert set(dashboards.COLS) == {k for k, _l, _g in dashboards.queries.TIMING_COLUMNS}
    for k in dashboards.COLS:
        assert callview.metric_filter(k, ">", "0") is not None   # the list filters on each


def test_a_widget_shows_the_figure_and_the_calls_it_rests_on(app, alice):
    add(app, *[call(alice.pid, f"c{i}", day(1), reply=1.0 + i) for i in range(12)])   # 1..12 s
    did = make(alice)
    assert add_widget(alice, did, kind="single", stat="median").status_code == 303
    text = alice.get(f"/p/{alice.pid}/dashboards/{did}").text
    assert "6.50 s" in text and "12 calls" in text


def test_a_figure_nobody_measured_reads_not_measured(app, alice):
    add(app, *[call(alice.pid, f"c{i}", day(1), mono=True) for i in range(12)])
    did = make(alice)
    add_widget(alice, did, kind="single", figure="talk_over_s", stat="mean")
    text = alice.get(f"/p/{alice.pid}/dashboards/{did}").text
    assert "not measured" in text
    assert "0.00 s" not in text


def test_too_few_calls_is_said_and_there_is_no_comparison(app, alice):
    add(app, *[call(alice.pid, f"n{i}", day(1), reply=2.0) for i in range(12)],
        *[call(alice.pid, f"o{i}", day(9), reply=1.0) for i in range(3)])
    did = make(alice)
    add_widget(alice, did, kind="single", stat="median", period="7")
    text = alice.get(f"/p/{alice.pid}/dashboards/{did}").text
    assert "Too few calls to compare: 12 now, 3 before" in text
    assert "(too few to rely on)" in text


def test_the_change_since_the_period_before(app, alice):
    add(app, *[call(alice.pid, f"n{i}", day(1), reply=2.0) for i in range(12)],
        *[call(alice.pid, f"o{i}", day(9), reply=1.0) for i in range(12)])
    did = make(alice)
    add_widget(alice, did, kind="single", stat="median", period="7")
    text = alice.get(f"/p/{alice.pid}/dashboards/{did}").text
    assert "Up 1.00 s (100%)" in text and "Before (" in text and "1.00 s" in text


def test_a_fault_count_and_its_link(app, alice):
    add(app, *[call(alice.pid, f"m{i}", day(1), missed=1) for i in range(4)],
        *[call(alice.pid, f"k{i}", day(1)) for i in range(8)], call(alice.pid, "mono", day(1), mono=True))
    did = make(alice)
    add_widget(alice, did, kind="fault", fault="missed-interruption", period="7", compare="")
    text = alice.get(f"/p/{alice.pid}/dashboards/{did}").text
    assert "4 of 12 calls where this can be measured" in text
    [(link, n)] = link_counts(text)
    assert n == 4 == total_of(alice, link)


# ----------------------------------------------- the calls behind every link

def test_every_link_opens_exactly_that_many_calls(app, alice):
    rows = []
    for d in range(0, 14):
        for i in range(3):
            rows.append(call(alice.pid, f"s{d}-{i}", day(d), agent="sales", reply=1.0 + d / 4,
                             missed=(d % 3 == 0), talk=(0.5 if i == 0 else None)))
        rows.append(call(alice.pid, f"t{d}", day(d), agent="support", reply=3.0, mono=(d % 2 == 0)))
    add(app, *rows)
    did = make(alice)
    for kw in (dict(kind="series", stat="median"), dict(kind="series", stat="share", figure="reply_p95_s"),
               dict(kind="series", stat="count", figure="talk_over_s", group="week", period="14"),
               dict(kind="single", stat="max", figure="reply_p50_s", agent="sales"),
               dict(kind="agents", stat="mean", figure="reply_p50_s", period="14"),
               dict(kind="agents", stat="share", figure="missed_interruption_count", period="14"),
               dict(kind="fault", fault="talk-over"), dict(kind="fault", fault="slow-reply", agent="support"),
               dict(kind="single", stat="count", figure="reply_p50_s", limit="2.5")):
        assert add_widget(alice, did, **kw).status_code == 303, kw
    text = alice.get(f"/p/{alice.pid}/dashboards/{did}").text
    seen = link_counts(text)
    assert len(seen) > 15
    for link, n in seen:
        assert total_of(alice, link) == n, link
    # a chart's points open the same calls as the rows of its table
    chart = {html.unescape(h) for h in re.findall(r'<a href="([^"]+)" aria-label', text)}
    assert chart and chart <= {h for h, _n in seen}


# ----------------------------------------------------------------- the page

def test_the_starter_dashboard_and_its_charts(app, alice):
    add(app, *[call(alice.pid, f"c{d}-{i}", day(d), reply=1.0 + d / 10) for d in range(40) for i in range(2)])
    did = make(alice, "Voice", starter=True)
    ws = widgets(app, did)
    assert [c["title"] for _i, _w, c in ws] == ["Reply time P50", "Long silences", "Reply time P95",
                                                "Calls with a missed interruption", "Talk-over per call"]
    text = alice.get(f"/p/{alice.pid}/dashboards/{did}").text
    assert text.count("<svg") >= 3 and 'role="img"' in text
    assert "Table of these figures" in text            # a table of the same figures
    assert 'stroke-dasharray="6 3"' in text            # the period before differs by shape, not colour only
    only = alice.get(f"/p/{alice.pid}/dashboards/{did}?view=tables").text
    assert "<svg" not in only and "<details open>" in only


def test_a_period_before_with_no_calls_is_said_once_and_not_drawn(app, alice):
    add(app, *[call(alice.pid, f"c{d}", day(d), reply=1.0) for d in range(12)])
    text = alice.get(f"/p/{alice.pid}/dashboards/{make(alice, 'New', starter=True)}").text
    assert text.count("No calls in the period before (") == 5       # once for each widget
    assert 'stroke-dasharray="6 3"' not in text and "Period before" not in text
    assert "not measured, not measured" not in text


def test_widgets_are_added_edited_ordered_and_removed(app, alice):
    did = make(alice)
    add_widget(alice, did, title="First")
    add_widget(alice, did, title="Second", kind="agents")
    (a, _wa, _ca), (b, _wb, _cb) = widgets(app, did)
    p = f"/p/{alice.pid}/dashboards/{did}/widgets"
    alice.post(f"{p}/{b}/move", {"direction": "up"}, form_page=f"/p/{alice.pid}/dashboards/{did}")
    assert [c["title"] for _i, _w, c in widgets(app, did)] == ["Second", "First"]
    alice.post(f"{p}/{a}/width", {"change": "wider"}, form_page=f"/p/{alice.pid}/dashboards/{did}")
    assert dict((i, w) for i, w, _c in widgets(app, did))[a] == 3
    assert alice.post(f"{p}/{a}", {**WIDGET, "title": "Renamed", "stat": "p95"},
                      form_page=f"{p}/{a}/edit").status_code == 303
    assert [c for i, _w, c in widgets(app, did) if i == a][0]["title"] == "Renamed"
    assert alice.get(f"{p}/{a}/edit").status_code == 200
    alice.post(f"{p}/{b}/delete", form_page=f"/p/{alice.pid}/dashboards/{did}")
    assert len(widgets(app, did)) == 1


def test_a_bad_widget_form_is_refused_with_words(app, alice):
    did = make(alice)
    r = add_widget(alice, did, figure="nonsense")
    assert r.status_code == 400 and "Pick a figure from the list." in r.text
    r = add_widget(alice, did, stat="count", limit="abc")
    assert r.status_code == 400 and "The limit is a number." in r.text
    assert widgets(app, did) == []


def test_dashboards_are_ordered_named_once_and_removed(app, alice):
    one, two = make(alice, "One"), make(alice, "Two")
    r = alice.post(f"/p/{alice.pid}/dashboards", {"name": "one"}, form_page=f"/p/{alice.pid}/dashboards")
    assert r.status_code == 400 and "exists" in r.text
    alice.post(f"/p/{alice.pid}/dashboards/{two}/move", {"direction": "up"}, form_page=f"/p/{alice.pid}/dashboards")
    with app.state.sessions() as db:
        assert [d.name for d in dashboards.dashboards_of(db, alice.pid)] == ["Two", "One"]
    alice.post(f"/p/{alice.pid}/dashboards/{one}/delete", form_page=f"/p/{alice.pid}/dashboards")
    assert alice.get(f"/p/{alice.pid}/dashboards/{one}").status_code == 404


# ------------------------------------------------------- roles and the home

def test_viewers_read_and_cannot_change(app, alice):
    did = make(alice, starter=True)
    viewer = invited(app, alice, "viewer", "vera@example.com")
    page = viewer.get(f"/p/{alice.pid}/dashboards/{did}")
    assert page.status_code == 200 and "Reply time P50" in page.text
    assert "Add a widget" not in page.text and "/delete" not in page.text
    p = f"/p/{alice.pid}/dashboards"
    assert viewer.get(f"{p}/{did}/widgets/new").status_code == 403
    assert add_widget(viewer, did, page=f"{p}/{did}").status_code == 403
    assert viewer.post(p, {"name": "Mine"}, form_page=f"{p}/{did}").status_code == 403
    assert viewer.post(f"{p}/{did}/delete", form_page=f"{p}/{did}").status_code == 403


def test_a_member_changes_widgets_but_only_an_owner_sets_the_first_page(app, alice):
    did = make(alice)
    member = invited(app, alice, "member", "carol@example.com")
    assert add_widget(member, did, title="Mine").status_code == 303
    p = f"/p/{alice.pid}/dashboards/{did}"
    assert member.post(f"{p}/home", {"on": "1"}, form_page=p).status_code == 403
    assert alice.post(f"{p}/home", {"on": "1"}, form_page=p).status_code == 303
    r = member.get(f"/p/{alice.pid}/")
    assert r.status_code == 303 and r.headers["location"] == p        # everyone lands on it
    assert member.get(f"/p/{alice.pid}/?overview=1").status_code == 200
    alice.post(f"{p}/home", {"on": "0"}, form_page=p)
    assert member.get(f"/p/{alice.pid}/").status_code == 200


def test_the_first_page_goes_with_its_dashboard(app, alice):
    did = make(alice)
    p = f"/p/{alice.pid}/dashboards/{did}"
    alice.post(f"{p}/home", {"on": "1"}, form_page=p)
    alice.post(f"{p}/delete", form_page=p)
    assert alice.get(f"/p/{alice.pid}/").status_code == 200


def test_another_projects_dashboard_is_not_found(app, alice):
    did = make(alice)
    bob = signup(app, "bob@example.com")
    assert bob.get(f"/p/{bob.pid}/dashboards/{did}").status_code == 404
    assert bob.get(f"/p/{alice.pid}/dashboards/{did}").status_code == 404
    assert add_widget(bob, did, page=f"/p/{bob.pid}/dashboards").status_code == 404


def test_the_navigation_links_to_dashboards_and_the_tables_exist(app, alice):
    assert 'href="/p/%s/dashboards"' % alice.pid in alice.get(f"/p/{alice.pid}/agents").text
    names = set(inspect(app.state.engine).get_table_names())
    assert {"dashboards", "dashboard_widgets", "dashboard_home"} <= names


def test_changes_are_in_the_audit_log(app, alice):
    did = make(alice)
    add_widget(alice, did, title="Audited")
    with app.state.sessions() as db:
        actions = [e.action for e in db.scalars(select(m.AuditEvent))]
    assert "dashboard.created" in actions and "dashboard.widget_saved" in actions


# ----------------------------------------------- shared work and speed

def test_one_read_of_the_calls_serves_every_widget(app, alice, monkeypatch):
    add(app, *[call(alice.pid, f"c{i}", day(i % 20), reply=1.0 + i / 10) for i in range(60)])
    did = make(alice, starter=True)
    for kw in (dict(stat="p95"), dict(stat="share", kind="agents"), dict(kind="fault", fault="dead-air")):
        add_widget(alice, did, **kw)
    reads = []
    real = dashboards.Scan.__init__

    def counted(self, *a, **k):
        reads.append(1)
        real(self, *a, **k)
    monkeypatch.setattr(dashboards.Scan, "__init__", counted)
    assert alice.get(f"/p/{alice.pid}/dashboards/{did}").status_code == 200
    assert len(reads) == 1 and len(widgets(app, did)) == 8


def test_twenty_thousand_calls_are_fast(app, alice, monkeypatch):
    n = int(os.environ.get("HOTATO_DASH_CALLS", "20000"))
    block = call(alice.pid, "x", day(0), reply=1.5, missed=1)
    rows = []
    for i in range(n):
        ts = day(i % 60) - dt.timedelta(seconds=i % 5000)
        rows.append(dict(project_id=alice.pid, call_id=f"b{i}", stack="vapi", agent_id=f"a{i % 5}", ts=ts,
                         started_at=ts, scored_at=ts, duration_s=60.0, incidents=block.incidents,
                         score=0.9, alerts_fired=[], n_incidents=1, incident_types=",barge-in,",
                         timeline={"timing": {**block.timeline["timing"],
                                              "reply_p50_s": 0.5 + (i % 40) / 10}}))
    with app.state.sessions() as db:
        db.execute(m.Call.__table__.insert(), [{**r, "id": m.new_id()} for r in rows])
        db.commit()
    did = make(alice, starter=True)
    add_widget(alice, did, kind="agents", period="90", stat="p95")
    add_widget(alice, did, kind="series", period="90", group="week", stat="share")
    reads = samples = 0
    read, statistic = timing.call_timing, dashboards.statistic

    def counted(call):
        nonlocal reads
        reads += 1
        return read(call)

    def measure(vals, *args):
        nonlocal samples
        samples += len(vals)
        return statistic(vals, *args)

    monkeypatch.setattr(timing, "call_timing", counted)
    monkeypatch.setattr(dashboards, "statistic", measure)
    r = alice.get(f"/p/{alice.pid}/dashboards/{did}")
    assert r.status_code == 200 and f"{n} calls read" in r.text
    assert reads == n
    # Per widget: one summary plus one partition into time or agent buckets.
    # Current and comparison windows do not overlap.
    assert 0 < samples <= 2 * 7 * n
