# ruff: noqa: F811
"""Cross-checks for the first import, the alert rule form, the calls list and agent names:
what the form builds is what the monitor judges and what the sentence says. Offline."""

from __future__ import annotations

import re
import time

import pytest

for _mod in ("fastapi", "sqlalchemy", "jinja2", "argon2", "cryptography", "httpx", "multipart"):
    pytest.importorskip(_mod)

from sqlalchemy import select  # noqa: E402

from hotato import monitor as mon  # noqa: E402
from hotato.cloud import db as m  # noqa: E402
from hotato.cloud import monitoring  # noqa: E402
from hotato.cloud import rules as rules_mod
from hotato.cloud.web import parse_rule_form  # noqa: E402
from tests.monitor_fixtures import BARGE, DEAD  # noqa: E402
from tests.test_cloud_callpage import BARGE as BARGE_INC  # noqa: E402
from tests.test_cloud_callpage import call_pk, event, push
from tests.test_cloud_calls_export import alice, app, second_project  # noqa: E402,F401
from tests.test_cloud_connect import make  # noqa: E402
from tests.test_cloud_firstrun import stored  # noqa: E402
from tests.test_cloud_monitor import Browser, Recording  # noqa: E402
from tests.test_monitor import FakeVendor, Receiver, _clean_path, _monitor  # noqa: E402

DAY = 86400


class Form(dict):
    def getlist(self, k):
        v = self.get(k, [])
        return v if isinstance(v, list) else [v]


def label(k):
    from hotato.cloud.web import metric_label
    return metric_label(k)


def core(form):
    rule = parse_rule_form(Form(form), [])
    (c,), skipped = monitoring.core_rules([rule])
    assert skipped == []
    return rule, c


@pytest.mark.parametrize("metric", rules_mod.form_metrics())
def test_every_metric_fires_and_stays_quiet_as_the_sentence_says(metric):
    for value, fires in (("5", True), ("50", False)):
        rule, c = core({"kind": "metric", "metric": metric, "op": ">", "value": value,
                        "channels": ["slack"]})
        text = rules_mod.sentence(rule, label)
        assert f"is above {value}" in text
        assert mon._hit(c, {"_analyzed": True, "incidents": []}, {metric: 10.0}) is fires
        assert mon._hit(c, {"_analyzed": True, "incidents": []}, {metric: None}) is None


@pytest.mark.parametrize("stat", mon.STATS)
@pytest.mark.parametrize("metric", rules_mod.form_metrics())
def test_every_statistic_of_every_metric_judges_its_window(metric, stat):
    values = [1.0, 2.0, 3.0, 4.0, 10.0]
    want = mon.window_stat(stat, values)
    for thr, fires in ((want - 0.5, True), (want + 0.5, False)):
        rule, c = core({"kind": "metric", "metric": metric, "op": ">", "value": str(thr),
                        "stat": stat, "window_calls": "5", "channels": ["slack"]})
        text = rules_mod.sentence(rule, label)
        assert "judged once 5 calls are in" in text and "of " in text
        rs = {}
        out = [mon._stat_update(c, v, rs) for v in values]
        assert out[:-1] == [False] * 4          # nothing is judged before the window is full
        assert out[-1] is fires


@pytest.mark.parametrize("direction,unit,fires", [
    ("rises", "percent", True), ("falls", "percent", False),
    ("rises", "units", True), ("falls", "units", False)])
def test_a_trend_rule_follows_its_sentence(direction, unit, fires):
    rule, c = core({"kind": "trend", "metric": "dead_air_s", "trend_dir": direction,
                    "trend_amount": "20" if unit == "percent" else "2", "trend_unit": unit,
                    "baseline_calls": "6", "recent_calls": "3", "channels": ["slack"]})
    text = rules_mod.sentence(rule, label)
    assert f"{'rises' if direction == 'rises' else 'falls'} by" in text
    rs, spec = {}, c["when"]["drift"]
    res = [mon._drift_update(spec, v, rs) for v in [10.0] * 6 + [20.0] * 3]
    assert res[-1] is fires and not any(res[:-1])


