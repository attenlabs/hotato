"""Ultravox: list calls, download each call's recording, map its messages to a
``hotato.call-record.v1`` record.

API basis (Ultravox public API reference, read for this build):

  * every request carries the account key in the ``X-API-Key`` header;
  * ``GET /api/calls`` (params ``pageSize``, ``cursor``, ``fromDate``,
    ``agentIds``, ``search``) returns ``{results: [...], next, previous,
    total}``; a call has ``callId``, ``created``, ``joined``, ``ended``,
    ``endReason``, ``shortSummary``, ``recordingEnabled``, ``agentId``.
    ``fromDate`` may reach back at most 90 days; a ``search`` by call id finds
    a call of any age;
  * ``GET /api/calls/{call_id}/recording`` returns the recording
    (``audio/wav``) or redirects to it;
  * ``GET /api/calls/{call_id}/messages`` (``mode=in_call`` for every stage,
    ``pageSize``, ``cursor``) returns ``{results: [...], next}``; a message
    has ``role`` (``MESSAGE_ROLE_USER``, ``MESSAGE_ROLE_AGENT``,
    ``MESSAGE_ROLE_TOOL_CALL``, ...), ``text``, ``toolName``,
    ``invocationId``, ``callStageMessageIndex`` and ``timespan`` ``{start,
    end}`` as duration strings (``"12.5s"``) on the input audio stream.

The recording's channel layout is not documented, so hotato treats it as one
mixed channel: pulling needs ``--allow-mono`` and timing on it is indicative
only. Pagination reads the ``cursor`` query value out of ``next``; the ``next``
URL itself is never fetched, so the key only ever goes to ``api.ultravox.ai``.
Every response is data: only the named fields are read.
"""

from __future__ import annotations

import re
import time
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, quote, urlencode, urlparse

STACK = "ultravox"
BASE_URL = "https://api.ultravox.ai"
_MAX_WINDOW_SEC = 90 * 86400
_DURATION = re.compile(r"^(-?\d{1,12}(?:\.\d{1,9})?)s$")
_ROLE_MAP = {"USER": "caller", "AGENT": "agent"}


def _headers(creds: dict) -> dict:
    return {"X-API-Key": creds["api_key"], "Accept": "application/json"}


def _cursor_from(next_url: Any) -> Optional[str]:
    if not isinstance(next_url, str) or not next_url:
        return None
    vals = parse_qs(urlparse(next_url).query).get("cursor")
    return vals[0] if vals and vals[0] else None


def _seconds(value: Any) -> Optional[float]:
    """``"12.5s"`` -> 12.5; anything else -> None."""
    if isinstance(value, str):
        m = _DURATION.match(value.strip())
        if m:
            return float(m.group(1))
    return None


def _role(value: Any) -> str:
    raw = str(value or "").strip().upper()
    if raw.startswith("MESSAGE_ROLE_"):
        raw = raw[len("MESSAGE_ROLE_"):]
    return raw


def list_calls(creds: dict, since: Optional[float], limit: int) -> List[Dict[str, Any]]:
    from . import capture as _cap

    by_id: Dict[str, Dict[str, Any]] = {}
    cursor = None
    if since is not None:
        # The API refuses a window wider than 90 days; clamp to it.
        since = max(float(since), time.time() - _MAX_WINDOW_SEC)
    for _ in range(100):  # hard bound on pages
        params = {"pageSize": str(max(1, min(int(limit) - len(by_id), 100)))}
        if since is not None:
            params["fromDate"] = _cap._iso(since)
        if creds.get("agent_id"):
            params["agentIds"] = str(creds["agent_id"])
        if cursor:
            params["cursor"] = cursor
        data = _cap._http_get_json(f"{BASE_URL}/api/calls?{urlencode(params)}",
                                   headers=_headers(creds))
        rows = data.get("results") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise _cap._bad_payload(STACK, "results[] array of calls")
        for c in rows:
            if isinstance(c, dict) and c.get("callId"):
                item = {"id": str(c["callId"]), "created": _cap._as_epoch(c.get("created"))}
                if c.get("agentId"):
                    item["agent_id"] = str(c["agentId"])
                by_id.setdefault(item["id"], item)
        cursor = _cursor_from(data.get("next"))
        if len(by_id) >= limit or not rows or not cursor:
            break
    else:
        _cap._page_limit_note(STACK, 100, len(by_id))
    return list(by_id.values())


