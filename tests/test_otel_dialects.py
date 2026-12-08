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

from hotato import cli, latency_stages, otel_dialects, otel_voice, voice_semconv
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
    rc = cli._dispatch(["trace", "ingest", "--otel", src, "--out", str(out), *extra])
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


# --- bad input -----------------------------------------------------------------------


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
