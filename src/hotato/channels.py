"""Which channel of a two-channel call is the caller, and a warning when the
recording looks swapped.

No voice platform documents which channel carries the caller, and a swapped
recording turns a missed interruption into a talk-over (and a warning into a
critical) with no error. So every report states the mapping it used and why,
``--caller-channel left|right`` sets it, and :func:`swap_check` warns (never
swaps) when the audio itself looks reversed.

The swap heuristic is two rules; either one warns:

1. who speaks first: the channel mapped as the caller starts speaking at least
   ``FIRST_BY_SEC`` before the one mapped as the agent, AND it holds the floor
   longer overall;
2. talk-time shape (for calls where the caller speaks first): the channel
   mapped as the caller talks at least ``SHAPE_RATIO`` times as long as the
   agent overall, AND its longest turn is at least ``SHAPE_RATIO`` times the
   agent's longest turn, with at least ``SHAPE_MIN_TURNS`` turns on each side.
   Agents hold the floor in long turns; callers answer in short ones.

Measured over this repository's fixtures with both channel orders: see
``docs/CHANNELS.md``.
"""

from __future__ import annotations

import argparse
from typing import List, Optional

SIDES = ("left", "right")
FIRST_BY_SEC = 1.0

SHAPE_RATIO = 1.5
SHAPE_MIN_TURNS = 2

