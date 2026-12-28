"""Voice-platform connection probes. Fixed hosts only: the URL is never taken
from user input, so a saved key cannot be pointed at an internal address."""

from __future__ import annotations

import base64
import json
import re
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

PROVIDERS = {
    "vapi": "Vapi",
    "retell": "Retell",
    "twilio": "Twilio",
}
# Display names for every stack a call can come from: the connectable providers
# above plus the stacks whose calls arrive as monitor events (hotato monitor,
# hotato cloud push, hotato ui) rather than through a saved connection.
STACK_LABELS = {
    **PROVIDERS,
    "livekit": "LiveKit",
    "pipecat": "Pipecat",
    "elevenlabs": "ElevenLabs",
    "telnyx": "Telnyx",
    "upload": "Upload",
}


def stack_label(stack: str) -> str:
    """The display name of a call's stack; an unknown stack shows as stored."""
    return STACK_LABELS.get(stack, stack)


# What the key field holds per provider. A Twilio key is the account SID and the
# auth token joined by a colon: the pair its REST API authenticates with.
KEY_HINTS = {
    "vapi": "Vapi private API key",
    "retell": "Retell API key",
    "twilio": "ACCOUNT_SID:AUTH_TOKEN",
}
_TWILIO_SID = re.compile(r"^AC[0-9a-fA-F]{32}$")


def twilio_pair(secret: str) -> Tuple[str, str]:
    """(account_sid, auth_token) from a stored Twilio key; ValueError when the key
    is not SID:TOKEN with a well-formed account SID."""
    sid, _, tok = (secret or "").strip().partition(":")
    if not _TWILIO_SID.match(sid) or not tok:
        raise ValueError("a Twilio key is ACCOUNT_SID:AUTH_TOKEN (the SID starts with AC)")
    return sid, tok


def probe(provider: str, api_key: str, timeout: float = 10.0) -> Tuple[bool, str]:
    """One cheap authenticated read. Returns (ok, short human detail); the key
    is never part of the detail."""
    if provider in _PLATFORM_PROBES:
        return _probe_platform(provider, api_key, timeout)
    if provider == "vapi":
        req = urllib.request.Request(
            "https://api.vapi.ai/call?limit=1",
            headers={"Authorization": f"Bearer {api_key}", "User-Agent": "hotato-cloud"})
    elif provider == "retell":
        req = urllib.request.Request(
            "https://api.retellai.com/v3/list-calls", method="POST",
            data=json.dumps({"limit": 1}).encode(),
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json",
                     "User-Agent": "hotato-cloud"})
    elif provider == "twilio":
        try:
            sid, tok = twilio_pair(api_key)
        except ValueError as exc:
            return False, str(exc)
        basic = base64.b64encode(f"{sid}:{tok}".encode()).decode()
        req = urllib.request.Request(
            f"https://api.twilio.com/2010-04-01/Accounts/{sid}.json",
            headers={"Authorization": f"Basic {basic}", "User-Agent": "hotato-cloud"})
    else:
        return False, "unknown provider"
    try:
        with _urlopen(req, timeout) as resp:  # noqa: S310 fixed https host
            return (200 <= resp.status < 300), f"{PROVIDERS[provider]} answered HTTP {resp.status}"
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            return False, f"{PROVIDERS[provider]} rejected the key (HTTP {exc.code})"
        return False, f"{PROVIDERS[provider]} answered HTTP {exc.code}"
    except (urllib.error.URLError, TimeoutError, OSError):
        return False, f"could not reach {PROVIDERS[provider]}"


# The agents a saved key can see, per platform: Vapi lists assistants, Retell
# lists agents (one entry per published version, so ids repeat). Twilio has no
# agent object, so its connection stands for one agent of its own.
AGENT_LISTS = {
    "vapi": ("https://api.vapi.ai/assistant?limit=100", "id", "name"),
    # Retell removed GET /list-agents on 31 Jul 2026; the list is POST /v2/list-agents (paged)
    "retell": ("https://api.retellai.com/v2/list-agents", "agent_id", "agent_name"),
}
_RETELL_PAGE = 100
_RETELL_PAGES = 20


