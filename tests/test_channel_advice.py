"""A swap warning makes attribution conditional, not timing or severity."""
import json
import math
import shlex
from pathlib import Path

import pytest


@pytest.fixture
def recording(tmp_path, monkeypatch):
    # Exercise the same energy detector and channel check without a platform.
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / 'src/hotato'))
    from _engine import audio

    def tone(start, end, hz):
        return [0.25 * math.sin(2 * math.pi * hz * i / 8000) if start <= i / 8000 < end else 0.
                for i in range(80000)]

    path = "Pat's call.wav"
    audio.write_wav(path, 8000, [tone(.5, 8, 180), tone(2, 5, 240)])
    return path


@pytest.mark.parametrize('source', ['default', 'assumed', 'platform', 'flag', 'file'])
def test_advice_requires_a_confirmed_side_on_suspicious_audio(recording, source):
    import channels
    from _engine import audio, vad

    signal = audio.read_wav(recording)
    tracks = [vad.energy_vad(*audio.frame_rms(signal.get(i), 8000)).active for i in (0, 1)]
    swap = channels.swap_check(*(vad.first_active_sec(t, .01) for t in tracks),
                               *(sum(t) * .01 for t in tracks), caller_channel=0, agent_channel=1)
    assert swap['suspected']
    mapping = channels.mapping_block(0, 1, source == 'flag', swap, source=source)
    if source in ('default', 'assumed'):
        assert 'advice_withheld' in mapping
        assert 'hotato check FILE --caller-channel right' in mapping['advice_withheld']
        notice = channels.local_advice(dict(channel_mapping=mapping, source=recording))
        assert shlex.split(notice[notice.index('hotato check'):]) == [
            'hotato', 'check', recording, '--caller-channel', 'right']
    else:
        assert 'advice_withheld' not in mapping
    assert 'advice_withheld' not in channels.mapping_block(0, 1, False, dict(swap, suspected=False))


def test_suspicious_check_keeps_the_measurement_but_not_the_setting(recording, capsys):
    from hotato import autopsy, cli, handoff

    assert cli.main(['check', recording, '--platform', 'vapi', '--fail-on', 'critical']) == 1
    output = capsys.readouterr().out
    assert 'SpeakingPlan' not in output

    result, page = autopsy.run_autopsy(recording, platforms=['vapi'])
    confirmed, _ = autopsy.run_autopsy(recording, platforms=['vapi'], channel_explicit=True)
    right, _ = autopsy.run_autopsy(recording, platforms=['vapi'], caller_channel=1, channel_explicit=True)
    assert 'raise startSpeakingPlan.waitSeconds' in autopsy.render_text(confirmed)
    assert 'lower stopSpeakingPlan.voiceSeconds' in autopsy.render_text(right)
    assert result['summary'] == confirmed['summary']
    for key in ('id', 't_sec', 'measurements', 'severity', 'kind_key'):
        assert [i[key] for i in result['incidents']] == [i[key] for i in confirmed['incidents']]
    assert all(i['fix'] == [] for i in result['incidents'])
    doc = handoff.build_handoff(result, recording)
    _, generic = autopsy.run_autopsy(recording)
    for view in (autopsy.render_text(result), autopsy.render_brief(result), page, generic,
                 json.dumps(result), json.dumps(doc), handoff.render_handoff_html(doc)):
        assert 'SpeakingPlan' not in view and 'first setting to check' not in view.lower()
        assert view.count('Advice withheld') == 1
        assert 'If the left channel is the caller' in view
    assert recording not in json.dumps(doc)
    line = next(l for l in autopsy.render_brief(result).splitlines() if 'Advice withheld' in l)
    assert shlex.split(line[line.index('hotato check'):]) == [
        'hotato', 'check', recording, '--caller-channel', 'right', '--platform', 'vapi']


def test_folder_keeps_a_file_specific_confirmation(recording):
    from hotato import scanfolder

    known = Path('known.wav').resolve()
    known.write_bytes(Path(recording).read_bytes())
    result, calls = scanfolder.run_scan_folder('.', caller_by_file={str(known): 0})
    assert len(calls) == 2
    assert [c['source'] for c in result['calls'] if c.get('advice_withheld')] == [recording]
    assert scanfolder.render_text(result, []).count('Advice withheld') == 1
    assert scanfolder.build_scan_report_html(result, []).count('Advice withheld') == 1


def test_a_known_platform_layout_waits_for_nobody(recording, capsys):
    from hotato import capture, ingest

    for side, source in ((0, 'platform'), (None, 'assumed')):
        ingest._scan_and_report('vapi', capture._RecordingPath(recording, side), caller_channel=None,
                                agent_channel=None, out=None, fmt='json', top=20, min_gap=2.0)
        mapping = json.loads(capsys.readouterr().out)['channel_mapping']
        assert mapping['source'] == source and mapping['swap_check']['suspected']
        assert ('advice_withheld' in mapping) == (source == 'assumed')


def test_a_mixed_platform_folder_waits_only_for_the_unknown_file(recording, monkeypatch):
    from hotato import capture, scanfolder

    Path('calls').mkdir()
    for name in ('known.wav', 'unknown.wav'):
        Path('calls', name).write_bytes(Path(recording).read_bytes())
    monkeypatch.setattr(capture, '_known_caller', lambda p: 0 if str(p).endswith('/known.wav') else None)
    rows, sides = [{'path': f'calls/{n}.wav'} for n in ('known', 'unknown')], {}
    caller, agent = capture._folder_channels('vapi', 'calls', rows, None, None, sides)
    result, _ = scanfolder.run_scan_folder('calls', caller_channel=caller, agent_channel=agent,
                                           caller_by_file=sides['by_file'], known_files=sides['known_files'])
    assert [c['source'] for c in result['calls'] if c.get('advice_withheld')] == ['unknown.wav']


