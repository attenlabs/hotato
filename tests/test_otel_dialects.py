"""Multi-dialect OpenTelemetry mapping and the hotato voice conventions.

Pinned here:

  * one synthetic OTLP/JSON fixture per dialect (tests/data/otel/dialects/,
    no network) ingests into ``hotato.voice_trace.v1`` with the dialect
    detected, the step type classified, model and token usage normalized to
    the current OpenTelemetry GenAI names, voice timing normalized to the
    ``hotato.voice.latency.*`` names, and NO conversation content in the
    default redaction mode;
  * the mapping is data: every table row names a known dialect and step;
  * ingest -> ``trace export --format otlp-json`` -> ingest round-trips the
    spans, their times and normalized attributes, and the per-turn latency;
  * the ``voice.turn`` / ``voice.conversation`` spans carry turn boundaries,
    interruption, barge-in, talk-over and stage latency;
  * bad input (an unknown dialect, missing or broken timestamps, partial
    spans, malformed entries) ingests with a clear warning, never a crash;
  * docs/OTEL-VOICE-CONVENTIONS.md lists every attribute and mapping key.
"""

from __future__ import annotations

import json
import os

import pytest

from hotato import cli, latency_stages, observe, otel_dialects, otel_voice, voice_semconv
from hotato import trace as _trace

HERE = os.path.dirname(os.path.abspath(__file__))
DIALECT_DIR = os.path.join(HERE, "data", "otel", "dialects")
DEMO_OTEL = os.path.join(HERE, "data", "otel", "demo-trace.otel.jsonl")
DOC = os.path.join(os.path.dirname(HERE), "docs", "OTEL-VOICE-CONVENTIONS.md")
SENTINEL = "CONTENT-SENTINEL-7f3a"


def _fx(name: str) -> str:
    return os.path.join(DIALECT_DIR, name)


# fixture -> (dialect, input tokens, output tokens, served model, tool name)
EXPECT = {
    "otel-genai.json": ("otel_genai", 1712, 104, "gpt-4o-mini-2024-07-18", "lookup_order"),
    "otel-genai-legacy.json": ("otel_genai_legacy", 120, 30, "gpt-4", None),
    "openinference.json": ("openinference", 640, 88, "gpt-4o", "get_balance"),
    "traceloop.json": ("traceloop", 210, 18, "gpt-3.5-turbo-0125", "refund"),
    "vercel-ai.json": ("vercel_ai", 300, 25, "claude-3-5-haiku-20241022", "check_order"),
    "pydantic-ai.json": ("pydantic_ai", 150, 12, "gpt-4o-2024-08-06", "escalate"),
    "livekit-barge-in.json": ("livekit", 400, 30, "gpt-4o-mini", "book_slot"),
    "pipecat-interrupted.json": ("pipecat", 220, 19, "gpt-4o", None),
}


def _attrs(span: dict) -> dict:
    return span.get("attributes") or {}


def _ingest(tmp_path, src: str, *extra: str, name: str = "vt.jsonl") -> dict:
    out = tmp_path / name
    rc = cli.main(["trace", "ingest", "--otel", src, "--out", str(out), *extra])
    assert rc == 0
    return _trace.load_voice_trace_jsonl(str(out))


# --- the tables are data ----------------------------------------------------------

def test_tables_name_only_known_dialects_steps_and_fields():
    dialects = {d for d, _ in otel_dialects.DIALECTS}
    for d, test, _value in otel_dialects.DIALECT_SIGNATURES:
        assert d in dialects
        assert test in ("scope", "key", "key_prefix", "name", "name_prefix")
    fields = set()
    for field, key, how, dialect in otel_dialects.FIELD_TABLE:
        d, _, steps = dialect.partition("@")
        assert d in dialects, (field, key)
        for st in filter(None, steps.split(",")):
            assert st in otel_dialects.STEP_TYPES
        assert how in ("content", "str", "int", "bool", "s", "ms") or how.startswith("json_s:")
        fields.add(field)
    for _test, _key, _value, step in otel_dialects.STEP_RULES:
        assert step == "" or step in otel_dialects.STEP_TYPES
    assert set(otel_dialects.NORMALIZED_KEYS) <= fields


