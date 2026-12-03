"""``hotato.simulate_channel``: deterministic caller-audio effects, stdlib only.

The signal-processing half of caller realism (:mod:`hotato.simulate_audio` is
the orchestration half). Everything here is pure Python over lists of floats in
``[-1, 1]``, seeded through :func:`hotato.synth._lcg`, so a fixed
``(scenario, seed)`` renders the same PCM bytes on every run with no numpy and
no network:

* :func:`dtmf_tone` -- ITU-T Q.23 dual-tone keypad signals.
* :func:`noise_bed` -- white, pink (Kellet filter), brown, hum (mains + harmonics)
  and babble (several overlapping speech-shaped voices) noise; :func:`file_noise`
  loops WAV files from a folder (for example MUSAN, fetched by
  ``corpus/noise/fetch_musan.py`` and never vendored).
* :func:`mix_at_snr` -- adds a noise bed at a target SNR measured over the
  caller's ACTIVE speech frames, not over silence.
* :func:`band_limit` (RBJ biquads: narrowband 300-3400 Hz, wideband 50-7000 Hz),
  :func:`resample_linear`, :func:`g711_roundtrip` (mu-law / A-law encode and
  decode, the 8 kHz telephone codec), :func:`packet_loss` (20 ms frames zeroed by
  a seeded draw), :func:`clip` and :func:`gain`.

These are rendering tools for a SYNTHETIC caller. Nothing here measures or
scores anything, and nothing here raises the evidence tier of a clip: rendered
audio is labelled synthetic by :mod:`hotato.simulate_audio`.
"""

from __future__ import annotations

import math
import os
import struct
import wave
from typing import Iterable, List, Optional, Sequence, Tuple

from . import synth as _synth

__all__ = [
    "DTMF_FREQS",
    "NOISE_KINDS",
    "dtmf_tone",
    "noise_bed",
    "file_noise",
    "list_noise_files",
    "mix_at_snr",
    "active_rms",
    "band_limit",
    "resample_linear",
    "g711_roundtrip",
    "packet_loss",
    "clip",
    "gain",
    "db_to_amp",
    "to_pcm16",
    "from_pcm16",
    "write_wav_mono",
    "read_wav_mono",
]

# ITU-T Q.23: each key is one low-group plus one high-group frequency (Hz).
_LOW = (697.0, 770.0, 852.0, 941.0)
_HIGH = (1209.0, 1336.0, 1477.0, 1633.0)
_KEYPAD = ("123A", "456B", "789C", "*0#D")
DTMF_FREQS = {
    key: (_LOW[r], _HIGH[c])
    for r, row in enumerate(_KEYPAD) for c, key in enumerate(row)
}

NOISE_KINDS = ("white", "pink", "brown", "hum", "babble")

_FRAME_SEC = 0.02


def db_to_amp(db: float) -> float:
    return 10.0 ** (float(db) / 20.0)


def _rng_stream(seed: int):
    return _synth._lcg(int(seed) & 0xFFFFFFFF)


# --- DTMF ---------------------------------------------------------------------

def dtmf_tone(digits: str, rate: int, *, tone_ms: int = 100, gap_ms: int = 100,
              level_dbfs: float = -10.0) -> List[float]:
    """The keypad signal for ``digits``: each key's two Q.23 sines summed at
    ``level_dbfs`` per tone for ``tone_ms``, keys separated by ``gap_ms`` of
    silence, with a 5 ms raised-cosine ramp on each edge (no clicks)."""
    amp = db_to_amp(level_dbfs)
    n_tone = int(round(rate * tone_ms / 1000.0))
    n_gap = int(round(rate * gap_ms / 1000.0))
    ramp = max(1, int(rate * 0.005))
    out: List[float] = []
    for i, key in enumerate(digits):
        if key not in DTMF_FREQS:
            raise ValueError(f"not a DTMF key: {key!r}")
        lo, hi = DTMF_FREQS[key]
        w_lo, w_hi = 2 * math.pi * lo / rate, 2 * math.pi * hi / rate
        for n in range(n_tone):
            env = 1.0
            if n < ramp:
                env = 0.5 - 0.5 * math.cos(math.pi * n / ramp)
            elif n >= n_tone - ramp:
                env = 0.5 - 0.5 * math.cos(math.pi * (n_tone - 1 - n) / ramp)
            out.append(amp * env * (math.sin(w_lo * n) + math.sin(w_hi * n)))
        if i < len(digits) - 1:
            out.extend([0.0] * n_gap)
    return out


