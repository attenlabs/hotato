"""Test-side OTLP protobuf encoder: an OTLP/JSON trace export -> the binary
``ExportTraceServiceRequest`` an OTLP/HTTP protobuf exporter sends. Written
from the opentelemetry-proto field numbers (trace/v1, common/v1,
resource/v1), independently of hotato.otel_voice's decoder."""

from __future__ import annotations

import struct


def _varint(n: int) -> bytes:
    n &= (1 << 64) - 1
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _key(field: int, wt: int) -> bytes:
    return _varint((field << 3) | wt)


def _ld(field: int, payload: bytes) -> bytes:
    return _key(field, 2) + _varint(len(payload)) + payload


def _str(field: int, s: str) -> bytes:
    return _ld(field, s.encode("utf-8"))


def _fixed64(field: int, n: int) -> bytes:
    return _key(field, 1) + struct.pack("<Q", int(n))


def any_value(v: dict) -> bytes:
    if "stringValue" in v:
        return _str(1, v["stringValue"])
    if "boolValue" in v:
        return _key(2, 0) + _varint(1 if v["boolValue"] else 0)
    if "intValue" in v:
        return _key(3, 0) + _varint(int(v["intValue"]))
    if "doubleValue" in v:
        return _key(4, 1) + struct.pack("<d", float(v["doubleValue"]))
    if "arrayValue" in v:
        return _ld(5, b"".join(_ld(1, any_value(x)) for x in v["arrayValue"]["values"]))
    if "kvlistValue" in v:
        return _ld(6, b"".join(_ld(1, key_value(x)) for x in v["kvlistValue"]["values"]))
    raise ValueError(f"unsupported value {v!r}")


def key_value(kv: dict) -> bytes:
    return _str(1, kv["key"]) + _ld(2, any_value(kv["value"]))


def span(s: dict) -> bytes:
    out = _ld(1, bytes.fromhex(s["traceId"])) + _ld(2, bytes.fromhex(s["spanId"]))
    if s.get("parentSpanId"):
        out += _ld(4, bytes.fromhex(s["parentSpanId"]))
    out += _str(5, s["name"])
    if s.get("kind"):
        out += _key(6, 0) + _varint(int(s["kind"]))
    out += _fixed64(7, int(s["startTimeUnixNano"]))
    if s.get("endTimeUnixNano"):
        out += _fixed64(8, int(s["endTimeUnixNano"]))
    for kv in s.get("attributes") or []:
        out += _ld(9, key_value(kv))
    for ev in s.get("events") or []:
        e = _fixed64(1, int(ev["timeUnixNano"])) + _str(2, ev["name"])
        for kv in ev.get("attributes") or []:
            e += _ld(3, key_value(kv))
        out += _ld(11, e)
    out += _key(16, 5) + struct.pack("<I", 1)  # flags: a field the decoder skips
    return out


def export_request(doc: dict) -> bytes:
    out = b""
    for rs in doc["resourceSpans"]:
        attrs = rs.get("resource", {}).get("attributes", [])
        res = b"".join(_ld(1, key_value(kv)) for kv in attrs)
        body = _ld(1, res)
        for ss in rs["scopeSpans"]:
            scope = _str(1, ss.get("scope", {}).get("name", ""))
            body += _ld(2, _ld(1, scope) + b"".join(_ld(2, span(s)) for s in ss["spans"]))
        body += _str(3, "https://opentelemetry.io/schemas/1.37.0")
        out += _ld(1, body)
    return out
