"""The daily turn-taking benchmark runner (bench/run_bench.py): aggregation, the
results and history files against their schemas, and a full run through the
leaderboard harness with a fake stack command (simulated agent, no network)."""
import importlib.util
import json
import os
import sys
import textwrap

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BENCH = os.path.join(ROOT, "bench")

pytestmark = pytest.mark.skipif(not os.path.isfile(os.path.join(BENCH, "run_bench.py")),
                                reason="bench/ is not in this tree")


@pytest.fixture(scope="module")
def rb():
    spec = importlib.util.spec_from_file_location("run_bench", os.path.join(BENCH, "run_bench.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _schema(name):
    with open(os.path.join(BENCH, "schema", name), encoding="utf-8") as fh:
        return json.load(fh)


def _validate(doc, name):
    jsonschema = pytest.importorskip("jsonschema")
    jsonschema.validate(doc, _schema(name))


def _probe(kind, status="scored", reason=None, **metrics):
    p = {"kind": kind, "status": status, "metrics": metrics}
    if reason:
        p["reason"] = reason
    return p


def test_percentile_nearest_rank(rb):
    assert rb.percentile([], 50) is None
    assert rb.percentile([3.0], 95) == 3.0
    vals = [float(i) for i in range(1, 21)]
    assert rb.percentile(vals, 50) == 10.0
    assert rb.percentile(vals, 95) == 19.0


def test_summary_metrics(rb):
    row = {"runs": [
        {"scenario": "barge-in", "probes": [
            _probe("yield", yielded=True, time_to_yield_sec=0.4, talk_over_sec=0.4),
            _probe("reply", cut_in=False, response_gap_sec=1.2)]},
        {"scenario": "barge-in", "probes": [
            _probe("yield", yielded=True, time_to_yield_sec=1.4, talk_over_sec=1.4),
            _probe("reply", status="not_scorable", reason="no agent response onset after the caller's turn")]},
        {"scenario": "backchannel", "probes": [_probe("hold", held=False), _probe("hold", held=True)]},
        {"scenario": "long-pause", "probes": [_probe("pause", pause_held=True),
                                              _probe("reply", cut_in=True, response_gap_sec=0.1)]},
    ]}
    m = rb.summarize_target(row)
    assert m["talk_over_sec"]["n"] == 2 and m["talk_over_sec"]["p50_sec"] == 0.4
    assert m["time_to_yield_sec"]["p95_sec"] == 1.4
    assert m["false_barge_in_rate"] == {"n": 3, "k": 1, "rate": 0.333}
    assert m["response_gap_sec"]["n"] == 2
    assert m["cut_in_rate"]["k"] == 1
    # passes: yield 0.4, reply 1.2, hold True, pause True = 4 of 7 scored + 1 missing reply
    assert m["pass_rate"] == {"n": 8, "k": 4, "rate": 0.5}
    assert m["probes"] == {"total": 8, "scored": 7, "no_reply": 1, "agent_not_speaking": 0,
                           "failed_unscorable_calls": 0}
    assert m["calls_excluded_capture_failed"] == 0


def test_unscorable_call_fails_every_probe_capture_failed_is_left_out(rb):
    row = {"runs": [
        {"scenario": "barge-in", "status": "scored", "probes": [
            _probe("yield", yielded=True, time_to_yield_sec=0.4, talk_over_sec=0.4),
            _probe("reply", cut_in=False, response_gap_sec=1.0)]},
        # the agent never spoke: hotato could not score the call -> both probes fail
        {"scenario": "barge-in", "status": "not_scorable", "probes": []},
        # the rig failed to capture: left out of the pass rate
        {"scenario": "barge-in", "status": "capture_failed", "probes": []},
    ]}
    m = rb.summarize_target(row, {"barge-in": 2})
    assert m["pass_rate"] == {"n": 4, "k": 2, "rate": 0.5}
    assert m["probes"]["failed_unscorable_calls"] == 2
    assert m["calls_excluded_capture_failed"] == 1


def test_stack_error_call_fails_all_probes_even_if_they_scored(rb):
    row = {"runs": [{"scenario": "long-pause", "status": "scored", "stack_error": "RuntimeError: x",
                     "probes": [_probe("pause", pause_held=True),
                                _probe("reply", cut_in=False, response_gap_sec=0.5)]}]}
    m = rb.summarize_target(row, {"long-pause": 2})
    assert m["pass_rate"] == {"n": 2, "k": 0, "rate": 0.0}
    assert m["false_barge_in_rate"]["n"] == 0
    assert m["failed_calls"]["stack_error"] == 1


def test_agent_not_speaking_fails_yield_and_hold(rb):
    reason = "agent was not talking at the caller's onset"
    row = {"runs": [{"scenario": "backchannel", "status": "scored", "probes": [
        _probe("hold", held=True), _probe("hold", status="not_scorable", reason=reason)]}]}
    m = rb.summarize_target(row, {"backchannel": 2})
    assert m["pass_rate"] == {"n": 2, "k": 1, "rate": 0.5}
    assert m["probes"]["agent_not_speaking"] == 1


@pytest.fixture(scope="module")
def silent_runs(tmp_path_factory):
    """The harness's own run rows for a silent agent (caller audio only) in every scenario."""
    import wave

    np = pytest.importorskip("numpy")

    from hotato.leaderboard import battery as B
    from hotato.leaderboard import harness as H
    from hotato.leaderboard import targets as T

    tmp = tmp_path_factory.mktemp("silent")
    bat = tmp / "bat"
    H.write_battery(str(bat), B.battery())
    rec = tmp / "rec"
    for sid in B.scenario_ids():
        with wave.open(str(bat / sid / "caller.wav"), "rb") as w:
            sr, ch = w.getframerate(), w.getnchannels()
            x = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).reshape(-1, ch)[:, 0]
        (rec / sid).mkdir(parents=True)
        with wave.open(str(rec / sid / "r01.wav"), "wb") as o:
            o.setnchannels(2)
            o.setsampwidth(2)
            o.setframerate(sr)
            o.writeframes(np.stack([x, np.zeros_like(x)], 1).astype(np.int16).tobytes())
    tg = T.validate_targets({"schema": T.TARGETS_SCHEMA, "targets": [{
        "id": "silent", "platform": "p", "config_rule": "default",
        "adapter": {"kind": "recordings", "dir": str(rec)}}]})
    res = H.run(tg, str(tmp / "out"), repeats=1, run_date="2026-12-02")
    pps = {sc["id"]: len(sc["probes"]) for sc in res["battery"]["scenarios"]}
    return res["targets"][0], pps


def test_silent_agent_fails_every_scenario(rb, silent_runs):
    row, pps = silent_runs
    assert len({r["scenario"] for r in row["runs"]}) == 6
    m = rb.summarize_target(row, pps)
    assert m["pass_rate"]["k"] == 0 and m["pass_rate"]["rate"] == 0.0
    assert m["pass_rate"]["n"] == sum(pps.values())
    assert m["false_barge_in_rate"]["n"] == 0  # no hold or pause pass counted
    for sid in pps:  # each scenario alone fails too
        one = rb.summarize_target({"runs": [r for r in row["runs"] if r["scenario"] == sid]}, pps)
        assert one["pass_rate"]["rate"] == 0.0, sid
        assert one["false_barge_in_rate"]["n"] == 0, sid


def test_silent_agent_with_stack_error_sidecar_fails(rb, silent_runs):
    row, pps = silent_runs
    runs = [dict(r, stack_error="ImportError: x") for r in row["runs"]]
    m = rb.summarize_target({"runs": runs}, pps)
    assert m["pass_rate"]["k"] == 0 and m["failed_calls"]["stack_error"] == 6


def test_pass_rules_state_the_denominator(rb):
    assert {"unscorable_call", "capture_failed", "agent_not_speaking"} <= set(rb.PASS_RULES)
    assert "complete: false" in rb.PASS_RULES["capture_failed"]


def test_history_merge_replaces_same_day(rb):
    def res(date, gap):
        return {"date": date, "finished": date + "T08:00:00+00:00", "repeats": 5,
                "profile": {"profile": "google"}, "battery": {"version": "1"}, "complete": True,
                "stacks": [{"id": "pipecat", "version": "1.0", "calls": {"scored": 1, "total": 1, "capture_failed": 0},
                            "metrics": {"talk_over_sec": {"p50_sec": 0.5},
                                        "time_to_yield_sec": {"p50_sec": 0.5},
                                        "false_barge_in_rate": {"rate": 0.0},
                                        "response_gap_sec": {"p50_sec": gap, "p95_sec": gap},
                                        "pass_rate": {"rate": 1.0}}}]}
    h = rb.merge_history(None, res("2026-12-01", 1.0))
    h = rb.merge_history(h, res("2026-12-02", 2.0))
    h = rb.merge_history(h, res("2026-12-02", 3.0))
    assert [(r["date"], r["response_gap_p50_sec"]) for r in h["rows"]] == [("2026-12-01", 1.0), ("2026-12-02", 3.0)]
    _validate(h, "history.v1.json")


def test_worst_case_under_day_cap(rb):
    assert rb.worst_case_usd(len(rb.STACKS), 5) < 2.0


FAKE_STACK = textwrap.dedent('''
    """Fake stack: the leaderboard's simulated agent, written where a real call would be."""
    import argparse, json, sys
    from hotato.leaderboard import battery, sim
    ap = argparse.ArgumentParser()
    ap.add_argument("--scenario-json"); ap.add_argument("--out-wav")
    ap.add_argument("--callers"); ap.add_argument("--profile")
    a = ap.parse_args()
    sid = json.load(open(a.scenario_json))["id"]
    doc = battery.battery()
    sc = battery.get_scenario(doc, sid)
    prof = sim.validate_profile({"yield_sec": 0.5, "endpoint_sec": 0.7, "reprompt_sec": 4.0, "jitter_sec": 0.02})
    tl = sim.simulate_call(sc, prof, seed=7, max_anchor_wait_sec=float(doc["constants"]["max_anchor_wait_sec"]))
    sim.render_call(tl, a.out_wav, sample_rate=int(doc["constants"]["render_sample_rate"]), seed=7)
    import os
    side = {"duration_sec": 10.0, "agent": "fake", "max_tick_lag_sec": 0.0}
    if os.environ.get("FAKE_STACK_ERROR"):
        side["stack_error"] = os.environ["FAKE_STACK_ERROR"]
    json.dump(side, open(a.out_wav + ".json", "w"))
''')


def test_full_run_with_fake_stack(rb, tmp_path, monkeypatch):
    script = tmp_path / "fake_stack.py"
    script.write_text(FAKE_STACK)
    monkeypatch.setitem(rb.STACKS, "fake", {"label": "Fake", "script": str(script), "pip": [],
                                            "version_package": "fake"})
    monkeypatch.setattr(rb, "ensure_venv", lambda s, root, install, log: {
        "python": sys.executable, "version": "0.0.1", "packages": {"fake": "0.0.1"}})
    monkeypatch.setattr(rb, "start_shim", lambda *a, **k: None)
    monkeypatch.setenv("PYTHONPATH", os.path.join(ROOT, "src") + os.pathsep + os.environ.get("PYTHONPATH", ""))
    out = tmp_path / "results"
    args = rb.argparse.Namespace(
        profile="local", stacks="fake", repeats=1, scenarios="barge-in,backchannel", date="2026-12-02",
        venv_root=str(tmp_path / "v"), install=False, shim_python=None, work_dir=str(tmp_path / "work"),
        fresh=True, results_dir=str(out), call_timeout=120)
    res = rb.run(args)
    assert res["stacks"][0]["id"] == "fake"
    assert res["stacks"][0]["calls"]["scored"] == 2
    assert res["stacks"][0]["metrics"]["talk_over_sec"]["n"] == 1
    assert res["cost"]["calls"] == 2
    for name in ("2026-12-02.json", "latest.json", "history.json"):
        assert (out / name).is_file()
    _validate(json.loads((out / "latest.json").read_text()), "results.v1.json")
    _validate(json.loads((out / "history.json").read_text()), "history.v1.json")
    assert res["complete"] is True and res["capture_failed"] == 0


def test_sidecar_stack_error_reaches_the_summary(rb, tmp_path, monkeypatch):
    script = tmp_path / "fake_stack.py"
    script.write_text(FAKE_STACK)
    monkeypatch.setitem(rb.STACKS, "fake", {"label": "Fake", "script": str(script), "pip": [],
                                            "version_package": "fake"})
    monkeypatch.setattr(rb, "ensure_venv", lambda s, root, install, log: {
        "python": sys.executable, "version": "0.0.1", "packages": {}})
    monkeypatch.setattr(rb, "start_shim", lambda *a, **k: None)
    monkeypatch.setenv("PYTHONPATH", os.path.join(ROOT, "src") + os.pathsep + os.environ.get("PYTHONPATH", ""))
    monkeypatch.setenv("FAKE_STACK_ERROR", "RuntimeError: boom")
    args = rb.argparse.Namespace(
        profile="local", stacks="fake", repeats=1, scenarios="barge-in", date="2026-12-02",
        venv_root=str(tmp_path / "v"), install=False, shim_python=None, work_dir=str(tmp_path / "work"),
        fresh=True, results_dir=str(tmp_path / "results"), call_timeout=120)
    res = rb.run(args)
    s = res["stacks"][0]
    assert s["stack_errors"] == 1
    assert s["metrics"]["failed_calls"]["stack_error"] == 1
    assert s["metrics"]["pass_rate"]["k"] == 0
    _validate(res, "results.v1.json")


def test_rig_capture_failure_marks_the_run_incomplete(rb, tmp_path, monkeypatch):
    script = tmp_path / "broken_rig.py"
    script.write_text("import sys; sys.exit(3)\n")
    monkeypatch.setitem(rb.STACKS, "broken", {"label": "Broken", "script": str(script), "pip": [],
                                              "version_package": "broken"})
    monkeypatch.setattr(rb, "ensure_venv", lambda s, root, install, log: {
        "python": sys.executable, "version": "0.0.1", "packages": {}})
    monkeypatch.setattr(rb, "start_shim", lambda *a, **k: None)
    args = rb.argparse.Namespace(
        profile="local", stacks="broken", repeats=1, scenarios="barge-in", date="2026-12-02",
        venv_root=str(tmp_path / "v"), install=False, shim_python=None, work_dir=str(tmp_path / "work"),
        fresh=True, results_dir=str(tmp_path / "results"), call_timeout=60)
    res = rb.run(args)
    assert res["complete"] is False and res["capture_failed"] == 1
    assert res["stacks"][0]["metrics"]["pass_rate"]["n"] == 0
    _validate(res, "results.v1.json")
    hist = json.loads((tmp_path / "results" / "history.json").read_text())
    assert hist["rows"][0]["complete"] is False


def test_results_dir_holds_no_committed_run():
    """bench/results/ is written by runs, never committed; the local dry run lives in
    bench/dry-runs/ with a README saying what it is."""
    d = os.path.join(BENCH, "results")
    if os.path.isdir(d):
        assert not [f for f in os.listdir(d) if f.endswith(".json")]
    dry = os.path.join(BENCH, "dry-runs", "2026-12-02-local")
    if os.path.isdir(dry):
        with open(os.path.join(dry, "README.md"), encoding="utf-8") as fh:
            assert "NOT the benchmark result" in fh.read()