# --- noise ----------------------------------------------------------------------

def _white(n: int, rng) -> List[float]:
    return [next(rng) for _ in range(n)]


def _pink(n: int, rng) -> List[float]:
    # Paul Kellet's refined pink filter over white noise.
    b0 = b1 = b2 = b3 = b4 = b5 = b6 = 0.0
    out = []
    for _ in range(n):
        w = next(rng)
        b0 = 0.99886 * b0 + w * 0.0555179
        b1 = 0.99332 * b1 + w * 0.0750759
        b2 = 0.96900 * b2 + w * 0.1538520
        b3 = 0.86650 * b3 + w * 0.3104856
        b4 = 0.55000 * b4 + w * 0.5329522
        b5 = -0.7616 * b5 - w * 0.0168980
        out.append((b0 + b1 + b2 + b3 + b4 + b5 + b6 + w * 0.5362) * 0.11)
        b6 = w * 0.115926
    return out


def _brown(n: int, rng) -> List[float]:
    out, last = [], 0.0
    for _ in range(n):
        last = (last + 0.02 * next(rng)) / 1.02
        out.append(last * 3.5)
    return out


def _hum(n: int, rate: int, mains_hz: float = 60.0) -> List[float]:
    w = 2 * math.pi * mains_hz / rate
    return [0.6 * math.sin(w * i) + 0.25 * math.sin(3 * w * i)
            + 0.1 * math.sin(5 * w * i) for i in range(n)]


def _babble(n: int, rate: int, rng, voices: int = 6) -> List[float]:
    # Several overlapping speech-shaped streams (syllable-rate amplitude
    # modulation over a harmonic buzz), each with its own pitch and phase.
    from . import simulate_voices as _voices  # local: voices imports this module
    out = [0.0] * n
    for v in range(voices):
        f0 = 95.0 + 140.0 * (next(rng) + 1.0) / 2.0
        offset = int((next(rng) + 1.0) / 2.0 * rate)
        stream = _voices.speech_shaped(n + offset, rate, f0=f0,
                                       seed=int((next(rng) + 1.0) * 1e6) + v)
        for i in range(n):
            out[i] += stream[i + offset]
    return [x / math.sqrt(voices) for x in out]


def noise_bed(kind: str, n: int, rate: int, seed: int) -> List[float]:
    """``n`` samples of a synthetic noise ``kind`` (one of :data:`NOISE_KINDS`),
    deterministic for ``seed``. Levels are arbitrary: :func:`mix_at_snr` scales."""
    rng = _rng_stream(seed)
    if kind == "white":
        return _white(n, rng)
    if kind == "pink":
        return _pink(n, rng)
    if kind == "brown":
        return _brown(n, rng)
    if kind == "hum":
        return _hum(n, rate)
    if kind == "babble":
        return _babble(n, rate, rng)
    raise ValueError(f"unknown noise kind {kind!r}; one of {list(NOISE_KINDS)}")


def list_noise_files(folder: str) -> List[str]:
    """Every ``*.wav`` under ``folder`` (recursive), sorted by relative path so
    the seeded choice does not depend on filesystem order."""
    found = []
    for root, _dirs, files in os.walk(folder):
        for name in files:
            if name.lower().endswith(".wav"):
                found.append(os.path.join(root, name))
    return sorted(found, key=lambda p: os.path.relpath(p, folder))


def file_noise(folder: str, n: int, rate: int, seed: int) -> Tuple[List[float], str]:
    """``n`` samples of real recorded noise from a WAV in ``folder``: a seeded
    choice of file and start offset, resampled to ``rate``, looped if short.
    Returns ``(samples, chosen_path)``. Raises ``ValueError`` when the folder
    holds no WAV (the CLI reports it as a usage error, exit 2)."""
    files = list_noise_files(folder)
    if not files:
        raise ValueError(
            f"no .wav noise files under {folder!r}; fetch MUSAN with "
            "`python3 corpus/noise/fetch_musan.py` or point --noise-dir at a "
            "folder of WAV files")
    rng = _rng_stream(seed)
    pick = files[int((next(rng) + 1.0) / 2.0 * len(files)) % len(files)]
    samples, src_rate = read_wav_mono(pick)
    samples = resample_linear(samples, src_rate, rate)
    if not samples or not any(samples):
        raise ValueError(f"noise file {pick!r} is empty or silent")
    start = int((next(rng) + 1.0) / 2.0 * len(samples)) % len(samples)
    out = [samples[(start + i) % len(samples)] for i in range(n)]
    return out, pick


