"""A deterministic simulated agent and the audio renderer for the battery.

Two jobs, both offline and seeded:

1. :func:`simulate_call` plays a battery scenario's reactive caller program
   against a simulated agent PROFILE (how long it takes to stop when the caller
   cuts in, how long it waits after the caller stops, whether it stops for a
   backchannel, when it re-prompts a silent caller). It returns the two speech
   timelines. This is the ``synthetic`` target adapter: it exercises the whole
   harness end to end with no platform, no key and no network, and every result
   it produces is labelled ``origin: simulated``.
2. :func:`render_channel` / :func:`render_call` turn timelines into a
   two-channel 16-bit WAV (caller on channel 0, agent on channel 1) using the
   same syllable-modulated band-limited noise the example fixtures are rendered
   with (``examples/render_examples.py``), so the energy scorer sees speech-like
   runs with short inter-word gaps.

A fixed ``(scenario, profile, seed)`` yields byte-identical audio.
"""

from __future__ import annotations

import hashlib
import math
import random
from typing import Any, Dict, List, Optional, Tuple

from .._engine.audio import write_wav

__all__ = [
    "PROFILE_FIELDS",
    "NOMINAL_PROFILE",
    "validate_profile",
    "simulate_call",
    "render_channel",
    "render_call",
    "write_stimulus",
    "derive_seed",
]

_DT = 0.01
_FIRST_MESSAGE_AT = 0.5
_MAX_CALL_SEC = 90.0

# Every field a synthetic profile may set, with its default. ``None`` for
# ``yield_sec`` means the agent never stops when the caller cuts in; ``None`` for
# ``reprompt_sec`` means it never re-prompts a silent caller.
PROFILE_FIELDS: Dict[str, Any] = {
    "first_message_sec": 6.0,
    "reply_sec": 2.0,
    "yield_sec": 0.4,
    "endpoint_sec": 0.6,
    "stops_for_backchannel": False,
    "reprompt_sec": 4.0,
    "jitter_sec": 0.0,
}

# The nominal agent the fixed-timeline stimulus is laid out against.
NOMINAL_PROFILE: Dict[str, Any] = dict(PROFILE_FIELDS)


def validate_profile(profile: Any) -> Dict[str, Any]:
    if profile is None:
        profile = {}
    if not isinstance(profile, dict):
        raise ValueError("synthetic adapter 'profile' must be a mapping")
    unknown = sorted(set(profile) - set(PROFILE_FIELDS))
    if unknown:
        raise ValueError(f"unknown synthetic profile field(s): {unknown}")
    out = dict(PROFILE_FIELDS)
    out.update(profile)
    for key in ("first_message_sec", "reply_sec"):
        v = out[key]
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v <= 0:
            raise ValueError(f"profile.{key} must be a positive number")
    for key in ("yield_sec", "endpoint_sec", "reprompt_sec", "jitter_sec"):
        v = out[key]
        if v is None and key in ("yield_sec", "reprompt_sec"):
            continue
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v < 0:
            raise ValueError(f"profile.{key} must be a number >= 0")
    if not isinstance(out["stops_for_backchannel"], bool):
        raise ValueError("profile.stops_for_backchannel must be true or false")
    return out


def derive_seed(*parts: Any) -> int:
    text = "\x1f".join(str(p) for p in parts)
    return int(hashlib.sha256(text.encode("utf-8")).hexdigest()[:12], 16)