def _urlopen(req, timeout: float):
    """urlopen that drops the platform key on a redirect to another host."""
    from ..capture import _ensure_safe_opener

    _ensure_safe_opener()
    return urllib.request.urlopen(req, timeout=timeout)  # noqa: S310 fixed https host


def _vendor_json(provider: str, method: str, url: str, api_key: str, body: Any = None,
                 timeout: float = 5.0) -> Any:
    """One JSON call to a fixed vendor host. Raises ValueError with a short
    detail (never the key)."""
    label = PROVIDERS[provider]
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, method=method, data=data, headers={
        "Authorization": f"Bearer {api_key}", "Accept": "application/json",
        "Content-Type": "application/json", "User-Agent": "hotato-cloud"})
    try:
        with _urlopen(req, timeout) as resp:  # noqa: S310 fixed https host
            return json.loads(resp.read(2_000_000).decode("utf-8") or "null")
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise ValueError(f"{label} rejected the key (HTTP {exc.code})") from None
        raise ValueError(f"{label} answered HTTP {exc.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise ValueError(f"could not reach {label}") from None
    except (UnicodeDecodeError, ValueError):
        raise ValueError(f"{label} answered with something other than JSON") from None


def _retell_agents(api_key: str, timeout: float) -> List[Any]:
    """Every agent item of POST /v2/list-agents, following pagination_key."""
    items: List[Any] = []
    key = None
    for _ in range(_RETELL_PAGES):
        url = f"{AGENT_LISTS['retell'][0]}?limit={_RETELL_PAGE}"
        if key:
            from urllib.parse import quote
            url += f"&pagination_key={quote(str(key), safe='')}"
        page = _vendor_json("retell", "POST", url, api_key, {}, timeout)
        got = page.get("items") if isinstance(page, dict) else page
        if not isinstance(got, list):
            raise ValueError("Retell agent list is not a JSON array")
        items += got
        key = page.get("pagination_key") if isinstance(page, dict) else None
        if not got or not key or (isinstance(page, dict) and page.get("has_more") is False):
            break
    return items


def list_agents(provider: str, api_key: str, timeout: float = 5.0) -> List[Dict[str, str]]:
    """[{"id", "name"}] for every agent the key can see, deduplicated by id, in
    the platform's order; [] for a platform without an agent list. One GET to a
    fixed host. Raises ValueError with a short detail (never the key)."""
    spec = AGENT_LISTS.get(provider)
    if spec is None:
        return []
    if provider == "retell":
        return agents_from_payload(provider, _retell_agents(api_key, timeout))
    data = _vendor_json(provider, "GET", spec[0], api_key, None, timeout)
    return agents_from_payload(provider, data)


def agents_from_payload(provider: str, data: Any) -> List[Dict[str, str]]:
    """The agent list out of one platform's list response (a JSON array)."""
    spec = AGENT_LISTS.get(provider)
    if spec is None:
        return []
    if not isinstance(data, list):
        raise ValueError(f"{PROVIDERS[provider]} agent list is not a JSON array")
    _, id_key, name_key = spec
    out: Dict[str, Dict[str, str]] = {}
    for a in data:
        if isinstance(a, dict) and a.get(id_key):
            aid = str(a[id_key])[:200]
            out.setdefault(aid, {"id": aid, "name": str(a.get(name_key) or "")[:200]})
    return list(out.values())


# --------------------------------------------------- more voice platforms
# The pull integrations in hotato.capture (one module per platform). Each key
# field holds one string; platforms that authenticate with several values join
# them with colons in a fixed order, like Twilio's SID:TOKEN.
_PLATFORM_PROVIDERS = {
    "elevenlabs": ("ElevenLabs", "ElevenLabs API key"),
    "bland": ("Bland", "Bland API key"),
    "telnyx": ("Telnyx", "Telnyx API key"),
    "ultravox": ("Ultravox", "Ultravox API key"),
    "vocode": ("Vocode", "Vocode API key"),
    "daily": ("Daily / Pipecat Cloud", "Daily API key"),
    "plivo": ("Plivo", "AUTH_ID:AUTH_TOKEN"),
    "genesys": ("Genesys Cloud",
                "CLIENT_ID:CLIENT_SECRET, optionally followed by @api.<region host>"),
    "amazon-connect": ("Amazon Connect", "ACCESS_KEY_ID:SECRET_ACCESS_KEY:REGION:INSTANCE_ID"),
    "kore": ("Kore.ai", "PROJECT_ID:API_KEY"),
}
PROVIDERS.update({k: v[0] for k, v in _PLATFORM_PROVIDERS.items()})
KEY_HINTS.update({k: v[1] for k, v in _PLATFORM_PROVIDERS.items()})


def split_key(provider: str, secret: str) -> dict:
    """The credential fields of a stored key for a platform in
    ``_PLATFORM_PROVIDERS``; ValueError (naming the expected shape, never the
    value) when the key does not have that shape."""
    s = (secret or "").strip()
    if provider == "plivo":
        aid, _, tok = s.partition(":")
        if not aid or not tok:
            raise ValueError("a Plivo key is AUTH_ID:AUTH_TOKEN")
        return {"auth_id": aid, "auth_token": tok}
    if provider == "genesys":
        # The host suffix is the text after the LAST "@", and only when it names
        # an api. host; otherwise the whole value is the pair (a secret may
        # contain "@", and must never reach the host check's error text).
        pair, sep, host = s.rpartition("@")
        if not sep or not host.lower().startswith(("api.", "https://api.")):
            pair, host = s, ""
        cid, _, csec = pair.partition(":")
        if not cid or not csec:
            raise ValueError("a Genesys Cloud key is CLIENT_ID:CLIENT_SECRET, optionally "
                             "followed by @api.<region host>")
        out = {"client_id": cid, "client_secret": csec}
        if host:
            out["base_url"] = host
        return out
    if provider == "amazon-connect":
        parts = s.split(":")
        if len(parts) != 4 or not all(parts):
            raise ValueError("an Amazon Connect key is "
                             "ACCESS_KEY_ID:SECRET_ACCESS_KEY:REGION:INSTANCE_ID")
        return dict(zip(("access_key_id", "secret_access_key", "region", "instance_id"), parts))
    if provider == "kore":
        pid, _, key = s.partition(":")
        if not pid or not key:
            raise ValueError("a Kore.ai key is PROJECT_ID:API_KEY")
        return {"project_id": pid, "api_key": key}
    if not s:
        raise ValueError("paste the API key")
    return {"api_key": s}


def _req_elevenlabs(c: dict) -> urllib.request.Request:
    return urllib.request.Request("https://api.elevenlabs.io/v1/convai/conversations?page_size=1",
                                  headers={"xi-api-key": c["api_key"]})


def _req_bland(c: dict) -> urllib.request.Request:
    return urllib.request.Request("https://api.bland.ai/v1/calls",
                                  headers={"authorization": c["api_key"]})


def _req_telnyx(c: dict) -> urllib.request.Request:
    return urllib.request.Request("https://api.telnyx.com/v2/recordings?page%5Bsize%5D=1",
                                  headers={"Authorization": f"Bearer {c['api_key']}"})


def _req_ultravox(c: dict) -> urllib.request.Request:
    return urllib.request.Request("https://api.ultravox.ai/api/calls?pageSize=1",
                                  headers={"X-API-Key": c["api_key"]})


def _req_vocode(c: dict) -> urllib.request.Request:
    return urllib.request.Request("https://api.vocode.dev/v1/calls/list?page=1&size=1",
                                  headers={"Authorization": f"Bearer {c['api_key']}"})


def _req_daily(c: dict) -> urllib.request.Request:
    return urllib.request.Request("https://api.daily.co/v1/recordings?limit=1",
                                  headers={"Authorization": f"Bearer {c['api_key']}"})


def _req_plivo(c: dict) -> urllib.request.Request:
    from urllib.parse import quote

    basic = base64.b64encode(f"{c['auth_id']}:{c['auth_token']}".encode()).decode()
    return urllib.request.Request(
        f"https://api.plivo.com/v1/Account/{quote(c['auth_id'], safe='')}/Recording/?limit=1",
        headers={"Authorization": f"Basic {basic}"})


def _req_genesys(c: dict) -> urllib.request.Request:
    from urllib.parse import urlencode

    from .. import genesys_pull

    login = genesys_pull.api_host(c).replace("https://api.", "https://login.", 1)
    basic = base64.b64encode(f"{c['client_id']}:{c['client_secret']}".encode()).decode()
    return urllib.request.Request(
        f"{login}/oauth/token", method="POST",
        data=urlencode({"grant_type": "client_credentials"}).encode(),
        headers={"Authorization": f"Basic {basic}",
                 "Content-Type": "application/x-www-form-urlencoded"})


def _req_amazon_connect(c: dict) -> urllib.request.Request:
    import time

    from .. import amazon_connect_pull as acp

    now = time.time()
    url = f"https://connect.{acp._region(c)}.amazonaws.com/search-contacts"
    body = json.dumps({"InstanceId": c["instance_id"], "MaxResults": 1,
                       "TimeRange": {"Type": "INITIATION_TIMESTAMP",
                                     "StartTime": int(now - 86400), "EndTime": int(now)}},
                      separators=(",", ":")).encode()
    headers = acp._sign(c, "POST", url, "connect", body,
                        extra={"content-type": "application/json"})
    return urllib.request.Request(url, method="POST", data=body, headers=headers)


def _req_kore(c: dict) -> urllib.request.Request:
    import time
    from urllib.parse import quote, urlencode

    now = time.time()
    q = urlencode({"fromDate": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 86400)),
                   "toDate": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)),
                   "limit": "1"})
    return urllib.request.Request(
        f"https://agents.kore.ai/api/public/analytics/projects/"
        f"{quote(c['project_id'], safe='')}/conversation-history?{q}",
        headers={"x-api-key": c["api_key"]})


