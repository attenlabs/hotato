"""scripts/mutcheck_shadow.py: the mutcheck step of `make ready` and its judge.

The labelled fixture is replayed against a stub of the judge that returns the answers the judge gave on
9 Dec 2026; one live call runs only when the judge answers on this machine.
"""
from __future__ import annotations

import importlib.util
import json
import os
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("mutcheck_shadow", ROOT / "scripts" / "mutcheck_shadow.py")
ms = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ms)

FIX = json.loads((ROOT / "tests" / "data" / "mutcheck_cases.json").read_text())
CASES = FIX["cases"]


def stub_from_fixture(field="judge_p_v2"):
    by_state = {ms.state_for(c): c[field] for c in CASES}
    seen = []

    def judge(states):
        seen.append(list(states))
        return [by_state[s] for s in states]
    judge.seen = seen
    return judge


def test_fixture_is_labelled_and_large_enough():
    assert len(CASES) >= 20
    assert {c["label"] for c in CASES} == {"yes", "no"}
    assert all(c["why"] and c["kind"] and c["file"] for c in CASES)


def test_replay_threshold_matches_recorded_calibration():
    """At the shipped cut, the recorded answers flag no non-guard and find most guards."""
    judge = stub_from_fixture()
    ps = judge([ms.state_for(c) for c in CASES])
    flagged = [c for c, p in zip(CASES, ps) if p >= ms.THRESHOLD]
    assert flagged and all(c["label"] == "yes" for c in flagged)          # precision 1.0 at the cut
    guards = [c for c in CASES if c["label"] == "yes"]
    assert len(flagged) / len(guards) >= 0.6                             # recall recorded: 11 / 16
    acc = sum((p >= ms.THRESHOLD) == (c["label"] == "yes") for c, p in zip(CASES, ps)) / len(CASES)
    assert acc >= 0.85


def test_rule_floor_decides_guard_files_and_judge_is_only_a_note():
    judge = stub_from_fixture()
    rows = ms.classify(CASES, judge=judge)
    assert len(judge.seen) == 1 and len(judge.seen[0]) == len(CASES)     # one batch call
    for c, r in zip(CASES, rows):
        if ms.GUARD_PATH.search(c["file"]):
            assert r["cls"] == "guard (rule)" and r["rule"] == "guard-file"   # the judge's p logged, not used
            assert r["judge_p"] == c["judge_p_v2"]
        else:
            assert r["cls"] == "advisory"                                     # the judge never decides
            assert r["judge_note"] == ("guard-like" if c["judge_p_v2"] >= ms.THRESHOLD else "below-cut")


def test_weak_class_is_carried_by_the_rule_floor():
    weak = [c for c in CASES if c["id"] in ("seed-13", "seed-19")]
    assert len(weak) == 2
    for c in weak:
        assert c["label"] == "yes" and c["judge_p_v2"] < ms.THRESHOLD and ms.GUARD_PATH.search(c["file"])


def test_judge_down_is_unjudged_and_never_blocks():
    rows = ms.classify([dict(CASES[-1], file="pkg/util.py")], judge=lambda states: None)
    assert rows[0]["cls"] == "advisory" and rows[0]["judge_note"] == "unjudged" and rows[0]["judge_p"] is None


def test_judge_exception_is_unjudged_not_a_crash():
    def boom(states):
        raise RuntimeError("judge exploded")
    rows = ms.classify([dict(CASES[-1], file="pkg/util.py"), dict(CASES[-1], file="src/hotato/cloud/redact.py")],
                       judge=boom)
    assert [r["judge_note"] for r in rows] == ["unjudged", "unjudged"]
    assert [r["cls"] for r in rows] == ["advisory", "guard (rule)"]      # the rule floor still holds


def test_guard_path_matches_whole_file_names_not_substrings():
    for yes in ("ci/action/gate.py", "gate.py", "scripts/check_dist_no_leak.py", "src/hotato/scangate.py"):
        assert ms.GUARD_PATH.search(yes), yes
    for no in ("src/hotato/aggregate.py", "src/hotato/investigate.py", "pkg/gate.py.bak", "src/hotato/gates.py",
               "scripts/leak_notes.py", "pkg/mygate.py"):
        assert not ms.GUARD_PATH.search(no), no


def test_cut_is_inclusive_and_a_short_answer_list_is_unjudged():
    two = [dict(CASES[-1], file="pkg/a.py"), dict(CASES[-1], file="pkg/b.py")]
    rows = ms.classify(two, judge=lambda s: [ms.THRESHOLD])          # one answer for two survivors
    assert [r["judge_note"] for r in rows] == ["guard-like", "unjudged"]
    assert [r["cls"] for r in rows] == ["advisory", "advisory"]


def test_no_survivor_asks_nothing_and_a_missing_file_has_no_context(monkeypatch):
    monkeypatch.setenv("DECIDE_URL", "http://127.0.0.1:9")           # nothing listens: a call would be None
    assert ms.ask_judge([]) == []
    assert ms.context_for(ROOT, "HEAD", "no/such/file.py", 3) == ""
    if (ROOT / ".git").exists():                                       # an sdist tree has no git history
        assert "3: " in ms.context_for(ROOT, "HEAD", "scripts/mutcheck_shadow.py", 3)


