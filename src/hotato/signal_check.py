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
import functools
import math
import operator
from typing import Any, Callable, Dict, List, Optional

from ._engine.audio import to_dbfs
from ._engine.vad import _percentile

__all__ = ["Leak", "steady_floor_db", "speech_over_noise_db", "is_voice",
           "find_leak", "without_leak", "signal_check", "is_judged",
           "noise_counted", "voices_leak", "MIN_SPEECH_OVER_NOISE_DB"]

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
#: Where a channel's background is looked for: the 10th to 30th percentile of
#: its levels. One party who talks nearly all the time fills that too, so a
#: stretch that is itself a voice is no background, and the quietest part below
#: it is read instead.
BACKGROUND_BANDS = ((0.1, 0.3), (0.02, 0.08))
#: Sound this far below a channel's loud part is never heard as speech by itself
#: (ScanConfig.speech_range_db). A silence that quiet counts as active only where
#: the detector bridges the gap between two words.
HEARD_RANGE_DB = 30.0
#: A stretch is a voice when this share of its frames repeats at a voice's pitch
#: (80 to 400 Hz) this strongly. Measured on labelled speech, meeting speech and
#: made noise (white, pink, low rumble, mains hum): noise reaches 0.10, speech
#: starts at 0.33 (one far microphone: 0.13).
VOICED_SHARE = 0.25
VOICED_CORR = 0.35
#: One voice and nothing else: this share. Chatter reaches 0.80 (a made-up buzz of
#: five steady voices 0.90), one voice that never pauses 1.00.
ONE_VOICE_SHARE = 0.95
#: The stretch right after a stop, and what shows it to be speech, not background.
#: Its middle level over the channel's quietest: at most 7 dB in noise and chatter
#: after a true stop, 8.5 dB and more in echoing speech. Its spread: 1 to 2 dB in
#: steady noise, 7 dB and more in speech.
AFTER_STOP_SEC = (0.05, 0.7)
AFTER_STOP_OVER_QUIETEST_DB = 8.0
AFTER_STOP_SPREAD_DB = 7.0
_VOICED_FRAMES = 60

#: A lasting sound under a voice (:func:`background_under_db`): levels are read
#: over blocks this long, at least ten of them; the sound is there in
#: this share of all frames, and at most this far under the loud blocks. Set on
#: made-up channels, see METHODOLOGY.md.
BACKGROUND_BLOCK_SEC = 0.5
BACKGROUND_MIN_SHARE = 0.95
BACKGROUND_RANGE_DB = 22.0
#: ... and this share of it has a voice's pitch, which noise does not have.
BACKGROUND_VOICED_SHARE = 0.15
#: ... and this share of it was counted as talking. On made-up calls with a hum or a
#: crowd, incidents had changed in 80 of the 84 calls over it.
BACKGROUND_HEARD_SHARE = 0.25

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
#: Louder than this a copy is as loud as people are, and two of them talking can
#: meet the share above by chance (up to 0.90 in clean calls; leaks: from 0.96).
LEAK_LOUD_DB = -6.0
LEAK_MIN_HELD_LOUD = 0.93
#: At least this much audible leak before any of it is believed.
LEAK_MIN_SEC = 0.5
#: A copy at the source's own level is one mono call on both channels, which is
#: its own check.
LEAK_MAX_DB = -1.0
#: Under a leak only a voice louder than it can be heard. The call is judged
#: when this party's own speech stands this far above the leak: then a sentence
#: 12 dB quieter than usual is still 6 dB over it. Otherwise nobody can say
#: whether a quieter voice was there. A call in which nothing was found after a
#: leak was taken out is never judged: the leak may be what hid it.
MIN_SPEECH_OVER_LEAK_DB = 18.0
#: Audible: this far above the receiving channel's noise.
LEAK_AUDIBLE_DB = 6.0
#: Frames read per lag; a longer call is sampled evenly.
_LEAK_MAX_FRAMES = 3000


@dataclasses.dataclass(frozen=True)
class Leak:
    """One voice heard ``lag`` frames later on the other channel. ``gain_db``
    is the gain it is taken out with (it covers the frames the copy reaches);
    ``level_db`` is the level to report."""
    gain_db: float
    lag: int
    on_line: float
    held: float
    level_db: float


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


