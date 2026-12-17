# ruff: noqa: F811  (fixtures imported from test_cloud_callpage are used by name)
"""Repeats and run comparison in the app: how often a test passes (the command
line's definition), a repeat that could not be scored kept apart, the
comparison of two runs, named groups of tests, and CI runs on the test set
page. Skips cleanly without the cloud extra; no network."""

from __future__ import annotations

import datetime as dt
import re
import shutil

import pytest

for _mod in ("fastapi", "jinja2", "argon2", "cryptography", "httpx", "multipart"):
    pytest.importorskip(_mod)
pytest.importorskip("sqlalchemy", minversion="2.0")

from sqlalchemy import select  # noqa: E402

from hotato import sim_test  # noqa: E402
from hotato.cloud import db as m  # noqa: E402
from hotato.cloud import repeats, testset  # noqa: E402
from hotato.cloud.repeats import EVERY, FAIL, NEVER, NOT_SCORED, PASS, SOME, UNSCORED  # noqa: E402
from tests.test_cloud_callpage import (  # noqa: E402,F401
    BARGE,
    PW,
    Browser,
    alice,
    app,
    call_pk,
    event,
    keep_recording,
    push,
)

T0 = dt.datetime(2026, 12, 10, 9, 0)


def verdict(ok):
    return {"criterion": "c", "verdict": "pass" if ok else "fail", "confidence": 1.0,
            "evidence": "", "explanation": ""}


def one_run(outcome, figures=None):
    if outcome == UNSCORED:
        return {"run_index": 0, "verdicts": [], "error": "could not be verified"}
    run = {"run_index": 0, "verdicts": [verdict(outcome == PASS)], "error": None}
    if figures:
        run["figures"] = figures
    return run


def seed(app, pid, tests, *, minutes=0, stack=testset.RUN_STACK, agent="3 pinned contracts",
         run_id=None):
    """A stored run: ``tests`` maps a test id to its repeats' outcomes (a list of
    PASS / FAIL / UNSCORED, or (outcome, figures) pairs)."""
    with app.state.sessions() as db:
        started = T0 + dt.timedelta(minutes=minutes)
        rid = run_id or f"test-set-{minutes}"
        tr = m.TestRun(project_id=pid, run_id=rid, started_at=started, finished_at=started,
                       agent_stack=stack, agent_id=agent, judge_provider="x", judge_model="y",
                       n_cases=len(tests), pass_rate=0.0, n_pass_all=0)
        db.add(tr)
        db.flush()
        for cid, reps in tests.items():
            pairs = [r if isinstance(r, tuple) else (r, None) for r in reps]
            runs = [dict(one_run(o, f), run_index=i) for i, (o, f) in enumerate(pairs)]
            n, p = len(runs), sum(1 for o, _ in pairs if o == PASS)
            db.add(m.TestCaseRow(project_id=pid, test_run_pk=tr.id, case_id=cid,
                                 name=f"Test {cid}", persona="p", goal="g", repeats=n, passed=p,
                                 pass_rate=p / n, pass_all=p == n, criteria=[], runs=runs))
        db.commit()
        return tr.id


def case_pk(app, run_pk, cid):
    with app.state.sessions() as db:
        return db.scalar(select(m.TestCaseRow.id).where(m.TestCaseRow.test_run_pk == run_pk,
                                                        m.TestCaseRow.case_id == cid))


# ------------------------------------------------------------------ counting

def test_a_test_shows_passed_of_total_and_the_bucket():
    t = repeats.tally([PASS, PASS, PASS, PASS, FAIL])
    assert t.words() == "passed 4 of 5" and t.bucket == SOME
    assert repeats.tally([PASS] * 5).bucket == EVERY
    assert repeats.tally([FAIL] * 5).bucket == NEVER


