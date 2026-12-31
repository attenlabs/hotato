"""One pinned caller, through the same replay and proof code the CLI uses."""

import math
import shlex
import struct
import sys
from pathlib import Path

import pytest

from hotato import contract, prove, replay


def _agent(tmp_path, ending=''):
    """Talk until the twelfth frame containing caller audio."""
    script = tmp_path / 'agent.py'
    script.write_text('''import math, os, struct, sys
assert os.environ['HOTATO_REPLAY_SCHEMA'] == 'hotato.replay.v1'
n = int(os.environ['HOTATO_REPLAY_FRAME_BYTES'])
tone = b''.join(struct.pack('<h', int(9000 * math.sin(math.pi * i / 16))) for i in range(n // 2))
heard = 0
while frame := sys.stdin.buffer.read(n):
    if any(frame):
        heard += 1
    sys.stdout.buffer.write(tone if heard < 12 else bytes(n))
    sys.stdout.buffer.flush()
''' + ending + '\n')
    return 'cmd:' + shlex.join([sys.executable, str(script)])


@pytest.mark.parametrize('ending,reason', [
    ('sys.exit("private error")', 'exit code 1.*private error'),
    ('print("debug")', 'extra.*stdout'),
    ('import time; time.sleep(30)', 'did not exit'),
])
def test_frames_alone_do_not_prove_a_clean_call(tmp_path, ending, reason):
    call = str(tmp_path / 'call.wav')
    replay._write_stereo(call, bytes(640), bytes(640), 16000)
    target = replay.parse_target(_agent(tmp_path, ending))
    out = tmp_path / 'out.wav'
    with pytest.raises(replay.ReplayError, match=reason):
        replay.replay_call(call, target, out_wav=str(out), contract_id='pin',
                           expect='yield', timeout=1)
    assert not out.exists()


@pytest.fixture(scope='module')
def pinned(tmp_path_factory):
    root = tmp_path_factory.mktemp('pin')
    wav = str(root / 'incident.wav')

    def tone(hz, start, end):
        return b''.join(struct.pack('<h', int(10000 * math.sin(math.tau * hz * i / 16000))
                                    if start <= i / 16000 < end else 0) for i in range(96000))

    replay._write_stereo(wav, tone(220, 2, 4), tone(330, 0.3, 5.5), 16000)
    path = str(root / 'contracts')
    contract.create_contract(stereo=wav, onset_sec=2, contract_id='private-id', expect='yield',
                             out_dir=path, max_time_to_yield_sec=1.5)
    return path


def _run(pinned, tmp_path, target):
    sink = {}
    opts = dict(target=replay.parse_target(target), out_dir=str(tmp_path))
    proof = prove.run_prove(contracts=pinned, replay=opts, sink=sink)
    return proof, sink['contracts']['results'][0]


@pytest.mark.parametrize('mode,evidence,diagnosis', [
    ('--crash', 'none', 'replay failed: agent process'),
    ('--silent', 'replay', 'not scorable: agent not talking at caller onset'),
])
def test_not_a_timing_failure(pinned, tmp_path, mode, evidence, diagnosis, full_errors):
    script = Path(__file__).with_name('_replay_fake_agent.py')
    proof, row = _run(pinned, tmp_path, 'cmd:' + shlex.join([sys.executable, str(script), mode]))
    assert not row['scorable'] and proof['exit_code'] == 1
    assert proof['lanes'][0]['mode'] == evidence
    if mode == '--crash':
        assert 'fake agent crashed' in full_errors[0]
    for render in (prove.render_text, prove.render_md, prove.serialize):
        text = render(proof)
        assert diagnosis in text
        assert 'fake agent crashed' not in text and 'private-id' not in text
        assert str(tmp_path) not in text and 'talk-over' not in text


@pytest.mark.parametrize('target,code,yield_text,over', [
    ('demo:buggy', 1, 'did not yield', '2.00s'),
    ('demo', 0, 'yielded after 0.04s', '0.04s'),
])
def test_pinned_timing_is_from_the_new_recording(pinned, tmp_path, target, code, yield_text, over):
    proof, row = _run(pinned, tmp_path, target)
    assert proof['exit_code'] == code
    assert "hotato's demo agent" in proof['replay_notice']
    assert proof['replay_notice'] in prove.render_text(proof).splitlines()[0]
    assert proof['lanes'][0]['measurement'] == row['measurement']
    assert prove.compute_content_id(proof) == proof['content_id']
    for render in (prove.render_text, prove.render_md):
        text = render(proof)
        assert yield_text in text and 'talk-over ' + over in text
    doc = prove.serialize(proof)
    assert 'private-id' not in doc and '.wav' not in doc and str(tmp_path) not in doc
    assert 'wall_sec' not in doc and 'agent_pcm' not in doc


def test_different_passing_timings_no_longer_give_identical_proofs(pinned, tmp_path):
    demo, first = _run(pinned, tmp_path, 'demo')
    own, second = _run(pinned, tmp_path, _agent(tmp_path))
    assert demo['exit_code'] == own['exit_code'] == 0
    assert first['replay']['caller_pcm_sha256'] == second['replay']['caller_pcm_sha256']
    assert 'yielded after 0.22s' in prove.render_text(own)
    assert demo['content_id'] != own['content_id']


def test_no_replay_measurement_on_a_frozen_clip(pinned):
    proof = prove.run_prove(contracts=pinned)
    assert proof['lanes'][0]['mode'] == 'frozen'
    assert 'measurement' not in proof['lanes'][0]
    assert 'talk-over' not in prove.render_text(proof)
