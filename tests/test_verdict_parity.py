"""Verdict and error parity across the public scoring surfaces."""
import csv
import json
import os
import shutil
import struct
import sys
import wave
from pathlib import Path

import pytest

import hotato
from hotato import contract, run_suite, sdk
from tests._hang import run_process

ROOT = Path(hotato.__file__).parent / 'data'
GOOD = ROOT / 'audio/01-hard-interruption.example.wav'
BAD = ROOT / 'demo/failing/audio/fd-01-missed-interruption.example.wav'


@pytest.fixture(autouse=True)
def source_on_path(monkeypatch):
    import os
    src = str(ROOT.parents[1])
    # Child processes run in tmp_path, not the test runner's working directory.
    paths = os.environ.get("PYTHONPATH", "").split(os.pathsep)
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join([src] + [os.path.abspath(p) for p in paths if p]))


def run(cwd, *args):
    return run_process([sys.executable, '-m', 'hotato', *args], cwd=cwd,
                          capture_output=True, text=True)


def make_call(path, silent):
    with wave.open(str(GOOD)) as w:
        params = w.getparams()
        assert params.nchannels == params.sampwidth == 2
        raw = w.readframes(w.getnframes())
    with wave.open(str(path), 'wb') as w:
        w.setparams(params)
        w.writeframes(bytes(len(raw)) if silent else
                      b''.join(raw[i:i + 2] * 2 for i in range(0, len(raw), 4)))


@pytest.mark.parametrize('silent', [True, False])
def test_sdk(tmp_path, silent):
    make_call(tmp_path / 'call.wav', silent)
    r = sdk.run_single(tmp_path / 'call.wav', onset_sec=2.4, expect='yield')
    c = run(tmp_path, 'check', 'call.wav', '--onset', '2.4', '--expect', 'yield', '--format', 'json')
    assert c.returncode == 2
    assert not r.passed, (r.summary, r.events[0].scorable)


def test_report_rejects_identical_channels(tmp_path):
    make_call(tmp_path / 'call.wav', False)
    assert run(tmp_path, 'check', 'call.wav').returncode == 2
    c = run(tmp_path, 'check', 'call.wav', '--out', 'r.html')
    path = tmp_path / 'r.html'
    green = path.exists() and 'ALL PASS' in path.read_text(encoding='utf8')
    assert c.returncode == 2 and not green, (c.returncode, green)


def test_no_silent_drop(tmp_path):
    contract.create_contract(stereo=str(GOOD), onset_sec=2.4, expect='yield',
                             contract_id='working', out_dir=str(tmp_path))
    (tmp_path / 'second.hotato').mkdir()
    c = run(tmp_path, 'prove', '--contracts', '.', '--format', 'json')
    assert c.returncode == 2, c.stdout
    assert 'second.hotato' in json.loads(c.stdout)['lanes'][0]['refusal']
    for path in ('.', 'second.hotato'):
        c = run(tmp_path, 'contract', 'verify', path, '--format', 'json')
        assert c.returncode == 2 and 'second.hotato' in json.loads(c.stdout)['message']


@pytest.mark.parametrize('root', [[], None, 7, 'string', False, {}])
def test_bad_root(tmp_path, root):
    (tmp_path / 'contract.json').write_text(json.dumps(root), encoding='utf8')
    c = run(tmp_path, 'contract', 'verify', '.', '--format', 'json')
    assert c.returncode == 2, c.stderr
    assert json.loads(c.stdout)['ok'] is False


def test_report(tmp_path):
    c = run(tmp_path, 'check', str(BAD), '--platform', 'vapi', '--format', 'md', '--out', 'report.md')
    assert c.returncode == 0
    text = (tmp_path / 'report.md').read_text(encoding='utf8')
    html, audio = text.startswith('<!doctype'), 'data:audio/' in text
    assert not html and not audio, (html, audio)


@pytest.mark.parametrize('flags,expected', [([], 0), (['--fail-on', 'critical'], 1)])
def test_gate(tmp_path, flags, expected):
    plain = run(tmp_path, 'check', str(BAD), *flags)
    assert plain.returncode == expected
    c = run(tmp_path, 'check', str(BAD), *flags, '--out', 'r.html', '--score-yield')
    assert c.returncode == 1, c.stderr  # --out keeps the default yield gate
    assert ('--fail-on' in c.stderr) == (not flags)


def test_limits():
    labels = run_suite()['limits']['does_not_do']
    saved = labels[:]
    try:
        labels.clear()
        assert run_suite()['limits']['does_not_do'] == saved
    finally:
        labels[:] = saved


def pytest_gate(tmp_path, monkeypatch, scenarios, audio, *extra):
    monkeypatch.setenv('PYTEST_DISABLE_PLUGIN_AUTOLOAD', '1')
    monkeypatch.delenv('PYTEST_ADDOPTS', raising=False)
    (tmp_path / 'test_ok.py').write_text('def test_ok(): assert True\n', encoding='utf8')
    cmd = [sys.executable, '-m', 'pytest', '--rootdir', str(tmp_path),
           '-p', 'hotato.pytest_plugin', '-p', 'no:cacheprovider', '--hotato-suite',
           '--hotato-suite-audio', str(audio), '--hotato-suite-scenarios', str(scenarios),
           'test_ok.py', *extra]
    return run_process(cmd, cwd=tmp_path, capture_output=True, text=True)


