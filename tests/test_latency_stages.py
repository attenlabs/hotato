"""``hotato trace latency``: per-stage voice-agent latency from OTel spans.

Pinned here against docs/LATENCY-STAGES.md:

  * Pipecat-shaped spans (``turn`` > ``stt`` / ``llm`` / ``tts`` with
    ``metrics.ttfb`` in seconds) and LiveKit-shaped spans (``user_turn`` +
    ``agent_turn`` > ``llm_node`` > ``llm_request`` with ``lk.llm_metrics``,
    ``tts_request`` with ``lk.response.ttfb``, ``lk.e2e_latency``) give the
    per-turn values and per-call nearest-rank P50/P95 worked out by hand;
  * a stage measured on fewer than 5 turns is INCONCLUSIVE (no percentiles),
    a stage no turn captured reads "not captured", and n is always shown;
  * without turn spans, turns follow LLM calls and end-to-end latency comes
    from span timestamps (first agent audio minus caller speech end);
  * an unknown span shape is a clear message (exit 2), never a crash;
  * the HTML / Markdown report carries the stage table when OTel input with
    stage spans is attached, and stays unchanged otherwise.
"""

from __future__ import annotations

import json
import os
from importlib import resources

import pytest

from hotato import cli
from hotato import latency_stages as L
from hotato import report as _report
from hotato import trace as _trace

DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "otel")
PIPECAT = os.path.join(DATA, "pipecat-turns.otel.json")
LIVEKIT = os.path.join(DATA, "livekit-turns.otel.json")
THREE = os.path.join(DATA, "latency-three-turns.otel.jsonl")
DEMO = os.path.join(DATA, "demo-trace.otel.jsonl")
HARD = str(resources.files("hotato").joinpath(
    "data", "audio", "01-hard-interruption.example.wav"))


def _result(path):
    return L.compute(_trace.load_otel_trace(path))


def _stage(result, key):
    return next(s for s in result["stages"] if s["stage"] == key)


def _per_turn(result, key):
    return [t["stages"][key]["ms"] for t in result["turns"]]


# --- Pipecat shape ------------------------------------------------------------

def test_pipecat_per_turn_values():
    r = _result(PIPECAT)
    assert r["recognized"] is True
    assert r["turn_count"] == 6
    assert r["turn_basis"].startswith("one turn per turn span")
    assert _per_turn(r, "stt") == [200.0, 250.0, 180.0, 300.0, 220.0, 270.0]
    assert _per_turn(r, "llm_ttft") == [400.0, 550.0, 380.0, 620.0, 450.0, 900.0]
    assert _per_turn(r, "llm_total") == [900.0, 1100.0, 850.0, 1200.0, 950.0, 1600.0]
    assert _per_turn(r, "tts_ttfb") == [150.0, 200.0, 120.0, 250.0, 180.0, 300.0]
    # e2e = (tts start + tts ttfb) - (stt end - stt ttfb) = 0.75 s + tts + stt
    assert _per_turn(r, "e2e") == [1100.0, 1200.0, 1050.0, 1300.0, 1150.0, 1320.0]
    t0 = r["turns"][0]["stages"]
    assert t0["stt"]["basis"] == "metrics.ttfb on stt"
    assert t0["llm_total"]["basis"] == "llm span duration"
    assert "minus stt end minus its metrics.ttfb" in t0["e2e"]["basis"]


def test_pipecat_nearest_rank_percentiles():
    r = _result(PIPECAT)
    # n=6: P50 is rank ceil(3)=3, P95 is rank ceil(5.7)=6 (the max)
    expect = {"stt": (220.0, 300.0), "llm_ttft": (450.0, 900.0),
              "llm_total": (950.0, 1600.0), "tts_ttfb": (180.0, 300.0),
              "e2e": (1150.0, 1320.0)}
    for key, (p50, p95) in expect.items():
        s = _stage(r, key)
        assert s["status"] == "measured"
        assert s["n"] == 6 and s["excluded"] == 0
        assert (s["p50_ms"], s["p95_ms"]) == (p50, p95), key


# --- LiveKit shape -------------------------------------------------------------

