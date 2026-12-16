"""hotato cloud, the alert rule form: every metric it lists is one the monitor accepts,
and it can build a statistic rule, a per-agent rule, a trend rule and a rule that is not
marked resolved, with a one-sentence preview. Offline."""

from __future__ import annotations

import re

import pytest

for _mod in ("fastapi", "sqlalchemy", "jinja2", "argon2", "cryptography", "httpx", "multipart"):
    pytest.importorskip(_mod)

from hotato import monitor as mon  # noqa: E402
from hotato.cloud import db as m  # noqa: E402
from hotato.cloud import monitoring, schemas  # noqa: E402
from hotato.cloud import rules as rules_mod
from tests.monitor_fixtures import DEAD  # noqa: E402
from tests.test_cloud_connect import make  # noqa: E402
from tests.test_cloud_monitor import Browser, add_member  # noqa: E402
from tests.test_monitor import FakeVendor, Receiver, _clean_path, _monitor  # noqa: E402


@pytest.fixture
def rx():
    r = Receiver()
    yield r
    r.close()


CH = {"channels": "slack", "cooldown_min": "15"}


def saved(app, pid):
    with app.state.sessions() as db:
        return db.get(m.ProjectRules, pid).rules


def add(b, **fields):
    p = f"/p/{b.pid}"
    return b.post(f"{p}/alerts/rules", {**CH, **fields}, form_page=f"{p}/alerts")


def test_every_metric_the_form_lists_is_one_the_monitor_accepts():
    app = make()
    b = Browser(app).signup("o@example.com")
    p = f"/p/{b.pid}"
    for kind in ("metric", "trend"):
        page = b.c.get(f"{p}/alerts?kind={kind}").text
        select = re.search(r'<select id="r-metric".*?</select>', page, re.S).group(0)
        listed = re.findall(r'<option value="([a-z_0-9]+)"', select)
        assert listed and "score" not in listed and "Call score" not in select
        assert set(listed) <= set(mon.METRICS)
        for n, metric in enumerate(listed):
            extra = {"trend_dir": "rises", "trend_amount": "1", "recent_calls": "5", "baseline_calls": "9"} if kind == "trend" else {"op": ">", "value": "1"}
            r = add(b, kind=kind, metric=metric, rule_id=f"{kind}-{n}", **extra)
            assert r.status_code == 303, (metric, re.findall(r"role=.alert.>([^<]*)", r.text))
    core, skipped = monitoring.core_rules(saved(app, b.pid))
    assert skipped == [] and len(core) == 2 * len(listed)


def test_the_form_lists_every_statistic_and_each_one_is_saved_and_accepted():
    app = make()
    b = Browser(app).signup("o@example.com")
    page = b.c.get(f"/p/{b.pid}/alerts").text
    listed = re.findall(r'<option value="([a-z0-9]+)"[^>]*>[^<]*</option>',
                        re.search(r'<select id="r-stat".*?</select>', page, re.S).group(0))
    assert set(listed) == set(mon.STATS)
    for stat in mon.STATS:
        r = add(b, kind="metric", metric="reply_p50_s", op=">", value="2", stat=stat,
                window_calls="30", window_min_calls="5", rule_id=f"r-{stat}")
        assert r.status_code == 303, r.text[:300]
    core, skipped = monitoring.core_rules(saved(app, b.pid))
    assert skipped == [] and {c["when"]["stat"] for c in core} == set(mon.STATS)
    assert core[0]["window"] == {"calls": 30, "min_calls": 5}


def test_a_statistic_needs_a_window_and_a_bad_value_is_refused():
    app = make()
    b = Browser(app).signup("o@example.com")
    r = add(b, kind="metric", metric="reply_p50_s", op=">", value="2", stat="p95")
    assert r.status_code == 400 and "number of calls" in r.text
    r = add(b, kind="metric", metric="reply_p50_s", op=">", value="2", stat="p77",
            window_calls="20")
    assert r.status_code == 400 and "statistic" in r.text
    r = add(b, kind="metric", metric="score", op="<", value="50")
    assert r.status_code == 400 and "retired" in r.text
    assert app.state.sessions().__enter__().get(m.ProjectRules, b.pid) is None