def active_rms(x: Sequence[float], rate: int, floor_dbfs: float = -50.0) -> float:
    """RMS over the 20 ms frames whose own RMS is above ``floor_dbfs`` -- the
    level of the caller's speech, not of the silence between turns."""
    frame = max(1, int(rate * _FRAME_SEC))
    floor = db_to_amp(floor_dbfs)
    acc, count = 0.0, 0
    for i in range(0, len(x), frame):
        chunk = x[i:i + frame]
        e = sum(v * v for v in chunk)
        if chunk and math.sqrt(e / len(chunk)) > floor:
            acc += e
            count += len(chunk)
    return math.sqrt(acc / count) if count else 0.0


def mix_at_snr(signal: Sequence[float], noise: Sequence[float], snr_db: float,
               rate: int) -> List[float]:
    """``signal + k * noise`` with ``k`` set so the active-speech SNR is
    ``snr_db``. A signal with no active frame takes the noise at -30 dBFS RMS."""
    s_rms = active_rms(signal, rate)
    n_rms = math.sqrt(sum(v * v for v in noise) / max(1, len(noise)))
    if n_rms <= 0:
        return list(signal)
    target = s_rms / db_to_amp(snr_db) if s_rms > 0 else db_to_amp(-30.0)
    k = target / n_rms
    return [a + k * b for a, b in zip(signal, noise)]


# --- filters, resampling, codec ---------------------------------------------------

def _biquad(x: Sequence[float], b: Tuple[float, float, float],
            a: Tuple[float, float]) -> List[float]:
    b0, b1, b2 = b
    a1, a2 = a
    x1 = x2 = y1 = y2 = 0.0
    out = []
    for v in x:
        y = b0 * v + b1 * x1 + b2 * x2 - a1 * y1 - a2 * y2
        x2, x1, y2, y1 = x1, v, y1, y
        out.append(y)
    return out


def _rbj(kind: str, f0: float, rate: int, q: float = 0.7071):
    w = 2 * math.pi * f0 / rate
    alpha = math.sin(w) / (2 * q)
    cw = math.cos(w)
    if kind == "lowpass":
        b = ((1 - cw) / 2, 1 - cw, (1 - cw) / 2)
    else:  # highpass
        b = ((1 + cw) / 2, -(1 + cw), (1 + cw) / 2)
    a0 = 1 + alpha
    return (b[0] / a0, b[1] / a0, b[2] / a0), (-2 * cw / a0, (1 - alpha) / a0)


BANDS = {"narrowband": (300.0, 3400.0), "wideband": (50.0, 7000.0)}


def band_limit(x: Sequence[float], rate: int, band: str) -> List[float]:
    """Telephone band limiting: two cascaded 2nd-order high-pass and low-pass
    RBJ biquads at the band edges (``full`` is a pass-through). An edge at or
    above Nyquist is skipped."""
    if band == "full":
        return list(x)
    lo, hi = BANDS[band]
    y = list(x)
    for _ in range(2):
        b, a = _rbj("highpass", lo, rate)
        y = _biquad(y, b, a)
        if hi < rate / 2 * 0.98:
            b, a = _rbj("lowpass", hi, rate)
            y = _biquad(y, b, a)
    return y


def resample_linear(x: Sequence[float], src: int, dst: int) -> List[float]:
    """Linear-interpolation resample. Before downsampling, a 2nd-order low-pass
    at 0.45 * dst limits aliasing."""
    if src == dst or not x:
        return list(x)
    y = list(x)
    if dst < src:
        b, a = _rbj("lowpass", 0.45 * dst, src)
        y = _biquad(_biquad(y, b, a), b, a)
    n_out = int(len(y) * dst / src)
    step = src / dst
    out = []
    last = len(y) - 1
    for i in range(n_out):
        pos = i * step
        j = int(pos)
        frac = pos - j
        nxt = y[j + 1] if j < last else y[last]
        out.append(y[j] * (1 - frac) + nxt * frac)
    return out


def _mulaw_encode(s: int) -> int:
    bias, clip_ = 0x84, 32635
    sign = 0x80 if s < 0 else 0
    s = min(clip_, abs(s)) + bias
    exp = 7
    mask = 0x4000
    while exp > 0 and not (s & mask):
        exp -= 1
        mask >>= 1
    mant = (s >> (exp + 3)) & 0x0F
    return ~(sign | (exp << 4) | mant) & 0xFF


