"""Dialogflow CX / Conversational Agents (Google's customer engagement agents):
list conversations, write each one's turns as a ``hotato.call-record.v1``
record, and download its exported call audio from Cloud Storage.

API basis (Dialogflow CX v3beta1 and Cloud Storage JSON API references, read
for this build):

  * ``GET https://dialogflow.googleapis.com/v3beta1/{agent}/conversations``
    (``pageSize`` up to 1000, ``pageToken``, ``filter`` on ``create_time``)
    returns ``{conversations: [...], nextPageToken}``, newest first; a
    conversation has ``name``, ``type`` (``AUDIO``, ``TEXT``), ``startTime``,
    ``duration``, ``languageCode``;
  * ``GET .../v3beta1/{name}`` adds ``interactions[]`` with
    ``requestUtterances``, ``responseUtterances`` and ``createTime``;
  * telephony audio is exported to the agent's ``gcsBucket`` under
    ``audioExportPattern`` (for example
    ``{conversation}/recording_{timestamp}.mulaw``) in ``MULAW`` (G.711
    u-law, 8 kHz), ``MP3`` or ``OGG``;
  * ``GET https://storage.googleapis.com/storage/v1/b/{bucket}/o``
    (``prefix``, ``pageToken``) lists ``items[]`` (``name``) and
    ``.../o/{object}?alt=media`` returns an object's bytes.

Credentials: an OAuth 2.0 access token (``GOOGLE_OAUTH_ACCESS_TOKEN``, e.g.
from ``gcloud auth print-access-token``; it expires after about an hour), the
agent's full resource name (``DIALOGFLOW_AGENT``,
``projects/P/locations/L/agents/A``), and for audio the export bucket
(``DIALOGFLOW_AUDIO_BUCKET``). Audio is looked up by the object-name prefix
``<conversation id>/``, the shape of the documented pattern example; set
``DIALOGFLOW_AUDIO_PREFIX`` when your pattern puts something before it. A
raw ``.mulaw`` export is decoded to a 16-bit WAV. The export's channel layout
is not documented, so it is scored as one mixed channel (``--allow-mono``).
Agents in a regional location are reached on ``<location>-dialogflow.googleapis.com``.
"""

from __future__ import annotations

import array
import os
import re
import sys
import wave
from typing import Any, Dict, List, Optional
from urllib.parse import quote, urlencode

STACK = "dialogflow-cx"
_AGENT = re.compile(r"^projects/[A-Za-z0-9._-]+/locations/([a-z0-9-]+)/agents/[A-Za-z0-9._-]+$")
_BUCKET = re.compile(r"^[a-z0-9][a-z0-9._-]{1,220}[a-z0-9]$")
_GCS = "https://storage.googleapis.com/storage/v1"


def agent_name(creds: dict) -> str:
    agent = str(creds.get("agent") or "").strip().strip("/")
    if not _AGENT.match(agent):
        raise ValueError(
            "dialogflow-cx needs the agent's resource name "
            "(projects/P/locations/L/agents/A) in DIALOGFLOW_AGENT; set it or run "
            "`hotato connect dialogflow-cx`.")
    return agent


def api_base(creds: dict) -> str:
    loc = _AGENT.match(agent_name(creds)).group(1)
    host = "dialogflow.googleapis.com" if loc == "global" else f"{loc}-dialogflow.googleapis.com"
    return f"https://{host}/v3beta1"


def _headers(creds: dict) -> dict:
    return {"Authorization": f"Bearer {creds['access_token']}", "Accept": "application/json"}


def _conv_id(name: str) -> str:
    return name.rsplit("/", 1)[-1]


def _next_page(data: Any, seen: set) -> Optional[str]:
    # Both Google APIs may return an empty page with a valid continuation.
    token = data.get("nextPageToken") if isinstance(data, dict) else None
    if not isinstance(token, str) or not token:
        return None
    if token in seen:
        raise ValueError("Dialogflow CX: repeated page token; listing incomplete. "
                         "Retry with a narrower window or audio prefix.")
    seen.add(token)
    return token


def list_calls(creds: dict, since: Optional[float], limit: int) -> List[Dict[str, Any]]:
    from . import capture as _cap

    base = api_base(creds)
    by_id: Dict[str, Dict[str, Any]] = {}
    token = None
    seen = set()
    for _ in range(100):  # hard bound on pages
        params = {"pageSize": str(max(1, min(int(limit) - len(by_id), 1000)))}
        if since is not None:
            params["filter"] = f'create_time >= "{_cap._iso(since)}"'
        if token:
            params["pageToken"] = token
        data = _cap._http_get_json(f"{base}/{agent_name(creds)}/conversations?{urlencode(params)}",
                                   headers=_headers(creds))
        rows = data.get("conversations") if isinstance(data, dict) else None
        if rows is None and isinstance(data, dict):
            rows = []
        if not isinstance(rows, list):
            raise _cap._bad_payload(STACK, "conversations[] array")
        for c in rows:
            if isinstance(c, dict) and isinstance(c.get("name"), str) and c["name"]:
                ident = _conv_id(c["name"])
                created = _cap._as_epoch(c.get("startTime"))
                by_id.setdefault(ident, {"id": ident, "created": created})
        if len(by_id) >= limit:
            break
        token = _next_page(data, seen)
        if not token:
            break
    else:
        raise ValueError("Dialogflow CX listing exceeded 100 pages; narrow the time window.")
    return list(by_id.values())


