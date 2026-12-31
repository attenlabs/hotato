"""Vocode (hosted API): list calls, download each call's recording, write its
transcript as a ``hotato.call-record.v1`` record.

API basis (Vocode hosted API reference, read for this build):

  * ``Authorization: Bearer <VOCODE_API_KEY>`` on every request to
    ``https://api.vocode.dev``;
  * ``GET /v1/calls/list`` (params ``page``, ``size``) returns ``{items,
    page, size, has_more, total}``; an item has ``id``, ``status``
    (``not_started``, ``in_progress``, ``error``, ``ended``),
    ``recording_available``, ``transcript``, ``start_time``, ``end_time``;
  * ``GET /v1/calls?id=<id>`` returns one call (same fields);
  * ``GET /v1/calls/recording?id=<id>`` returns the recording as
    ``audio/mpeg`` bytes.

The transcript is one plain string with no per-turn roles or times, so the
call record carries it as a single segment whose ``role`` and times are
``null``. The recording's channel layout is not documented: hotato treats it
as one mixed channel (``--allow-mono``, indicative timing). It is saved as
``.mp3`` and read through ffmpeg.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional
from urllib.parse import urlencode

STACK = "vocode"
BASE_URL = "https://api.vocode.dev"


def _headers(creds: dict) -> dict:
    return {"Authorization": f"Bearer {creds['api_key']}", "Accept": "application/json"}


def list_calls(creds: dict, since: Optional[float], limit: int) -> List[Dict[str, Any]]:
    from . import capture as _cap

    by_id: Dict[str, Dict[str, Any]] = {}
    page = 1
    # One page size for every page: `page` counts in pages of this size, so a
    # smaller last page would re-read rows already listed.
    size = max(1, min(int(limit), 100))
    for _ in range(100):  # hard bound on pages
        data = _cap._http_get_json(
            f"{BASE_URL}/v1/calls/list?{urlencode({'page': str(page), 'size': str(size)})}",
            headers=_headers(creds))
        rows = data.get("items") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise _cap._bad_payload(STACK, "items[] array of calls")
        for c in rows:
            if isinstance(c, dict) and c.get("id"):
                ident = str(c["id"])
                created = _cap._as_epoch(c.get("start_time"))
                by_id.setdefault(ident, {"id": ident, "created": created})
        if len(by_id) >= limit or not rows or not data.get("has_more"):
            break
        page += 1
    else:
        _cap._page_limit_note(STACK, 100, len(by_id))
    return list(by_id.values())[: int(limit)]


def fetch(ident: str, creds: dict, out_path: Optional[str] = None, *,
          allow_mono: bool = False, base_url: str = BASE_URL, timeout: int = 60) -> str:
    from . import capture as _cap

    dest = _cap._out_wav(out_path, "hotato-vocode-")
    path = _cap._download(
        f"{base_url.rstrip('/')}/v1/calls/recording?{urlencode({'id': str(ident)})}",
        dest, headers={"Authorization": f"Bearer {creds['api_key']}"},
        timeout=max(timeout, 120))
    return _cap._name_by_content(path)


def to_call_record(call: dict, *, audio_path: Optional[str] = None) -> dict:
    from . import capture as _cap
    from .integrations.call_record import build_call_record, iso_utc

    if not isinstance(call, dict) or not call.get("id"):
        raise ValueError("a Vocode call document carries an id; this one does not")

    def _s(key: str) -> Optional[str]:
        v = call.get(key)
        return v.strip() if isinstance(v, str) and v.strip() else None

    start, end = _cap._as_epoch(call.get("start_time")), _cap._as_epoch(call.get("end_time"))
    duration = round(end - start, 3) if start is not None and end is not None \
        and end >= start else None
    text = _s("transcript")
    segments = [{"role": None, "text": text, "start": None, "end": None}] if text else []
    return build_call_record(
        stack=STACK, call_id=str(call["id"]), authority="provider_reported",
        status=_s("status"), started_at=iso_utc(start), duration_sec=duration,
        audio_path=audio_path, audio_channels="mono", segments=segments,
        provider={"stage": _s("stage"), "stage_outcome": _s("stage_outcome")},
    )


def call_record(ident: str, creds: dict, audio_path: Optional[str]) -> dict:
    from . import capture as _cap

    doc = _cap._http_get_json(f"{BASE_URL}/v1/calls?{urlencode({'id': str(ident)})}",
                              headers=_headers(creds))
    return to_call_record(_cap._require_json_object(doc, f"Vocode call {ident!r}"),
                          audio_path=audio_path)
