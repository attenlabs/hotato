"""Reporting regressions for saved scenarios, test sets and dashboards."""

import datetime as dt

import pytest

for _mod in ("fastapi", "jinja2", "argon2", "cryptography", "httpx", "multipart"):
    pytest.importorskip(_mod)
pytest.importorskip("sqlalchemy", minversion="2.0")

from hotato.cloud import dashboards, repeats, simrun, testset  # noqa: E402
from hotato.cloud import db as m  # noqa: E402
from tests.test_cloud_dashboards import add, alice, app, call  # noqa: E402,F401
from tests.test_cloud_repeats_scenarios import (  # noqa: E402,F401
    create,
    finish,
    owner,
    run_form,
    runs,
)


def test_overview_counts_scenarios_separately_from_calls(owner):  # noqa: F811
    sid = create(owner, name="返金の確認", repeat="2")
    assert run_form(owner, [sid]).status_code == 303
    overview = owner.c.get(f"/p/{owner.pid}/?overview=1").text
    assert "1 scenario, 2 calls" in overview
    assert "no cases" not in overview


@pytest.mark.parametrize("statuses, rate, passed", [
    (["blocked", "completed"], "-", "0 of 0"),
    (["passed", "blocked"], "100%", "1 of 1"),
    (["failed", "completed"], "0%", "0 of 1"),
])
def test_run_list_uses_judged_calls_like_the_detail(owner, statuses, rate, passed):  # noqa: F811
    sid = create(owner, name="予約", repeat="2")
    assert run_form(owner, [sid]).status_code == 303
    run, = runs(owner)
    finish(owner, run.id, statuses)
    with owner.app.state.sessions() as db:
        simrun._finish(db, run.id, "done")
    url = f"/p/{owner.pid}/tests"
    detail = owner.c.get(f"{url}/{run.id}").text
    assert f'<div class="v">{rate}</div>' in detail
    assert f'<div class="v">{passed}</div>' in detail
    listing = owner.c.get(url).text
    assert f'<td class="num">{rate}</td><td class="num">{passed}</td>' in listing


def test_utc_day_boundaries_and_measured_share(app, alice):  # noqa: F811
    now = dt.datetime(2024, 3, 6, 23, 59)
    start = dt.datetime(2024, 2, 29)
    end = dt.datetime(2024, 3, 7)
    tick = dt.timedelta(microseconds=1)
    add(app, *(call(alice.pid, str(i), ts, reply=reply, agent="東京")
               for i, (ts, reply) in enumerate([(start - tick, 3), (start, 1),
                                                (now, None), (end - tick, 2), (end, 3)])))
    cfg = dashboards.clean(dict(kind="series", stat="share", figure="reply_p50_s",
                                period=7, limit=1, compare=True, agent="東京"))
    with app.state.sessions() as db:
        widget = dashboards.DashboardWidget(config=cfg)
        (model,), _ = dashboards.render_all(db, alice.pid, [widget], str, now)
    assert model["span"] == "2024-02-29 to 2024-03-06"
    assert model["value"] == "50.0%" and model["now"].calls == 3
    assert model["before"].calls == 1 and model["before_value"] == "100.0%"
    assert sum(row["now"].calls for row in model["rows"]) == 3


def test_compare_distinguishes_the_contract_from_the_ci_build(app, alice):  # noqa: F811
    def report(db, run_id, outcome):
        body = {"run_id": run_id, "results": [
            {"id": "stop", "name": "停止", "set": "known-failing", "outcome": outcome}]}
        return testset.record_ci_run(db, db.get(m.Project, alice.pid), body)

    with app.state.sessions() as db:
        broken = report(db, "broken", "known-failing")
        fixed = report(db, "fixed", "fixed")
        assert broken.n_pass_all == fixed.n_pass_all == 1  # neither should fail the build
        db.commit()
    url = f"/p/{alice.pid}/compare"
    better = alice.get(f"{url}?a={broken.id}&b={fixed.id}").text
    assert "Got better (1)" in better and "停止" in better.split("Got better (1)")[1]
    assert "Got worse (1)" in alice.get(f"{url}?a={fixed.id}&b={broken.id}").text


def test_ci_verification_error_is_not_a_regression(app, alice):  # noqa: F811
    with app.state.sessions() as db:
        runs_by_id = {}
        for outcome in ("pass", "error"):
            body = {"run_id": outcome, "results": [
                {"id": "stop", "set": "expected-pass", "outcome": outcome}]}
            runs_by_id[outcome] = testset.record_ci_run(db, db.get(m.Project, alice.pid), body)
        db.commit()
        a, b = (repeats.tests_of_run(db, r) for r in runs_by_id.values())
    result = repeats.compare(a, b, deterministic=True)
    assert not result["failing"] and len(result["unscored"]) == 1


def test_import_suite_counts_repeat_once(tmp_path):
    from pathlib import Path

    from hotato.cloud import simcases
    from hotato.importers import _common, _emit

    source = _common.Result("demo", "source.json")
    source.add_case(source_id="1", name="Booking", persona="Caller", goal="Book a slot",
                    script=["予約したいです"], success_criteria=["books it"], repeat=3)
    out = tmp_path / "out"
    report = _emit.validate_and_write(source, str(out))
    files = report["cases"][0]["files"]
    paths = [out / "suite.json", Path(files["scenario"]), Path(files["test"])]
    spec, = simcases.parse_case_files([path.read_text("utf-8") for path in paths])
    assert spec["repeat"] == 3 and spec["goal"] == "予約したいです"
    assert simrun.scenario_calls(m.Scenario(**spec)) == 3


def test_short_talk_over_chart_does_not_label_two_ticks_the_same():
    cfg = dashboards.clean(dict(kind="series", figure="talk_over_s", stat="mean"))
    top = dashboards._nice_max(0.02 * 1.05)
    labels = [dashboards._axis(top * k / 4, cfg) for k in range(5)]
    assert len(set(labels)) == 5, labels


def test_older_ci_verification_error_is_also_unscored():
    verdict = {"verdict": "fail", "explanation": "error: could not be verified; missing file"}
    assert repeats.outcome_of_run({"verdicts": [verdict]}, ci=True) == repeats.UNSCORED


def test_same_maximum_can_hide_different_repeat_counts(owner):  # noqa: F811
    one = create(owner, name="One", repeat="1")
    two = create(owner, name="Two", repeat="2")
    assert run_form(owner, [one, two]).status_code == 303
    assert run_form(owner, [one, two], repeat="2", confirm="1").status_code == 303
    a, b = runs(owner)
    finish(owner, a.id, ["passed"] * 3)
    finish(owner, b.id, ["passed"] * 4)
    page = owner.c.get(f"/p/{owner.pid}/compare?a={a.id}&b={b.id}").text
    assert "The number of repeats differs: One (1 and 2)." in page
    assert "Unchanged: 2 tests" in page  # the pass rates, unlike the sample sizes, match
