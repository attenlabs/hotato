"""``hotato autopsy RECORDING --trace voice_trace.jsonl``: trace evidence.

A ``hotato.voice_trace.v1`` JSONL (the file ``hotato trace attach`` takes) is
read with the same loader, then checked span by span. Each incident whose
time window holds trace spans gets one plain-words ``trace_evidence``
sentence block, and the report draws the trace as an extra row on the same
time scale as the waveform.

Only what the spans show is stated: times read from the spans, differences
between them, and the lengths of tool calls inside a gap. No cause is named.
Trace times are read on the recording's own clock (seconds from the start of
the recording).
"""

from __future__ import annotations

from typing import List, Optional

from . import trace as _trace

__all__ = ["load_trace", "trace_block", "attach_evidence", "trace_row_svg"]

# How far before a caller onset, and past the end of an overlap, a trace span
# still counts as belonging to that incident.
_LEAD_SEC = 1.0
_TAIL_SEC = 3.0

_TIME_KEYS = ("time_sec", "start_sec", "end_sec")


def load_trace(path: str) -> dict:
    """Read and validate a voice trace file. Raises ``ValueError`` (exit 2 at
    the CLI) for an unreadable file, a meta line that is not
    ``hotato.voice_trace.v1``, a corrupt span line, or a span that is not an
    object with a string ``type`` and numeric time fields."""
    vt = _trace.load_voice_trace_jsonl(path)
    for i, s in enumerate(vt.get("spans") or [], 1):
        if not isinstance(s, dict) or not isinstance(s.get("type"), str):
            raise ValueError(
                f"{path!r} is not a usable voice trace: span {i} is not an "
                "object with a string 'type'")
        for k in _TIME_KEYS:
            v = s.get(k)
            if v is not None and (isinstance(v, bool)
                                  or not isinstance(v, (int, float))):
                raise ValueError(
                    f"{path!r} is not a usable voice trace: span {i} has a "
                    f"non-numeric {k!r}")
    return vt


def trace_block(vt: dict) -> dict:
    """The additive ``trace`` block of the autopsy envelope."""
    return {
        "span_count": len(vt.get("spans") or []),
        "source_format": (vt.get("source") or {}).get("format"),
    }


def _at(s: dict) -> Optional[float]:
    v = s.get("time_sec")
    if v is None:
        v = s.get("start_sec")
    return None if v is None else float(v)


def _interval(s: dict):
    a, b = s.get("start_sec"), s.get("end_sec")
    if a is None or b is None:
        return None
    return float(a), float(b)


def _overlap_evidence(inc: dict, spans: List[dict]) -> List[str]:
    t = float(inc["t_sec"])
    ov = float((inc.get("measurements") or {}).get("overlap_sec") or 0.0)
    lo, hi = t - _LEAD_SEC, t + ov + _TAIL_SEC
    pts = sorted(
        ((_at(s), s) for s in spans
         if s["type"] in ("tts_cancel_requested", "tts_audio_stopped")
         and _at(s) is not None and lo <= _at(s) <= hi),
        key=lambda p: p[0])
    cancel = next((p[0] for p in pts if p[1]["type"] == "tts_cancel_requested"),
                  None)
    stop = next((p[0] for p in pts
                 if p[1]["type"] == "tts_audio_stopped"
                 and (cancel is None or p[0] >= cancel)), None)
    out: List[str] = []
    if cancel is not None:
        d = cancel - t
        rel = (f"{abs(d):.2f}s after the caller onset" if d >= 0
               else f"{abs(d):.2f}s before the caller onset")
        out.append(f"The trace shows TTS cancel requested at {cancel:.2f}s, "
                   f"{rel} (t={t:.2f}s).")
        if stop is not None:
            out.append(f"TTS audio stopped at {stop:.2f}s, "
                       f"{stop - cancel:.2f}s after the cancel was requested.")
    elif stop is not None:
        out.append(f"The trace shows TTS audio stopped at {stop:.2f}s, "
                   f"{stop - t:.2f}s after the caller onset (t={t:.2f}s); "
                   "no cancel request span is near it.")
    return out


def _gap_len(inc: dict) -> float:
    m = inc.get("measurements") or {}
    for k in ("gap_sec", "silence_sec", "trailing_silence_sec"):
        v = m.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return float(v)
    return 0.0


