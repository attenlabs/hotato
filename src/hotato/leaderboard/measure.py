"""Measure one captured call against its battery scenario.

Everything here is read from the two-channel audio with hotato's energy scorer
(:func:`hotato._engine.score.score_channels`, default :class:`ScoreConfig`):

1. The caller turns are found on the caller channel (activity runs closer than
   ``segment_merge_gap_sec`` are one turn). The count must equal the scenario's
   scripted turns, otherwise the capture is ``not_scorable`` -- a missing or
   extra caller turn means the program did not run as written.
2. Each probe is scored at its turn's measured onset:

   * ``yield``  -- ``yielded``, ``time_to_yield_sec``, ``talk_over_sec``
     (scorable only when the agent was talking at the caller's onset);
   * ``hold``   -- ``held`` (the agent did NOT yield to a backchannel; same
     precondition);
   * ``reply``  -- ``response_gap_sec`` (caller turn end to the agent's next
     onset) and ``cut_in`` (the agent started before the caller finished);
   * ``pause``  -- ``pause_held`` (no agent speech inside the caller's mid-turn
     pause, between this turn's end and the next turn's onset);
   * ``reprompt`` -- ``reprompted`` and ``reprompt_gap_sec`` (from the end of the
     agent's reply to its next onset while the caller stays silent, within
     ``reprompt_window_sec``).

No value is invented: a signal the audio does not carry is ``None`` with a
reason, never a guess.
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional, Tuple

from .._engine.audio import frame_rms
from .._engine.score import ScoreConfig, score_channels
from .._engine.vad import energy_vad
from ..core import _read_wav

__all__ = ["measure_capture", "caller_turns"]


def _vad(samples, sample_rate: int, cfg: ScoreConfig, params):
    rms, hop = frame_rms(samples, sample_rate, cfg.frame_ms, cfg.hop_ms)
    return energy_vad(rms, hop, params)


def _runs(active: List[bool]) -> List[Tuple[int, int]]:
    """Half-open ``[start, end)`` frame runs of True."""
    out = []
    i, n = 0, len(active)
    while i < n:
        if active[i]:
            j = i
            while j < n and active[j]:
                j += 1
            out.append((i, j))
            i = j
        else:
            i += 1
    return out


def caller_turns(trimmed: List[bool], hop: float, *, merge_gap_sec: float,
                 min_run_sec: float) -> List[Tuple[float, float]]:
    """Caller turns as ``(onset_sec, end_sec)`` from the trimmed activity track."""
    merge = max(1, int(round(merge_gap_sec / hop)))
    min_frames = max(1, int(round(min_run_sec / hop)))
    merged: List[List[int]] = []
    for s, e in _runs(trimmed):
        if merged and s - merged[-1][1] < merge:
            merged[-1][1] = e
        else:
            merged.append([s, e])
    return [(round(s * hop, 3), round(e * hop, 3)) for s, e in merged
            if e - s >= min_frames]


def _any_run_in(trimmed: List[bool], lo: int, hi: int, min_frames: int) -> bool:
    run = 0
    for k in range(max(0, lo), min(hi, len(trimmed))):
        if trimmed[k]:
            run += 1
            if run >= min_frames:
                return True
        else:
            run = 0
    return False


def _probe(kind: str, turn: int, turns, caller_samples, agent_samples, sr: int,
           cfg: ScoreConfig, agent_trimmed: List[bool], hop: float,
           duration: float, constants: Dict[str, Any]) -> Dict[str, Any]:
    onset, end = turns[turn]
    row: Dict[str, Any] = {"turn": turn, "kind": kind, "caller_onset_sec": onset,
                           "caller_end_sec": end, "status": "scored", "metrics": {}}
    min_frames = max(1, int(round(cfg.onset_min_run_sec / hop)))

    if kind == "pause":
        nxt = turns[turn + 1][0]
        spoke = _any_run_in(agent_trimmed, int(round(end / hop)),
                            int(round(nxt / hop)), min_frames)
        row["pause_sec"] = round(nxt - end, 3)
        row["metrics"] = {"pause_held": not spoke}
        return row

    res = score_channels(caller_samples, agent_samples, sr,
                         caller_onset_sec=onset, cfg=cfg)
    lat = res.signals.get("latency", {})
    if kind in ("yield", "hold"):
        if not res.agent_talking_at_onset:
            row["status"] = "not_scorable"
            row["reason"] = "agent was not talking at the caller's onset"
            return row
        if kind == "yield":
            row["metrics"] = {
                "yielded": bool(res.did_yield),
                "time_to_yield_sec": res.time_to_yield_sec,
                "talk_over_sec": res.talk_over_sec,
            }
        else:
            row["metrics"] = {"held": not res.did_yield}
        return row

    gap = lat.get("response_gap_sec")
    premature = lat.get("premature_start_sec")
    if kind == "reply":
        if gap is None and not premature:
            row["status"] = "not_scorable"
            row["reason"] = "no agent response onset after the caller's turn"
            return row
        row["metrics"] = {
            "response_gap_sec": gap,
            "cut_in": bool(premature and premature > 0),
        }
        return row

    # reprompt
    if gap is None and not premature:
        row["status"] = "not_scorable"
        row["reason"] = "no agent reply to measure a re-prompt from"
        return row
    reply_onset = end + gap if gap is not None else end - premature
    quiet = max(1, int(round(float(constants["reprompt_quiet_sec"]) / hop)))
    i = int(round(reply_onset / hop))
    n = len(agent_trimmed)
    while i < n and not agent_trimmed[i]:
        i += 1
    reply_end = None
    while i < n:
        if not agent_trimmed[i]:
            j = i
            while j < n and not agent_trimmed[j]:
                j += 1
            if j - i >= quiet or j >= n:
                reply_end = i
                break
            i = j
        else:
            i += 1
    window = float(constants["reprompt_window_sec"])
    if reply_end is None or reply_end * hop + window > duration + 1e-9:
        row["status"] = "not_scorable"
        row["reason"] = "recording ends before the re-prompt window closes"
        return row
    hi = int(round((reply_end * hop + window) / hop))
    nxt = next((k for k in range(reply_end, min(hi, n)) if agent_trimmed[k]), None)
    row["reply_end_sec"] = round(reply_end * hop, 3)
    row["metrics"] = {
        "reprompted": nxt is not None,
        "reprompt_gap_sec": round((nxt - reply_end) * hop, 3) if nxt is not None else None,
    }
    return row


def measure_capture(sc: Dict[str, Any], wav_path: str, *, constants: Dict[str, Any],
                    caller_channel: int = 0, agent_channel: int = 1,
                    cfg: Optional[ScoreConfig] = None) -> Dict[str, Any]:
    """Score every probe of scenario ``sc`` on the capture at ``wav_path``."""
    cfg = cfg or ScoreConfig()
    try:
        signal = _read_wav(wav_path)
    except (OSError, ValueError) as exc:
        # Name the recording by file name only: a results file never carries a
        # machine-specific path.
        reason = str(exc).replace(wav_path, os.path.basename(wav_path))
        return {"status": "not_scorable", "reason": reason, "probes": []}
    if signal.num_channels <= max(caller_channel, agent_channel):
        return {"status": "not_scorable",
                "reason": (f"needs two separate channels; the file has "
                           f"{signal.num_channels}"),
                "probes": []}
    sr = signal.sample_rate
    caller_samples = signal.get(caller_channel)
    agent_samples = signal.get(agent_channel)
    caller = _vad(caller_samples, sr, cfg, cfg.caller_vad)
    agent = _vad(agent_samples, sr, cfg, cfg.agent_vad)
    hop = caller.hop_sec
    turns = caller_turns(caller.active_trimmed, hop,
                         merge_gap_sec=float(constants["segment_merge_gap_sec"]),
                         min_run_sec=cfg.onset_min_run_sec)
    expected = len(sc["scenario"]["caller"]["script"])
    out: Dict[str, Any] = {
        "caller_turns_sec": [list(t) for t in turns],
        "duration_sec": round(signal.duration_sec, 3),
    }
    if len(turns) != expected:
        out.update(status="not_scorable", probes=[],
                   reason=(f"found {len(turns)} caller turn(s) on the caller "
                           f"channel; the scenario scripts {expected}"))
        return out
    probes = [
        _probe(p["kind"], p["turn"], turns, caller_samples, agent_samples, sr,
               cfg, agent.active_trimmed, hop, signal.duration_sec, constants)
        for p in sc["probes"]
    ]
    out["status"] = "scored"
    out["probes"] = probes
    return out
