"""OTLP trace ingestion for voice agents (hotato.otel_voice): protobuf and
JSON decoding, grouping spans into calls, content attributes dropped, and the
per-stage latency of three fixture traces -- one shaped by the OpenTelemetry
GenAI semantic conventions v0.1.0 realtime spans (``realtime_inference``,
``user_speech``), one by LiveKit Agents tracing, one by Pipecat tracing.
Stdlib only; no network."""

from __future__ import annotations

import base64
import copy
import json
import os

import pytest

from hotato import latency_stages as L
from hotato import otel_voice as o
from tests import _otlp_proto as pb

HERE = os.path.join(os.path.dirname(__file__), "data", "otel")


def load(name):
    with open(os.path.join(HERE, name)) as f:
        return json.load(f)


def summary(result):
    return {s["stage"]: (s["status"], s["p50_ms"], s["p95_ms"], s["n"])
            for s in result["stages"]}


def per_turn(result, key):
    return [t["stages"][key]["ms"] for t in result["turns"]]


# --- the three fixture shapes --------------------------------------------------

def test_genai_realtime_spans_make_one_call_with_end_to_end_latency():
    groups = o.group_calls(o.flatten(load("otlp-genai-realtime.json")))
    assert len(groups) == 1
    g = groups[0]
    assert g["call_ids"][:2] == ["conv_realtime_01", "sess_5j66UpCpwteGg4YSxUnt7lPY"]
    assert g["agent_id"] == "voice-concierge" and g["stack"] == "otel"
    r = o.latency(g["records"])
    assert r["turn_basis"].startswith("one turn per LLM call")
    assert per_turn(r, "e2e") == [420.0, 550.0, 380.0, 610.0, 470.0]
    assert per_turn(r, "llm_total") == [2580.0, 2450.0, 2620.0, 2390.0, 2530.0]
    s = summary(r)
    assert s["e2e"] == ("measured", 470.0, 610.0, 5)
    assert s["stt"][0] == s["tts_ttfb"][0] == s["turn_detection"][0] == "not captured"
    basis = r["turns"][0]["stages"]["e2e"]["basis"]
    assert basis == "realtime_inference gpt-realtime start minus caller speech end"


def test_livekit_spans_carry_turn_detection_from_end_of_turn_delay():
    g = o.group_calls(o.flatten(load("otlp-livekit-agents.json")))[0]
    assert g["call_ids"][:2] == ["call-7f3a", "AJ_kd83Hs"]
    assert g["stack"] == "livekit" and g["agent_id"] == "concierge"
    r = o.latency(g["records"])
    assert per_turn(r, "turn_detection") == [350.0, 500.0, 420.0, 610.0, 450.0]
    assert r["turns"][0]["stages"]["turn_detection"]["basis"] == \
        "lk.end_of_turn_delay on user_turn"
    s = summary(r)
    assert s["turn_detection"] == ("measured", 450.0, 610.0, 5)
    assert s["stt"] == ("measured", 300.0, 330.0, 5)
    assert s["llm_ttft"] == ("measured", 380.0, 520.0, 5)
    assert s["tts_ttfb"] == ("measured", 220.0, 300.0, 5)
    assert s["e2e"] == ("measured", 1340.0, 1420.0, 5)


def test_pipecat_spans_group_by_conversation_id():
    g = o.group_calls(o.flatten(load("otlp-pipecat.json")))[0]
    assert g["call_ids"] == ["pc-conv-42"]
    assert g["stack"] == "pipecat" and g["agent_id"] == "pipecat-agent"
    s = summary(o.latency(g["records"]))
    assert s["stt"] == ("measured", 220.0, 300.0, 5)
    assert s["llm_ttft"] == ("measured", 450.0, 620.0, 5)
    assert s["llm_total"] == ("measured", 950.0, 1200.0, 5)
    assert s["tts_ttfb"] == ("measured", 180.0, 250.0, 5)
    assert s["e2e"] == ("measured", 1150.0, 1300.0, 5)
    assert s["turn_detection"] == ("not captured", None, None, 0)


def test_eou_detection_span_duration_is_the_fallback():
    doc = load("otlp-livekit-agents.json")
    for s in doc["resourceSpans"][0]["scopeSpans"][0]["spans"]:
        s["attributes"] = [a for a in s["attributes"] if a["key"] != "lk.end_of_turn_delay"]
    r = o.latency(o.flatten(doc))
    assert per_turn(r, "turn_detection") == [500.0] * 5
    assert r["turns"][0]["stages"]["turn_detection"]["basis"] == "eou_detection span duration"


