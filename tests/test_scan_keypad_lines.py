"""Generated line conditions: noise, hum, clipping, fades, and other sounds."""
import math
import random

import pytest

from hotato import scan
from hotato.simulate_channel import g711_roundtrip
from tests.test_scan_keypad import KEYS, call, sound

N = 960  # 120 ms at 8 kHz


def scale(x, rms):
    gain = rms / math.sqrt(sum(v*v for v in x) / len(x))
    return [gain * v for v in x]


def line(rng, n, snr, shaped):
    x = [rng.gauss(0, 1) for _ in range(n)]
    if shaped:
        # Coloured background plus line hum, not a second voice.
        y = 0.
        for i, v in enumerate(x):
            y = .85*y + v
            x[i] = y + 1.5*math.sin(math.tau*60*i/8000)
    return scale(x, 10 ** ((-16-snr)/20))


def distort(x, kind):
    peak = max(map(abs, x))
    if kind == 'clip':
        return [max(-.7*peak, min(.7*peak, v)) for v in x]
    if kind == 'swing':
        return [v*(1+.20*math.sin(math.tau*7*i/8000)) for i, v in enumerate(x)]
    if kind == 'fade':
        return [v*min(i/40, (len(x)-i-1)/40, 1) for i, v in enumerate(x)]
    return x


def spans(x, rate=8000):
    from hotato._keypad import Detector
    d = Detector(rate)
    d.process(x, 0, final=True)
    return d.spans


@pytest.mark.parametrize('kind', ['white', 'shaped', 'clip', 'swing', 'fade'])
def test_distorted_keys(tmp_path, kind):
    pad = 8000
    x = [0.] * pad
    for k in KEYS[:8]:
        x.extend(distort(sound(k, 120), kind) + [0.]*480)
    x += [0.]*pad
    if kind in ('white', 'shaped'):
        noise = line(random.Random(33), len(x), 15, kind == 'shaped')
        x = [a+b for a, b in zip(x, noise)]
    path = call(tmp_path, x)
    result = scan.scan_recording(path)
    assert not result['candidates'] and not result['unlisted']
    assert len(result['keypad_tones']) == 8
    assert not any(scan.activity_tracks(path, trimmed=True)[0])


def test_residual_veto():
    # An onset above the floor, voiced or not, is not line noise.
    rng = random.Random(93)
    for extra in (sound((155, 310, 465), 120, db=-40), line(rng, N, 22, False)):
        x = line(rng, 3*N, 39, False)
        for i, (a, b) in enumerate(zip(sound(KEYS[0], 120), extra)):
            x[N+i] += a+b
        assert not spans(x)


def other(rng, kind, pair):
    f = rng.uniform(100, 260)
    g = rng.uniform(115, 310)
    depth = rng.uniform(.12, .6)
    speed = rng.uniform(4, 8)
    if kind == 'held':
        # Harmonic series, strongest at formants near the two keypad bands.
        f = pair[0] / rng.randint(4, 8)
        weights = [sum(math.exp(-((f*j-p)/110)**2) for p in pair)+.04 for j in range(1, 18)]
    out = []
    for i in range(N):
        t = math.tau*i/8000
        p = f*t + depth*math.sin(speed*t)
        if kind == 'sung':
            v = math.sin(p) + .7*math.sin(3*p) + .5*math.sin(5*p)
        elif kind == 'whistle':
            v = math.sin(pair[0]*t + depth*math.sin(speed*t))
        elif kind == 'duet':
            v = math.sin(p)+math.sin(4*p)+math.sin(g*t)+math.sin(5*g*t)
        elif kind == 'chord':
            v = math.sin(pair[0]*t)+math.sin(pair[1]*t)+.4*math.sin(g*3*t)
        elif kind == 'held':
            v = sum(w*math.sin(j*f*t) for j, w in enumerate(weights, 1))
        else:
            v = math.sin(p)+math.sin(2*p)+math.sin(3*p)
        out.append(v)
    if kind == 'mixed':
        return [a+b for a,b in zip(scale(out, .06), sound(pair, 120))]
    return scale(out, .1585)


@pytest.mark.parametrize('kind', ['sung', 'whistle', 'duet', 'chord', 'held', 'mixed'])
def test_a_voice_or_music_on_a_noisy_line_is_not_a_tone(kind):
    rng = random.Random(907)
    for i in range(60):
        x = line(rng, 3*N, (15, 20, 30, 40, 50)[i % 5], i % 2)
        for j, v in enumerate(other(rng, kind, rng.choice(KEYS))):
            x[N+j] += v
        assert not spans(x), i


def on_a_line(x, constant, noise_db, law=None):
    rng = random.Random(41)
    x = [v + constant + rng.gauss(0, 10 ** (noise_db / 20)) for v in x]
    return g711_roundtrip(x, law) if law else x


@pytest.mark.parametrize('law', [None, 'mulaw', 'alaw'])
@pytest.mark.parametrize('noise', [-90, -70, -60])
@pytest.mark.parametrize('constant', [.001, -.003, .01])
def test_keys_on_a_line_with_a_constant_offset(tmp_path, constant, noise, law):
    x = sum((sound(k, 150) + [0.]*800 for k in KEYS), [])
    x = on_a_line([0.]*8000 + x + [0.]*8000, constant, noise, law)
    result = scan.scan_recording(call(tmp_path, x))
    assert not result['candidates'] and not result['unlisted']
    found = result['keypad_tones']
    assert len(found) == 16
    assert sum(t['end_sec'] - t['start_sec'] for t in found) > .95 * 16 * .15


@pytest.mark.parametrize('law', [None, 'mulaw'])
@pytest.mark.parametrize('constant', [0, .003, .01, .03])
def test_a_voice_under_a_key_is_not_hidden_by_a_constant_offset(constant, law):
    # 30 dB under the key, and quieter than the largest constants.
    for pair in KEYS:
        mixed = [a + b for a, b in zip(sound((180, 360, 540), 400, db=-46), sound(pair, 400))]
        assert not spans(on_a_line([0.]*4000 + mixed + [0.]*4000, constant, -80, law)), pair


def test_the_constant_offset_stays_in_the_level_left_under_a_key():
    from hotato._keypad import Detector
    d = Detector(8000)
    d.process(on_a_line([0.]*4000 + sound(KEYS[1], 200) + [0.]*4000, .01, -75), 0, final=True)
    assert list(d.levels.values()) == [pytest.approx(.01, rel=.05)]