def is_voice(windows: List[List[float]], sample_rate: int,
             share: float = VOICED_SHARE) -> bool:
    """Do these short stretches of samples hold a voice, or noise? A voice
    repeats itself at its pitch; noise does not, and mains hum is too low."""
    step = max(1, round(sample_rate / 8000))
    rate = sample_rate / step
    lags = range(max(1, int(0.0025 * rate)), int(0.0125 * rate) + 1)
    voiced, need = 0, share * len(windows)
    for win in windows:
        x = [sum(win[i:i + step]) for i in range(0, len(win) - step + 1, step)]
        # The difference takes the weight off the low end, where rumble is.
        x = [b - a for a, b in zip(x, x[1:])]
        energy = [0.0]
        for v in x:
            energy.append(energy[-1] + v * v)
        n = len(x)
        for lag in lags:
            if lag >= n:
                break
            both = energy[n - lag] * (energy[n] - energy[lag])
            if both > 0 and (sum(map(operator.mul, x, x[lag:]))
                             >= VOICED_CORR * both ** 0.5):
                voiced += 1
                break
        if voiced and voiced >= need:
            return True
    return False


def speech_over_noise_db(
        rms: List[float], hop: float, active: Optional[List[bool]] = None,
        voice_at: Optional[Callable[[List[int]], bool]] = None) -> Optional[tuple]:
    """``(measured, needed, counted)``: how many dB the loud part of a channel
    stands above its background, how many it must to be judged, and whether the
    background was itself counted as speech (``active`` is what was). None when
    the background cannot be measured.

    ``voice_at(frames)`` says whether those frames hold a voice. It is asked
    only when the channel would otherwise be called too noisy: a party who
    talks nearly all the time leaves no silence to measure, and a voice is not
    its own noise."""
    db = to_dbfs(rms)
    levels = sorted(db)
    if not levels:
        return None
    loud = _loud_db(levels, hop, sum(active) if active else None)
    mixed = False
    for low, high in BACKGROUND_BANDS:
        lo, hi = _percentile(levels, low), _percentile(levels, high)
        if hi - lo > (STEADY_SPREAD_DB if mixed else UNSTEADY_SPREAD_DB):
            # Speech and background together: only the quietest part can say
            # more, and only when it is flat.
            mixed = True
            continue
        needed = (MIN_SPEECH_OVER_NOISE_DB if hi - lo <= STEADY_SPREAD_DB
                  else MIN_SPEECH_OVER_BURSTS_DB)
        over = max(0.0, loud - hi)
        frames = [i for i, d in enumerate(db) if lo <= d <= hi]
        counted = bool(active) and over < HEARD_RANGE_DB and 2 * sum(active[i] for i in frames) > len(frames)
        if mixed and not counted:
            return None
        if (over >= needed and not counted) or voice_at is None:
            return over, needed, False
        if not voice_at(frames[::max(1, len(frames) // _VOICED_FRAMES)]):
            return over, needed, counted
    return None


def background_under_db(
        rms: List[float], hop: float,
        voice_at: Optional[Callable[..., bool]],
        heard: List[bool]) -> Optional[float]:
    """How many dB a lasting quieter sound with a pitch, such as other people
    talking or a hum, lies under the voice on this channel. None without clear
    evidence of one, for noise, which :func:`speech_over_noise_db` judges, and when
    little of it was counted as talking (``heard``). ``voice_at(frames, share)``
    says whether this share of them has a pitch.

    Voices that leave pauses are missed, and so is a crowd too dense to have a
    pitch; see METHODOLOGY.md."""
    width = max(1, round(BACKGROUND_BLOCK_SEC / hop))
    # Mean power over half a second evens out syllables.
    blocks = sorted(sum(x * x for x in rms[i:i + width]) / width
                    for i in range(0, len(rms) - width + 1, width))
    tail = len(blocks) // 10
    if voice_at is None or not tail:
        return None
    low, high = blocks[tail] ** 0.5, blocks[-1 - tail] ** 0.5
    if not low or high < 2 * low:
        return None
    # Someone who hardly pauses still dips between syllables; a crowd does not.
    gate = max(low / 2, 10.0 ** (MIN_SPEECH_LEVEL_DB / 20.0),
               high * 10.0 ** (-BACKGROUND_RANGE_DB / 20.0))
    if sum(x >= gate for x in rms) < BACKGROUND_MIN_SHARE * len(rms):
        return None
    frames = [i for i, x in enumerate(rms) if gate <= x <= 1.5 * low]
    if sum(heard[i] for i in frames) < BACKGROUND_HEARD_SHARE * len(frames):
        return None
    if not voice_at(frames[::max(1, len(frames) // _VOICED_FRAMES)],
                    BACKGROUND_VOICED_SHARE):
        return None
    return 10.0 * math.log10(high * high / (low * low) - 1.0)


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
        top, gain, level = 0, 0.0, 0.0
        for j, lo in enumerate(ratios):
            size = bisect.bisect_right(ratios, lo + width) - j
            if size > top:
                top, gain = size, lo + LEAK_ON_LINE_DB
                level = ratios[j + size // 2]
        if gain > LEAK_MAX_DB:
            continue
        diffs = [r - s - gain for s, r in pairs
                 if s + gain >= audible + LEAK_BELOW_DB]
        if len(diffs) < need:
            continue
        on_line = sum(1 for d in diffs if abs(d) <= LEAK_ON_LINE_DB) / len(diffs)
        held = sum(1 for d in diffs if d >= -LEAK_BELOW_DB) / len(diffs)
        least = LEAK_MIN_HELD_LOUD if gain > LEAK_LOUD_DB else LEAK_MIN_HELD
        if on_line < LEAK_MIN_ON_LINE or held < least:
            continue
        if best is None or on_line > best.on_line:
            best = Leak(round(gain, 1), lag, round(on_line, 3), round(held, 3),
                        round(level, 1))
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


def _over_leak_db(rms: List[float], active: List[bool], src_rms: List[float],
                  src_active: List[bool], leak: Leak) -> Optional[float]:
    """How far a party's own speech stands above the leak on its channel, both
    at the 75th percentile of the frames that hold them. ``rms`` and ``active``
    are the channel with the leak taken out."""
    own = sorted(d for d, on in zip(to_dbfs(rms), active) if on)
    other = sorted(d for d, on in zip(to_dbfs(src_rms), src_active) if on)
    if not own or not other:
        return None
    # Subtract the voice levels first: equal voices must give exactly -gain,
    # not e.g. 17.999999999999996 dB at the inclusive 18 dB limit.
    return _percentile(own, 0.75) - _percentile(other, 0.75) - leak.gain_db


def _left_out(before: List[bool], after: List[bool], hop: float) -> List[List[float]]:
    """``[start, end]`` in seconds of each stretch active in ``before`` only;
    stretches less than 0.3 s apart are one."""
    spans: List[List[float]] = []
    for i, (b, a) in enumerate(zip(before, after)):
        if b and not a:
            if spans and i * hop - spans[-1][1] < 0.3:
                spans[-1][1] = (i + 1) * hop
            else:
                spans.append([i * hop, (i + 1) * hop])
    return [[round(x, 2) for x in s] for s in spans]


def signal_check(rms_c: List[float], rms_a: List[float], hop: float, tracks,
                 *, found: int, overlaps: Optional[int] = None,
                 crosstalk_refused: bool = False,
                 voice_at: Optional[Callable[..., bool]] = None,
                 taken_out: bool = True) -> Dict[str, Any]:
    """The ``signal_check`` block of one two-channel recording.

    ``judged`` is False when a voice was too unclear for the findings to be
    complete; then "no incidents" is not a clean result. ``message`` is that
    fault in one sentence (None when judged), and ``faults`` lists every fault
    with its channel and measured level. A clean call has none. ``overlaps`` is
    how many of the findings are interruptions (default: all of them): a silence
    found in a leaked call says nothing about a quiet voice. ``taken_out``
    is False when the answer was measured on the recording as it is, leak
    included. The fault ``noise_left_out`` says that sound without a voice's
    pitch was taken off the caller's track (``scan.without_pitchless``): a
    whisper goes with it, so a call with nothing else to report did not pass. Its
    ``left_out`` lists where, as ``[start, end]`` in seconds."""
    prefix = "not judged" if not found else "not fully judged"
    overlaps = found if overlaps is None else overlaps
    faults: List[Dict[str, Any]] = []

    def add(code: str, channel: str, level: Optional[float], judged: bool,
            message: str, **more: Any) -> None:
        faults.append({"code": code, "channel": channel,
                       "level_db": None if level is None else round(level, 1),
                       "judged": judged,
                       "message": message if judged else f"{prefix}: {message}", **more})

    for role, rms in (("caller", rms_c), ("agent", rms_a)):
        if role in tracks.removed:
            continue        # the leak is this channel's background, reported below
        # What was taken out as noise still counts here: a voice under it is hard
        # to hear, so the call is judged as strictly as before.
        noisy = tracks.noisy if role == "caller" else None
        heard = (noisy or getattr(tracks, role)).active_trimmed
        levels = sorted(to_dbfs(rms))
        loud = _loud_db(levels, hop, sum(heard)) if levels else 0.0
        if loud < MIN_SPEECH_LEVEL_DB:
            add("too_quiet", role, loud, False,
                f"the {role} is recorded too quiet to hear (most of the voice "
                f"is under {MIN_SPEECH_LEVEL_DB:.0f} dBFS), so an interruption "
                f"can be missed. Record the {role} louder")
            continue
        over = speech_over_noise_db(
            rms, hop, heard,
            None if voice_at is None else functools.partial(voice_at, role))
        noise = {"noise_counted": True} if over is not None and over[2] else {}
        if over is not None and over[0] < over[1]:
            add("too_quiet", role, over[0], False,
                f"the {role} is too quiet against the background noise "
                f"(speech {over[0]:.0f} dB above it, {over[1]:.0f} dB needed), "
                "so an interruption can be missed. Record the "
                f"{role} louder or with less noise", **noise)
        elif over is not None and over[2]:
            add("too_quiet", role, over[0], False,
                f"the noise on the {role}'s channel is so loud that it is counted "
                "as talking, so an incident can be missed or invented. Record "
                f"the {role} with less noise", **noise)
        elif noisy:
            add("noise_left_out", role, None, False,
                f"{tracks.noise_sec:.1f} s of noise on the {role}'s channel is as loud "
                "as talking and was left out, so a whisper or a quiet word can be "
                f"missed. Record the {role} with less noise",
                left_out=_left_out(heard, tracks.caller.active_trimmed, hop))
        elif role not in tracks.leaks:
            under = background_under_db(
                rms, hop, None if voice_at is None else functools.partial(voice_at, role), heard)
            if under is not None:
                add("background_sound", role, -under, True,
                    f"a lasting sound behind the {role}, such as other people "
                    f"talking or a hum, is about {under:.0f} dB quieter than the {role} and "
                    "can be counted as talking, so an incident can be moved or "
                    "invented. Listen before you act on one", noise_counted=True)
    raw = {"caller": rms_c, "agent": rms_a}
    for role, leak in tracks.leaks.items():
        other = _OTHER[role]
        said = (f"crosstalk: the {other}'s voice is also on the {role}'s channel, "
                f"{abs(leak.level_db):.0f} dB lower")
        over = None if role in tracks.buried else _over_leak_db(
            tracks.rms[role], getattr(tracks, role).active_trimmed,
            raw[other], getattr(tracks, other).active_trimmed, leak)
        if (over is None or over < MIN_SPEECH_OVER_LEAK_DB
                or (role in tracks.removed and not overlaps)):
            add("crosstalk", role, leak.level_db, False,
                f"{said}. The {role} is heard only when clearly louder than "
                "that, so an interruption can be missed. Export each voice on "
                "its own channel")
            continue
        counted = ("" if role not in tracks.removed else
                   f"; only sound louder than that leak is counted as the {role}"
                   if taken_out else f", and is counted as the {role} here")
        add("crosstalk", role, leak.level_db, True,
            f"{said}{counted}. This call cannot be "
            "pinned: a saved test would measure the leak too. Export each voice "
            "on its own channel")
    if crosstalk_refused and not tracks.leaks:
        add("crosstalk", "caller", None, False,
            "crosstalk: one voice is almost as loud on the other's channel, so "
            "a talk-over can be shifted or invented. Export each voice on its "
            "own channel")
    bad = [f for f in faults if not f["judged"]]
    return {"judged": not bad, "message": bad[0]["message"] if bad else None,
            "faults": faults}


def voices_leak(result: dict) -> bool:
    """True when one voice was heard on both channels of ``result``."""
    return any(f["code"] == "crosstalk" for f in
               (result.get("signal_check") or {}).get("faults") or [])


def noise_counted(result: dict) -> bool:
    """True when the noise on a channel of ``result`` was itself counted as
    talking: an interruption found there may be the noise. Also when the scan
    left such noise out, since a saved test counts it."""
    return any(f.get("noise_counted") or f["code"] == "noise_left_out" for f in
               (result.get("signal_check") or {}).get("faults") or [])


def is_judged(result: dict) -> bool:
    """False when ``result`` (a scan or check result, or one of its folder rows)
    says its recording could not be judged. An older result has no such block."""
    return bool(result.get("judged", True)
                and (result.get("signal_check") or {}).get("judged", True))


def refusal_reason(event: dict) -> str:
    """Share-safe labels only. Never quote free text from a saved run."""
    check = event.get("signal_check") or {}
    for fault in check.get("faults") or []:
        if not isinstance(fault, dict) or fault.get("judged"):
            continue
        role = fault.get("channel")
        if fault.get("code") == "too_quiet" and role in ("caller", "agent"):
            return f"{role} too quiet or obscured by noise"
        if fault.get("code") == "crosstalk":
            return "cross-channel leakage"
    reason = str(event.get("not_scorable_reason") or "")
    for phrase in ("same signal", "cross-channel leakage", "not talking at the caller onset",
                   "caller channel has no detected speech", "agent channel has no detected speech"):
        if phrase in reason:
            return "agent " + phrase if phrase.startswith("not talking") else phrase
    return "recording marked not judged" if not is_judged(event) else "no scorable verdict"
