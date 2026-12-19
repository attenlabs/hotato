"""Exercise the final report strings, not just the escaping helper."""
import html
import re

import pytest

from hotato import contract, failure_record, failure_render, pr_report, report
from tests._failure_sources import make_test_run
from tests.test_pr_comment import pr_comment

BAD = ('guest\\|slot `\r\n```\n~~~\n<!-- hide --><details><img src="bad">'
       '![pic](https://bad.test) @octocat #123 www.bad.test')


def inert(body):
    for raw in ('<!-- hide', '<details>', '<img src=', '![pic]', '](https://bad',
                '@octocat', '#123', 'www.bad', '\n~~~', '\n```\n~~~'):
        assert raw not in body
    assert '&lt;details&gt;' in body and '&#64;octocat' in body and '&#35;123' in body
    # An input backslash immediately before a pipe must not cancel its escape.
    assert r'guest\\\|slot' in body
    assert body.count('```') % 2 == 0


def verify():
    return dict(kind='contract-verify', dir=BAD, exit_code=1, count=1,
                summary=dict(passed=0, failed=1), results=[dict(
                    id=BAD, expect=BAD, passed=False, scorable=False,
                    not_scorable_reason=BAD)])


def test_pr_subject_rows_diff_files_and_base_error():
    doc = verify()
    kw = dict(base_label=BAD, records={BAD: BAD}, cards={BAD: BAD})
    body = pr_report.render_pr_report(doc, base_doc=dict(doc, results=[]), **kw)
    inert(body)
    assert len(re.findall(r'(?m)^\| ', body)) == 4
    assert body.count('<!--') == 1
    inert(pr_report.render_pr_report(doc, base_note=BAD, **kw))
    assert pr_report.safe_url('https://example.org/\n') is None


@pytest.mark.parametrize('render', [contract.render_verify_step_summary,
                                    contract.render_verify_pr_comment])
def test_contract_markdown(render):
    doc = verify()
    doc['summary']['passed'] = BAD
    inert(render(doc))
    assert '<img src=' not in contract.render_verify_html(doc)


def test_envelope_comment_scenarios_reasons_and_baseline():
    verdict = dict(passed=False, reasons=[BAD], talk_over_sec=1)
    events = [dict(event_id=BAD, verdict=verdict), dict(event_id=BAD, scorable=False),
              dict(event_id='slow ' + BAD, verdict=dict(verdict, passed=True))]
    base = dict(events=[dict(event_id='slow ' + BAD, verdict=dict(passed=True))])
    body = pr_comment.render_markdown(dict(events=events, summary={'failed': BAD}), base)
    inert(body)
    assert 'vs base' in body and 'NOT SCORABLE' in body
    assert len(re.findall(r'(?m)^\| ', body)) == 5


def test_truncation_preserves_verdict_rows_and_fences():
    doc = verify()
    doc['results'][0]['scorable'] = True
    doc['results'] *= 250
    for body in (pr_report.render_pr_report(doc, max_rows=250),
                 pr_report.render_pr_report(doc, max_rows=1, reproduce='🌵' * 20000)):
        assert body.splitlines()[:2] == [pr_report.MARKER, '## hotato: FAIL']
        assert len(body.encode()) < 65536 and 'Truncated' in body
        assert body.count('```') % 2 == 0
    body = pr_comment.render_markdown(dict(events=[dict(event_id='🌵' * 20000, scorable=False)]))
    assert body.startswith(pr_comment.MARKER) and 'scenarios pass' in body
    assert len(body.encode()) < 65536 and 'Truncated' in body