def test_pytest_gate_without_terminal(tmp_path, monkeypatch):
    demo = ROOT / 'demo/failing'
    for extra in ([], ['-p', 'no:terminal']):
        c = pytest_gate(tmp_path, monkeypatch, demo / 'scenarios', demo / 'audio', *extra)
        assert c.returncode == 1, (extra, c.stdout, c.stderr)
        if not extra:
            assert '0 of 2 events pass (failed=2)' in c.stdout


@pytest.mark.parametrize('fmt', ['md', 'csv'])
def test_unusable_export(tmp_path, fmt):
    make_call(tmp_path / 'call.wav', False)
    c = run(tmp_path, 'check', 'call.wav', '--format', fmt, '--out', 'out', '--score-yield')
    assert c.returncode == 2, c.stderr
    if fmt == 'csv':
        env = json.loads((tmp_path / 'out/envelope.json').read_text(encoding='utf8'))
        assert env['summary']['passed'] == 0 and env['summary']['not_scorable'] == 1
    else:
        assert 'NOT SCORABLE' in (tmp_path / 'out').read_text(encoding='utf8')


def test_unusable_custom_suite(tmp_path):
    make_call(tmp_path / 'call.example.wav', False)
    (tmp_path / 'call.json').write_text(json.dumps({'id': 'call', 'caller_onset_sec': 2.4}))
    result = sdk.run_suite(scenarios=tmp_path, audio=tmp_path)
    assert not result.passed and not result.events[0].passed
    assert result.summary.not_scorable == 1


def test_bad_nested_contract_fields(tmp_path, capsys):
    from hotato import cli
    contract.create_contract(stereo=str(GOOD), onset_sec=2.4, expect='yield',
                             contract_id='working', out_dir=str(tmp_path))
    path = tmp_path / 'working.hotato/contract.json'
    original = path.read_text(encoding='utf8')
    for key, value in [('trust', [1]), ('trust.warnings', [False]), ('event.onset_sec', {}),
                       ('source.stack', []), ('policy.pass_conditions.max_talk_over_sec', True),
                       ('measurement.diarization', {'speaker_map': ['caller']}),
                       ('assertions', {'version': 1, 'assertions': [42]}), ('attestation', 'bad')]:
        doc = json.loads(original)
        node = doc
        parts = key.split('.')
        for part in parts[:-1]:
            node = node[part]
        node[parts[-1]] = value
        path.write_text(json.dumps(doc), encoding='utf8')
        assert cli._dispatch(['contract', 'verify', str(tmp_path), '--format', 'json']) == 2, key
        assert json.loads(capsys.readouterr().out)['ok'] is False


@pytest.mark.parametrize('flags', [['--platform', 'vapi'], ['--fail-on', 'critical']])
def test_output_never_implies_audio(tmp_path, flags):
    for name in ('copy.md', 'copy.html'):
        c = run(tmp_path, 'check', str(BAD), *flags, '--out', name)
        assert c.returncode == int('--fail-on' in flags), c.stderr
        text = (tmp_path / name).read_text(encoding='utf8')
        assert 'data:audio/' not in text
        assert text.startswith('# ') == name.endswith('.md')
        assert '[CRITICAL]' in c.stdout
        if name.endswith('.md'):
            assert '[CRITICAL]' in text
        else:
            assert '<section class="card pcard critical"' in text


@pytest.mark.parametrize('flags,code', [([], 0), (['--fail-on', 'critical'], 1)])
def test_platform_csv(tmp_path, flags, code):
    c = run(tmp_path, 'check', str(BAD), '--platform', 'vapi', '--format', 'csv', '--out', 'csv', *flags)
    assert c.returncode == code, c.stderr
    assert 'first setting to check (vapi):' in c.stdout
    assert (tmp_path / 'csv/events.csv').is_file()


def mixed_set(tmp_path, failing=False):
    for label in sorted((ROOT / 'scenarios').glob('0*.json'))[:3]:
        shutil.copy(label, tmp_path)
        wav = label.stem + '.example.wav'
        shutil.copy(ROOT / 'audio' / wav, tmp_path)
    make_call(tmp_path / GOOD.name, False)
    if failing:
        shutil.copy(BAD, tmp_path)
        shutil.copy(ROOT / 'demo/failing/scenarios/fd-01-missed-interruption.json', tmp_path)


@pytest.mark.parametrize('failing,code', [(False, 2), (True, 1)])
def test_incomplete_battery(tmp_path, monkeypatch, failing, code):
    mixed_set(tmp_path, failing)
    result = sdk.run_suite(scenarios=tmp_path, audio=tmp_path)
    assert result.summary.passed == 2 and result.failed == int(failing)
    assert not result.passed and result.process_exit_code == code
    assert result.exit_code == 1  # 2.7 failed the duplicate against scenario 01's limits
    assert [e.event_id for e in result.events if e.scorable is False] == ['01-hard-interruption']
    for extra in ([], ['-p', 'no:terminal']):
        c = pytest_gate(tmp_path, monkeypatch, tmp_path, tmp_path, *extra)
        assert c.returncode == 1, (c.stdout, c.stderr)
        assert 'NOT SCORABLE 01-hard-interruption' in (c.stderr if extra else c.stdout)


@pytest.mark.parametrize('command,flags', [('run', ['--format', 'text']),
                                           ('report', ['--out', 'report.html']),
                                           ('export', ['--out', 'exported'])])