def test_a_rule_can_be_limited_to_agents_and_the_monitor_judges_only_those(tmp_path, rx):
    app = make()
    b = Browser(app).signup("o@example.com")
    r = add(b, kind="metric", metric="dead_air_s", op=">=", value="5", rule_id="dead",
            rule_agent=["asst-1", "asst-2"])
    assert r.status_code == 303
    (rule,) = saved(app, b.pid)
    assert rule["agents"] == ["asst-1", "asst-2"]
    (core,), _ = monitoring.core_rules([rule])
    assert core["agents"] == ["asst-1", "asst-2"]
    # the monitor: an agent outside the scope never fires it, one inside does
    core = dict(core, channels=["webhook"], cooldown_min=0.0)
    v = FakeVendor(tmp_path)
    v.add("other", 1_999_999_000.0, "asst-9", DEAD)
    v.add("mine", 1_999_999_001.0, "asst-1", DEAD)
    mm, store = _monitor(tmp_path, v, [core], mon.Destinations(webhook_url=rx.url))
    mm.run_cycle()
    state = store.load_state()["rules"]
    assert "dead|asst-1" in state and "dead|asst-9" not in state


def test_resolve_when_recovered_is_the_default_and_can_be_turned_off(tmp_path, rx):
    app = make()
    b = Browser(app).signup("o@example.com")
    add(b, kind="metric", metric="dead_air_s", op=">=", value="5", rule_id="keeps",
        resolve_sent="1")
    add(b, kind="metric", metric="dead_air_s", op=">=", value="5", rule_id="closes",
        resolve_sent="1", resolve="1")
    add(b, kind="metric", metric="dead_air_s", op=">=", value="6", rule_id="old-client")
    by = {r["id"]: r for r in saved(app, b.pid)}
    assert by["keeps"]["resolve"] is False
    assert "resolve" not in by["closes"] and "resolve" not in by["old-client"]
    # the engine: the open incident of a rule that does not resolve stays open
    v = FakeVendor(tmp_path)
    now = [2_000_000_000.0]
    clean = _clean_path(tmp_path)
    rules = [mon._validate_rule({"id": "dead-air", "when": {"metric": "dead_air_s", "op": ">=",
                                                            "value": 5},
                                 "channels": ["webhook"], "cooldown_min": 15, "resolve": False},
                                1, set())]
    mm, store = _monitor(tmp_path, v, rules, mon.Destinations(webhook_url=rx.url),
                         clock=lambda: now[0])
    v.add("bad", 1_999_999_000.0, "a", DEAD)
    v.add("ok1", 1_999_999_001.0, "a", clean)
    mm.run_cycle()
    now[0] += 16 * 60
    v.add("ok2", 1_999_999_002.0, "a", clean)
    mm.run_cycle()
    assert store.load_state()["rules"]["dead-air|a"]["open"] is True
    rules[0].pop("resolve")          # the same rule, now left to resolve
    now[0] += 16 * 60
    v.add("ok3", 1_999_999_003.0, "a", clean)
    mm.run_cycle()
    assert store.load_state()["rules"]["dead-air|a"]["open"] is False


def test_a_trend_rule_is_saved_as_a_baseline_rule_the_monitor_accepts():
    app = make()
    b = Browser(app).signup("o@example.com")
    r = add(b, kind="trend", metric="reply_p50_s", trend_dir="rises", trend_amount="20",
            trend_unit="percent", recent_calls="25", baseline_calls="100", rule_id="slower")
    assert r.status_code == 303
    (rule,) = saved(app, b.pid)
    assert rule["when"] == {"drift": {"metric": "reply_p50_s", "baseline_calls": 100,
                                      "recent_calls": 25, "delta_pct": 20.0}}
    assert rule["window"] is None
    (core,), skipped = monitoring.core_rules([rule])
    assert skipped == [] and core["when"]["drift"]["threshold"] == 20.0
    r = add(b, kind="trend", metric="dead_air_s", trend_dir="falls", trend_amount="2",
            trend_unit="units", rule_id="shorter", recent_calls="5", baseline_calls="9")
    assert r.status_code == 303
    assert saved(app, b.pid)[1]["when"]["drift"]["delta"] == -2.0
    bad = add(b, kind="trend", metric="dead_air_s", trend_dir="falls", trend_amount="0", recent_calls="5", baseline_calls="9")
    assert bad.status_code == 400 and "above zero" in bad.text
    page = b.c.get(f"/p/{b.pid}/alerts").text
    assert "rises by 20% or more compared with the 100 calls before them" in page


