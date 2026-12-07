"""The platforms the scheduled monitor pulls calls from.

A puller lists a platform's calls since a cursor and fetches each recording;
:func:`register` adds one under the platform's key, :func:`names` lists them in
the order they were added (monitoring.PROVIDERS reads it), and :func:`get`
hands one to a run. A registration without functions uses the core capture
adapters (``hotato.capture.list_calls`` / ``fetch_one``), which already serve
Vapi, Retell and Twilio.

A puller's ``lister(stack, creds, since=None, limit=50)`` returns items
``{"id", "created", "agent_id", ...}``; its ``fetcher`` takes the same item
shape the core monitor passes to ``hotato.capture.fetch_one``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Dict, Optional, Tuple


@dataclass(frozen=True)
class Puller:
    name: str
    lister: Optional[Callable] = None     # None: the core capture adapter
    fetcher: Optional[Callable] = None    # None: the core capture adapter


_REGISTRY: Dict[str, Puller] = {}


def register(name: str, puller: Optional[Puller] = None) -> Puller:
    """Add (or replace) the puller for platform ``name``; returns it."""
    p = puller if puller is not None else Puller(name)
    if p.name != name:
        p = Puller(name, p.lister, p.fetcher)
    _REGISTRY[name] = p
    return p


def names() -> Tuple[str, ...]:
    """Every registered platform key, in registration order."""
    return tuple(_REGISTRY)


def get(name: str) -> Optional[Puller]:
    return _REGISTRY.get(name)


# The core capture adapters' platforms, in the order the app has always used.
for _name in ("vapi", "retell", "twilio"):
    register(_name)
