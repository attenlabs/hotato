"""Where the caller's channel holds a telephone keypad tone (DTMF) and nothing
else, in samples.

In doubt it is speech: a tone that is missed costs a false finding, speech that
is taken for a tone hides a real one. So two strong frequencies only propose a
tone. The whole wave must then be the sum of two steady oscillators at a keypad
pair, but for a common gain, clipping, a constant offset, and the noise the
line has around it.

Which key it was is never worked out: keys can be a card number.
"""
from __future__ import annotations

import cmath
import math
from functools import lru_cache
from operator import mul, sub

_ROWS = (697, 770, 852, 941)
_COLS = (1209, 1336, 1477, 1633)
# A window this quiet (-66 dBFS) is left as it is, tone or not.
_QUIET = 10 ** -6.6
# The most a tone alone leaves over, as a share of the codec's own noise: 9,000
# made tones reached 1.25, and 99 of 100 stayed under 1.1.
_CODEC_SHARE = 1.2


@lru_cache(maxsize=32)
def _hann(n):
    return tuple((1 - math.cos(math.tau * i / n)) / n for i in range(n))


@lru_cache(maxsize=16)
def _bank(rate):
    n = round(.022 * rate)
    return {f: tuple(w * cmath.exp(-1j * math.tau * f * i / rate)
                     for i, w in enumerate(_hann(n))) for f in _ROWS + _COLS}


