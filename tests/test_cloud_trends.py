"""hotato cloud trends: the SVG series (gaps, hover titles, deploy markers), the
period series, the page, the overview tiles, the agents breakdown and the deploy
marker API. Skips cleanly without the cloud extra; no network."""

from __future__ import annotations

import datetime as dt
import re
import xml.etree.ElementTree as ET

import pytest

for _mod in ("fastapi", "sqlalchemy", "jinja2", "argon2", "cryptography", "httpx", "multipart"):
    pytest.importorskip(_mod)

from fastapi.testclient import TestClient  # noqa: E402

from hotato.cloud import db as m  # noqa: E402
from hotato.cloud import jobs, timing, trends  # noqa: E402
from hotato.cloud.app import create_app  # noqa: E402
from hotato.cloud.config import Settings  # noqa: E402

SECRET = "test-secret-test-secret-test-secret"
PW = "correct horse battery"
CSRF_RE = re.compile(r'name="csrf_token" value="([0-9a-f]+)"')
SVG_NS = "{http://www.w3.org/2000/svg}"
P50 = {"key": "reply_p50_s", "label": "P50", "colour": "#56B4E9"}
P95 = {"key": "reply_p95_s", "label": "P95", "colour": "#E69F00", "dash": "6 3", "shape": "square"}


def pts(vals, start=dt.datetime(2026, 12, 1)):
    out = []
    for i, v in enumerate(vals):
        s = start + dt.timedelta(days=i)
        out.append({"start": s, "end": s + dt.timedelta(days=1), "label": s.strftime("%b %d"),
                    "full": s.strftime("%Y-%m-%d"), "calls": 0 if v is None else 3,
                    "reply_p50_s": v, "reply_p95_s": None if v is None else v * 2})
    return out


def parse(svg):
    return ET.fromstring(str(svg))


# --------------------------------------------------------------- the drawing

def test_a_gap_breaks_the_line_and_a_lone_day_is_a_dot():
    svg = parse(trends.chart_svg(pts([0.5, 0.6, None, None, 0.7, None, 0.9, 1.0]), [P50],
                                 unit="s", title="Reply time"))
    paths = [p for p in svg.iter(SVG_NS + "path") if p.get("stroke") == "#56B4E9"]
    assert len(paths) == 2  # [0.5, 0.6] and [0.9, 1.0]; 0.7 is alone
    titles = [t.text for t in svg.iter(SVG_NS + "title")]
    assert len([t for t in titles if "P50" in t]) == 5  # one hover per measured day
    assert not any("2026-12-03" in t for t in titles)  # no point for an empty day
    assert any(t == "2026-12-05: P50 0.70 s, 3 calls" for t in titles)


def test_chart_is_labelled_and_never_draws_zero_for_a_gap():
    svg = parse(trends.chart_svg(pts([0.5, None, 0.7]), [P50, P95], unit="s", title="Reply time"))
    assert svg.get("role") == "img" and "Reply time" in svg.get("aria-label")
    assert "P50 from 0.50 s to 0.70 s" in svg.get("aria-label")
    circles = [c for c in svg.iter(SVG_NS + "circle") if c.get("fill") == "#56B4E9" and c.get("cy") != "13.0"]
    assert len(circles) == 2  # two measured days, nothing at the gap
    # the second series carries a dash and a different marker: colour is not the only cue
    assert any(e.get("stroke-dasharray") == "6 3" for e in svg.iter())
    assert any(r.get("fill") == "#E69F00" for r in svg.iter(SVG_NS + "rect"))


def test_no_data_says_so():
    svg = parse(trends.chart_svg(pts([None, None, None]), [P50], unit="s", title="Reply time"))
    assert "no measured calls" in svg.get("aria-label")
    assert "No measured calls in this period" in "".join(svg.itertext())
    assert not list(svg.iter(SVG_NS + "path"))[:0] and not [
        p for p in svg.iter(SVG_NS + "path") if p.get("stroke") == "#56B4E9"]


def test_deploy_marker_sits_at_its_time_and_carries_its_label():
    d = trends.Deploy(at=dt.datetime(2026, 12, 3, 12), label="new voice", version="v14",
                      agent_id=None)
    gone = trends.Deploy(at=dt.datetime(2026, 11, 20), label="too old")
    svg = parse(trends.chart_svg(pts([0.5, 0.6, 0.7, 0.8, 0.9]), [P50], unit="s", title="t",
                                 deploys=[d, gone]))
    marks = [g for g in svg.iter(SVG_NS + "g") if g.get("class") == "deploy"]
    assert len(marks) == 1
    assert marks[0].find(SVG_NS + "title").text.startswith("Deploy new voice (v14), 2026-12-03 12:00")


