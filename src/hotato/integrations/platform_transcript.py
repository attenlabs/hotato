"""Transcript lines from a Vapi or Retell call object, as segments.

One line is ``{role, text, start, end}`` with ``role`` ``"caller"`` or
``"agent"`` and seconds from the call start, ``None`` where the platform gave
no time. ``words`` (Retell) holds the time of each word. What the platform says
about a turn itself is kept apart under ``reported_by_platform``: it is the
platform's own claim, not a measurement.

Used by ``hotato check --words`` and by the team app. Stdlib only; no network.
"""

from __future__ import annotations

import datetime
from typing import Any, Dict, List, Optional

from .call_record import number

__all__ = ["VAPI_ROLES", "RETELL_ROLES", "vapi_segments", "retell_segments",
           "vapi_length_sec", "retell_length_sec", "platform_flags"]

# Vapi documents a message's ``duration`` in seconds; its exports also carry
# milliseconds. No message lasts 100 s, and none of 100 ms holds a word.
_VAPI_DURATION_IS_MS_FROM = 100.0

VAPI_ROLES = {"user": "caller", "customer": "caller", "bot": "agent", "assistant": "agent"}
RETELL_ROLES = {"user": "caller", "agent": "agent"}


def platform_flags(turn: Any) -> Dict[str, Any]:
    """``{"reported_by_platform": {...}}`` with the turn's own flags, or ``{}``
    when it carries none."""
    kept: Dict[str, Any] = {}
    if isinstance(turn, dict):
        for key in ("interrupted", "ignored_as_backchannel"):
            if isinstance(turn.get(key), bool):
                kept[key] = turn[key]
        text = turn.get("original_message")
        if isinstance(text, str) and text.strip():
            kept["original_message"] = text.strip()
    return {"reported_by_platform": kept} if kept else {}


def _epoch(value: Any) -> Optional[float]:
    """An ISO 8601 time as epoch seconds, else None."""
    if not isinstance(value, str):
        return None
    try:
        when = datetime.datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if when.tzinfo is None:
            when = when.replace(tzinfo=datetime.timezone.utc)
        return when.timestamp()
    except (ValueError, OverflowError):
        return None


def _span(start: Optional[float], end: Optional[float]) -> Optional[float]:
    return end - start if start is not None and end is not None and end > start else None


def vapi_length_sec(doc: Any) -> Optional[float]:
    """The call's length as Vapi states it: ``durationSeconds`` of the
    end-of-call report, else ``startedAt`` to ``endedAt``."""
    if not isinstance(doc, dict):
        return None
    return (number(doc.get("durationSeconds"))
            or _span(_epoch(doc.get("startedAt")), _epoch(doc.get("endedAt"))))


def retell_length_sec(doc: Any) -> Optional[float]:
    """The call's length as Retell states it: ``duration_ms``, else
    ``start_timestamp`` to ``end_timestamp`` (milliseconds)."""
    if not isinstance(doc, dict):
        return None
    ms = (number(doc.get("duration_ms"))
          or _span(number(doc.get("start_timestamp")), number(doc.get("end_timestamp"))))
    return ms / 1000.0 if ms else None


def vapi_segments(doc: Any) -> List[Dict[str, Any]]:
    """A Vapi Call object or end-of-call-report message: ``artifact.messages``
    (else the older top-level ``messages``), each ``{role: user | bot, message,
    secondsFromStart, time, endTime (ms), duration}``. System prompts and tool
    calls are left out."""
    if not isinstance(doc, dict):
        return []
    art = doc.get("artifact") if isinstance(doc.get("artifact"), dict) else {}
    msgs = art.get("messages")
    if not isinstance(msgs, list):
        msgs = doc.get("messages")
    out = []
    for msg in msgs if isinstance(msgs, list) else []:
        if not isinstance(msg, dict):
            continue
        role = VAPI_ROLES.get(str(msg.get("role") or ""))
        text = msg.get("message") if isinstance(msg.get("message"), str) else msg.get("content")
        if role is None or not isinstance(text, str):
            continue
        t = number(msg.get("secondsFromStart"))
        end = None
        if t is not None:
            start, stop, dur = (number(msg.get(k)) for k in ("time", "endTime", "duration"))
            if start is not None and stop is not None and stop >= start:
                end = t + (stop - start) / 1000.0
            elif dur is not None and dur >= 0:
                end = t + (dur / 1000.0 if dur >= _VAPI_DURATION_IS_MS_FROM else dur)
        out.append({"role": role, "text": text, "start": t, "end": end,
                    **platform_flags(msg)})
    return out


def retell_segments(doc: Any) -> List[Dict[str, Any]]:
    """A Retell call object: ``transcript_object``, each ``{role: agent | user,
    content, words: [{word, start, end}]}``."""
    if not isinstance(doc, dict):
        return []
    items = doc.get("transcript_object")
    out = []
    for u in items if isinstance(items, list) else []:
        if not isinstance(u, dict):
            continue
        role = RETELL_ROLES.get(str(u.get("role") or ""))
        text = u.get("content")
        if role is None or not isinstance(text, str):
            continue
        raw = u.get("words")
        words = [w for w in raw if isinstance(w, dict)] if isinstance(raw, list) else []
        out.append({
            "role": role, "text": text,
            "start": number(words[0].get("start")) if words else None,
            "end": number(words[-1].get("end")) if words else None,
            "words": [{"word": str(w.get("word") or ""), "start": number(w.get("start")),
                       "end": number(w.get("end"))} for w in words],
            **platform_flags(u.get("metadata")),
        })
    return out
