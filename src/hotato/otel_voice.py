"""OTLP trace ingestion for voice agents: OTLP/HTTP JSON or protobuf in, one
hotato call per conversation out, with per-stage latency.

Reads an OpenTelemetry ``ExportTraceServiceRequest`` -- the body an OTLP/HTTP
exporter POSTs to ``/v1/traces`` -- in either encoding:

* ``application/json``: the OTLP/JSON mapping (hex ``traceId``/``spanId``,
  ``startTimeUnixNano`` as a string or number, ``{"key", "value": {...}}``
  attributes);
* ``application/x-protobuf``: the binary message, decoded here with a small
  stdlib reader for the fields hotato uses (no protobuf dependency). Fields it
  does not use are skipped by wire type, so a newer exporter still decodes.

Spans are grouped into calls: every span of a trace belongs to one call, and
traces that name the same conversation are one call. A call's id candidates,
in order, come from the attributes in :data:`CALL_ID_KEYS` (span attributes
first, then the resource); a trace that names none is keyed by its trace id.

Recognized span shapes (span names and attributes, see
``docs/LATENCY-STAGES.md`` for what each stage reads):

* OpenTelemetry GenAI semantic conventions (semantic-conventions-genai v0.1.0,
  status Development): ``realtime_inference {model}`` and ``user_speech``
  spans, ``chat {model}`` spans, ``gen_ai.conversation.id`` and
  ``gen_ai.realtime_session.id``;
* LiveKit Agents tracing: ``agent_session``, ``user_turn``, ``agent_turn``,
  ``eou_detection``, ``llm_node`` / ``llm_request``, ``tts_node`` /
  ``tts_request``, ``user_speaking`` / ``agent_speaking`` and the ``lk.*``
  latency attributes;
* Pipecat tracing: ``conversation``, ``turn``, ``stt``, ``llm``, ``tts`` with
  ``metrics.ttfb`` and ``conversation.id``.

Content is not kept: the attributes in :data:`CONTENT_KEYS` (prompts,
completions, transcripts, tool definitions) are dropped and any other string
value is cut to :data:`MAX_ATTR_CHARS` characters. Deterministic and
stdlib-only; this module makes no network call.
"""

from __future__ import annotations

import base64
import binascii
import json
import math
import re
import struct
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple

from . import latency_stages, otel_dialects

__all__ = [
    "CALL_ID_KEYS",
    "CONTENT_KEYS",
    "MAX_ATTR_CHARS",
    "OtlpError",
    "call_bounds",
    "decode_protobuf",
    "detect_stack",
    "encode_partial_success",
    "flatten",
    "group_calls",
    "latency",
    "parse_request",
    "voice_spans",
]

# Attribute keys that name a call, in the order a new call takes its id from.
# Every candidate is tried against the calls already stored, so a trace that
# carries a platform's own call id under ``hotato.call_id`` joins that call.
CALL_ID_KEYS: Tuple[str, ...] = (
    "hotato.call_id",
    "gen_ai.conversation.id",
    "conversation.id",              # Pipecat conversation / turn spans
    "session.id",
    "gen_ai.realtime_session.id",
    "lk.room_name",                 # LiveKit Agents session spans
    "lk.job_id",
)

# Attribute keys that hold conversation content: never stored.
CONTENT_KEYS = frozenset((
    "gen_ai.input.messages", "gen_ai.output.messages", "gen_ai.system_instructions",
    "gen_ai.tool.definitions", "gen_ai.prompt", "gen_ai.completion",
    "gen_ai.tool.call.arguments", "gen_ai.tool.call.result",
    "input.value", "output.value",
    "lk.chat_ctx", "lk.instructions", "lk.user_input", "lk.user_transcript",
    "lk.response.text", "lk.response.function_calls", "lk.function_tools",
    "lk.function_tool.arguments", "lk.function_tool.output", "lk.input_text",
    "transcript", "text", "input", "output", "messages", "system", "tools",
))
_CONTENT_PREFIXES = ("gen_ai.prompt.", "gen_ai.completion.")
MAX_ATTR_CHARS = 1000
# Bounds on one request, so a small body cannot expand without limit: spans
# (and resource / scope entries) per request, attributes per span, resource
# or event (the OpenTelemetry SDK's own default), events per span.
MAX_REQUEST_SPANS = 50000
MAX_ATTRS = 128
MAX_EVENTS = 128
# attribute values (nested ones included) plus events, over the whole request
MAX_REQUEST_VALUES = 500000
_MAX_NS = (1 << 63) - 1
_MAX_ID_HEX = 64
_MAX_DEPTH = 16
_HEX = re.compile(r"[0-9a-fA-F]+")


