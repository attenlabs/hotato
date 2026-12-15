"""``hotato.noise_scenes``: named acoustic scenes for caller variants.

A scene is a procedurally synthesized acoustic condition layered on the
caller channel of a variant (``--noise babble,tv``). Nothing is recorded or
downloaded: every sample comes from a seeded generator in this file, so the
same (seed, variant index) gives the same audio.

``babble``             cafe chatter: 5-8 streams of speech-band noise, each
                       amplitude-modulated at 3-6 Hz with random on/off, at
                       6-18 dB SNR
``tv``                 a TV or radio in the room: modulated speech-band noise
                       plus a quiet tonal bed, at 8-20 dB SNR
``wind``               outdoor or drive-thru wind: low-passed noise with
                       gusts at 0.2-1 Hz, at 5-18 dB SNR
``speakerphone_echo``  the agent's own audio leaking back into the caller
                       channel 40-150 ms late, 12-25 dB down. This one needs
                       the agent's live output, so it is applied inside the
                       replay loop (:func:`hotato.replay.replay_call`), not here.

SNR is the one :func:`hotato.simulate_channel.mix_at_snr` uses: the caller's
active-speech RMS against the scene's RMS. The caller's onset does not move.
Standard library only.
"""

from __future__ import annotations

import hashlib
import math
import random
from typing import Any, Dict, List, Optional, Sequence

from . import simulate_channel as _ch

__all__ = [
    "SCENES", "NOISE_SCENES", "ECHO_SCENE", "SNR_RANGES", "parse",
    "parse_arg", "plan_scene", "synth", "apply_scene", "echo_params",
]

NOISE_SCENES = ("babble", "tv", "wind")
ECHO_SCENE = "speakerphone_echo"
SCENES = NOISE_SCENES + (ECHO_SCENE,)

# (low, high) dB SNR, whole numbers, inclusive.
SNR_RANGES = {"babble": (6, 18), "tv": (8, 20), "wind": (5, 18)}
ECHO_DELAY_MS = (40, 150)
ECHO_ATTEN_DB = (-25, -12)


def parse(text: Any) -> List[str]:
    """``"babble,tv"`` (or a list) to a de-duplicated list of scene names, in
    the order given. ``ValueError`` names the valid scenes."""
    if isinstance(text, str):
        parts = [p.strip() for p in text.split(",")]
    else:
        parts = [str(p).strip() for p in text]
    parts = [p for p in parts if p]
    if not parts:
        raise ValueError("--noise needs at least one scene; one of: " + ", ".join(SCENES))
    out: List[str] = []
    for p in parts:
        if p not in SCENES:
            raise ValueError(f"unknown noise scene {p!r}; one of: " + ", ".join(SCENES))
        if p not in out:
            out.append(p)
    return out