def test_incomplete_battery_cli(tmp_path, monkeypatch, capsys, command, flags):
    from hotato import cli
    mixed_set(tmp_path)
    monkeypatch.chdir(tmp_path)
    args = [command, '--suite', '--scenarios', '.', '--audio', '.', *flags]
    assert cli._dispatch(args) == 2
    io = capsys.readouterr()
    assert '01-hard-interruption' in io.out + io.err
    assert cli._dispatch([*args, '--no-fail']) == 0
    assert_notice(capsys.readouterr().err, GOOD.name)


def test_echo_is_a_label_not_a_filename(tmp_path):
    scenarios = shutil.copytree(ROOT / 'scenarios', tmp_path / 'labels')
    audio = shutil.copytree(ROOT / 'audio', tmp_path / 'calls')
    label = scenarios / '07-echo-bleed.json'
    data = json.loads(label.read_text(encoding='utf8'))
    renamed = audio / 'speakerphone.example.wav'
    (audio / (data['id'] + '.example.wav')).rename(renamed)
    data['id'] = 'speakerphone'
    label.write_text(json.dumps(data), encoding='utf8')
    result = sdk.run_suite(scenarios=scenarios, audio=audio)
    assert result.passed and result.summary.passed == 8
    data['reference_render'].pop('caller_is_echo_of_agent')
    label.write_text(json.dumps(data), encoding='utf8')
    result = sdk.run_suite(scenarios=scenarios, audio=audio)
    assert not result.passed and result.summary.not_scorable == 1
    data['reference_render']['caller_is_echo_of_agent'] = True
    label.write_text(json.dumps(data), encoding='utf8')
    make_call(renamed, False)
    assert sdk.run_suite(scenarios=scenarios, audio=audio).summary.not_scorable == 1


@pytest.mark.parametrize('fmt,out', [('html', 'r.html'), ('md', 'r.md'), ('csv', 'csv')])
def test_default_output_gate_explains_regression(tmp_path, fmt, out):
    args = ['--format', fmt, '--out', out, '--score-yield']
    c = run(tmp_path, 'check', str(BAD), *args)
    assert c.returncode == 1, c.stderr
    note, = [line for line in c.stderr.splitlines() if '--fail-on' in line]
    assert 'exit 1' in note and 'yield' in note
    for wav, extra in ((GOOD, []), (BAD, ['--no-fail'])):
        c = run(tmp_path, 'check', str(wav), *args, *extra)
        assert c.returncode == 0 and '--fail-on' not in c.stderr
        assert 'not judged' not in c.stderr.lower()


def test_no_fail_help(tmp_path):
    help_text = ' '.join(run(tmp_path, 'check', '--help').stdout.split())
    assert '--no-fail' in help_text and 'exit 0' in help_text
    assert 'not judged' in help_text and 'exit 2' in help_text


def test_utc_aliases_without_zone_database(monkeypatch):
    import datetime as dt
    for mod in ('fastapi', 'sqlalchemy', 'jinja2', 'argon2', 'cryptography', 'httpx', 'multipart'):
        pytest.importorskip(mod)
    from hotato.cloud import reports

    def unavailable(name):
        raise reports.ZoneInfoNotFoundError(name)

    monkeypatch.setattr(reports, 'ZoneInfo', unavailable)
    for name in ('UTC', 'Etc/UTC', 'utc', 'GMT'):
        assert reports.zone(name) is dt.timezone.utc
    with pytest.raises(ValueError, match='Europe/London'):
        reports.zone('Europe/London')


def remix(path, *, source=GOOD, copy_gain=None, delay_ms=0, caller_gain=1., agent_gain=1.,
          echo=0., silence=0):
    # Preserve the fixture's speech envelopes, overlapping turns and background.
    with wave.open(str(source)) as w:
        params = w.getparams()
        samples = list(struct.iter_unpack('<hh', w.readframes(w.getnframes())))
    delay = params.framerate * delay_ms // 1000
    raw = bytearray()
    for i, (caller, agent) in enumerate(samples):
        delayed = samples[i - delay][1] if i >= delay else 0
        left = (delayed * copy_gain if copy_gain is not None
                else caller * caller_gain + echo * delayed)
        raw.extend(struct.pack('<hh', int(left), int(agent_gain * agent)))
    with wave.open(str(path), 'wb') as w:
        w.setparams(params)
        w.writeframes(raw + bytes(silence * params.framerate * 4))


@pytest.mark.parametrize('gain,delay', [(0.999, 0), (-1., 0), (0.65, 120)])
def test_fail_on_refuses_correlated_channels(tmp_path, gain, delay):
    calls = tmp_path / 'calls'
    calls.mkdir()
    wav = calls / 'copy.wav'
    remix(wav, copy_gain=gain, delay_ms=delay)
    moment = run(tmp_path, 'check', str(wav), '--onset', '2.4', '--expect', 'yield')
    assert moment.returncode == 2 and 'cross-channel leakage' in moment.stdout
    for extra in ([], ['--out', 'r.md', '--platform', 'vapi']):
        c = run(tmp_path, 'check', str(wav), '--fail-on', 'critical', *extra)
        assert c.returncode == 2 and 'cross-channel leakage' in c.stderr
    c = run(tmp_path, 'check', str(calls), '--fail-on', 'warning')
    assert c.returncode == 2 and 'copy.wav' in c.stderr


@pytest.mark.parametrize('mix', [dict(echo=.02, delay_ms=90), dict(caller_gain=.2),
                                 dict(agent_gain=.15), dict(silence=30),
                                 dict(echo=.01, delay_ms=130, agent_gain=.3, silence=15)])
