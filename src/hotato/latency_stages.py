"""Per-stage latency of a voice agent, per turn and per call, from OTel spans.

Reads the spans of one call (a ``hotato.voice_trace.v1`` span list, as
``hotato trace ingest`` writes it or ``hotato.trace.load_otel_trace`` returns
it) and computes, for every turn:

* **STT** -- speech to text: the STT service's own latency attribute
  (``metrics.ttfb`` on a Pipecat ``stt`` span, ``lk.transcription_delay`` on
  any span, e.g. a LiveKit ``user_turn``), else the duration of an ``stt``
  span;
* **turn detection** -- the end-of-turn decision delay: ``lk.end_of_turn_delay``
  on any span before the turn's LLM call (LiveKit ``user_turn`` /
  ``eou_detection``), else the duration of an ``eou_detection`` /
  ``turn_detection`` span;
* **LLM time to first token** -- ``metrics.ttfb`` (Pipecat), ``lk.response.ttft``
  or ``lk.llm_metrics.ttft`` (LiveKit), ``gen_ai.response.time_to_first_chunk``,
  else an ``llm_first_token`` marker minus the LLM span start;
* **LLM total** -- the LLM span's own duration (else ``lk.llm_metrics.duration``);
  an OpenTelemetry GenAI ``realtime_inference`` span (one speech-to-speech
  generation) counts as the turn's LLM call;
* **TTS time to first byte** -- ``metrics.ttfb`` (Pipecat), ``lk.response.ttfb``
  or ``lk.tts_metrics.ttfb`` (LiveKit), else the first agent audio onset minus
  the TTS span start;
* **end-to-end response** -- ``lk.e2e_latency`` when the trace carries it, else
  first agent audio minus the end of the caller's speech, both read from span
  timestamps (see ``_e2e``). A GenAI ``user_speech`` span is caller speech;
  with no agent audio or TTS span, a ``realtime_inference`` start stands in
  for the agent's response start and the basis says so.

Then, per stage, the call's P50 and P95 over the turns that measured it, by the
nearest-rank method (``hotato._stats.nearest_rank``), with n shown. A stage
measured on fewer than ``MIN_TURNS`` turns reports INCONCLUSIVE instead of
percentiles. A stage a turn did not capture is excluded (never counted as 0).

Turns: one per turn span (Pipecat ``turn``, LiveKit ``agent_turn``) when the
trace has them; otherwise one per LLM call (nested LLM spans, such as a LiveKit
``llm_node`` around its ``llm_request``, count once); otherwise one per TTS
call. A trace with none of the recognized span names yields a result with
``recognized: false`` and a message naming the span types it did contain.

Deterministic and stdlib-only: the same spans give the same numbers. This
module imports neither ``hotato.report`` nor ``hotato.trace`` (both import
paths stay acyclic); it reads spans as plain dicts.
"""

from __future__ import annotations

import json
import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import _stats

__all__ = [
    "MIN_TURNS",
    "STAGES",
    "compute",
    "render_text",
    "result_json",
]

# Fewer measured turns than this and a stage's percentiles are not reported.
MIN_TURNS = 5

# (key, label) in display order.
STAGES: Tuple[Tuple[str, str], ...] = (
    ("stt", "STT (speech to text)"),
    ("turn_detection", "Turn detection"),
    ("llm_ttft", "LLM time to first token"),
    ("llm_total", "LLM total"),
    ("tts_ttfb", "TTS time to first byte"),
    ("e2e", "End-to-end response"),
)

# --- recognized span names (lower-cased span type / OTel span name) --------

_TURN_NAMES = ("turn", "agent_turn")
_STT_NAMES = ("stt", "stt_request", "stt_node")
_LLM_NAMES = ("llm", "llm_request", "llm_node", "llm_response")
_TTS_NAMES = ("tts", "tts_request", "tts_node")
_FIRST_TOKEN_NAMES = ("llm_first_token",)
_AGENT_AUDIO_NAMES = ("agent_audio_active", "agent_speaking")
_CALLER_AUDIO_NAMES = ("caller_audio_active", "user_speaking", "user_speech")
_TURN_DETECT_NAMES = ("eou_detection", "turn_detection")
_LLM_OPERATIONS = ("chat", "text_completion", "generate_content", "realtime_inference")
# OpenTelemetry GenAI realtime spans (semantic-conventions-genai v0.1.0, status
# Development): ``realtime_inference {model}`` and ``user_speech``.
_REALTIME_OPERATION = "realtime_inference"
_USER_SPEECH_OPERATION = "user_speech"

