"""One answer to "was the agent actually run?", read by every renderer.

``of(doc)`` returns ``"replay"`` (the pinned caller was replayed against the
agent and the new recording scored), ``"frozen"`` (the stored clip was
re-scored; the agent was not run) or ``"none"`` (no contracts, nothing was
checked). It reads a ``hotato.proof.v1`` document (the contracts lane's
``mode``) or a ``contract-verify`` document (an explicit ``evidence_mode``,
else the ``lane`` key older releases wrote). Any other kind of result returns
``None``: it does not say, so no renderer adds a stored-clip label to it.

Stdlib only, so the GitHub Action's summary renderer can load this file by
path from a checkout without importing the package.
"""

from __future__ import annotations

from typing import Any, Dict, Optional

REPLAY = "replay"
FROZEN = "frozen"
NONE = "none"

# One sentence per mode, reused word for word by every surface.
LINE = {
    REPLAY: "pinned caller replayed against the agent",
    FROZEN: "stored clip re-scored; agent not run",
    NONE: "no contracts pinned; nothing was checked",
}


def of(doc: Any) -> Optional[str]:
    if not isinstance(doc, dict):
        return None
    explicit = doc.get("evidence_mode")
    if explicit in (REPLAY, FROZEN, NONE):
        return explicit
    if doc.get("schema_version") == "hotato.proof.v1":
        lane = next((ln for ln in doc.get("lanes") or []
                     if isinstance(ln, dict) and ln.get("lane") == "contracts"), None)
        if lane is None:
            return None
        counts = lane.get("counts") or {}
        if not int(counts.get("contracts") or 0):
            return NONE
        return REPLAY if lane.get("mode") == "replay" else FROZEN
    if doc.get("kind") == "contract-verify":
        if not int(doc.get("count") or len(doc.get("results") or [])):
            return NONE
        return REPLAY if doc.get("lane") == "replay" else FROZEN
    return None


def sentence(mode: Optional[str]) -> Optional[str]:
    """``Evidence: ...`` for a job summary; ``None`` when the mode is unknown."""
    return None if mode is None else f"Evidence: {LINE[mode]}"