def test_a_resolved_alert_sends_exactly_one_resolve(tmp_path):
    rx = Receiver()
    try:
        v, now = FakeVendor(tmp_path), [2_000_000_000.0]
        clean = _clean_path(tmp_path)
        rule = parse_rule_form(Form({"kind": "metric", "metric": "dead_air_s", "op": ">=",
                                     "value": "5", "channels": ["pagerduty"],
                                     "cooldown_min": "15", "resolve_sent": "1",
                                     "resolve": "1"}), [])
        rule["when"]["metric"] = "dead_air_s"
        (c,), _ = monitoring.core_rules([rule])
        d = mon.Destinations(pagerduty_key="K", pagerduty_url=rx.url + "/pd")
        mm, store = _monitor(tmp_path, v, [c], d, clock=lambda: now[0])
        v.add("bad", 1_999_999_000.0, "a", DEAD)
        v.add("ok1", 1_999_999_001.0, "a", clean)
        mm.run_cycle()
        for i in range(4):
            now[0] += 16 * 60
            v.add(f"ok{i + 2}", 1_999_999_002.0 + i, "a", clean)
            mm.run_cycle()
        assert [b["event_action"] for b in rx.bodies("/pd")] == ["trigger", "resolve"]
    finally:
        rx.close()


# ------------------------------------------------------------------ calls list

def test_metric_filter_and_csv_with_zero_and_unmeasured_values(app, alice):
    push(alice, event("c-clean", agent_id="a"), event("c-barge", agent_id="a",
                                                      incidents=[BARGE_INC], score=0.0))
    p = f"/p/{alice.pid}/calls"

    def ids(**q):
        import csv
        import io
        r = alice.c.get(f"{p}/export.csv", params={"since": "all", **q})
        return {x[1]: x for x in list(csv.reader(io.StringIO(r.text)))[1:]}, \
            list(csv.reader(io.StringIO(r.text)))[0]
    rows, head = ids(metric="talk_over_s", metric_op="<=", metric_value="0")
    assert "c-clean" in rows
    assert rows["c-clean"][head.index("Talk-over s")] == "0"          # a measured zero, not blank
    pos, _ = ids(metric="talk_over_s", metric_op=">", metric_value="0")
    assert "c-clean" not in pos
    none, _ = ids(metric="reply_p50_s", metric_op="<=", metric_value="100")
    assert none == {}                                  # unmeasured is never a match, even for <=
    every, head = ids()
    assert {x[head.index("Reply P50")] for x in every.values()} == {"not measured"}
    page = alice.c.get(p, params={"since": "all", "metric": "talk_over_s", "metric_op": "<=",
                                  "metric_value": "0"}).text
    assert "c-clean" in page


# ---------------------------------------------------------------- agent names

def test_two_agents_with_one_name_and_a_name_with_markup(app, alice):
    app.state.agent_lister = lambda prov, key: [
        {"id": "a1", "name": "Front"}, {"id": "a2", "name": "Front"},
        {"id": "a3", "name": "<script>alert(1)</script>"}]
    with app.state.sessions() as db:
        db.add(m.Connection(project_id=alice.pid, provider="vapi",
                            secret_enc=app.state.vault.encrypt("k")))
        db.commit()
    push(alice, event("x1", agent_id="a1"), event("x2", agent_id="a2"),
         event("x3", agent_id="a3"))
    p = f"/p/{alice.pid}"
    for path in (f"{p}/calls?since=all", f"{p}/", f"{p}/alerts", f"{p}/agents"):
        text = alice.c.get(path).text
        assert "<script>alert(1)" not in text, path
    page = alice.c.get(f"{p}/calls?since=all").text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert 'title="a1"' in page and 'title="a2"' in page      # the ids tell the two apart
    assert page.count(">Front<") >= 2


# ---------------------------------------------------------------- first import

def test_a_first_import_over_200_calls_stops_at_200_and_says_so(tmp_path):
    v = Recording(tmp_path)
    now = time.time()
    clean = _clean_path(tmp_path)
    for i in range(205):
        v.add(f"k{i}", now - 600 - i, "asst-1", clean)
    app = make(vendor=v)
    b = Browser(app).signup("o@example.com")
    p = f"/p/{b.pid}"
    r = b.post(f"{p}/onboarding/connection", {"provider": "vapi", "api_key": "k",
                                              "import_window": "30d"}, form_page=f"{p}/onboarding")
    assert len(stored(app, b.pid)) == monitoring.FIRST_IMPORT_LIMIT == 200
    page = b.c.get(r.headers["location"]).text
    assert "stopped at 200 calls" in page and "shorter window" in page