# Latency attributes, each in seconds. A plain key is read directly; a
# (key, field) pair reads ``field`` from a JSON object stored under ``key``
# (LiveKit's ``lk.llm_metrics`` / ``lk.tts_metrics``). First present wins.
# The hotato.voice.latency.* names (docs/OTEL-VOICE-CONVENTIONS.md; filled on
# ingest from every dialect hotato.otel_dialects maps) are read last.
_STT_ATTRS = ("metrics.ttfb", "lk.transcription_delay", "hotato.voice.latency.stt")
_LLM_TTFT_ATTRS = ("metrics.ttfb", "lk.response.ttft",
                   "gen_ai.response.time_to_first_chunk",
                   ("lk.llm_metrics", "ttft"), "hotato.voice.latency.llm_ttft")
_LLM_TOTAL_ATTRS = (("lk.llm_metrics", "duration"), "hotato.voice.latency.llm")
_TTS_TTFB_ATTRS = ("metrics.ttfb", "lk.response.ttfb", ("lk.tts_metrics", "ttfb"),
                   "hotato.voice.latency.tts_ttfb")
_E2E_ATTRS = ("lk.e2e_latency", "hotato.voice.latency.time_to_first_audio")
_TURN_DETECT_ATTRS = ("lk.end_of_turn_delay", "hotato.voice.latency.end_of_turn")

_RECOGNIZED_TEXT = (
    "turn spans (turn, agent_turn); STT (stt, stt_request, or any span with "
    "lk.transcription_delay); turn detection (eou_detection, turn_detection, "
    "or any span with lk.end_of_turn_delay); LLM (llm, llm_request, llm_node, "
    "llm_response, or a gen_ai chat or realtime_inference span); TTS (tts, "
    "tts_request, tts_node)"
)


# --- small span helpers -------------------------------------------------------

def _num(v: Any) -> Optional[float]:
    """A finite number, or None. OTel JSON carries some numbers as strings;
    a bool is never a number."""
    if isinstance(v, bool):
        return None
    if isinstance(v, str):
        try:
            v = float(v.strip())
        except ValueError:
            return None
    if isinstance(v, (int, float)):
        try:
            f = float(v)
        except OverflowError:  # an int literal too large for a float
            return None
        if math.isfinite(f):
            return f
    return None


def _attrs(span: dict) -> dict:
    """The span's ``attributes`` bag layered over its own top-level keys, so
    the OTel export shape (attributes nested) and a flat bridge span both
    read."""
    merged = {k: v for k, v in span.items() if k != "attributes"}
    a = span.get("attributes")
    if isinstance(a, dict):
        merged.update(a)
    return merged


def _attr_sec(span: dict, keys: Sequence[Any]) -> Tuple[Optional[float], Optional[str]]:
    """The first latency attribute present on ``span`` (seconds) and its name."""
    a = _attrs(span)
    for key in keys:
        if isinstance(key, tuple):
            outer, field = key
            blob = a.get(outer)
            if isinstance(blob, str):
                try:
                    blob = json.loads(blob)
                except (ValueError, RecursionError):
                    blob = None
            if isinstance(blob, dict):
                v = _num(blob.get(field))
                if v is not None and v >= 0:
                    return v, f"{outer}.{field}"
        else:
            v = _num(a.get(key))
            if v is not None and v >= 0:
                return v, key
    return None, None


def _type(span: dict) -> str:
    t = span.get("type")
    return t.strip().lower() if isinstance(t, str) else ""


def _start(span: dict) -> Optional[float]:
    for k in ("start_sec", "time_sec"):
        v = _num(span.get(k))
        if v is not None:
            return v
    return None


def _end(span: dict) -> Optional[float]:
    for k in ("end_sec", "time_sec", "start_sec"):
        v = _num(span.get(k))
        if v is not None:
            return v
    return None


def _has_end(span: dict) -> bool:
    return _num(span.get("start_sec")) is not None and _num(span.get("end_sec")) is not None


def _ms(sec: float) -> float:
    return round(sec * 1000.0, 3)


