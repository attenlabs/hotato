"""The turn-taking leaderboard harness (hotato.leaderboard), end to end on
simulated two-channel calls: battery, adapters, measurement, aggregation,
results file, HTML fragment, CLI, and the method doc's lockstep with the code."""

from __future__ import annotations

import json
import os
import shutil
import sys

import pytest

from hotato import __version__, simulate
from hotato import caller as caller_mod
from hotato import scenario as scn
from hotato._engine.audio import write_wav
from hotato.leaderboard import battery as B
from hotato.leaderboard import harness as H
from hotato.leaderboard import measure as M
from hotato.leaderboard import page as P
from hotato.leaderboard import sim as S
from hotato.leaderboard import targets as T
from hotato.leaderboard.__main__ import main as lb_main

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUN_DATE = "2026-12-01"


@pytest.fixture(scope="module")
def full_run(tmp_path_factory):
    out = tmp_path_factory.mktemp("lb-full")
    targets = T.validate_targets(T.example_targets())
    results = H.run(targets, str(out), repeats=3, run_date=RUN_DATE)
    return out, results


def _target(results, tid):
    return next(t for t in results["targets"] if t["id"] == tid)


def _walk_keys(obj):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield k
            yield from _walk_keys(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk_keys(v)


# --- battery ---------------------------------------------------------------

def test_battery_is_versioned_and_has_the_six_scenarios():
    doc = B.battery()
    assert doc["version"] == B.BATTERY_VERSION
    assert doc["id"] == "turn-taking"
    assert B.scenario_ids() == ["barge-in", "backchannel", "long-pause",
                                "correction", "rapid-turns", "silence"]
    assert B.battery_sha256() == B.battery_sha256(B.battery())
    assert len(B.battery_sha256()) == 64


def test_battery_scenarios_are_valid_scenario_v1_docs_that_simulate_renders():
    for sc in B.battery()["scenarios"]:
        doc = scn.validate_scenario_doc(sc["scenario"])
        rendered = simulate.render(doc, 0)
        scripted = [s for s in rendered["transcript"]["segments"] if s["kind"] == "scripted"]
        assert len(scripted) == len(doc["caller"]["script"])
        assert len(sc["turn_durations_sec"]) == len(scripted)
        assert all(d > 0 for d in sc["turn_durations_sec"])


def test_barge_in_carries_a_reactive_caller_plan():
    sc = B.get_scenario(B.battery(), "barge-in")
    plan = caller_mod.validate_plan(sc["caller_plan"])
    assert plan["metadata"]["kind"] == "reactive_barge_in"
    assert plan["metadata"]["delay_ms"] == 2000
    assert "caller_plan" not in B.get_scenario(B.battery(), "backchannel")


def test_headline_columns_reference_measured_metrics():
    doc = B.battery()
    for col in doc["headline"]:
        sc = B.get_scenario(doc, col["scenario"])
        metrics = {m for p in sc["probes"] for m in B.PROBE_METRICS[p["kind"]]}
        assert col["metric"] in metrics
        assert col["metric"] in B.METRIC_INFO


# --- simulated agent + measurement -------------------------------------------

def test_simulated_call_is_deterministic_and_measured_turns_match(tmp_path):
    doc = B.battery()
    sc = B.get_scenario(doc, "long-pause")
    c = doc["constants"]
    tl1 = S.simulate_call(sc, {"jitter_sec": 0.1}, seed=7, max_anchor_wait_sec=15)
    tl2 = S.simulate_call(sc, {"jitter_sec": 0.1}, seed=7, max_anchor_wait_sec=15)
    assert tl1 == tl2
    a, b = tmp_path / "a.wav", tmp_path / "b.wav"
    S.render_call(tl1, str(a), sample_rate=c["render_sample_rate"], seed=7)
    S.render_call(tl2, str(b), sample_rate=c["render_sample_rate"], seed=7)
    assert a.read_bytes() == b.read_bytes()
    m = M.measure_capture(sc, str(a), constants=c)
    assert m["status"] == "scored"
    assert len(m["caller_turns_sec"]) == len(tl1["caller_segments"])
    for (ms, me), (ts, te) in zip(m["caller_turns_sec"], tl1["caller_segments"]):
        assert abs(ms - ts) <= 0.03
        assert abs(me - te) <= 0.08


def test_profile_validation_refuses_unknown_and_bad_fields():
    with pytest.raises(ValueError, match="unknown"):
        S.validate_profile({"turbo": 1})
    with pytest.raises(ValueError, match="reply_sec"):
        S.validate_profile({"reply_sec": 0})
    with pytest.raises(ValueError, match="stops_for_backchannel"):
        S.validate_profile({"stops_for_backchannel": "yes"})
    assert S.validate_profile({"yield_sec": None})["yield_sec"] is None


def test_agent_that_never_yields_is_measured_as_not_yielding(tmp_path):
    doc = B.battery()
    sc = B.get_scenario(doc, "barge-in")
    tl = S.simulate_call(sc, {"yield_sec": None, "first_message_sec": 9.0}, seed=1,
                         max_anchor_wait_sec=15)
    wav = tmp_path / "c.wav"
    S.render_call(tl, str(wav), sample_rate=8000, seed=1)
    m = M.measure_capture(sc, str(wav), constants=doc["constants"])
    yield_probe = next(p for p in m["probes"] if p["kind"] == "yield")
    assert yield_probe["metrics"]["yielded"] is False
    assert yield_probe["metrics"]["time_to_yield_sec"] is None
    assert yield_probe["metrics"]["talk_over_sec"] > 2.0


def test_mono_capture_is_not_scorable(tmp_path):
    doc = B.battery()
    sc = B.get_scenario(doc, "barge-in")
    wav = tmp_path / "mono.wav"
    write_wav(str(wav), 8000, [[0.0] * 8000])
    m = M.measure_capture(sc, str(wav), constants=doc["constants"])
    assert m["status"] == "not_scorable"
    assert "two separate channels" in m["reason"]


def test_wrong_number_of_caller_turns_is_not_scorable(tmp_path):
    doc = B.battery()
    sc = B.get_scenario(doc, "backchannel")  # scripts two caller turns
    tl = {"caller_segments": [[1.0, 2.0]], "agent_segments": [[0.5, 5.0]],
          "duration_sec": 6.0}
    wav = tmp_path / "one-turn.wav"
    S.render_call(tl, str(wav), sample_rate=8000, seed=3)
    m = M.measure_capture(sc, str(wav), constants=doc["constants"])
    assert m["status"] == "not_scorable"
    assert "found 1 caller turn" in m["reason"]


# --- the full harness run ------------------------------------------------------

def test_results_file_is_written_with_the_run_stamp(full_run):
    out, results = full_run
    on_disk = json.loads((out / "results.json").read_text(encoding="utf-8"))
    assert on_disk == results
    assert results["schema"] == H.RESULTS_SCHEMA
    run = results["run"]
    assert run["run_date"] == RUN_DATE
    assert run["hotato_version"] == __version__
    assert run["battery_version"] == B.BATTERY_VERSION
    assert run["battery_sha256"] == B.battery_sha256()
    assert run["repeats"] == 3
    assert results["score_config"]["hop_ms"] == 10.0
    assert "overall_score" not in set(_walk_keys(results))


def test_every_target_row_carries_date_version_and_config(full_run):
    _, results = full_run
    for t in results["targets"]:
        s = t["stamp"]
        assert s["run_date"] == RUN_DATE
        assert s["hotato_version"] == __version__
        assert s["battery_version"] == B.BATTERY_VERSION
        assert len(s["config_sha256"]) == 64
        assert t["config"]["config_rule"] == "default"
        assert t["origin"] == "simulated"


def test_every_call_is_captured_scored_and_kept(full_run):
    out, results = full_run
    for t in results["targets"]:
        assert t["calls"]["total"] == 6 * 3
        assert t["calls"]["scored"] == 6 * 3
        for r in t["runs"]:
            assert (out / r["recording"]).is_file()
            assert len(r["recording_sha256"]) == 64
    assert (out / "battery" / "battery.json").is_file()
    assert (out / "battery" / "barge-in" / "caller.wav").is_file()


def test_measured_medians_track_the_simulated_agents(full_run):
    _, results = full_run
    quick, slow = _target(results, "sim-quick"), _target(results, "sim-slow")
    q, s = quick["headline"], slow["headline"]
    assert abs(q["barge-in.time_to_yield_sec"]["median_sec"] - 0.45) <= 0.06
    assert abs(s["barge-in.time_to_yield_sec"]["median_sec"] - 1.1) <= 0.12
    assert q["barge-in.time_to_yield_sec"]["n"] == 3
    assert abs(q["rapid-turns.response_gap_sec"]["median_sec"] - 0.5) <= 0.06
    assert abs(s["rapid-turns.response_gap_sec"]["median_sec"] - 1.7) <= 0.12
    assert q["rapid-turns.response_gap_sec"]["n"] == 9  # 3 turns x 3 calls
    assert q["backchannel.held"]["rate"] == 1.0
    assert s["backchannel.held"]["rate"] == 0.0
    assert q["long-pause.pause_held"]["rate"] == 0.0
    assert s["long-pause.pause_held"]["rate"] == 1.0
    assert abs(q["silence.reprompt_gap_sec"]["median_sec"] - 4.0) <= 0.1
    assert s["silence.reprompt_gap_sec"]["median_sec"] is None
    assert slow["scenarios"]["silence"]["metrics"]["reprompted"]["rate"] == 0.0


def test_spread_is_reported_beside_every_median(full_run):
    _, results = full_run
    agg = _target(results, "sim-slow")["headline"]["barge-in.time_to_yield_sec"]
    assert agg["p25_sec"] <= agg["median_sec"] <= agg["p75_sec"]
    assert agg["iqr_sec"] == round(agg["p75_sec"] - agg["p25_sec"], 3)
    assert agg["min_sec"] <= agg["p25_sec"] and agg["p75_sec"] <= agg["max_sec"]


def test_ranking_orders_rows_and_ranks_each_column(full_run):
    _, results = full_run
    assert results["order"] == ["sim-quick", "sim-slow"]
    assert [t["id"] for t in results["targets"]] == results["order"]
    quick, slow = _target(results, "sim-quick"), _target(results, "sim-slow")
    assert quick["ranks"]["barge-in.time_to_yield_sec"] == 1
    assert slow["ranks"]["barge-in.time_to_yield_sec"] == 2
    # higher is better for a hold rate
    assert slow["ranks"]["long-pause.pause_held"] == 1
    assert quick["ranks"]["long-pause.pause_held"] == 2
    # a column the slow agent has no value for is unranked for it
    assert "silence.reprompt_gap_sec" not in slow["ranks"]


def test_aggregation_stats():
    st = H._num_stats([0.1, 0.2, 0.3, 0.4, 0.5])
    assert st == {"n": 5, "median_sec": 0.3, "p25_sec": 0.2, "p75_sec": 0.4,
                  "iqr_sec": 0.2, "min_sec": 0.1, "max_sec": 0.5}
    assert H._num_stats([0.25])["iqr_sec"] == 0.0
    rate = H._metric_agg("held", [True, False, True, None])
    assert (rate["n"], rate["k"], rate["rate"]) == (3, 2, 0.667)
    assert H._metric_agg("talk_over_sec", [None])["median_sec"] is None


def test_tied_values_share_a_rank(tmp_path):
    prof = {"jitter_sec": 0.0}
    doc = {"schema": T.TARGETS_SCHEMA, "targets": [
        {"id": "b", "platform": "sim", "adapter": {"kind": "synthetic", "profile": prof}},
        {"id": "a", "platform": "sim", "adapter": {"kind": "synthetic", "profile": prof}},
    ]}
    res = H.run(T.validate_targets(doc), str(tmp_path), repeats=1,
                run_date=RUN_DATE, scenarios=["long-pause"])
    ranks = [t["ranks"]["long-pause.pause_held"] for t in res["targets"]]
    assert ranks == [1, 1]
    assert res["order"] == ["a", "b"]


def test_rare_yields_cannot_lead_on_time_to_yield():
    cols = [{"key": "barge-in.yielded", "better": "higher"},
            {"key": "barge-in.time_to_yield_sec", "better": "lower"}]

    def row(tid, rate, median):
        return {"id": tid, "headline": {
            "barge-in.yielded": {"unit": "rate", "rate": rate},
            "barge-in.time_to_yield_sec": {"unit": "s", "median_sec": median}}}

    rare = row("rare", 0.2, 0.3)       # yielded once in five, fast that once
    steady = row("steady", 1.0, 0.5)   # yielded every time, a bit slower
    never = row("never", 0.0, None)
    assert H._order([rare, never, steady], cols) == ["steady", "rare", "never"]
    # the time column breaks a tie on the rate column
    fast = row("fast", 1.0, 0.3)
    assert H._order([steady, fast], cols) == ["fast", "steady"]
    first = B.battery()["headline"][0]
    assert (first["scenario"], first["metric"]) == ("barge-in", "yielded")


def test_repeated_scenario_flags_run_once(tmp_path):
    targets = T.validate_targets(T.example_targets())[:1]
    res = H.run(targets, str(tmp_path), repeats=1, run_date=RUN_DATE,
                scenarios=["barge-in", "barge-in"])
    assert res["run"]["scenarios"] == ["barge-in"]
    assert res["targets"][0]["calls"]["total"] == 1


def test_unreadable_recording_reason_names_no_local_path(tmp_path):
    doc = B.battery()
    sc = B.get_scenario(doc, "barge-in")
    wav = tmp_path / "deep" / "r01.wav"
    wav.parent.mkdir()
    wav.write_bytes(b"not a wav at all")
    m = M.measure_capture(sc, str(wav), constants=doc["constants"])
    assert m["status"] == "not_scorable"
    assert str(tmp_path) not in m["reason"]
    assert "r01.wav" in m["reason"]


def test_pause_probe_sees_agent_speech_starting_at_the_pause(tmp_path):
    doc = B.battery()
    sc = B.get_scenario(doc, "long-pause")
    # caller: part A 1.0-2.0, part B 3.5-4.2; the agent starts right as A ends
    tl = {"caller_segments": [[1.0, 2.0], [3.5, 4.2]],
          "agent_segments": [[2.0, 3.0], [5.0, 6.5]], "duration_sec": 8.0}
    wav = tmp_path / "p.wav"
    S.render_call(tl, str(wav), sample_rate=8000, seed=11)
    m = M.measure_capture(sc, str(wav), constants=doc["constants"])
    pause = next(p for p in m["probes"] if p["kind"] == "pause")
    assert pause["metrics"]["pause_held"] is False


def test_a_rerun_is_byte_identical(tmp_path):
    targets = T.validate_targets(T.example_targets())
    for d in ("one", "two"):
        H.run(targets, str(tmp_path / d), repeats=1, run_date=RUN_DATE,
              scenarios=["barge-in", "backchannel"])
    a = (tmp_path / "one" / "results.json").read_bytes()
    b = (tmp_path / "two" / "results.json").read_bytes()
    assert a == b


def test_run_refuses_bad_inputs(tmp_path):
    targets = T.validate_targets(T.example_targets())
    with pytest.raises(ValueError, match="repeats"):
        H.run(targets, str(tmp_path), repeats=0, run_date=RUN_DATE)
    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        H.run(targets, str(tmp_path), repeats=1, run_date="12/01/2026")
    with pytest.raises(ValueError, match="unknown scenario"):
        H.run(targets, str(tmp_path), repeats=1, run_date=RUN_DATE, scenarios=["nope"])


# --- adapters --------------------------------------------------------------------

def test_recordings_adapter_scores_operator_captures(full_run, tmp_path):
    out, results = full_run
    rec = tmp_path / "recs" / "barge-in"
    rec.mkdir(parents=True)
    for rep in (1, 2):
        shutil.copyfile(out / "captures" / "sim-slow" / "barge-in" / f"r{rep:02d}.wav",
                        rec / f"r{rep:02d}.wav")
    targets_path = tmp_path / "targets.json"
    targets_path.write_text(json.dumps({"schema": T.TARGETS_SCHEMA, "targets": [{
        "id": "platform-x", "platform": "platform-x", "config_rule": "default",
        "agent_config": {"llm": "default", "overrides": []},
        "adapter": {"kind": "recordings", "dir": "recs"}}]}), encoding="utf-8")
    targets = T.load_targets(str(targets_path))
    res = H.run(targets, str(tmp_path / "out"), repeats=3, run_date=RUN_DATE,
                scenarios=["barge-in"])
    row = res["targets"][0]
    assert row["origin"] == "captured"
    assert row["calls"] == {"total": 3, "scored": 2, "not_scorable": 0,
                            "missing": 1, "capture_failed": 0}
    missing = next(r for r in row["runs"] if r["status"] == "missing")
    assert "r03.wav" in missing["reason"]
    slow_runs = [r for r in _target(results, "sim-slow")["runs"]
                 if r["scenario"] == "barge-in" and r["repeat"] in (1, 2)]
    got = [r for r in row["runs"] if r["status"] == "scored"]
    assert [r["probes"] for r in got] == [r["probes"] for r in slow_runs]
    assert "_abs_dir" not in json.dumps(row["config"])


_HELPER = """
import json, sys
from hotato.leaderboard import sim
sc = json.load(open(sys.argv[1], encoding="utf-8"))
if sys.argv[3] == "2":
    sys.stderr.write("line busy\\n")
    sys.exit(3)
tl = sim.simulate_call(sc, {"yield_sec": 0.5}, seed=int(sys.argv[3]),
                       max_anchor_wait_sec=sc["constants"]["max_anchor_wait_sec"])
sim.render_call(tl, sys.argv[2], sample_rate=8000, seed=int(sys.argv[3]))
"""


def test_command_adapter_runs_the_operators_capture_command(tmp_path, monkeypatch):
    helper = tmp_path / "capture_helper.py"
    helper.write_text(_HELPER, encoding="utf-8")
    monkeypatch.setenv("PYTHONPATH", os.path.join(ROOT, "src"))
    doc = {"schema": T.TARGETS_SCHEMA, "targets": [{
        "id": "cmd", "platform": "platform-y",
        "adapter": {"kind": "command", "timeout_sec": 120,
                    "argv": [sys.executable, str(helper), "{scenario_json}",
                             "{out_wav}", "{repeat}"]}}]}
    res = H.run(T.validate_targets(doc), str(tmp_path / "out"), repeats=2,
                run_date=RUN_DATE, scenarios=["barge-in"])
    row = res["targets"][0]
    assert row["calls"]["scored"] == 1
    assert row["calls"]["capture_failed"] == 1
    failed = next(r for r in row["runs"] if r["status"] == "capture_failed")
    # the command's own output never lands in the published results
    assert failed["reason"] == "capture command exited 3"
    assert row["config"]["adapter"] == {"kind": "command"}
    agg = row["headline"]["barge-in.time_to_yield_sec"]
    assert abs(agg["median_sec"] - 0.5) <= 0.06


@pytest.mark.parametrize("bad,match", [
    ({"schema": "x", "targets": []}, "schema"),
    ({"schema": T.TARGETS_SCHEMA, "targets": []}, "non-empty"),
    ({"schema": T.TARGETS_SCHEMA, "targets": [
        {"id": "a", "platform": "p", "agent_config": {"overrides": ["vad"]},
         "adapter": {"kind": "synthetic"}}]}, "allows no"),
    ({"schema": T.TARGETS_SCHEMA, "targets": [
        {"id": "a", "platform": "p", "config_rule": "configured",
         "adapter": {"kind": "synthetic"}}]}, "must list"),
    ({"schema": T.TARGETS_SCHEMA, "targets": [
        {"id": "a", "platform": "p", "adapter": {"kind": "phone"}}]}, "adapter.kind"),
    ({"schema": T.TARGETS_SCHEMA, "targets": [
        {"id": "a", "platform": "p",
         "adapter": {"kind": "command", "argv": ["x", "{secret}"]}}]}, "placeholder"),
    ({"schema": T.TARGETS_SCHEMA, "targets": [
        {"id": "a", "platform": "p", "adapter": {"kind": "synthetic"}},
        {"id": "a", "platform": "p", "adapter": {"kind": "synthetic"}}]}, "duplicate"),
    ({"schema": T.TARGETS_SCHEMA, "targets": [
        {"id": "a b", "platform": "p", "adapter": {"kind": "synthetic"}}]}, "must match"),
    ({"schema": T.TARGETS_SCHEMA, "targets": [
        {"id": "a", "platform": "p", "caller_channel": 1,
         "adapter": {"kind": "synthetic"}}]}, "must differ"),
    ({"schema": T.TARGETS_SCHEMA, "targets": [
        {"id": "a", "platform": "p", "api_key": "k",
         "adapter": {"kind": "synthetic"}}]}, "unknown key"),
])
def test_targets_validation(bad, match):
    with pytest.raises(ValueError, match=match):
        T.validate_targets(bad)


def test_configured_target_is_accepted_with_its_overrides():
    t = T.validate_targets({"schema": T.TARGETS_SCHEMA, "targets": [{
        "id": "a", "platform": "p", "config_rule": "configured",
        "agent_config": {"overrides": ["interruption_threshold=0.3"]},
        "adapter": {"kind": "synthetic"}}]})[0]
    assert t["config_rule"] == "configured"
    assert t["label"] == "p"


# --- page fragment ---------------------------------------------------------------

def test_fragment_carries_stamp_on_every_row(full_run):
    _, results = full_run
    html = P.render_fragment(results)
    assert html.startswith('<section class="hotato-leaderboard"')
    assert f'data-run-date="{RUN_DATE}"' in html
    assert f"hotato {__version__}" in html
    assert html.count("<tr data-target=") == 2
    for t in results["targets"]:
        row = html.split(f'<tr data-target="{t["id"]}"', 1)[1].split("</tr>", 1)[0]
        assert f'data-run-date="{RUN_DATE}"' in row
        assert f'data-hotato-version="{__version__}"' in row
        assert f'data-config-sha256="{t["stamp"]["config_sha256"]}"' in row
        assert t["stamp"]["config_sha256"][:12] in row
    assert 'lb-badge lb-simulated' in html
    assert "<script" not in html and "style=" not in html
    assert 'href="LEADERBOARD-METHOD.md"' in html
    for col in results["columns"]:
        assert f'data-column="{col["key"]}"' in html


def test_fragment_escapes_target_text(full_run):
    _, results = full_run
    doc = json.loads(json.dumps(results))
    doc["targets"][0]["label"] = "<img src=x onerror=alert(1)>"
    html = P.render_fragment(doc)
    assert "<img" not in html
    assert "&lt;img src=x" in html


def test_fragment_refuses_other_files():
    with pytest.raises(ValueError, match="results file"):
        P.render_fragment({"schema": "something-else"})


def test_format_cell():
    assert P.format_cell({"unit": "rate", "n": 4, "k": 3, "rate": 0.75}) == "75% (3/4)"
    assert P.format_cell({"unit": "s", "median_sec": 0.31, "p25_sec": 0.3,
                          "p75_sec": 0.35, "n": 5}) == "0.31 s (0.30–0.35, n=5)"
    assert P.format_cell({"unit": "s", "median_sec": None}) == "no scored calls"


# --- CLI -----------------------------------------------------------------------------

def test_cli_end_to_end(tmp_path, capsys):
    assert lb_main(["example-targets"]) == 0
    targets_doc = json.loads(capsys.readouterr().out)
    assert targets_doc["schema"] == T.TARGETS_SCHEMA
    tpath = tmp_path / "targets.json"
    tpath.write_text(json.dumps(targets_doc), encoding="utf-8")
    out = tmp_path / "lb"
    assert lb_main(["run", "--targets", str(tpath), "--out", str(out), "--repeats", "1",
                    "--run-date", RUN_DATE, "--scenario", "barge-in", "--quiet"]) == 0
    printed = capsys.readouterr().out.split()
    assert printed == [str(out / "results.json"), str(out / "leaderboard.html")]
    frag = tmp_path / "frag.html"
    assert lb_main(["page", str(out / "results.json"), "--out", str(frag),
                    "--method-href", "/docs/leaderboard-method"]) == 0
    assert 'href="/docs/leaderboard-method"' in frag.read_text(encoding="utf-8")
    assert (out / "leaderboard.html").read_text(encoding="utf-8").startswith("<section")


def test_cli_battery_writes_scenarios_and_stimuli(tmp_path, capsys):
    assert lb_main(["battery"]) == 0
    assert json.loads(capsys.readouterr().out)["version"] == B.BATTERY_VERSION
    assert lb_main(["battery", "--out", str(tmp_path / "b")]) == 0
    for sid in B.scenario_ids():
        entry = json.loads((tmp_path / "b" / sid / "scenario.json").read_text(encoding="utf-8"))
        assert entry["agent_setup"]["first_message"]
        assert entry["battery"] == {"id": "turn-taking", "version": B.BATTERY_VERSION}
        assert len(entry["fixed_timeline_caller_sec"]) == len(entry["scenario"]["caller"]["script"])
        assert (tmp_path / "b" / sid / "caller.wav").is_file()


def test_cli_usage_errors_exit_2(tmp_path, capsys):
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert lb_main(["run", "--targets", str(bad), "--out", str(tmp_path / "o")]) == 2
    assert lb_main(["page", str(tmp_path / "missing.json")]) == 2
    assert "hotato leaderboard:" in capsys.readouterr().err


# --- method doc lockstep -------------------------------------------------------------

def test_method_doc_names_the_battery_version_scenarios_and_metrics():
    text = open(os.path.join(ROOT, "docs", "retired", "LEADERBOARD-METHOD.md"), encoding="utf-8").read()
    assert f"Battery version: `{B.BATTERY_VERSION}`" in text
    assert f"default is {H.DEFAULT_REPEATS}" in text
    for sid in B.scenario_ids():
        assert f"`{sid}`" in text, sid
    for metric in B.METRIC_INFO:
        assert f"`{metric}`" in text, metric
    for key, value in B.battery()["constants"].items():
        assert f"`{key}`" in text, key
    assert "python -m hotato.leaderboard run" in text
