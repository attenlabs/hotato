"""hotato voice semantic conventions for OpenTelemetry, and their emitter.

The attribute set is the data in :data:`ATTRIBUTES` (name, type, unit,
example, where it is set, meaning); ``docs/OTEL-VOICE-CONVENTIONS.md`` is the
written spec and a test keeps the two in step. Two span names carry the
per-call and per-turn values (:data:`SPAN_NAMES`): ``voice.conversation`` and
``voice.turn``.

:func:`to_otlp_json` turns a ``hotato.voice_trace.v1`` object into an
OpenTelemetry ``ExportTraceServiceRequest`` in the OTLP/JSON encoding (the body
an OTLP/HTTP exporter posts to ``/v1/traces``, and the shape
``hotato trace ingest`` reads back):

* one ``voice.conversation`` root span over the whole call, with the turn
  count, barge-in count and talk-over total; the call's point events
  (``time_sec`` spans) become span events on it;
* one ``voice.turn`` span per turn that ``hotato.latency_stages`` finds, with
  the turn's stage latencies, barge-ins, talk-over, TTS cancel latency and the
  longest gap in agent audio;
* every interval span of the trace, parented to the turn it starts in, with
  its attributes (already normalized on ingest by ``hotato.otel_dialects``).

A value the trace does not carry is left out, never written as 0.
Deterministic (ids are hashes of the trace), stdlib-only, no network.
"""

from __future__ import annotations

import hashlib
import json
import math
from typing import Any, Dict, List, Optional, Tuple

from . import latency_stages as _latency

__all__ = [
    "ATTRIBUTES",
    "CONVENTION_VERSION",
    "SCOPE_NAME",
    "SPAN_NAMES",
    "conversation_attributes",
    "to_otlp_json",
    "turn_windows",
]

CONVENTION_VERSION = "0.1.0"
SCOPE_NAME = "hotato.voice"

# Times are relative seconds in a voice trace. When the source wall clock was
# not kept on ingest, export places the call start at 1970-01-01T00:00:01Z.
_RELATIVE_BASE_NS = 1_000_000_000

SPAN_NAMES: Tuple[Tuple[str, str], ...] = (
    ("voice.conversation",
     "One call, from its first span to its last. Parent of every voice.turn span. "
     "Point events of the call (TTS cancel, ASR partial, first token) are its span events."),
    ("voice.turn",
     "One agent response: from the start of the agent's turn (the source's turn span, "
     "else its LLM call, else its TTS call) to the start of the next turn or the end "
     "of the call."),
)

