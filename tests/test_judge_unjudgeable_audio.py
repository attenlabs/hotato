"""`judge assert --stereo` gives no verdict on a recording that `hotato check` refuses,
and changes nothing on a recording that it accepts."""
import json
import random
import struct
import wave
from pathlib import Path

import pytest

from hotato import assert_ as A
from hotato import cli
from hotato.core import run_single

CORPUS = Path(__file__).resolve().parents[1] / 'corpus' / 'real' / 'audio'
RULES = [
    {'id': 'wide', 'kind': 'latency', 'field': 'measurements.caller_onset_sec', 'max': 60},
    {'id': 'narrow', 'kind': 'latency', 'field': 'measurements.caller_onset_sec', 'max': 0},
    {'id': 'talk', 'kind': 'latency', 'field': 'verdict.talk_over_sec', 'max': 60},
    {'id': 'there', 'kind': 'outcome', 'all_of': [{'field_present': 'verdict.did_yield'}]},
    {'id': 'block', 'kind': 'outcome', 'any_of': [{'field_present': 'verdict'}]},
    {'id': 'formula', 'kind': 'formula', 'expr': 'not narrow'},
]


def recording(path, caller, agent=(), same=False, noise=0):
    rng = random.Random(1)
    with wave.open(str(path), 'wb') as w:
        w.setparams((2, 2, 8000, 0, 'NONE', ''))
        for i in range(6 * 8000):
            left, right = (rng.randint(-9000, 9000) * any(a <= i / 8000 < b for a, b in spans)
                           + rng.randint(-noise, noise) for spans in (caller, agent))
            w.writeframesraw(struct.pack('<hh', left, left if same else right))
    return str(path)


def judge(tmp_path, capsys, wav, *extra):
    spec = tmp_path / 'a.json'
    spec.write_text(json.dumps({'version': 1, 'assertions': RULES}))
    capsys.readouterr()
    code = cli.main(['judge', 'assert', '--assertions', str(spec), '--stereo', wav,
                     '--format', 'json', *extra])
    return code, {r['id']: r for r in json.loads(capsys.readouterr().out)['results']}


def check(tmp_path, monkeypatch, wav):
    monkeypatch.chdir(tmp_path)
    return cli.main(['check', wav])


def refused(tmp_path, capsys, wav):
    code, rows = judge(tmp_path, capsys, wav)
    assert code == 0 and {r['status'] for r in rows.values()} == {'INCONCLUSIVE'}
    for name in ('wide', 'narrow', 'talk', 'there', 'block'):
        assert rows[name]['reason'].startswith('hotato check refuses this recording: ')
        assert 'measured' not in rows[name] and wav not in rows[name]['reason']
    assert judge(tmp_path, capsys, wav, '--inconclusive-policy', 'fail')[0] == 1
    return rows


@pytest.mark.parametrize('spans', [[(1, 1.6), (4, 4.5)], [(1, 4)]])
def test_one_signal_in_both_channels_has_no_verdict(tmp_path, monkeypatch, capsys, spans):
    wav = recording(tmp_path / 'call.wav', spans, same=True)
    assert check(tmp_path, monkeypatch, wav) == 2
    assert 'same signal' in refused(tmp_path, capsys, wav)['talk']['reason']


def test_leak_with_nothing_found_has_no_verdict(tmp_path, monkeypatch, capsys):
    wav = CORPUS / 'ami-en2002b-bc-0859.example.wav'
    if not wav.is_file():
        pytest.skip('needs the source checkout')
    assert check(tmp_path, monkeypatch, str(wav)) == 2
    assert 'crosstalk' in refused(tmp_path, capsys, str(wav))['talk']['reason']


def accepted(tmp_path, monkeypatch, capsys, wav):
    assert check(tmp_path, monkeypatch, wav) == 0
    code, rows = judge(tmp_path, capsys, wav)
    timing = run_single(stereo=wav)['events']
    plain = A.run_assertions({'version': 1, 'assertions': RULES}, A.build_context(timing=timing))
    assert code == plain['exit_code'] and list(rows.values()) == plain['results']
    assert rows['wide']['status'] == 'PASS'
    assert rows['wide']['measured'] == timing[0]['measurements']['caller_onset_sec']


@pytest.mark.parametrize('call', [
    dict(caller=[(1, 4)], agent=[(.2, 1.5), (5, 5.8)]),
    dict(caller=[(1, 4)], agent=[(.2, 5)]),
    dict(caller=[(.6, 2)], agent=[(2.6, 4)]),  # the caller speaks first
    dict(caller=[(1.5, 3.5)], agent=[(.2, 1.9), (4, 5.5)], noise=3000),  # incidents under noise
])
def test_an_accepted_recording_keeps_its_values(tmp_path, monkeypatch, capsys, call):
    accepted(tmp_path, monkeypatch, capsys, recording(tmp_path / 'call.wav', **call))


def test_an_accepted_recording_with_a_leak_keeps_its_values(tmp_path, monkeypatch, capsys):
    wav = CORPUS / 'ami-en2002b-take-0772.example.wav'
    if not wav.is_file():
        pytest.skip('needs the source checkout')
    accepted(tmp_path, monkeypatch, capsys, str(wav))


def test_a_custom_metric_says_why_the_recording_is_refused(tmp_path, capsys):
    from hotato import metrics
    ctx = A.build_context(timing=None)
    ctx.timing_refused = 'hotato check refuses this recording: why'

    class Spec:
        name = lane = version = source = source_sha256 = 'x'
        dimension = None
        judged = False
    old = metrics.get_metric, metrics.run_metric
    try:
        metrics.get_metric = lambda name: Spec
        metrics.run_metric = lambda *a, **k: {'status': 'INCONCLUSIVE', 'reason': 'old',
                                              'evidence': [], 'missing': ['timing']}
        row = A._eval_custom({'id': 'c', 'kind': 'custom', 'metric': 'x'}, ctx)
    finally:
        metrics.get_metric, metrics.run_metric = old
    assert row['reason'] == ctx.timing_refused


def test_the_transcript_still_decides_on_a_refused_recording(tmp_path, capsys):
    wav = recording(tmp_path / 'call.wav', [(1, 4)], same=True)
    said, unsaid, timing = {'phrase': 'hello'}, {'phrase': 'goodbye'}, {'field_present': 'verdict.did_yield'}
    rows = {'all_no': ('all_of', [unsaid, timing], 'FAIL'), 'any_yes': ('any_of', [said, timing], 'PASS'),
            'all_yes': ('all_of', [said, timing], 'INCONCLUSIVE'), 'any_no': ('any_of', [timing, unsaid], 'INCONCLUSIVE')}
    spec, talk = tmp_path / 'a.json', tmp_path / 't.json'
    spec.write_text(json.dumps({'version': 1, 'assertions': [
        {'id': name, 'kind': 'outcome', mode: preds} for name, (mode, preds, _) in rows.items()]}))
    talk.write_text(json.dumps([{'role': 'agent', 'text': 'hello there', 'start': 0, 'end': 1}]))
    args = ['judge', 'assert', '--assertions', str(spec), '--stereo', wav, '--format', 'json']
    assert cli.main([*args, '--transcript', str(talk)]) == 1
    found = {r['id']: r for r in json.loads(capsys.readouterr().out)['results']}
    assert {k: r['status'] for k, r in found.items()} == {k: v[2] for k, v in rows.items()}
    # Without the transcript the reason names both things that are missing.
    assert cli.main(args) == 0
    reason = json.loads(capsys.readouterr().out)['results'][0]['reason']
    assert 'same signal' in reason and 'index [0] also lack a transcript' in reason