@pytest.mark.parametrize('flags, side, waits', [
    ([], 0, True), (['--caller-channel', 'left'], 0, False),
    (['--agent-channel', 'right'], 0, False), (['--caller-channel', 'right'], 1, False)])
def test_a_side_named_on_the_command_line_is_used_for_a_file_and_a_folder(recording, capsys, flags, side, waits):
    from hotato import cli

    Path('calls').mkdir()
    Path('calls', 'a.wav').write_bytes(Path(recording).read_bytes())
    for command in (['check', recording], ['check', 'calls'], ['scan', 'calls'], ['scan', '--stereo', recording]):
        cli.main([*command, *flags, '--format', 'json'])
        doc = json.loads(capsys.readouterr().out)
        assert doc['channel_mapping']['caller_channel'] == side, command
        withheld = [doc['channel_mapping'], *(c for c in doc.get('calls') or [] if isinstance(c, dict))]
        assert any('advice_withheld' in d for d in withheld) == waits, command
    cli.main(['check', 'calls', *flags])
    assert ('Advice withheld' in capsys.readouterr().out) == waits


def test_a_folder_run_with_the_side_named_is_stored_apart(recording, capsys):
    from hotato import cli

    Path('calls').mkdir()
    Path('calls', 'a.wav').write_bytes(Path(recording).read_bytes())
    stored = []
    for flags in ([], ['--caller-channel', 'left']):
        cli.main(['check', 'calls', *flags, '--format', 'json'])
        stored.append(Path(json.loads(capsys.readouterr().out)['envelope_path']).read_text())
    assert ['advice_withheld' in s for s in stored] == [True, False]


@pytest.fixture
def cropped_swap(tmp_path, monkeypatch):
    """The bundled missed interruption with its sides reversed and its first 1.2 s
    cut off: no side speaks first by much, so only the talk time gives it away."""
    import hotato
    from hotato._engine import audio

    monkeypatch.chdir(tmp_path)
    demo = Path(hotato.__file__).parent / 'data/demo/failing/audio/fd-01-missed-interruption.example.wav'
    signal = audio.read_wav(str(demo))
    cut = int(1.2 * signal.sample_rate)
    for name, sides in (('swapped.wav', (1, 0)), ('right.wav', (0, 1))):
        audio.write_wav(name, signal.sample_rate, [signal.get(i)[cut:] for i in sides])
    return 'swapped.wav'


def test_a_call_that_pin_refuses_for_its_channels_gets_no_setting(cropped_swap, capsys):
    from hotato import autopsy, cli

    assert cli.main(['check', cropped_swap, '--platform', 'vapi', '--fail-on', 'critical']) == 1
    output = capsys.readouterr().out
    assert 'SpeakingPlan' not in output and 'channel mapping not confirmed' in output
    line = next(l for l in output.splitlines() if 'Advice withheld' in l)
    assert 'talks much more than the other' in line and 'add --caller-channel left' in line
    assert shlex.split(line[line.index('hotato check'):]) == [
        'hotato', 'check', cropped_swap, '--caller-channel', 'right', '--platform', 'vapi']
    result, page = autopsy.run_autopsy(cropped_swap, platforms=['vapi'])
    assert not result['channel_mapping']['swap_check']['suspected']
    for view in (autopsy.render_text(result), autopsy.render_brief(result), page):
        assert 'SpeakingPlan' not in view and 'If the left channel is the caller' in view


@pytest.mark.parametrize('name, options, setting', [
    ('swapped.wav', dict(caller_channel=1, channel_explicit=True), 'lower stopSpeakingPlan.voiceSeconds'),
    ('swapped.wav', dict(channel_explicit=True), 'raise startSpeakingPlan.waitSeconds'),
    ('swapped.wav', dict(channel_known=True), 'raise startSpeakingPlan.waitSeconds'),
    ('right.wav', {}, 'lower stopSpeakingPlan.voiceSeconds')])
def test_a_named_or_ordinary_side_keeps_its_setting(cropped_swap, name, options, setting):
    from hotato import autopsy

    result, _ = autopsy.run_autopsy(name, platforms=['vapi'], **options)
    assert 'advice_withheld' not in result['channel_mapping']
    assert setting in autopsy.render_text(result)


def test_a_folder_never_gives_one_calls_figures_to_another(cropped_swap, recording):
    from hotato import scanfolder

    Path('calls').mkdir()
    Path('calls', 'a.wav').write_bytes(Path(cropped_swap).read_bytes())
    alone, _ = scanfolder.run_scan_folder('calls')
    assert 'talks much more than the other (' in scanfolder.render_text(alone, [])
    Path('calls', 'b.wav').write_bytes(Path(recording).read_bytes())
    both, _ = scanfolder.run_scan_folder('calls')
    assert len([c for c in both['calls'] if c.get('advice_withheld')]) == 2
    for view in (scanfolder.render_text(both, []), scanfolder.build_scan_report_html(both, [])):
        assert view.count('Advice withheld') == 1 and 'talks much more than the other (' not in view
        assert 'talks much more than the other in at least one of these calls' in view
        assert '--caller-channel right' in view and 'add --caller-channel left' in view