def test_livekit_per_turn_values_and_percentiles():
    r = _result(LIVEKIT)
    assert r["turn_count"] == 5
    assert _per_turn(r, "stt") == [310.0, 280.0, 350.0, 400.0, 260.0]
    assert _per_turn(r, "llm_ttft") == [350.0, 420.0, 300.0, 550.0, 480.0]
    # the llm_request carrying the metrics wins over its llm_node parent
    assert _per_turn(r, "llm_total") == [980.0, 1050.0, 900.0, 1300.0, 1100.0]
    assert _per_turn(r, "tts_ttfb") == [210.0, 190.0, 250.0, 300.0, 220.0]
    assert _per_turn(r, "e2e") == [1100.0, 1200.0, 1050.0, 1450.0, 1150.0]
    t0 = r["turns"][0]["stages"]
    assert t0["stt"]["basis"] == "lk.transcription_delay on user_turn"
    assert t0["llm_ttft"]["basis"] == "lk.llm_metrics.ttft on llm_request"
    assert t0["tts_ttfb"]["basis"] == "lk.response.ttfb on tts_request"
    assert t0["e2e"]["basis"] == "lk.e2e_latency on agent_turn"
    # exactly MIN_TURNS turns: percentiles reported (n=5: P50 rank 3, P95 rank 5)
    expect = {"stt": (310.0, 400.0), "llm_ttft": (420.0, 550.0),
              "llm_total": (1050.0, 1300.0), "tts_ttfb": (220.0, 300.0),
              "e2e": (1150.0, 1450.0)}
    for key, (p50, p95) in expect.items():
        s = _stage(r, key)
        assert s["status"] == "measured" and s["n"] == 5
        assert (s["p50_ms"], s["p95_ms"]) == (p50, p95), key


def test_livekit_response_ttft_attribute_preferred():
    spans = [
        {"type": "agent_turn", "start_sec": 0.0, "end_sec": 3.0},
        {"type": "llm_node", "start_sec": 0.1, "end_sec": 1.2},
        {"type": "llm_request", "start_sec": 0.12, "end_sec": 1.1,
         "attributes": {"lk.response.ttft": "0.25",
                        "lk.llm_metrics": "not json"}},
    ]
    r = L.compute(spans)
    t = r["turns"][0]["stages"]
    assert t["llm_ttft"] == {"ms": 250.0, "basis": "lk.response.ttft on llm_request"}


# --- no turn spans, under 5 turns ------------------------------------------

def test_three_turns_inconclusive_and_derived_e2e():
    r = _result(THREE)
    assert r["turn_count"] == 3
    assert r["turn_basis"].startswith("one turn per LLM call")
    assert _per_turn(r, "llm_ttft") == [350.0, 500.0, 400.0]
    assert _per_turn(r, "llm_total") == [900.0, 1200.0, 1100.0]
    assert _per_turn(r, "tts_ttfb") == [250.0, 400.0, 200.0]
    assert _per_turn(r, "e2e") == [1150.0, 1400.0, 1300.0]
    assert _per_turn(r, "stt") == [None, None, None]
    t0 = r["turns"][0]["stages"]
    assert t0["llm_ttft"]["basis"] == "llm_first_token minus llm start"
    assert t0["e2e"]["basis"] == "first agent audio onset minus caller speech end"
    for key in ("llm_ttft", "llm_total", "tts_ttfb", "e2e"):
        s = _stage(r, key)
        assert s["status"] == "INCONCLUSIVE"
        assert s["n"] == 3
        assert s["p50_ms"] is None and s["p95_ms"] is None
    stt = _stage(r, "stt")
    assert stt["status"] == "not captured" and stt["n"] == 0 and stt["excluded"] == 3
    text = L.render_text(r)
    assert "INCONCLUSIVE" in text and "n=3 < 5" in text


def test_nested_llm_spans_count_once_without_turn_spans():
    spans = []
    for i in range(5):
        t = 10.0 * i
        spans.append({"type": "llm_node", "start_sec": t, "end_sec": t + 1.0})
        spans.append({"type": "llm_request", "start_sec": t + 0.01, "end_sec": t + 0.9,
                      "attributes": {"lk.response.ttft": 0.3 + i / 100}})
    r = L.compute(spans)
    assert r["turn_count"] == 5
    s = _stage(r, "llm_ttft")
    assert s["status"] == "measured"
    assert (s["p50_ms"], s["p95_ms"]) == (320.0, 340.0)


def test_negative_or_missing_e2e_is_not_reported():
    spans = [
        {"type": "turn", "start_sec": 0.0, "end_sec": 5.0},
        {"type": "caller_audio_active", "start_sec": 0.0, "end_sec": 1.0},
        {"type": "llm", "start_sec": 1.2, "end_sec": 2.0},
    ]
    r = L.compute(spans)
    e2e = r["turns"][0]["stages"]["e2e"]
    assert e2e["ms"] is None
    assert "no first agent audio" in e2e["basis"]


