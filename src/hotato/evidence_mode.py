"""One answer to "was the agent actually run?", read by every renderer.

``of(doc)`` returns ``"replay"`` (the pinned caller was replayed against the
agent and the new recording scored), ``"demo"`` (a replay against hotato's
stand-in), ``"frozen"`` (the stored clip was
re-scored; the agent was not run) or ``"none"`` (no contracts, nothing was
checked). It reads a ``hotato.proof.v1`` document (the contracts lane's
``mode``) or a ``contract-verify`` document (an explicit ``evidence_mode``,
else the ``lane`` key older releases wrote). Any other kind of result returns
``None``: it does not say, so no renderer adds a stored-clip label to it.

Stdlib only, so the GitHub Action's summary renderer can load this file by
path from a checkout without importing the package.
"""

from __future__ import annotations

from typing import Any, Optional

REPLAY = "replay"
DEMO = "demo"
FROZEN = "frozen"
NONE = "none"

# One sentence per mode, reused word for word by every surface.
LINE = {
    REPLAY: "pinned caller replayed against the agent",
    DEMO: "ran hotato's demo agent, not yours (use cmd:... for yours)",
    FROZEN: "stored clip re-scored; agent not run",
    NONE: "no usable evidence; nothing checked in this lane",
}


def of(doc: Any) -> Optional[str]:
    if not isinstance(doc, dict):
        return None
    if doc.get("kind") != "contract-verify" and doc.get("schema_version") != "hotato.proof.v1":
        return None
    explicit = doc.get("evidence_mode")
    # Only a presentation distinction. Keep the stored lane mode "replay".
    # Never echo free text from a result file into a badge or CI comment.
    replay = DEMO if doc.get("replay_notice") == LINE[DEMO] else REPLAY
    if doc.get("schema_version") == "hotato.proof.v1":
        lane = next((ln for ln in doc.get("lanes") or []
                     if isinstance(ln, dict) and ln.get("lane") == "contracts"), None)
        if lane is None:
            return None
        counts = lane.get("counts") or {}
        if lane.get("mode") == NONE or not counts.get("contracts"):
            return NONE
        return replay if lane.get("mode") == REPLAY else FROZEN
    if doc.get("kind") == "contract-verify":
        results = doc.get("results")
        if not (results if results is not None else doc.get("count")):
            return NONE
        if results and all((r.get("replay") or {}).get("error") for r in results):
            return NONE
        if explicit in (FROZEN, NONE):
            return explicit
        return replay if explicit == REPLAY or doc.get("lane") == REPLAY else FROZEN
    return None


def success(mode: Optional[str]) -> str:
    """Human label only; preserve exit codes and machine verdicts."""
    return {FROZEN: "RE-SCORED", NONE: "NOT CHECKED"}.get(mode, "PASS")


def headline(mode: Optional[str]) -> str:
    """``success`` for the first line of a page, which must name a stand-in."""
    return success(mode) + (f": {LINE[mode]}" if mode == DEMO else "")


def ran(mode: Optional[str]) -> bool:
    """An agent, the reader's or hotato's stand-in, was run."""
    return mode in (REPLAY, DEMO)


def sentence(mode: Optional[str]) -> Optional[str]:
    """``Evidence: ...`` for a job summary; ``None`` when the mode is unknown."""
    return None if mode is None else f"Evidence: {LINE[mode]}"
