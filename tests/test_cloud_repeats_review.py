# ruff: noqa: F811  (fixtures imported from test_cloud_callpage are used by name)
"""Defects found in review of repeats and run comparison: CI gates and the
not-measured note are not tests, a one-repeat change is not called real,
a partial group form ungroups nothing, run pickers are readable on a phone,
and runs that cannot be compared say so. Skips cleanly without the cloud extra."""

from __future__ import annotations

import pytest

for _mod in ("fastapi", "jinja2", "argon2", "cryptography", "httpx", "multipart"):
    pytest.importorskip(_mod)
pytest.importorskip("sqlalchemy", minversion="2.0")

from hotato.cloud import db as m  # noqa: E402
from hotato.cloud import repeats, testset  # noqa: E402
from hotato.cloud.repeats import FAIL, PASS  # noqa: E402
from tests.test_cloud_callpage import PW, Browser, alice, app  # noqa: E402,F401
from tests.test_cloud_repeats import T0, pin_two, seed  # noqa: E402,F401


def ci_run(app, pid, run_id, *, gate_ok=True, skipped=True, contracts=4):
    body = {"run_id": run_id, "repo": "acme/agent", "ref": "main", "sha": run_id * 8,
            "results": [{"id": f"c{i}", "name": f"Contract {i}", "set": "expected-pass",
                         "outcome": "pass", "expect": "yield"} for i in range(contracts)],
            "gates": [{"name": "Talk-over p95", "passed": gate_ok, "limit_text": "under 1 s"}]}
    if skipped:
        body["skipped_recordings"] = [{"recording": "a.wav", "reason": "no audio"}]
    with app.state.sessions() as db:
        proj = db.get(m.Project, pid)
        tr = testset.record_ci_run(db, proj, body)
        db.commit()
        return tr.id


def test_ci_gates_and_the_not_measured_note_are_not_tests(app, alice):
    a = ci_run(app, alice.pid, "ci-1")
    b = ci_run(app, alice.pid, "ci-2", gate_ok=False)
    with app.state.sessions() as db:
        tests = repeats.tests_of_run(db, db.get(m.TestRun, a))
    assert len(tests) == 4
    assert all(not t.key.startswith(("gate:", "measure:")) for t in tests)
    html = alice.page(f"/p/{alice.pid}/compare?a={a}&b={b}").text
    assert "4 tests" in html and "7 tests" not in html and "5 tests" not in html
    assert "Got worse (0)" in html and "Gate: Talk-over" not in html.split("Got worse")[1]
    assert "Not measured: 1 recording" not in html.split("Only in")[-1] if "Only in" in html else True
    assert "Talk-over p95" in html          # the gate change is still said, apart from the tests


def test_one_repeat_more_or_less_is_not_called_a_change(app, alice):
    a = seed(app, alice.pid, {"t1": [FAIL] * 9 + [PASS], "t2": [PASS] * 10, "t3": [FAIL] * 10,
                              "t4": [PASS] * 10}, minutes=0)
    b = seed(app, alice.pid, {"t1": [FAIL] * 8 + [PASS] * 2, "t2": [PASS] * 9 + [FAIL],
                              "t3": [PASS] * 10, "t4": [FAIL] * 10}, minutes=5)
    with app.state.sessions() as db:
        res = repeats.compare(repeats.tests_of_run(db, db.get(m.TestRun, a)),
                              repeats.tests_of_run(db, db.get(m.TestRun, b)))
    called = {r["name"] for r in res["failing"] + res["passing"] if not r.get("chance")}
    assert called == {"Test t3", "Test t4"}
    html = alice.page(f"/p/{alice.pid}/compare?a={a}&b={b}").text
    assert "could be chance" in html
    assert "re-check the same stored contract" in html


def test_a_single_flip_in_a_deterministic_run_is_still_a_change(app, alice):
    a = seed(app, alice.pid, {"t": [PASS]}, minutes=0)
    b = seed(app, alice.pid, {"t": [FAIL]}, minutes=1)
    html = alice.page(f"/p/{alice.pid}/compare?a={a}&b={b}").text
    assert "Got worse (1)" in html and "could be chance" not in html


def test_a_partial_group_form_ungroups_nothing(app, alice):
    ids = pin_two(app, alice)
    g = f"/p/{alice.pid}/testset/groups"
    alice.post(g, {"name": "Alpha"}, form_page=g)
    with app.state.sessions() as db:
        (grp,) = repeats.groups(db, alice.pid)
    alice.post(f"{g}/assign", {f"group-{ids[0]}": grp.id, f"group-{ids[1]}": grp.id}, form_page=g)
    alice.post(f"{g}/assign", {f"group-{ids[0]}": grp.id}, form_page=g)
    with app.state.sessions() as db:
        assert repeats.group_sizes(db, alice.pid) == {grp.id: 2}
    alice.post(f"{g}/assign", {f"group-{ids[1]}": ""}, form_page=g)   # an explicit "No group"
    with app.state.sessions() as db:
        assert repeats.group_sizes(db, alice.pid) == {grp.id: 1}