def test_extreme_values_never_crash_or_print_inf():
    spans = [
        {"type": "llm", "start_sec": 1, "end_sec": 2,
         "attributes": {"metrics.ttfb": 10 ** 400}},
        {"type": "llm", "start_sec": 10 ** 400, "end_sec": 2},
        {"type": "llm", "start_sec": 20, "end_sec": 21,
         "attributes": {"lk.llm_metrics": "[" * 100000}},
        {"type": "tts", "start_sec": 20.5, "end_sec": 22,
         "attributes": {"metrics.ttfb": 1e308}},
    ]
    r = L.compute(spans)
    assert r["turn_count"] == 2
    assert _per_turn(r, "llm_ttft") == [None, None]
    tts = r["turns"][1]["stages"]["tts_ttfb"]
    assert tts["ms"] is None and tts["basis"].startswith("value out of range")
    text = L.render_text(r)
    assert "inf" not in text
    json.dumps(L.result_json(r), allow_nan=False)


def test_abutting_turn_spans_count_a_boundary_span_once():
    spans = [
        {"type": "turn", "start_sec": 0.0, "end_sec": 5.0},
        {"type": "turn", "start_sec": 5.0, "end_sec": 10.0},
        {"type": "llm", "start_sec": 5.0, "end_sec": 6.0,
         "attributes": {"metrics.ttfb": 0.4}},
        {"type": "llm", "start_sec": 10.0, "end_sec": 11.0,
         "attributes": {"metrics.ttfb": 0.5}},
    ]
    r = L.compute(spans)
    # the 5.0 span belongs to turn 2 only; the last turn's window is closed
    assert _per_turn(r, "llm_ttft") == [None, 400.0]
    spans[3]["start_sec"] = 9.5
    assert _per_turn(L.compute(spans), "llm_ttft") == [None, 400.0]


def test_stage_cells_format():
    row = {"status": "measured", "p50_ms": 123456.789, "p95_ms": 2500000.0, "n": 9}
    assert L.stage_cells(row) == ("123456.789 ms", "2500000 ms")


def test_deterministic():
    a = json.dumps(_result(PIPECAT), sort_keys=True)
    b = json.dumps(_result(PIPECAT), sort_keys=True)
    assert a == b


# --- unknown shapes -----------------------------------------------------------

def test_unknown_shape_clear_message():
    r = _result(DEMO)
    assert r["recognized"] is False
    assert r["turn_count"] == 0
    assert "no recognized voice-pipeline latency spans" in r["message"]
    assert "tool_call (1)" in r["message"]
    assert "docs/LATENCY-STAGES.md" in r["message"]


@pytest.mark.parametrize("spans", [
    [], [None, 3, "x"], [{"type": 7}], [{"type": "llm"}],
    [{"type": "llm", "start_sec": "soon"}], {"spans": None},
    [{"type": "tts", "start_sec": 1.0, "end_sec": 0.5,
      "attributes": {"metrics.ttfb": True}}],
])
def test_malformed_spans_never_crash(spans):
    r = L.compute(spans)
    assert isinstance(r["stages"], list) and len(r["stages"]) == len(L.STAGES)
    L.render_text(r)


def test_cli_unknown_shape_exit_2(capsys):
    assert cli.main(["trace", "latency", "--otel", DEMO]) == 2
    err = capsys.readouterr().err
    assert "no recognized voice-pipeline latency spans" in err
    assert "Traceback" not in err


def test_cli_unknown_shape_json_error(capsys):
    assert cli.main(["trace", "latency", "--otel", DEMO, "--format", "json"]) == 2
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is False
    assert "no recognized" in json.dumps(out)


@pytest.mark.parametrize("content", [
    "", "not json at all", "[1, 2, 3]",
    '{"resourceSpans": [{"scopeSpans": [{"spans": [7]}]}]}',
    '{"resourceSpans": [{"scopeSpans": [{"spans": [{"name": "llm", '
    '"startTimeUnixNano": "abc"}]}]}]}',
])
def test_cli_malformed_file_exit_2(tmp_path, capsys, content):
    p = tmp_path / "bad.json"
    p.write_text(content, encoding="utf-8")
    assert cli.main(["trace", "latency", "--otel", str(p)]) == 2
    assert capsys.readouterr().err.startswith("error:")


def test_cli_missing_file_exit_2(tmp_path, capsys):
    assert cli.main(["trace", "latency", "--otel", str(tmp_path / "nope.json")]) == 2


# --- CLI happy paths ----------------------------------------------------------

def test_cli_text(capsys):
    assert cli.main(["trace", "latency", "--otel", PIPECAT]) == 0
    out = capsys.readouterr().out
    assert "6 turn(s)" in out and "otel-json" in out
    assert "TTS time to first byte" in out and "180 ms" in out and "300 ms" in out