def test_the_preview_says_the_rule_in_one_sentence():
    app = make()
    b = Browser(app).signup("o@example.com")
    p = f"/p/{b.pid}/alerts/rules/preview"
    d = b.c.get(p, params={"kind": "metric", "metric": "reply_p50_s", "op": ">", "value": "2",
                           "stat": "p95", "window_calls": "50", "channels": "slack",
                           "cooldown_min": "30", "rule_agent": "asst-1",
                           "resolve_sent": "1"}).json()
    assert d["error"] is None
    assert d["sentence"].startswith("Alert when the 95th percentile of Reply time P50 over the "
                                    "last 50 calls is above 2 s (judged once 10 calls are in).")
    assert "Only for asst-1." in d["sentence"] and "Sent to Slack." in d["sentence"]
    assert "not marked resolved" in d["sentence"]
    half = b.c.get(p, params={"kind": "metric", "metric": "dead_air_s", "op": ">"}).json()
    assert half["sentence"] is None and "threshold" in half["error"]
    page = b.c.get(f"/p/{b.pid}/alerts").text
    assert 'data-preview="' in page and "data-preview-text" in page


def test_the_sentence_for_each_kind_of_rule():
    lab = lambda k: k  # noqa: E731
    s = rules_mod.sentence
    assert s({"when": {"incident_type": "dead-air", "severity_at_least": "warning"},
              "window": {"calls": 20, "min_hits": 3}, "channels": ["email"], "cooldown_min": 60},
             lab, {}) == ("Alert when a long silence is found at warning or worse on at least 3 of the "
                          "last 20 calls. For every agent. Sent to Email. It is marked resolved "
                          "after 60 minutes without a new match.")
    assert "falls by 2 s or more" in s({"when": {"drift": {"metric": "dead_air_s",
                                                           "baseline_calls": 9, "recent_calls": 3,
                                                           "delta": -2}}, "window": None,
                                        "channels": [], "cooldown_min": 5}, lambda k: "Dead air (s)")


def test_old_rules_and_json_rules_still_save_and_show():
    app = make()
    b = Browser(app).signup("o@example.com")
    p = f"/p/{b.pid}"
    old = [{"id": "low-score", "when": {"metric": "score", "op": "<", "value": 50},
            "window": None, "channels": ["slack"], "cooldown_min": 5}]
    import json
    r = b.post(f"{p}/alerts", {"rules_json": json.dumps(old)}, form_page=f"{p}/alerts")
    assert r.status_code == 303 and saved(app, b.pid) == old
    assert "low-score" in b.c.get(f"{p}/alerts").text
    new = [{"id": "p95", "when": {"metric": "reply_p50_s", "stat": "p95", "op": ">", "value": 2},
            "window": {"calls": 50}, "channels": ["slack"], "cooldown_min": 5, "agents": ["a1"],
            "resolve": False}]
    r = b.post(f"{p}/alerts", {"rules_json": json.dumps(new)}, form_page=f"{p}/alerts")
    assert r.status_code == 303 and saved(app, b.pid)[0]["agents"] == ["a1"]
    with pytest.raises(schemas.SchemaError):
        schemas.validate_rules([dict(new[0], when={"metric": "reply_p50_s", "stat": "p42",
                                                   "op": ">", "value": 1})])
    with pytest.raises(schemas.SchemaError):
        schemas.validate_rules([dict(new[0], window=None)])


def test_a_rule_of_the_old_shape_is_judged_exactly_as_before():
    raw = {"id": "x", "when": {"metric": "dead_air_s", "op": ">=", "value": 5}, "window": None,
           "channels": ["slack"], "cooldown_min": 15}
    assert mon._validate_rule(raw, 1, set()) == {
        "id": "x", "when": {"metric": "dead_air_s", "op": ">=", "value": 5.0}, "window": None,
        "channels": ["slack"], "cooldown_min": 15.0}


def test_the_new_routes_are_closed_to_other_projects_and_viewers():
    app = make()
    owner = Browser(app).signup("o@example.com")
    outsider = Browser(app).signup("x@example.com", org="Other")
    viewer = add_member(app, owner.org_id, "v@example.com", "viewer")
    p = f"/p/{owner.pid}"
    assert outsider.c.get(f"{p}/alerts/rules/preview", params={"kind": "metric"}).status_code == 404
    assert outsider.post(f"{p}/alerts/rules", {"kind": "metric", "metric": "dead_air_s", "op": ">",
                                               "value": "1", **CH},
                         form_page=f"/p/{outsider.pid}/alerts").status_code == 404
    assert viewer.post(f"{p}/alerts/rules", {"kind": "metric", "metric": "dead_air_s", "op": ">",
                                             "value": "1", **CH},
                       form_page=f"{p}/alerts").status_code == 403
    assert viewer.c.get(f"{p}/alerts/rules/preview", params={"kind": "metric"}).status_code == 200
    assert app.state.sessions().__enter__().get(m.ProjectRules, owner.pid) is None