def test_a_repeat_that_could_not_be_scored_is_apart_and_never_a_pass():
    t = repeats.tally([PASS, PASS, UNSCORED])
    assert (t.passed, t.unscored) == (2, 1)
    assert t.words() == "passed 2 of 2, 1 not scored"
    assert t.bucket == SOME            # not "every time": one repeat never passed
    only = repeats.tally([UNSCORED, UNSCORED])
    assert only.bucket == NOT_SCORED and only.rate is None and only.words() == "not scored"


def test_counts_match_the_command_line_definition():
    runs = [{"error": None, "verdicts": [verdict(True), verdict(True)]},
            {"error": None, "verdicts": [verdict(True), verdict(False)]},
            {"error": "boom", "verdicts": [verdict(True)]},
            {"error": None, "verdicts": [verdict(True)]}]
    cli = [sim_test._run_passed(r) for r in runs]
    t = repeats.tally([repeats.outcome_of_run(r) for r in runs])
    assert t.passed == sum(cli) and t.judged == len(runs)
    assert (t.passed / t.total == t.rate) and (t.bucket == EVERY) == all(cli)


def test_console_call_statuses_use_the_run_queues_judged_set():
    from hotato.cloud import simrun
    for s in simrun.CASE_JUDGED:
        assert repeats.outcome_of_status(s) in (PASS, FAIL)
    assert repeats.outcome_of_status("passed") == PASS
    assert repeats.outcome_of_status("error") == FAIL
    for s in ("completed", "blocked", "queued", "running"):
        assert repeats.outcome_of_status(s) == UNSCORED


def test_repeats_are_one_to_ten():
    assert repeats.parse_repeat("5") == 5 and repeats.parse_repeat("") == 1
    assert repeats.parse_repeat("", blank_ok=True) is None
    for bad in ("0", "11", "-1", "x", "2.5"):
        with pytest.raises(repeats.RepeatError):
            repeats.parse_repeat(bad)


# ----------------------------------------------------------------- comparison

def test_compare_orders_newly_failing_then_passing_then_changed(app, alice):
    fig = lambda a, b: [(PASS, {"talk_over_s": a}), (PASS, {"talk_over_s": b})]  # noqa: E731
    a = seed(app, alice.pid, {
        "worse": [PASS] * 4 + [FAIL], "better": [FAIL] * 3 + [PASS],
        "same": [PASS] * 3, "slower": fig(0.40, 0.40) + [(PASS, {"talk_over_s": 0.4})],
        "gone": [PASS] * 3, "nofig": [(PASS, {})] * 3}, minutes=0)
    b = seed(app, alice.pid, {
        "worse": [PASS, PASS, FAIL, FAIL, FAIL], "better": [PASS] * 4,
        "same": [PASS] * 3, "slower": fig(0.90, 0.90) + [(PASS, {"talk_over_s": 0.9})],
        "new": [PASS] * 3, "nofig": [(PASS, {"talk_over_s": 0.3})] * 3}, minutes=5)
    r = alice.page(f"/p/{alice.pid}/compare?a={a}&b={b}")
    assert r.status_code == 200
    html = r.text
    assert html.index("Got worse (1)") < html.index("Got better (1)") < \
        html.index("Changed figures (2)")
    assert "passed 4 of 5" in html and "passed 2 of 5" in html
    assert "0.40 s" in html and "0.90 s" in html
    assert "not measured" in html and "0.30 s" in html      # one side never measured it
    assert "Unchanged: 1 test." in html
    assert "Only in run A (1)" in html and "Test gone" in html
    assert "Only in run B (1)" in html and "Test new" in html
    # every row links to both calls
    worse_a, worse_b = case_pk(app, a, "worse"), case_pk(app, b, "worse")
    assert f"/p/{alice.pid}/tests/{a}/cases/{worse_a}" in html
    assert f"/p/{alice.pid}/tests/{b}/cases/{worse_b}" in html
    assert 'class="stacked"' in html


