"""Voice-platform connection probes. Fixed hosts only: the URL is never taken
from user input, so a saved key cannot be pointed at an internal address."""

from __future__ import annotations

import base64
import json
import re
import urllib.error
import urllib.request
from typing import Any, Dict, List, Tuple

PROVIDERS = {
    "vapi": "Vapi",
    "retell": "Retell",
    "twilio": "Twilio",
}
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
