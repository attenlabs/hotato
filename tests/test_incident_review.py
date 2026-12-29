"""Regression checks for selection, refusal and the read-only surfaces."""
import json
import random
import shlex
from pathlib import Path
from types import SimpleNamespace

import pytest

from hotato import analyze, autopsy, cli, contract, explain, fixture, investigate, retire, scan
from hotato import incident_actions as rule
from hotato._advice import quote_path
from hotato._engine.audio import write_wav
from hotato.cloud import turns


@pytest.fixture
def recording(tmp_path):
    rng = random.Random(81)
    sr = 8000
    caller = [rng.uniform(-.5, .5) if 2*sr <= i < 4*sr else 0 for i in range(10*sr)]
    agent = [rng.uniform(-.5, .5) if sr//4 <= i < 3*sr else 0 for i in range(10*sr)]
    for name, channels in [('call', [caller, agent]), ('caller', [caller]),
                           ('agent', [agent]), ('reverse', [agent, caller])]:
        write_wav(str(tmp_path / (name + '.wav')), sr, channels)
    return str(tmp_path / 'call.wav')


def row(**kw):
    return dict(kind='overlap_while_agent_talking', source='call.wav', t_sec=2., **kw)


def test_cloud_onset_never_falls_back():
    rows = [{'type': 'dead-air', 'at_s': 4}, {'type': 'barge_in', 'at_s': 2}]
    assert turns.pin_target(rows, 4) is None
    assert turns.pin_target(rows, 2.02) is rows[1]
    assert turns.pin_target([rows[1], dict(rows[1], at_s=2.01)], 2.01)['at_s'] == 2.01


def test_cloud_flags_survive_callview():
    pytest.importorskip('sqlalchemy')
    from hotato.cloud import callview, testset
    call = SimpleNamespace(incidents=[dict(type='barge-in', severity='critical', at_s=2,
                                          verdict_eligible=False)])
    assert testset.pick_incident(callview.incidents_for(call, None), 2) is None
    assert testset.pick_incident([dict(type='barge-in', at_s=2)], 2.02)


def test_review_no_target_no_fixture(monkeypatch):
    pytest.importorskip('sqlalchemy')
    from hotato.cloud import review
    case = SimpleNamespace(audio_path='call.wav', timeline={'onset': 4, 'incidents': [
        {'type': 'dead-air', 'at_s': 4}, {'type': 'barge-in', 'at_s': 2}]})
    monkeypatch.setattr(review, 'subject', lambda *_: (None, None, case))
    monkeypatch.setattr(review.simrun, 'audio_file', lambda *a: a[-1])
    assert review.moment(None, None, None)['onset'] is None


def test_explain_preserves_call_and_apx_filename(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    first = dict(row(), source='other.wav')
    Path('apx-data.json').write_text(json.dumps(dict(kind='analyze', candidates=[first, row()])))
    ref = 'apx-data.json#call:1'
    text = explain.explain(ref)['safe_next_action']
    for label in ('yield', 'hold'):
        assert f"hotato pin --promote {quote_path(ref)} --expect {label}" in text


def test_document_verdict_blocks_save_and_explain(tmp_path):
    doc = dict(kind='analyze', verdict_status={'eligible': False}, candidates=[row()])
    p = tmp_path / 'rank.json'
    p.write_text(json.dumps(doc))
    with pytest.raises(rule.ActionRefused, match='channels') as err:
        fixture.gate_candidate(doc, row(), path=str(p), call=None)
    assert explain.explain(f'{p}#1')['safe_next_action'] == str(err.value)


def test_rank_eligibility_persists(recording, tmp_path, monkeypatch):
    from hotato import trust
    orig = trust.trust_report
    monkeypatch.setattr(trust, 'trust_report', lambda *a, **k: dict(orig(*a, **k), verdict_eligible=False))
    path = tmp_path / 'rank.json'
    r, _ = investigate.run_investigate(recording, state_path=str(path))
    assert r['candidates'] and all(not c['eligible_actions'] for c in r['candidates'])
    assert not any(c['eligible_actions'] for c in json.loads(path.read_text())['candidates'])
    assert 'hotato pin' not in r['note']


def test_reverse_mapping(recording, tmp_path):
    agg, _ = analyze.analyze_folder(str(tmp_path), caller_channel=1, agent_channel=0)
    p = tmp_path / 'report.json'
    p.write_text(json.dumps(agg))
    ref = f'{p}#reverse:2'
    args = contract._resolve_raw_input(from_candidate=ref, stereo=None, caller=None, agent=None,
                                       folder=None, onset_sec=None)[0]
    assert args['caller_channel'] == 1 and args['agent_channel'] == 0


@pytest.mark.parametrize('method', ['promote', 'contract'])
def test_stale_candidate_refuses(recording, tmp_path, method):
    p = tmp_path / 'rank.json'
    p.write_text(json.dumps(dict(kind='analyze', candidates=[dict(row(), t_sec=2.6)])))
    out = tmp_path / 'out'
    with pytest.raises(rule.ActionRefused, match='selected'):
        if method == 'contract':
            contract.create_contract(from_candidate=f'{p}#1', contract_id='old', expect='hold', out_dir=str(out))
        else:
            fixture.promote_candidate(f'{p}#1', fixture_id='old', expect='hold', out_dir=str(out))
    assert not list(out.rglob('*'))


@pytest.mark.parametrize('mode', ['echo', 'absent', 'wrong-kind', 'pair'])
def test_rederive(mode, recording, tmp_path, monkeypatch):
    inputs = {'stereo': recording}
    kind, onset, typ = None, 2., 'stereo'
    if mode == 'echo':
        monkeypatch.setattr(scan, 'scan_recording', lambda *a, **k: {'candidates': [
            row(), dict(row(), kind='echo_correlated_activity', durations={'activity_sec': 1})]})
    if mode == 'absent':
        onset = 1.4
    if mode == 'wrong-kind':
        kind = 'agent_start_during_caller'
    if mode == 'pair':
        inputs = {n: str(tmp_path / (n+'.wav')) for n in ('caller', 'agent')}
        typ, onset = 'caller+agent', 4.1
    with pytest.raises(rule.ActionRefused):
        contract._gate_moment(kind, inputs, onset, typ, 0, 1, 'yield')


def test_autopsy_no_false_pin_line():
    i = dict(kind_key='barge-in', scan_kind='overlap_while_agent_talking', rank=1,
             id='apx-0123456789ab#1', verdict_eligible=False)
    result = dict(id='apx-0123456789ab', mode='stereo', incidents=[i])
    assert autopsy._next_step(result) is None
    assert 'not pinnable: channel' in autopsy.pin_line(result)


def test_invalid_result_hint(tmp_path):
    p = tmp_path / 'bad.json'
    p.write_text('!')
    for loader in (fixture._load_result, investigate.load_state):
        with pytest.raises(ValueError) as err:
            loader(str(p))
        assert 'hotato check' in str(err.value)


def test_docs_and_release_notes():
    root = Path(__file__).parents[1]
    text = (root / 'docs/INVESTIGATE.md').read_text()
    assert 'same shape `hotato check FOLDER`' not in text
    assert 'latency spike (silence timing)' in text
    notes = (root / 'CHANGELOG.md').read_text().split('## [2.10.0]', 1)[1].split('\n## [', 1)[0]
    assert 'command' in notes and 'null' in notes and 'analyze' in notes


def test_rank_help(capsys):
    with pytest.raises(SystemExit) as stop:
        cli.main(shlex.split('check --rank --help'))
    assert stop.value.code == 0
    text = capsys.readouterr().out
    # Old names appear only in the generated migration table at the end.
    text = text.split('Replaces commands removed in')[0]
    for old in ('investigate', 'fixture promote', 'pull', 'trust'):
        assert f'hotato {old}' not in text
    parser = cli.build_parser()
    for cmd in ('check --rank --stack vapi --call-id abc', 'check --demo',
                'scan --from vapi --demo --no-open', 'pin --promote rank.json#1 --expect hold'):
        args = shlex.split(cmd)
        parser.parse_args(retire.fold(parser, args) or args)


def test_flags_on_autopsy_and_monitor(recording, monkeypatch):
    from hotato import monitor, trust
    orig = trust.trust_report
    monkeypatch.setattr(trust, 'trust_report', lambda *a, **k: dict(orig(*a, **k), verdict_eligible=False))
    result, _ = autopsy.run_autopsy(recording)
    events, _ = monitor._event_incidents(result)
    assert any(i['type'] == 'barge-in' for i in events)
    assert not any(i['eligible_actions'] for i in result['incidents'])
    assert not any(rule.eligible_actions(rule.normalize(i)) for i in events)


def test_cloud_moments_keep_flags():
    rows = turns.moments([row(verdict_eligible=False, durations={'overlap_sec': 1})], 'apx-0123456789ab')
    assert turns.pin_target(rows) is None


def test_actual_eligible_row_pins(recording, tmp_path):
    res = scan.scan_recording(recording)
    path = tmp_path / 'scan.json'
    path.write_text(json.dumps(res))
    n = next(n for n, c in enumerate(res['candidates'], 1) if c['eligible_actions'])
    assert cli.main(['pin', '--promote', f'{path}#{n}', '--expect', 'yield',
                     '--id', 'selected', '--out', str(tmp_path)]) == 0
    assert (tmp_path / 'selected.hotato' / 'contract.json').is_file()


def test_rank_and_channel_flags_are_not_positional():
    from hotato import pincmd
    one = dict(row(two_channel=False), rank=1, scan_kind=row()['kind'])
    two = dict(row(), rank=2, scan_kind=row()['kind'])
    doc = dict(mode='stereo', incidents=[two, one])
    assert pincmd._resolve_incident(doc, 'apx-0123456789ab', 1) is one
    assert not rule.eligible_actions(pincmd._incident_of(doc, one))
    assert not investigate._next_entry(1, 'r.json#1', one, two_channel=True,
                                       verdict_eligible=True)['command']


def test_sidecar_never_retargets_old_page(tmp_path):
    def save(source):
        return Path(analyze.write_report_json({'candidates': [dict(row(), source=source)]},
                    str(tmp_path / (source + '.html')), name='hotato-analyze.json'))
    a, b = save('a'), save('b')
    assert a != b and save('b') == b
    assert json.loads(a.read_text())['candidates'][0]['source'] == 'a'


def test_no_pin_hint_for_visible_gap():
    gap = dict(source='call.wav', kind='long_response_gap', t_sec=3., durations={'gap_sec': 4.})
    doc = dict(source='call.wav', duration_sec=10, total_candidates=2,
               candidates=[gap, row()], note=scan.SCAN_NOTE)
    assert 'hotato pin' not in scan.render_text(doc, top=1)
    doc.update(calls_scanned=1, folder='.', calls_skipped=0, scanned=[doc.copy()])
    assert 'hotato pin' not in analyze.build_dashboard_html(doc, {}, top=1)


def test_swapped_scan_no_buttons(tmp_path):
    from tests import _trial_audio as ta
    path = str(tmp_path / 'swap.wav')
    ta.write_stereo(path, [(.2, 5.8)], [(2, 2.5)], 6)
    res = scan.scan_recording(path)
    assert res['candidates'] and res['channel_mapping']['swap_check']['suspected']
    assert not any(c['eligible_actions'] for c in res['candidates'])
    agg, files = analyze.analyze_folder(str(tmp_path))
    assert 'hotato pin' not in analyze.build_dashboard_html(agg, files)


def test_stale_timeline_ref():
    target = dict(type='barge-in', at_s=2., ref='apx-0123456789ab#1')
    tl = dict(incidents=[target], pin={'ref': target['ref']}, onset=4.)
    assert turns.timeline_pin(tl) is None
    tl['onset'] = 2.
    assert turns.timeline_pin(tl) is target
    target['type'] = 'dead-air'
    assert turns.timeline_pin(tl) is None


def test_after_report_uses_prove():
    html = contract._after_report_placeholder('test')
    assert 'hotato prove --before' in html
    assert 'hotato verify' not in html and 'hotato contract verify' not in html


def test_scan_saved_elsewhere_keeps_recording(recording, tmp_path, monkeypatch):
    reports = tmp_path / 'reports'
    reports.mkdir()
    monkeypatch.chdir(reports)
    path = reports / 'scan.json'
    assert cli.main(['scan', '--stereo', recording, '--out', str(path)]) == 0
    doc = fixture._load_result(str(path), allow_scan=True)
    chosen = next(c for c in doc['candidates'] if c['eligible_actions'])
    assert fixture._resolve_source_audio(doc, chosen, ref_path=str(path)) == recording


def test_review_call_does_not_replace_gap_with_healthy_yield(monkeypatch):
    pytest.importorskip('sqlalchemy')
    from hotato.cloud import review
    rows = [dict(type='dead-air', at_s=4, severity='critical'),
            dict(type='barge-in', at_s=2, severity='warning', detail='agent went silent')]
    call = SimpleNamespace(audio_path='call.wav', timeline={'incidents': rows}, incidents=rows)
    monkeypatch.setattr(review, 'subject', lambda *_: (call, None, None))
    monkeypatch.setattr(review.simrun, 'audio_file', lambda *a: a[-1])
    assert review.moment(None, None, None)['onset'] is None
    call.timeline['onset'] = 2
    assert review.moment(None, None, None)['onset'] == 2


def test_review_rechecks_recording_before_cutting_fixture(recording, tmp_path, monkeypatch):
    pytest.importorskip('sqlalchemy')
    from hotato.cloud import review
    case = SimpleNamespace(audio_path=recording, timeline={'onset': 2.6, 'incidents': [
        dict(type='barge-in', at_s=2.6, severity='critical')]})
    monkeypatch.setattr(review, 'subject', lambda *_: (None, None, case))
    monkeypatch.setattr(review.simrun, 'audio_file', lambda *a: a[-1])
    monkeypatch.setattr(review.simrun, 'artifact_root', lambda *_: str(tmp_path))
    monkeypatch.setattr(review.storage, 'publish', lambda *_: None)
    item = SimpleNamespace(id='1', title='one', source='case', project_id='p', fixture_id=None)
    review.label(None, None, item, SimpleNamespace(id='u', email='user@example.com'),
                 correct=True, expected='hold', note='', make_fixture=True)
    assert not item.fixture_id and 'selected' in item.fixture_detail
    assert not list((tmp_path / 'p').rglob('*'))


def test_call_view_refusal_survives_direct_add():
    pytest.importorskip('sqlalchemy')
    from hotato.cloud import testset
    with pytest.raises(testset.TestSetError, match='channels'):
        testset.add(None, None, None, None, source_kind='call', source_pk='1', label='x',
                    audio_rel=None, incident=dict(type='barge-in', at_s=2, pinnable=False))


def test_platform_hints_use_real_pin_refs(tmp_path):
    from hotato import healthcmd, initcmd, initwire
    res = initcmd.scaffold_starter('vapi', str(tmp_path))
    for text in (initcmd.render_starter_text(res), (tmp_path / 'HOTATO.md').read_text()):
        assert 'hotato-scan.json#1' not in text
        assert 'pin_refs' in text
    assert 'hotato scan --from retell' in healthcmd.retell_ids_message()
    assert 'hotato scan --from' in initwire._PULL_NOTE


def test_no_retired_commands_in_error_hints(tmp_path):
    from hotato import card
    path = tmp_path / 'empty.json'
    path.write_text('{}')
    for func, arg in ((explain.explain, str(path)), (explain.explain, ''), (card._render_verify, {})):
        with pytest.raises(ValueError) as exc:
            func(arg)
        assert 'hotato run' not in str(exc.value) and 'hotato verify' not in str(exc.value)


def test_untrusted_transcript_gap_not_called_mono():
    doc = {'verdict_status': {'mode': 'transcript'}, 'candidates': [
        dict(kind='long_response_gap', t_sec=1, durations={'gap_sec': 8})]}
    with pytest.raises(rule.ActionRefused, match='DEAD AIR'):
        fixture.gate_candidate(doc, doc['candidates'][0], path='rank.json', call=None)


def test_raw_pin_cannot_bypass_swapped_scan(tmp_path):
    from tests import _trial_audio as ta
    path = str(tmp_path / 'swap.wav')
    ta.write_stereo(path, [(.2, 5.8)], [(2, 2.5)], 6)
    out = tmp_path / 'pins'
    args = ['pin', '--stereo', path, '--onset', '2', '--id', 'swap', '--expect', 'hold',
            '--out', str(out)]
    assert cli.main(args) == 2
    assert not list(out.rglob('*'))
    assert cli.main(args + ['--confirm-channels']) == 0


def test_autopsy_uses_contract_threshold_for_pin_hints(recording, monkeypatch):
    from hotato import trust
    original = trust.trust_report

    def marginal(*args, **kwargs):
        report = original(*args, **kwargs)
        if kwargs.get('mode') == trust.VERDICT_MODE_CONTRACT:
            report['verdict_eligible'] = False
        return report

    monkeypatch.setattr(trust, 'trust_report', marginal)
    res, _ = autopsy.run_autopsy(recording)
    assert res['incidents'] and not any(i['eligible_actions'] for i in res['incidents'])


def test_unpinnable_dashboard_has_no_pin_instructions(recording, tmp_path):
    agg, files = analyze.analyze_folder(str(tmp_path))
    for c in agg['candidates']:
        c.update(verdict_eligible=False, eligible_actions={})
    html = analyze.build_dashboard_html(agg, files)
    assert 'pin button' not in html and 'hotato pin' not in html


def test_post_bad_time_never_defaults_to_a_different_row(monkeypatch):
    pytest.importorskip('sqlalchemy')
    pytest.importorskip('fastapi')
    from hotato.cloud import web
    monkeypatch.setattr(web, '_call', lambda *a: object())
    monkeypatch.setattr(web, '_pin_call', lambda *a: pytest.fail('must not pin a default row'))
    monkeypatch.setattr(web, '_call_page', lambda *a, **kw: (a[-1], kw['testset_error']))
    db = SimpleNamespace(rollback=lambda: None)
    assert web.call_to_testset('id', None, at_s='nan', db=db)[0] == 400


def test_dashboard_commands_match_rows_and_parse(recording, tmp_path):
    from tests.test_incident_actions import _Cmds
    agg, files = analyze.analyze_folder(str(tmp_path))
    page = _Cmds()
    page.feed(analyze.build_dashboard_html(agg, files))
    parser = cli.build_parser()
    assert len(page.cards) == len(agg['candidates']) > 0
    assert any(c['cmds'] for c in page.cards)
    for n, card in enumerate(page.cards, 1):
        eligible = agg['candidates'][n - 1]['eligible_actions']
        assert len(card['cmds']) == (2 if eligible else 0)
        for cmd in card['cmds']:
            args = shlex.split(cmd)[1:]
            assert args[:3] == ['pin', '--promote', f'hotato-analyze.json#{n}']
            parser.parse_args(retire.fold(parser, args) or args)
