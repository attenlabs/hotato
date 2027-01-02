"""Daily (and Pipecat Cloud, whose bot sessions record in Daily rooms): list
recordings, download each one, write the room's transcript as a
``hotato.call-record.v1`` record.

API basis (Daily REST API reference, read for this build), all on
``https://api.daily.co/v1`` with ``Authorization: Bearer <DAILY_API_KEY>``:

  * ``GET /recordings`` (``limit``, ``starting_after``) returns
    ``{total_count, data: [{id, start_ts, status, mtgSessionId, ...}]}``;
  * ``GET /recordings/{id}`` adds ``room_name``, ``duration`` and ``tracks``
    (present for raw-tracks recordings only);
  * ``GET /recordings/{id}/access-link`` returns ``{download_link, expires}``,
    a pre-signed URL (fetched without the key);
  * ``GET /transcript`` (``mtgSessionId``) returns ``{data: [{transcriptId,
    status, isVttAvailable, ...}]}``; ``GET /transcript/{id}/access-link``
    returns the WebVTT file's link (``link``; the reference's example names it
    ``download_link``, so both are read).

A cloud recording is an MP4 (``cloud-audio-only``: M4A) of the mixed room
audio. Its channel layout is not documented, so hotato treats it as one mixed
channel (``--allow-mono``, indicative timing); the file is saved as ``.m4a``
and read through ffmpeg. A raw-tracks recording (one file per participant
track) is refused with the reason: download its tracks, export a two-channel
WAV with the caller on the left and the agent on the right, then run
``hotato check call.wav``. Transcript cues
carry times but not a caller/agent role, so ``role`` stays ``null``.
"""

from __future__ import annotations

import os
import re
from typing import Any, Dict, List, Optional
from urllib.parse import quote, urlencode

STACK = "daily"
BASE_URL = "https://api.daily.co/v1"
_MAX_VTT_BYTES = 8 * 1024 * 1024
_CUE_TIME = re.compile(
    r"^\s*((?:\d+:)?\d{1,2}:\d{2}[.,]\d{1,3})\s+-->\s+((?:\d+:)?\d{1,2}:\d{2}[.,]\d{1,3})")
_VOICE_TAG = re.compile(r"<v(?:\.[^ >]*)?(?:\s+[^>]*)?>")
_TAG = re.compile(r"</?[^>]+>")


def _headers(creds: dict) -> dict:
    return {"Authorization": f"Bearer {creds['api_key']}", "Accept": "application/json"}


def list_calls(creds: dict, since: Optional[float], limit: int) -> List[Dict[str, Any]]:
    from . import capture as _cap

    by_id: Dict[str, Dict[str, Any]] = {}
    after = None
    for _ in range(100):  # hard bound on pages
        size = max(1, min(int(limit) - len(by_id), 100))
        params = {"limit": str(size)}
        if after:
            params["starting_after"] = after
        data = _cap._http_get_json(f"{BASE_URL}/recordings?{urlencode(params)}",
                                   headers=_headers(creds))
        rows = data.get("data") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise _cap._bad_payload(STACK, "data[] array of recordings")
        oldest = None
        for r in rows:
            if isinstance(r, dict) and r.get("id"):
                item = {"id": str(r["id"]), "created": _cap._as_epoch(r.get("start_ts"))}
                if isinstance(r.get("room_name"), str) and r["room_name"]:
                    item["agent_id"] = r["room_name"]
                by_id.setdefault(item["id"], item)
                after = str(r["id"])
                oldest = item["created"]
        total = data.get("total_count")
        if len(by_id) >= limit or not rows:
            break
        if isinstance(total, int) and not isinstance(total, bool):
            if len(by_id) >= total:
                break
        elif len(rows) < size:
            break
        if since is not None and oldest is not None and oldest < since:
            break
    else:
        _cap._page_limit_note(STACK, 100, len(by_id))
    return list(by_id.values())


def _recording(ident: str, creds: dict) -> dict:
    from . import capture as _cap

    doc = _cap._http_get_json(f"{BASE_URL}/recordings/{quote(str(ident), safe='')}",
                              headers=_headers(creds))
    return _cap._require_json_object(doc, f"Daily recording {ident!r}")


def _name_container(path: str) -> str:
    """An MP4/M4A container (``ftyp`` box at byte 4) saved as ``.wav`` is renamed
    ``.m4a`` so the ffmpeg path reads it; MP3 bytes become ``.mp3``."""
    from . import capture as _cap

    try:
        # open-ok: tool-controlled path (the file _download just wrote)
        with open(path, "rb") as fh:
            head = fh.read(12)
    except OSError:
        return path
    if head[4:8] != b"ftyp":
        return _cap._name_by_content(path)
    root, _ext = os.path.splitext(path)
    if root.endswith(".captured"):
        root = root[: -len(".captured")]
    new_path = root + ".m4a"
    os.replace(path, new_path)
    return new_path


