"""A missing verdict is not an improvement. Check the public CLI paths."""
import json
import os
import shutil
from importlib import resources
from pathlib import Path

import pytest

from hotato import cli, scangate
from tests._symlink import file_symlink

DEMO = resources.files('hotato').joinpath('data/demo/failing/audio/fd-01-missed-interruption.example.wav')
EXAMPLE = (Path(__file__).resolve().parents[1] / 'examples' / 'autopsy' / 'audio'
           / 'autopsy-03-talk-over.example.wav')


def test_unjudged_with_critical_is_not_compared():
    bad = dict(source='a.wav', judged=False, critical=1,
               kind_stats={'talk-over': {'critical': 1}})
    good = dict(source='a.wav', judged=True, kind_stats={})
    for a, b in [(bad, good), (good, bad)]:
        gate = scangate.compare_runs([b], {'a.wav': a}, {})
        assert gate['result'] == 'not_judged'
        assert gate['calls'] == []


def test_refused_pair_blocks_folder_claim(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    for folder in ('before', 'after'):
        Path(folder, 'sub').mkdir(parents=True)
        shutil.copy(EXAMPLE, Path(folder, 'ok.wav'))
        shutil.copy(EXAMPLE, Path(folder, 'sub', 'missing.wav'))
    Path('before/sub/missing.wav').write_bytes(b'unreadable')
    assert cli.main(['scan', 'before']) == 0
    capsys.readouterr()
    saved, = Path('hotato-output').glob('scan-*.json')
    for base in ('before', str(saved)):
        for flags in ([], ['--fail-on-worse']):
            assert cli.main(['scan', 'after', '--against', base, '--format', 'json'] + flags) == 2
            result = json.loads(capsys.readouterr().out)
            assert result['gate']['result'] == 'not_judged'
            assert result['gate']['not_judged'] == ['sub/missing.wav']
            assert result['gate']['tally']['same'] == 1
            assert 'No overall comparison' in Path(result['report_path']).read_text()


def test_check_folder_report_destination(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    Path('calls').mkdir()
    shutil.copy(EXAMPLE, 'calls/call one.wav')
    Path('my reports').mkdir()
    for dest in ('my reports', 'new/reports/', 'new path/report.html'):
        assert cli.main(['check', 'calls', '--out', dest, '--format', 'json']) == 0
        path = Path(json.loads(capsys.readouterr().out)['report_path'])
        assert path == Path(dest) or path.parent == Path(dest)
        assert 'hotato scan' in path.read_text()


def test_check_never_replaces_input(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    shutil.copy(EXAMPLE, 'call.wav')
    for source in ('call.wav', '.'):
        assert cli.main(['check', source, '--out', 'call.wav']) == 2
        assert Path('call.wav').read_bytes() == EXAMPLE.read_bytes()


def test_failed_signal_check_cannot_be_fixed():
    from hotato import compare, prove_view
    bad = dict(event_id='e', verdict={'passed': False}, signal_check={'judged': False})
    good = dict(event_id='e', verdict={'passed': True})
    assert compare.classify_pair(True, bad, good) == 'not_scorable'
    assert prove_view.compare_rows([bad], [good])[0]['status'] == 'n/a'


def test_prove_saved_runs_name_the_side_and_keep_old_runs(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    cmd = ['prove', '--before', 'before.json', '--after', 'after.json', '--min-n', '1',
           '--out', 'proof', '--junit', 'proof/results.xml']
    for side in ('neither', 'before', 'after'):
        for name in ('before', 'after'):
            event = dict(event_id='call', expected_yield=True, verdict={'passed': name == 'after'})
            if name == side:
                event['signal_check'] = dict(judged=False, message='PRIVATE', faults=[
                    dict(code='too_quiet', channel='caller', judged=False)])
            doc = dict(tool='hotato', summary={}, events=[event])
            Path(name + '.json').write_text(json.dumps(doc))
        assert cli.main(cmd) == (0 if side == 'neither' else 2)
        out = capsys.readouterr().out
        if side == 'neither':
            assert 'fixed=1' in out
        else:
            assert side in out and 'caller' in out and 'fixed=0' in out
            assert 'PRIVATE' not in out and 'PASS' not in out
            for name in ('proof.json', 'proof.md', 'compare.html', 'results.xml'):
                page = Path('proof', name).read_text()
                assert 'PRIVATE' not in page and 'caller too quiet' in page
                assert side in page and 'FIXED' not in page


def test_prove_and_ab_refuse_copied_replay(tmp_path, monkeypatch, capsys):
    import sys

    from hotato import replay
    monkeypatch.chdir(tmp_path)
    assert cli.main(['pin', '--stereo', str(DEMO), '--onset', '2', '--expect', 'yield',
                     '--id', 'test', '--out', 'pins']) == 0
    Path('copy.py').write_text(
        'import os, sys\nn = int(os.environ["HOTATO_REPLAY_FRAME_BYTES"])\n'
        'while frame := sys.stdin.buffer.read(n):\n'
        '    sys.stdout.buffer.write(frame)\n    sys.stdout.buffer.flush()\n')
    copy = 'cmd:' + replay._quote_path(sys.executable) + ' copy.py'
    capsys.readouterr()
    assert cli.main(['prove', '--contracts', 'pins', '--replay-agent', copy]) == 2
    text = capsys.readouterr().out
    assert 'INCONCLUSIVE' in text and 'same signal' in text
    assert cli.main(['ab', '--contracts', 'pins', '--agent-a', copy, '--agent-b', copy]) == 2
    assert 'same signal' in capsys.readouterr().out


def test_scan_names_the_unjudged_side():
    bad = dict(source='a.wav', judged=False, not_judged_reason='caller too quiet')
    good = dict(source='a.wav', kind_stats={})
    for a, b, side in [(bad, good, 'previous'), (good, bad, 'current')]:
        gate = scangate.compare_runs([b], {'a.wav': a}, {'source': 'folder'})
        assert side + ': caller too quiet' in scangate.render_text(gate)


def test_prove_copied_split_tracks_cannot_be_fixed(tmp_path, capsys):
    from hotato._engine.audio import read_wav, write_wav
    audio = read_wav(str(DEMO))
    for name in ('caller', 'agent'):
        write_wav(str(tmp_path / (name + '.wav')), audio.sample_rate, [audio.get(0)])
    assert cli.main(['prove', '--before', str(DEMO), '--after-caller', str(tmp_path / 'caller.wav'),
                     '--after-agent', str(tmp_path / 'agent.wav'), '--onset', '2', '--expect', 'yield']) == 2
    out = capsys.readouterr().out
    assert 'reason (after)' in out and 'same signal' in out


def test_ab_winner_stands_only_if_missing_trials_cannot_change_it():
    from hotato import ab

    lost = {str(i): False for i in range(20)}
    held = {str(i): True for i in range(20)}
    one_missing = {**held, '0': None}
    assert ab.compare_trials(lost, one_missing)['verdict'] == 'b_better'
    assert ab.compare_trials(one_missing, lost)['verdict'] == 'b_worse'
    many_missing = {k: None if int(k) < 17 else True for k in held}
    assert ab.compare_trials(lost, many_missing)['verdict'] == 'not_judged'
    assert ab.compare_trials(many_missing, lost)['verdict'] == 'not_judged'
    # Equal results with a gap say nothing about the gap.
    assert ab.compare_trials(held, one_missing)['verdict'] == 'not_judged'


def test_ab_exit_code_keeps_a_measured_regression(monkeypatch, tmp_path, capsys):
    from hotato import ab, cli

    monkeypatch.chdir(tmp_path)
    lost = {str(i): False for i in range(20)}
    one_missing = {**{str(i): True for i in range(20)}, '0': None}

    def run(a, b, *flags):
        res = ab.compare_trials(a, b)
        res.update(agent_a='a', agent_b='b', note='', pinned=[], variants_per_contract=0,
                   not_judged=['A: variant: agent too quiet or obscured by noise'])
        monkeypatch.setattr(ab, 'run_ab', lambda *args, **kw: res)
        code = cli.main(['ab', '--contracts', '.', '--agent-a', 'cmd:a', '--agent-b', 'cmd:b', *flags])
        return code, capsys.readouterr().out

    code, text = run(one_missing, lost, '--fail-on-worse')
    assert code == 1 and 'B is worse' in text and '1 trial(s) could not be scored' in text
    assert run(lost, one_missing, '--fail-on-worse')[0] == 0
    assert run(one_missing, one_missing)[0] == 2


REAL = os.path.join(os.path.dirname(__file__), '..', 'corpus', 'real', 'audio')


@pytest.mark.parametrize('name', ['ami-en2002b-take-0772',    # caller on the agent's channel
                                  'ami-en2002b-take-0930'])   # agent on the caller's channel
def test_a_leak_that_was_found_never_supports_a_pass(name, capsys):
    # Either direction can fake a yield: the agent's voice stands in for a caller who
    # has stopped, the caller's makes a short pause of the agent look like a stop.
    from hotato import cli

    wav = os.path.join(REAL, name + '.example.wav')
    if not os.path.isfile(wav):
        pytest.skip('corpus/real/audio not present (partial checkout / sdist)')
    assert cli.main(['prove', '--before', wav, '--after', wav, '--expect', 'yield']) == 2
    out = capsys.readouterr().out
    assert 'NOT SCORABLE' in out and 'crosstalk' in out


def test_a_report_may_go_to_a_device(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert cli.main(['prove', '--before', str(EXAMPLE), '--after', str(EXAMPLE),
                     '--expect', 'hold', '--out', os.devnull]) == 0


def test_a_report_may_go_through_a_link(tmp_path, monkeypatch, capsys):
    from hotato import cli

    monkeypatch.chdir(tmp_path)
    wav = str(EXAMPLE)
    (tmp_path / 'old.html').write_text('old report')
    file_symlink(tmp_path / 'latest.html', 'old.html')
    file_symlink(tmp_path / 'call.html', wav)
    prove = ['prove', '--before', wav, '--after', wav, '--expect', 'hold', '--out']
    assert cli.main(prove + ['latest.html']) == 0
    before = open(wav, 'rb').read()
    assert cli.main(prove + ['call.html']) == 2
    assert open(wav, 'rb').read() == before