class OtlpError(ValueError):
    """The body is not a readable OTLP trace export."""


class _Budget:
    """Counts the attribute values and events one request decodes, so a small
    body of empty entries cannot expand into millions of objects."""

    __slots__ = ("n",)

    def __init__(self) -> None:
        self.n = 0

    def take(self) -> None:
        self.n += 1
        if self.n > MAX_REQUEST_VALUES:
            raise OtlpError(f"more than {MAX_REQUEST_VALUES} attribute values and events "
                            "in one request")


# --- protobuf (wire format) ----------------------------------------------------

def _varint(buf: bytes, i: int) -> Tuple[int, int]:
    shift = result = 0
    while True:
        if i >= len(buf):
            raise OtlpError("protobuf: truncated varint")
        b = buf[i]
        i += 1
        result |= (b & 0x7F) << shift
        if not b & 0x80:
            return result, i
        shift += 7
        if shift > 63:
            raise OtlpError("protobuf: varint longer than 64 bits")


def _fields(buf: bytes) -> Iterator[Tuple[int, int, Any]]:
    """(field number, wire type, value) for every field of one message; a
    length-delimited value is the raw bytes, a fixed64 the unsigned int."""
    i, n = 0, len(buf)
    while i < n:
        key, i = _varint(buf, i)
        field, wt = key >> 3, key & 7
        if field == 0:
            raise OtlpError("protobuf: field number 0")
        if wt == 0:
            val, i = _varint(buf, i)
        elif wt == 1:
            if i + 8 > n:
                raise OtlpError("protobuf: truncated fixed64")
            val = struct.unpack_from("<Q", buf, i)[0]
            i += 8
        elif wt == 2:
            size, i = _varint(buf, i)
            if i + size > n:
                raise OtlpError("protobuf: truncated length-delimited field")
            val = buf[i:i + size]
            i += size
        elif wt == 5:
            if i + 4 > n:
                raise OtlpError("protobuf: truncated fixed32")
            val = struct.unpack_from("<I", buf, i)[0]
            i += 4
        else:
            raise OtlpError(f"protobuf: unsupported wire type {wt}")
        yield field, wt, val


def _text(b: Any) -> str:
    if not isinstance(b, (bytes, bytearray)):
        raise OtlpError("protobuf: expected a string field")
    return bytes(b).decode("utf-8", "replace").replace("\x00", "")


def _pb_list(buf: bytes, read: Any, budget: _Budget, depth: int) -> List[Any]:
    """The first MAX_ATTRS entries (field 1) of an ArrayValue / KeyValueList."""
    out: List[Any] = []
    for f, w, v in _fields(buf):
        if f == 1 and w == 2:
            if len(out) >= MAX_ATTRS:
                break
            out.append(read(v, budget, depth))
    return out


def _pb_any(buf: bytes, budget: _Budget, depth: int = 0) -> dict:
    """One AnyValue in its OTLP/JSON shape; nested past _MAX_DEPTH it reads as
    an empty value (None once flattened), the way the JSON path reads it."""
    budget.take()
    if depth > _MAX_DEPTH:
        return {}
    for field, wt, val in _fields(buf):
        if field == 1 and wt == 2:
            return {"stringValue": _text(val)}
        if field == 2 and wt == 0:
            return {"boolValue": bool(val)}
        if field == 3 and wt == 0:
            return {"intValue": str(val - (1 << 64) if val >= 1 << 63 else val)}
        if field == 4 and wt == 1:
            return {"doubleValue": struct.unpack("<d", struct.pack("<Q", val))[0]}
        if field == 5 and wt == 2:
            return {"arrayValue": {"values": _pb_list(val, _pb_any, budget, depth + 1)}}
        if field == 6 and wt == 2:
            return {"kvlistValue": {"values": _pb_list(val, _pb_kv, budget, depth + 1)}}
        if field == 7 and wt == 2:
            return {"bytesValue": base64.b64encode(bytes(val)).decode("ascii")}
    return {}


