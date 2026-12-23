"""Is each voice clear enough on its own channel for the answer to be trusted?

Two faults of a recording make a turn-taking answer wrong without any sign:

* **too quiet**: a voice barely stands above its channel's background noise, so
  parts of it (or all of it) are below what the activity detector can hear, and
  a talk-over is missed or marked late;
* **crosstalk**: one voice is also audible on the other voice's channel, so it
  is counted as the other party talking, and a talk-over is shifted or invented.

Both are measured here on the per-frame levels ``hotato scan`` already reads,
and both are reported in one block, ``signal_check``, with one plain sentence
per fault. Pure standard-library arithmetic: the same recording always gives
the same block, with or without numpy.
"""

from __future__ import annotations

import bisect
import dataclasses
from typing import Any, Dict, List, Optional

from ._engine.audio import to_dbfs
from ._engine.vad import _percentile

__all__ = ["Leak", "steady_floor_db", "speech_over_noise_db", "find_leak",
           "without_leak", "signal_check", "is_judged",
           "MIN_SPEECH_OVER_NOISE_DB"]

# --- how far a voice stands above its noise ----------------------------------

#: The quieter part of a channel is steady noise when its 10th and 30th
#: percentile levels lie this close (the scan walk's own bar for line noise).
STEADY_SPREAD_DB = 2.0
#: Up to this spread it is still noise (traffic, wind), but a noise with bursts
#: of its own. Wider than that, the quieter part holds speech and says nothing.
UNSTEADY_SPREAD_DB = 4.0
#: A voice whose loud part stands less than this above the noise is not judged:
#: over steady noise, and over noise with bursts. Both measured, see
#: METHODOLOGY.md, "When a recording is not judged".
MIN_SPEECH_OVER_NOISE_DB = 10.0
MIN_SPEECH_OVER_BURSTS_DB = 26.0
#: A channel whose loud speech is under the activity gate (VADParams.abs_gate_db)
#: is recorded too quietly to hear most of it.
MIN_SPEECH_LEVEL_DB = -60.0
#: The loud part of a voice: the level its loudest 0.30 s reaches. 0.30 s is the
#: least speech a channel needs to be scorable at all (trust.MIN_ACTIVITY_SEC).
SPEECH_SEC = 0.30

# --- one voice on the other's channel ----------------------------------------
#
# A leak is one voice times a fixed gain, a fixed delay later. Sound only adds,
# so on a leaking channel the level NEVER falls below voice + gain while the
# other voice speaks, however much the channel's own voice talks over it; and
# whenever its own voice is silent the level sits ON voice + gain. Independent
# speech does neither: most of the time it is far below that line, and when it
# is not, it is not on it.

LEAK_MAX_LAG_SEC = 0.5
#: A frame is on the line within this many dB.
LEAK_ON_LINE_DB = 1.5
#: ... at least this share of the frames where the leak would be audible, and
LEAK_MIN_ON_LINE = 0.4
#: ... at least this share of them not below the line (by more than 3 dB).
LEAK_MIN_HELD = 0.85
LEAK_BELOW_DB = 3.0
#: At least this much audible leak before any of it is believed.
LEAK_MIN_SEC = 0.5
#: A copy at nearly the source's own level is two people, or one mono call on
#: both channels (which is its own check), not a leak (trust.LEAKAGE_ATTEN_MAX_DB).
LEAK_MAX_DB = -6.0
#: Audible: this far above the receiving channel's noise.
LEAK_AUDIBLE_DB = 6.0
#: Frames read per lag; a longer call is sampled evenly.
_LEAK_MAX_FRAMES = 3000


@dataclasses.dataclass(frozen=True)
class Leak:
    """``gain_db`` of one voice heard ``lag`` frames later on the other channel."""
    gain_db: float
    lag: int
    on_line: float
    held: float


def steady_floor_db(levels: List[float]) -> Optional[float]:
    """The level of a channel's steady background in sorted frame ``levels``,
    or None when its quieter part is not one steady level."""
    if not levels:
        return None
    lo, hi = _percentile(levels, 0.1), _percentile(levels, 0.3)
    return hi if hi - lo <= STEADY_SPREAD_DB else None