def _gap_evidence(inc: dict, spans: List[dict]) -> List[str]:
    g0 = float(inc["t_sec"])
    gap = _gap_len(inc)
    if gap <= 0:
        return []
    g1 = g0 + gap
    out: List[str] = []
    for s in sorted(spans, key=lambda s: (_at(s) if _at(s) is not None else 0.0)):
        typ = s["type"]
        if typ == "tool_call":
            iv = _interval(s)
            if iv is None:
                continue
            inside = min(iv[1], g1) - max(iv[0], g0)
            if inside <= 0:
                continue
            nm = f" ({s['name']})" if s.get("name") else ""
            out.append(f"A tool call{nm} took {inside:.2f}s of the {gap:.2f}s "
                       "gap.")
        elif typ == "llm_first_token":
            at = _at(s)
            if at is not None and g0 <= at <= g1:
                out.append(f"The first LLM token arrived {at - g0:.2f}s into "
                           f"the {gap:.2f}s gap (at {at:.2f}s).")
        elif typ in ("tool_timeout", "tool_retry"):
            at = _at(s)
            if at is not None and g0 <= at <= g1:
                nm = f" ({s['name']})" if s.get("name") else ""
                label = "timeout" if typ == "tool_timeout" else "retry"
                out.append(f"A tool {label}{nm} was recorded {at - g0:.2f}s "
                           f"into the {gap:.2f}s gap (at {at:.2f}s).")
    return out


def attach_evidence(incidents: List[dict], vt: dict) -> int:
    """Add ``trace_evidence`` (one string of plain sentences) to every
    incident the spans say something about; other incidents are left
    untouched. Returns how many incidents got evidence."""
    spans = vt.get("spans") or []
    n = 0
    for inc in incidents:
        key = inc["kind_key"]
        if key in ("barge-in", "talk-over"):
            lines = _overlap_evidence(inc, spans)
        elif key in ("dead-air", "latency-spike"):
            lines = _gap_evidence(inc, spans)
        else:
            lines = []
        if lines:
            inc["trace_evidence"] = " ".join(lines)
            n += 1
    return n


_ROW_H = 54


def trace_row_svg(spans: List[dict], duration: float, colors: dict,
                  gut: int, plot_w: int) -> str:
    """One SVG row of the trace on the same [0, duration] scale and the same
    left gutter and plot width as the waveform above it (spans past either
    end are clamped to the edge). Deterministic: fixed-precision coordinates
    only."""
    from . import report as _report

    esc = _report._esc
    dur = duration or 1.0
    width = gut + plot_w + 30

    def X(t: float) -> float:
        return gut + max(0.0, min(float(t), dur)) / dur * plot_w

    p = [f'<svg role="img" width="{width}" height="{_ROW_H}" '
         f'viewBox="0 0 {width} {_ROW_H}" '
         'aria-label="Voice trace spans on the same time scale">',
         f'<text x="8" y="{_ROW_H // 2 + 4}" fill="{colors["muted"]}" '
         'font-size="12">trace</text>',
         f'<line x1="{gut}" y1="{_ROW_H - 14}" x2="{gut + plot_w}" '
         f'y2="{_ROW_H - 14}" stroke="{colors["grid"]}" stroke-width="1" />']
    for s in spans:
        typ = s["type"]
        iv = _interval(s)
        if iv is not None:
            x1, x2 = X(iv[0]), X(iv[1])
            p.append(f'<rect x="{x1:.1f}" y="{_ROW_H - 22}" '
                     f'width="{max(1.5, x2 - x1):.1f}" height="8" rx="3" '
                     f'fill="{colors["agent"]}" fill-opacity="0.55" />')
            x = x1
        else:
            at = _at(s)
            if at is None:
                continue
            x = X(at)
            p.append(f'<line x1="{x:.1f}" y1="4" x2="{x:.1f}" '
                     f'y2="{_ROW_H - 14}" stroke="{colors["ember"]}" '
                     'stroke-width="1.4" stroke-dasharray="2 2" />')
        label = f"tool:{s['name']}" if typ == "tool_call" and s.get("name") else typ
        p.append(f'<text x="{x + 2:.1f}" y="14" fill="{colors["muted"]}" '
                 f'font-size="9">{esc(label)}</text>')
    p.append("</svg>")
    return "".join(p)
