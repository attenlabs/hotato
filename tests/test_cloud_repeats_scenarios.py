"""Repeating saved scenarios from the app: the total shown before anything
starts, the limits, how often each scenario passed, and the comparison of two
console runs. Skips cleanly without the cloud extra; no network."""

from __future__ import annotations

import pytest

for _mod in ("fastapi", "jinja2", "argon2", "cryptography", "httpx", "multipart"):
    pytest.importorskip(_mod)
pytest.importorskip("sqlalchemy", minversion="2.0")

from sqlalchemy import select  # noqa: E402

from hotato.cloud import db as m  # noqa: E402
from hotato.cloud import repeats  # noqa: E402
from tests.test_cloud_scenarios_web import (  # noqa: E402,F401
    Browser,
    QueueOnly,
    create,
    make_app,
)


@pytest.fixture()
def owner(tmp_path):
    executor = QueueOnly()
    b = Browser(make_app(tmp_path, executor=executor)).signup("owner@example.com")
    b.save_key("vapi")
    b.executor = executor
    return b


def run_form(b, ids, **kw):
    data = {"target_kind": "vapi", "agent_id": "asst_1", "scenario": ids, "max_duration_s": "60"}
    data.update(kw)
    return b.post(f"/p/{b.pid}/scenarios/run", data, form_page=f"/p/{b.pid}/scenarios")


def runs(b):
    with b.app.state.sessions() as db:
        return list(db.scalars(select(m.TestRun).where(m.TestRun.project_id == b.pid)
                               .order_by(m.TestRun.started_at, m.TestRun.id)))


def test_the_total_is_shown_first_and_nothing_starts_until_confirmed(owner):
    a, c = create(owner, name="One"), create(owner, name="Two")
    r = run_form(owner, [a, c], repeat="3")
    assert r.status_code == 200 and "This run makes 6 calls" in r.text and "Start 6 calls" in r.text
    assert runs(owner) == [] and owner.executor.submitted == []
    r = run_form(owner, [a, c], repeat="3", confirm="1")
    assert r.status_code == 303 and len(owner.executor.submitted) == 1
    (run,) = runs(owner)
    assert run.n_cases == 6
    with owner.app.state.sessions() as db:
        assert db.scalar(select(m.SimCase.test_case_pk).where(m.SimCase.ref == a).limit(1))


def test_without_a_repeat_each_scenario_keeps_its_own_count(owner):
    a = create(owner, name="One", repeat="2")
    assert run_form(owner, [a]).status_code == 303
    assert runs(owner)[0].n_cases == 2


def test_the_limits_still_apply(owner):
    ids = [create(owner, name=f"S{i}") for i in range(11)]
    for bad in ("0", "11", "x"):
        r = run_form(owner, ids[:1], repeat=bad, confirm="1")
        assert r.status_code == 400 and "from 1 to 10" in r.text
    r = run_form(owner, ids, repeat="10", confirm="1")      # 110 calls
    assert r.status_code == 400 and "at most 100" in r.text
    assert runs(owner) == []


def finish(b, run_pk, statuses, talk=None):
    """Set each call's status (and talk-over) in the run's order."""
    with b.app.state.sessions() as db:
        sims = list(db.scalars(select(m.SimCase).where(m.SimCase.test_run_pk == run_pk)
                               .order_by(m.SimCase.seq)))
        for i, (sc, status) in enumerate(zip(sims, statuses)):
            sc.status = status
            sc.metrics = {} if talk is None else {"talk_over_seconds": talk[i]}
            case = db.get(m.TestCaseRow, sc.test_case_pk)
            ok = status == "passed"
            case.passed, case.pass_rate, case.pass_all = int(ok), float(ok), ok
        db.commit()


def test_a_scenario_shows_passed_of_total_and_blocked_calls_are_not_passes(owner):
    a = create(owner, name="One")
    run_form(owner, [a], repeat="5", confirm="1")
    (run,) = runs(owner)
    finish(owner, run.id, ["passed", "passed", "failed", "passed", "blocked"])
    page = owner.c.get(f"/p/{owner.pid}/tests/{run.id}").text
    assert "passed 3 of 4, 1 not scored" in page
    assert "0 passed every time, 1 some of the time, 0 never" in page
    with owner.app.state.sessions() as db:
        (t,) = repeats.tests_of_run(db, db.get(m.TestRun, run.id))
    assert t.tally.passed == 3 and t.tally.unscored == 1 and t.name == "One"


def test_two_console_runs_compare_by_scenario_with_figures(owner):
    a, c = create(owner, name="One"), create(owner, name="Two")
    run_form(owner, [a, c], repeat="3", confirm="1")
    run_form(owner, [a, c], repeat="3", confirm="1", max_duration_s="90")
    first, second = runs(owner)
    finish(owner, first.id, ["passed"] * 6, talk=[0.2] * 6)
    finish(owner, second.id, ["passed", "failed", "failed", "passed", "passed", "passed"],
           talk=[0.2, 0.2, 0.2, 0.7, 0.7, 0.7])
    html = owner.c.get(f"/p/{owner.pid}/compare?a={first.id}&b={second.id}").text
    assert "Got worse (1)" in html and "passed 3 of 3" in html and "passed 1 of 3" in html
    assert "Changed figures (1)" in html and "0.20 s" in html and "0.70 s" in html
    assert "The longest call allowed differs: 60 s and 90 s." in html
    assert "fewer than 3" not in html