def test_render_text_has_a_turn_detection_column():
    text = L.render_text(o.latency(o.flatten(load("otlp-livekit-agents.json"))))
    assert "Turn detection" in text and "turn_det" in text


# --- content and ids --------------------------------------------------------------

def test_content_attributes_are_not_kept():
    for name, gone in (("otlp-genai-realtime.json", "gen_ai.input.messages"),
                       ("otlp-livekit-agents.json", "lk.user_transcript"),
                       ("otlp-pipecat.json", "transcript"),
                       ("otlp-pipecat.json", "text")):
        recs = o.flatten(load(name))
        assert all(gone not in r["attributes"] for r in recs), (name, gone)
    rec = next(r for r in o.flatten(load("otlp-genai-realtime.json"))
               if r["name"].startswith("realtime_inference"))
    assert rec["attributes"]["gen_ai.response.finish_reasons"] == ["stop"]
    assert rec["attributes"]["gen_ai.usage.audio.input_tokens"] == 120


def test_long_strings_are_cut():
    doc = load("otlp-pipecat.json")
    span = doc["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
    span["attributes"].append({"key": "note", "value": {"stringValue": "x" * 5000}})
    rec = o.flatten(doc)[0]
    assert len(rec["attributes"]["note"]) == o.MAX_ATTR_CHARS


def test_base64_ids_are_read_as_hex():
    doc = load("otlp-pipecat.json")
    s = doc["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
    hex_tid = s["traceId"]
    s["traceId"] = base64.b64encode(bytes.fromhex(hex_tid)).decode()
    assert o.flatten(doc)[0]["trace_id"] == hex_tid


def test_traces_naming_one_conversation_are_one_call():
    doc = load("otlp-pipecat.json")
    spans = doc["resourceSpans"][0]["scopeSpans"][0]["spans"]
    for s in spans[len(spans) // 2:]:  # each half holds a turn span with conversation.id
        s["traceId"] = "f" * 32
    groups = o.group_calls(o.flatten(doc))
    assert len(groups) == 1
    assert sorted(groups[0]["trace_ids"]) == sorted({"4bf92f3577b34da6a3ce929d0e0e4736", "f" * 32})


def test_a_trace_with_no_call_id_has_no_candidates():
    doc = load("otlp-livekit-agents.json")
    for s in doc["resourceSpans"][0]["scopeSpans"][0]["spans"]:
        s["attributes"] = [a for a in s["attributes"] if not a["key"].startswith("lk.room")
                           and a["key"] != "lk.job_id"]
    assert o.group_calls(o.flatten(doc))[0]["call_ids"] == []


# --- protobuf -----------------------------------------------------------------

@pytest.mark.parametrize("name", ["otlp-genai-realtime.json", "otlp-livekit-agents.json",
                                  "otlp-pipecat.json"])
def test_protobuf_decodes_to_the_same_records_as_json(name):
    doc = load(name)
    from_pb = o.flatten(o.parse_request(pb.export_request(doc), "application/x-protobuf"))
    from_json = o.flatten(o.parse_request(json.dumps(doc).encode(), "application/json"))
    assert from_pb == from_json
    assert o.latency(from_pb) == o.latency(from_json)


def test_protobuf_negative_ints_and_nested_values():
    doc = load("otlp-pipecat.json")
    s = doc["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
    s["attributes"] += [
        {"key": "neg", "value": {"intValue": "-5"}},
        {"key": "kv", "value": {"kvlistValue": {"values": [
            {"key": "a", "value": {"boolValue": True}}]}}}]
    rec = o.flatten(o.decode_protobuf(pb.export_request(doc)))[0]
    assert rec["attributes"]["neg"] == -5 and rec["attributes"]["kv"] == {"a": True}


@pytest.mark.parametrize("data", [b"\x0a\x05abc", b"\x0a", b"\x0f\x00", b"\x00\x01",
                                  b"\x0a\x80\x80\x80\x80\x80\x80\x80\x80\x80\x80\x01"])
def test_malformed_protobuf_raises(data):
    with pytest.raises(o.OtlpError):
        o.decode_protobuf(data)


def test_partial_success_response_encoding():
    assert o.encode_partial_success(0, "") == b""
    raw = o.encode_partial_success(3, "too many")
    # field 1 (partial_success), inside: field 1 = 3, field 2 = "too many"
    assert raw == b"\x0a\x0c\x08\x03\x12\x08too many"


@pytest.mark.parametrize("body,ct,msg", [
    (b"{}", "text/plain", "unsupported content type"),
    (b"not json", "application/json", "not valid JSON"),
    (b"[1]", "application/json", "resourceSpans"),
])
def test_parse_request_errors(body, ct, msg):
    with pytest.raises(o.OtlpError, match=msg):
        o.parse_request(body, ct)


def test_spans_without_a_start_time_are_skipped():
    doc = copy.deepcopy(load("otlp-pipecat.json"))
    spans = doc["resourceSpans"][0]["scopeSpans"][0]["spans"]
    spans[0].pop("startTimeUnixNano")
    assert len(o.flatten(doc)) == len(spans) - 1


# --- hostile or odd input ---------------------------------------------------------

def test_merging_is_transitive_and_order_free():
    def trace(tid, *ids):
        attrs = [{"key": "session.id", "value": {"stringValue": i}} for i in ids[:1]]
        attrs += [{"key": "gen_ai.conversation.id", "value": {"stringValue": i}} for i in ids[1:]]
        return {"traceId": tid, "spanId": tid[:16], "name": "s",
                "startTimeUnixNano": "1764000000000000000", "attributes": attrs}

    # t1 names a, t2 names b, t3 names both: one call
    spans = [trace("1" * 32, "a"), trace("2" * 32, "b"), trace("3" * 32, "a", "b")]
    for order in (spans, spans[::-1]):
        doc = {"resourceSpans": [{"scopeSpans": [{"spans": order}]}]}
        groups = o.group_calls(o.flatten(doc))
        assert len(groups) == 1
        assert sorted(groups[0]["trace_ids"]) == ["1" * 32, "2" * 32, "3" * 32]


@pytest.mark.parametrize("value", [1e999, "1e999", 10 ** 400, -5, "x", None, True])
def test_unusable_timestamps_skip_the_span(value):
    doc = {"resourceSpans": [{"scopeSpans": [{"spans": [
        {"traceId": "a" * 32, "spanId": "b" * 16, "name": "s", "startTimeUnixNano": value}]}]}]}
    assert o.flatten(doc) == []


def test_non_finite_and_huge_values_read_as_none():
    doc = {"resourceSpans": [{"resource": "not an object", "scopeSpans": [{"spans": [
        {"traceId": "a" * 32, "spanId": "b" * 16, "name": "s\x00x",
         "startTimeUnixNano": "1764000000000000000", "attributes": [
             {"key": "nan", "value": {"doubleValue": "NaN"}},
             {"key": "inf", "value": {"doubleValue": float("inf")}},
             {"key": "big", "value": {"intValue": str(10 ** 30)}},
             {"key": "nul", "value": {"stringValue": "a\x00b"}}]}]}]}]}
    (rec,) = o.flatten(doc)
    assert rec["attributes"] == {"nan": None, "inf": None, "big": None, "nul": "ab"}
    assert rec["name"] == "sx" and rec["resource"] == {}
    json.dumps(rec, allow_nan=False)


def test_deep_nesting_reads_as_none():
    v = {"stringValue": "leaf"}
    for _ in range(40):
        v = {"arrayValue": {"values": [v]}}
    doc = {"resourceSpans": [{"scopeSpans": [{"spans": [
        {"traceId": "a" * 32, "spanId": "b" * 16, "name": "s",
         "startTimeUnixNano": "1764000000000000000",
         "attributes": [{"key": "deep", "value": v}, {"key": "ok", "value": {"intValue": "1"}}]}]}]}]}
    # both encodings: the deep value reads as null, the span and its other
    # attributes are kept (protobuf used to refuse the whole request)
    for d in (doc, o.decode_protobuf(pb.export_request(doc))):
        (rec,) = o.flatten(d)
        assert "leaf" not in json.dumps(rec)
        assert rec["attributes"]["ok"] == 1


def test_protobuf_arrays_and_kvlists_are_capped():
    big = {"arrayValue": {"values": [{"intValue": str(i)} for i in range(500)]}}
    kv = {"kvlistValue": {"values": [{"key": "k%d" % i, "value": {"intValue": "1"}}
                                     for i in range(500)]}}
    doc = {"resourceSpans": [{"scopeSpans": [{"spans": [
        {"traceId": "a" * 32, "spanId": "b" * 16, "name": "s",
         "startTimeUnixNano": "1764000000000000000",
         "attributes": [{"key": "arr", "value": big}, {"key": "kv", "value": kv}]}]}]}]}
    attrs = o.decode_protobuf(pb.export_request(doc))["resourceSpans"][0][
        "scopeSpans"][0]["spans"][0]["attributes"]
    assert len(attrs[0]["value"]["arrayValue"]["values"]) == o.MAX_ATTRS
    assert len(attrs[1]["value"]["kvlistValue"]["values"]) == o.MAX_ATTRS


def test_a_request_past_the_value_budget_is_refused(monkeypatch):
    monkeypatch.setattr(o, "MAX_REQUEST_VALUES", 50)
    doc = load("otlp-pipecat.json")
    with pytest.raises(o.OtlpError, match="more than 50 attribute values and events"):
        o.flatten(doc)
    with pytest.raises(o.OtlpError, match="more than 50 attribute values and events"):
        o.decode_protobuf(pb.export_request(doc))
    # a span of empty events, each with empty attributes: a few bytes per
    # entry, so the entries themselves must count
    ev = b"\x1a\x00" * 100           # event field 3 (attributes): 100 empty KeyValues
    sp = pb._ld(11, ev) * 10          # span field 11: 10 such events
    req = pb._ld(1, pb._ld(2, pb._ld(2, sp)))
    with pytest.raises(o.OtlpError, match="attribute values and events"):
        o.decode_protobuf(req)


def test_content_keys_are_dropped_inside_nested_values():
    kv = {"kvlistValue": {"values": [
        {"key": "text", "value": {"stringValue": "secret words"}},
        {"key": "lang", "value": {"stringValue": "en"}},
        {"key": "inner", "value": {"arrayValue": {"values": [{"kvlistValue": {"values": [
            {"key": "gen_ai.prompt.0.content", "value": {"stringValue": "secret prompt"}},
            {"key": "n", "value": {"intValue": "2"}}]}}]}}}]}}
    doc = {"resourceSpans": [{"scopeSpans": [{"spans": [
        {"traceId": "a" * 32, "spanId": "b" * 16, "name": "s",
         "startTimeUnixNano": "1764000000000000000",
         "attributes": [{"key": "meta", "value": kv}]}]}]}]}
    (rec,) = o.flatten(doc)
    assert "secret" not in json.dumps(rec)
    assert rec["attributes"]["meta"] == {"lang": "en", "inner": [{"n": 2}]}


def test_overlong_ids_are_dropped():
    doc = {"resourceSpans": [{"scopeSpans": [{"spans": [
        {"traceId": "a" * 200, "spanId": "b" * 16, "name": "s",
         "startTimeUnixNano": "1764000000000000000"}]}]}]}
    assert o.flatten(doc)[0]["trace_id"] == ""


def test_attribute_and_event_counts_are_capped():
    attrs = [{"key": "k%d" % i, "value": {"intValue": str(i)}} for i in range(500)]
    events = [{"name": "e", "timeUnixNano": "1764000000000000000"}] * 500
    doc = {"resourceSpans": [{"resource": {"attributes": []}, "scopeSpans": [
        {"scope": {"name": "x"}, "spans": [
            {"traceId": "a" * 32, "spanId": "b" * 16, "name": "s",
             "startTimeUnixNano": "1764000000000000000", "endTimeUnixNano": "1764000001000000000",
             "attributes": attrs, "events": events}]}]}]}
    for rec in (o.flatten(doc)[0], o.flatten(o.decode_protobuf(pb.export_request(doc)))[0]):
        assert len(rec["attributes"]) == o.MAX_ATTRS
        assert len(rec["events"]) == o.MAX_EVENTS


def test_a_request_past_the_span_limit_is_refused(monkeypatch):
    monkeypatch.setattr(o, "MAX_REQUEST_SPANS", 5)
    doc = load("otlp-pipecat.json")
    with pytest.raises(o.OtlpError, match="more than 5 spans"):
        o.flatten(doc)
    with pytest.raises(o.OtlpError, match="more than 5 spans"):
        o.decode_protobuf(pb.export_request(doc))
    # empty entries count too, so a body of empty messages cannot expand
    with pytest.raises(o.OtlpError, match="more than 5 spans"):
        o.decode_protobuf(b"\x0a\x00" * 10)