def _model(samples, rate):
    # Decimation only nominates frequencies. Two Hann projections 16 ms
    # apart give an unambiguous phase offset for errors up to 31.25 Hz.
    stride = max(1, rate // 8000)
    x = samples[::stride]
    hz = rate / stride
    lag = round(.016 * hz)
    bank = _bank(hz)
    later = x[lag:]
    total = sum(map(mul, x, x))
    waves = []
    deviation = 0.
    for group in (_ROWS, _COLS):
        peaks = [(sum(map(mul, x, bank[f])), f) for f in group]
        first, f = max(peaks, key=lambda p: abs(p[0]))
        if abs(first)**2 * len(x) < .025 * total:
            return None
        second = sum(map(mul, later, bank[f]))
        phase = cmath.phase(second * first.conjugate() * cmath.exp(-1j * math.tau * f * lag / hz))
        delta = phase * hz / (math.tau * lag)
        # Q.24 operate band (+/-1.5%); allow 0.1 Hz estimation error.
        if abs(delta) > .015 * f + .1:
            return None
        deviation = max(deviation, abs(delta)/f)
        step = cmath.exp(1j * math.tau * (f + delta) / rate)
        # Refit amplitude and initial phase at the measured frequency.
        osc = 1 + 0j
        coeff = 0j
        advance = step.conjugate() ** stride
        for v, weight in zip(x, _hann(len(x))):
            coeff += v * weight * osc
            osc *= advance
        waves.append((2 * coeff, step))

    (a, da), (b, db) = waves
    # Normal twist <= 8 dB, reverse <= 4 dB.
    if not abs(a) * .395 <= abs(b) <= abs(a) * 1.60:
        return None
    model = []
    for _ in samples:
        model.append(a.real + b.real)
        a *= da
        b *= db
    return model, abs(b)/abs(a), deviation


def _power(x):
    return sum(map(mul, x, x)) / len(x)


def _residual(x, model, rate):
    """What is left of ``x`` without the tone, and whether the tone was clipped.
    Only distortion locked to the *same* two oscillators is explained away."""
    peak = max(map(abs, x))
    if sum(abs(v) >= .999 * peak for v in x) > .025 * len(x):
        # Hard limiter: estimate its input gain on unsaturated samples.
        # Clamping the prediction explains the intermodulation products too.
        xy = xx = 0.
        for v, p in zip(x, model):
            if abs(v) < .99 * peak:
                xy += v*p
                xx += p*p
        gain = xy / max(xx, 1e-20)
        if .85 < gain < 1.4:
            return [v - max(-peak, min(peak, gain*p)) for v, p in zip(x, model)], True

    # One common gain per pair, locally linear over 2.5 ms (including
    # key-down and key-up ramps). No independent phase or pitch changes.
    n = round(rate * .0025)
    out = []
    for i in range(0, len(x), n):
        segment = model[i:i+n]
        s0 = s1 = s2 = y0 = y1 = 0.
        for j, p in enumerate(segment):
            pp = p*p
            yp = x[i+j]*p
            s0 += pp
            s1 += j*pp
            s2 += j*j*pp
            y0 += yp
            y1 += j*yp
        det = s0*s2 - s1*s1
        slope = (y1*s0 - y0*s1) / det if det > 0 else 0.
        level = (y0 - slope*s1) / max(s0, 1e-20)
        edge = i < 2*n or i >= len(x)-2*n
        if not (.52 < level < 1.62 and abs(slope*n) < .35) and not edge:
            level, slope = 1., 0.
        for j, p in enumerate(segment):
            out.append(x[i+j] - p * (level + j*slope))
    return out, False


def _pitch(x, rate):
    """Largest normalized autocorrelation at plausible voice periods."""
    total = sum(map(mul, x, x))
    if not total:
        return 0.
    best = 0.
    for lag in range(round(rate / 500), round(rate / 75)):
        corr = sum(map(mul, x, x[lag:]))
        best = max(best, corr * len(x) / ((len(x)-lag)*total))
    return best


def _background(buf, start, end, rate, ceiling, constant):
    # Local reference, not the residual's own estimate of its noise floor.
    # Prefer quiet 20 ms windows, omitting other keys and loud speech. Without
    # the line's constant offset, unless a window is quieter with it.
    n = round(rate*.02)
    stride = max(1, rate // 8000)
    blocks = []
    for i in range(20):
        for j in (start-(i+1)*n, end+i*n):
            if 0 <= j <= len(buf)-n:
                frame = buf[j:j+n:stride]
                power = _power(frame)
                offset = 0.
                less = constant * (constant - 2 * sum(frame) / len(frame))
                if less < 0:
                    power, offset = power + less, constant
                if power < ceiling:
                    blocks.append((power, frame, offset))
    if len(blocks) < 3:
        return 0., []
    blocks.sort(key=lambda block: block[0])
    power, frame, offset = blocks[len(blocks)//3]
    return power, [v - offset for v in frame]


def _companding_noise(x):
    """The noise power G.711 (mu-law, A-law) adds to these samples, from its
    step at each one; None when they are not on its grid of four 16-bit units."""
    if not all((v * 8192).is_integer() for v in x):
        return None
    # A segment is an octave of 16 steps, and an even error over a step has a
    # twelfth of its square as power.
    steps = [math.ldexp(1., math.frexp(abs(v) * 32768 + 132)[1] - 5) for v in x]
    return sum(map(mul, steps, steps)) / (12 * 32768 ** 2 * len(x))


def _classify(buf, start, end, rate):
    """None unless these samples are a keypad tone and nothing else; then the
    level of what is left without the tone, so that a sound under it which was
    too quiet to tell still counts as loud as it is. (Where that is no more than
    the noise of the telephone codec, only the line's constant offset.)"""
    recorded = buf[start:end]
    model = _model(recorded, rate)
    if not model:
        return None
    model, balance, deviation = model
    # A line can have a constant offset. It is no sound, and what is left is
    # judged without it; so is the line around the tone, or a voice as quiet as
    # the offset would pass for that line's noise. The window keeps a voice's
    # pitch, and hum, out of the constant.
    constant = sum(map(mul, _hann(len(recorded)), map(sub, recorded, model)))
    x = [v - constant for v in recorded]
    power = _power(x)
    error = [v-p for v, p in zip(x, model)]
    ratio = _power(error) / power
    if ratio > .17:
        return None
    if ratio < .000004 and ratio*power < 8e-7:
        return math.hypot(math.sqrt(ratio*power), constant)
    error, clipped = _residual(x, model, rate)
    extra = _power(error)
    # Clipping makes a low sound of its own, which is not the line's offset.
    as_is, was_clipped = _residual(recorded, model, rate)
    if _power(as_is) < extra:
        error, clipped, extra, constant = as_is, was_clipped, _power(as_is), 0.

    def level(left):
        return math.hypot(left, constant)

    def quiet(part, limit):
        return _power([v - constant for v in part]) < limit

    if extra > .064 * power:
        return None
    if extra < min(.000004*power, 8e-7):
        return level(math.sqrt(extra))
    # A limiter biases the phase estimate slightly. Do not grant its
    # allowance to a quiet voice under an undistorted pair.
    if clipped and extra < .00005*power:
        return level(math.sqrt(extra))
    # A telephone filter can ring for a few milliseconds at a hard edge.
    # Require a quiet flank and a virtually exact pair everywhere else.
    edge = round(rate*.005)
    inner = _power(error[edge:-edge])
    if extra < .008 * power and inner < min(.000004*power, 8e-7):
        if (_power(error[:edge]) < .00001 * power or
                (start >= edge and quiet(buf[start-edge:start], .001 * power))):
            if (_power(error[-edge:]) < .00001 * power or
                    (end+edge <= len(buf) and quiet(buf[end:end+edge], .001 * power))):
                return level(math.sqrt(inner))
    stride = max(1, rate // 8000)
    hz = rate / stride
    # A telephone codec adds noise that grows with the tone. No more than its
    # own may be left, and that without a voice's pitch.
    if extra < .0004 * power:
        noise = _companding_noise(recorded)
        if noise and extra < _CODEC_SHARE * noise and _pitch(error[::stride], hz) < .32:
            # The codec's noise has a small constant part of its own: only what
            # the line around the tone has as well is the line's.
            around, _ = _background(buf, start, end, rate, .1*power, 0.)
            return min(abs(constant), math.sqrt(around))
    floor, reference = _background(buf, start, end, rate, .1*power, constant)
    # In noise the full frequency/twist margins are ambiguous with two
    # strong vowel formants on neighbouring harmonics. Prefer speech.
    if extra > 1.85*floor or not .87 < balance < 1.15 or deviation > .005:
        return None
    # Whiten the residual with the short-term colour of the reference.
    # Even a small new periodic component can be audible over the line.
    r = error[::stride]
    colour = sum(a*b for a,b in zip(reference, reference[1:])) / (floor*len(reference))
    white = [b-colour*a for a,b in zip(r,r[1:])]
    if _pitch(white, hz) > .23:
        return None
    return level(math.sqrt(max(floor, extra)))


@lru_cache(maxsize=16)
def _lags(hz):
    """``(lag, most)``: how much two oscillators at a keypad pair can look like
    themselves ``lag`` samples later, at any balance :func:`_model` accepts and
    any phase. The 0.12 is for the short window and for line noise."""
    def most(lag):
        turn = math.tau * lag / hz
        return max(low * math.cos(turn * r * off) + (1 - low) * math.cos(turn * c * off)
                   for r in _ROWS for c in _COLS for off in (.984, 1, 1.016)
                   for low in (.28, .87))
    lags = [round(k * hz / 8000) for k in (2, 3, 4)]
    return tuple((lag, most(lag) + .12) for lag in lags)


def _can_be_tone(x, lags):
    """Cheap, and only ever says no: most speech and line noise stops here."""
    total = sum(map(mul, x, x))
    if total < _QUIET * len(x):
        return False
    return all(sum(map(mul, x, x[lag:])) <= most * total for lag, most in lags)


class Detector:
    """Walks the scanner's rolling sample buffer in steps of 10 ms. ``spans``
    are the tones found, as ``(start, end)`` samples; ``levels`` maps the start
    of each to the level of the line behind it."""
    def __init__(self, rate):
        self.rate = rate
        self.step = max(1, round(rate * .01))
        self.lookahead = 45 * self.step
        self.history = []
        self.levels: dict[int, float] = {}
        self.next = 0
        self.spans: list[tuple[int, int]] = []

    def process(self, buf, offset, final=False):
        if self.rate < 8000:
            return
        h = self.step
        # Keep context on either side even at a streaming read boundary.
        if self.history:
            buf = self.history + buf[self.next-offset:]
            offset = self.next - len(self.history)
        stride = max(1, self.rate // 8000)
        lags = _lags(self.rate / stride)
        stop = offset + len(buf) - (4*h if final else self.lookahead)
        while self.next <= stop:
            i = self.next - offset
            self.next += h
            # Every window tried below holds these 20 ms. First half of them alone.
            middle = buf[i+h:i+3*h:stride]
            probe = middle[:len(middle)//2]
            if not (_can_be_tone(probe, lags) and _can_be_tone(middle, lags)):
                continue
            # Include a partial hop at either end only against digital
            # silence. Never grow a match into untested adjacent speech.
            start, end = i, min(i + 5*h, len(buf))
            while start < i + h and not buf[start]:
                start += 1
            if buf[end-1]:
                end = min(end, start + 4*h)
            else:
                while end > start and not buf[end-1]:
                    end -= 1
            if end - start < 4*h - round(.00025 * self.rate):
                continue
            level = _classify(buf, start, end, self.rate)
            if level is None and end > start + 4*h:
                end = start + 4*h
                level = _classify(buf, start, end, self.rate)
            # On noisy lines a burst can begin between hops. Try the
            # observed amplitude transition, validating the entire shifted
            # window afresh. Never extend an interval just by proximity.
            if level is None and start == i and end == i + 4*h:
                threshold = math.sqrt(_power(probe)) * .52
                left, right = start, end
                while left < i+h and abs(buf[left]) < threshold:
                    left += 1
                while right > end-h and abs(buf[right-1]) < threshold:
                    right -= 1
                if left > i+2 and left+4*h <= len(buf):
                    level = _classify(buf, left, left+4*h, self.rate)
                    if level is not None:
                        start, end = left, left+4*h
                if level is None and right < end-2 and right >= 4*h:
                    level = _classify(buf, right-4*h, right, self.rate)
                    if level is not None:
                        start, end = right-4*h, right
            if level is not None:
                start += offset
                end += offset
                if self.spans and self.spans[-1][1] >= start:
                    lo, hi = self.spans.pop()
                    start, end = lo, max(end, hi)
                self.spans.append((start, end))
                self.levels[start] = max(level, self.levels.get(start, 0.))
        cut = self.next - offset
        self.history = buf[max(0, cut-40*h):cut]
