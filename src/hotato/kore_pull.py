"""Kore.ai Agent Platform: list voice sessions, download each session's call
recording, write its transcript as a ``hotato.call-record.v1`` record.

API basis (Kore.ai Agent Platform API reference, read for this build), every
request with the project API key in the ``x-api-key`` header (never
``Authorization``) on ``https://agents.kore.ai`` (override with
``KORE_BASE_URL``):

  * ``GET /api/public/analytics/projects/{projectId}/conversation-history``
    (``fromDate``, ``toDate``, ``channel``, ``limit``, ``cursor``,
    ``direction``) returns ``{messages: [{sessionId, channel, createdAt,
    ...}], hasMore, nextCursor}``; needs ``analytics:read``;
  * ``GET /api/public/analytics/projects/{projectId}/sessions/{sessionId}/
    transcript`` (``limit``, ``cursor``) returns ``{data: {turns: [{role,
    timestamp, content}], nextCursor, hasMore}}``; needs ``session:read``;
  * ``GET /api/public/recordings/projects/{projectId}/sessions/{sessionId}/
    recordings`` returns ``{data: {recordings: [{files: [{recordingId,
    channel, url, availability, ...}]}]}}``; ``channel`` is ``caller``,
    ``agent``, ``mixed`` or ``null``; needs ``recordings.read``. The file
    ``url`` carries its own media token and is fetched without the key.

hotato downloads the ``mixed`` file (else a file whose ``channel`` is not
``caller`` or ``agent``) and scores it as one mixed channel
(``--allow-mono``); the media format and channel count of the files are not
documented, so the bytes are named by content (WAV, MP3, or kept as fetched). Sessions are listed from the conversation history (one row
per message), deduplicated by ``sessionId``.
"""

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional
from urllib.parse import quote, urlencode, urljoin, urlparse

from . import errors as _errors

STACK = "kore"
BASE_URL = "https://agents.kore.ai"
_DEFAULT_WINDOW_SEC = 7 * 86400
_ROLE_MAP = {"user": "caller", "caller": "caller", "customer": "caller",
             "assistant": "agent", "agent": "agent", "bot": "agent"}


def _base(creds: dict) -> str:
    raw = (creds.get("base_url") or BASE_URL).strip().rstrip("/")
    _errors.check_key_address(raw)
    p = urlparse(raw)
    if p.scheme != "https" or not p.hostname or (p.path or "") not in ("", "/"):
        raise ValueError(f"{raw!r} is not an https Kore.ai host; set KORE_BASE_URL "
                         "to your platform's https host or run `hotato connect kore`.")
    return f"https://{p.netloc}"


def _headers(creds: dict) -> dict:
    return {"x-api-key": creds["api_key"], "Accept": "application/json"}


def _project(creds: dict) -> str:
    pid = str(creds.get("project_id") or "").strip()
    if not pid:
        raise ValueError("kore needs the project id (KORE_PROJECT_ID); set it or run "
                         "`hotato connect kore`.")
    return quote(pid, safe="")


def list_calls(creds: dict, since: Optional[float], limit: int) -> List[Dict[str, Any]]:
    from . import capture as _cap

    base, proj = _base(creds), _project(creds)
    end = time.time()
    start = since if since is not None else end - _DEFAULT_WINDOW_SEC
    seen: Dict[str, Dict[str, Any]] = {}
    cursor = None
    for _ in range(100):  # hard bound on pages
        params = {"fromDate": _cap._iso(start), "toDate": _cap._iso(end),
                  "channel": "voice", "limit": "1000", "direction": "desc"}
        if cursor:
            params["cursor"] = cursor
        data = _cap._http_get_json(
            f"{base}/api/public/analytics/projects/{proj}/conversation-history?"
            + urlencode(params), headers=_headers(creds))
        rows = data.get("messages") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise _cap._bad_payload(STACK, "messages[] array")
        for m in rows:
            if not isinstance(m, dict) or not m.get("sessionId"):
                continue
            sid = str(m["sessionId"])
            t = _cap._as_epoch(m.get("createdAt") or m.get("timestamp"))
            item = seen.get(sid)
            if item is None:
                if len(seen) >= limit:
                    continue
                seen[sid] = {"id": sid, "created": t}
            elif t is not None and (item["created"] is None or t < item["created"]):
                item["created"] = t
        nxt = data.get("nextCursor")
        cursor = nxt if isinstance(nxt, str) and nxt else None
        if len(seen) >= limit or not rows or not data.get("hasMore") or not cursor:
            break
    else:
        _cap._page_limit_note(STACK, 100, len(seen))
    return list(seen.values())