def _ulaw_to_pcm16(raw: bytes) -> bytes:
    """G.711 u-law bytes -> 16-bit little-endian PCM (the ITU decode)."""
    out = array.array("h")
    for b in raw:
        u = ~b & 0xFF
        sign, exponent, mantissa = u & 0x80, (u >> 4) & 0x07, u & 0x0F
        sample = (((mantissa << 3) + 0x84) << exponent) - 0x84
        out.append(-sample if sign else sample)
    if sys.byteorder == "big":
        out.byteswap()
    return out.tobytes()


def _audio_object(ident: str, creds: dict) -> str:
    from . import capture as _cap

    bucket = str(creds.get("audio_bucket") or "").strip()
    if not _BUCKET.match(bucket):
        raise ValueError(
            "dialogflow-cx audio is read from the agent's audio export bucket: set "
            "DIALOGFLOW_AUDIO_BUCKET (the gcsBucket of its audio export settings) or "
            "run `hotato connect dialogflow-cx`.")
    prefix = str(creds.get("audio_prefix") or "") + f"{ident}/"
    params = {"prefix": prefix, "maxResults": "50"}
    seen = set()
    for _ in range(100):
        data = _cap._http_get_json(
            f"{_GCS}/b/{bucket}/o?{urlencode(params)}", headers=_headers(creds))
        items = data.get("items") if isinstance(data, dict) else None
        names = sorted(i["name"] for i in (items if isinstance(items, list) else [])
                       if isinstance(i, dict) and isinstance(i.get("name"), str))
        audio = [n for n in names if n.lower().endswith((".mulaw", ".mp3", ".wav"))]
        if audio:
            return audio[0]
        token = _next_page(data, seen)
        if not token:
            break
        params["pageToken"] = token
    else:
        raise ValueError("GCS listing exceeded 100 pages; narrow DIALOGFLOW_AUDIO_PREFIX.")
    raise ValueError(
        f"no exported audio under gs://{bucket}/{prefix} (looked for .mulaw, "
        ".mp3 or .wav; OGG exports cannot be scored). Check the agent's audio "
        "export settings, or set DIALOGFLOW_AUDIO_PREFIX.")


def fetch(ident: str, creds: dict, out_path: Optional[str] = None, *,
          allow_mono: bool = False, timeout: int = 60) -> str:
    from . import capture as _cap

    obj = _audio_object(ident, creds)
    bucket = str(creds["audio_bucket"]).strip()
    url = f"{_GCS}/b/{bucket}/o/{quote(obj, safe='')}?alt=media"
    dest = _cap._out_wav(out_path, "hotato-dialogflow-cx-")
    if obj.lower().endswith(".mulaw"):
        raw = _cap._http_get(url, headers=_headers(creds), timeout=max(timeout, 120),
                             max_bytes=_cap._HTTP_RECORDING_RESPONSE_MAX_BYTES)
        tmp = dest + ".part"
        try:
            with wave.open(tmp, "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(8000)
                w.writeframes(_ulaw_to_pcm16(raw))
            os.replace(tmp, dest)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        return dest
    path = _cap._download(url, dest, headers=_headers(creds), timeout=max(timeout, 120))
    return _cap._name_by_content(path)


def _utterances(value: Any) -> Optional[str]:
    return value.strip() if isinstance(value, str) and value.strip() else None


def to_call_record(conv: dict, *, audio_path: Optional[str] = None) -> dict:
    from . import capture as _cap
    from .integrations.call_record import build_call_record, iso_utc

    name = conv.get("name") if isinstance(conv, dict) else None
    if not isinstance(name, str) or not name:
        raise ValueError("a Dialogflow CX conversation carries a name; this one does not")
    start = _cap._as_epoch(conv.get("startTime"))
    segments: List[Dict[str, Any]] = []
    inter = conv.get("interactions")
    rows = [i for i in (inter if isinstance(inter, list) else []) if isinstance(i, dict)]
    rows.sort(key=lambda i: _cap._as_epoch(i.get("createTime")) or 0.0)
    for i in rows:
        t = _cap._as_epoch(i.get("createTime"))
        rel = round(t - start, 3) if t is not None and start is not None and t >= start else None
        for role, key in (("caller", "requestUtterances"), ("agent", "responseUtterances")):
            text = _utterances(i.get(key))
            if text:
                segments.append({"role": role, "text": text, "start": rel, "end": None})
    dur = conv.get("duration")
    duration = None
    if isinstance(dur, str) and dur.endswith("s"):
        try:
            duration = float(dur[:-1])
        except ValueError:
            duration = None

    def _s(k: str) -> Optional[str]:
        v = conv.get(k)
        return v.strip() if isinstance(v, str) and v.strip() else None

    return build_call_record(
        stack=STACK, call_id=_conv_id(name), authority="provider_reported",
        started_at=iso_utc(start), duration_sec=duration,
        audio_path=audio_path, audio_channels="mono", segments=segments,
        provider={"type": _s("type"), "language_code": _s("languageCode")},
    )


def call_record(ident: str, creds: dict, audio_path: Optional[str]) -> dict:
    from . import capture as _cap

    doc = _cap._http_get_json(
        f"{api_base(creds)}/{agent_name(creds)}/conversations/{quote(str(ident), safe='')}",
        headers=_headers(creds))
    return to_call_record(_cap._require_json_object(doc, f"Dialogflow CX conversation {ident!r}"),
                          audio_path=audio_path)