def fetch(ident: str, creds: dict, out_path: Optional[str] = None, *,
          allow_mono: bool = False, base_url: str = BASE_URL, timeout: int = 60) -> str:
    """Download one call's recording. The documented answer is the WAV itself
    or a redirect to it; a redirect to another host drops the key header."""
    from . import capture as _cap

    dest = _cap._out_wav(out_path, "hotato-ultravox-")
    path = _cap._download(
        f"{base_url.rstrip('/')}/api/calls/{quote(str(ident), safe='')}/recording",
        dest, headers={"X-API-Key": creds["api_key"]}, timeout=max(timeout, 120))
    return _cap._name_by_content(path)


def fetch_call(ident: str, creds: dict) -> Optional[dict]:
    """The call object, found by a call-id ``search`` (documented to match a
    call of any age). ``None`` when the search returns no exact match."""
    from . import capture as _cap

    data = _cap._http_get_json(
        f"{BASE_URL}/api/calls?{urlencode({'search': str(ident), 'pageSize': '5'})}",
        headers=_headers(creds))
    rows = data.get("results") if isinstance(data, dict) else None
    for c in rows if isinstance(rows, list) else []:
        if isinstance(c, dict) and str(c.get("callId") or "") == str(ident):
            return c
    return None


def fetch_messages(ident: str, creds: dict) -> List[dict]:
    from . import capture as _cap

    out: List[dict] = []
    cursor = None
    for _ in range(50):
        params = {"mode": "in_call", "pageSize": "200"}
        if cursor:
            params["cursor"] = cursor
        data = _cap._http_get_json(
            f"{BASE_URL}/api/calls/{quote(str(ident), safe='')}/messages?{urlencode(params)}",
            headers=_headers(creds))
        rows = data.get("results") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise _cap._bad_payload(STACK, "results[] array of messages")
        out.extend(r for r in rows if isinstance(r, dict))
        cursor = _cursor_from(data.get("next"))
        if not rows or not cursor:
            break
    return out


def to_call_record(call: Optional[dict], messages: List[dict], *, call_id: str,
                   audio_path: Optional[str] = None) -> dict:
    """Map a call object (may be ``None``) and its messages to a call record."""
    from . import capture as _cap
    from .integrations.call_record import build_call_record, iso_utc

    call = call if isinstance(call, dict) else {}
    segments: List[Dict[str, Any]] = []
    tools: List[Dict[str, Any]] = []
    for msg in messages:
        role = _role(msg.get("role"))
        span = msg.get("timespan") if isinstance(msg.get("timespan"), dict) else {}
        start, end = _seconds(span.get("start")), _seconds(span.get("end"))
        if role == "TOOL_CALL":
            name = msg.get("toolName")
            if isinstance(name, str) and name.strip():
                inv = msg.get("invocationId")
                tools.append({"name": name.strip(), "t_sec": start,
                              "id": inv if isinstance(inv, str) and inv else None})
            continue
        text = msg.get("text")
        if role not in _ROLE_MAP or not isinstance(text, str) or not text.strip():
            continue
        segments.append({"role": _ROLE_MAP[role], "text": text.strip(),
                         "start": start, "end": end})
    created = _cap._as_epoch(call.get("joined") or call.get("created"))
    ended = _cap._as_epoch(call.get("ended"))
    duration = round(ended - created, 3) if created is not None and ended is not None \
        and ended >= created else None

    def _s(key: str) -> Optional[str]:
        v = call.get(key)
        return v.strip() if isinstance(v, str) and v.strip() else None

    return build_call_record(
        stack=STACK, call_id=str(call_id), authority="provider_reported",
        agent_id=_s("agentId"), status=_s("endReason"),
        started_at=iso_utc(created), duration_sec=duration,
        audio_path=audio_path, audio_channels="mono",
        segments=segments, tool_calls=tools,
        provider={"end_reason": _s("endReason"), "short_summary": _s("shortSummary")},
    )


def call_record(ident: str, creds: dict, audio_path: Optional[str]) -> dict:
    return to_call_record(fetch_call(ident, creds), fetch_messages(ident, creds),
                          call_id=ident, audio_path=audio_path)