def _operation(span: dict) -> str:
    op = _attrs(span).get("gen_ai.operation.name")
    return op.strip().lower() if isinstance(op, str) else ""


def _is_realtime(span: dict) -> bool:
    t = _type(span)
    return (_operation(span) == _REALTIME_OPERATION or t == _REALTIME_OPERATION
            or t.startswith(_REALTIME_OPERATION + " "))


def _is_llm(span: dict) -> bool:
    t = _type(span)
    if t in _LLM_NAMES or t.startswith("chat ") or _is_realtime(span):
        return True
    return _operation(span) in _LLM_OPERATIONS and t not in _TURN_NAMES


def _is_stt(span: dict) -> bool:
    return _type(span) in _STT_NAMES or "lk.transcription_delay" in _attrs(span)


def _kind(span: dict) -> Optional[str]:
    t = _type(span)
    if t in _TURN_NAMES:
        return "turn"
    if t in _TTS_NAMES:
        return "tts"
    if t in _FIRST_TOKEN_NAMES:
        return "first_token"
    if t in _AGENT_AUDIO_NAMES:
        return "agent_audio"
    if t in _CALLER_AUDIO_NAMES or _operation(span) == _USER_SPEECH_OPERATION:
        return "caller_audio"
    if t in _TURN_DETECT_NAMES:
        return "turn_detect"
    if _is_llm(span):
        return "llm"
    if _is_stt(span):
        return "stt"
    return None


# --- turn windows ---------------------------------------------------------

def _clusters(spans: List[dict]) -> List[List[dict]]:
    """Group spans that overlap in time (a span starting inside an earlier
    one joins it), so a LiveKit ``llm_node`` and its ``llm_request`` are one
    LLM call while two sequential calls stay two."""
    out: List[List[dict]] = []
    cur_end = None
    for s in sorted(spans, key=lambda x: (_start(x), _end(x))):
        st, en = _start(s), _end(s)
        if out and cur_end is not None and st < cur_end:
            out[-1].append(s)
            cur_end = max(cur_end, en)
        else:
            out.append([s])
            cur_end = en
    return out


def _windows(by_kind: Dict[str, List[dict]]) -> Tuple[List[dict], str]:
    """Turn windows ``{"start", "end", "lookback", "span"}`` and the basis
    they were built from. ``lookback`` is where this turn's caller speech and
    STT may begin (the previous turn's boundary), so a LiveKit ``user_turn``
    that precedes its ``agent_turn`` is still found."""
    inf = float("inf")
    turns = sorted((s for s in by_kind["turn"] if _has_end(s)),
                   key=lambda x: (_start(x), _end(x)))
    if turns:
        wins = []
        prev = -inf
        for t in turns:
            wins.append({"start": _start(t), "end": _end(t), "lookback": prev,
                         "span": t})
            prev = _end(t)
        return wins, "one turn per turn span (turn, agent_turn)"
    for kind, basis in (("llm", "one turn per LLM call (the trace has no turn spans)"),
                        ("tts", "one turn per TTS call (the trace has no turn or LLM spans)")):
        groups = _clusters(by_kind[kind])
        if groups:
            starts = [min(_start(s) for s in g) for g in groups]
            wins = []
            for i, st in enumerate(starts):
                wins.append({
                    "start": st,
                    "end": starts[i + 1] if i + 1 < len(starts) else inf,
                    "lookback": starts[i - 1] if i else -inf,
                    "span": None,
                })
            return wins, basis
    return [], ""


def _in(span: dict, lo: float, hi: float, *, hi_open: bool) -> bool:
    st = _start(span)
    if st is None or st < lo:
        return False
    return st < hi if hi_open else st <= hi


# --- one turn ---------------------------------------------------------------

def _stage(ms: Optional[float], basis: str) -> dict:
    if ms is not None and not math.isfinite(ms):
        return {"ms": None, "basis": "value out of range: " + basis}
    return {"ms": ms, "basis": basis}


def _pick(cands: List[dict], keys: Sequence[Any]) -> Optional[dict]:
    """The earliest candidate carrying one of ``keys``; else the earliest."""
    if not cands:
        return None
    cands = sorted(cands, key=lambda s: (_start(s), _end(s)))
    for s in cands:
        if _attr_sec(s, keys)[0] is not None:
            return s
    return cands[0]