def test_a_platform_that_cannot_filter_by_date_still_gets_the_window(tmp_path):
    v = Recording(tmp_path)
    now = time.time()
    v.add("in", now - 5 * DAY, "a", BARGE)
    v.add("out", now - 60 * DAY, "a", DEAD)
    v.lister = lambda stack, creds, since=None, limit=50: [   # ignores since, like a bad API
        {"id": c, "created": x[0], "agent_id": x[1]} for c, x in v.calls.items()]
    app = make(vendor=v)
    b = Browser(app).signup("o@example.com")
    p = f"/p/{b.pid}"
    b.post(f"{p}/onboarding/connection", {"provider": "vapi", "api_key": "k",
                                          "import_window": "30d"}, form_page=f"{p}/onboarding")
    assert set(stored(app, b.pid)) == {"in"}


def test_two_connections_where_one_skips(tmp_path):
    v = Recording(tmp_path)
    now = time.time()
    v.add("new", now - 600, "a", BARGE)
    v.add("old", now - 20 * DAY, "a", DEAD)
    app = make(vendor=v)
    b = Browser(app).signup("o@example.com")
    p = f"/p/{b.pid}"
    b.post(f"{p}/onboarding/connection", {"provider": "vapi", "api_key": "k",
                                          "import_window": "skip"}, form_page=f"{p}/onboarding")
    assert stored(app, b.pid) == {}
    with app.state.sessions() as db:
        cursor = db.get(m.ProjectMonitor, b.pid).cursor
    b.post(f"{p}/onboarding/connection", {"provider": "retell", "api_key": "k",
                                          "import_window": "30d"}, form_page=f"{p}/onboarding")
    assert set(stored(app, b.pid)) == {"new", "old"}          # the second one imported
    with app.state.sessions() as db:
        mon_row = db.get(m.ProjectMonitor, b.pid)
        assert (mon_row.provider, mon_row.cursor) == ("vapi", cursor)   # the skip stands


# ---------------------------------------------------------- other project, old db

def test_every_new_route_is_404_for_another_projects_member(app, alice):
    push(alice, event("c1"))
    pk = call_pk(app, "c1")
    other = second_project(app)
    p = f"/p/{alice.pid}"
    form = f"/p/{other.pid}/calls"
    assert other.c.get(f"{p}/calls/export.csv").status_code == 404
    assert other.c.get(f"{p}/alerts/rules/preview", params={"kind": "metric"}).status_code == 404
    for path, data in ((f"{p}/calls/tags", {"call": [pk], "tag": "x"}),
                       (f"{p}/calls/review", {"call": [pk]}),
                       (f"{p}/alerts/rules", {"kind": "metric", "metric": "dead_air_s",
                                              "op": ">", "value": "1", "channels": "slack"}),
                       (f"{p}/onboarding/import", {"provider": "vapi", "import_window": "7d"}),
                       (f"{p}/onboarding/connection", {"provider": "vapi", "api_key": "k",
                                                       "import_window": "7d"})):
        assert other.post(path, data, form_page=form).status_code == 404, path
    with app.state.sessions() as db:
        assert not list(db.scalars(select(m.CallTag))) and not list(db.scalars(select(m.Connection)))


def test_a_database_of_the_older_schema_opens_and_old_rows_still_work(tmp_path):
    import sqlite3

    from hotato.cloud.app import create_app
    from hotato.cloud.config import Settings
    path = str(tmp_path / "old.db")
    app = create_app(Settings.from_env(secret="s" * 40, database_url=f"sqlite:///{path}",
                                       allow_signup=True))
    b = Browser(app).signup("o@example.com")
    with app.state.sessions() as db:
        db.add(m.ProjectRules(project_id=b.pid, rules=[
            {"id": "old", "when": {"metric": "score", "op": "<", "value": 50}, "window": None,
             "channels": ["slack"], "cooldown_min": 5}]))
        db.add(m.Job(project_id=b.pid, kind="pull", status="done", payload={"provider": "vapi"},
                     result={}, progress={}))
        db.commit()
    con = sqlite3.connect(path)
    cols = {r[1] for r in con.execute("pragma table_info(project_monitor)")}
    con.close()
    app2 = create_app(Settings.from_env(secret="s" * 40, database_url=f"sqlite:///{path}",
                                        allow_signup=True))
    b2 = Browser(app2)
    b2.login("o@example.com")
    page = b2.c.get(f"/p/{b.pid}/alerts").text
    assert "old" in page
    assert 'value="score"' not in page          # the retired score is not offered for new rules
    assert re.search(r"Alert when", page)