def test_fail_on_preserves_independent_turns(tmp_path, mix):
    wav = tmp_path / 'conversation.wav'
    remix(wav, **mix)
    moment = run(tmp_path, 'check', str(wav), '--onset', '2.4', '--expect', 'yield')
    assert moment.returncode in (0, 1), moment.stdout
    plain = run(tmp_path, 'check', str(wav), '--format', 'json')
    assert plain.returncode == 0, plain.stderr
    critical = json.loads(plain.stdout)['summary']['critical']
    gated = run(tmp_path, 'check', str(wav), '--fail-on', 'critical')
    assert gated.returncode == int(critical > 0), gated.stderr


def test_measured_failure_wins_but_no_fail_warns_about_coverage(tmp_path, capsys):
    from hotato import cli
    mixed_set(tmp_path, failing=True)
    args = ['run', '--suite', '--scenarios', str(tmp_path), '--audio', str(tmp_path), '--format', 'text']
    assert cli._dispatch(args) == 1
    assert 'exit_code=1' in capsys.readouterr().out
    assert cli._dispatch([*args, '--no-fail']) == 0
    io = capsys.readouterr()
    assert 'process_exit_code=0' in io.out and 'failed=1' in io.out
    assert_notice(io.err, GOOD.name)


def test_exploration_and_severity_gate_keep_separate_folder_results(tmp_path):
    calls = tmp_path / 'calls'
    calls.mkdir()
    remix(calls / 'copy.wav', copy_gain=.65, delay_ms=120)
    shutil.copy(GOOD, calls / 'good.wav')
    args = ['check', str(calls), '--format', 'json']
    plain = run(tmp_path, *args)
    gated = run(tmp_path, *args, '--fail-on', 'critical')
    assert (plain.returncode, gated.returncode) == (0, 2)
    a, b = json.loads(plain.stdout), json.loads(gated.stdout)
    assert a['counts']['analyzed'] == 2 and b['counts']['analyzed'] == 1
    assert b['refused'][0]['file'] == 'copy.wav'
    assert a['id'] != b['id'] and a['policy_sha'] != b['policy_sha']


def test_role_played_backchannel_survives_quiet_echo_and_silence(tmp_path):
    wav = tmp_path / 'backchannel.wav'
    remix(wav, source=BAD.with_name('fd-02-backchannel-yielded.example.wav'),
          echo=.01, delay_ms=130, agent_gain=.3, silence=15)
    moment = run(tmp_path, 'check', str(wav), '--onset', '2', '--expect', 'hold')
    assert moment.returncode == 1  # a measured failure, not a refusal
    plain = run(tmp_path, 'check', str(wav), '--format', 'json')
    assert plain.returncode == 0
    gated = run(tmp_path, 'check', str(wav), '--fail-on', 'critical', '--format', 'json')
    summary = json.loads(plain.stdout)['summary']
    assert gated.returncode == int(summary['critical'] > 0)
    assert json.loads(gated.stdout)['summary'] == summary


def shared_copy(env, recording):
    """The envelope as a shared copy writes it: the call is named "recording"
    and the provenance side path is blank (CHANGELOG, scored copies)."""
    shared = json.loads(json.dumps(env).replace(os.path.basename(recording), 'recording'))
    for event in shared['events']:
        for side in event.get('audio_provenance', {}).get('sides', []):
            side['path'] = ''
    return shared


def assert_notice(stderr, *names):
    line, = [s for s in stderr.splitlines() if 'not judged' in s.lower()]
    assert '--no-fail' in line
    for name in names:
        assert name in line and stderr.count(name) == 1


def short_stereo(path):
    # Two different, nonzero channels, but only 12 ms of audio.
    with wave.open(str(path), 'wb') as w:
        w.setparams((2, 2, 16000, 0, 'NONE', 'not compressed'))
        w.writeframes(b''.join(struct.pack('<hh', 100 * i, 7000 - 30 * i) for i in range(192)))


@pytest.mark.parametrize('problem', ['identical', 'silent', 'short', 'copy'])
def test_no_fail_single_keeps_the_refusal_in_output(tmp_path, problem):
    wav = tmp_path / (problem + '.wav')
    if problem == 'copy':
        remix(wav, copy_gain=.65, delay_ms=120)
    elif problem == 'short':
        short_stereo(wav)
    else:
        make_call(wav, problem == 'silent')
    args = ['check', wav.name, '--onset', '0' if problem == 'short' else '2.4',
            '--expect', 'yield', '--no-fail']
    c = run(tmp_path, *args, '--format', 'json')
    assert c.returncode == 0, c.stderr
    assert_notice(c.stderr, wav.name)
    env = json.loads(c.stdout)
    assert env['summary']['passed'] == 0 and env['summary']['not_scorable'] == 1
    for out in ('r.md', 'r.html'):
        c = run(tmp_path, 'check', wav.name, '--no-fail', '--out', out)
        assert c.returncode == 0, c.stderr
        assert_notice(c.stderr, wav.name)
        assert 'NOT SCORABLE' in (tmp_path / out).read_text(encoding='utf8')
    c = run(tmp_path, *args, '--format', 'csv', '--out', 'csv')
    assert c.returncode == 0, c.stderr
    assert_notice(c.stderr, wav.name)
    assert json.loads((tmp_path / 'csv/envelope.json').read_text(encoding='utf8')) == shared_copy(env, wav.name)


