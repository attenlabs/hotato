"""Which channel of a two-channel call is the caller, and a warning when the
recording looks swapped.

No voice platform documents which channel carries the caller, and a swapped
recording turns a missed interruption into a talk-over (and a warning into a
critical) with no error. So every report states the mapping it used and why,
``--caller-channel left|right`` sets it, and :func:`swap_check` warns (never
swaps) when the audio itself looks reversed.

The swap heuristic is two rules; either one warns:

1. who speaks first: the channel mapped as the caller starts speaking at least
   ``FIRST_BY_SEC`` before the one mapped as the agent, AND it talks longer
   overall: at least ``SHAPE_RATIO`` times as long when each side has
   ``SHAPE_MIN_TURNS`` turns or more (about equal talk time in an exchange is an
   ordinary call the caller opened);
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
import math
import os
import shlex
from typing import List, Optional, Tuple

SIDES = ("left", "right")
FIRST_BY_SEC = 1.0

SHAPE_RATIO = 1.5
SHAPE_MIN_TURNS = 2

RULE = (
    "the channel mapped as the caller speaks first, at least 1.0 s before the "
    "channel mapped as the agent, and also speaks for longer overall "
    "(at least 1.5 times as long when each side has 2 or more turns); or it "
    "talks at least 1.5 times as long overall and its longest "
    "turn is at least 1.5 times the agent's longest turn, with 2 or more "
    "turns each"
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


def _channel_flag(token: str, args) -> Optional[str]:
    """The channel flag an argv token names, in full or shortened the way
    argparse allows (``--caller-chan``); None for any other token."""
    flag = token.split("=", 1)[0]
    if flag in ("--caller", "--agent") and hasattr(args, flag[2:]):
        return None  # this command has its own --caller / --agent
    if len(flag) > 2:
        for full in ("--caller-channel", "--agent-channel"):
            if full.startswith(flag):
                return full
    return None


def settle_agent_channel(args, argv: Optional[List[str]]) -> None:
    """After parsing: when the caller was put on channel 1 and ``--agent-channel``
    was not given, the agent is the other channel (0), not the default 1."""
    if not hasattr(args, "caller_channel") or not hasattr(args, "agent_channel"):
        return
    # Keep what the user chose for follow-up commands, not inferred defaults.
    args.channel_flags = []
    given = set()
    argv = argv or []
    for i, token in enumerate(argv):
        if token == "--":
            break
        flag = _channel_flag(token, args)
        if flag:
            given.add(flag)
            value = token.split("=", 1)[1:] or argv[i + 1:i + 2]
            args.channel_flags.extend([flag, *value])
    args.channel_explicit = "--caller-channel" in given
    # Naming the agent's side names the caller's too.
    args.channel_known = bool({"--caller-channel", "--agent-channel"} & set(given))
    if ("--agent-channel" not in given and isinstance(args.caller_channel, int)
            and args.caller_channel == 1 and args.agent_channel == 1):
        args.agent_channel = 0


def _at_least(value: float, threshold: float) -> bool:
    # A whole number of hops can fall just below an inclusive decimal edge.
    return value >= threshold or math.isclose(value, threshold, rel_tol=1e-12)


def swap_flag(caller_channel: Optional[int], agent_channel: Optional[int]) -> str:
    """Reverse the selected pair, keeping both tracks on multichannel input."""
    if agent_channel is None:
        return "--caller-channel (the other side)"
    if caller_channel is not None and max(caller_channel, agent_channel) > 1:
        return f"--caller-channel {agent_channel} --agent-channel {caller_channel}"
    side = side_name(agent_channel) if agent_channel in (0, 1) else str(agent_channel)
    return f"--caller-channel {side}"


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
    first_early = fc is not None and (fa is None or _at_least(fa - fc, FIRST_BY_SEC))
    # An exchange is at least SHAPE_MIN_TURNS turns on each side; a one-turn
    # clip (an agent cut off at once by an interruption) has no turn-taking
    # shape to read.
    exchange = bool(
        caller_turns and agent_turns
        and caller_turns.get("turns", 0) >= SHAPE_MIN_TURNS
        and agent_turns.get("turns", 0) >= SHAPE_MIN_TURNS)
    much_longer = _at_least(active_caller_sec, SHAPE_RATIO * active_agent_sec)
    # In an exchange "longer" needs that margin: about equal talk time is an
    # ordinary call the caller opened.
    by_first = bool(first_early and active_caller_sec > active_agent_sec
                    and (much_longer or not exchange))
    longest_caller_sec = (caller_turns or {}).get("longest_sec")
    longest_agent_sec = (agent_turns or {}).get("longest_sec")
    by_shape = bool(
        exchange and much_longer
        and _at_least(longest_caller_sec, SHAPE_RATIO * longest_agent_sec))
    suspected = by_first or by_shape
    flag = swap_flag(caller_channel, agent_channel)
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


class PairAlignmentError(ValueError):
    """Keep the reason separate for automatic merges with no override."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason + " Only if both started at the same instant, pass "
                         "--aligned (aligned=True in Python); otherwise synchronize "
                         "them first or use one stereo recording")