def _mulaw_decode(u: int) -> int:
    u = ~u & 0xFF
    sign, exp, mant = u & 0x80, (u >> 4) & 0x07, u & 0x0F
    s = (((mant << 3) + 0x84) << exp) - 0x84
    return -s if sign else s


def _alaw_encode(s: int) -> int:
    sign = 0x00 if s < 0 else 0x80
    s = min(32767, abs(s)) >> 3
    if s < 32:
        code = s >> 1
    else:
        exp = 1
        while s >= 64 and exp < 7:
            s >>= 1
            exp += 1
        code = (exp << 4) | ((s >> 1) & 0x0F)
    return (code | sign) ^ 0x55


def _alaw_decode(a: int) -> int:
    a ^= 0x55
    sign = a & 0x80
    exp, mant = (a >> 4) & 0x07, a & 0x0F
    if exp == 0:
        s = (mant << 4) + 8
    else:
        s = ((mant << 4) + 0x108) << (exp - 1)
    return s if sign else -s


def g711_roundtrip(x: Sequence[float], codec: str) -> List[float]:
    """Encode to 8-bit G.711 (``mulaw`` or ``alaw``) and decode back: the
    companding loss a telephone leg adds. Expects 8 kHz input."""
    enc, dec = ((_mulaw_encode, _mulaw_decode) if codec == "mulaw"
                else (_alaw_encode, _alaw_decode))
    return [dec(enc(v)) / 32768.0 for v in to_pcm16_ints(x)]


def packet_loss(x: Sequence[float], rate: int, rate_lost: float,
                seed: int) -> Tuple[List[float], int]:
    """Zero each 20 ms frame with probability ``rate_lost`` (one seeded draw per
    frame). Returns ``(samples, frames_dropped)``."""
    if rate_lost <= 0:
        return list(x), 0
    rng = _rng_stream(seed)
    frame = max(1, int(rate * _FRAME_SEC))
    y = list(x)
    dropped = 0
    for i in range(0, len(y), frame):
        if (next(rng) + 1.0) / 2.0 < rate_lost:
            y[i:i + frame] = [0.0] * len(y[i:i + frame])
            dropped += 1
    return y, dropped


def clip(x: Sequence[float], ceiling_dbfs: float) -> List[float]:
    c = db_to_amp(ceiling_dbfs)
    return [max(-c, min(c, v)) for v in x]


def gain(x: Sequence[float], db: float) -> List[float]:
    k = db_to_amp(db)
    return [v * k for v in x]


# --- PCM / WAV ----------------------------------------------------------------------

def to_pcm16_ints(x: Iterable[float]) -> List[int]:
    return [max(-32768, min(32767, int(round(v * 32767.0)))) for v in x]


def to_pcm16(x: Iterable[float]) -> bytes:
    ints = to_pcm16_ints(x)
    return struct.pack("<%dh" % len(ints), *ints)


def from_pcm16(pcm: bytes) -> List[float]:
    n = len(pcm) // 2
    return [v / 32768.0 for v in struct.unpack("<%dh" % n, pcm[: n * 2])]


def write_wav_mono(path: str, x: Sequence[float], rate: int) -> bytes:
    """Write 16-bit mono PCM; returns the PCM payload bytes (for hashing)."""
    pcm = to_pcm16(x)
    tmp = path + ".tmp"
    with wave.open(tmp, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(int(rate))
        wf.writeframes(pcm)
    os.replace(tmp, path)
    return pcm


def read_wav_mono(path: str, max_bytes: Optional[int] = 512 * 1024 * 1024
                  ) -> Tuple[List[float], int]:
    """A 16-bit PCM WAV as mono floats (channels averaged) and its rate."""
    if max_bytes is not None and os.path.getsize(path) > max_bytes:
        raise ValueError(f"{path!r} is larger than {max_bytes} bytes")
    with _synth._wav_read(path) as wf:
        nch, width, rate, n = (wf.getnchannels(), wf.getsampwidth(),
                               wf.getframerate(), wf.getnframes())
        raw = wf.readframes(n)
    if width != 2:
        raise ValueError(f"{path!r}: only 16-bit PCM WAV is supported")
    vals = struct.unpack("<%dh" % (len(raw) // 2), raw)
    if nch == 1:
        return [v / 32768.0 for v in vals], rate
    return [sum(vals[i:i + nch]) / (32768.0 * nch)
            for i in range(0, len(vals), nch)], rate