def test_rates_are_shown_as_percent():
    p = pts([0.1, 0.2])
    for q in p:
        q["dead_air_rate"] = 0.25
    svg = parse(trends.chart_svg(p, [{"key": "dead_air_rate", "label": "x", "colour": "#CC79A7"}],
                                 unit="%", title="Dead-air rate"))
    assert any(t.text and t.text.endswith("25.0%, 3 calls") for t in svg.iter(SVG_NS + "title"))
    assert "25%" in "".join(svg.itertext()) or "30%" in "".join(svg.itertext())


# ------------------------------------------------------- the period series

def _db():
    engine = m.make_engine("sqlite://")
    m.ensure_schema(engine)
    return m.make_session_factory(engine)


def _project(db):
    org = m.Org(name="Acme")
    db.add(org)
    db.flush()
    p = m.Project(org_id=org.id, name="P")
    db.add(p)
    db.flush()
    return p


def _call(p, cid, ts, reply, agent="a1"):
    block = timing.build(incidents=[], duration_s=60.0,
                         replies=[{"end_s": 1, "onset_s": 1 + reply, "reply_s": reply}] * 3)
    return m.Call(project_id=p.id, call_id=cid, stack="vapi", agent_id=agent, ts=ts, scored_at=ts,
                  duration_s=60.0, score=None, incidents=[], alerts_fired=[], n_incidents=0,
                  timeline={"duration": 60.0, "timing": block})


def test_series_is_hourly_for_24h_daily_otherwise_with_gaps():
    sessions = _db()
    now = dt.datetime(2026, 12, 6, 12, 30)
    with sessions() as db:
        p = _project(db)
        db.add_all([_call(p, "a", now - dt.timedelta(minutes=10), 0.4),
                    _call(p, "b", now - dt.timedelta(hours=5), 1.0),
                    _call(p, "c", now - dt.timedelta(days=3), 2.0),
                    _call(p, "old", now - dt.timedelta(days=60), 3.0)])
        db.flush()
        h = trends.series(db, p.id, "24h", now=now)
        assert len(h) == 24 and h[-1]["label"] == "12:00" and h[0]["label"] == "13:00"
        assert h[-1]["reply_p50_s"] == 0.4 and h[-6]["reply_p50_s"] == 1.0
        assert sum(1 for x in h if x["calls"] == 0) == 22 and h[-2]["reply_p50_s"] is None
        d = trends.series(db, p.id, "7d", now=now)
        assert len(d) == 7 and d[-1]["full"] == "2026-12-06" and d[-4]["reply_p50_s"] == 2.0
        assert d[-2]["calls"] == 0 and d[-2]["reply_p50_s"] is None
        assert len(trends.series(db, p.id, "90d", now=now)) == 90
        assert trends.series(db, p.id, "90d", now=now)[-60 - 1 + 1 - 1]["calls"] in (0, 1)
        assert trends.series(db, p.id, "30d", agent="nobody", now=now)[-1]["calls"] == 0
        assert trends.period_of("bogus") == "7d" and trends.period_of("90d") == "90d"


def test_deploy_validation():
    sessions = _db()
    now = dt.datetime(2026, 12, 6, 12)
    with sessions() as db:
        p = _project(db)
        d = trends.add_deploy(db, p.id, label=" v2 ", at="2026-12-06T10:00:00+02:00", now=now)
        assert d.label == "v2" and d.at == dt.datetime(2026, 12, 6, 8, 0)
        for bad in ({"label": ""}, {"label": "x" * 121}, {"label": "x", "at": "yesterday"},
                    {"label": "x", "at": "2027-01-01T00:00:00Z"}, {"label": "x", "version": 5}):
            with pytest.raises(ValueError):
                trends.add_deploy(db, p.id, now=now, **bad)


# ---------------------------------------------------------- the app and pages

class Browser:
    def __init__(self, app):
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


@pytest.fixture()
def alice(app):
    b = Browser(app)
    r = b.post("/signup", {"email": "alice@example.com", "password": PW, "org_name": "Acme"},
               form_page="/signup")
    b.pid = re.search(r"/p/([0-9a-f]+)/", r.headers["location"]).group(1)
    r = b.post(f"/p/{b.pid}/settings/tokens", {"name": "ci"}, form_page=f"/p/{b.pid}/settings")
    b.token = re.search(r"hto_[A-Za-z0-9_\-]+", r.text).group(0)
    b.auth = {"Authorization": f"Bearer {b.token}"}
    return b


def seed(app, pid):
    now = m.utcnow()
    with app.state.sessions() as db:
        p = db.get(m.Project, pid)
        db.add_all([_call(p, "t1", now - dt.timedelta(hours=2), 0.5, "sales"),
                    _call(p, "t2", now - dt.timedelta(days=1, hours=2), 0.7, "sales"),
                    _call(p, "t3", now - dt.timedelta(days=4), 2.5, "support"),
                    _call(p, "t4", now - dt.timedelta(days=5), 3.1, "support")])
        db.commit()