def test_report_transcripts_events_trace_assertions_and_provenance():
    cfg = report.ScoreConfig()
    events = [dict(event_id=BAD, category=BAD, verdict=dict(passed=False, reasons=[BAD]),
                   fix=dict(title=BAD, detail=BAD, fix_class=BAD), transcript_context=ctx)
              for ctx in [dict(text='reply ' + BAD),
                          dict(segments=[dict(start=0, end=1, text='segment ' + BAD)])]]
    models = [report._event_model(e, [], .01, cfg) for e in events]
    env = dict(events=events, suite=BAD, stack=BAD, summary=dict(passed=0, failed=2))
    kw = dict(trace={'spans': [dict(type='tool_call', name=BAD, attributes={'args': BAD}),
                               dict(type='event', text=BAD)]},
              assertions=dict(schema='assert.v1', summary={'deterministic': {'inconclusive': BAD}},
                              results=[dict(id=BAD, kind='outcome', reason=BAD, met=BAD, of=2)]),
              rubric=dict(summary={'error': BAD}, results=[dict(id=BAD, rationale=BAD)]),
              reliability=dict(aggregate={'n': 1}, note=BAD, invalid_count=BAD),
              forensic={'interrupted_speech': [dict(event='cancel', text_state='preserved', text=BAD)]},
              conversation={'origin': dict(kind='real', provider=BAD), 'conversation_id': BAD})
    md = report._render_md(env, models, cfg, **kw)
    inert(md)
    for label in ['reply ', 'segment ', 'args=', 'cancel at', 'provider:']:
        assert label in md
    page = report._render_page(env, models, cfg, **kw)
    assert html.escape(BAD) in page and '<img src=' not in page
    assert '<!-- hide' not in page and '<details>' not in page
    assert events[0]['event_id'] == BAD


def test_failure_record_and_index():
    record = failure_record.project(make_test_run())
    record['subject']['test_id'] = record['headline'] = BAD
    record['reproduction']['argv'] = [BAD]
    body = failure_render.render_markdown(record)
    assert body.count('```') == 4
    inert(body.split('```bash')[0])
    assert html.escape(BAD) in failure_render.render_html(record)
    index = failure_render.build_record_index([record], 'digest', 1)
    index['records'][0]['directory'] = BAD
    inert(failure_render.render_index_md(index))


def test_failure_record_reliability_rejects_text_as_counts():
    record = failure_record.project(make_test_run())
    rel = record['dimensions']['reliability']
    rel.update(passes=BAD, trials=BAD)
    assert '(? of ? trials passed)' in failure_render.render_markdown(record)
    rel['pass_at_1'] = None
    assert 'no repetition data (trials=?)' in failure_render.render_markdown(record)


def test_comparison_and_markup_in_the_same_cell():
    md = '\n'.join(report._trace_md({'spans': [{'text': 'n=3 < 5 ' + BAD}]}))
    assert 'n=3 < 5' in md
    inert(md)


def test_mixed_cell_protects_real_references_not_measurements():
    row = report._md_row(['pass@1=0.400 n<5 [ok] @octocat #123 a@b.test'])
    assert 'pass@1=0.400 n<5 [ok]' in row
    assert '@octocat' not in row and '#123' not in row and 'a@b.test' not in row
    assert '[label][target]' not in report._md_row(['[label][target]'])
    assert '[target]:' not in report._md_row(['[target]: /somewhere'])


def test_reliability_metadata_still_escaped():
    data = dict(aggregate={'n': BAD, 'ci': {'low': 0.07, 'high': 0.83, 'method': BAD}},
                cells=[{'cell': {'locale': BAD}, 'runs': BAD}])
    md = '\n'.join(report._reliability_block_md(data))
    inert(md)
    assert '| 95% Wilson CI (on pass@1) | [0.070, 0.830] (' in md
    # n is also the default k, plus method, locale and runs.
    assert md.count('&lt;details&gt;') == 5


def test_reliability_bullet_cannot_define_a_reference():
    data = dict(aggregate={'n': 0}, invalid_count=1,
                invalid=[dict(run_id='[review]', reason='/review')])
    lines = report._reliability_block_md(data)
    assert r'- \[review\]: /review' in lines


def test_contract_comment_escapes_every_check_field():
    from hotato.contract import render_verify_pr_comment
    bad = "x | <img src=x> @team [a](http://e.example) `y`"

    def check(**kw):
        return {"id": bad, "status": bad, "label": bad, "expected": {}, **kw}

    out = render_verify_pr_comment({
        "exit_code": 1, "count": 1, "summary": {"passed": 0, "failed": 1},
        "results": [{"id": bad, "passed": False, "scorable": False, "assertions": {"results": [
            check(kind="state", of=bad, met=bad),
            check(kind="tool_call", expected={"count": bad}, actual={"count": bad}),
            check(kind=bad)]}}]})
    rows = [line for line in out.splitlines() if line.startswith("- ")]
    assert len(rows) == 3
    for row in rows:
        assert "<img" not in row and "@team" not in row and "](http" not in row, row