def _loud_db(levels: List[float], hop: float,
             active_frames: Optional[int] = None) -> float:
    """The level the loudest SPEECH_SEC reaches in sorted ``levels``; with less
    speech than twice that (``active_frames``), its louder half."""
    k = max(1, int(round(SPEECH_SEC / hop)))
    if active_frames:
        k = min(k, active_frames // 2 + 1)
    return levels[max(0, len(levels) - k)]


def speech_over_noise_db(rms: List[float], hop: float,
                         active_frames: Optional[int] = None) -> Optional[tuple]:
    """``(measured, needed)`` in dB: how far the loud part of a channel stands
    above its background, and how far it must to be judged. None when the
    quieter part of the channel is not background noise."""
    levels = sorted(to_dbfs(rms))
    if not levels:
        return None
    lo, hi = _percentile(levels, 0.1), _percentile(levels, 0.3)
    if hi - lo > UNSTEADY_SPREAD_DB:
        return None
    needed = (MIN_SPEECH_OVER_NOISE_DB if hi - lo <= STEADY_SPREAD_DB
              else MIN_SPEECH_OVER_BURSTS_DB)
    return max(0.0, _loud_db(levels, hop, active_frames) - hi), needed


def find_leak(src_rms: List[float], src_active: List[bool],
              rcv_rms: List[float], hop: float) -> Optional[Leak]:
    """The copy of ``src`` on ``rcv``'s channel, or None. See the rule above."""
    n = min(len(src_rms), len(src_active), len(rcv_rms))
    src, rcv = to_dbfs(src_rms[:n]), to_dbfs(rcv_rms[:n])
    frames = [i for i in range(n) if src_active[i]]
    need = max(1, int(round(LEAK_MIN_SEC / hop)))
    if len(frames) < need:
        return None
    step = max(1, -(-len(frames) // _LEAK_MAX_FRAMES))
    frames = frames[::step]
    need = max(1, need // step)
    levels = sorted(rcv)
    floor = steady_floor_db(levels)
    if floor is None:
        floor = _percentile(levels, 0.1)
    audible = max(floor + LEAK_AUDIBLE_DB, -80.0)
    best: Optional[Leak] = None
    for lag in range(int(round(LEAK_MAX_LAG_SEC / hop)) + 1):
        pairs = [(src[i], rcv[i + lag]) for i in frames if i + lag < n]
        ratios = sorted(r - s for s, r in pairs if r >= audible)
        if len(ratios) < need:
            continue
        # The tightest cluster of level differences names the gain.
        width = 2 * LEAK_ON_LINE_DB
        top, gain = 0, 0.0
        for j, lo in enumerate(ratios):
            size = bisect.bisect_right(ratios, lo + width) - j
            if size > top:
                top, gain = size, lo + LEAK_ON_LINE_DB
        if gain > LEAK_MAX_DB:
            continue
        diffs = [r - s - gain for s, r in pairs
                 if s + gain >= audible + LEAK_BELOW_DB]
        if len(diffs) < need:
            continue
        on_line = sum(1 for d in diffs if abs(d) <= LEAK_ON_LINE_DB) / len(diffs)
        held = sum(1 for d in diffs if d >= -LEAK_BELOW_DB) / len(diffs)
        if on_line < LEAK_MIN_ON_LINE or held < LEAK_MIN_HELD:
            continue
        if best is None or on_line > best.on_line:
            best = Leak(round(gain, 1), lag, round(on_line, 3), round(held, 3))
    return best


def without_leak(rcv_rms: List[float], src_rms: List[float], leak: Leak,
                 margin_db: float) -> List[float]:
    """``rcv`` with every frame the leak explains set to the channel's quiet
    level: a frame is the channel's own voice only when it is more than
    ``margin_db`` louder than the leak there. The leak's level is read over the
    neighbouring frames too, since a delay is not a whole number of frames."""
    n = min(len(rcv_rms), len(src_rms))
    g = 10.0 ** ((leak.gain_db + margin_db) / 20.0)
    quiet = _percentile(sorted(rcv_rms), 0.1)
    out = list(rcv_rms)
    for i in range(leak.lag, n):
        j = i - leak.lag
        if out[i] <= g * max(src_rms[max(0, j - 1):j + 2]):
            out[i] = min(out[i], quiet)
    return out


_OTHER = {"caller": "agent", "agent": "caller"}


def signal_check(rms_c: List[float], rms_a: List[float], hop: float, tracks,
                 *, found: int, crosstalk_refused: bool = False) -> Dict[str, Any]:
    """The ``signal_check`` block of one two-channel recording.

    ``judged`` is False when a voice was too unclear for the findings to be
    complete; then "no incidents" is not a clean result. ``message`` is that
    fault in one sentence (None when judged), and ``faults`` lists every fault
    with its channel and measured level. A clean call has none."""
    prefix = "not judged" if not found else "not fully judged"
    faults: List[Dict[str, Any]] = []

    def add(code: str, channel: str, level: Optional[float], judged: bool,
            message: str) -> None:
        faults.append({"code": code, "channel": channel,
                       "level_db": None if level is None else round(level, 1),
                       "judged": judged,
                       "message": message if judged else f"{prefix}: {message}"})

    for role, rms in (("caller", rms_c), ("agent", rms_a)):
        if role in tracks.removed:
            continue        # the leak is this channel's background, reported below
        heard = sum(getattr(tracks, role).active_trimmed)
        levels = sorted(to_dbfs(rms))
        loud = _loud_db(levels, hop, heard) if levels else 0.0
        if loud < MIN_SPEECH_LEVEL_DB:
            add("too_quiet", role, loud, False,
                f"the {role} is recorded too quiet to hear (most of the voice "
                f"is under {MIN_SPEECH_LEVEL_DB:.0f} dBFS), so an interruption "
                f"can be missed. Record the {role} louder")
            continue
        over = speech_over_noise_db(rms, hop, heard)
        if over is not None and over[0] < over[1]:
            add("too_quiet", role, over[0], False,
                f"the {role} is too quiet against the background noise "
                f"(speech {over[0]:.0f} dB above it, {over[1]:.0f} dB needed), "
                "so an interruption can be missed. Record the "
                f"{role} louder or with less noise")
    for role, leak in tracks.leaks.items():
        other = _OTHER[role]
        counted = (f"; only sound louder than that leak is counted as the {role}"
                   if role in tracks.removed else "")
        add("crosstalk", role, leak.gain_db, True,
            f"crosstalk: the {other}'s voice is also on the {role}'s channel, "
            f"{abs(leak.gain_db):.0f} dB lower{counted}. This call cannot be "
            "pinned: a contract would measure the leak too. Export each voice "
            "on its own channel")
    if crosstalk_refused and not tracks.leaks:
        add("crosstalk", "caller", None, False,
            "crosstalk: one voice is almost as loud on the other's channel, so "
            "a talk-over can be shifted or invented. Export each voice on its "
            "own channel")
    bad = [f for f in faults if not f["judged"]]
    return {"judged": not bad, "message": bad[0]["message"] if bad else None,
            "faults": faults}


def is_judged(result: dict) -> bool:
    """False when ``result`` (a scan or check result, or one of its folder rows)
    says its recording could not be judged. An older result has no such block."""
    return bool((result.get("signal_check") or {}).get("judged", True))