@pytest.mark.parametrize('cmd,extra', [('run', ['--format', 'json']),
                                       ('report', ['--out', 'r.html']),
                                       ('export', ['--out', 'csv'])])
def test_no_fail_aggregates_all_unjudged(tmp_path, monkeypatch, capsys, cmd, extra):
    from hotato import cli
    monkeypatch.chdir(tmp_path)
    for sid in ('one', 'two'):
        (tmp_path / (sid + '.json')).write_text(json.dumps({'id': sid}), encoding='utf8')
        make_call(tmp_path / (sid + '.example.wav'), sid == 'one')
    args = [cmd, '--suite', '--scenarios', '.', '--audio', '.', *extra]
    assert cli._dispatch(args) == 2
    capsys.readouterr()
    assert cli._dispatch([*args, '--no-fail']) == 0
    io = capsys.readouterr()
    assert_notice(io.err, 'one.example.wav', 'two.example.wav')
    if cmd == 'run':
        assert json.loads(io.out)['summary']['not_scorable'] == 2


def test_no_fail_does_not_suppress_input_or_usage_errors(tmp_path):
    (tmp_path / 'bad.wav').write_bytes(b'not a wav')
    for args in (['bad.wav', '--onset', '0'], ['bad.wav', '--out', 'r.html'],
                 ['missing.wav', '--out', 'csv', '--format', 'csv'],
                 [str(GOOD), '--onset', '1', '--expect', 'unknown']):
        c = run(tmp_path, 'check', *args, '--no-fail')
        assert c.returncode == 2 and 'not judged' not in c.stderr.lower()


def test_pytest_all_unjudged_is_failure_not_interruption(tmp_path, monkeypatch):
    for sid in ('first', 'last'):
        (tmp_path / (sid + '.json')).write_text(json.dumps({'id': sid}), encoding='utf8')
        make_call(tmp_path / (sid + '.example.wav'), sid == 'first')
    for flags in ([], ['-p', 'no:terminal']):
        c = pytest_gate(tmp_path, monkeypatch, tmp_path, tmp_path, *flags)
        assert c.returncode == 1
        output = c.stderr if flags else c.stdout
        assert 'NOT SCORABLE first' in output and 'NOT SCORABLE last' in output
        assert 'regression detected' not in output


BACKCHANNEL = ROOT / 'audio/02-backchannel-mhm.example.wav'


def hold_label(folder, sid, onset):
    data = {'id': sid, 'caller_onset_sec': onset, 'expected': {'yield': False}}
    (folder / (sid + '.json')).write_text(json.dumps(data), encoding='utf8')
    return folder / (sid + '.example.wav')


def empty_holds(folder):
    short_stereo(hold_label(folder, 'short', 2.4))
    short_stereo(hold_label(folder, 'tiny', 0.0))
    remix(hold_label(folder, 'absent', 2.1), source=BACKCHANNEL, caller_gain=0.)
    shutil.copy(BACKCHANNEL, hold_label(folder, 'past-end', 6.0))


def test_hold_requires_a_measurable_event(tmp_path, monkeypatch):
    empty_holds(tmp_path)
    result = sdk.run_suite(scenarios=tmp_path, audio=tmp_path)
    assert result.process_exit_code == 2 and not result.passed
    assert result.summary.not_scorable == 4
    assert result.summary.passed == result.summary.failed == 0
    assert all(not e.passed and e.not_scorable_reason for e in result.events)
    c = pytest_gate(tmp_path, monkeypatch, tmp_path, tmp_path)
    assert c.returncode == 1, c.stdout
    for event in result.events:
        assert 'NOT SCORABLE ' + event.event_id in c.stdout
    # The raw measurement API is not a gate.
    raw = run_suite(scenarios_dir=str(tmp_path), audio_dir=str(tmp_path))
    assert raw['summary']['passed'] == 4


@pytest.mark.parametrize('cmd,extra', [('run', ['--format', 'json']),
                                       ('report', ['--out', 'report.html']),
                                       ('report', ['--format', 'md', '--out', 'report.md']),
                                       ('export', ['--out', 'csv'])])
def test_unmeasurable_holds_in_every_output(tmp_path, monkeypatch, capsys, cmd, extra):
    from hotato import cli
    empty_holds(tmp_path)
    monkeypatch.chdir(tmp_path)
    args = [cmd, '--suite', '--scenarios', '.', '--audio', '.', *extra]
    assert cli._dispatch(args) == 2
    capsys.readouterr()
    assert cli._dispatch([*args, '--no-fail']) == 0
    io = capsys.readouterr()
    assert_notice(io.err, 'short.example.wav', 'tiny.example.wav', 'absent.example.wav', 'past-end.example.wav')
    if cmd == 'report':
        text = (tmp_path / extra[-1]).read_text(encoding='utf8')
        assert 'NOT SCORABLE' in text and 'ALL PASS' not in text
    else:
        env = json.loads(io.out if cmd == 'run' else (tmp_path / 'csv/envelope.json').read_text(encoding='utf8'))
        assert env['summary']['not_scorable'] == 4 and env['summary']['passed'] == 0
        assert all(e['scorable'] is False and not e['verdict']['passed'] for e in env['events'])
        if cmd == 'export':
            with (tmp_path / 'csv/events.csv').open(encoding='utf8', newline='') as f:
                rows = list(csv.DictReader(line for line in f if not line.startswith('#')))
            assert len(rows) == 4
            assert all(row['passed'] == 'false' and row['reasons'] for row in rows)