def simulate_call(
    sc: Dict[str, Any],
    profile: Dict[str, Any],
    *,
    seed: int,
    max_anchor_wait_sec: float,
) -> Dict[str, Any]:
    """Run ``sc``'s caller program against the simulated agent ``profile``.

    Returns ``{"caller_segments": [[s, e], ...], "agent_segments": [...],
    "duration_sec": float}``; times are seconds on a 10 ms grid."""
    p = validate_profile(profile)
    rng = random.Random(seed)
    jit = float(p["jitter_sec"])

    def jitter(x: Optional[float]) -> Optional[float]:
        if x is None:
            return None
        return max(0.0, float(x) + (rng.uniform(-jit, jit) if jit else 0.0))

    durations = list(sc["turn_durations_sec"])
    program = sc["program"]
    tail = float(sc["tail_sec"])

    caller_segs: List[List[float]] = []
    agent_segs: List[List[float]] = []
    agent_onsets: List[float] = []
    agent_ends: List[float] = []

    step_i = 0
    next_start: Optional[float] = None
    caller_cur: Optional[List[float]] = None
    last_caller_end = 0.0
    agent_cur: Optional[Dict[str, float]] = None
    last_agent_end = 0.0
    first_started = False
    pending_reply = False
    endpoint_now = jitter(p["endpoint_sec"])
    reprompt_now = jitter(p["reprompt_sec"])
    yield_deadline: Optional[float] = None
    end_time: Optional[float] = None

    def start_agent(t: float, dur: float) -> Dict[str, float]:
        agent_onsets.append(t)
        return {"start": t, "end": t + dur}

    def stop_agent(t: float) -> None:
        nonlocal agent_cur, last_agent_end
        agent_segs.append([agent_cur["start"], t])
        agent_ends.append(t)
        last_agent_end = t
        agent_cur = None

    k = 0
    while True:
        t = round(k * _DT, 2)
        k += 1
        if t >= _MAX_CALL_SEC or (end_time is not None and t >= end_time):
            break

        # --- caller ---------------------------------------------------------
        if caller_cur is not None and t >= caller_cur[1] - 1e-9:
            last_caller_end = caller_cur[1]
            # A reply is owed only when the agent is not mid-utterance (it held
            # through the caller's speech) at the caller's turn end.
            pending_reply = agent_cur is None
            endpoint_now = jitter(p["endpoint_sec"])
            reprompt_now = jitter(p["reprompt_sec"])
            caller_cur = None
            step_i += 1
            next_start = None
        if caller_cur is None and step_i < len(program) and next_start is None:
            step = program[step_i]
            anchor, delay = step["anchor"], float(step["delay_sec"])
            if anchor == "caller_end":
                next_start = last_caller_end + delay
            else:
                pool = agent_onsets if anchor == "agent_onset" else agent_ends
                hit = next((x for x in pool if x >= last_caller_end - 1e-9), None)
                if hit is not None:
                    next_start = hit + delay
                elif t - last_caller_end > max_anchor_wait_sec:
                    step_i = len(program)  # the reactive caller gives up
        if (caller_cur is None and next_start is not None
                and step_i < len(program) and t >= next_start - 1e-9):
            dur = durations[program[step_i]["turn"]]
            caller_cur = [t, round(t + dur, 2)]
            caller_segs.append(caller_cur)
            if agent_cur is not None and p["yield_sec"] is not None:
                yield_deadline = t + jitter(p["yield_sec"])
        if step_i >= len(program) and caller_cur is None and end_time is None:
            end_time = round(max(last_caller_end, t) + tail, 2)

        # --- agent ----------------------------------------------------------
        if agent_cur is not None and yield_deadline is not None and t >= yield_deadline - 1e-9:
            yield_deadline = None
            if caller_cur is not None or p["stops_for_backchannel"]:
                stop_agent(t)
                if caller_cur is None:
                    pending_reply = True
        if agent_cur is not None and t >= agent_cur["end"] - 1e-9:
            stop_agent(t)
            yield_deadline = None
        if agent_cur is None and caller_cur is None:
            quiet_since = max(last_agent_end, last_caller_end)
            if not first_started and t >= _FIRST_MESSAGE_AT:
                agent_cur = start_agent(t, float(p["first_message_sec"]))
                first_started = True
            elif pending_reply and t - last_caller_end >= endpoint_now - 1e-9:
                agent_cur = start_agent(t, float(p["reply_sec"]))
                pending_reply = False
            elif (first_started and not pending_reply and reprompt_now is not None
                    and t - quiet_since >= reprompt_now - 1e-9):
                agent_cur = start_agent(t, float(p["reply_sec"]))

    t_end = round(min(k * _DT, _MAX_CALL_SEC), 2)
    if agent_cur is not None:
        agent_segs.append([agent_cur["start"], min(agent_cur["end"], t_end)])
    if caller_cur is not None:
        caller_cur[1] = min(caller_cur[1], t_end)
    return {
        "caller_segments": [[round(s, 3), round(e, 3)] for s, e in caller_segs],
        "agent_segments": [[round(s, 3), round(e, 3)] for s, e in agent_segs],
        "duration_sec": t_end,
    }


