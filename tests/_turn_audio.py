"""Deterministic two-party PCM for the turn-taking integration tests: a tone
plus seeded noise inside each speaking span, near-silence elsewhere (the same
recipe tests/test_autopsy.py uses for its synthetic recordings)."""

import math
import random
import struct

SR = 16000


def track(spans, duration_sec, *, freq=220.0, seed=1, sr=SR) -> bytes:
    rng = random.Random(seed)
    n = int(duration_sec * sr)
    active = bytearray(n)
    for a, b in spans:
        for i in range(int(a * sr), min(n, int(b * sr))):
            active[i] = 1
    out = []
    for i in range(n):
        if active[i]:
            v = 0.4 * math.sin(2 * math.pi * freq * i / sr) + 0.1 * rng.uniform(-1, 1)
        else:
            v = 0.0005 * rng.uniform(-1, 1)
        out.append(int(max(-1.0, min(1.0, v)) * 32767))
    return struct.pack("<%dh" % n, *out)


# A clean call: two turns, sub-second responses, nobody talks over anybody.
def clean_call():
    caller = track([(0.5, 2.0), (5.6, 7.0)], 11.0, seed=1)
    agent = track([(2.6, 5.0), (7.5, 9.5)], 11.0, freq=330.0, seed=2)
    return caller, agent


# A bad call: the agent starts 0.7 s into the caller's turn and runs over it
# for ~1.8 s (talk-over), then leaves the caller waiting ~6 s (dead air).
def bad_call():
    caller = track([(0.5, 3.0), (5.0, 6.5)], 20.0, seed=1)
    agent = track([(1.2, 4.5), (12.8, 15.0)], 20.0, freq=330.0, seed=2)
    return caller, agent