def test_first_key_wins_and_units_convert():
    values, sources = otel_dialects.map_fields({
        "llm.token_count.prompt": 5, "gen_ai.usage.input_tokens": "7",
        "ai.response.msToFirstChunk": 250, "lk.response.ttft": "bad",
    }, step="llm")
    assert values["input_tokens"] == 7 and sources["input_tokens"] == "gen_ai.usage.input_tokens"
    # an unreadable value falls through to the next key in precedence order
    assert values["llm_ttft"] == pytest.approx(0.25)
    assert sources["llm_ttft"] == "ai.response.msToFirstChunk"


def test_step_scoped_rows_apply_to_their_step_only():
    stt, _ = otel_dialects.map_fields({"metrics.ttfb": 0.2}, step="stt")
    tts, _ = otel_dialects.map_fields({"metrics.ttfb": 0.3}, step="tts")
    assert stt == {"stt": 0.2} and tts == {"tts_ttfb": 0.3}


def test_wrapper_spans_never_get_token_usage():
    out = otel_dialects.normalize_span("ai.streamText", {
        "ai.operationId": "ai.streamText", "ai.usage.promptTokens": 9, "ai.model.id": "m"})
    assert out["step"] == "chain"
    assert "gen_ai.usage.input_tokens" not in out["attributes"]


# --- each dialect --------------------------------------------------------------

@pytest.mark.parametrize("fixture", sorted(EXPECT))
def test_dialect_fixture_maps_into_the_normalized_view(tmp_path, fixture):
    dialect, tin, tout, model, tool = EXPECT[fixture]
    vt = _ingest(tmp_path, _fx(fixture))
    assert vt["source"]["format"] == "otel-json"
    assert set(vt["source"]["dialects"]) == {dialect}
    assert not vt["source"].get("warnings")
    for s in vt["spans"]:
        assert _attrs(s)["hotato.source.dialect"] == dialect
    # default redaction: no conversation content anywhere in the trace
    assert SENTINEL not in json.dumps(vt)
    assert any(_attrs(s).get("hotato.content.redacted") for s in vt["spans"])
    # token usage and model through the observe cost rollup: no double counting
    cost = observe.cost_rollup(vt, prices=None)
    assert cost["total_tokens"]["input"]["total"] == tin
    assert cost["total_tokens"]["output"]["total"] == tout
    assert model in [m["model"] for m in cost["models"]]
    llm = [s for s in vt["spans"] if _attrs(s).get("hotato.step.type") == "llm"]
    assert llm and all(_attrs(s).get("gen_ai.operation.name") for s in llm)
    if tool:
        calls = [s for s in vt["spans"] if s["type"] == "tool_call"]
        assert [c["name"] for c in calls] == [tool]
        assert calls[0]["latency_ms"] > 0
        assert _attrs(calls[0])["hotato.source.span_name"]


def test_include_text_keeps_content(tmp_path):
    vt = _ingest(tmp_path, _fx("openinference.json"), "--include-text")
    assert SENTINEL in json.dumps(vt)
    assert not any(_attrs(s).get("hotato.content.redacted") for s in vt["spans"])


def test_vercel_timing_reaches_the_latency_stages(tmp_path):
    vt = _ingest(tmp_path, _fx("vercel-ai.json"))
    stream = next(s for s in vt["spans"] if s["type"] == "ai.streamText.doStream")
    assert _attrs(stream)["hotato.voice.latency.llm_ttft"] == pytest.approx(0.4125)
    assert _attrs(stream)["hotato.voice.latency.llm"] == pytest.approx(1.05)
    r = latency_stages.compute(vt)
    assert r["recognized"] and r["turn_count"] == 1
    assert r["turns"][0]["stages"]["llm_ttft"]["ms"] == pytest.approx(412.5)


def test_reasoning_and_cache_tokens_normalize(tmp_path):
    vt = _ingest(tmp_path, _fx("openinference.json"))
    llm = next(s for s in vt["spans"] if s["type"] == "ChatOpenAI")
    assert _attrs(llm)["gen_ai.usage.cache_read.input_tokens"] == 256
    assert _attrs(llm)["hotato.usage.reasoning_tokens"] == 32
    cost = observe.cost_rollup(vt, prices=None)
    assert cost["total_tokens"]["cached"]["total"] == 256
    assert cost["total_tokens"]["reasoning"]["total"] == 32