def _pb_kv(buf: bytes, budget: _Budget, depth: int = 0) -> dict:
    budget.take()  # the entry itself, so keys with no value count too
    out: Dict[str, Any] = {"key": "", "value": {}}
    for field, wt, val in _fields(buf):
        if field == 1 and wt == 2:
            out["key"] = _text(val)
        elif field == 2 and wt == 2:
            out["value"] = _pb_any(val, budget, depth)
    return out


def _pb_attrs(fields: Iterable[Tuple[int, int, Any]], number: int,
              budget: _Budget) -> List[dict]:
    out: List[dict] = []
    for f, w, v in fields:
        if f == number and w == 2 and len(out) < MAX_ATTRS:
            out.append(_pb_kv(v, budget))
    return out


def _pb_event(buf: bytes, budget: _Budget) -> dict:
    budget.take()
    fs = list(_fields(buf))
    ev: Dict[str, Any] = {"attributes": _pb_attrs(fs, 3, budget)}
    for field, wt, val in fs:
        if field == 1 and wt == 1:
            ev["timeUnixNano"] = str(val)
        elif field == 2 and wt == 2:
            ev["name"] = _text(val)
    return ev


def _pb_span(buf: bytes, budget: _Budget) -> dict:
    fs = list(_fields(buf))
    span: Dict[str, Any] = {"attributes": _pb_attrs(fs, 9, budget), "events": []}
    for field, wt, val in fs:
        if wt == 2 and field in (1, 2, 4):
            span[{1: "traceId", 2: "spanId", 4: "parentSpanId"}[field]] = bytes(val).hex()
        elif field == 5 and wt == 2:
            span["name"] = _text(val)
        elif field == 6 and wt == 0:
            span["kind"] = val
        elif field == 7 and wt == 1:
            span["startTimeUnixNano"] = str(val)
        elif field == 8 and wt == 1:
            span["endTimeUnixNano"] = str(val)
        elif field == 11 and wt == 2 and len(span["events"]) < MAX_EVENTS:
            span["events"].append(_pb_event(val, budget))
        elif field == 15 and wt == 2:
            st: Dict[str, Any] = {}
            for f, w, v in _fields(val):
                if f == 2 and w == 2:
                    st["message"] = _text(v)
                elif f == 3 and w == 0:
                    st["code"] = v
            span["status"] = st
    return span


def decode_protobuf(data: bytes) -> dict:
    """An OTLP ``ExportTraceServiceRequest`` in protobuf -> its OTLP/JSON shape
    (only the fields hotato reads). Raises :class:`OtlpError` on a malformed
    message, past MAX_REQUEST_SPANS entries or past MAX_REQUEST_VALUES
    attribute values and events."""
    doc: Dict[str, Any] = {"resourceSpans": []}
    budget = _Budget()
    count = 0

    def bump() -> None:
        nonlocal count
        count += 1
        if count > MAX_REQUEST_SPANS:
            raise OtlpError(f"more than {MAX_REQUEST_SPANS} spans in one request")

    for field, wt, rs_buf in _fields(bytes(data)):
        if field != 1 or wt != 2:
            continue
        bump()
        rs: Dict[str, Any] = {"resource": {"attributes": []}, "scopeSpans": []}
        for f, w, v in _fields(rs_buf):
            if f == 1 and w == 2:
                rs["resource"]["attributes"] = _pb_attrs(_fields(v), 1, budget)
            elif f == 2 and w == 2:
                bump()
                ss: Dict[str, Any] = {"scope": {}, "spans": []}
                for f2, w2, v2 in _fields(v):
                    if f2 == 1 and w2 == 2:
                        for f3, w3, v3 in _fields(v2):
                            if f3 == 1 and w3 == 2:
                                ss["scope"]["name"] = _text(v3)
                            elif f3 == 2 and w3 == 2:
                                ss["scope"]["version"] = _text(v3)
                    elif f2 == 2 and w2 == 2:
                        bump()
                        ss["spans"].append(_pb_span(v2, budget))
                rs["scopeSpans"].append(ss)
        doc["resourceSpans"].append(rs)
    return doc