def test_hold_with_explicit_onset_cannot_supply_missing_caller(tmp_path):
    wav = tmp_path / 'absent.wav'
    remix(wav, source=BACKCHANNEL, caller_gain=0.)
    assert hotato.run_single(stereo=str(wav), onset_sec=2.1, expect='hold')['summary']['passed'] == 1
    result = sdk.run_single(wav, onset_sec=2.1, expect='hold')
    assert result.process_exit_code == 2 and not result.passed
    c = run(tmp_path, 'check', wav.name, '--onset', '2.1', '--expect', 'hold')
    assert c.returncode == 2 and 'NOT SCORABLE' in c.stdout


def test_hold_keeps_short_quiet_and_paused_backchannels(tmp_path):
    remix(hold_label(tmp_path, 'quiet', 2.1), source=BACKCHANNEL, caller_gain=.04)
    remix(hold_label(tmp_path, 'pause', 2.1), source=BACKCHANNEL, silence=25)
    # Keep just 90 ms of the caller's first mhm, shorter than the scan's
    # minimum total activity. The rest of the caller channel is silent.
    with wave.open(str(BACKCHANNEL)) as w:
        params = w.getparams()
        samples = struct.iter_unpack('<hh', w.readframes(w.getnframes()))
        frames = b''.join(struct.pack('<hh', c if 2.2 <= i / params.framerate < 2.29 else 0, a)
                          for i, (c, a) in enumerate(samples))
    with wave.open(str(hold_label(tmp_path, 'brief', 2.2)), 'wb') as w:
        w.setparams(params)
        w.writeframes(frames)
    # There may be no trailing silence to pad the turn at the end of a call.
    with wave.open(str(hold_label(tmp_path, 'at-end', 2.2)), 'wb') as w:
        w.setparams(params)
        w.writeframes(frames[:int(2.28 * params.framerate) * 4])
    result = sdk.run_suite(scenarios=tmp_path, audio=tmp_path)
    assert result.passed and result.summary.passed == 4
    assert all(e.passed for e in result.events)


def test_every_bundled_hold_remains_judged():
    for source in (ROOT, ROOT / 'demo/failing'):
        result = sdk.run_suite(scenarios=source / 'scenarios', audio=source / 'audio')
        holds = [e for e in result.events if not e.expected_yield]
        assert holds and all(e.scorable is not False for e in holds)
        assert all(e.passed == (source == ROOT) for e in holds)


def test_explicit_onset_outside_file_remains_a_usage_error(tmp_path):
    short_stereo(tmp_path / 'short.wav')
    for flags in ([], ['--no-fail']):
        c = run(tmp_path, 'check', 'short.wav', '--onset', '2.4', '--expect', 'yield',
                '--format', 'json', *flags)
        assert c.returncode == 2 and json.loads(c.stdout)['error_code'] == 'usage_error'
        assert 'not judged' not in c.stderr.lower()


def test_gate_does_not_replace_a_real_pytest_interruption():
    from types import SimpleNamespace

    from hotato import pytest_plugin
    session = SimpleNamespace(exitstatus=pytest.ExitCode.INTERRUPTED)
    pytest_plugin._fail_session(session)
    assert session.exitstatus == pytest.ExitCode.INTERRUPTED


# Frozen 2.7 score bits, not process statuses. A single CLI run already
# checked channel separation. Other single producers and sets scored raw.
# Both a passing and a failing delayed copy matter: refusal alone tells us
# nothing about the old bit. None means no such envelope for this input.
FIELD_CASES = [
    # recording       check   raw/suite   verify/prove
    ('good',             0,       0,           0),
    ('bad',              1,       1,           1),
    ('identical',        0,       1,        None),
    ('silent',           0,       0,        None),
    ('silent-caller',    1,       1,           1),
    ('copy',             0,       0,           1),
    ('copy-failing',     0,       1,           1),
    ('short',            1,       1,           1),
    ('missing',       None,       0,        None),
]


@pytest.fixture(params=FIELD_CASES, ids=lambda row: row[0])
def field_case(tmp_path, request):
    name, check, raw, verify = request.param
    wav = tmp_path / 'call.example.wav'
    if name in ('good', 'bad'):
        shutil.copy(GOOD if name == 'good' else BAD, wav)
    elif name in ('silent', 'identical'):
        make_call(wav, name == 'silent')
    elif name == 'silent-caller':
        remix(wav, caller_gain=0.)
    elif name.startswith('copy'):
        remix(wav, source=GOOD if name == 'copy' else BAD, copy_gain=.65, delay_ms=120)
    elif name == 'short':
        short_stereo(wav)
    else:
        assert name == 'missing'
    onset = 0. if name == 'short' else 2.4
    limits = dict(max_talk_over_sec=.8, max_time_to_yield_sec=.7)
    label = {'id': 'call', 'caller_onset_sec': onset, 'expected': {'yield': True, **limits}}
    (tmp_path / 'call.json').write_text(json.dumps(label), encoding='utf8')
    return name, check, raw, verify, dict(stereo=str(wav), onset_sec=onset, expect='yield', **limits)


def assert_score(env, bit, refused):
    assert env['exit_code'] == bit
    assert env['summary'].get('not_scorable', 0) == int(refused)
    if refused:
        assert not env['summary']['regression'] and not env['summary']['failed']
        assert not env['fix_map'] and not env['events'][0]['verdict']['passed']
        assert hotato.core.process_exit_code(env) == 2


