"""Genesys Cloud: list conversations and download each one's call recording.

API basis (Genesys Cloud Platform API, as published in its generated
``platform-client-sdk-python`` reference, read for this build):

  * OAuth client credentials: ``POST https://login.<region>/oauth/token`` with
    ``Authorization: Basic base64(client_id:client_secret)`` and the form body
    ``grant_type=client_credentials`` returns ``access_token``; the login host
    is the API host with ``api.`` replaced by ``login.``;
  * ``POST /api/v2/analytics/conversations/details/query`` with ``interval``
    (``start/end``, ISO 8601), ``order``, ``orderBy`` (``conversationStart``)
    and ``paging`` ``{pageSize, pageNumber}`` returns ``conversations[]`` with
    ``conversationId``, ``conversationStart``, ``conversationEnd``;
  * ``GET /api/v2/conversations/{conversationId}/recordings`` (``formatId``:
    ``WAV``; ``maxWaitMs``: how long to wait for the recording to be ready)
    returns a list of recordings with ``id``, ``media``, ``fileState`` and
    ``mediaUris``, a map of ``{mediaUri}`` results.

Region: set ``GENESYS_API_HOST`` (``--base-url`` on ``connect`` and ``pull``) to your org's API host, for
example ``https://api.mypurecloud.ie``; the default is
``https://api.mypurecloud.com``. Only ``api.`` hosts under Genesys Cloud's
own domains are accepted, so a stored secret is never sent elsewhere.

The recording's channel layout is not documented, so hotato treats it as one
mixed channel (``--allow-mono``, indicative timing). The transcript endpoint
(``.../communications/{id}/transcripturl``) returns a link to a JSON file
whose shape is not documented publicly, so no transcript record is written.
"""

from __future__ import annotations

import base64
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, urlencode, urlparse

from . import errors as _errors

STACK = "genesys"
DEFAULT_API_HOST = "https://api.mypurecloud.com"
_DOMAINS = ("mypurecloud.com", "mypurecloud.ie", "mypurecloud.de", "mypurecloud.jp",
            "mypurecloud.com.au", "pure.cloud")
_DEFAULT_WINDOW_SEC = 7 * 86400
_TOKENS: Dict[Tuple[str, str, str], Tuple[str, float]] = {}


def api_host(creds: dict) -> str:
    """The validated API origin (``https://api.<region domain>``)."""
    raw = (creds.get("base_url") or DEFAULT_API_HOST).strip().rstrip("/")
    _errors.check_key_address(raw)
    if "://" not in raw:
        raw = "https://" + raw
    p = urlparse(raw)
    host = (p.hostname or "").lower()
    if p.scheme != "https" or not host.startswith("api.") or p.port not in (None, 443) \
            or not any(host.endswith("." + d) for d in _DOMAINS) or (p.path or "/") != "/":
        raise ValueError(
            f"{raw!r} is not a Genesys Cloud API host; set GENESYS_API_HOST (or "
            "--base-url) to your org's https://api.<region> host, e.g. "
            "https://api.mypurecloud.ie, then run `hotato connect genesys`.")
    return f"https://{host}"


def _token(creds: dict) -> str:
    import hashlib

    from . import capture as _cap

    host = api_host(creds)
    # The secret's digest is part of the key, so a changed secret gets a new token.
    key = (host, str(creds["client_id"]),
           hashlib.sha256(str(creds["client_secret"]).encode()).hexdigest())
    cached = _TOKENS.get(key)
    if cached and cached[1] > time.time() + 30:
        return cached[0]
    basic = base64.b64encode(f"{creds['client_id']}:{creds['client_secret']}".encode()).decode()
    login = host.replace("https://api.", "https://login.", 1)
    doc = _cap._http_post_form(f"{login}/oauth/token", {"grant_type": "client_credentials"},
                               headers={"Authorization": f"Basic {basic}",
                                        "Accept": "application/json"})
    doc = _cap._require_json_object(doc, "Genesys Cloud token response")
    tok = doc.get("access_token")
    if not isinstance(tok, str) or not tok:
        raise ValueError("Genesys Cloud token response carried no access_token; "
                         "check GENESYS_CLIENT_ID / GENESYS_CLIENT_SECRET or run "
                         "`hotato connect genesys`.")
    ttl = doc.get("expires_in")
    ttl = float(ttl) if isinstance(ttl, (int, float)) and not isinstance(ttl, bool) else 600.0
    _TOKENS[key] = (tok, time.time() + ttl)
    return tok