# (name, type, unit, example, set on, meaning). Units follow the OpenTelemetry
# convention: durations in seconds as doubles.
ATTRIBUTES: Tuple[Tuple[str, str, str, str, str, str], ...] = (
    ("hotato.voice.turn.index", "int", "", "3", "voice.turn",
     "1-based position of the turn in the call."),
    ("hotato.voice.turn.count", "int", "", "12", "voice.conversation",
     "Number of voice.turn spans in the call."),
    ("hotato.voice.turn.end_reason", "string", "", "interrupted", "voice.turn",
     "How the agent's response ended: `completed` or `interrupted`. Absent when the "
     "trace does not say."),
    ("hotato.voice.speaker", "string", "", "caller", "speech spans",
     "Whose audio the span covers: `caller` or `agent`."),
    ("hotato.voice.interrupted", "boolean", "", "true", "voice.turn; turn and TTS spans",
     "The caller cut the agent's response off before it finished (a source flag such as "
     "`lk.interrupted` or `turn.was_interrupted`, or a TTS cancel in the turn)."),
    ("hotato.voice.barge_in.count", "int", "", "1", "voice.turn; voice.conversation",
     "Caller speech onsets that began while agent audio was playing."),
    ("hotato.voice.barge_in.stop_latency", "double", "s", "0.84", "voice.turn",
     "From the first barge-in's caller onset to the end of the agent audio it overlapped: "
     "how long the agent kept talking after the caller started."),
    ("hotato.voice.interruption.cancel_latency", "double", "s", "1.2", "voice.turn",
     "From the TTS cancel request to the moment agent audio stopped."),
    ("hotato.voice.talk_over.duration", "double", "s", "0.6",
     "voice.turn; voice.conversation",
     "Total time caller audio and agent audio were both active."),
    ("hotato.voice.agent_audio.max_gap", "double", "s", "0.35", "voice.turn",
     "Longest silence between two consecutive agent audio segments in one turn: a stall "
     "in the middle of a response. Needs at least two segments."),
    ("hotato.voice.latency.stt", "double", "s", "0.18", "voice.turn; STT spans",
     "Speech to text: the STT service's own latency (time to the final transcript), else "
     "the STT span's duration."),
    ("hotato.voice.latency.end_of_turn", "double", "s", "0.42", "voice.turn; turn-detection spans",
     "End-of-turn decision delay: from the end of the caller's speech to the decision that "
     "the caller finished."),
    ("hotato.voice.latency.llm_ttft", "double", "s", "0.31", "voice.turn; LLM spans",
     "LLM time to first token: from the LLM request to the first streamed token."),
    ("hotato.voice.latency.llm", "double", "s", "0.95", "voice.turn; LLM spans",
     "LLM total: the LLM call's duration."),
    ("hotato.voice.latency.tts_ttfb", "double", "s", "0.12", "voice.turn; TTS spans",
     "TTS time to first byte: from the TTS request to its first audio byte."),
    ("hotato.voice.latency.time_to_first_audio", "double", "s", "0.88", "voice.turn",
     "Voice to voice: from the end of the caller's speech to the agent's first audio. The "
     "latency the caller hears."),
    ("hotato.step.type", "string", "", "llm", "any span",
     "The kind of step: `session`, `turn`, `speech`, `stt`, `end_of_turn`, `llm`, `tts`, "
     "`tool`, `agent`, `chain`, `embedding`, `retriever`, `reranker`, `guardrail` or "
     "`evaluator`."),
    ("hotato.source.dialect", "string", "", "livekit", "any span",
     "The tracing convention the source span followed: `livekit`, `pipecat`, "
     "`pydantic_ai`, `vercel_ai`, `openinference`, `traceloop`, `otel_genai_legacy`, "
     "`otel_genai` or `hotato`. Absent when none matched."),
    ("hotato.content.redacted", "boolean", "", "true", "any span",
     "Conversation content (prompts, completions, transcripts, tool arguments) was removed "
     "from the span on ingest."),
    ("hotato.usage.reasoning_tokens", "int", "{token}", "512", "LLM spans",
     "Reasoning tokens the model used, where the source reports them (OpenInference, "
     "Vercel AI SDK). Input, output and cache-read tokens use the OpenTelemetry GenAI "
     "`gen_ai.usage.*` names."),
)

# Latency stage (hotato.latency_stages) -> convention attribute.
_STAGE_ATTR = (
    ("stt", "hotato.voice.latency.stt"),
    ("turn_detection", "hotato.voice.latency.end_of_turn"),
    ("llm_ttft", "hotato.voice.latency.llm_ttft"),
    ("llm_total", "hotato.voice.latency.llm"),
    ("tts_ttfb", "hotato.voice.latency.tts_ttfb"),
    ("e2e", "hotato.voice.latency.time_to_first_audio"),
)

_SYNTHETIC = ("voice.conversation", "voice.turn")
_TURN_SPAN_NAMES = ("turn", "agent_turn")
_CALLER_NAMES = ("caller_audio_active", "user_speaking", "user_speech")
_AGENT_NAMES = ("agent_audio_active", "agent_speaking")
_TOP_LEVEL_SKIP = ("type", "start_sec", "end_sec", "time_sec", "attributes",
                   "text_redacted", "name")


# --- small helpers ---------------------------------------------------------------

def _num(v: Any) -> Optional[float]:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    f = float(v)
    return f if math.isfinite(f) else None


def _attrs(s: dict) -> dict:
    a = s.get("attributes")
    return a if isinstance(a, dict) else {}


def _start(s: dict) -> Optional[float]:
    v = _num(s.get("start_sec"))
    return v if v is not None else _num(s.get("time_sec"))


def _interval(s: dict) -> Optional[Tuple[float, float]]:
    st, en = _num(s.get("start_sec")), _num(s.get("end_sec"))
    if st is None or en is None or en < st:
        return None
    return st, en