def test_compare_says_when_runs_differ(app, alice):
    a = seed(app, alice.pid, {"t": [PASS]}, minutes=0, stack=testset.CI_STACK,
             agent="acme/agent main aaaa1111", run_id="ci-1")
    b = seed(app, alice.pid, {"t": [FAIL] * 5}, minutes=5, stack=testset.CI_STACK,
             agent="acme/agent main bbbb2222", run_id="ci-2")
    html = alice.page(f"/p/{alice.pid}/compare?a={a}&b={b}").text
    assert "The agent version differs: acme/agent main aaaa1111 and acme/agent main bbbb2222." in html
    assert "The number of repeats differs: 1 and 5." in html
    c = seed(app, alice.pid, {"t": [PASS] * 3}, minutes=10)
    d = seed(app, alice.pid, {"t": [PASS] * 3}, minutes=11)
    html = alice.page(f"/p/{alice.pid}/compare?a={c}&b={d}").text
    assert "could be chance" not in html and "differs" not in html


def test_unscored_tests_are_listed_apart_not_called_a_change(app, alice):
    a = seed(app, alice.pid, {"t": [PASS] * 3}, minutes=0)
    b = seed(app, alice.pid, {"t": [UNSCORED] * 3}, minutes=1)
    html = alice.page(f"/p/{alice.pid}/compare?a={a}&b={b}").text
    assert "Not scored in one run (1)" in html and "Got worse (0)" in html


def test_compare_refuses_other_projects_mixed_kinds_and_the_same_run(app, alice):
    a = seed(app, alice.pid, {"t": [PASS]}, minutes=0)
    b = seed(app, alice.pid, {"t": [PASS]}, minutes=1)
    assert alice.page(f"/p/{alice.pid}/compare?a={a}&b={a}").status_code == 400
    assert alice.page(f"/p/{alice.pid}/compare?a={a}&b=nope").status_code == 404
    other = Browser(app)
    r = other.post("/signup", {"email": "bob@example.com", "password": PW, "org_name": "Bob"},
                   form_page="/signup")
    bpid = re.search(r"/p/([0-9a-f]+)/", r.headers["location"]).group(1)
    # the address is shared inside the project only
    assert other.page(f"/p/{alice.pid}/compare?a={a}&b={b}").status_code == 404
    # a run of another project cannot be pulled into a comparison
    theirs = seed(app, bpid, {"t": [PASS]}, minutes=2, run_id="theirs")
    assert alice.page(f"/p/{alice.pid}/compare?a={a}&b={theirs}").status_code == 404
    with app.state.sessions() as db:
        sc = m.TestRun(project_id=alice.pid, run_id="console-1", started_at=T0, finished_at=T0,
                       agent_stack="vapi", agent_id="x", judge_provider="x", judge_model="y",
                       n_cases=0, pass_rate=0.0, n_pass_all=0)
        db.add(sc)
        db.commit()
        sc_pk = sc.id
    r = alice.page(f"/p/{alice.pid}/compare?a={a}&b={sc_pk}")
    assert r.status_code == 400 and "not of the same test set" in r.text
    assert alice.page(f"/p/{alice.pid}/compare").status_code == 200


def test_the_comparison_address_is_shown_for_sharing(app, alice):
    a = seed(app, alice.pid, {"t": [PASS]}, minutes=0)
    b = seed(app, alice.pid, {"t": [PASS]}, minutes=1)
    html = alice.page(f"/p/{alice.pid}/compare?a={a}&b={b}").text
    assert f"/p/{alice.pid}/compare?a={a}&amp;b={b}" in html or \
        f"/p/{alice.pid}/compare?a={a}&b={b}" in html
    assert "people in this project" in html


# ------------------------------------------------------- test set page and CI

def test_the_set_page_lists_ci_runs_marked_as_such_with_their_tallies(app, alice):
    seed(app, alice.pid, {"a": [PASS] * 5, "b": [PASS, FAIL, PASS], "c": [FAIL] * 2},
         minutes=0)
    seed(app, alice.pid, {"a": [PASS], "b": [FAIL]}, minutes=3, stack=testset.CI_STACK,
         agent="acme/agent main abcd1234", run_id="ci-77")
    html = alice.page(f"/p/{alice.pid}/testset").text
    assert "ci-77" in html and ">CI</span>" in html and "test-set-0" in html
    tests = repeats.summary
    with app.state.sessions() as db:
        rows = repeats.set_runs(db, alice.pid)
    assert [r["source"] for r in rows] == ["CI", "Test set"]
    assert rows[1]["summary"]["counts"] == {EVERY: 1, SOME: 1, NEVER: 1, NOT_SCORED: 0}
    assert tests([]) ["tests"] == 0