def _turn(win: dict, by_kind: Dict[str, List[dict]], *, hi_open: bool) -> dict:
    lo, hi, look = win["start"], win["end"], win["lookback"]

    def within(kind: str) -> List[dict]:
        return [s for s in by_kind[kind] if _in(s, lo, hi, hi_open=hi_open)]

    stages: Dict[str, dict] = {}

    # LLM
    llm = _pick(within("llm"), _LLM_TTFT_ATTRS)
    llm_start = _start(llm) if llm is not None else None
    if llm is None:
        stages["llm_ttft"] = _stage(None, "no LLM span in this turn")
        stages["llm_total"] = _stage(None, "no LLM span in this turn")
    else:
        name = _type(llm)
        v, key = _attr_sec(llm, _LLM_TTFT_ATTRS)
        if v is not None:
            stages["llm_ttft"] = _stage(_ms(v), f"{key} on {name}")
        else:
            marks = sorted(_start(s) for s in within("first_token")
                           if _start(s) >= llm_start)
            if marks:
                stages["llm_ttft"] = _stage(_ms(marks[0] - llm_start),
                                            f"llm_first_token minus {name} start")
            else:
                stages["llm_ttft"] = _stage(None, f"no time-to-first-token attribute on {name}")
        if _has_end(llm):
            stages["llm_total"] = _stage(_ms(_end(llm) - llm_start), f"{name} span duration")
        else:
            v, key = _attr_sec(llm, _LLM_TOTAL_ATTRS)
            stages["llm_total"] = (_stage(_ms(v), f"{key} on {name}") if v is not None
                                   else _stage(None, f"{name} has no duration"))

    # TTS
    floor = llm_start if llm_start is not None else lo
    tts = _pick([s for s in within("tts") if _start(s) >= floor], _TTS_TTFB_ATTRS)
    agent_onsets = sorted(_start(s) for s in within("agent_audio") if _start(s) >= floor)
    first_audio: Optional[Tuple[float, str]] = None
    if agent_onsets:
        first_audio = (agent_onsets[0], "first agent audio onset")
    elif tts is None and llm is not None and _is_realtime(llm):
        first_audio = (llm_start, f"{_type(llm)} start")
    if tts is None:
        stages["tts_ttfb"] = _stage(None, "no TTS span in this turn")
    else:
        name = _type(tts)
        v, key = _attr_sec(tts, _TTS_TTFB_ATTRS)
        if v is not None:
            stages["tts_ttfb"] = _stage(_ms(v), f"{key} on {name}")
            if first_audio is None:
                first_audio = (_start(tts) + v, f"{name} start plus its {key}")
        else:
            later = [t for t in agent_onsets if t >= _start(tts)]
            stages["tts_ttfb"] = (
                _stage(_ms(later[0] - _start(tts)), f"first agent audio onset minus {name} start")
                if later else _stage(None, f"no time-to-first-byte attribute on {name}"))

    # STT: the latest STT span from the previous turn boundary up to the LLM
    # start (or the end of this turn when there is no LLM span).
    cutoff = llm_start if llm_start is not None else hi
    stt_cands = [s for s in by_kind["stt"]
                 if _start(s) > look and _start(s) <= cutoff
                 and (llm_start is None or _end(s) <= llm_start)]
    speech_end: Optional[Tuple[float, str]] = None
    if not stt_cands:
        stages["stt"] = _stage(None, "no STT span before this turn's LLM call")
    else:
        stt = max(stt_cands, key=lambda s: (_end(s), _start(s)))
        name = _type(stt)
        v, key = _attr_sec(stt, _STT_ATTRS)
        if v is not None:
            stages["stt"] = _stage(_ms(v), f"{key} on {name}")
            if key == "metrics.ttfb" and name in _STT_NAMES:
                speech_end = (_end(stt) - v, f"{name} end minus its metrics.ttfb")
        elif name in _STT_NAMES and _has_end(stt):
            stages["stt"] = _stage(_ms(_end(stt) - _start(stt)), f"{name} span duration")
        else:
            stages["stt"] = _stage(None, f"no STT latency attribute on {name}")

    stages["turn_detection"] = _turn_detection(
        [s for s in by_kind["any"] if _start(s) > look and _start(s) <= cutoff])

    caller_ends = [_end(s) for s in by_kind["caller_audio"]
                   if _has_end(s) and _start(s) > look and _end(s) <= cutoff]
    if caller_ends:
        speech_end = (max(caller_ends), "caller speech end")

    carriers = ([win["span"]] if win["span"] is not None else []) + [
        s for k in ("llm", "tts", "stt", "agent_audio") for s in within(k)] + stt_cands
    stages["e2e"] = _e2e(carriers, first_audio, speech_end)
    return {
        "start_sec": round(lo, 6),
        "stages": {k: stages[k] for k, _ in STAGES},
    }