def _speaker(s: dict) -> Optional[str]:
    t = str(s.get("type") or "").strip().lower()
    a = _attrs(s)
    if t in _CALLER_NAMES or a.get("gen_ai.operation.name") == "user_speech":
        return "caller"
    if t in _AGENT_NAMES:
        return "agent"
    sp = a.get("hotato.voice.speaker")
    return sp if sp in ("caller", "agent") else None


def _merge(iv: List[Tuple[float, float]]) -> List[Tuple[float, float]]:
    out: List[Tuple[float, float]] = []
    for st, en in sorted(iv):
        if out and st <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], en))
        else:
            out.append((st, en))
    return out


def _clip(iv: List[Tuple[float, float]], lo: float, hi: float) -> List[Tuple[float, float]]:
    return [(max(st, lo), min(en, hi)) for st, en in iv if en > lo and st < hi]


def _r(sec: float) -> float:
    return round(sec, 6)


# --- per-turn and per-call values -------------------------------------------------

def _audio(spans: List[dict]) -> Tuple[List[Tuple[float, float]], List[Tuple[float, float]]]:
    caller, agent = [], []
    for s in spans:
        who, iv = _speaker(s), _interval(s)
        if iv is None:
            continue
        if who == "caller":
            caller.append(iv)
        elif who == "agent":
            agent.append(iv)
    return caller, agent


def _overlap_values(caller, agent, lo: float, hi: float) -> Dict[str, Any]:
    """Barge-ins, talk-over and agent-audio gaps inside [lo, hi)."""
    out: Dict[str, Any] = {}
    agent_m = _merge(agent)
    caller_c = _merge(_clip(caller, lo, hi))
    agent_c = _clip(agent_m, lo, hi)
    if caller_c and agent_c:
        talk = sum(max(0.0, min(ce, ae) - max(cs, as_))
                   for cs, ce in caller_c for as_, ae in agent_c)
        out["hotato.voice.talk_over.duration"] = _r(talk)
    onsets = sorted(st for st, _en in _merge(caller) if lo <= st < hi)
    barge = []
    for c in onsets:
        hit = next(((as_, ae) for as_, ae in agent_m if as_ < c < ae), None)
        if hit is not None:
            barge.append((c, hit[1]))
    if agent_m and caller:
        out["hotato.voice.barge_in.count"] = len(barge)
    if barge:
        out["hotato.voice.barge_in.stop_latency"] = _r(barge[0][1] - barge[0][0])
    if len(agent_c) >= 2:
        gaps = [agent_c[i + 1][0] - agent_c[i][1] for i in range(len(agent_c) - 1)]
        out["hotato.voice.agent_audio.max_gap"] = _r(max(gaps))
    return out


def _first_time(spans: List[dict], name: str, lo: float, hi: float) -> Optional[float]:
    ts = sorted(t for s in spans if str(s.get("type")) == name
                for t in [_start(s)] if t is not None and lo <= t < hi)
    return ts[0] if ts else None


