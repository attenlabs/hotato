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
    assert m["probes"] == {"total": 8, "scored": 7, "no_reply": 1}


def test_history_merge_replaces_same_day(rb):
    def res(date, gap):
        return {"date": date, "finished": date + "T08:00:00+00:00", "repeats": 5,
                "profile": {"profile": "google"}, "battery": {"version": "1"},
                "stacks": [{"id": "pipecat", "version": "1.0", "calls": {"scored": 1, "total": 1},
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
    json.dump({"duration_sec": 10.0, "agent": "fake", "max_tick_lag_sec": 0.0}, open(a.out_wav + ".json", "w"))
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


def test_committed_results_match_schema():
    d = os.path.join(BENCH, "results")
    if not os.path.isfile(os.path.join(d, "latest.json")):
        pytest.skip("no committed results")
    with open(os.path.join(d, "latest.json"), encoding="utf-8") as fh:
        _validate(json.load(fh), "results.v1.json")
    with open(os.path.join(d, "history.json"), encoding="utf-8") as fh:
        _validate(json.load(fh), "history.v1.json")