def test_check_field(field_case, tmp_path, capsys):
    from hotato import cli, mcp_server
    name, check, exported, _, single = field_case
    moment = ['--onset', str(single['onset_sec']), '--expect', 'yield']
    if name != 'silent-caller':  # keep the exact CI reproducer too
        moment.extend(['--max-talk-over', '.8', '--max-time-to-yield', '.7'])
    args = ['check', single['stereo'], *moment, '--no-fail']
    if name == 'missing':  # no single score; the suite path below has a row
        assert cli.main([*args, '--format', 'json']) == 2
        error = json.loads(capsys.readouterr().out)
        assert error['exit_code'] == 2 and 'summary' not in error
        with pytest.raises((ValueError, OSError)):
            sdk.run_single(**single)
        return
    refused = name not in ('good', 'bad')
    assert cli.main([*args, '--format', 'json']) == 0
    env = json.loads(capsys.readouterr().out)
    assert_score(env, check, refused)
    # MCP wraps the same score in a separate process-status envelope.
    tool = mcp_server.run('check', {'recording': single['stereo'], 'extra_args': moment})
    assert tool['exit_code'] == (2 if refused else check)
    assert tool['result'] == env
    # --out routes through export, not run. Only the legacy bit can differ.
    dest = tmp_path / 'export'
    assert cli.main([*args, '--format', 'csv', '--out', str(dest)]) == 0
    saved = json.loads((dest / 'envelope.json').read_text(encoding='utf8'))
    # A shared copy names the call "recording" and blanks the side path
    # (CHANGELOG: scored copies and CSV exports); nothing else may differ.
    stereo = single['stereo']
    assert saved == {**shared_copy(env, stereo), 'exit_code': exported}


def test_json_status_beside_the_old_field(field_case, tmp_path, capsys):
    """A script that reads JSON must be able to tell a refusal from a pass."""
    from hotato import cli
    name, _, _, _, single = field_case
    if name == 'missing':
        return
    args = ['check', single['stereo'], '--onset', str(single['onset_sec']), '--expect', 'yield',
            '--max-talk-over', '.8', '--max-time-to-yield', '.7', '--format']
    status = cli.main([*args, 'json'])
    env = json.loads(capsys.readouterr().out)
    assert status == {'good': 0, 'bad': 1}.get(name, 2)
    assert env['process_exit_code'] == status
    assert cli.main([*args, 'json', '--no-fail']) == 0
    assert json.loads(capsys.readouterr().out)['process_exit_code'] == status
    dest = tmp_path / 'csv'
    cli.main([*args, 'csv', '--out', str(dest)])
    capsys.readouterr()
    saved = json.loads((dest / 'envelope.json').read_text(encoding='utf8'))
    assert saved['process_exit_code'] == status


@pytest.mark.parametrize('suite', [False, True], ids=['single', 'suite'])
def test_field_across_producers(field_case, tmp_path, capsys, suite):
    from hotato import cli, export, pytest_plugin, report
    name, _, bit, _, single = field_case
    refused = name not in ('good', 'bad')
    if suite:
        kwargs = dict(suite='barge-in', scenarios_dir=str(tmp_path), audio_dir=str(tmp_path))
        args = ['run', '--suite', '--scenarios', str(tmp_path), '--audio', str(tmp_path),
                '--no-fail', '--format', 'json']
        assert cli.main(args) == 0
        assert_score(json.loads(capsys.readouterr().out), bit, refused)
        raw = hotato.run_suite(**kwargs)
        result = sdk.run_suite(scenarios=tmp_path, audio=tmp_path)
    elif name == 'missing':
        with pytest.raises((ValueError, OSError)):
            hotato.run_single(**single)
        return
    else:
        kwargs = single
        raw = hotato.run_single(**single)
        result = sdk.run_single(**single)
    assert raw['exit_code'] == bit
    assert result.exit_code == bit
    assert result.process_exit_code == (2 if refused else bit)
    assert result.passed == (name == 'good')
    score = pytest_plugin.hotato_score.__wrapped__()
    assert_score(score(**kwargs), bit, refused)
    for build in (report.build_report_md, report.build_report_html):
        _, env = build(**kwargs)
        assert_score(env, bit, refused)
    dest = tmp_path / 'export'
    export.run_export(out_dir=str(dest), **kwargs)
    assert_score(json.loads((dest / 'envelope.json').read_text(encoding='utf8')), bit, refused)


def test_field_raw_consumers_and_trust(field_case):
    from hotato import capture, compare, trust
    name, gated, raw, _, single = field_case
    if name == 'missing':
        with pytest.raises((ValueError, OSError)):
            capture.score(single['stereo'])
        return
    path = single['stereo']
    options = {k: v for k, v in single.items() if k != 'stereo'}
    comparison = compare.compare_recordings(before_stereo=path, after_stereo=path, **options)
    for side in ('before', 'after'):
        assert comparison[side]['envelope']['exit_code'] == gated
    # Capture has no timing-limit arguments. Since 2.11.2 it gives no result
    # for one sound on both channels (CHANGELOG, "Read this before you update");
    # 2.7 returned a passing one. Trust has its own 0/2 health flag.
    if name in ('identical', 'silent'):
        with pytest.raises(ValueError, match='NOT SCORABLE'):
            capture.score(path, onset_sec=single['onset_sec'])
    else:
        captured = capture.score(path, onset_sec=single['onset_sec'])
        assert captured['exit_code'] == raw
    health = trust.trust_report(path)
    assert health['exit_code'] == (2 if name in ('identical', 'silent', 'silent-caller', 'short') else 0)


