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
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 fixed https host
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
    "retell": ("https://api.retellai.com/list-agents", "agent_id", "agent_name"),
}


def list_agents(provider: str, api_key: str, timeout: float = 5.0) -> List[Dict[str, str]]:
    """[{"id", "name"}] for every agent the key can see, deduplicated by id, in
    the platform's order; [] for a platform without an agent list. One GET to a
    fixed host. Raises ValueError with a short detail (never the key)."""
    spec = AGENT_LISTS.get(provider)
    if spec is None:
        return []
    url, id_key, name_key = spec
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {api_key}",
                                               "Accept": "application/json",
                                               "User-Agent": "hotato-cloud"})
    label = PROVIDERS[provider]
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 fixed https host
            data = json.loads(resp.read(2_000_000).decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise ValueError(f"{label} rejected the key (HTTP {exc.code})") from None
        raise ValueError(f"{label} answered HTTP {exc.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise ValueError(f"could not reach {label}") from None
    except (UnicodeDecodeError, ValueError):
        raise ValueError(f"{label} answered with something other than JSON") from None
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
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 fixed https hosts
            return (200 <= resp.status < 300), f"{name} answered HTTP {resp.status}"
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            return False, f"{name} rejected the key (HTTP {exc.code})"
        return False, f"{name} answered HTTP {exc.code}"
    except (urllib.error.URLError, TimeoutError, OSError):
        return False, f"could not reach {name}"


# ------------------------------------------------- webhook registration
# Where the vendor's API allows it, hotato points the platform's end-of-call
# webhook at the project's ingest URL so every new call arrives without a
# console visit. Vapi: PATCH /assistant/{id} sets ``server`` (url and headers)
# and ``serverMessages``. Retell: PATCH /update-agent/{agent_id} sets
# ``webhook_url`` (Retell signs each delivery, so no header is needed). An
# agent that already points at another URL is left alone and reported.
WEBHOOK_REGISTER = ("vapi", "retell")
_REGISTER_LIST = {"vapi": "https://api.vapi.ai/assistant?limit=100",
                  "retell": "https://api.retellai.com/list-agents"}
_REGISTER_PATCH = {"vapi": "https://api.vapi.ai/assistant/{id}",
                   "retell": "https://api.retellai.com/update-agent/{id}"}
_REGISTER_MAX = 50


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


def _json_call(method: str, url: str, api_key: str, body: Any = None, timeout: float = 10.0):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        url, method=method, data=data,
        headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json",
                 "Content-Type": "application/json", "User-Agent": "hotato-cloud"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 fixed https host
        return json.loads(resp.read(2_000_000).decode("utf-8") or "null")


def register_webhook(provider: str, api_key: str, ingest_url: str,
                     token: Optional[str] = None, timeout: float = 10.0) -> Dict[str, Any]:
    """Point every agent the key can see at ``ingest_url``. Returns
    {"updated": [names], "skipped": [(name, why)], "failed": [(name, why)]}.
    Raises ValueError (short detail, never the key) when the agent list cannot be read."""
    if provider not in WEBHOOK_REGISTER:
        raise ValueError("this platform has no webhook registration; use the URL below")
    label = PROVIDERS[provider]
    try:
        listed = _json_call("GET", _REGISTER_LIST[provider], api_key, timeout=timeout)
    except urllib.error.HTTPError as exc:
        if exc.code in (401, 403):
            raise ValueError(f"{label} rejected the key (HTTP {exc.code})") from None
        raise ValueError(f"{label} answered HTTP {exc.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise ValueError(f"could not reach {label}") from None
    except ValueError:
        raise ValueError(f"{label} answered with something other than JSON") from None
    if not isinstance(listed, list):
        raise ValueError(f"{label} agent list is not a JSON array")
    id_key, name_key = ("id", "name") if provider == "vapi" else ("agent_id", "agent_name")
    out: Dict[str, Any] = {"updated": [], "skipped": [], "failed": []}
    seen = set()
    for a in listed:
        if not isinstance(a, dict) or not a.get(id_key) or a[id_key] in seen:
            continue
        seen.add(a[id_key])
        if len(seen) > _REGISTER_MAX:
            out["skipped"].append(("more agents", f"only the first {_REGISTER_MAX} are set up"))
            break
        name = str(a.get(name_key) or a[id_key])[:100]
        current = ((a.get("server") or {}).get("url") if provider == "vapi"
                   else a.get("webhook_url"))
        if current and current != ingest_url:
            out["skipped"].append((name, "already sends to another webhook URL"))
            continue
        if provider == "vapi":
            msgs = list(dict.fromkeys(list(a.get("serverMessages") or []) + ["end-of-call-report"]))
            server = dict(a.get("server") or {}, url=ingest_url)
            if token:
                server["headers"] = dict(server.get("headers") or {},
                                         Authorization=f"Bearer {token}")
            body = {"server": server, "serverMessages": msgs}
        else:
            events = list(dict.fromkeys(list(a.get("webhook_events") or
                                             ["call_started", "call_ended", "call_analyzed"])
                                        + ["call_analyzed"]))
            body = {"webhook_url": ingest_url, "webhook_events": events}
        try:
            _json_call("PATCH", _REGISTER_PATCH[provider].format(id=a[id_key]), api_key, body,
                       timeout=timeout)
            out["updated"].append(name)
        except urllib.error.HTTPError as exc:
            out["failed"].append((name, f"{label} answered HTTP {exc.code}"))
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            out["failed"].append((name, f"could not reach {label}"))
    return out