def test_console_receiver_drops_every_dialect_content_key():
    with open(_fx("vercel-ai.json"), encoding="utf-8") as fh:
        doc = json.load(fh)
    records = otel_voice.flatten(doc)
    assert SENTINEL not in json.dumps(records)
    assert all("ai.prompt.messages" not in r["attributes"] for r in records)


# --- voice conventions on export ---------------------------------------------------

def _otlp_spans(doc: dict) -> list:
    return [sp for rs in doc["resourceSpans"] for ss in rs["scopeSpans"] for sp in ss["spans"]]


def _decoded(sp: dict) -> dict:
    return {a["key"]: otel_voice._any(a["value"]) for a in sp["attributes"]}


def test_livekit_turns_carry_barge_in_and_interruption(tmp_path):
    vt = _ingest(tmp_path, _fx("livekit-barge-in.json"))
    doc, summary = voice_semconv.to_otlp_json(vt)
    assert summary["turns"] == 2
    spans = _otlp_spans(doc)
    root = next(sp for sp in spans if sp["name"] == "voice.conversation")
    turns = [_decoded(sp) for sp in spans if sp["name"] == "voice.turn"]
    t1, t2 = turns
    assert t1["hotato.voice.turn.index"] == 1 and t2["hotato.voice.turn.index"] == 2
    assert t1["hotato.voice.turn.end_reason"] == "completed"
    assert t1["hotato.voice.latency.time_to_first_audio"] == pytest.approx(1.2)
    assert t1["hotato.voice.latency.stt"] == pytest.approx(0.21)
    assert t1["hotato.voice.latency.end_of_turn"] == pytest.approx(0.45)
    assert t1["hotato.voice.latency.llm_ttft"] == pytest.approx(0.33)
    assert t1["hotato.voice.latency.tts_ttfb"] == pytest.approx(0.14)
    assert t1["hotato.voice.barge_in.count"] == 0
    assert t2["hotato.voice.interrupted"] is True
    assert t2["hotato.voice.turn.end_reason"] == "interrupted"
    assert t2["hotato.voice.barge_in.count"] == 1
    assert t2["hotato.voice.barge_in.stop_latency"] == pytest.approx(0.7)
    assert t2["hotato.voice.talk_over.duration"] == pytest.approx(0.7)
    conv = _decoded(root)
    assert conv["hotato.voice.turn.count"] == 2
    assert conv["hotato.voice.barge_in.count"] == 1
    # every stage span is parented to a voice.turn or the root
    ids = {sp["spanId"] for sp in spans}
    assert all(sp.get("parentSpanId") in ids for sp in spans if sp is not root)


def test_pipecat_turn_flag_and_stage_latency(tmp_path):
    vt = _ingest(tmp_path, _fx("pipecat-interrupted.json"))
    turns = voice_semconv.turn_windows(vt)
    assert [t["attributes"]["hotato.voice.interrupted"] for t in turns] == [False, True]
    assert turns[0]["attributes"]["hotato.voice.latency.stt"] == pytest.approx(0.25)
    assert turns[1]["attributes"]["hotato.voice.latency.llm_ttft"] == pytest.approx(0.41)
    assert (turns[0]["start"], turns[0]["end"]) == (pytest.approx(0.0), pytest.approx(3.5))


def test_cancel_latency_from_tts_cancel_events():
    spans = [
        {"type": "llm", "start_sec": 0.0, "end_sec": 0.5},
        {"type": "agent_audio_active", "start_sec": 0.6, "end_sec": 2.0},
        {"type": "agent_audio_active", "start_sec": 2.4, "end_sec": 3.0},
        {"type": "caller_audio_active", "start_sec": 2.6, "end_sec": 3.4},
        {"type": "tts_cancel_requested", "time_sec": 2.7},
        {"type": "tts_audio_stopped", "time_sec": 3.0},
    ]
    (turn,) = voice_semconv.turn_windows({"spans": spans})
    a = turn["attributes"]
    assert a["hotato.voice.interruption.cancel_latency"] == pytest.approx(0.3)
    assert a["hotato.voice.interrupted"] is True
    assert a["hotato.voice.agent_audio.max_gap"] == pytest.approx(0.4)
    assert a["hotato.voice.barge_in.count"] == 1