_PLATFORM_PROBES = {
    "elevenlabs": _req_elevenlabs,
    "bland": _req_bland,
    "telnyx": _req_telnyx,
    "ultravox": _req_ultravox,
    "vocode": _req_vocode,
    "daily": _req_daily,
    "plivo": _req_plivo,
    "genesys": _req_genesys,
    "amazon-connect": _req_amazon_connect,
    "kore": _req_kore,
}


def _probe_platform(provider: str, api_key: str, timeout: float) -> Tuple[bool, str]:
    name = PROVIDERS[provider]
    try:
        req = _PLATFORM_PROBES[provider](split_key(provider, api_key))
    except ValueError as exc:
        return False, str(exc)
    req.add_header("User-Agent", "hotato-cloud")
    try:
        with _urlopen(req, timeout) as resp:  # noqa: S310 fixed https hosts
            return (200 <= resp.status < 300), f"{name} answered HTTP {resp.status}"
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            return False, f"{name} rejected the key (HTTP {exc.code})"
        return False, f"{name} answered HTTP {exc.code}"
    except (urllib.error.URLError, TimeoutError, OSError):
        return False, f"could not reach {name}"


# ------------------------------------------------- webhook registration
# Where the vendor's API allows it, hotato points the platform's end-of-call
# webhook at the project's ingest URL. Vapi: PATCH /assistant/{id} sets ``server``
# (url and headers) and ``serverMessages``. Vapi sends each event to ONE server
# URL, assistant first, then the phone number, then the organization, so an
# assistant URL would take the events from a phone-number URL or an organization
# URL: such an assistant is skipped and named (the organization URL has no API
# field; the owner confirms none is set). Retell: PATCH /update-agent/{id} sets
# ``webhook_url`` on the agent's latest draft (publish it in Retell to apply it;
# Retell signs each delivery, so no header is needed). An agent that already
# sends to another URL is left alone and named.
WEBHOOK_REGISTER = ("vapi", "retell")
_VAPI_BASE = "https://api.vapi.ai"
_RETELL_BASE = "https://api.retellai.com"
_REGISTER_MAX = 50
# Vapi's documented default serverMessages (assistant create/update reference), used
# when an assistant has none set, so adding end-of-call-report never narrows the list.
VAPI_DEFAULT_SERVER_MESSAGES = (
    "conversation-update", "end-of-call-report", "function-call", "hang", "speech-update",
    "status-update", "tool-calls", "transfer-destination-request",
    "handoff-destination-request", "user-interrupted", "assistant.started")
