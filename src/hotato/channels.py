"""Which channel of a two-channel call is the caller, and a warning when the
recording looks swapped.

No voice platform documents which channel carries the caller, and a swapped
recording turns a missed interruption into a talk-over (and a warning into a
critical) with no error. So every report states the mapping it used and why,
``--caller-channel left|right`` sets it, and :func:`swap_check` warns (never
swaps) when the audio itself looks reversed.

The swap heuristic is two measured facts that must agree: the channel mapped as
the caller starts speaking at least ``FIRST_BY_SEC`` before the one mapped as
the agent, AND it holds the floor longer overall. Measured over this
repository's fixtures with both channel orders: see ``docs/CHANNELS.md``.
"""

from __future__ import annotations

import argparse
from typing import List, Optional

SIDES = ("left", "right")
FIRST_BY_SEC = 1.0

RULE = (
    "the channel mapped as the caller speaks first, at least 1.0 s before the "
    "channel mapped as the agent, and also speaks for longer overall"
)

DEFAULT_WHY = (
    "the default; no voice platform documents the order, so check it once"
)


def side_name(channel: Optional[int]) -> Optional[str]:
    if channel is None:
        return None
    return SIDES[channel] if 0 <= channel < 2 else f"channel {channel}"


def parse_channel(value: str) -> int:
    """argparse ``type=`` for ``--caller-channel`` / ``--agent-channel``: accepts
    ``left``, ``right`` or a channel index."""
    v = str(value).strip().lower()
    if v in ("left", "l"):
        return 0
    if v in ("right", "r"):
        return 1
    try:
        n = int(v)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"invalid channel {value!r}: use left, right, or a channel number "
            "such as 0 or 1") from None
    return n  # a negative or too-large index is refused later, as a usage error


def settle_agent_channel(args, argv: Optional[List[str]]) -> None:
    """After parsing: when the caller was put on channel 1 and ``--agent-channel``
    was not given, the agent is the other channel (0), not the default 1."""
    if not hasattr(args, "caller_channel") or not hasattr(args, "agent_channel"):
        return
    args.channel_explicit = any(
        a == "--caller-channel" or a.startswith("--caller-channel=")
        for a in (argv or []))
    given = any(a == "--agent-channel" or a.startswith("--agent-channel=")
                for a in (argv or []))
    if (not given and isinstance(args.caller_channel, int)
            and args.caller_channel == 1 and args.agent_channel == 1):
        args.agent_channel = 0


def swap_check(first_caller_sec: Optional[float], first_agent_sec: Optional[float],
               active_caller_sec: float, active_agent_sec: float) -> dict:
    """Does this recording look swapped under the mapping used? Warn only."""
    fc, fa = first_caller_sec, first_agent_sec
    first_early = fc is not None and (fa is None or fa - fc >= FIRST_BY_SEC)
    suspected = bool(first_early and active_caller_sec > active_agent_sec)
    reason = None
    if suspected:
        when = (f"{fc:.1f} s" if fa is None else
                f"{fc:.1f} s, before the agent channel at {fa:.1f} s")
        reason = (
            f"the channel mapped as the caller speaks first ({when}) and holds "
            f"the floor {active_caller_sec:.1f} s against "
            f"{active_agent_sec:.1f} s, the reverse of the usual call; the "
            "channels may be swapped. If they are, re-run with --caller-channel "
            "(the other side), because a swap turns missed interruptions into "
            "talk-over and warnings into criticals"
        )
    return {
        "suspected": suspected,
        "rule": RULE,
        "first_speech_sec": {
            "caller": None if fc is None else round(fc, 3),
            "agent": None if fa is None else round(fa, 3),
        },
        "active_sec": {
            "caller": round(active_caller_sec, 3),
            "agent": round(active_agent_sec, 3),
        },
        "reason": reason,
    }


def mapping_block(caller_channel: Optional[int], agent_channel: Optional[int],
                  explicit: bool, swap: Optional[dict] = None,
                  source_note: Optional[str] = None) -> dict:
    """The ``channel_mapping`` block every report carries."""
    if caller_channel is None:
        why = "one channel only: the caller and the agent are not separated"
    elif explicit:
        why = (f"set by --caller-channel: caller on the "
               f"{side_name(caller_channel)} channel (channel {caller_channel}), "
               f"agent on channel {agent_channel}")
    else:
        why = source_note or DEFAULT_WHY
    return {
        "caller_channel": caller_channel,
        "agent_channel": agent_channel,
        "caller_side": side_name(caller_channel),
        "agent_side": side_name(agent_channel),
        "source": "flag" if explicit else "default",
        "why": why,
        "swap_check": swap,
    }


def mapping_line(m: dict) -> str:
    """One terminal line for a ``channel_mapping`` block."""
    if m.get("caller_channel") is None:
        return "  channels: one channel, caller and agent not separated"
    return (f"  channels: caller = {m['caller_side']} (channel "
            f"{m['caller_channel']}), agent = {m['agent_side']} (channel "
            f"{m['agent_channel']}); {m['why']}")
