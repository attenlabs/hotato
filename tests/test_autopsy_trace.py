"""``hotato autopsy WAV --trace voice_trace.jsonl``.

Pinned here, over the deterministic rendered example calls:

  * a valid trace adds the additive ``trace`` block, a ``trace_evidence``
    sentence on the incident the spans fall near (cancel/stop timing for a
    barge-in, tool-call and first-token time inside a dead-air gap), and a
    trace row in the HTML report; two runs are byte-identical;
  * an invalid trace is refused with exit 2 and nothing is written;
  * without --trace the text, JSON, report and stored envelope are unchanged
    byte for byte (no trace key, no trace CSS, no trace row).
"""

import json
import os

from hotato import autopsy as autopsy_mod
from hotato import autopsy_trace, cli

from ._one import only

EXAMPLES = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "examples", "autopsy", "audio",
)


def _example(name: str) -> str:
    return os.path.join(EXAMPLES, name + ".example.wav")


def _write_trace(path, spans, fmt="otel-jsonl-bridge"):
    lines = [json.dumps({"_meta": True, "schema": "hotato.voice_trace.v1",
                         "source": {"format": fmt}})]
    lines += [json.dumps(s) for s in spans]
    path.write_text("\n".join(lines) + "\n")
    return str(path)


BARGE_SPANS = [
    {"type": "agent_audio_active", "start_sec": 0.0, "end_sec": 4.1},
    {"type": "tts_cancel_requested", "time_sec": 3.4},
    {"type": "tts_audio_stopped", "time_sec": 4.1},
]
GAP_SPANS = [
    {"type": "tool_call", "name": "lookup_order", "start_sec": 5.0,
     "end_sec": 7.0},
    {"type": "llm_first_token", "time_sec": 8.0},
]


def test_barge_in_gets_cancel_and_stop_timing(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    tr = _write_trace(tmp_path / "t.jsonl", BARGE_SPANS)
    assert cli._dispatch(["check", _example("autopsy-01-barge-in-say-do"),
                     "--trace", tr, "--format", "json"]) == 0
    env = json.loads(capsys.readouterr().out)
    assert env["trace"] == {"span_count": 3,
                            "source_format": "otel-jsonl-bridge"}
    ev = env["incidents"][0]["trace_evidence"]
    assert "cancel requested at 3.40s, 0.41s after the caller onset" in ev
    assert "audio stopped at 4.10s, 0.70s after the cancel" in ev
    html = open(env["report_path"], encoding="utf-8").read()
    assert 'aria-label="Voice trace spans on the same time scale"' in html
    assert "tts_cancel_requested" in html and "itrace" in html
    stored = json.load(open(env["envelope_path"], encoding="utf-8"))
    assert stored["trace"]["span_count"] == 3


def test_dead_air_gets_tool_call_and_first_token(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    tr = _write_trace(tmp_path / "t.jsonl", GAP_SPANS)
    assert cli._dispatch(["check", _example("autopsy-02-latency-dead-air"),
                     "--trace", tr]) == 0
    out = capsys.readouterr().out
    assert "trace: A tool call (lookup_order) took 2.00s of the 5.30s gap." in out
    assert "first LLM token arrived 3.81s into the 5.30s gap" in out


def test_spans_far_from_any_incident_add_no_evidence(tmp_path, monkeypatch,
                                                     capsys):
    monkeypatch.chdir(tmp_path)
    tr = _write_trace(tmp_path / "t.jsonl",
                      [{"type": "tts_cancel_requested", "time_sec": 11.0}])
    assert cli._dispatch(["check", _example("autopsy-01-barge-in-say-do"),
                     "--trace", tr, "--format", "json"]) == 0
    env = json.loads(capsys.readouterr().out)
    assert "trace_evidence" not in env["incidents"][0]
    assert env["trace"]["span_count"] == 1


def test_trace_run_is_byte_identical(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    tr = _write_trace(tmp_path / "t.jsonl", BARGE_SPANS)
    args = ["check", _example("autopsy-01-barge-in-say-do"), "--trace", tr]
    assert cli._dispatch(args) == 0
    out1 = capsys.readouterr().out
    rep = only(f for f in os.listdir("hotato-output/local") if f.endswith(".html"))
    html1 = open(os.path.join("hotato-output", "local", rep), "rb").read()
    env1 = open(os.path.join("hotato-output", "autopsy-" + rep[len("listen-"):-5] + ".json"), "rb").read()
    assert cli._dispatch(args) == 0
    assert capsys.readouterr().out == out1
    assert open(os.path.join("hotato-output", "local", rep), "rb").read() == html1
    assert open(os.path.join("hotato-output", "autopsy-" + rep[len("listen-"):-5] + ".json"),
                "rb").read() == env1


def test_invalid_trace_is_refused_exit_2(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    wav = _example("autopsy-01-barge-in-say-do")
    bad_meta = tmp_path / "bad.jsonl"
    bad_meta.write_text('{"x": 1}\n')
    bad_span = tmp_path / "bad2.jsonl"
    _write_trace(bad_span, [{"type": "tool_call", "start_sec": "soon"}])
    not_obj = tmp_path / "bad3.jsonl"
    _write_trace(not_obj, [["nope"]])
    list_meta = tmp_path / "bad4.jsonl"
    list_meta.write_text('[1]\n')
    for p in (bad_meta, bad_span, not_obj, list_meta, tmp_path / "missing.jsonl"):
        assert cli._dispatch(["check", wav, "--trace", str(p)]) == 2
        capsys.readouterr()
    assert not os.path.exists("hotato-output")


def test_without_trace_output_is_unchanged(tmp_path, monkeypatch, capsys):
    """The library path with no trace and the CLI are byte-identical, and
    nothing of the trace feature leaks into text, JSON, the stored envelope
    or the report."""
    monkeypatch.chdir(tmp_path)
    wav = _example("autopsy-02-latency-dead-air")
    result, html = autopsy_mod.run_autopsy(wav)
    assert cli._dispatch(["check", wav]) == 0
    shown = dict(result, report_path=os.path.join(
        "hotato-output", "local", f"listen-{result['id']}.html"))
    assert capsys.readouterr().out.startswith(autopsy_mod.render_text(shown) + "\n")
    assert "trace" not in result
    assert all("trace_evidence" not in i for i in result["incidents"])
    rep = open(shown["report_path"], encoding="utf-8").read()
    for needle in ("itrace", "Voice trace", "trace"):
        assert needle not in rep.replace("hotato trace", "")
    stored = json.load(open(result["envelope_path"], encoding="utf-8"))
    assert stored == autopsy_mod.envelope_dict(result)
    # an empty trace is still a trace: the block appears, the rest is as before
    empty = _write_trace(tmp_path / "e.jsonl", [])
    r2, _ = autopsy_mod.run_autopsy(wav, trace=autopsy_trace.load_trace(empty))
    assert r2["trace"]["span_count"] == 0
    assert [i.get("trace_evidence") for i in r2["incidents"]] == [None]
