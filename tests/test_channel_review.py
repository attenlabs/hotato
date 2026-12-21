"""Regressions using only local, synthetic recordings."""

import json

import pytest

from hotato import autopsy, capture, channels, cli, scan, trust
from hotato._engine.audio import write_wav


@pytest.fixture
def pair(tmp_path):
    c, a = str(tmp_path / 'caller.wav'), str(tmp_path / 'agent.wav')
    write_wav(c, 8000, [[0.] * 8000 + [0.2, -0.2] * 4000 + [0.] * 8000])
    write_wav(a, 8000, [[0.1, -0.1] * 6000 + [0.] * 20000])
    return c, a


def test_pair_half_second_float_boundary():
    assert channels.pair_alignment(0.57, 1.07)['length_skew_sec'] == 0.5


def test_refusal_distinguishes_one_sample_over_limit():
    with pytest.raises(ValueError, match=r'0\.500125 s.*0\.5 s.*--aligned'):
        channels.pair_alignment(2, 2 + 4001 / 8000)


def test_attestation_must_be_explicit():
    with pytest.raises(ValueError, match='aligned'):
        channels.pair_alignment(2, 4, aligned='false')


def test_first_speaker_frame_boundary():
    assert channels.swap_check(.16, 1.16, 2, 1)['fired'] == 'first-speaker'


def test_shape_frame_boundary():
    caller = [True] * 30 + [False] * 10 + [True] * 30
    agent = [True] * 20 + [False] * 30 + [True] * 20
    assert channels.assess_mapping(caller, agent, .01, 0, 1)['fired'] == 'talk-time-shape'


def test_check_scan_agree_with_faint_early_noise(tmp_path):
    p = str(tmp_path / 'call.wav')
    caller = [.004, -.004] * 2000 + [0.] * 22000 + [.2, -.2] * 8000
    agent = [0.] * 12000 + [.2, -.2] * 4000 + [0.] * 24000
    write_wav(p, 8000, [caller, agent])
    result, _ = autopsy.run_autopsy(p, embed_audio=False)
    checked = result['channel_mapping']['swap_check']
    assert checked == scan.scan_recording(p)['channel_mapping']['swap_check']
    assert not checked['suspected']


def test_explicit_left_in_scan(pair, tmp_path, capsys):
    from hotato import audioin
    p = str(tmp_path / 'call.wav')
    audioin.interleave_mono_pair(*pair, p, aligned=True)
    assert cli.main(['scan', '--stereo', p, '--caller-channel', 'left', '--format', 'json']) == 0
    assert json.loads(capsys.readouterr().out)['channel_mapping']['source'] == 'flag'


def test_public_check_pair(pair, capsys):
    c, a = pair
    args = ['check', '--caller', c, '--agent', a, '--onset', '1']
    assert cli.main(args) == 2
    assert '--aligned' in capsys.readouterr().err
    assert cli.main([*args, '--aligned', '--format', 'json']) in (0, 1)
    event = json.loads(capsys.readouterr().out)['events'][0]
    assert event['pair_alignment']['alignment_source'] == 'attested'


def test_public_pair_comparison_with_report(pair, tmp_path):
    c, a = pair
    out = tmp_path / 'cmp.html'
    args = ['prove', '--before-caller', c, '--before-agent', a,
            '--after-caller', c, '--after-agent', a, '--onset', '1', '--out', str(out)]
    assert cli.main(args) == 2
    assert cli.main([*args, '--aligned']) == 0
    assert out.exists()


def test_capture_forwards_attestation(pair, capsys):
    c, a = pair
    capture.run_capture('livekit', caller=c, agent=a, aligned=True, onset=1, fmt='json')
    event = json.loads(capsys.readouterr().out)['events'][0]
    assert event['pair_alignment']['alignment_source'] == 'attested'


def test_ingest_pair_guard(pair, tmp_path):
    c, a = pair
    events = tmp_path / 'messages.jsonl'
    events.write_text('{"type":"SettingsApplied"}\n')
    args = ['ingest', '--stack', 'deepgram', '--event', str(events),
            '--caller', c, '--agent', a, '--keep', str(tmp_path)]
    assert cli.main(args) == 2
    assert cli.main([*args, '--aligned']) == 0


def test_mono_silence_is_neutral(tmp_path):
    p = str(tmp_path / 'mixed.wav')
    write_wav(p, 8000, [[.1, -.1] * 4000 + [0.] * 24000])
    result, html = autopsy.run_autopsy(p, embed_audio=False)
    assert 'agent quiet' not in html
    assert result['incidents'][0]['kind'] == 'SILENCE'


def test_clean_mono_does_not_claim_overlap_checks(tmp_path):
    p = str(tmp_path / 'mixed.wav')
    write_wav(p, 8000, [[.1, -.1] * 4000])
    result, html = autopsy.run_autopsy(p, embed_audio=False)
    assert 'no overlap onsets' not in autopsy.render_text(result)
    assert 'interruptions, talk-over and silence' not in html


@pytest.fixture
def copy_call(tmp_path):
    p = str(tmp_path / 'copy.wav')
    x = [.1, -.1] * 4000 + [0.] * 8000
    write_wav(p, 8000, [x, [-v / 2 for v in x]])
    return p