def fetch(ident: str, creds: dict, out_path: Optional[str] = None, *,
          allow_mono: bool = False, timeout: int = 60) -> str:
    from . import capture as _cap

    rec = _recording(ident, creds)
    if isinstance(rec.get("tracks"), list) and rec["tracks"]:
        raise ValueError(
            f"Daily recording {ident!r} is a raw-tracks recording (one file per "
            "participant track). Export a two-channel WAV with the caller "
            "on the left and agent on the right, then run `hotato check call.wav`.")
    link = _cap._http_get_json(
        f"{BASE_URL}/recordings/{quote(str(ident), safe='')}/access-link",
        headers=_headers(creds))
    link = _cap._require_json_object(link, f"Daily recording {ident!r} access link")
    url = _cap._require_url_str(link.get("download_link"), "Daily download_link")
    dest = _cap._out_wav(out_path, "hotato-daily-")
    path = _cap._download(url, dest, headers=_cap._auth_headers_for(url, BASE_URL, _headers(creds)),
                          timeout=max(timeout, 120))
    return _name_container(path)


def _vtt_seconds(stamp: str) -> float:
    parts = stamp.replace(",", ".").split(":")
    secs = 0.0
    for p in parts:
        secs = secs * 60 + float(p)
    return round(secs, 3)


def parse_vtt(text: str) -> List[Dict[str, Any]]:
    """WebVTT cues -> ``[{role: None, text, start, end}]``. Voice and styling tags
    are stripped; cues with no text are skipped."""
    out: List[Dict[str, Any]] = []
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    i = 0
    while i < len(lines):
        m = _CUE_TIME.match(lines[i])
        i += 1
        if not m:
            continue
        body = []
        while i < len(lines) and lines[i].strip():
            body.append(lines[i].strip())
            i += 1
        cue = " ".join(_TAG.sub("", _VOICE_TAG.sub("", b)) for b in body).strip()
        if cue:
            out.append({"role": None, "text": cue,
                        "start": _vtt_seconds(m.group(1)), "end": _vtt_seconds(m.group(2))})
    return out


def _transcript_segments(session_id: str, creds: dict) -> List[Dict[str, Any]]:
    from . import capture as _cap

    data = _cap._http_get_json(f"{BASE_URL}/transcript?{urlencode({'mtgSessionId': session_id})}",
                               headers=_headers(creds))
    rows = data.get("data") if isinstance(data, dict) else None
    for t in rows if isinstance(rows, list) else []:
        if not isinstance(t, dict) or not t.get("transcriptId"):
            continue
        if t.get("status") != "t_finished" or t.get("isVttAvailable") is False:
            continue
        link = _cap._http_get_json(
            f"{BASE_URL}/transcript/{quote(str(t['transcriptId']), safe='')}/access-link",
            headers=_headers(creds))
        link = link if isinstance(link, dict) else {}
        url = _cap._require_url_str(link.get("link") or link.get("download_link"),
                                    "Daily transcript link")
        _cap._validate_download_url(url)
        raw = _cap._http_get(url, headers=_cap._auth_headers_for(url, BASE_URL, _headers(creds)),
                             max_bytes=_MAX_VTT_BYTES)
        return parse_vtt(raw.decode("utf-8", "replace"))
    return []


def to_call_record(rec: dict, segments: List[Dict[str, Any]], *,
                   audio_path: Optional[str] = None) -> dict:
    from . import capture as _cap
    from .integrations.call_record import build_call_record, iso_utc, number

    if not isinstance(rec, dict) or not rec.get("id"):
        raise ValueError("a Daily recording document carries an id; this one does not")

    def _s(key: str) -> Optional[str]:
        v = rec.get(key)
        return v.strip() if isinstance(v, str) and v.strip() else None

    return build_call_record(
        stack=STACK, call_id=str(rec["id"]), authority="provider_reported",
        agent_id=_s("room_name"), status=_s("status"),
        started_at=iso_utc(_cap._as_epoch(rec.get("start_ts"))),
        duration_sec=number(rec.get("duration")),
        audio_path=audio_path, audio_channels="mono", segments=segments,
        provider={"room_name": _s("room_name"), "mtg_session_id": _s("mtgSessionId")},
    )


def call_record(ident: str, creds: dict, audio_path: Optional[str]) -> dict:
    rec = _recording(ident, creds)
    sid = rec.get("mtgSessionId")
    segments = _transcript_segments(sid, creds) if isinstance(sid, str) and sid else []
    return to_call_record(rec, segments, audio_path=audio_path)