def _turn_detection(cands: List[dict]) -> dict:
    """The turn's end-of-turn decision delay: the latest span before the LLM
    call carrying ``lk.end_of_turn_delay``, else the latest turn-detection
    span's own duration."""
    latest_first = sorted(cands, key=lambda s: (_end(s), _start(s)), reverse=True)
    for s in latest_first:
        v, key = _attr_sec(s, _TURN_DETECT_ATTRS)
        if v is not None:
            return _stage(_ms(v), f"{key} on {_type(s)}")
    for s in latest_first:
        if _kind(s) == "turn_detect" and _has_end(s):
            return _stage(_ms(_end(s) - _start(s)), f"{_type(s)} span duration")
    return _stage(None, "no turn-detection span or lk.end_of_turn_delay before this "
                        "turn's LLM call")


def _e2e(carriers: List[dict], first_audio, speech_end) -> dict:
    """End-to-end response latency for one turn: the trace's own
    ``lk.e2e_latency`` when present (on the turn span, a span inside it, or
    the turn's STT span), else first agent audio minus the end of the
    caller's speech, both from span timestamps. A negative difference is not
    reported."""
    for s in carriers:
        v, key = _attr_sec(s, _E2E_ATTRS)
        if v is not None:
            return _stage(_ms(v), f"{key} on {_type(s)}")
    if first_audio is None or speech_end is None:
        missing = []
        if speech_end is None:
            missing.append("caller speech end")
        if first_audio is None:
            missing.append("first agent audio")
        return _stage(None, "not captured: no " + " and no ".join(missing))
    d = first_audio[0] - speech_end[0]
    if d < 0:
        return _stage(None, "first agent audio precedes the caller speech end")
    return _stage(_ms(d), f"{first_audio[1]} minus {speech_end[1]}")


# --- the call -------------------------------------------------------------

def _summary(values: List[float], turn_count: int) -> dict:
    n = len(values)
    out = {"n": n, "excluded": max(0, turn_count - n), "p50_ms": None, "p95_ms": None}
    if n == 0:
        out["status"] = "not captured"
    elif n < MIN_TURNS:
        out["status"] = "INCONCLUSIVE"
    else:
        out["status"] = "measured"
        out["p50_ms"] = _stats.nearest_rank(values, 0.50)
        out["p95_ms"] = _stats.nearest_rank(values, 0.95)
    return out


def _span_types(spans: List[dict]) -> List[dict]:
    counts: Dict[str, int] = {}
    for s in spans:
        t = s.get("type") if isinstance(s, dict) else None
        key = t if isinstance(t, str) and t else "(no name)"
        counts[key] = counts.get(key, 0) + 1
    return [{"type": k, "count": counts[k]} for k in sorted(counts)]