def render_channel(sample_rate: int, total_samples: int,
                   segments: List[List[float]], seed: int,
                   noise_floor_amp: float = 0.0006) -> List[float]:
    """Syllable-modulated band-limited noise inside each segment, near-silence
    between them. The algorithm of ``examples/render_examples.py``'s
    ``render_channel`` (non-continuous mode)."""
    rng = random.Random(seed)
    buf = [0.0] * total_samples
    lp = 0.0
    alpha = 0.55
    fade = max(1, int(0.004 * sample_rate))
    for (s, e) in segments:
        seg_start = max(0, int(s * sample_rate))
        seg_end = min(total_samples, int(e * sample_rate))
        pos = seg_start
        while pos < seg_end:
            word_len = int(rng.uniform(0.22, 0.42) * sample_rate)
            gap_len = int(rng.uniform(0.03, 0.07) * sample_rate)
            wend = min(seg_end, pos + word_len)
            phase = rng.random() * math.tau
            for i in range(pos, wend):
                t = (i - seg_start) / sample_rate
                n = rng.uniform(-1.0, 1.0)
                lp = alpha * lp + (1.0 - alpha) * n
                colored = 0.7 * lp + 0.3 * (n - lp)
                env = 0.7 + 0.3 * math.sin(math.tau * 4.5 * t + phase)
                edge = min(1.0, (i - pos) / fade, (wend - i) / fade)
                buf[i] += 0.5 * env * edge * colored
            pos = wend + gap_len
    peak = max((abs(x) for x in buf), default=0.0)
    if peak > 0:
        scale = 0.6 / peak
        buf = [x * scale for x in buf]
    for i in range(total_samples):
        buf[i] += rng.uniform(-1.0, 1.0) * noise_floor_amp
    return buf


def render_call(timeline: Dict[str, Any], out_path: str, *, sample_rate: int,
                seed: int) -> Tuple[int, int]:
    """Write ``timeline`` as a two-channel WAV (caller ch 0, agent ch 1)."""
    total = int(round(float(timeline["duration_sec"]) * sample_rate))
    caller = render_channel(sample_rate, total, timeline["caller_segments"], seed + 1)
    agent = render_channel(sample_rate, total, timeline["agent_segments"], seed + 2)
    write_wav(out_path, sample_rate, [caller, agent])
    return sample_rate, total


def write_stimulus(sc: Dict[str, Any], out_path: str, *, sample_rate: int,
                   max_anchor_wait_sec: float) -> Dict[str, Any]:
    """Write the fixed-timeline caller stimulus (mono) for ``sc``: the caller's
    turns laid out against :data:`NOMINAL_PROFILE`. For capture tools that play
    a recording into a call rather than run the reactive program."""
    timeline = simulate_call(sc, NOMINAL_PROFILE, seed=0,
                             max_anchor_wait_sec=max_anchor_wait_sec)
    total = int(round(float(timeline["duration_sec"]) * sample_rate))
    caller = render_channel(sample_rate, total, timeline["caller_segments"],
                            derive_seed("stimulus", sc["id"]))
    write_wav(out_path, sample_rate, [caller])
    return timeline