RETELL_DEFAULT_EVENTS = ("call_started", "call_ended", "call_analyzed")


def public_webhook_base(url: str) -> bool:
    """True when ``url`` is a host a vendor could reach: not localhost, not a
    private or loopback address."""
    import ipaddress
    from urllib.parse import urlsplit

    host = (urlsplit(url).hostname or "").lower()
    if not host or host == "localhost" or host.endswith((".local", ".internal")):
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return "." in host
    return not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_unspecified)


class OrgUnreadable(ValueError):
    """Vapi refused to show the organization (its webhook URL could not be read):
    the owner must confirm none is set before agents are changed."""


_VAPI_PAGE = 100
_VAPI_PAGES = 20


def _vapi_all(path: str, api_key: str, timeout: float) -> List[Any]:
    """Every item of one Vapi list endpoint, following the ``createdAtLt`` cursor
    (the lists return newest first, ``limit`` at a time)."""
    from urllib.parse import quote
    out: List[Any] = []
    seen = set()
    cursor = ""
    for _ in range(_VAPI_PAGES):
        url = f"{_VAPI_BASE}{path}?limit={_VAPI_PAGE}"
        if cursor:
            url += f"&createdAtLt={quote(cursor, safe='')}"
        page = _vendor_json("vapi", "GET", url, api_key, timeout=timeout)
        if not isinstance(page, list):
            raise ValueError("Vapi list is not a JSON array")
        fresh = [x for x in page if isinstance(x, dict) and x.get("id") not in seen]
        for x in fresh:
            seen.add(x.get("id"))
        out += page
        last = page[-1].get("createdAt") if page and isinstance(page[-1], dict) else None
        if len(page) < _VAPI_PAGE or not last or not fresh:
            break
        cursor = str(last)
    return out


