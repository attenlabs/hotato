"""Exercise public command transitions without a corpus or external agent."""
import json
import random
import re
import shlex
import struct
import wave
from pathlib import Path

import pytest

from hotato import cli
from tests._one import only

RIGHT = '--caller-channel right'
CHECK = 'check calls/call.wav ' + RIGHT
SCAN = 'scan calls ' + RIGHT


def recording(path='calls/call.wav', rate=8000, caller=((2, 4), (7, 9), (11, 13)),
              agent=((.4, 3), (5, 8.85), (11.3, 13.6))):
    rng = random.Random(3)
    frames = bytearray(15 * rate * 4)
    for side, spans in enumerate((agent, caller)):
        for start, stop in spans:
            for i in range(int(start * rate), int(stop * rate)):
                struct.pack_into('<h', frames, 4*i + 2*side, rng.randint(-9300, 9300))
    with wave.open(path, 'wb') as f:
        f.setparams((2, 2, rate, 0, 'NONE', ''))
        f.writeframes(frames)


@pytest.fixture
def run(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    Path('calls').mkdir()
    recording()

    def invoke(cmd, code=0):
        got = cli.main(shlex.split(cmd[7:] if cmd.startswith('hotato ') else cmd))
        output = capsys.readouterr()
        assert got == code, output.err + output.out
        return output.out
    return invoke


def test_folder_gate_keeps_the_callers_side(run):
    recording(rate=16000, caller=((1, 3), (6, 7), (10, 11)),
              agent=((1.4, 4), (7.4, 9), (11.4, 13)))
    gate = ' --fail-on critical --format json'
    single = json.loads(run(CHECK + gate, 1))
    folder = json.loads(run('check calls ' + RIGHT + gate, 1))
    assert folder['calls'][0]['autopsy_id'] == single['id']


def test_handoff_hint_keeps_the_fixes(run):
    text = run(CHECK + ' --platform vapi --fail-on critical', 1)
    hint = re.search(r'engineering: (hotato .*)', text)[1]
    assert 'first setting to check (vapi)' in run(hint)


def test_replay_command_uses_contract_policy(run, monkeypatch):
    doc = json.loads(run(CHECK + ' --format json'))
    ref = doc['incidents'][1]['id']
    result = json.loads(run('pin ' + ref + ' --max-talk-over 0.7 --format json'))
    run('contract verify contracts', 1)
    monkeypatch.chdir(result['dir'])
    cmd = result['contract']['replay']['command']
    run(cmd, 1)
    assert '--max-talk-over 0.7' in cmd and '--max-time-to-yield 1.5' in cmd


def test_promote_keeps_pin_limits(run):
    run('scan --stereo calls/call.wav ' + RIGHT + ' --out scan.json')
    run('pin --promote scan.json#2 --expect yield')
    run('prove --contracts contracts', 1)


@pytest.mark.parametrize('opts', ['--onset 7 --max-talk-over 0.4 --out x.html --platform vapi',
                                  '--expect hold', '--max-talk-over 0.4'])
def test_whole_call_never_swallows_moment_flags(run, opts):
    run(CHECK + ' ' + opts, 2)
    assert not Path('x.html').exists()


def test_gap_policy_cannot_reassign_a_pin(run):
    original = json.loads(run(CHECK + ' --format json'))['incidents'][1]
    run(SCAN + ' --min-gap 4')
    pinned = json.loads(run('pin ' + original['id'] + ' --format json'))
    assert pinned['pin']['t_sec'] == original['t_sec']
    fresh = json.loads(run(SCAN + ' --min-gap 4 --format json'))
    run('pin ' + fresh['calls'][0]['pin_refs'][0])


@pytest.mark.parametrize('ranked', [True, False])
def test_changed_audio_at_same_onset_refused(run, ranked):
    if ranked:
        run(CHECK + ' --rank --state scan.json')
    else:
        run('scan --stereo calls/call.wav ' + RIGHT + ' --out scan.json')
    recording(agent=((.4, 3), (5, 7.43), (11.3, 13.6)))
    run('pin --promote scan.json#2 --expect yield', 2)
    assert not list(Path('contracts').glob('*.hotato'))


def test_rank_hint_survives_second_call(run):
    ranked = json.loads(run(CHECK + ' --rank --format json'))
    cmd = ranked['next'][1]['command']
    recording('other.wav', caller=((2, 4), (6, 8), (11, 13)),
              agent=((.4, 3), (5, 7.25), (11.3, 13.6)))
    run('check other.wav --rank ' + RIGHT)
    run(cmd)
    saved = json.loads(only(Path('contracts').glob('*/contract.json')).read_text())
    assert saved['event']['source_onset_sec'] == ranked['candidates'][1]['t_sec']


def test_handoff_bounds_time_to_yield_as_well_as_overlap(run):
    recording(caller=((2, 4), (7, 9), (11, 12.7)),
              agent=((.4, 3), (5, 8.85), (11.3, 13.05)))
    doc = json.loads(run(CHECK + ' --handoff --format json'))
    test = next(i['retest'] for i in doc['incidents'] if i['kind'] == 'TALK-OVER')
    run(test['pin_command'])
    run('contract verify contracts', 1)
    run(test['command'].replace('<recording>', 'calls/call.wav'), 1)


def test_starter_finds_real_moments_instead_of_assuming_42_seconds(run):
    out = run('init starter --stack generic --out .')
    first = re.search(r'next:\n  (hotato .*)', out)[1]
    assert 'hotato pin --promote' in run(first)


def test_empty_starter_explains_prerequisite(run):
    out = run('init starter --stack generic --out empty')
    steps = out.split('next:')[-1]
    assert 'two-channel' in steps and '42.18' not in steps
    assert '\n  hotato prove ' not in steps
