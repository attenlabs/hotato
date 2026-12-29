"""Neither a v2 placeholder nor a v1 refusal with raw numbers is a score."""
import csv
import json

import pytest

from hotato import (
    aggregate,
    assert_,
    baseline,
    compare,
    contract,
    core,
    diagnose,
    export,
    pr_report,
    prove_view,
    report,
    verify,
)


@pytest.fixture(params=['missing', 'raw'])
def refused(request, tmp_path):
    if request.param == 'missing':
        return core.run_suite(audio_dir=str(tmp_path))
    wav = core._bundled_audio_path('01-hard-interruption', '.example.wav')
    return core.run_single(stereo=wav, snr_gate_db=120)


def test_rendering(refused):
    cfg = core.ScoreConfig()
    models = [report._event_model(e, [], 0.01, cfg) for e in refused['events']]
    html = report._render_page(refused, models, cfg)
    md = report._render_md(refused, models, cfg)
    assert 'NOT SCORABLE' in html and '>n/a</b></span>' in html
    assert '| n/a | n/a | n/a | n/a | n/a | NOT SCORABLE |' in md
    assert 'Every scorable event passed' not in html
    assert report._analytics_data(refused, models) == {'tty': [], 'no_yield': [], 'tov': []}
    rows = prove_view.compare_rows(refused['events'], refused['events'])
    assert rows[0]['status'] == 'n/a'
    assert rows[0]['after']['did_yield'] is rows[0]['after']['talk_over'] is None


def test_team_and_export(refused):
    agg = aggregate.aggregate_runs([{'file': f, 'env': refused} for f in ('a', 'b')],
                                   max_response_gap_sec=1)
    assert 'n/a' in aggregate.build_team_page_html(agg)
    assert agg['talk_over_sec'] is agg['pass_rate']['latest'] is None
    assert agg['latency_sla']['passed'] is None
    assert all(v is None for v in export._pooled_latency_summary(refused['events']).values())
    row = dict(zip(export.EVENT_COLUMNS, export._event_row(refused['events'][0])))
    assert row['passed'] == 'false'
    assert row['did_yield'] == row['seconds_to_yield'] == row['talk_over_sec'] == ''
    assert row['reasons']


def test_export_missing_files(tmp_path):
    out = tmp_path / 'out'
    res = export.run_export(suite='barge-in', audio_dir=str(tmp_path), out_dir=str(out),
                            max_response_gap_sec=1)
    assert res['latency_sla']['passed'] is None
    saved = json.loads((out / 'envelope.json').read_text())
    assert saved.pop('process_exit_code') == 2  # nobody judged it
    assert saved == res['env']
    with (out / 'events.csv').open() as f:
        rows = list(csv.DictReader(line for line in f if not line.startswith('#')))
    assert len(rows) == res['env']['summary']['not_scorable']
    assert all(r['scorable'] == r['passed'] == 'false' and r['reasons'] for r in rows)
    assert all(r['did_yield'] == r['talk_over_sec'] == '' for r in rows)


def test_gates(refused):
    e = refused['events'][0]
    assert compare.classify_pair(True, e, e) == 'not_scorable'
    assert verify._pooled([e])['talk_over_sec'] is None
    assert diagnose.diagnose_envelope(refused)['battery']['failed'] == 0
    with pytest.raises(ValueError, match='nothing was measured'):
        baseline.check_envelopes(baseline.parse_tolerances('talk_over_sec: 1'), refused, refused)
    for a in [dict(kind='outcome', all_of=[{'field_present': 'verdict.did_yield'}]),
              dict(kind='latency', field='verdict.talk_over_sec', max=1)]:
        ctx = assert_.build_context(timing=refused['events'])
        assert assert_.evaluate_assertion(dict(id='a', **a), ctx)['status'] == 'INCONCLUSIVE'


def test_contract_consumers(refused):
    e = refused['events'][0]
    m = contract._measurement_from_event(e)
    assert m['passed'] is m['did_yield'] is m['talk_over_sec'] is None
    r = dict(id='a', scorable=False, not_scorable_reason=e['not_scorable_reason'],
             passed=False, measurement=m)
    assert pr_report._contract_units({'results': [r]})[0]['status'] == pr_report.NOT_SCORABLE
    pytest.importorskip('sqlalchemy')
    from hotato.cloud import testset
    assert not testset._measured(r)
    assert testset._figures(r) == {}
    assert testset._explain(r, 'yield').startswith('not scorable:')