def test_trust_text_warns(copy_call, capsys):
    assert cli.main(['check', copy_call, '--trust-only']) == 0
    assert trust.NEAR_DUPLICATE_WARNING_PREFIX in capsys.readouterr().out


def test_html_warns(copy_call):
    _, html = autopsy.run_autopsy(copy_call, embed_audio=False)
    assert trust.NEAR_DUPLICATE_WARNING_PREFIX in html


def test_no_extra_decodes_for_warning(pair, tmp_path, monkeypatch):
    from hotato import audioin
    p = str(tmp_path / 'call.wav')
    audioin.interleave_mono_pair(*pair, p, aligned=True)
    reads = []
    read = trust._LazyChannels.read

    def count(self, channel, start, stop):
        reads.append(channel)
        return read(self, channel, start, stop)

    monkeypatch.setattr(trust._LazyChannels, 'read', count)
    monkeypatch.setattr(trust, '_waveform_copy_corr', lambda *args: 0.)
    trust.trust_report(p)
    assert not reads


@pytest.mark.parametrize('intro', ['silent', 'shared'])
def test_first_minute_does_not_decide_whole_call(tmp_path, intro):
    p = str(tmp_path / 'long.wav')
    prefix = ([0.] if intro == 'silent' else [.2, -.2]) * (60000 if intro == 'silent' else 30000)
    x = [.2, -.2] * 15000
    y = [.2, .2, -.2, -.2] * 7500 if intro == 'shared' else [.1, -.1] * 15000
    write_wav(p, 1000, [prefix + x, prefix + y])
    warned = any(w.startswith(trust.NEAR_DUPLICATE_WARNING_PREFIX)
                 for w in trust.trust_report(p)['warnings'])
    assert warned == (intro == 'silent')


def test_dc_offset_not_a_copy(tmp_path):
    p = str(tmp_path / 'dc.wav')
    write_wav(p, 8000, [[.10, .12] * 8000, [.11, .11, .13, .13] * 4000])
    assert not any(w.startswith(trust.NEAR_DUPLICATE_WARNING_PREFIX)
                   for w in trust.trust_report(p)['warnings'])


def test_sdk_event_keeps_alignment(pair):
    from hotato import sdk
    result = sdk.run_single(caller=pair[0], agent=pair[1], aligned=True, onset_sec=1.)
    assert result.events[0].pair_alignment['alignment_source'] == 'attested'


def test_sdk_stereo_event_keeps_its_original_fields(pair, tmp_path):
    from dataclasses import asdict

    from hotato import audioin, sdk

    stereo = str(tmp_path / 'stereo.wav')
    audioin.interleave_mono_pair(*pair, stereo, aligned=True)
    event = sdk.run_single(stereo=stereo, onset_sec=1.).events[0]
    assert 'pair_alignment' not in asdict(event)


def test_pin_help_advertises_attestation(capsys):
    with pytest.raises(SystemExit):
        cli.main(['pin', '--help'])
    assert '--aligned' in capsys.readouterr().out


def test_changelog_uses_public_command():
    from pathlib import Path
    changes = (Path(__file__).parents[1] / 'CHANGELOG.md').read_text().split('## [2.9.1]')[0]
    assert 'hotato check --trust-only' in changes and '`hotato trust`' not in changes


@pytest.mark.parametrize('fmt', ['html', 'csv'])
def test_public_pair_output(fmt, pair, tmp_path):
    dest = tmp_path / ('report.' + fmt)
    args = ['check', '--caller', pair[0], '--agent', pair[1], '--onset', '1',
            '--out', str(dest), '--format', fmt]
    assert cli.main(args) == 2
    assert not dest.exists()
    assert cli.main([*args, '--aligned']) in (0, 1)
    assert dest.exists()


def test_vapi_skew_does_not_recommend_unsupported_flag(pair, tmp_path, monkeypatch, capsys):
    import shutil
    monkeypatch.setattr(capture, '_download', lambda url, dest, timeout:
                        shutil.copyfile(pair[int(url[-1])], dest))
    assert not capture._vapi_build_stereo(('https://example.com/0', 'https://example.com/1'),
                                          str(tmp_path / 'out.wav'), timeout=1)
    err = capsys.readouterr().err
    assert 'differ in length' in err and '--aligned' not in err


def test_vapi_unreadable_pair_falls_back(tmp_path, monkeypatch):
    import wave

    from hotato import audioin

    monkeypatch.setattr(capture, '_download', lambda *args, **kwargs: None)

    def bad_audio(*args):
        raise wave.Error('bad header')

    monkeypatch.setattr(audioin, 'interleave_mono_pair', bad_audio)
    assert not capture._vapi_build_stereo(('https://example.com/0', 'https://example.com/1'),
                                          str(tmp_path / 'out.wav'), timeout=1)


def test_mono_method_does_not_claim_two_tracks(tmp_path):
    p = str(tmp_path / 'mixed.wav')
    write_wav(p, 8000, [[.1, -.1] * 4000])
    _, html = autopsy.run_autopsy(p)
    assert 'timing walk between the two tracks' not in html


def test_fix_flag_preserves_both_selected_tracks():
    suggestion = channels.swap_check(0., 2., 4., 3., caller_channel=2, agent_channel=3)
    assert suggestion['fix_flag'] == '--caller-channel 3 --agent-channel 2'