def test_the_run_page_says_how_many_tests_passed_every_time(app, alice):
    pk = seed(app, alice.pid, {"a": [PASS] * 5, "b": [PASS, FAIL, PASS, PASS, PASS],
                               "c": [FAIL] * 5, "d": [UNSCORED] * 5}, minutes=0)
    html = alice.page(f"/p/{alice.pid}/tests/{pk}").text
    assert "1 passed every time, 1 some of the time, 1 never, 1 not scored" in html
    assert "passed 4 of 5" in html and "not scored" in html
    single = seed(app, alice.pid, {"a": [PASS], "b": [FAIL]}, minutes=1)
    assert "How often each test passed" not in alice.page(f"/p/{alice.pid}/tests/{single}").text


# ------------------------------------------------------- groups and the run

def pin_two(app, alice):
    for cid in ("pin-1", "pin-2"):
        push(alice, event(cid, score=0.0, incidents=[BARGE]))
        keep_recording(app, cid)
        page = f"/p/{alice.pid}/calls/{call_pk(app, cid)}"
        r = alice.post(f"{page}/testset", {"expect": "yield", "at_s": "1.99"}, form_page=page)
        assert r.status_code == 303, r.text
    with app.state.sessions() as db:
        return [it.id for it in testset.items(db, alice.pid)]


def test_groups_are_named_assigned_and_deleted(app, alice):
    ids = pin_two(app, alice)
    g = f"/p/{alice.pid}/testset/groups"
    assert alice.post(g, {"name": "  Barge   in "}, form_page=g).status_code == 303
    r = alice.post(g, {"name": "Barge in"}, form_page=g)
    assert r.status_code == 400 and "exists" in r.text
    assert alice.post(g, {"name": ""}, form_page=g).status_code == 400
    with app.state.sessions() as db:
        (grp,) = repeats.groups(db, alice.pid)
    assert grp.name == "Barge in"
    r = alice.post(f"{g}/assign", {f"group-{ids[0]}": grp.id, f"group-{ids[1]}": ""}, form_page=g)
    assert r.status_code == 303
    with app.state.sessions() as db:
        assert repeats.group_sizes(db, alice.pid) == {grp.id: 1}
        assert repeats.group_item_ids(db, grp) == [ids[0]]
    assert "Barge in" in alice.page(g).text
    assert alice.post(f"{g}/{grp.id}/delete", {}, form_page=g).status_code == 303
    with app.state.sessions() as db:
        assert repeats.groups(db, alice.pid) == [] and repeats.group_of_items(db, alice.pid) == {}