def test_cli_json(capsys):
    assert cli.main(["trace", "latency", "--otel", LIVEKIT, "--format", "json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["kind"] == "trace-latency" and out["tool"] == "hotato"
    assert out["format"] == "otel-json"
    assert out["method"] == "nearest-rank" and out["min_turns"] == 5
    assert [s["stage"] for s in out["stages"]] == [k for k, _ in L.STAGES]
    assert len(out["turns"]) == 5


def test_cli_reads_collector_jsonl_and_ingested_trace(tmp_path, capsys):
    # one resourceSpans document per line (an OTel Collector file exporter)
    doc = json.load(open(PIPECAT, encoding="utf-8"))
    rs = doc["resourceSpans"][0]
    spans = rs["scopeSpans"][0]["spans"]
    lines = []
    for i in range(0, len(spans), 5):
        part = {"resource": rs["resource"], "scopeSpans": [{"spans": spans[i:i + 5]}]}
        lines.append(json.dumps({"resourceSpans": [part]}))
    jl = tmp_path / "collector.jsonl"
    jl.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert cli.main(["trace", "latency", "--otel", str(jl), "--format", "json"]) == 0
    from_jsonl = json.loads(capsys.readouterr().out)
    assert from_jsonl["format"] == "otel-json"
    assert from_jsonl["stages"] == _result(PIPECAT)["stages"]

    # an already-ingested voice_trace.jsonl reads the same
    vt = tmp_path / "voice_trace.jsonl"
    assert cli.main(["trace", "ingest", "--otel", PIPECAT, "--out", str(vt)]) == 0
    capsys.readouterr()
    assert cli.main(["trace", "latency", "--otel", str(vt), "--format", "json"]) == 0
    from_vt = json.loads(capsys.readouterr().out)
    assert from_vt["stages"] == _result(PIPECAT)["stages"]


def test_ingest_reads_collector_jsonl(tmp_path):
    doc = json.load(open(LIVEKIT, encoding="utf-8"))
    line = json.dumps(doc)
    src = tmp_path / "two.jsonl"
    src.write_text(line + "\n" + line + "\n", encoding="utf-8")
    res = _trace.ingest_otel(str(src), out_path=str(tmp_path / "vt.jsonl"))
    single = _trace.load_otel_trace(LIVEKIT)
    assert res["voice_trace"]["source"]["format"] == "otel-json"
    assert res["count"] == 2 * len(single["spans"])


# --- the report -----------------------------------------------------------------

def test_report_html_and_md_carry_stage_table(tmp_path):
    html_out = tmp_path / "r.html"
    assert cli.main(["report", "--stereo", HARD, "--otel", PIPECAT,
                     "--out", str(html_out), "--no-fail"]) == 0
    page = html_out.read_text(encoding="utf-8")
    assert "Per-stage latency (6 turn(s)" in page
    assert "LLM time to first token" in page and "450 ms" in page

    md_out = tmp_path / "r.md"
    assert cli.main(["report", "--stereo", HARD, "--otel", THREE, "--format", "md",
                     "--out", str(md_out), "--no-fail"]) == 0
    md = md_out.read_text(encoding="utf-8")
    assert "### Per-stage latency" in md
    assert "| End-to-end response | INCONCLUSIVE | n=3 < 5 | 3 |" in md


def test_report_without_stage_spans_has_no_stage_table(tmp_path):
    out = tmp_path / "r.html"
    assert cli.main(["report", "--stereo", HARD, "--otel", DEMO,
                     "--out", str(out), "--no-fail"]) == 0
    page = out.read_text(encoding="utf-8")
    assert "Per-hop latency waterfall" in page
    assert "Per-stage latency" not in page


def test_report_trace_and_otel_together_refused(tmp_path, capsys):
    vt = tmp_path / "vt.jsonl"
    _trace.ingest_otel(PIPECAT, out_path=str(vt))
    assert cli.main(["report", "--stereo", HARD, "--otel", PIPECAT,
                     "--trace", str(vt), "--out", str(tmp_path / "r.html")]) == 2
    assert "pass one of them" in capsys.readouterr().err


def test_report_envelope_forensic_key():
    vt = _trace.load_otel_trace(LIVEKIT)
    _page, env = _report.build_report_html(stereo=HARD, trace=vt)
    ls = env["forensic"]["latency_stages"]
    assert ls["turn_count"] == 5
    assert _stage(ls, "e2e")["p95_ms"] == 1450.0