def test_trends_page_tabs_charts_agents_and_markers(app, alice):
    seed(app, alice.pid)
    r = alice.c.post(f"/api/v1/projects/{alice.pid}/deploys", headers=alice.auth,
                     json={"label": "new voice", "version": "v14",
                           "at": (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=2)).isoformat()})
    assert r.status_code == 201 and r.json()["ok"]
    for period in ("24h", "7d", "30d", "90d"):
        r = alice.c.get(f"/p/{alice.pid}/trends?period={period}")
        assert r.status_code == 200
        assert r.text.count("<svg") == 4 and 'aria-current="page"' in r.text
    r = alice.c.get(f"/p/{alice.pid}/trends?period=7d")
    assert "Reply time" in r.text and "Talk-over rate" in r.text and "Dead-air rate" in r.text
    assert "Slow-reply rate" in r.text
    assert "Deploy new voice (v14)" in r.text          # the diamond's hover
    assert f"/p/{alice.pid}/calls?since=7d&amp;agent=sales" in r.text   # drill-down to calls
    assert "Definitions" in r.text and "The median reply time" in r.text
    assert "Content-Security-Policy" in r.headers and "<style" not in r.text
    f = alice.c.get(f"/p/{alice.pid}/trends?period=7d&agent=support").text
    assert "agent <span class=\"mono\">support</span>" in f and "Reply P50" in f
    assert alice.c.get("/static/trends.css").status_code == 200
    # an unknown period falls back to 7 days
    assert 'aria-current="page">7 days' in alice.c.get(f"/p/{alice.pid}/trends?period=x").text


def test_overview_and_agents_show_timing_and_link_to_trends(app, alice):
    seed(app, alice.pid)
    ov = alice.c.get(f"/p/{alice.pid}/").text
    assert "Turn timing, last 7 days" in ov and f"/p/{alice.pid}/trends?period=7d" in ov
    assert "Reply P95" in ov and "Dead-air rate" in ov
    ag = alice.c.get(f"/p/{alice.pid}/agents").text
    assert "Reply P50, 7 days" in ag and "trends?period=7d&amp;agent=sales" in ag
    one = alice.c.get(f"/p/{alice.pid}/agents/vapi/sales").text
    assert "Turn timing, last 7 days" in one and "See this agent's trends" in one


def test_trends_is_project_scoped_and_empty_state_is_clear(app, alice):
    bob = Browser(app)
    bob.post("/signup", {"email": "bob@example.com", "password": PW, "org_name": "Other"},
             form_page="/signup")
    assert bob.c.get(f"/p/{alice.pid}/trends").status_code == 404
    r = alice.c.get(f"/p/{alice.pid}/trends")
    assert r.status_code == 200 and "No calls in the last 7 days" in r.text
    assert r.text.count("No measured calls in this period") == 4


def test_deploy_api_auth_validation_list_delete_and_form(app, alice):
    base = f"/api/v1/projects/{alice.pid}/deploys"
    assert alice.c.post(base, json={"label": "x"}).status_code == 401
    bad = alice.c.post(base, headers=alice.auth, json={"label": ""})
    assert bad.status_code == 422 and bad.json()["error"] == "invalid_deploy"
    assert alice.c.post(base, headers=alice.auth, json=[1]).status_code == 400
    ok = alice.c.post(base, headers=alice.auth, json={"label": "prompt v3", "agent_id": "sales"})
    assert ok.status_code == 201
    listed = alice.c.get(base, headers=alice.auth).json()["deploys"]
    assert [d["label"] for d in listed] == ["prompt v3"] and listed[0]["agent_id"] == "sales"
    # another project's id with this token is a 404
    assert alice.c.get("/api/v1/projects/zzz/deploys", headers=alice.auth).status_code == 404
    r = alice.post(f"/p/{alice.pid}/trends/deploys", {"label": "from the form"},
                   form_page=f"/p/{alice.pid}/trends")
    assert r.status_code == 303 and r.headers["location"].endswith("?added=1")
    r = alice.post(f"/p/{alice.pid}/trends/deploys", {"label": ""},
                   form_page=f"/p/{alice.pid}/trends")
    assert "bad=" in r.headers["location"]
    page = alice.c.get(f"/p/{alice.pid}/trends?period=24h").text
    assert "from the form" in page and "prompt v3" in page
    only = alice.c.get(f"/p/{alice.pid}/trends?period=24h&agent=support").text
    assert "prompt v3" not in only and "from the form" in only   # the marker for another agent hides
    assert alice.c.delete(f"{base}/{listed[0]['id']}", headers=alice.auth).json()["ok"]
    assert alice.c.get(base, headers=alice.auth).json()["deploys"][0]["label"] == "from the form"