def turn_windows(vt: Any) -> List[dict]:
    """The call's turns as ``{"index", "start", "end", "attributes"}``, in
    order, with the ``hotato.voice.*`` values each turn measured. Empty when
    ``hotato.latency_stages`` finds no turns."""
    spans = _spans(vt)
    result = _latency.compute(spans)
    turns = result.get("turns") or []
    if not turns:
        return []
    ends = [e for s in spans for e in (_num(s.get("end_sec")), _start(s)) if e is not None]
    call_end = max(ends) if ends else 0.0
    turn_span_end: Dict[float, float] = {}
    if (result.get("turn_basis") or "").startswith("one turn per turn span"):
        for s in spans:
            iv = _interval(s)
            if iv and str(s.get("type")).strip().lower() in _TURN_SPAN_NAMES:
                turn_span_end.setdefault(_r(iv[0]), iv[1])
    caller, agent = _audio(spans)
    out = []
    for i, t in enumerate(turns):
        last = i + 1 == len(turns)
        lo = float(t["start_sec"])
        hi = turn_span_end.get(_r(lo))
        if hi is None:
            hi = call_end if last else float(turns[i + 1]["start_sec"])
        hi = max(hi, lo)
        # half-open [lo, hi), except the last turn, which keeps its final instant
        hi_in = hi + 1e-9 if last else hi
        attrs: Dict[str, Any] = {"hotato.step.type": "turn", "hotato.voice.turn.index": i + 1}
        for stage, key in _STAGE_ATTR:
            ms = t["stages"][stage]["ms"]
            if ms is not None:
                attrs[key] = _r(ms / 1000.0)
        attrs.update(_overlap_values(caller, agent, lo, hi_in))
        cancel = _first_time(spans, "tts_cancel_requested", lo, hi_in)
        if cancel is not None:
            stopped = _first_time(spans, "tts_audio_stopped", cancel, float("inf"))
            if stopped is not None:
                attrs["hotato.voice.interruption.cancel_latency"] = _r(stopped - cancel)
        flags = [_attrs(s).get("hotato.voice.interrupted") for s in spans
                 if _start(s) is not None and lo <= _start(s) < hi_in]
        flags = [f for f in flags if isinstance(f, bool)]
        interrupted: Optional[bool] = None
        if flags:
            interrupted = any(flags)
        elif cancel is not None:
            interrupted = True
        if interrupted is not None:
            attrs["hotato.voice.interrupted"] = interrupted
            attrs["hotato.voice.turn.end_reason"] = "interrupted" if interrupted else "completed"
        out.append({"index": i + 1, "start": lo, "end": hi, "attributes": attrs})
    return out


def conversation_attributes(vt: Any, turns: Optional[List[dict]] = None) -> Dict[str, Any]:
    """The ``voice.conversation`` values for the whole call."""
    spans = _spans(vt)
    if turns is None:
        turns = turn_windows(spans)
    caller, agent = _audio(spans)
    attrs: Dict[str, Any] = {"hotato.step.type": "session",
                             "hotato.voice.turn.count": len(turns)}
    v = _overlap_values(caller, agent, float("-inf"), float("inf"))
    for k in ("hotato.voice.barge_in.count", "hotato.voice.talk_over.duration"):
        if k in v:
            attrs[k] = v[k]
    return attrs


def _spans(vt: Any) -> List[dict]:
    spans = vt.get("spans") if isinstance(vt, dict) else vt
    return [s for s in (spans or []) if isinstance(s, dict)
            and str(s.get("type")) not in _SYNTHETIC]


# --- OTLP/JSON --------------------------------------------------------------------

def _value(v: Any) -> Optional[dict]:
    if isinstance(v, bool):
        return {"boolValue": v}
    if isinstance(v, int):
        return {"intValue": str(v)}
    if isinstance(v, float):
        return {"doubleValue": v} if math.isfinite(v) else None
    if isinstance(v, str):
        return {"stringValue": v}
    if isinstance(v, (list, tuple)):
        vals = [x for x in (_value(i) for i in v) if x is not None]
        return {"arrayValue": {"values": vals}}
    if isinstance(v, dict):
        return {"kvlistValue": {"values": _kv(v)}}
    return None


def _kv(attrs: dict) -> List[dict]:
    out = []
    for k in sorted(attrs):
        enc = _value(attrs[k])
        if enc is not None:
            out.append({"key": str(k), "value": enc})
    return out


def _span_attrs(s: dict) -> dict:
    """A voice-trace span's attributes plus its top-level fields (tool name,
    latency_ms, attempt, kept text, ...) as attributes."""
    # OTLP omits null attributes. They must not shadow a recorded top-level
    # field when the two locations are flattened.
    a = {k: v for k, v in _attrs(s).items() if v is not None or s.get("type") != "tool_call"}
    name = s.get("name")
    if isinstance(name, str) and name:
        a.setdefault("gen_ai.tool.name", name)
    for k, v in s.items():
        if k not in _TOP_LEVEL_SKIP and v is not None:
            a.setdefault(k, v)
    if s.get("type") == "tool_call":
        from .assert_ import _json_equal
        from .otel_voice import _any
        from .tool_evidence import PAYLOAD_KEYS, export_evidence
        export_evidence(s, a)
        # OTLP key-value lists and arrays can drop JSON nulls and truncate
        # nested values. Never let that make disagreeing copies look equal.
        for aliases in PAYLOAD_KEYS.values():
            for key in aliases:
                value = a.get(key)
                if isinstance(value, dict) and not _json_equal(_any(_value(value)), value):
                    a[key] = json.dumps(value, sort_keys=True, separators=(",", ":"))
    return a