def test_changed_tests_are_only_test_files(tmp_path):
    assert ms.TEST_PATH.search("tests/data/mutcheck_cases.json")
    src, tests = ms.changed(ROOT, "HEAD")
    assert all(Path(t).name.startswith("test_") for t in tests)


def test_missing_mutcheck_is_not_run(monkeypatch, tmp_path):
    monkeypatch.setenv("MUTCHECK_BIN", str(tmp_path / "absent"))
    verdict, why = ms.run_mutcheck(ROOT, "HEAD", ["tests/test_mutcheck_shadow.py"], "python3", 10)
    assert verdict is None and why == "mutcheck not found"


def test_mutcheck_is_found_by_name_or_under_projects(monkeypatch, tmp_path):
    monkeypatch.delenv("MUTCHECK_BIN", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    assert ms.find_mutcheck() == ""
    tool = tmp_path / "Projects" / "a-checkout" / "bin" / "mutcheck"
    tool.parent.mkdir(parents=True)
    tool.write_text("")
    assert Path(ms.find_mutcheck()) == tool
    monkeypatch.setenv("MUTCHECK_BIN", "/opt/mutcheck")
    assert ms.find_mutcheck() == "/opt/mutcheck"


def _verdict(files):
    surv = [dict(file=f, line=3, func="f", kind="negate-if", original="x", mutant="not (x)", context="3: if x:")
            for f in files]
    return {"exit": 1 if surv else 0, "tested": 5, "killed": 5 - len(surv), "survived": surv, "coverage": "full"}


@pytest.fixture
def env(tmp_path, monkeypatch):
    for k in ("HOTATO_MUTCHECK_MODE", "HOTATO_MUTCHECK_OVERRIDE", "MUTCHECK"):
        monkeypatch.delenv(k, raising=False)
    log = tmp_path / "shadow.jsonl"
    monkeypatch.setenv("MUTCHECK_LOG", str(log))
    monkeypatch.chdir(ROOT)
    return tmp_path, log


def _records(log):
    return [json.loads(x) for x in log.read_text().splitlines()]


def test_shadow_never_blocks_and_logs_judge_next_to_current_behaviour(env):
    tmp, log = env
    out = tmp / "line"
    rc = ms.main(["--out", str(out)], verdict=_verdict(["scripts/check_dist_no_leak.py", "pkg/util.py"]),
                 judge=lambda s: [0.3, 0.9])
    assert rc == 0
    recs = _records(log)
    assert [r["cls"] for r in recs] == ["guard (rule)", "advisory"]
    assert recs[1]["judge_note"] == "guard-like"
    assert recs[0]["would_block_live"] is True and recs[1]["would_block_live"] is False
    assert all(r["current_behaviour"] == "stamp written, ready not blocked (shadow)" for r in recs)
    assert recs[1]["judge_p"] == 0.9 and recs[1]["judge_answer"] is True and recs[1]["threshold"] == ms.THRESHOLD
    assert out.read_text().startswith("mutcheck: 5 tested, 3 killed, 2 survived")


def test_live_blocks_only_on_guard_files_and_override_is_logged(env, monkeypatch):
    tmp, log = env
    monkeypatch.setenv("HOTATO_MUTCHECK_MODE", "live")
    assert ms.main([], verdict=_verdict(["pkg/util.py"]), judge=lambda s: [0.99]) == 0   # the judge cannot block
    assert ms.main([], verdict=_verdict(["scripts/truth_check.py"]), judge=lambda s: [0.01]) == 1  # nor lift
    monkeypatch.setenv("HOTATO_MUTCHECK_OVERRIDE", "equivalent mutant, see PR")
    assert ms.main([], verdict=_verdict(["scripts/truth_check.py"]), judge=lambda s: None) == 0
    assert _records(log)[-1]["override"] == "equivalent mutant, see PR"


def test_not_run_and_skip_paths_fail_open(env, monkeypatch):
    tmp, log = env
    out = tmp / "line"
    assert ms.main(["--out", str(out)], verdict={"exit": 2, "evidence": ["baseline run could not complete"]}) == 0
    assert out.read_text().startswith("mutcheck: not run (baseline run could not complete")
    monkeypatch.setenv("MUTCHECK", "0")
    assert ms.main(["--out", str(out)]) == 0
    assert out.read_text().strip() == "mutcheck: skipped (MUTCHECK=0)"
    assert {r["event"] for r in _records(log)} == {"not-run", "skipped"}


def _judge_up():
    url = os.environ.get("DECIDE_URL", "http://127.0.0.1:8102").rstrip("/") + "/health"
    try:
        with urllib.request.urlopen(url, timeout=2) as r:
            return r.status == 200
    except OSError:
        return False


@pytest.mark.skipif(not _judge_up(), reason="the judge is not answering on this machine")
def test_live_judge_orders_a_clear_guard_above_a_clear_non_guard():
    guard = next(c for c in CASES if c["id"] == "seed-00")
    plain = next(c for c in CASES if c["id"] == "seed-47")
    ps = ms.ask_judge([ms.state_for(guard), ms.state_for(plain)])
    assert ps is not None and len(ps) == 2
    assert ps[0] >= ms.THRESHOLD > ps[1]