def test_a_run_repeats_every_test_and_can_cover_one_group(app, alice):
    ids = pin_two(app, alice)
    g = f"/p/{alice.pid}/testset/groups"
    alice.post(g, {"name": "First"}, form_page=g)
    with app.state.sessions() as db:
        (grp,) = repeats.groups(db, alice.pid)
    alice.post(f"{g}/assign", {f"group-{ids[0]}": grp.id}, form_page=g)
    # the total is shown before anything starts, and nothing starts without the confirm
    r = alice.page(f"/p/{alice.pid}/testset/repeat?repeats=3&group={grp.id}")
    assert "3 checks" in r.text and "1 test in the group First, each run 3 times" in r.text
    r = alice.page(f"/p/{alice.pid}/testset/repeat?repeats=4")
    assert "8 checks" in r.text
    form = f"/p/{alice.pid}/testset"
    start = {"repeats": "3", "group": grp.id}
    r = alice.post(f"{form}/repeat", start, form_page=f"{form}/repeat?repeats=3&group={grp.id}")
    assert r.status_code == 303 and "/testset/repeat?" in r.headers["location"]
    r = alice.post(f"{form}/repeat", dict(start, confirm="1"), form_page=form)
    assert r.status_code == 303 and "job=" in r.headers["location"]
    with app.state.sessions() as db:
        info = db.scalar(select(repeats.RunInfo).where(repeats.RunInfo.group_name == "First"))
        run = db.get(m.TestRun, info.test_run_pk)
        (case,) = db.scalars(select(m.TestCaseRow).where(m.TestCaseRow.test_run_pk == run.id))
    assert case.case_id == "call-pin-1-2000ms" and case.repeats == 3 and len(case.runs) == 3
    assert info.repeats == 3 and info.group_name == "First"
    assert case.passed == 0 and case.pass_all is False
    html = alice.page(f"/p/{alice.pid}/tests/{run.id}").text
    assert "passed 0 of 3" in html and "Never passed" not in html and "never" in html
    assert "Group First" in alice.page(f"/p/{alice.pid}/testset").text
    # the whole set, repeated twice
    alice.post(f"{form}/repeat", {"repeats": "2", "confirm": "1"}, form_page=form)
    with app.state.sessions() as db:
        full = db.get(m.TestRun, db.scalar(select(repeats.RunInfo.test_run_pk).where(
            repeats.RunInfo.repeats == 2, repeats.RunInfo.group_name.is_(None))))
        assert full.n_cases == 2 and all(c.repeats == 2 for c in db.scalars(
            select(m.TestCaseRow).where(m.TestCaseRow.test_run_pk == full.id)))


def test_the_limits_apply_to_repeated_runs(app, alice, monkeypatch):
    pin_two(app, alice)
    form = f"/p/{alice.pid}/testset"
    for bad in ("0", "11", "abc"):
        r = alice.post(f"{form}/repeat", {"repeats": bad, "confirm": "1"}, form_page=form)
        assert r.status_code == 400 and "from 1 to 10" in r.text
    monkeypatch.setattr(repeats, "MAX_CHECKS", 5)
    r = alice.post(f"{form}/repeat", {"repeats": "3", "confirm": "1"}, form_page=form)
    assert r.status_code == 400 and "6 checks; a run holds at most 5" in r.text
    r = alice.post(f"{form}/repeat", {"repeats": "2", "group": "gone", "confirm": "1"},
                   form_page=form)
    assert r.status_code == 400 and "no longer exists" in r.text


def test_a_viewer_cannot_start_or_group(app, alice):
    pin_two(app, alice)
    from tests.test_cloud_callpage import member
    v = member(app, alice, role="viewer", email="vera@example.com")
    form = f"/p/{alice.pid}/testset"
    assert v.page(f"{form}/groups").status_code == 200
    assert v.page(f"{form}/repeat?repeats=2").status_code == 403
    csrf = v.csrf(f"{form}/groups")
    for path in (f"{form}/repeat", f"{form}/groups", f"{form}/groups/assign"):
        assert v.c.post(path, data={"csrf_token": csrf, "name": "x"}).status_code == 403, path


def test_a_contract_that_cannot_be_verified_is_not_scored_and_not_a_pass(app, alice):
    pin_two(app, alice)
    with app.state.sessions() as db:
        for it in testset.items(db, alice.pid):
            shutil.rmtree(testset.bundle_dir(app.state.settings, it))
    form = f"/p/{alice.pid}/testset"
    alice.post(f"{form}/repeat", {"repeats": "2", "confirm": "1"}, form_page=form)
    with app.state.sessions() as db:
        run = db.get(m.TestRun, db.scalar(select(repeats.RunInfo.test_run_pk).where(repeats.RunInfo.repeats == 2)))
        tests = repeats.tests_of_run(db, run)
    assert tests and all(t.tally.bucket == NOT_SCORED and t.tally.passed == 0 for t in tests)
