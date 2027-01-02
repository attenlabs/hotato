"""The provider-neutral call record hotato writes next to a recording.

``hotato pull`` (for a stack whose API returns a transcript, today ElevenLabs)
and ``hotato ingest --stack deepgram`` write one ``hotato.call-record.v1``
JSON file beside each recording: ``<recording>.call.json``. It carries what
the provider (or the agent's own event log) reported about the call, mapped to
one shape:

    schema        "hotato.call-record.v1"
    stack         the provider ("elevenlabs", "deepgram", ...)
    call_id       the provider's id for the call
    agent_id      the provider's agent id, when reported
    status        the provider's status string, verbatim
    started_at    ISO 8601 UTC start time, when reported
    duration_sec  the provider's reported duration, when reported
    authority     "provider_reported" (vendor API) or "client_event_log"
    audio         {path, channels, caller_channel, agent_channel}
    transcript    {"segments": [{role, text, start, end}, ...]}
    tool_calls    [{name, t_sec, id}, ...]
    timing        provider-reported timing markers (seconds)
    provider      a small allow-list of extra provider fields

``transcript`` is the ``{"segments": [...]}`` shape ``hotato assert run
--transcript`` already reads, nested under ``transcript``, so the record file
can be passed to it directly. ``role`` is ``"caller"`` or ``"agent"``;
``start``/``end`` are seconds into the call, or ``null`` when the provider did
not report them. A segment can also carry ``reported_by_platform``: what the
provider says about that turn (``interrupted``, ``original_message``,
``ignored_as_backchannel``), where it says anything. Nothing here is measured by hotato: every value is copied or
mapped from what the provider or event log reported.

Stdlib only; no network.
"""

from __future__ import annotations

import datetime
import json
import os
import tempfile
from typing import Any, Dict, Iterable, Optional

__all__ = [
    "CALL_RECORD_SCHEMA",
    "build_call_record",
    "record_path_for",
    "write_call_record",
    "iso_utc",
    "number",
]

CALL_RECORD_SCHEMA = "hotato.call-record.v1"

_RECORD_SUFFIX = ".call.json"


def number(value: Any) -> Optional[float]:
    """A finite int/float as float, else ``None`` (bools are not numbers)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        v = float(value)
    except OverflowError:  # an integer with hundreds of digits
        return None
    if v != v or v in (float("inf"), float("-inf")):
        return None
    return v


def iso_utc(epoch: Any) -> Optional[str]:
    """Epoch seconds -> ``YYYY-MM-DDTHH:MM:SSZ``; ``None`` when unreadable."""
    v = number(epoch)
    if v is None:
        return None
    try:
        return datetime.datetime.fromtimestamp(
            v, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OverflowError, OSError, ValueError):
        return None


def build_call_record(
    *,
    stack: str,
    call_id: str,
    authority: str,
    agent_id: Optional[str] = None,
    status: Optional[str] = None,
    started_at: Optional[str] = None,
    duration_sec: Optional[float] = None,
    audio_path: Optional[str] = None,
    audio_channels: Optional[str] = None,
    segments: Iterable[Dict[str, Any]] = (),
    tool_calls: Iterable[Dict[str, Any]] = (),
    timing: Optional[Dict[str, Any]] = None,
    provider: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Assemble one ``hotato.call-record.v1`` document. ``None`` values in
    ``provider`` are dropped so the record only states what was reported."""
    if authority not in ("provider_reported", "client_event_log"):
        raise ValueError(f"unknown call-record authority {authority!r}")
    if not isinstance(call_id, str) or not call_id:
        raise ValueError("a call record needs a non-empty call_id")
    audio: Dict[str, Any] = {
        "path": audio_path,
        "channels": audio_channels,
        "caller_channel": 0 if audio_channels == "dual" else None,
        "agent_channel": 1 if audio_channels == "dual" else None,
    }
    return {
        "schema": CALL_RECORD_SCHEMA,
        "stack": stack,
        "call_id": call_id,
        "agent_id": agent_id,
        "status": status,
        "started_at": started_at,
        "duration_sec": duration_sec,
        "authority": authority,
        "audio": audio,
        "transcript": {"segments": list(segments)},
        "tool_calls": list(tool_calls),
        "timing": dict(timing or {}),
        "provider": {k: v for k, v in (provider or {}).items() if v is not None},
    }


def record_path_for(audio_path: str) -> str:
    """``calls/x.wav`` -> ``calls/x.call.json`` (same stem, beside the audio)."""
    root, _ext = os.path.splitext(audio_path)
    return root + _RECORD_SUFFIX


def write_call_record(path: str, record: Dict[str, Any]) -> str:
    """Write ``record`` as JSON atomically (temp file in the same directory,
    then ``os.replace``), so a crash never leaves a truncated record."""
    d = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".hotato-record-", suffix=".part")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(record, fh, indent=2, sort_keys=True, ensure_ascii=False)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return path
