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
    own ``turn_end_silence_sec``.

An agent that comes back while the caller is still talking did stop for the
caller, so that stays a yield. So does a silence that runs to the end of the
recording: nothing shows that the agent went on.

``PAUSE_MAX_SEC`` is not fitted to any yield/hold clip. It is the silence that
ends a turn in ``ScanConfig.turn_end_silence_sec``: a shorter one does not.

The vendored engine is untouched. This module walks the engine's own two
activity tracks the way ``score_channels`` does, and moves on past a refused
pause, so a real yield later in the search window is still found.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Optional, Tuple

from ._engine.score import ScoreConfig, ScoreResult, _pad_adjusted, _run_vad

__all__ = ["PAUSE_MAX_SEC", "apply_pause_rule", "pause_text"]

# The scan layer's turn-ending silence (ScanConfig.turn_end_silence_sec).
PAUSE_MAX_SEC = 0.70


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


def _caller_turn_over(active, i, n, silence_frames):
    """Is frame ``i`` inside a caller silence long enough to end a turn?"""
    if active[i]:
        return False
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
) -> Tuple[ScoreResult, Optional[dict]]:
    """``(result, block)`` after the rule. ``block`` is ``None``, and ``result``
    is the object passed in, whenever no pause was refused.

    ``caller_onset_sec`` is the label given to the engine, or ``None`` when the
    engine detected the onset itself."""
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

    pauses = []
    yield_idx = None
    i = onset
    while i < search_end:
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
                and _caller_turn_over(speech, back, n, turn_over_frames)):
            pauses.append((start, back))
            i = back
            continue
        yield_idx = i
        break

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


def pause_text(block: dict) -> str:
    """``paused for 0.46 s and went on talking`` for a one-pause or longer block."""
    lengths = [f"{p['length_sec']:.2f} s" for p in block["paused_and_went_on"]]
    if len(lengths) == 1:
        return f"paused for {lengths[0]} and went on talking"
    return (f"paused {len(lengths)} times (" + ", ".join(lengths)
            + ") and went on talking")