def _headers(creds: dict) -> dict:
    return {"Authorization": f"Bearer {_token(creds)}", "Accept": "application/json"}


def list_calls(creds: dict, since: Optional[float], limit: int) -> List[Dict[str, Any]]:
    from . import capture as _cap

    host = api_host(creds)
    end = time.time()
    start = since if since is not None else end - _DEFAULT_WINDOW_SEC
    by_id: Dict[str, Dict[str, Any]] = {}
    page = 1
    # One page size for every page: pageNumber counts in pages of this size,
    # so a smaller last page would re-read rows already listed.
    size = max(1, min(int(limit), 100))
    for _ in range(100):  # hard bound on pages
        body = {"interval": f"{_cap._iso(start)}/{_cap._iso(end)}", "order": "desc",
                "orderBy": "conversationStart",
                "paging": {"pageSize": size, "pageNumber": page}}
        data = _cap._http_post_json(f"{host}/api/v2/analytics/conversations/details/query",
                                    body, headers=_headers(creds))
        rows = data.get("conversations") if isinstance(data, dict) else None
        if rows is None and isinstance(data, dict):
            rows = []  # an empty interval answers with no conversations key
        if not isinstance(rows, list):
            raise _cap._bad_payload(STACK, "conversations[] array")
        for c in rows:
            if isinstance(c, dict) and c.get("conversationId"):
                ident = str(c["conversationId"])
                created = _cap._as_epoch(c.get("conversationStart"))
                by_id.setdefault(ident, {"id": ident, "created": created})
        if len(by_id) >= limit or len(rows) < size:
            break
        page += 1
    else:
        _cap._page_limit_note(STACK, 100, len(by_id))
    return list(by_id.values())[: int(limit)]


def pick_media_uri(recordings: Any) -> str:
    """The first downloadable ``mediaUri`` of an audio recording, or a clean
    ValueError naming the recording's ``fileState``."""
    if not isinstance(recordings, list):
        raise ValueError("Genesys Cloud recordings response is not a list")
    states = []
    for rec in recordings:
        if not isinstance(rec, dict):
            continue
        media = rec.get("media")
        if isinstance(media, str) and media.lower() not in ("audio", ""):
            continue
        uris = rec.get("mediaUris")
        if isinstance(uris, dict):
            for k in sorted(uris):
                res = uris[k]
                if isinstance(res, dict) and isinstance(res.get("mediaUri"), str) \
                        and res["mediaUri"]:
                    return res["mediaUri"]
        states.append(str(rec.get("fileState") or "unknown"))
    if states:
        raise ValueError(
            "the conversation's recording has no download link yet (fileState: "
            f"{', '.join(states)}); it is still being prepared. Pull it again later.")
    raise ValueError("the conversation has no audio recording")


def fetch(ident: str, creds: dict, out_path: Optional[str] = None, *,
          allow_mono: bool = False, timeout: int = 60) -> str:
    from . import capture as _cap

    host = api_host(creds)
    recs = _cap._http_get_json(
        f"{host}/api/v2/conversations/{quote(str(ident), safe='')}/recordings?"
        + urlencode({"formatId": "WAV", "maxWaitMs": "10000"}),
        headers=_headers(creds), timeout=max(timeout, 30))
    url = _cap._require_url_str(pick_media_uri(recs), "Genesys Cloud mediaUri")
    dest = _cap._out_wav(out_path, "hotato-genesys-")
    path = _cap._download(url, dest, headers=_cap._auth_headers_for(url, host, _headers(creds)),
                          timeout=max(timeout, 120))
    return _cap._name_by_content(path)
