"""ElevenLabs Agents (Conversational AI): conversation -> hotato call record.

``hotato pull --stack elevenlabs`` lists conversations (optionally for one
agent), downloads each conversation's audio, and writes the transcript and
metadata as a ``hotato.call-record.v1`` file next to it. This module holds the
two ElevenLabs-specific pieces: the details fetch and the mapping.

API basis (ElevenLabs public API reference, read for this build):

  * ``GET /v1/convai/conversations/{conversation_id}`` with header
    ``xi-api-key`` returns the conversation: ``conversation_id``,
    ``agent_id``, ``status`` (e.g. ``"done"``), ``transcript`` (a list of
    turns: ``role`` ``"user"``/``"agent"``, ``message``,
    ``time_in_call_secs``, ``tool_calls``), ``metadata``
    (``start_time_unix_secs``, ``call_duration_secs``,
    ``termination_reason``) and ``analysis`` (``call_successful``).
  * ``GET /v1/convai/conversations/{conversation_id}/audio`` returns one
    combined recording of both parties (fetched by
    :func:`hotato.capture.capture_elevenlabs`). It has no per-party channels,
    so timing on it needs ``--allow-mono`` and stays indicative only.

Field names marked "unconfirmed" below were not pinned down by the public
reference in this build; the parser reads them when present and never fails
on their absence. Each turn reports one time (``time_in_call_secs``, the
turn's start), so ``end`` stays ``null`` rather than being guessed. What
ElevenLabs says about a turn (``interrupted``, ``original_message``,
``ignored_as_backchannel``) is kept under ``reported_by_platform``.

Untrusted-input rule: the response is DATA. Only named fields are read.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional
from urllib.parse import quote

from .call_record import build_call_record, iso_utc, number
from .platform_transcript import platform_flags

__all__ = [
    "BASE_URL",
    "fetch_conversation",
    "conversation_to_call_record",
]

BASE_URL = "https://api.elevenlabs.io"

_ROLE_MAP = {"user": "caller", "agent": "agent"}


def fetch_conversation(conversation_id: str, api_key: str, *,
                       base_url: str = BASE_URL, timeout: int = 60) -> dict:
    """GET one conversation's details (transcript + metadata) with the same
    stdlib client every hotato pull uses. Raises the capture module's HTTP
    error (carrying ``.code``) on a non-2xx answer."""
    from .. import capture as _cap

    doc = _cap._http_get_json(
        f"{base_url.rstrip('/')}/v1/convai/conversations/"
        f"{quote(str(conversation_id), safe='')}",
        headers={"xi-api-key": api_key, "Accept": "application/json"},
        timeout=timeout,
    )
    return _cap._require_json_object(
        doc, f"ElevenLabs conversation {conversation_id!r}")


def _str(value: Any) -> Optional[str]:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _multivoice_text(turn: dict) -> Optional[str]:
    """The text of a turn spoken in several voices, which carries its text in
    ``multivoice_message.parts`` and no ``message``."""
    whole = turn.get("multivoice_message")
    parts = whole.get("parts") if isinstance(whole, dict) else None
    texts = [_str(p.get("text")) for p in parts if isinstance(p, dict)] \
        if isinstance(parts, list) else []
    return " ".join(t for t in texts if t) or None


def _tool_names(turn: dict) -> List[Dict[str, Any]]:
    out = []
    calls = turn.get("tool_calls")
    if not isinstance(calls, list):
        return out
    for call in calls:
        if not isinstance(call, dict):
            continue
        # tool_name is the documented key; name / tool_call_id / request_id
        # are read as unconfirmed aliases.
        name = _str(call.get("tool_name")) or _str(call.get("name"))
        if not name:
            continue
        out.append({
            "name": name,
            "t_sec": number(turn.get("time_in_call_secs")),
            "id": _str(call.get("request_id")) or _str(call.get("tool_call_id")),
        })
    return out


def conversation_to_call_record(doc: dict, *, audio_path: Optional[str] = None,
                                audio_channels: str = "mono") -> dict:
    """Map an ElevenLabs conversation-details document to a
    ``hotato.call-record.v1`` record. Raises ``ValueError`` when the document
    has no ``conversation_id`` (it is not a conversation)."""
    if not isinstance(doc, dict):
        raise ValueError("ElevenLabs conversation details must be a JSON object")
    call_id = _str(doc.get("conversation_id"))
    if not call_id:
        raise ValueError(
            "ElevenLabs conversation details carry no conversation_id; this is "
            "not a conversation document")
    meta = doc.get("metadata") if isinstance(doc.get("metadata"), dict) else {}
    analysis = doc.get("analysis") if isinstance(doc.get("analysis"), dict) else {}

    segments: List[Dict[str, Any]] = []
    tool_calls: List[Dict[str, Any]] = []
    turns = doc.get("transcript")
    for turn in turns if isinstance(turns, list) else []:
        if not isinstance(turn, dict):
            continue
        tool_calls.extend(_tool_names(turn))
        text = _str(turn.get("message")) or _multivoice_text(turn)
        if text is None:
            continue  # a tool-only turn: recorded under tool_calls
        raw_role = str(turn.get("role") or "").strip().lower()
        segments.append({
            "role": _ROLE_MAP.get(raw_role, raw_role or None),
            "text": text,
            "start": number(turn.get("time_in_call_secs")),
            "end": None,
            **platform_flags(turn),
        })

    return build_call_record(
        stack="elevenlabs",
        call_id=call_id,
        authority="provider_reported",
        agent_id=_str(doc.get("agent_id")),
        status=_str(doc.get("status")),
        started_at=iso_utc(meta.get("start_time_unix_secs")),
        duration_sec=number(meta.get("call_duration_secs")),
        audio_path=audio_path,
        audio_channels=audio_channels,
        segments=segments,
        tool_calls=tool_calls,
        provider={
            "termination_reason": _str(meta.get("termination_reason")),
            "call_successful": _str(analysis.get("call_successful")),
            # unconfirmed field names: present on newer responses.
            "has_user_audio": doc.get("has_user_audio")
            if isinstance(doc.get("has_user_audio"), bool) else None,
            "has_response_audio": doc.get("has_response_audio")
            if isinstance(doc.get("has_response_audio"), bool) else None,
        },
    )