def compute(spans: Any) -> dict:
    """Per-turn stage latencies and per-call P50/P95 for one call's spans.

    ``spans`` is a ``hotato.voice_trace.v1`` object (a dict with ``spans``) or
    a list of span dicts. Never raises on an unrecognized shape: the result
    carries ``recognized: false`` and a ``message`` instead."""
    if isinstance(spans, dict):
        spans = spans.get("spans") or []
    spans = [s for s in (spans or []) if isinstance(s, dict)]
    by_kind: Dict[str, List[dict]] = {k: [] for k in (
        "turn", "stt", "llm", "tts", "first_token", "agent_audio", "caller_audio",
        "turn_detect", "any")}
    for s in spans:
        if _start(s) is None:
            continue
        by_kind["any"].append(s)
        k = _kind(s)
        if k is not None:
            by_kind[k].append(s)

    wins, basis = _windows(by_kind)
    stage_spans = by_kind["stt"] or by_kind["llm"] or by_kind["tts"]
    recognized = bool(wins) or bool(stage_spans)
    result: Dict[str, Any] = {
        "recognized": recognized,
        "message": None,
        "span_count": len(spans),
        "span_types": _span_types(spans),
        "turn_basis": basis or None,
        "turn_count": len(wins),
        "method": "nearest-rank",
        "min_turns": MIN_TURNS,
        "method_note": (
            "Per stage, over the turns that measured it: values sorted "
            "ascending, n of them, rank = ceil(q*n), the percentile is the "
            "value at that rank (always an observed measurement). A stage "
            f"measured on fewer than {MIN_TURNS} turns is INCONCLUSIVE; a "
            "turn that did not capture a stage is excluded, never counted "
            "as 0."
        ),
        "stages": [],
        "turns": [],
    }
    if not recognized:
        seen = ", ".join(f"{t['type']} ({t['count']})" for t in result["span_types"][:12])
        more = len(result["span_types"]) - 12
        if more > 0:
            seen += f", and {more} more"
        result["message"] = (
            "no recognized voice-pipeline latency spans in this trace "
            f"({len(spans)} span(s): {seen or 'none'}). Recognized: "
            f"{_RECOGNIZED_TEXT}. See docs/LATENCY-STAGES.md."
        )
    # Windows are half-open [start, end) so a span starting exactly where one
    # turn span ends and the next begins counts once; the last turn span's
    # window stays closed so a span starting on its final instant is kept.
    turns = []
    for i, w in enumerate(wins):
        t = _turn(w, by_kind, hi_open=i + 1 < len(wins) or w["span"] is None)
        turns.append({"turn": i + 1, **t})
    result["turns"] = turns
    for key, label in STAGES:
        vals = [t["stages"][key]["ms"] for t in turns if t["stages"][key]["ms"] is not None]
        result["stages"].append({"stage": key, "label": label,
                                 **_summary(vals, len(turns))})
    return result


# --- rendering --------------------------------------------------------------

def _f(ms: Optional[float]) -> str:
    return "-" if ms is None else f"{ms:.1f}"


def _cell(ms: float) -> str:
    """Milliseconds to at most 3 decimals, trailing zeros dropped, never in
    exponent form: 450.0 -> "450 ms", 123456.789 -> "123456.789 ms"."""
    return f"{ms:.3f}".rstrip("0").rstrip(".") + " ms"


def stage_cells(row: dict) -> Tuple[str, str]:
    """(P50, P95) display strings for one stage summary row."""
    if row["status"] == "measured":
        return _cell(row["p50_ms"]), _cell(row["p95_ms"])
    if row["status"] == "INCONCLUSIVE":
        return "INCONCLUSIVE", f"n={row['n']} < {MIN_TURNS}"
    return "not captured", "-"


def render_text(result: dict, *, source: str = "", fmt: str = "") -> str:
    head = "hotato trace latency"
    where = f" from {source}" if source else ""
    lines = []
    if not result["recognized"]:
        return f"{head}{where}: {result['message']}"
    extra = f"{fmt}, " if fmt else ""
    lines.append(f"{head}: {result['turn_count']} turn(s){where} "
                 f"({extra}{result['span_count']} span(s))")
    lines.append(f"  turns: {result['turn_basis']}")
    lines.append(f"  method: nearest-rank, n shown; under {MIN_TURNS} measured "
                 "turns a stage is INCONCLUSIVE")
    lines.append(f"  {'stage':26s} {'P50':>14s} {'P95':>14s} {'n':>4s}")
    for row in result["stages"]:
        p50, p95 = stage_cells(row)
        lines.append(f"  {row['label']:26s} {p50:>14s} {p95:>14s} {row['n']:>4d}")
    if result["turns"]:
        lines.append("  per turn (ms):")
        lines.append(f"  {'turn':>4s} {'start_s':>8s} {'stt':>9s} {'turn_det':>9s} "
                     f"{'llm_ttft':>9s} {'llm_total':>9s} {'tts_ttfb':>9s} {'e2e':>9s}")
        for t in result["turns"]:
            st = t["stages"]
            lines.append(
                f"  {t['turn']:>4d} {t['start_sec']:>8.3f} "
                + " ".join(f"{_f(st[k]['ms']):>9s}" for k, _ in STAGES))
    return "\n".join(lines)


def result_json(result: dict, *, source: str = "", fmt: str = "") -> dict:
    return {
        "tool": "hotato", "kind": "trace-latency", "schema_version": "1",
        "source": source, "format": fmt, **result,
    }