RULE = (
    "the channel mapped as the caller speaks first, at least 1.0 s before the "
    "channel mapped as the agent, and also speaks for longer overall; or it "
    "talks at least 1.5 times as long overall and its longest turn is at "
    "least 1.5 times the agent's longest turn, with 2 or more turns each"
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
               active_caller_sec: float, active_agent_sec: float,
               caller_turns: Optional[dict] = None,
               agent_turns: Optional[dict] = None,
               caller_channel: Optional[int] = None,
               agent_channel: Optional[int] = None) -> dict:
    """Does this recording look swapped under the mapping used? Warn only,
    never swap. ``caller_turns`` / ``agent_turns`` (:func:`turn_stats` of each
    track) turn on the talk-time shape rule; ``caller_channel`` /
    ``agent_channel`` let the warning name the exact flag to re-run with."""
    fc, fa = first_caller_sec, first_agent_sec
    first_early = fc is not None and (fa is None or fa - fc >= FIRST_BY_SEC)
    by_first = bool(first_early and active_caller_sec > active_agent_sec)
    longest_caller_sec = (caller_turns or {}).get("longest_sec")
    longest_agent_sec = (agent_turns or {}).get("longest_sec")
    # Shape needs an exchange: at least SHAPE_MIN_TURNS turns on each side.
    # A one-turn clip (an agent cut off at once by an interruption) has no
    # turn-taking shape to read.
    by_shape = bool(
        caller_turns and agent_turns
        and caller_turns.get("turns", 0) >= SHAPE_MIN_TURNS
        and agent_turns.get("turns", 0) >= SHAPE_MIN_TURNS
        and active_caller_sec >= SHAPE_RATIO * active_agent_sec
        and longest_caller_sec >= SHAPE_RATIO * longest_agent_sec)
    suspected = by_first or by_shape
    if agent_channel is not None:
        flag = f"--caller-channel {side_name(agent_channel)}"
    else:
        flag = "--caller-channel (the other side)"
    reason = None
    if by_first:
        when = (f"{fc:.1f} s" if fa is None else
                f"{fc:.1f} s, before the agent channel at {fa:.1f} s")
        reason = (
            f"the channel mapped as the caller speaks first ({when}) and holds "
            f"the floor {active_caller_sec:.1f} s against "
            f"{active_agent_sec:.1f} s, the reverse of the usual call; the "
            f"channels may be swapped. If they are, re-run with {flag}, "
            "because a swap turns missed interruptions into talk-over and "
            "warnings into criticals"
        )
    elif by_shape:
        reason = (
            f"the channel mapped as the caller holds the floor "
            f"{active_caller_sec:.1f} s against {active_agent_sec:.1f} s, in "
            f"turns up to {longest_caller_sec:.1f} s against the agent "
            f"channel's {longest_agent_sec:.1f} s; agents usually talk in the "
            "long turns, so the channels may be swapped. If they are, re-run "
            f"with {flag}, because a swap turns missed interruptions into "
            "talk-over and warnings into criticals"
        )
    out = {
        "suspected": suspected,
        "rule": RULE,
        "fired": ("first-speaker" if by_first else
                  "talk-time-shape" if by_shape else None),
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
    if caller_turns and agent_turns:
        out["turns"] = {"caller": caller_turns["turns"],
                        "agent": agent_turns["turns"]}
        out["longest_turn_sec"] = {"caller": round(longest_caller_sec, 3),
                                   "agent": round(longest_agent_sec, 3)}
    if suspected:
        out["fix_flag"] = flag
    return out


def assess_mapping(active_caller, active_agent, hop: float,
                   caller_channel: Optional[int],
                   agent_channel: Optional[int]) -> dict:
    """The one swap assessor: first speech, talk time and turn shape of the two
    activity tracks (lists of booleans, one per frame of ``hop`` seconds) read
    through :func:`swap_check`. ``hotato check`` and ``hotato scan`` both call
    this, so one recording gets one answer. The browser page ports it by hand;
    ``spec/swap_check_vectors.json`` pins both to the same cases."""
    from .trust import SPEECH_MIN_RUN_SEC, first_active_sec

    fc = first_active_sec(active_caller, hop, SPEECH_MIN_RUN_SEC)
    fa = first_active_sec(active_agent, hop, SPEECH_MIN_RUN_SEC)
    return swap_check(
        fc if fc >= 0 else None, fa if fa >= 0 else None,
        sum(active_caller) * hop, sum(active_agent) * hop,
        turn_stats(active_caller, hop, SPEECH_MIN_RUN_SEC),
        turn_stats(active_agent, hop, SPEECH_MIN_RUN_SEC),
        caller_channel, agent_channel)


# Two separate recordings of one call carry no shared start time. If their
# lengths differ by more than this, they were probably not started together, and
# the delay between them would be read as the agent's timing.
PAIR_SKEW_MAX_SEC = 0.5


def pair_alignment(caller_sec: float, agent_sec: float,
                   aligned: bool = False) -> dict:
    """Check two separate one-party recordings before they are scored together.

    Returns the ``pair_alignment`` block. Raises ``ValueError`` (a refusal, exit
    2) when the lengths differ by more than ``PAIR_SKEW_MAX_SEC`` and the caller
    did not attest with ``aligned=True`` (``--aligned``) that both start at the
    same instant. A length match is not proof of alignment, only the absence of
    the one visible sign of a mismatch."""
    skew = abs(float(caller_sec) - float(agent_sec))
    block = {
        "caller_sec": round(float(caller_sec), 3),
        "agent_sec": round(float(agent_sec), 3),
        "length_skew_sec": round(skew, 3),
        "alignment_source": ("attested" if aligned else "equal-length"
                             if skew <= PAIR_SKEW_MAX_SEC else "none"),
    }
    if skew > PAIR_SKEW_MAX_SEC and not aligned:
        raise ValueError(
            f"the two recordings differ in length by {skew:.1f} s "
            f"({caller_sec:.1f} s and {agent_sec:.1f} s) and carry no shared "
            "start time, so interruptions and delays cannot be measured. "
            "If both were recorded from the same start, pass --aligned "
            "(aligned=True); otherwise record both parties in one stereo file")
    return block


def turn_stats(active, hop: float, min_run_sec: float) -> dict:
    """One activity track's speech turns: how many runs of at least
    ``min_run_sec`` (shorter blips are clicks or noise) and the longest, in
    seconds."""
    min_run = max(1, int(round(min_run_sec / hop)))
    n = best = cur = 0
    for a in list(active) + [False]:
        if a:
            cur += 1
            continue
        if cur >= min_run:
            n += 1
            best = max(best, cur)
        cur = 0
    return {"turns": n, "longest_sec": best * hop}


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