def _vapi_org_server_url(api_key: str, timeout: float) -> str:
    """The organization's server URL (``org.server.url``; precedence assistant, then
    phone number, then org). Raises OrgUnreadable when Vapi refuses the read."""
    try:
        org = _vendor_json("vapi", "GET", f"{_VAPI_BASE}/org", api_key, timeout=timeout)
    except ValueError as exc:
        raise OrgUnreadable(str(exc)) from None
    if isinstance(org, list):
        org = next((o for o in org if isinstance(o, dict)), None)
    if not isinstance(org, dict):
        raise OrgUnreadable("Vapi did not show the organization")
    return _server_url(org)


def _server_url(obj: Any) -> str:
    srv = obj.get("server") if isinstance(obj, dict) else None
    return str((srv or {}).get("url") or "") if isinstance(srv, dict) else ""


def register_webhook(provider: str, api_key: str, ingest_url: str,
                     token: Optional[str] = None, timeout: float = 10.0, *,
                     org_confirmed: bool = False) -> Dict[str, Any]:
    """Point the agents the key can see at ``ingest_url``, leaving alone any that
    would lose events or already send elsewhere. Returns {"updated": [names],
    "skipped": [(name, why)], "failed": [(name, why)]}. Raises ValueError (short
    detail, never the key) when the agent list cannot be read, and OrgUnreadable
    (Vapi) when the organization's server URL cannot be read and ``org_confirmed``
    (the owner's word that none is set) is not given."""
    if provider not in WEBHOOK_REGISTER:
        raise ValueError("this platform has no webhook registration; use the URL below")
    label = PROVIDERS[provider]
    out: Dict[str, Any] = {"updated": [], "skipped": [], "failed": []}
    org_url = ""
    if provider == "vapi":
        try:
            org_url = _vapi_org_server_url(api_key, timeout)
        except OrgUnreadable:
            if not org_confirmed:
                raise
        if org_url and org_url != ingest_url:
            # an assistant URL would take the events the organization URL receives
            for a in _vapi_all("/assistant", api_key, timeout)[:_REGISTER_MAX]:
                if isinstance(a, dict) and a.get("id"):
                    out["skipped"].append((str(a.get("name") or a["id"])[:100],
                                           "the organization already sends to another server "
                                           "URL; an assistant URL would take its events"))
            out["org_url_set"] = True
            return out
        listed = _vapi_all("/assistant", api_key, timeout)
        phones = _vapi_all("/phone-number", api_key, timeout)
        served = {str(p.get("assistantId")) for p in phones
                  if isinstance(p, dict) and _server_url(p) and p.get("assistantId")}
        phone_server_unlinked = any(isinstance(p, dict) and _server_url(p)
                                    and not p.get("assistantId") for p in phones)
        id_key, name_key = "id", "name"
    else:
        listed = _retell_agents(api_key, timeout)
        served, phone_server_unlinked = set(), False
        id_key, name_key = "agent_id", "agent_name"
    seen = set()
    for a in listed:
        if not isinstance(a, dict) or not a.get(id_key) or a[id_key] in seen:
            continue
        seen.add(a[id_key])
        if len(seen) > _REGISTER_MAX:
            out["skipped"].append(("more agents", f"only the first {_REGISTER_MAX} are set up"))
            break
        aid, name = str(a[id_key]), str(a.get(name_key) or a[id_key])[:100]
        if provider == "retell":
            if a.get("channel") not in (None, "voice") or a.get("is_transfer_agent"):
                continue
            try:  # the list omits webhook_url: read the agent
                a = _vendor_json("retell", "GET", f"{_RETELL_BASE}/get-agent/{aid}", api_key,
                                 timeout=timeout) or a
            except ValueError as exc:
                out["failed"].append((name, str(exc)))
                continue
            current = str(a.get("webhook_url") or "")
        else:
            current = _server_url(a)
            if aid in served or phone_server_unlinked:
                out["skipped"].append((name, "a phone number has its own server URL; "
                                             "an assistant URL would take its events"))
                continue
        if current and current != ingest_url:
            out["skipped"].append((name, "already sends to another webhook URL"))
            continue
        if provider == "vapi":
            msgs = list(a.get("serverMessages") or VAPI_DEFAULT_SERVER_MESSAGES)
            if "end-of-call-report" not in msgs:
                msgs.append("end-of-call-report")
            body: Dict[str, Any] = {"serverMessages": msgs}
            server = dict(a.get("server") or {}, url=ingest_url)   # other server fields stay
            if token:
                server["headers"] = dict(server.get("headers") or {},
                                         Authorization=f"Bearer {token}")
            body["server"] = server
            path = f"{_VAPI_BASE}/assistant/{aid}"
        else:
            events = list(a.get("webhook_events") or RETELL_DEFAULT_EVENTS)
            if "call_analyzed" not in events:
                events.append("call_analyzed")
            body = {"webhook_url": ingest_url, "webhook_events": events}
            path = f"{_RETELL_BASE}/update-agent/{aid}"
        try:
            _vendor_json(provider, "PATCH", path, api_key, body, timeout)
            out["updated"].append(name)
        except ValueError as exc:
            out["failed"].append((name, str(exc)))
    return out
