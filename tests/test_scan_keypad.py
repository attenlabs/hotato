"""Generated stereo calls; no recordings or external codecs required."""
import itertools
import math
import struct
import wave
from functools import lru_cache
from importlib import resources
from pathlib import Path

import pytest

from hotato import autopsy, scan
from hotato.simulate_channel import g711_roundtrip, resample_linear

KEYS = list(itertools.product((697, 770, 852, 941), (1209, 1336, 1477, 1633)))


def sound(freqs, ms, rate=8000, db=-16):
    # Equal components: the pair has approximately the requested RMS dBFS.
    gain = 10 ** (db / 20) * math.sqrt(2 / len(freqs))
    return [gain * sum(math.sin(math.tau * f * n / rate) for f in freqs)
            for n in range(ms * rate // 1000)]


@lru_cache(None)
def ulaw(x):
    biased = min(32635, abs(x)) + 132
    segment = biased.bit_length() - 8
    return (127 if x < 0 else 255) ^ (segment << 4 | ((biased >> (segment + 3)) & 15))


def call(tmp_path, caller, rate=8000, mu=False, swap=False):
    # The agent is talking well before the keys and continues after them.
    n = len(caller) + 2 * rate
    left = [0.] * rate + caller + [0.] * rate
    right = [0.] * (rate // 4) + sound((183, 366, 549), 1000, rate) * (n // rate + 1)
    channels = (right, left) if swap else (left, right)
    pcm = [min(32767, max(-32768, round(x * 32767))) for pair in zip(*channels) for x in pair]
    data = bytes(map(ulaw, pcm)) if mu else struct.pack(f'<{2*n}h', *pcm)
    width = 1 if mu else 2
    fmt = struct.pack('<HHIIHH', 7 if mu else 1, 2, rate, rate*2*width, 2*width, 8*width)
    path = tmp_path / 'call.wav'
    path.write_bytes(b'RIFF' + struct.pack('<I', len(data)+36) + b'WAVEfmt \x10\0\0\0'
                     + fmt + b'data' + struct.pack('<I', len(data)) + data)
    return str(path)


def test_keys_over_the_agent_are_no_interruption(tmp_path):
    path = call(tmp_path, sum((sound(k, 120) + [0.] * 480 for k in KEYS[:8]), []))
    report, html = autopsy.run_autopsy(path, platforms=['vapi'])
    assert not report['incidents'], report['incidents']
    assert not report['problems']
    for text in [html, autopsy.render_text(report), autopsy.render_brief(report)]:
        text = text.replace('&#x27;', "'").replace('&#39;', "'")
        assert ("keypad tones on the caller's channel, not counted as speech: "
                "1.00-1.12 s, 1.18-1.30 s") in text and 'and 3 more' in text


@pytest.mark.parametrize('rate', [8000, 16000, 48000])
@pytest.mark.parametrize('mu', [False, True])
@pytest.mark.parametrize('length,gap,db', [(40, 40, -40), (120, 60, -16), (257, 93, -24), (500, 300, -6)])
def test_all_keys(tmp_path, rate, mu, length, gap, db):
    caller = [0.] * (rate * 3 // 1000)  # off the scanner grid
    for pair in KEYS:
        caller += sound(pair, length, rate, db) + [0.] * (rate * gap // 1000)
    path = call(tmp_path, caller, rate, mu)
    result = scan.scan_recording(path)
    assert not result['candidates'] and not result['unlisted']
    assert 'keypad' in scan.render_text(result).lower()
    spans = result['keypad_tones']
    assert len(spans) == 16
    for i, span in enumerate(spans):
        start = 1.003 + i * (length + gap) / 1000
        assert span['start_sec'] == pytest.approx(start, abs=.001)
        assert span['end_sec'] == pytest.approx(start + length / 1000, abs=.001)
    assert not any(scan.activity_tracks(path)[0])


def test_caller_only_and_chunk_crossing(tmp_path, monkeypatch):
    monkeypatch.setattr(scan, '_CHUNK_FRAMES', 433)
    path = call(tmp_path, sound((697 * .985, 1633 * 1.015), 400), swap=True)
    assert not any(scan.activity_tracks(path, caller_channel=1, agent_channel=0)[0])
    assert any(scan.activity_tracks(path)[1])


def test_other_sounds_are_not_tones(tmp_path):
    # Harmonic stacks approximate voiced vowels. Include strong partials
    # directly on a key, two voices, whistle, dial/ringback/busy and chords.
    cases = [(110, 220, 330, 440, 550, 660, 770, 880, 1210), (350, 700, 1050, 1400),
             (770,), (1209,), (60, 120, 180), (440, 480), (480, 620), (350, 440),
             (523, 659, 784, 1047), (697, 1209, 1477), (770, 852), (1209, 1336),
             (697 * 1.035, 1209), (941, 1633 * .965), (150, 300, 450, 233, 466, 699)]
    samples = [sound(freqs, 500) for freqs in cases]
    samples.append([.2 * math.sin(math.tau * (765 + 8*math.sin(30*t)) * t)
                    for t in (i/8000 for i in range(4000))])
    samples.append([a + b for a, b in zip(sound(KEYS[0], 500), sound((180, 360, 540), 500, db=-36))])
    path = call(tmp_path, sum(samples, []))
    spans = scan.scan_recording(path).get('keypad_tones', [])
    assert not spans, spans
    assert all(scan.activity_tracks(path, trimmed=True)[0][100:100 + 50 * len(samples)])


def test_speech_around_and_over_key(tmp_path):
    speech = sound((170, 340, 510, 680), 800)
    key = sound(KEYS[3], 800)
    mixed = [a + b for a, b in zip(speech, key)]
    path = call(tmp_path, speech + key + mixed + speech)
    result = scan.scan_recording(path)
    assert result['candidates']
    assert result['keypad_tones'] == [{'start_sec': 1.8, 'end_sec': 2.6}]
    active = scan.activity_tracks(path, trimmed=True)[0]
    assert all(active[100:180]) and not any(active[200:250]) and all(active[260:420])


@pytest.mark.parametrize('level', [-8, -6])
def test_quiet_speech_under_loud_key(tmp_path, level):
    voice = sound((180, 360, 540), 1600, db=-40)
    key = sound(KEYS[6], 1600, db=level)
    result = scan.scan_recording(call(tmp_path, [a+b for a, b in zip(voice, key)]))
    assert not result.get('keypad_tones')
    assert result['candidates']


VOICES = sorted(p for d in ('corpus/real/audio', 'corpus/vapi-defaults/audio',
                            'src/hotato/data/audio', 'examples/audio')
                for p in (Path(__file__).parent.parent / d).glob('*.wav'))


def detected(x, rate):
    from hotato._keypad import Detector

    d = Detector(rate)
    d.process(x, 0, final=True)
    return d.spans


def voices(path, rate, law=None):
    with wave.open(str(path)) as w:
        assert w.getsampwidth() == 2
        source, n = w.getframerate(), w.getnchannels()
        flat = struct.unpack(f'<{w.getnframes() * n}h', w.readframes(w.getnframes()))
    for c in range(n):
        x = resample_linear([v / 32768 for v in flat[c::n]], source, rate)
        yield g711_roundtrip(x, law) if law else x


@pytest.mark.parametrize('rate, law', [(8000, None), (8000, 'mulaw'), (16000, None)])
def test_no_recorded_voice_is_a_tone(rate, law):
    if not VOICES:
        pytest.skip('no recordings beside this copy of the tests')
    for path in VOICES:
        for x in voices(path, rate, law):
            assert not detected(x, rate), path.name


@pytest.mark.parametrize('law', [None, 'mulaw'])
def test_keys_beside_and_over_a_recorded_voice(law):
    """Keys before, over and after a real sentence: the voice stays."""
    path = resources.files('hotato') / 'data/demo/failing/audio/fd-01-missed-interruption.example.wav'
    voice = next(voices(path, 8000))
    voice = voice[int(2.0 * 8000):int(4.4 * 8000)]      # the caller's cut-in
    key = sound(KEYS[5], 120)
    x = [0.] * 4000 + key + [0.] * 80 + voice + [0.] * 80 + key + [0.] * 4000
    first, after = 4000 + len(key) + 80, 4000 + len(key) + 160 + len(voice)
    x = g711_roundtrip(x, law) if law else x
    assert detected(x, 8000) == [(4000, 4960), (after, after + 960)]
    # Over the voice, wherever the voice is heard, the mixture stays.
    for at in range(0, len(voice) - 960, 960):
        part = voice[at:at + 960]
        if min(sum(v * v for v in part[i:i + 160]) for i in range(0, 960, 160)) / 160 < 1e-5:
            continue
        mixed = [0.] * first + voice + [0.] * 4000
        for i, v in enumerate(key):
            mixed[first + at + i] += v
        assert not detected(g711_roundtrip(mixed, law) if law else mixed, 8000), at


def test_a_quiet_voice_right_beside_a_key_keeps_its_level(tmp_path):
    # The key ends inside a 20 ms frame. The rest of that frame is the voice.
    voice = sound((180, 360, 540), 300, db=-40)
    path = call(tmp_path, [0.] * 40 + sound(KEYS[2], 200) + voice)
    rms, *_ = scan.windowed_frame_rms(path)
    frames = rms.without_keypad()
    assert rms[110] > .1 and max(frames[101:119]) < 1e-4
    assert all(level == rms[i] for i, level in enumerate(frames) if i < 98 or i > 121)
    assert min(frames[121:150]) > .005


def test_the_samples_as_recorded_stay_in_the_levels(tmp_path):
    path = call(tmp_path, sound(KEYS[2], 200))
    rms, *_ = scan.windowed_frame_rms(path)
    assert max(rms) == pytest.approx(10 ** (-16 / 20), rel=.02)


def test_the_report_never_says_which_key(tmp_path):
    a, b = (scan.scan_recording(call(tmp_path, sound(k, 200))) for k in (KEYS[0], KEYS[15]))
    assert a['keypad_tones'] == b['keypad_tones'] == [{'start_sec': 1.0, 'end_sec': 1.2}]


def test_a_call_without_tones_says_nothing(tmp_path):
    result = scan.scan_recording(call(tmp_path, sound((170, 340, 510, 680), 800)))
    assert 'keypad_tones' not in result and 'keypad' not in scan.render_text(result)


def test_a_voice_under_a_telephone_codec_key_is_not_lost_in_its_noise():
    # 33 dB under the key: more than the codec's own noise leaves.
    for pair in KEYS:
        voice = sound((180, 360, 540), 400, db=-43)
        mixed = [a + b for a, b in zip(voice, sound(pair, 400, db=-10))]
        assert not detected(g711_roundtrip([0.] * 800 + mixed + [0.] * 800, 'mulaw'), 8000), pair