def test_run_labels_tell_runs_of_the_same_minute_apart(app, alice):
    a = seed(app, alice.pid, {"t": [PASS]}, minutes=0, run_id="x-1")
    b = seed(app, alice.pid, {"t": [PASS]}, minutes=0, run_id="x-2")
    with app.state.sessions() as db:
        la, lb = (repeats.run_label(db.get(m.TestRun, p)) for p in (a, b))
    assert la != lb


def test_the_pickers_stack_on_a_phone(app, alice):
    from hotato.cloud import style
    assert ".cmp.inline>div{flex-basis:100%" in style.APP_CSS.replace(" ", "")


def test_a_run_with_no_stored_figures_is_not_compared_on_figures(app, alice):
    a = seed(app, alice.pid, {"t": [PASS] * 3}, minutes=0)
    b = seed(app, alice.pid, {"t": [(PASS, {"talk_over_s": 2.5})] * 3}, minutes=1)
    html = alice.page(f"/p/{alice.pid}/compare?a={a}&b={b}").text
    assert "Changed figures (0)" in html and "not measured" not in html.split("Changed figures")[1]
    assert "stored no figures" in html


def test_an_unfinished_console_run_is_said_so(app, alice):
    pks = []
    for i, status in enumerate(("done", "queued")):
        with app.state.sessions() as db:
            tr = m.TestRun(project_id=alice.pid, run_id=f"con-{i}", started_at=T0, finished_at=T0,
                           agent_stack="phone", agent_id="x", judge_provider="x", judge_model="y",
                           n_cases=1, pass_rate=0.0, n_pass_all=0)
            db.add(tr)
            db.flush()
            tc = m.TestCaseRow(project_id=alice.pid, test_run_pk=tr.id, case_id="s#1",
                               name="Scenario (call 1)", persona="p", goal="g", repeats=1,
                               passed=0, pass_rate=0.0, pass_all=False, criteria=[], runs=[])
            db.add(tc)
            db.flush()
            db.add(m.SimRun(test_run_pk=tr.id, project_id=alice.pid, status=status,
                            target={"label": "t"}, config={}, created_by="x"))
            db.add(m.SimCase(test_case_pk=tc.id, test_run_pk=tr.id, project_id=alice.pid, seq=0,
                             kind="scenario", ref="s", status="passed" if i == 0 else "queued",
                             seconds=0.0, metrics={}, timeline=[]))
            db.commit()
            pks.append(tr.id)
    html = alice.page(f"/p/{alice.pid}/compare?a={pks[0]}&b={pks[1]}").text
    assert "Run B is not finished" in html


def test_two_tests_with_one_name_are_told_apart(app, alice):
    with app.state.sessions() as db:
        tr = m.TestRun(project_id=alice.pid, run_id="dup", started_at=T0, finished_at=T0,
                       agent_stack=testset.RUN_STACK, agent_id="x", judge_provider="x",
                       judge_model="y", n_cases=2, pass_rate=0.0, n_pass_all=0)
        db.add(tr)
        db.flush()
        for cid in ("id-1", "id-2"):
            db.add(m.TestCaseRow(project_id=alice.pid, test_run_pk=tr.id, case_id=cid, name="Same",
                                 persona="p", goal="g", repeats=1, passed=1, pass_rate=1.0,
                                 pass_all=True, criteria=[],
                                 runs=[{"verdicts": [{"verdict": "pass"}], "error": None}]))
        db.commit()
        names = [t.name for t in repeats.tests_of_run(db, tr)]
    assert len(set(names)) == 2


def test_a_known_failure_is_worse_whatever_the_missing_repeats_were():
    from types import SimpleNamespace

    from hotato.cloud import repeats

    def moved(x, y):
        a, b = ([SimpleNamespace(key="t", name="t", tally=repeats.Tally(*v), figure=lambda _n: None)]
                for v in (x, y))
        got = repeats.compare(a, b)
        return next((k for k in ("failing", "passing", "unscored") if got[k]), "same")
    assert moved((3, 0, 0), (0, 1, 2)) == "failing"
    assert moved((0, 1, 2), (3, 0, 0)) == "passing"
    assert moved((3, 0, 0), (2, 0, 1)) == "unscored"
    assert moved((2, 1, 0), (0, 1, 2)) == "unscored"
    assert moved((3, 0, 0), (0, 0, 3)) == "unscored"