def pair_alignment(caller_sec: float, agent_sec: float,
                   aligned: bool = False) -> dict:
    """Check two separate one-party recordings before they are scored together.

    Returns the ``pair_alignment`` block. Raises ``ValueError`` (a refusal, exit
    2) when the lengths differ by more than ``PAIR_SKEW_MAX_SEC`` and the caller
    did not attest with ``aligned=True`` (``--aligned``) that both start at the
    same instant. A length match is not proof of alignment, only the absence of
    the one visible sign of a mismatch."""
    if not isinstance(aligned, bool):
        raise ValueError("aligned must be True or False")
    if not all(math.isfinite(t) and t >= 0 for t in (caller_sec, agent_sec)):
        raise ValueError("recording lengths must be finite and non-negative")
    # Remove subtraction noise without hiding even one sample at 192 kHz.
    skew = round(abs(caller_sec - agent_sec), 9)
    if skew > PAIR_SKEW_MAX_SEC and not aligned:
        raise PairAlignmentError(
            f"the two recordings differ in length by {skew} s "
            f"(limit {PAIR_SKEW_MAX_SEC} s; caller {caller_sec:g} s, agent "
            f"{agent_sec:g} s) and carry no shared start time. A start offset "
            "would be measured as a delay or interruption.")
    return {
        "caller_sec": round(float(caller_sec), 3),
        "agent_sec": round(float(agent_sec), 3),
        "length_skew_sec": round(skew, 3),
        "alignment_source": "attested" if aligned else "equal-length",
    }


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


def platform_why(source: str, caller: int, stack: str = "",
                 monitor: bool = False) -> str:
    """The plain line of a platform command: which side was taken as the caller
    and, when nothing said which, how to choose the other one. ``monitor run``
    has no option for the side (``monitor=True``), so its line names the
    command that has one."""
    side = side_name(caller)
    if source == "platform":
        return (f"the caller was taken as the {side} channel from how the "
                "recording was made")
    other = "left" if caller == 1 else "right"
    why = (f"the caller was taken as the {side} channel by default, because "
           "nothing here says which side is the caller; ")
    if monitor:
        why += ("monitor run has no option to change the side, so if it is the "
                "other side, check that call with: hotato check FILE "
                f"--caller-channel {other}")
    else:
        why += f"if it is the other side, add --caller-channel {other}"
    if stack == "livekit":
        # https://docs.livekit.io/reference/other/egress/api.md
        why += " (a LiveKit Egress DUAL_CHANNEL_AGENT file has the agent on the left)"
    return why