def test_untimed_values_are_left_out_never_zero():
    (turn,) = voice_semconv.turn_windows({"spans": [{"type": "llm", "start_sec": 0, "end_sec": 1}]})
    a = turn["attributes"]
    for key in ("hotato.voice.barge_in.count", "hotato.voice.talk_over.duration",
                "hotato.voice.interrupted", "hotato.voice.latency.stt",
                "hotato.voice.latency.time_to_first_audio"):
        assert key not in a


# --- round trip ------------------------------------------------------------------

_KEEP = ("hotato.step.type", "hotato.source.dialect", "gen_ai.request.model",
         "gen_ai.usage.input_tokens", "gen_ai.usage.output_tokens",
         "hotato.voice.latency.llm_ttft", "hotato.voice.interrupted")


def _comparable(vt: dict, keep=_KEEP) -> list:
    out = []
    for s in vt["spans"]:
        if s["type"] in ("voice.conversation", "voice.turn"):
            continue
        t = s.get("start_sec", s.get("time_sec"))
        out.append((s["type"], round(t, 6) if t is not None else None,
                    round(s["end_sec"], 6) if s.get("end_sec") is not None else None,
                    s.get("name"), tuple((k, _attrs(s).get(k)) for k in keep)))
    return sorted(out, key=repr)


def _stage_ms(vt: dict) -> list:
    r = latency_stages.compute(vt)
    return [{k: v["ms"] for k, v in t["stages"].items()} for t in r["turns"]]


@pytest.mark.parametrize("fixture", sorted(EXPECT) + ["demo"])
def test_ingest_export_ingest_round_trips(tmp_path, fixture):
    src = DEMO_OTEL if fixture == "demo" else _fx(fixture)
    vt1_path = tmp_path / "vt1.jsonl"
    assert cli.main(["trace", "ingest", "--otel", src, "--out", str(vt1_path)]) == 0
    otlp = tmp_path / "otlp.json"
    rc = cli.main(["trace", "export", str(vt1_path), "--format", "otlp-json",
                   "--out", str(otlp)])
    assert rc == 0
    with open(otlp, encoding="utf-8") as fh:
        doc = json.load(fh)
    # a standard export the console's OTLP receiver also reads as one call
    records = otel_voice.flatten(otel_voice.parse_request(
        json.dumps(doc).encode("utf-8"), "application/json"))
    assert len(otel_voice.group_calls(records)) == 1
    vt1 = _trace.load_voice_trace_jsonl(str(vt1_path))
    vt2 = _ingest(tmp_path, str(otlp), name="vt2.jsonl")
    # hotato's bridge JSONL is not mapped on ingest; its OTLP form is
    keep = () if fixture == "demo" else _KEEP
    assert _comparable(vt2, keep) == _comparable(vt1, keep)
    assert not vt2["source"].get("warnings")
    s1, s2 = _stage_ms(vt1), _stage_ms(vt2)
    assert len(s2) == len(s1)
    for got, want in zip(s2, s1):  # approx takes one flat mapping at a time
        assert got == pytest.approx(want)
    # exporting the re-ingested trace regenerates the same voice spans
    doc2, _ = voice_semconv.to_otlp_json(vt2)
    turns1 = [_decoded(sp) for sp in _otlp_spans(doc) if sp["name"] == "voice.turn"]
    turns2 = [_decoded(sp) for sp in _otlp_spans(doc2) if sp["name"] == "voice.turn"]
    assert turns2 == turns1


def test_export_is_deterministic(tmp_path):
    vt = _ingest(tmp_path, _fx("livekit-barge-in.json"))
    assert voice_semconv.to_otlp_json(vt) == voice_semconv.to_otlp_json(vt)


def test_export_restores_wall_clock_only_with_identifiers(tmp_path):
    plain = _ingest(tmp_path, _fx("pipecat-interrupted.json"), name="a.jsonl")
    kept = _ingest(tmp_path, _fx("pipecat-interrupted.json"), "--include-identifiers",
                   name="b.jsonl")
    assert "t0_unix_nano" not in plain["source"]
    assert kept["source"]["t0_unix_nano"] == 1764000000000000000
    root = _otlp_spans(voice_semconv.to_otlp_json(kept)[0])[0]
    assert root["startTimeUnixNano"] == "1764000000000000000"
    root = _otlp_spans(voice_semconv.to_otlp_json(plain)[0])[0]
    assert root["startTimeUnixNano"] == "1000000000"