def parse_arg(text: str) -> List[str]:
    """argparse ``type=``: a bad name is a usage error (exit 2)."""
    import argparse
    try:
        return parse(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


# --------------------------------------------------------------------------
# planning
# --------------------------------------------------------------------------

def _scene_rng(seed: int, index: int, scene: str) -> random.Random:
    h = hashlib.sha256(f"hotato.noise_scenes|{int(seed)}|{index}|{scene}".encode()).digest()
    return random.Random(int.from_bytes(h[:8], "big"))


def echo_params(scene: Dict[str, Any]) -> Optional[Dict[str, int]]:
    """The echo parameters of a planned scene, or None for any other scene."""
    if scene and scene.get("scene") == ECHO_SCENE:
        return {"delay_ms": int(scene["delay_ms"]), "atten_db": int(scene["atten_db"])}
    return None


def plan_scene(name: str, seed: int, index: int) -> Dict[str, Any]:
    """The parameters of scene ``name`` for variant ``index`` under ``seed``.
    Pure; drawn from its own stream, so it never disturbs the timing plan."""
    if name not in SCENES:
        raise ValueError(f"unknown noise scene {name!r}; one of: " + ", ".join(SCENES))
    r = _scene_rng(seed, index, name)
    if name == ECHO_SCENE:
        return {"scene": name,
                "delay_ms": r.randrange(ECHO_DELAY_MS[0], ECHO_DELAY_MS[1] + 1, 10),
                "atten_db": r.randrange(ECHO_ATTEN_DB[0], ECHO_ATTEN_DB[1] + 1, 1),
                "scene_seed": r.randrange(1, 2 ** 31)}
    lo, hi = SNR_RANGES[name]
    return {"scene": name, "snr_db": r.randrange(lo, hi + 1, 1),
            "scene_seed": r.randrange(1, 2 ** 31)}


# --------------------------------------------------------------------------
# synthesis
# --------------------------------------------------------------------------

def _biquad_lp(f: float, rate: int, q: float = 0.7071):
    w = 2 * math.pi * min(f, 0.45 * rate) / rate
    al = math.sin(w) / (2 * q)
    c = math.cos(w)
    a0 = 1 + al
    return (((1 - c) / 2 / a0, (1 - c) / a0, (1 - c) / 2 / a0),
            (-2 * c / a0, (1 - al) / a0))


def _biquad_hp(f: float, rate: int, q: float = 0.7071):
    w = 2 * math.pi * min(f, 0.45 * rate) / rate
    al = math.sin(w) / (2 * q)
    c = math.cos(w)
    a0 = 1 + al
    return (((1 + c) / 2 / a0, -(1 + c) / a0, (1 + c) / 2 / a0),
            (-2 * c / a0, (1 - al) / a0))


def _filt(x: Sequence[float], coef) -> List[float]:
    return _ch._biquad(x, coef[0], coef[1])


def _speech_band(x: Sequence[float], rate: int) -> List[float]:
    """Pink-ish tilt, then a 300-3400 Hz band (clamped under Nyquist)."""
    y = _pink_filter(x)
    y = _filt(y, _biquad_hp(300.0, rate))
    return _filt(y, _biquad_lp(3400.0, rate))


def _pink_filter(x: Sequence[float]) -> List[float]:
    b0 = b1 = b2 = b3 = b4 = b5 = b6 = 0.0
    out = []
    for w in x:
        b0 = 0.99886 * b0 + w * 0.0555179
        b1 = 0.99332 * b1 + w * 0.0750759
        b2 = 0.96900 * b2 + w * 0.1538520
        b3 = 0.86650 * b3 + w * 0.3104856
        b4 = 0.55000 * b4 + w * 0.5329522
        b5 = -0.7616 * b5 - w * 0.0168980
        out.append((b0 + b1 + b2 + b3 + b4 + b5 + b6 + w * 0.5362) * 0.11)
        b6 = w * 0.115926
    return out


def _syllabic_envelope(n: int, rate: int, r: random.Random, *, on_range=(0.4, 1.6),
                       off_range=(0.2, 1.2), mod_hz=(3.0, 6.0), depth=0.85,
                       always_on: bool = False) -> List[float]:
    """Amplitude envelope: random talk/pause segments, and inside talk a
    3-6 Hz syllable modulation. Short ramps keep it click-free."""
    f = r.uniform(*mod_hz)
    ph = r.uniform(0, 2 * math.pi)
    gate = [0.0] * n
    pos, on = 0, always_on or r.random() < 0.6
    while pos < n:
        seg = int(rate * (r.uniform(*on_range) if on else r.uniform(*off_range)))
        if on or always_on:
            for i in range(pos, min(n, pos + seg)):
                gate[i] = 1.0
        pos += max(1, seg)
        on = True if always_on else not on
    ramp = max(1, int(0.03 * rate))
    sm, acc = [], 0.0
    k = 1.0 / ramp
    for g in gate:  # one-pole smoothing of the gate
        acc += (g - acc) * k
        sm.append(acc)
    w = 2 * math.pi * f / rate
    return [s * (1 - depth + depth * (0.5 + 0.5 * math.sin(w * i + ph)))
            for i, s in enumerate(sm)]


def _modulated_streams(n: int, rate: int, r: random.Random, streams: int, **kw) -> List[float]:
    mix = [0.0] * n
    for _ in range(streams):
        env = _syllabic_envelope(n, rate, r, **kw)
        gain = r.uniform(0.6, 1.0)
        for i in range(n):
            mix[i] += gain * env[i] * r.uniform(-1.0, 1.0)
    return mix


def _babble(n: int, rate: int, r: random.Random) -> List[float]:
    return _speech_band(_modulated_streams(n, rate, r, r.randrange(5, 9)), rate)


_PENTATONIC = (0, 2, 4, 7, 9)


def _tonal_bed(n: int, rate: int, r: random.Random) -> List[float]:
    """Music-like bed: a note every 0.6-1.6 s from a pentatonic scale, a few
    harmonics, each note faded in and out."""
    out = [0.0] * n
    root = r.choice((110.0, 130.81, 146.83, 164.81))
    pos = 0
    while pos < n:
        seg = int(rate * r.uniform(0.6, 1.6))
        f0 = root * 2 ** ((r.choice(_PENTATONIC) + 12 * r.randrange(0, 2)) / 12.0)
        end = min(n, pos + seg + int(0.05 * rate))
        ln = max(1, end - pos)
        for j in range(ln):
            t = pos + j
            fade = min(1.0, j / (0.05 * rate), (ln - j) / (0.05 * rate))
            s = (math.sin(2 * math.pi * f0 * t / rate)
                 + 0.5 * math.sin(2 * math.pi * 2 * f0 * t / rate)
                 + 0.25 * math.sin(2 * math.pi * 3 * f0 * t / rate))
            out[t] += 0.5 * fade * s
        pos += seg
    return out


def _rms(x: Sequence[float]) -> float:
    return math.sqrt(sum(v * v for v in x) / max(1, len(x)))


def _tv(n: int, rate: int, r: random.Random) -> List[float]:
    talk = _speech_band(_modulated_streams(n, rate, r, 2, on_range=(1.0, 3.0),
                                           off_range=(0.1, 0.5), depth=0.7), rate)
    bed = _tonal_bed(n, rate, r)
    ts, bs = _rms(talk), _rms(bed)
    if ts <= 0 or bs <= 0:
        return talk
    k = ts / bs * _ch.db_to_amp(-14.0)  # bed 14 dB under the talk
    return [a + k * b for a, b in zip(talk, bed)]


def _wind(n: int, rate: int, r: random.Random) -> List[float]:
    white = [r.uniform(-1.0, 1.0) for _ in range(n)]
    low = _filt(_filt(white, _biquad_lp(r.uniform(250.0, 450.0), rate)),
                _biquad_lp(r.uniform(250.0, 450.0), rate))
    f1, f2 = r.uniform(0.2, 1.0), r.uniform(0.2, 1.0)
    p1, p2 = r.uniform(0, 2 * math.pi), r.uniform(0, 2 * math.pi)
    out = []
    for i, v in enumerate(low):
        t = i / rate
        g = 0.6 * math.sin(2 * math.pi * f1 * t + p1) + 0.4 * math.sin(2 * math.pi * f2 * t + p2)
        out.append(v * (0.15 + 0.85 * (0.5 + 0.5 * g) ** 2))
    return out


def synth(scene: str, n: int, rate: int, seed: int) -> List[float]:
    """``n`` samples of scene ``scene`` (a noise scene, not the echo),
    deterministic for ``seed``. The level is arbitrary: :func:`apply_scene`
    scales it to the SNR."""
    r = random.Random(int(seed))
    if scene == "babble":
        return _babble(n, rate, r)
    if scene == "tv":
        return _tv(n, rate, r)
    if scene == "wind":
        return _wind(n, rate, r)
    raise ValueError(f"{scene!r} is not a synthesized noise scene; one of: "
                     + ", ".join(NOISE_SCENES))


def apply_scene(x: Sequence[float], rate: int, planned: Dict[str, Any]) -> List[float]:
    """The caller samples ``x`` with the planned noise scene mixed in at its
    SNR. Same length as ``x``; scaled down together if the sum would pass
    full scale, so nothing clips. The echo scene returns ``x`` unchanged
    (it is applied during replay)."""
    if planned["scene"] == ECHO_SCENE:
        return list(x)
    noise = synth(planned["scene"], len(x), rate, planned["scene_seed"])
    y = _ch.mix_at_snr(x, noise, float(planned["snr_db"]), rate)
    peak = max((abs(v) for v in y), default=0.0)
    if peak > 0.99:
        s = 0.99 / peak
        y = [v * s for v in y]
    return y