def _hex(seed: str, n: int) -> str:
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:n]


def _ns(base: int, sec: float) -> str:
    return str(base + int(round(sec * 1e9)))


def to_otlp_json(vt: dict) -> Tuple[dict, dict]:
    """``(document, summary)``: the voice trace as an OTLP/JSON
    ``ExportTraceServiceRequest`` with the hotato voice conventions, and
    counts of what was written (``spans``, ``events``, ``turns``,
    ``skipped_untimed``)."""
    spans = _spans(vt)
    turns = turn_windows(spans)
    conv = conversation_attributes(spans, turns)
    call_id = vt.get("call_id") if isinstance(vt, dict) else None
    deployment = (vt.get("deployment") if isinstance(vt, dict) else None) or {}
    source = (vt.get("source") if isinstance(vt, dict) else None) or {}
    t0 = source.get("t0_unix_nano")
    base = t0 if isinstance(t0, int) and not isinstance(t0, bool) and t0 > 0 \
        else _RELATIVE_BASE_NS

    trace_id = _hex("hotato.voice_trace|" + json.dumps(
        {"call_id": call_id, "spans": spans}, sort_keys=True, default=str), 32)
    root_id = _hex(trace_id + "/conversation", 16)
    times = [t for s in spans for t in (_start(s), _num(s.get("end_sec"))) if t is not None]
    t_lo, t_hi = (min(times + [0.0]), max(times + [0.0])) if times else (0.0, 0.0)

    if call_id:
        conv["gen_ai.conversation.id"] = call_id
    if deployment.get("agent_id"):
        conv["gen_ai.agent.id"] = deployment["agent_id"]
    events, out_spans, skipped = [], [], 0
    turn_ids = [_hex(f"{trace_id}/turn/{t['index']}", 16) for t in turns]
    for i, t in enumerate(turns):
        out_spans.append({
            "traceId": trace_id, "spanId": turn_ids[i], "parentSpanId": root_id,
            "name": "voice.turn", "kind": 1,
            "startTimeUnixNano": _ns(base, t["start"]), "endTimeUnixNano": _ns(base, t["end"]),
            "attributes": _kv(t["attributes"]), "status": {},
        })
    for i, s in enumerate(spans):
        name = str(s.get("type") or "span")
        iv = _interval(s)
        st = _start(s)
        if st is None:
            skipped += 1
            continue
        if iv is None:
            events.append((st, i, {"name": name, "timeUnixNano": _ns(base, st),
                                   "attributes": _kv(_span_attrs(s))}))
            continue
        parent = root_id
        for j, t in enumerate(turns):
            last = j + 1 == len(turns)
            if t["start"] <= iv[0] and (iv[0] < t["end"] or (last and iv[0] <= t["end"])):
                parent = turn_ids[j]
                break
        out_spans.append({
            "traceId": trace_id, "spanId": _hex(f"{trace_id}/span/{i}", 16),
            "parentSpanId": parent, "name": name, "kind": 1,
            "startTimeUnixNano": _ns(base, iv[0]), "endTimeUnixNano": _ns(base, iv[1]),
            "attributes": _kv(_span_attrs(s)), "status": {},
        })
    events.sort(key=lambda e: (e[0], e[1]))
    root = {
        "traceId": trace_id, "spanId": root_id, "name": "voice.conversation", "kind": 1,
        "startTimeUnixNano": _ns(base, t_lo), "endTimeUnixNano": _ns(base, t_hi),
        "attributes": _kv(conv), "events": [e[2] for e in events], "status": {},
    }
    resource = {"service.name": deployment.get("stack") or "hotato"}
    for k in ("git_sha", "config_hash"):
        if deployment.get(k):
            resource[k] = deployment[k]
    doc = {"resourceSpans": [{
        "resource": {"attributes": _kv(resource)},
        "scopeSpans": [{
            "scope": {"name": SCOPE_NAME, "version": CONVENTION_VERSION},
            "spans": [root] + out_spans,
        }],
    }]}
    summary = {"spans": 1 + len(out_spans), "events": len(events), "turns": len(turns),
               "skipped_untimed": skipped}
    return doc, summary
