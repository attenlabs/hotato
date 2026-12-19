"""Decode DTMF keypresses from audio (Goertzel), to check what a simulated caller
actually sent. Standard library only; reads 16-bit PCM WAV, any channel count
(the first channel is used)."""

from __future__ import annotations

import math
import struct
import wave
from typing import List, Tuple

from hotato.simulate_channel import DTMF_FREQS

_LOW = (697, 770, 852, 941)
_HIGH = (1209, 1336, 1477, 1633)
_KEYS = {v: k for k, v in DTMF_FREQS.items()}


def _power(block: List[float], rate: int, freq: float) -> float:
    w = 2 * math.cos(2 * math.pi * freq / rate)
    a = b = 0.0
    for x in block:
        a, b = x + w * a - b, a
    return a * a + b * b - w * a * b


def decode(samples: List[float], rate: int, *, frame_ms: int = 40, min_ms: int = 40
           ) -> List[Tuple[str, float]]:
    """``[(key, start_seconds)]``: a key counts once a run of frames agrees on the
    same low/high pair; frames with too little energy or no clear pair are silence."""
    n = max(8, int(rate * frame_ms / 1000))
    runs: List[Tuple[str, float, int]] = []
    last = None
    for i in range(0, len(samples) - n + 1, n // 2):
        blk = samples[i:i + n]
        energy = sum(x * x for x in blk) / n
        key = None
        if energy > 1e-4:
            lo = max(_LOW, key=lambda f: _power(blk, rate, f))
            hi = max(_HIGH, key=lambda f: _power(blk, rate, f))
            pl, ph = _power(blk, rate, lo), _power(blk, rate, hi)
            rest = sum(_power(blk, rate, f) for f in _LOW + _HIGH) - pl - ph
            if pl > 4 * rest and ph > 4 * rest and 0.1 < ph / pl < 10:
                key = _KEYS.get((lo, hi))
        if key and key == last:
            k, t, c = runs[-1]
            runs[-1] = (k, t, c + 1)
        elif key:
            runs.append((key, i / rate, 1))
        last = key
    min_frames = max(1, int(min_ms / (frame_ms / 2)) - 1)
    return [(k, round(t, 3)) for k, t, c in runs if c >= min_frames]


def decode_wav(path: str) -> Tuple[List[Tuple[str, float]], int]:
    from hotato import errors as _errors
    from hotato.audioin import InvalidWav

    try:
        with _errors.wav_read(path) as w:
            if w.getsampwidth() != 2:
                raise ValueError(f"{path}: expected 16-bit PCM")
            ch, rate = w.getnchannels(), w.getframerate()
            raw = w.readframes(w.getnframes())
    except (wave.Error, EOFError, struct.error, RuntimeError, InvalidWav) as exc:
        # a non-WAV, empty or truncated file: bad input (exit 2), never a traceback
        raise ValueError(
            f"{path!r} is not a readable WAV ({str(exc) or 'no RIFF/WAVE header'}). "
            "Export a PCM WAV, e.g. ffmpeg -i input -acodec pcm_s16le output.wav"
        ) from exc
    import array

    a = array.array("h")
    a.frombytes(raw)
    return decode([x / 32768.0 for x in a[::ch]], rate), rate
