"""Steady line noise on the caller's channel is not the caller talking."""
import math
import random
import struct
import wave

import pytest

from hotato import scan

RATE = 8000


def _speech(rng, seconds, peak_db):
    """Speech-shaped level: syllables that swing far more than line noise does."""
    out = []
    for i in range(int(seconds * RATE)):
        t = i / RATE
        envelope = 0.08 + 0.92 * abs(math.sin(math.pi * 3.7 * t)) ** 1.5
        out.append(envelope * rng.gauss(0, 10 ** (peak_db / 20)))
    return out


def _channel(rng, turns, seconds, noise_db=None, peak_db=-17):
    n = int(seconds * RATE)
    level = 10 ** (noise_db / 20) if noise_db is not None else 0.0
    ch = [rng.gauss(0, level) if level else 0.0 for _ in range(n)]
    for start, end in turns:
        a = int(start * RATE)
        for i, v in enumerate(_speech(rng, end - start, peak_db)):
            ch[a + i] += v
    return ch


def _kinds(tmp_path, caller, agent):
    path = tmp_path / "call.wav"
    frames = bytearray()
    for c, a in zip(caller, agent):
        frames += struct.pack("<hh", *(int(max(-1, min(1, v)) * 32767) for v in (c, a)))
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(bytes(frames))
    return [c["kind"] for c in scan.scan_recording(str(path))["candidates"]]


@pytest.mark.parametrize("noise_db", [-42, -36, -32, -30])
def test_noise_under_a_clean_call_is_not_talk_over(tmp_path, noise_db):
    rng = random.Random(1)
    caller = _channel(rng, [(4.4, 6.2)], 11, noise_db)
    agent = _channel(rng, [(0.5, 3.5), (7.1, 10.3)], 11)
    assert _kinds(tmp_path, caller, agent) == []


@pytest.mark.parametrize("noise_db", [None, -42, -36, -32, -30])
def test_a_real_interruption_is_still_found_under_noise(tmp_path, noise_db):
    rng = random.Random(2)
    caller = _channel(rng, [(4.0, 6.5)], 12, noise_db)
    agent = _channel(rng, [(1.0, 9.0)], 12)
    assert _kinds(tmp_path, caller, agent) != []


def test_a_caller_who_never_pauses_still_counts_as_talking(tmp_path):
    rng = random.Random(3)
    caller = _channel(rng, [(0.0, 12.0)], 12)
    agent = _channel(rng, [(4.0, 8.0)], 12)
    assert _kinds(tmp_path, caller, agent) != []


def _flat(rng, seconds, level_db):
    """Heavily compressed speech: almost as even as noise, but loud."""
    out = []
    while len(out) < int(seconds * RATE):
        level = 10 ** ((level_db + rng.uniform(-1, 1)) / 20)
        out += [rng.gauss(0, level) for _ in range(int(0.12 * RATE))]
    return out[: int(seconds * RATE)]


@pytest.mark.parametrize("noise_db", [-45, -36, -30])
def test_a_silent_caller_on_a_noisy_line_is_silent(tmp_path, noise_db):
    rng = random.Random(4)
    caller = _channel(rng, [], 20, noise_db)
    agent = _channel(rng, [(1, 5), (7, 12), (14, 18)], 20)
    assert _kinds(tmp_path, caller, agent) == []


def test_a_caller_talking_most_of_a_noisy_call_is_not_talking_all_of_it(tmp_path):
    rng = random.Random(5)
    caller = _channel(rng, [(0.5, 6.5), (10.5, 16.5), (20.5, 26.5)], 30, -34, peak_db=-14)
    agent = _channel(rng, [(7.3, 9.7), (17.3, 19.7), (27.3, 29.7)], 30)
    assert _kinds(tmp_path, caller, agent) == []


def test_noise_with_digitally_silent_stretches_is_still_noise(tmp_path):
    rng = random.Random(6)
    caller = _channel(rng, [(4.4, 6.2)], 20, -36)
    caller[16 * RATE:19 * RATE] = [0.0] * (3 * RATE)
    agent = _channel(rng, [(0.5, 3.5), (7.1, 10.3), (12, 15)], 20)
    assert _kinds(tmp_path, caller, agent) == []


@pytest.mark.parametrize("boost_db", [5, 8, 12])
def test_compressed_nonstop_speech_is_never_taken_for_noise(tmp_path, boost_db):
    rng = random.Random(7)
    caller = _flat(rng, 20, -20)
    caller[9 * RATE:9 * RATE + 4800] = _flat(rng, 0.6, -20 + boost_db)
    agent = _channel(rng, [(4, 7), (13, 16)], 20)
    assert _kinds(tmp_path, caller, agent) == ["agent_start_during_caller"] * 2
