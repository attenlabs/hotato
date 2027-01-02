"""Paused and went on: the third answer beside "yielded" and "kept talking".

The engine counts any agent silence of about a third of a second, with the
caller nearby, as a yield. People and voice agents also pause that long in the
middle of a turn, so a speaker who paused, heard "mm-hm" and carried on was
measured as having given up the floor.

The rule here refuses such a silence as a yield only when all three hold:

  * the agent was talking before it and talks again after it;
  * it is shorter than ``PAUSE_MAX_SEC``;
  * when the agent comes back, the caller's turn is already over: the caller is
    silent there, and that silence is long enough to end a turn by the scorer's
    own ``turn_end_silence_sec``. The last ``PAUSE_TAIL_SEC`` of the caller's
    sound counts as over when the agent talks on past it: a next sentence that
    begins while a "right" is still dying away is not a stop for the caller. A
    sound on the agent's channel that ends with the caller's is a leaked copy of
    the caller, not the agent going on.

An agent that comes back while the caller is still talking did stop for the
caller, so that stays a measured yield. A critical overlap after that stop
is separate evidence against passing a yield test.

``PAUSE_MAX_SEC`` is not fitted to any yield/hold clip. It is the silence that
ends a turn in ``ScanConfig.turn_end_silence_sec``: a shorter one does not.
``PAUSE_TAIL_SEC`` is not fitted either. It is ``ScanConfig.same_start_sec``, the
shortest time taken for a reaction to speech.

The vendored engine is untouched. This module walks the engine's own two
activity tracks the way ``score_channels`` does, and moves on past a refused
pause, so a real yield later in the search window is still found.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Optional, Tuple

from ._engine.score import ScoreConfig, ScoreResult, _caller_turn_end_idx, _pad_adjusted, _run_vad

__all__ = ["PAUSE_MAX_SEC", "PAUSE_TAIL_SEC", "apply_pause_rule", "pause_text",
           "resumed_text"]

# The scan layer's turn-ending silence (ScanConfig.turn_end_silence_sec).
PAUSE_MAX_SEC = 0.70
# How long the caller's last sound may still run when the agent comes back
# (ScanConfig.same_start_sec).
PAUSE_TAIL_SEC = 0.20
# Same trimmed-track ceiling as check's TALK-OVER incidents (see autopsy).
TALK_OVER_CRITICAL_SEC = 0.815


def _run_end(active, i, n, value):
    while i < n and bool(active[i]) is value:
        i += 1
    return i


def _agent_back_idx(active, i, n, min_run):
    """First frame of the next agent run of at least ``min_run`` frames (or one
    that reaches the end of the recording); ``n`` when there is none."""
    while i < n:
        i = _run_end(active, i, n, False)
        end = _run_end(active, i, n, True)
        if i < n and (end - i >= min_run or end >= n):
            return i
        i = end
    return n


def _caller_turn_over(active, i, n, silence_frames, tail_frames=0, agent=None):
    """Is frame ``i`` inside a caller silence long enough to end a turn, or at
    most ``tail_frames`` before one? Before one, the sound on the ``agent`` track
    must run on past the caller's: a leaked copy of the caller's voice ends with
    the caller, and is no agent that went on."""
    if active[i]:
        end = _run_end(active, i, n, True)
        if end - i > tail_frames or (agent is not None and _run_end(agent, i, n, True) <= end):
            return False
        if end >= n:
            return True
        i = end
    start = i
    while start > 0 and not active[start - 1]:
        start -= 1
    end = _run_end(active, i, n, False)
    return end >= n or end - start >= silence_frames


def apply_pause_rule(
    result: ScoreResult,
    caller_samples,
    agent_samples,
    sample_rate: int,
    *,
    caller_onset_sec: Optional[float] = None,
    cfg: Optional[ScoreConfig] = None,
    tail_sec: float = PAUSE_TAIL_SEC,
    short_pauses_yield: bool = False,
) -> Tuple[ScoreResult, Optional[dict]]:
    """``(result, block)`` after the rule. ``block`` is ``None`` whenever no
    pause was refused. Older pins retain the engine's first stop but still
    check for a critical overlap after it.

    ``caller_onset_sec`` is the label given to the engine, or ``None`` when the
    engine detected the onset itself. ``tail_sec`` is ``PAUSE_TAIL_SEC``, or 0
    for a contract pinned before the rule had it."""
    if not result.did_yield:
        return result, None
    if cfg is None:
        cfg = ScoreConfig()
    caller = _run_vad(caller_samples, sample_rate, cfg, cfg.caller_vad)
    agent = _run_vad(agent_samples, sample_rate, cfg, cfg.agent_vad)
    hop = caller.hop_sec
    talking, speech = agent.active_trimmed, caller.active_trimmed
    n = min(len(talking), len(speech))

    def frames(sec, least=1):
        return max(least, int(round(sec / hop)))

    onset_sec = result.caller_onset_sec if caller_onset_sec is None else caller_onset_sec
    onset = max(0, min(int(round(max(0.0, onset_sec) / hop)), n - 1))
    search_end = min(n, onset + int(round(cfg.max_search_sec / hop)))
    yield_frames = frames(_pad_adjusted(cfg.yield_hangover_sec, agent))
    turn_over_frames = frames(_pad_adjusted(cfg.turn_end_silence_sec, caller))
    grace = frames(cfg.caller_proximity_sec)
    min_run = frames(cfg.onset_min_run_sec)
    max_pause = frames(PAUSE_MAX_SEC)
    tail = frames(tail_sec, least=0)

    pauses = []
    yield_idx = None
    i = onset
    while not short_pauses_yield and i < search_end:
        if talking[i]:
            i += 1
            continue
        start = i
        while start > 0 and not talking[start - 1]:
            start -= 1
        # The engine's own test, step for step: look yield_frames into the
        # silence, then ask whether the caller was active around the entry.
        j = i
        while j < n and not talking[j]:
            j += 1
            if j - start >= yield_frames:
                break
        near = range(max(0, i - grace), min(len(caller.active), i + grace))
        if j - start < yield_frames or not any(caller.active[k] for k in near):
            i = j + 1
            continue
        back = _agent_back_idx(talking, i, n, min_run)
        if (start > 0 and back < n and back - start < max_pause
                and _caller_turn_over(speech, back, n, turn_over_frames, tail, talking)):
            pauses.append((start, back))
            i = back
            continue
        yield_idx = i
        break

    if not pauses:
        yield_idx = onset + frames(result.time_to_yield_sec, least=0)
    if yield_idx is not None:
        # What a talk-over is comes from `hotato check`: a breath or a comma pause
        # of either side does not end it. Its length here is only the time both are
        # heard, so a pause near the end of the turn cannot fail an agent. It ends
        # with this caller turn: the length of a later reply does not count.
        from .scan import ScanConfig, _agent_floor, _bridged

        bridge = frames(ScanConfig().burst_bridge_sec)
        caller_floor = _bridged(speech, bridge)
        agent_floor = _agent_floor(
            talking, agent.active, bridge, frames(cfg.yield_hangover_sec))
        end = _caller_turn_end_idx(speech, onset, turn_over_frames, n)
        longest = run = 0
        for k in range(yield_idx, n if end is None else end):
            if not (agent_floor[k] and caller_floor[k]):
                run = 0
            run += talking[k] and speech[k]
            longest = max(longest, run)
        overlap = round(longest * hop, 3)
        if overlap > TALK_OVER_CRITICAL_SEC:
            result = replace(result, signals={**result.signals, "resumed_overlap_sec": overlap})

    if not pauses:
        return result, None

    did_yield = yield_idx is not None
    time_to_yield = round((yield_idx - onset) * hop, 3) if did_yield else None
    overlap_end = yield_idx if did_yield else search_end
    talk_over = round(
        sum(1 for k in range(onset, overlap_end) if speech[k] and talking[k]) * hop, 3)
    block = {
        "paused_and_went_on": [
            {"start_sec": round(s * hop, 3), "length_sec": round((e - s) * hop, 3)}
            for s, e in pauses
        ],
        "max_pause_sec": PAUSE_MAX_SEC,
        # What the engine reads when every such silence counts as a yield.
        "counted_as_yield": {
            "did_yield": result.did_yield,
            "time_to_yield_sec": result.time_to_yield_sec,
            "talk_over_sec": result.talk_over_sec,
        },
    }
    signals = {
        **result.signals,
        "barge_in": {
            "did_yield": did_yield,
            "time_to_yield_sec": time_to_yield,
            "talk_over_sec": talk_over,
        },
    }
    return replace(result, did_yield=did_yield, time_to_yield_sec=time_to_yield,
                   talk_over_sec=talk_over, signals=signals), block


def resumed_text(sec: float) -> str:
    """The one wording for a critical talk-over after the agent had stopped."""
    return (f"stopped, then talked over the caller again for {sec:.2f}s "
            f"(limit {TALK_OVER_CRITICAL_SEC:g}s)")


def pause_text(block: dict) -> str:
    """``paused for 0.46 s and went on talking`` for a one-pause or longer block."""
    lengths = [f"{p['length_sec']:.2f} s" for p in block["paused_and_went_on"]]
    if len(lengths) == 1:
        return f"paused for {lengths[0]} and went on talking"
    return (f"paused {len(lengths)} times (" + ", ".join(lengths)
            + ") and went on talking")
