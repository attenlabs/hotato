"""A refusal before measurement is distinct from a measured failure and
from a refused verdict that still has raw engine readings."""
import json
import shutil
import wave
from importlib import resources

import pytest

from hotato import core, diarize, sdk


def _schema(version):
    path = resources.files('hotato').joinpath('schema', f'envelope.v{version}.json')
    return json.loads(path.read_text(encoding='utf-8'))


def _validate(env):
    pytest.importorskip('jsonschema').validate(env, _schema(env['schema_version']))


def _wav(path, channels=2, frames=80):
    with wave.open(str(path), 'wb') as w:
        w.setnchannels(channels)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(bytes(frames * channels * 2))
    return str(path)


def _assert_placeholder(env):
    assert env['schema_version'] == '2'
    assert core.process_exit_code(env) == 2
    assert env['summary']['passed'] == env['summary']['failed'] == 0
    assert not env['fix_map'] and env['funnel'] is None
    result = sdk.SuiteResult.from_json(env)
    assert not result.passed and result.failed == 0
    for e in result.events:
        assert not e.scorable and e.not_scorable_reason
        assert not e.passed
        assert e.did_yield is e.seconds_to_yield is e.talk_over_sec is None
        assert all(x is None for x in e.signals['barge_in'].values())
    _validate(env)


def test_missing_suite_audio(tmp_path):
    _assert_placeholder(core.run_suite(audio_dir=str(tmp_path)))


@pytest.mark.parametrize('refusal', ['count', 'activity', 'overlap', 'churn', 'posterior', 'margin'])
def test_refused_diarization(tmp_path, monkeypatch, refusal):
    # Deterministic speaker tracks: change one confidence signal per case.
    tracks = {diarize.SPEAKER_A: [True]*100 + [False]*100,
              diarize.SPEAKER_B: [False]*100 + [True]*100}
    kw = {}
    if refusal == 'count':
        del tracks[diarize.SPEAKER_B]
    elif refusal == 'activity':
        tracks[diarize.SPEAKER_B] = [False]*199 + [True]
    elif refusal == 'overlap':
        tracks = {k: [True]*200 for k in tracks}
    elif refusal == 'churn':
        tracks = {k: [i % 4 == j*2 for i in range(200)] for j, k in enumerate(tracks)}
    elif refusal == 'posterior':
        kw['posterior'] = 0.1
    else:
        kw['embedding_margin'] = 0.0
    monkeypatch.setattr(diarize, '_DIARIZER_CACHE', {})
    monkeypatch.setitem(diarize._DIARIZER_FACTORIES, 'pyannote', diarize.build_stub_backend(tracks, **kw))
    mono = _wav(tmp_path / 'mono.wav', 1, 32000)
    env = core.run_single(mono=mono, diarize=True, expect='hold')
    assert env['diarization']['confidence_tier'] == 'refuse'
    _assert_placeholder(env)


def test_mixed_and_strict_schema(tmp_path):
    js = pytest.importorskip('jsonschema')
    sid = '01-hard-interruption'
    shutil.copy(core._bundled_audio_path(sid, '.example.wav'), tmp_path)
    mixed = core.run_suite(audio_dir=str(tmp_path))
    assert mixed['summary']['passed'] == 1 and mixed['summary']['not_scorable'] == 7
    assert core.process_exit_code(mixed) == 2
    _validate(mixed)
    # Even changing the version tag back cannot make a placeholder valid v1.
    with pytest.raises(js.ValidationError):
        js.validate(dict(mixed, schema_version='1'), _schema('1'))
    real, missing = mixed['events'][:2]
    assert json.dumps(real) == json.dumps(core.run_suite()['events'][0])
    for event, key, bad in [(real, 'did_yield', None), (real, 'talk_over_sec', None),
                            (missing, 'did_yield', False), (missing, 'talk_over_sec', 0),
                            (missing, 'seconds_to_yield', 0), (missing, 'passed', True)]:
        v = event['verdict']
        original, v[key] = v[key], bad
        with pytest.raises(js.ValidationError):
            _validate(mixed)
        v[key] = original
    del missing['scorable'], missing['not_scorable_reason']
    with pytest.raises(js.ValidationError):
        _validate(mixed)


def test_short_and_low_snr_keep_raw_v1(tmp_path):
    for env in (core.run_single(stereo=_wav(tmp_path / 'short.wav')),
                core.run_single(stereo=core._bundled_audio_path('01-hard-interruption', '.example.wav'),
                                snr_gate_db=120)):
        assert env['schema_version'] == '1'
        assert core.process_exit_code(env) == 2
        _validate(env)


def test_bad_input_has_no_result_envelope(tmp_path):
    path = tmp_path / '01-hard-interruption.example.wav'
    with pytest.raises(FileNotFoundError):
        core.run_single(stereo=str(path))
    for method, args in [(core.run_single, dict(stereo=str(path))),
                         (core.run_suite, dict(audio_dir=str(tmp_path)))]:
        path.write_bytes(b'not a WAV')
        with pytest.raises(ValueError, match='readable PCM WAV'):
            method(**args)
        _wav(path, 1)
        with pytest.raises(ValueError, match='one channel'):
            method(**args)