def mapping_block(caller_channel: Optional[int], agent_channel: Optional[int],
                  explicit: bool, swap: Optional[dict] = None,
                  source_note: Optional[str] = None,
                  source: Optional[str] = None, *, known: bool = False,
                  talks_most: Optional[Tuple[float, float]] = None) -> dict:
    """The ``channel_mapping`` block every report carries. ``source`` is
    ``"platform"`` (the layout is known) or ``"assumed"`` (it is not) on the
    platform commands; elsewhere it follows ``explicit``. ``talks_most``: seconds
    of talk of the caller and the agent when the trust check doubts the sides, the
    doubt for which ``hotato pin`` refuses the call."""
    if caller_channel is None:
        why = "one channel only: the caller and the agent are not separated"
    elif explicit:
        why = (f"set by --caller-channel: caller on the "
               f"{side_name(caller_channel)} channel (channel {caller_channel}), "
               f"agent on channel {agent_channel}")
    else:
        why = source_note or DEFAULT_WHY
    mapping = {
        "caller_channel": caller_channel,
        "agent_channel": agent_channel,
        "caller_side": side_name(caller_channel),
        "agent_side": side_name(agent_channel),
        "source": "flag" if explicit else (source or "default"),
        "why": why,
        "swap_check": swap,
    }
    # A folder can know an individual file's layout without changing the
    # batch's displayed source. Neither that nor a flag changes swap_check.
    # Only the default side (left) can be a guess: right was chosen by somebody.
    if (not known and caller_channel == 0 and mapping["source"] in ("default", "assumed")
            and ((swap or {}).get("suspected") or talks_most)):
        flag = swap_flag(caller_channel, agent_channel)
        mapping["advice_withheld"] = withheld_notice(
            flag, None if (swap or {}).get("suspected") else talks_most)
    return mapping


TALKS_MOST = "the side taken as the caller talks much more than the other"


def withheld_notice(flag: str, talks_most: Optional[Tuple[float, float]] = None,
                    several: bool = False) -> str:
    """Why no setting is named. ``several``: one notice for calls of which at
    least one has the talk-time doubt, so without any call's figures."""
    why = "the channels may be swapped."
    if talks_most or several:
        shown = (" in at least one of these calls" if several else
                 f" ({talks_most[0]:.1f} s against {talks_most[1]:.1f} s)")
        why = (f"{TALKS_MOST}{shown}, so the channels may be swapped. "
               "If they are not, add --caller-channel left.")
    return (f"Advice withheld until you confirm the caller's channel: {why} "
            f"If reversed, run: hotato check FILE {flag}")


ASSUMPTION = "If the left channel is the caller: "
NOISE_NOTICE = ("No setting suggested because background sound was counted as speech; "
                "listen to the moment before you change anything.")


def assumption(notice: Optional[str]) -> str:
    """Only a channel doubt makes the finding conditional on the caller's side."""
    return ASSUMPTION if notice and notice != NOISE_NOTICE else ""


def local_advice(result: dict) -> str:
    """Only the local terminal may put a path in the shared notice."""
    notice = (result.get("channel_mapping") or {}).get("advice_withheld")
    if not assumption(notice):
        return notice or ""
    path = result.get("source_path") or result.get("source") or "FILE"
    if result.get("id") and result.get("source") == result["id"]:
        path = "FILE"
    elif os.path.isabs(path):
        try:
            path = os.path.relpath(path)
        except ValueError:
            pass  # Another Windows drive or share: keep the absolute path.
    if path.startswith("-"):
        path = os.path.join(".", path)
    platforms = (result.get("fix_context") or {}).get("platforms") or []
    quoted = shlex.quote(path)
    if os.name == "nt" and quoted != path:
        quoted = f'"{path}"'  # cmd.exe does not group words in single quotes.
    return notice.replace(" FILE ", f" {quoted} ") + "".join(
        f" --platform {shlex.quote(p)}" for p in platforms)


def mapping_needs_line(m: dict, verbose: bool = False) -> bool:
    """Whether the terminal shows the channel line. The default mapping
    (caller left, agent right) is the common case and the caveat is noise on
    every run, so it prints only when the swap check suspects the channels, or
    with ``--verbose``; a mapping set by ``--caller-channel``, a one-channel
    file and a platform command (``source`` ``"platform"`` or ``"assumed"``)
    always say so. The JSON ``channel_mapping`` is unchanged."""
    if (verbose or m.get("source") not in (None, "default")
            or m.get("caller_channel") is None):
        return True
    return bool((m.get("swap_check") or {}).get("suspected")
                or m.get("swap_suspected_calls"))


def mapping_line(m: dict) -> str:
    """One terminal line for a ``channel_mapping`` block."""
    if m.get("caller_channel") is None:
        return "  channels: one channel, caller and agent not separated"
    return (f"  channels: caller = {m['caller_side']} (channel "
            f"{m['caller_channel']}), agent = {m['agent_side']} (channel "
            f"{m['agent_channel']}); {m['why']}")