def test_every_fault_reads_as_plain_english_in_a_rule_sentence():
    lab = lambda k: k  # noqa: E731
    want = {"barge-in": "a missed interruption", "talk-over": "a talk-over",
            "dead-air": "a long silence", "latency-spike": "a slow reply", "any": "any fault"}
    for kind, phrase in want.items():
        got = rules_mod.sentence({"when": {"incident_type": kind, "severity_at_least": "critical"},
                                  "window": None}, lab, when_only=True)
        assert got == f"Alert when {phrase} is found at critical or worse on a call."


def test_issues_reports_and_rules_read_the_same_fault_words():
    from hotato.cloud import issues, reports, timing
    assert issues.FAULT_WORDS is timing.FAULT_WORDS
    assert not hasattr(reports, "FAULT_WORDS") and not hasattr(rules_mod, "FAULTS")
    for f in timing.FAULTS:
        assert timing.fault_words(f) == timing.FAULT_WORDS[timing.FAULT_KEYS[f]]


def test_the_sentence_states_the_calls_the_engine_really_waits_for(monkeypatch):
    lab = lambda k: k  # noqa: E731
    rule = {"when": {"metric": "reply_p50_s", "stat": "p95", "op": ">", "value": 2},
            "window": {"calls": 50}, "channels": [], "cooldown_min": 5}
    assert "judged once 10 calls are in" in rules_mod.sentence(rule, lab)
    monkeypatch.setattr(mon, "DEFAULT_MIN_CALLS", 7)
    assert "judged once 7 calls are in" in rules_mod.sentence(rule, lab)
    small = dict(rule, window={"calls": 4})
    assert "judged once 4 calls are in" in rules_mod.sentence(small, lab)
    own = dict(rule, window={"calls": 50, "min_calls": 12})
    assert "judged once 12 calls are in" in rules_mod.sentence(own, lab)
    rate = {"when": {"incident_type": "dead-air", "severity_at_least": "warning"},
            "window": {"calls": 20, "min_rate": 0.1}, "channels": [], "cooldown_min": 5}
    assert "judged once 7 calls are in" in rules_mod.sentence(rate, lab)


def test_the_engine_really_waits_that_many_calls(tmp_path, rx):
    monkeypatch_calls = mon.DEFAULT_MIN_CALLS
    rule = mon._validate_rule({"id": "p", "when": {"metric": "dead_air_s", "stat": "max",
                                                   "op": ">=", "value": 5},
                               "window": {"calls": 50}, "channels": ["webhook"],
                               "cooldown_min": 0}, 1, set())
    v = FakeVendor(tmp_path)
    for i in range(monkeypatch_calls - 1):
        v.add(f"c{i}", 1_999_999_000.0 + i, "a", DEAD)
    mm, _ = _monitor(tmp_path, v, [rule], mon.Destinations(webhook_url=rx.url))
    assert mm.run_cycle()["alerts"] == 0               # one call short: nothing is judged
    v.add("last", 1_999_999_500.0, "a", DEAD)
    mm.run_cycle()
    assert mm.store.load_state()["rules"]["p|a"]["open"] is True


def test_a_rule_scope_keeps_one_id_on_two_platforms_apart():
    assert mon.agent_in_scope(["vapi:a"], "vapi", "a")
    assert not mon.agent_in_scope(["vapi:a"], "retell", "a")
    assert mon.agent_in_scope(["a"], "retell", "a") and mon.agent_in_scope(["a"], "vapi", "a")
    assert not mon.agent_in_scope(["a"], "vapi", None)
    app = make()
    app.state.agent_lister = lambda provider, key: [{"id": "same", "name": "Front"}]
    b = Browser(app).signup("o@example.com")
    p = f"/p/{b.pid}"
    with app.state.sessions() as db:
        for prov in ("vapi", "retell"):
            db.add(m.Connection(project_id=b.pid, provider=prov,
                                secret_enc=app.state.vault.encrypt("k")))
        db.commit()
    page = b.c.get(f"{p}/alerts").text
    assert 'value="vapi:same"' in page and 'value="retell:same"' in page
    add(b, kind="metric", metric="dead_air_s", op=">=", value="5", rule_id="r",
        rule_agent=["retell:same"])
    (rule,) = saved(app, b.pid)
    assert rule["agents"] == ["retell:same"]
    (core,), _ = monitoring.core_rules([rule])
    assert core["agents"] == ["retell:same"]
    assert "Front on retell" in b.c.get(f"{p}/alerts").text
