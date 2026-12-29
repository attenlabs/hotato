"""Plivo: list call recordings and download each one.

API basis (Plivo Recording API reference, read for this build):

  * HTTP Basic auth with the Auth ID and Auth Token on
    ``https://api.plivo.com/v1/Account/{auth_id}/``;
  * ``GET Recording/`` (``limit`` up to 20, ``offset``, ``add_time__gte`` as
    ``YYYY-MM-DD HH:MM:ss`` UTC; without a time filter the last 7 days are
    searched, and a range over 30 days is refused) returns ``{meta: {limit,
    offset, total_count, next}, objects: [...]}``;
  * a recording has ``recording_id``, ``recording_url``, ``recording_format``
    (``wav`` or ``mp3``), ``recording_type``, ``call_uuid``, ``add_time``,
    ``recording_duration_ms``;
  * ``GET Recording/{recording_id}/`` returns one recording.

Plivo records stereo by default (``recordChannelType="stereo"`` on the Record
XML, "each party on separate audio channels"), but which party lands on which
channel is not documented, so hotato treats the file as one mixed channel
(``--allow-mono``, indicative timing). The ``recording_url`` is a media URL on
Plivo's own host; the credential is sent only when it points at the API
origin. The ``since`` window is capped at 30 days to stay inside the API's
range.
"""

from __future__ import annotations

import base64
import time
from typing import Any, Dict, List, Optional
from urllib.parse import quote, urlencode

STACK = "plivo"
BASE_URL = "https://api.plivo.com"
_MAX_WINDOW_SEC = 30 * 86400


def _auth(creds: dict) -> dict:
    tok = base64.b64encode(f"{creds['auth_id']}:{creds['auth_token']}".encode()).decode()
    return {"Authorization": f"Basic {tok}", "Accept": "application/json"}


def _account_url(creds: dict) -> str:
    return f"{BASE_URL}/v1/Account/{quote(str(creds['auth_id']), safe='')}"


def list_calls(creds: dict, since: Optional[float], limit: int) -> List[Dict[str, Any]]:
    from . import capture as _cap

    by_id: Dict[str, Dict[str, Any]] = {}
    offset = 0
    # One page size for every page: with a smaller one, a recording that arrives
    # meanwhile could make each page repeat the last row.
    size = max(1, min(int(limit), 20))
    for _ in range(500):  # hard bound on pages (20 per page)
        params = {"limit": str(size), "offset": str(offset)}
        if since is not None:
            since = max(float(since), time.time() - _MAX_WINDOW_SEC)
            params["add_time__gte"] = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(since))
        data = _cap._http_get_json(f"{_account_url(creds)}/Recording/?{urlencode(params)}",
                                   headers=_auth(creds))
        rows = data.get("objects") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise _cap._bad_payload(STACK, "objects[] array of recordings")
        for r in rows:
            if isinstance(r, dict) and r.get("recording_id"):
                ident = str(r["recording_id"])
                created = _cap._as_epoch(str(r.get("add_time") or "").replace(" ", "T") or None)
                by_id.setdefault(ident, {"id": ident, "created": created})
        meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
        if len(by_id) >= limit or len(rows) < size or not meta.get("next"):
            break
        offset += len(rows)
    else:
        _cap._page_limit_note(STACK, 500, len(by_id))
    return list(by_id.values())


def fetch(ident: str, creds: dict, out_path: Optional[str] = None, *,
          allow_mono: bool = False, timeout: int = 60) -> str:
    from . import capture as _cap

    doc = _cap._http_get_json(
        f"{_account_url(creds)}/Recording/{quote(str(ident), safe='')}/", headers=_auth(creds),
        timeout=timeout)
    rec = _cap._require_json_object(doc, f"Plivo recording {ident!r}")
    url = _cap._require_url_str(rec.get("recording_url"), "Plivo recording_url")
    dest = _cap._out_wav(out_path, "hotato-plivo-")
    path = _cap._download(url, dest, headers=_cap._auth_headers_for(url, BASE_URL, _auth(creds)),
                          timeout=max(timeout, 120))
    return _cap._name_by_content(path)
