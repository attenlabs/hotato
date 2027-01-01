"""Compare file acoustics to the original whole-signal path, without tolerances."""
import json
import random
import tracemalloc
import wave

import pytest

from hotato import acoustic, core
from hotato._engine import audio
from hotato._engine.score import ScoreConfig


def _write(path, rate, channels, width, frames):
    rng = random.Random(123)
    zero = b'\x80' if width == 1 else bytes(width)
    clip = bytes(width) if width == 1 else bytes(width - 1) + b'\x80'
    with wave.open(str(path), 'wb') as f:
        f.setparams((channels, width, rate, 0, 'NONE', ''))
        f.writeframes(b''.join(
            zero if ch == 1 or i % 7000 < 3000 else
            clip if ch == 0 and i % 5 == 0 else rng.randbytes(width)
            for i in range(frames) for ch in range(channels)))


@pytest.mark.parametrize('channels', [1, 2, 4])
@pytest.mark.parametrize('width,rate', [(1, 8000), (2, 11025), (3, 44100), (4, 48000)])
@pytest.mark.parametrize('frames', [7, 65539])
def test_whole_signal_parity(tmp_path, channels, width, rate, frames):
    path = str(tmp_path / 'signal.wav')
    _write(path, rate, channels, width, frames)
    cfg = ScoreConfig()
    signal = core._read_wav(path)
    expected = []
    for i in range(channels):
        role = params = None
        if channels > 1 and i == channels - 1:
            role, params = 'caller', cfg.caller_vad
        elif channels > 1 and i == 0:
            role, params = 'agent', cfg.agent_vad
        expected.append(acoustic.channel_acoustics(
            signal.get(i), rate, channel=i, role=role, vad_params=params, cfg=cfg))
    report = acoustic.acoustic_report(path, caller_channel=channels - 1, agent_channel=0)
    assert json.dumps(report['channels']) == json.dumps(expected)


def test_acoustic_peak(tmp_path, monkeypatch):
    # Force the costly Python float representation even on numpy hosts.
    monkeypatch.setattr(audio, '_np', None)
    path = tmp_path / 'long.wav'
    with wave.open(str(path), 'wb') as f:
        f.setparams((2, 2, 8000, 0, 'NONE', ''))
        f.writeframes(b'\x01\x00\x00\x00' * 240001)
    tracemalloc.start()
    try:
        result = acoustic.acoustic_report(str(path))
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert result['channels'][1]['duration_sec'] == 30.0
    assert peak < 10 * path.stat().st_size


def test_rank_reuses_exact_stereo_tracks(tmp_path, monkeypatch):
    from hotato import investigate

    path = str(tmp_path / 'swapped.wav')
    _write(path, 11025, 2, 3, 65539)
    expected = acoustic.acoustic_report(path, caller_channel=1, agent_channel=0)

    def no_second_pass(*args, **kwargs):
        pytest.fail('rank read the samples again')

    monkeypatch.setattr(acoustic, '_frame_tracks', no_second_pass)
    monkeypatch.setattr(core, '_load_signal', no_second_pass)
    state = tmp_path / 'state.json'
    investigate.run_investigate(path, caller_channel=1, agent_channel=0,
                                state_path=str(state))
    assert json.loads(state.read_text())['acoustic'] == expected


@pytest.mark.parametrize('width', [1, 2, 3, 4])
def test_fixture_window_is_a_slice_of_original(tmp_path, width):
    from hotato import fixture

    path = str(tmp_path / 'four.wav')
    _write(path, 44100, 4, width, 65539)
    args = dict(stereo=path, caller=None, agent=None, caller_channel=3, agent_channel=0)
    whole = fixture._load_channels(**args)
    window = fixture._load_channels(lazy=True, **args)
    assert whole[2:] == window[2:]
    for old, new in zip(whole[:2], window[:2]):
        assert len(new) == len(old)
        assert new[32109:65539] == list(old[32109:65539])


def test_fixture_clip_peak(tmp_path, monkeypatch):
    """Pin/contract need only two seconds near the end, not 15 s of floats."""
    from hotato import fixture
    from tests._trial_audio import yielding_call

    monkeypatch.setattr(audio, '_np', None)
    path = tmp_path / 'source.wav'
    yielding_call(path, onset=13, total=15)
    tracemalloc.start()
    try:
        result = fixture.create_fixture(
            stereo=str(path), fixture_id='late', onset_sec=13, pre_sec=1,
            post_sec=1, out_dir=str(tmp_path / 'out'))
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert result['onset'] == {'source_sec': 13, 'fixture_sec': 1}
    assert peak < 10 * path.stat().st_size