def test_export_cli_json_summary(tmp_path, capsys):
    vt_path = tmp_path / "vt.jsonl"
    cli.main(["trace", "ingest", "--otel", _fx("livekit-barge-in.json"), "--out", str(vt_path)])
    capsys.readouterr()
    out = tmp_path / "o.json"
    rc = cli.main(["trace", "export", str(vt_path), "--format", "otlp-json", "--out", str(out),
                   "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["format"] == "otlp-json"
    assert payload["otlp"]["turns"] == 2


# --- bad input -----------------------------------------------------------------------

def test_bad_and_partial_input_warns_and_keeps_going(tmp_path, capsys):
    out = tmp_path / "vt.jsonl"
    rc = cli.main(["trace", "ingest", "--otel", _fx("bad-partial.json"), "--out", str(out)])
    assert rc == 0
    text = capsys.readouterr().out
    assert "warning:" in text
    vt = _trace.load_voice_trace_jsonl(str(out))
    warnings = " | ".join(vt["source"]["warnings"])
    for phrase in ("match no known OpenTelemetry dialect", "no start time",
                   "no usable start or end time", "not unix nanoseconds",
                   "end before they start", "not OTel key/value objects",
                   "not JSON objects"):
        assert phrase in warnings
    by_type = {s["type"]: s for s in vt["spans"]}
    assert by_type["no_start_here"]["time_sec"] == pytest.approx(1.0)
    assert by_type["backwards"]["time_sec"] == pytest.approx(2.0)
    assert by_type["never_timed"]["time_sec"] is None
    assert by_type["chat gpt-4o"]["attributes"]["hotato.source.dialect"] == "otel_genai"
    # export copes too: untimed spans are counted, not written
    otlp = tmp_path / "o.json"
    assert cli.main(["trace", "export", str(out), "--format", "otlp-json",
                     "--out", str(otlp)]) == 0
    assert "2 untimed span(s) not exported" in capsys.readouterr().out


def test_unknown_dialect_only_is_kept_with_a_warning(tmp_path):
    doc = {"resourceSpans": [{"scopeSpans": [{"spans": [
        {"name": "mystery.step", "startTimeUnixNano": "5", "endTimeUnixNano": "9",
         "attributes": [{"key": "acme.x", "value": {"intValue": "4"}}]}]}]}]}
    src = tmp_path / "u.json"
    src.write_text(json.dumps(doc), encoding="utf-8")
    vt = _ingest(tmp_path, str(src))
    assert vt["source"]["dialects"] == {"unknown": 1}
    assert "mystery.step" in vt["source"]["warnings"][0]
    assert vt["spans"][0]["attributes"] == {"acme.x": 4}


def test_no_timestamps_at_all_is_a_clear_refusal(tmp_path, capsys):
    doc = {"resourceSpans": [{"scopeSpans": [{"spans": [{"name": "a"}, {"name": "b",
                                                        "startTimeUnixNano": "x"}]}]}]}
    src = tmp_path / "n.json"
    src.write_text(json.dumps(doc), encoding="utf-8")
    out = tmp_path / "vt.jsonl"
    rc = cli.main(["trace", "ingest", "--otel", str(src), "--out", str(out)])
    assert rc == 2
    assert not out.exists()
    assert "no timestamped spans" in capsys.readouterr().err


# --- the written spec --------------------------------------------------------------------

def test_doc_lists_every_attribute_with_type_and_unit():
    with open(DOC, encoding="utf-8") as fh:
        doc = fh.read()
    for name, typ, unit, _ex, _on, _meaning in voice_semconv.ATTRIBUTES:
        row = f"| `{name}` | {typ} | {('`' + unit + '`') if unit else '-'} |"
        assert row in doc, name
    for span_name, _ in voice_semconv.SPAN_NAMES:
        assert f"`{span_name}`" in doc
    for _f, key, _how, _d in otel_dialects.FIELD_TABLE:
        assert f"`{key}`" in doc, key
    for dialect, _ in otel_dialects.DIALECTS:
        assert f"`{dialect}`" in doc, dialect