def _pb_key(field: int, wt: int) -> bytes:
    return _pb_varint((field << 3) | wt)


def _pb_varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def encode_partial_success(rejected_spans: int, message: str) -> bytes:
    """An ``ExportTraceServiceResponse`` in protobuf: empty when nothing was
    rejected, else its ``partial_success`` field."""
    if rejected_spans <= 0 and not message:
        return b""
    inner = b""
    if rejected_spans > 0:
        inner += _pb_key(1, 0) + _pb_varint(int(rejected_spans))
    if message:
        m = message.encode("utf-8")
        inner += _pb_key(2, 2) + _pb_varint(len(m)) + m
    return _pb_key(1, 2) + _pb_varint(len(inner)) + inner


def _trace_json(text):
    # A last-key-wins parser can turn a failed call into a success.
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise OtlpError("duplicate field in trace JSON")
        return obj

    return json.loads(text, object_pairs_hook=unique)


def parse_request(body: bytes, content_type: str) -> dict:
    """The OTLP/JSON shape of one request body, by its content type."""
    ct = (content_type or "").split(";")[0].strip().lower()
    if ct in ("application/x-protobuf", "application/protobuf"):
        return decode_protobuf(body)
    if ct == "application/json" or ct.endswith("+json"):
        try:
            doc = _trace_json(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            raise OtlpError("body is not valid JSON") from None
        if not isinstance(doc, dict) or not isinstance(doc.get("resourceSpans", []), list):
            raise OtlpError("expected an OTLP trace export: an object with resourceSpans")
        return doc
    raise OtlpError("unsupported content type: send application/json or "
                    "application/x-protobuf")


# --- OTLP/JSON -> flat span records -------------------------------------------

def _clean(s: Any) -> str:
    return str(s).replace("\x00", "")


def _any(v: Any, depth: int = 0, budget: Optional[_Budget] = None) -> Any:
    """One OTLP AnyValue as a plain JSON-safe value: no NaN or infinity, no
    NUL character, nothing nested deeper than _MAX_DEPTH (that reads None)."""
    if budget is not None:
        budget.take()
    if not isinstance(v, dict) or depth > _MAX_DEPTH:
        return None
    if "stringValue" in v:
        return _clean(v["stringValue"])
    if "boolValue" in v:
        return bool(v["boolValue"])
    if "intValue" in v:
        try:
            n = int(v["intValue"])
        except (TypeError, ValueError, OverflowError):
            return None
        return n if -(1 << 63) <= n < (1 << 63) else None
    if "doubleValue" in v:
        try:
            f = float(v["doubleValue"])
        except (TypeError, ValueError, OverflowError):
            return None
        return f if math.isfinite(f) else None
    if "arrayValue" in v:
        arr = v["arrayValue"] if isinstance(v["arrayValue"], dict) else {}
        vals = arr.get("values")
        return [_any(x, depth + 1, budget)
                for x in (vals if isinstance(vals, list) else [])[:MAX_ATTRS]]
    if "kvlistValue" in v:
        kv = v["kvlistValue"] if isinstance(v["kvlistValue"], dict) else {}
        return _attrs(kv.get("values"), depth + 1, budget)
    if "bytesValue" in v:
        return _clean(v["bytesValue"])
    return None


def _attrs(items: Any, depth: int = 0, budget: Optional[_Budget] = None) -> dict:
    out: Dict[str, Any] = {}
    for kv in items if isinstance(items, list) else []:
        if len(out) >= MAX_ATTRS:
            break
        if isinstance(kv, dict) and isinstance(kv.get("key"), str):
            key = _clean(kv["key"])[:200]
            if key in out:
                raise OtlpError("duplicate attribute in OTLP trace")
            out[key] = _any(kv.get("value"), depth, budget)
    return out


def _is_content(key: str) -> bool:
    return (key in CONTENT_KEYS or key.startswith(_CONTENT_PREFIXES)
            or otel_dialects.is_content_key(key))


def _strip(v: Any) -> Any:
    """``v`` with content keys removed at every level of nesting."""
    if isinstance(v, dict):
        return {k: _strip(x) for k, x in v.items() if not _is_content(k)}
    if isinstance(v, list):
        return [_strip(x) for x in v]
    return v


def _keep(attrs: dict) -> dict:
    """Attributes without conversation content (at any nesting level); a long
    string is cut, a list or map too long as JSON is dropped."""
    out = {}
    for k, v in attrs.items():
        if _is_content(k):
            continue
        if isinstance(v, str) and len(v) > MAX_ATTR_CHARS:
            v = v[:MAX_ATTR_CHARS]
        elif isinstance(v, (list, dict)):
            v = _strip(v)
            if len(json.dumps(v, sort_keys=True, default=str)) > MAX_ATTR_CHARS:
                continue
        out[k] = v
    return out


def _nanos(v: Any) -> Optional[int]:
    """A unix-nanosecond time within int64, else None."""
    if isinstance(v, bool) or v is None:
        return None
    try:
        n = int(v)
    except (TypeError, ValueError, OverflowError):
        return None
    return n if 0 < n <= _MAX_NS else None


def _hex_id(v: Any) -> str:
    """A trace/span id as lower-case hex. OTLP/JSON writes hex; a base64 value
    (the plain protobuf JSON mapping some tools emit) is converted."""
    if not isinstance(v, str) or not v:
        return ""
    s = v.strip()
    if len(s) > 2 * _MAX_ID_HEX:
        return ""
    if _HEX.fullmatch(s):
        out = s.lower()
    else:
        try:
            out = base64.b64decode(s, validate=True).hex()
        except (binascii.Error, ValueError):
            return ""
    return out if len(out) <= _MAX_ID_HEX else ""


def flatten(doc: dict) -> List[dict]:
    """Every span of an OTLP/JSON export as one flat record: ``trace_id``,
    ``span_id``, ``parent_span_id``, ``name``, ``start_ns``, ``end_ns``,
    ``attributes`` (content dropped), ``events``, ``scope`` and ``resource``.
    A span with no start time is skipped. Raises :class:`OtlpError` past
    MAX_REQUEST_SPANS spans or MAX_REQUEST_VALUES attribute values and events."""
    out: List[dict] = []
    seen = 0
    budget = _Budget()
    for rs in _items(doc.get("resourceSpans")):
        res = rs.get("resource") if isinstance(rs.get("resource"), dict) else {}
        resource = _keep(_attrs(res.get("attributes"), 0, budget))
        for ss in _items(rs.get("scopeSpans") or rs.get("instrumentationLibrarySpans")):
            scope = ss.get("scope") or ss.get("instrumentationLibrary") or {}
            scope_name = _clean(scope.get("name") or "") if isinstance(scope, dict) else ""
            for sp in _items(ss.get("spans")):
                seen += 1
                if seen > MAX_REQUEST_SPANS:
                    raise OtlpError(f"more than {MAX_REQUEST_SPANS} spans in one request")
                start = _nanos(sp.get("startTimeUnixNano"))
                if start is None:
                    continue
                end = _nanos(sp.get("endTimeUnixNano"))
                events = []
                span_events = _items(sp.get("events"))[:MAX_EVENTS]
                for ev in span_events:
                    budget.take()
                    t = _nanos(ev.get("timeUnixNano"))
                    if t is not None:
                        events.append({"name": _clean(ev.get("name") or "event")[:200],
                                       "time_ns": t,
                                       "attributes": _keep(_attrs(ev.get("attributes"), 0,
                                                                  budget))})
                status = sp.get("status") if isinstance(sp.get("status"), dict) else {}
                attrs = _attrs(sp.get("attributes"), 0, budget)
                kept = _keep(attrs)
                if otel_dialects.step_type(sp.get("name"), attrs) == "tool":
                    # Check the payload before removing content; even an untimed
                    # exception is evidence about its parent invocation.
                    from .tool_evidence import export_evidence
                    export_evidence(attrs, kept)
                    _otel_outcome(kept, status, span_events, False)
                out.append({
                    "trace_id": _hex_id(sp.get("traceId")),
                    "span_id": _hex_id(sp.get("spanId")),
                    "parent_span_id": _hex_id(sp.get("parentSpanId")),
                    "name": _clean(sp.get("name") or "span")[:200],
                    "start_ns": start,
                    "end_ns": end if end is not None and end >= start else None,
                    "attributes": kept,
                    "events": events,
                    "status": _status_code(status.get("code")),
                    "scope": scope_name[:200],
                    "resource": resource,
                })
    return out


def _items(v: Any) -> List[dict]:
    return [x for x in v if isinstance(x, dict)] if isinstance(v, list) else []


def _otel_outcome(target, status, events, include_text):
    """Preserve the invocation outcome before separating events from their parent."""
    status = status if isinstance(status, dict) else {}
    code = _status_code(status.get("code"))
    if code == "ok":
        # A handled exception need not fail the span. Never clear other errors.
        target.setdefault("ok", True)
    elif code == "error" or any(ev.get("name") == "exception" for ev in events):
        target["failed"] = True
        if isinstance(status.get("message"), str):
            key = "status.message" if "error_message" in target else "error_message"
            if include_text and key not in target:
                target[key] = status["message"]
            else:
                target["hotato.error.redacted"] = True


def _bridge_outcome(span, include_text=False):
    """Accept embedded OTLP status/events on either a bridge or native tool call."""
    if span.get("type") != "tool_call":
        return span
    out = dict(span)
    attrs = out.get("attributes")
    if isinstance(attrs, dict):
        out["attributes"] = attrs = dict(attrs)
    else:
        attrs = {}
    events = _items(out.get("events"))
    for source in (out, attrs):
        otel_dialects._tool_error_text(source, source, include_text)
        if not include_text:
            source.pop("error_message", None)
            source.pop("status.message", None)
        if _status_code(source.get("otel.status_code")) == "error":
            source["failed"] = True
        status = source.get("status")
        if _status_code(status) != "unset":
            status = {"code": status}
        if isinstance(status, dict):
            source.pop("status")
            _otel_outcome(source, status, [], include_text)
            if _status_code(status.get("code")) == "ok":
                source["status"] = "ok"
    if events and not any(_status_code(obj.get("status")) == "ok" for obj in (out, attrs)):
        _otel_outcome(out, {}, events, include_text)
    if events and not include_text:
        out["events"] = [{"name": "exception"} if ev.get("name") == "exception" else ev
                         for ev in events]
    return out


def _status_code(v: Any) -> str:
    if isinstance(v, bool):
        return "unset"
    if v in (2, "2", "STATUS_CODE_ERROR", "error", "ERROR"):
        return "error"
    if v in (1, "1", "STATUS_CODE_OK", "ok", "OK"):
        return "ok"
    return "unset"


# --- grouping into calls ----------------------------------------------------------

def _candidates(records: List[dict]) -> List[str]:
    out: List[str] = []
    ordered = sorted(records, key=lambda r: (r["start_ns"], r["span_id"]))
    for source in ("attributes", "resource"):
        for key in CALL_ID_KEYS:
            for r in ordered:
                v = r[source].get(key)
                if isinstance(v, (str, int)) and not isinstance(v, bool):
                    v = str(v).strip()[:200]
                    if v and v not in out:
                        out.append(v)
    return out


def detect_stack(records: List[dict]) -> str:
    """``livekit``, ``pipecat`` or ``otel``, from scope names and attribute keys."""
    for r in records:
        scope = r.get("scope", "").lower()
        if "livekit" in scope or any(k.startswith("lk.") for k in r["attributes"]):
            return "livekit"
    for r in records:
        scope = r.get("scope", "").lower()
        svc = str(r["resource"].get("service.name") or "").lower()
        if "pipecat" in scope or "pipecat" in svc:
            return "pipecat"
    return "otel"


_AGENT_KEYS = ("gen_ai.agent.name", "gen_ai.agent.id", "lk.agent_name", "lk.agent_label")


def _agent(records: List[dict]) -> Optional[str]:
    for key in _AGENT_KEYS:
        for r in records:
            v = r["attributes"].get(key)
            if isinstance(v, str) and v.strip():
                return v.strip()[:200]
    for r in records:
        v = r["resource"].get("service.name")
        if isinstance(v, str) and v.strip() and not v.startswith("unknown_service"):
            return v.strip()[:200]
    return None


def group_calls(records: List[dict]) -> List[dict]:
    """Records grouped into calls: ``{"call_ids": [...], "trace_ids": [...],
    "stack", "agent_id", "records"}``. A trace is never split; traces sharing a
    call id candidate are one call. ``call_ids`` is empty when no span names a
    call (the receiver then keys it by trace id)."""
    by_trace: Dict[str, List[dict]] = {}
    for r in records:
        by_trace.setdefault(r["trace_id"], []).append(r)
    tids = sorted(by_trace)
    ids_of = {tid: _candidates(by_trace[tid]) for tid in tids}
    parent = {tid: tid for tid in tids}

    def root(t: str) -> str:
        while parent[t] != t:
            parent[t] = parent[parent[t]]
            t = parent[t]
        return t

    owner: Dict[str, str] = {}  # call id -> the first trace that named it
    for tid in tids:
        for cid in ids_of[tid]:
            if cid in owner:
                a, b = root(owner[cid]), root(tid)
                if a != b:
                    parent[max(a, b)] = min(a, b)
            else:
                owner[cid] = tid
    merged: Dict[str, dict] = {}
    for tid in tids:  # sorted, so a group's key is its smallest trace id
        g = merged.setdefault(root(tid), {"call_ids": [], "trace_ids": [], "records": []})
        g["trace_ids"].append(tid)
        g["records"].extend(by_trace[tid])
        known = set(g["call_ids"])
        g["call_ids"].extend(i for i in ids_of[tid] if i not in known)
    groups = [merged[k] for k in sorted(merged)]
    for g in groups:
        g["stack"] = detect_stack(g["records"])
        g["agent_id"] = _agent(g["records"])
    return groups


# --- spans for the latency breakdown ------------------------------------------------

def call_bounds(records: List[dict]) -> Tuple[int, int]:
    """(first start, last end) in unix nanoseconds over a call's records."""
    starts = [r["start_ns"] for r in records]
    ends = [r["end_ns"] or r["start_ns"] for r in records]
    ends += [e["time_ns"] for r in records for e in r.get("events") or []]
    return min(starts), max(ends + starts)


def voice_spans(records: List[dict]) -> List[dict]:
    """A call's records as ``hotato.voice_trace.v1``-shaped spans in seconds
    from the call's first span (span events become point spans), sorted."""
    if not records:
        return []
    t0, _ = call_bounds(records)
    out = []
    for r in records:
        span: Dict[str, Any] = {"type": r["name"], "start_sec": (r["start_ns"] - t0) / 1e9}
        if r["end_ns"] is not None:
            span["end_sec"] = (r["end_ns"] - t0) / 1e9
        if r["attributes"]:
            span["attributes"] = dict(r["attributes"])
        if otel_dialects.step_type(r["name"], r["attributes"]) == "tool" and span["type"] not in (
                "tool_retry", "tool_timeout"):
            attrs = span.setdefault("attributes", {})
            fields, _ = otel_dialects.map_fields(attrs, step="tool")
            name = fields.get("tool_name")
            if r["name"].startswith("execute_tool "):
                name = r["name"][len("execute_tool "):].strip() or name
            if name:
                span.update(type="tool_call", name=name)
            _otel_outcome(attrs, {"code": r.get("status")}, r.get("events") or [], False)
        out.append(span)
        for ev in r.get("events") or []:
            pt: Dict[str, Any] = {"type": ev["name"], "time_sec": (ev["time_ns"] - t0) / 1e9}
            if ev.get("attributes"):
                pt["attributes"] = dict(ev["attributes"])
            out.append(pt)
    out.sort(key=lambda s: (s.get("start_sec", s.get("time_sec", 0.0)), s["type"]))
    return out


def latency(records: List[dict]) -> dict:
    """``latency_stages.compute`` over a call's records."""
    return latency_stages.compute(voice_spans(records))