def pick_file(doc: Any) -> dict:
    """The session's ``mixed`` recording file (else the first one not named as
    the ``caller`` or ``agent`` track)."""
    data = doc.get("data") if isinstance(doc, dict) else None
    recs = data.get("recordings") if isinstance(data, dict) else None
    files = [f for r in (recs if isinstance(recs, list) else []) if isinstance(r, dict)
             for f in (r.get("files") if isinstance(r.get("files"), list) else [])
             if isinstance(f, dict) and isinstance(f.get("url"), str) and f["url"]]
    if not files:
        raise ValueError("the session has no downloadable recording file "
                         "(data.recordings[].files[].url is empty)")
    for f in files:
        if str(f.get("channel")).strip().lower() == "mixed":
            return f
    # A file the platform did not name is not known to be one party's track:
    # it is still taken, as in 2.11.1. Only named tracks stop.
    for f in files:
        if str(f.get("channel")).strip().lower() not in ("caller", "agent"):
            return f
    raise ValueError(
        "No mixed Kore.ai recording is available. A single participant track "
        "is not a conversation. Export a mixed file or combine the aligned "
        "caller and agent tracks into a two-channel WAV.")


def fetch(ident: str, creds: dict, out_path: Optional[str] = None, *,
          allow_mono: bool = False, timeout: int = 60) -> str:
    from . import capture as _cap

    base, proj = _base(creds), _project(creds)
    doc = _cap._http_get_json(
        f"{base}/api/public/recordings/projects/{proj}/sessions/"
        f"{quote(str(ident), safe='')}/recordings", headers=_headers(creds), timeout=timeout)
    url = urljoin(base + "/", _cap._require_url_str(pick_file(doc)["url"], "Kore.ai file url"))
    dest = _cap._out_wav(out_path, "hotato-kore-")
    path = _cap._download(url, dest, headers=None, timeout=max(timeout, 120))
    return _cap._name_by_content(path)


def to_call_record(ident: str, turns: List[dict], *, audio_path: Optional[str] = None) -> dict:
    from . import capture as _cap
    from .integrations.call_record import build_call_record, iso_utc

    times = [_cap._as_epoch(t.get("timestamp")) for t in turns]
    known = [t for t in times if t is not None]
    t0 = min(known) if known else None
    segments = []
    for turn, t in zip(turns, times):
        text = turn.get("content")
        role = _ROLE_MAP.get(str(turn.get("role") or "").strip().lower())
        if not role or not isinstance(text, str) or not text.strip():
            continue
        segments.append({"role": role, "text": text.strip(),
                         "start": round(t - t0, 3) if t is not None and t0 is not None else None,
                         "end": None})
    return build_call_record(
        stack=STACK, call_id=str(ident), authority="provider_reported",
        started_at=iso_utc(t0), audio_path=audio_path, audio_channels="mono",
        segments=segments)


def call_record(ident: str, creds: dict, audio_path: Optional[str]) -> dict:
    from . import capture as _cap

    base, proj = _base(creds), _project(creds)
    turns: List[dict] = []
    cursor = None
    for _ in range(50):
        params = {"limit": "200"}
        if cursor:
            params["cursor"] = cursor
        doc = _cap._http_get_json(
            f"{base}/api/public/analytics/projects/{proj}/sessions/"
            f"{quote(str(ident), safe='')}/transcript?{urlencode(params)}",
            headers=_headers(creds))
        data = doc.get("data") if isinstance(doc, dict) else None
        rows = data.get("turns") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise _cap._bad_payload(STACK, "data.turns[] array")
        turns.extend(r for r in rows if isinstance(r, dict))
        nxt = data.get("nextCursor")
        cursor = nxt if isinstance(nxt, str) and nxt else None
        if not rows or not data.get("hasMore") or not cursor:
            break
    return to_call_record(ident, turns, audio_path=audio_path)