def test_field_pytest_session(field_case, tmp_path, monkeypatch):
    # The plugin uses the suite envelope but publishes only pytest's status.
    name = field_case[0]
    result = pytest_gate(tmp_path, monkeypatch, tmp_path, tmp_path)
    assert result.returncode == (0 if name == 'good' else 1), result.stderr
    if name not in ('good', 'bad'):
        assert 'NOT SCORABLE call' in result.stdout
        assert 'regression detected' not in result.stdout


def test_field_contract_and_proof(field_case, tmp_path):
    from hotato import prove
    name, _, _, expected, single = field_case
    create = dict(contract_id='call', out_dir=str(tmp_path), no_clip=True, **single)
    if expected is None:
        if name == 'missing':
            with pytest.raises((ValueError, OSError)):
                contract.create_contract(**create)
        else:
            with pytest.raises(ValueError, match='NOT SCORABLE'):
                contract.create_contract(**create)
        # No contract, so prove refuses the empty contracts lane.
        assert prove.run_prove(contracts=str(tmp_path))['exit_code'] == 2
        return
    contract.create_contract(**create)
    sink = {}
    proof = prove.run_prove(contracts=str(tmp_path), sink=sink)
    assert proof['exit_code'] == sink['contracts']['exit_code'] == expected
    assert sdk.verify_contracts(tmp_path).exit_code == expected
    assert sink['contracts']['refused'] == int(name.startswith('copy'))


def test_field_folder(field_case, tmp_path):
    from hotato import analyze, scanfolder
    name = field_case[0]
    if name == 'missing':
        with pytest.raises(ValueError):
            scanfolder.run_scan_folder(str(tmp_path))
        return
    ranked, _ = analyze.analyze_folder(str(tmp_path))
    assert 'exit_code' not in ranked
    for gate in (False, True):
        scan, calls = scanfolder.run_scan_folder(str(tmp_path), require_verdict=gate)
        assert 'exit_code' not in scan
        assert 'exit_code' not in scanfolder.build_envelope(scan, '2026-01-01T00:00:00Z')
        assert all('exit_code' not in call for call, _ in calls)
        measured = name in ('good', 'bad') or (not gate and name.startswith('copy'))
        assert len(calls) == int(measured)


def test_field_cloud_consumers(field_case, tmp_path):
    for module in ('fastapi', 'sqlalchemy', 'jinja2', 'argon2', 'cryptography', 'httpx', 'multipart'):
        pytest.importorskip(module)
    from hotato.cloud import testset, timing
    name, _, _, expected, single = field_case
    block, reason = timing._measure_or_reason(single['stereo'])
    if name in ('good', 'bad') or name.startswith('copy'):
        assert reason is None and 'exit_code' not in block
    else:
        assert block is None and reason
    # Cloud pins read individual contract results, never the top-level bit.
    row = None
    if expected is not None:
        contract.create_contract(contract_id='call', out_dir=str(tmp_path), no_clip=True, **single)
        verified = contract.verify_contracts(str(tmp_path))
        assert verified['exit_code'] == expected
        row = verified['results'][0]
        assert 'exit_code' not in row
    assert testset._measured(row) == (expected is not None and not name.startswith('copy'))


def test_field_snr_refusal_precedes_new_caller_activity_rule(tmp_path):
    wav = tmp_path / 'silent-caller.wav'
    remix(wav, caller_gain=0.)
    env = hotato.run_single(stereo=str(wav), onset_sec=2.4, gate_verdict_eligibility=True,
                            snr_gate_db=22.)
    assert_score(env, 0, True)


def test_field_existing_echo_refusal_beats_timing_failure(tmp_path):
    wav = tmp_path / 'duplicate.wav'
    make_call(wav, False)
    options = dict(stereo=str(wav), onset_sec=2.4, max_time_to_yield_sec=.7)
    assert hotato.run_single(**options)['exit_code'] == 1
    assert hotato.run_single(**options, echo_gate=True)['exit_code'] == 0
    result = sdk.run_single(**options, echo_gate=True)
    assert result.exit_code == 0 and result.process_exit_code == 2
    assert result.summary.not_scorable == 1 and result.failed == 0


@pytest.mark.parametrize('want_yield,bit', [(False, 0), (True, 1)])
def test_field_for_set_label_past_end(tmp_path, want_yield, bit):
    short_stereo(tmp_path / 'short.example.wav')
    label = {'id': 'short', 'caller_onset_sec': 2.4, 'expected': {'yield': want_yield}}
    (tmp_path / 'short.json').write_text(json.dumps(label), encoding='utf8')
    raw = hotato.run_suite(scenarios_dir=str(tmp_path), audio_dir=str(tmp_path))
    assert raw['exit_code'] == bit
    result = sdk.run_suite(scenarios=tmp_path, audio=tmp_path)
    assert result.exit_code == bit and result.process_exit_code == 2
    assert result.summary.not_scorable == 1 and result.failed == 0


def test_gated_suite_schema(field_case, tmp_path):
    js = pytest.importorskip('jsonschema')
    env = hotato.core._score_suite(scenarios_dir=str(tmp_path), audio_dir=str(tmp_path))
    version = '2' if field_case[0] == 'missing' else '1'
    schema = ROOT.parent / 'schema' / f'envelope.v{version}.json'
    js.validate(env, json.loads(schema.read_text(encoding='utf8')))
