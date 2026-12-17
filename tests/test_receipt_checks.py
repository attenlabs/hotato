"""Check the same recorded actions with the rules of judge assert."""
import json
from pathlib import Path

import pytest

from hotato import assert_, cli


def case():
    return {"tools": [{"t": 1, "name": "refund", "arguments": {"order": "B"}, "ok": True,
                       "result": {"status": "refunded"}}],
            "rules": [{"id": "money", "kind": "task", "tool": "refund",
                       "args": {"order": "B"}, "result": {"status": "refunded"}}]}


def verdict(span, expected):
    rule = dict(id='receipt', kind='tool_result', name=span['name'], result_subset=expected)
    return assert_.evaluate_assertion(rule, assert_.build_context(spans=[span]))['status']


def receipt(result, **fields):
    return dict(type='tool_call', name='refund', arguments={'order': 'B'}, start_sec=1.,
                end_sec=1.2, result=result, **fields)


REFERENCE = Path(__file__).parent / 'fixtures' / 'reference-agent' / 'tests'


def test_reference_receipts():
    rejected = []
    for path in sorted(REFERENCE.glob('*.test.json')):
        rules = json.loads(path.read_text(encoding='utf8'))['assertions']['deterministic']
        for rule in rules:
            if rule['kind'] != 'tool_result':
                continue
            span = receipt(rule['result_subset'], ok=True)
            span['name'] = rule['name']
            assert verdict(span, span['result']) == 'PASS', path.name
            bad = dict(span, ok=False, error='timeout')
            assert verdict(bad, span['result']) == 'FAIL', path.name
            rejected.append(path.name)
    assert len(rejected) >= 20


@pytest.mark.parametrize('status', ['queued', 'scheduled', 'cancelled', 'failed', 'declined'])
def test_contradicted(status):
    expected = {'status': status}
    for failure in ({'ok': False}, {'attributes': {'success': False}}, {'error': 'timeout'}):
        assert verdict(receipt(expected, **failure), expected) == 'FAIL'
    assert verdict(receipt(expected), expected) == 'PASS'


@pytest.mark.parametrize('status', ['rescheduled', 'updated', 'shipped', 'active', 200, None])
def test_unrequested_status(status):
    result = {'ref': 3}
    if status is not None:
        result['status'] = status
    assert verdict(receipt(result), {'ref': 3}) == 'PASS'
    assert verdict(receipt(result), {'status': 'paid'}) == 'FAIL'


@pytest.mark.parametrize('flags', [{'success': False}, {'is_error': True}, {'isError': True},
                                   {'failed': True}, {'errors': ['timeout']}, {'error_type': 'Timeout'},
                                   {'error.type': 'Timeout'}, {'status_code': 503}])
def test_trace_flags(flags):
    doc = case()
    result = doc['rules'][0]['result']
    for extra in (flags, {'attributes': flags}):
        span = receipt(result, ok=True, **extra)
        assert verdict(span, result) == 'FAIL'
    good = receipt(result, ok=True, attributes={'success': True, 'failed': False, 'errors': []})
    assert verdict(good, result) == 'PASS'


@pytest.mark.parametrize('extra', [{'state': 'declined'}, {'approved': False}, {'reversed': True},
                                   {'reversal': True}, {'status': 'reversed'}, {'result': {'status': 'declined'}},
                                   {'data': {'state': 'declined'}}, {'result': 'declined'}])
def test_negative_result(extra):
    doc = case()
    expected = doc['rules'][0]['result'] = {'ref': 3}
    event = doc['tools'][0]
    event['result'] = dict(expected, **extra)
    assert verdict(receipt(event['result']), expected) == 'INCONCLUSIVE'
    event['result'] = dict(expected, approved=True, reversed=False)
    event['arguments'].update(extra)


@pytest.mark.parametrize('kind,field', [('tool_result', 'absent'), ('tool_result', 'args'),
                                        ('tool_call', 'args'), ('phrase', 'abnsent')])
def test_unknown_field(tmp_path, capsys, kind, field):
    rule = {'id': 'check123', 'kind': kind, field: True}
    rule.update({'regex': 'ok'} if kind == 'phrase' else {'name': 'refund'})
    path = tmp_path / 'rules.json'
    path.write_text(json.dumps({'version': 1, 'assertions': [rule]}))
    turns = tmp_path / 'call.json'
    turns.write_text('[{"role":"agent","text":"ok"}]')
    code = cli.main(['judge', 'assert', '--assertions', str(path), '--transcript', str(turns)])
    assert code == 2
    err = capsys.readouterr().err
    assert 'check123' in err and field in err


@pytest.mark.parametrize('field', ['description', 'note', 'notes', 'comment'])
def test_a_rule_may_carry_a_note_for_its_reader(field):
    rule = {'id': 'r1', 'kind': 'phrase', 'regex': 'ok', field: 'why we check this'}
    assert_.validate_assertions_doc({'version': 1, 'assertions': [rule]})


def test_error_payload_and_conflicting_flags():
    doc = case()
    expected = doc['rules'][0]['result']
    for span in (receipt(expected, ok=True, attributes={'type': 'error'}),
                 receipt(dict(expected, type='error'), ok=True)):
        assert verdict(span, expected) == 'FAIL'
    span = receipt(expected, ok=True, failed=False, attributes={'failed': True})
    assert verdict(span, expected) == 'FAIL'


@pytest.mark.parametrize('rule', [
    dict(kind='count', tool='charge', count={'max': 1, 'typo': 0}),
    dict(kind='tool_call', name='charge', count={'min': 1, 'typo': 0}),
    dict(kind='tool_call', never_before={'tool': 'charge', 'until': 'verify', 'typo': 1}),
    dict(kind='sequence', steps=[{'tool': 'charge', 'typo': 1}]),
    dict(kind='outcome', all_of=[{'tool_called': 'charge', 'typo': 1}]),
])
def test_nested_rule_fields(rule):
    with pytest.raises(ValueError, match='check123.*typo'):
        assert_.validate_assertions_doc({'version': 1, 'assertions': [dict(rule, id='check123')]})


def test_pending_receipt_is_not_a_completed_task():
    doc = case()
    expected = doc['rules'][0]['result'] = {'status': 'pending'}
    doc['tools'][0]['result'] = expected
    assert verdict(receipt(expected), expected) == 'PASS'


@pytest.mark.parametrize('outcome', [
    {'status': 'declined'}, {'status': 'failed'}, {'status': 'expired'},
    {'approved': False}, {'reversed': True}, {'state': 'rejected'},
    {'reversal': True}, {'result': 'declined'},
    {'status': 'declined', 'approved': False},
])
def test_expected_refusal_is_field_specific(outcome):
    span = receipt(dict(outcome), ok=True)
    assert verdict(span, outcome) == 'PASS'
    span['result']['id'] = 'A'
    assert verdict(span, {'id': 'A'}) == ('FAIL' if 'failed' in outcome.values() else 'INCONCLUSIVE')
    span['result']['state'] = 'revoked'
    assert verdict(span, outcome) in ('FAIL', 'INCONCLUSIVE')       # another value of the same field, or one not asked


@pytest.mark.parametrize('failure', [
    {'ok': False}, {'success': False}, {'failed': True}, {'error': 'over limit'},
    {'errors': 'timeout'}, {'error_type': 'Timeout'}, {'error.type': 'Timeout'},
    {'is_error': True}, {'isError': True}, {'http_status': 400}, {'status_code': 503},
])
def test_even_an_explicit_rule_cannot_accept_an_invocation_error(failure):
    expected = {'status': 'declined'}
    for span, rule in [(receipt(expected, **failure), expected),
                       (receipt(dict(expected, **failure), ok=True), dict(expected, **failure))]:
        assert verdict(span, rule) == 'FAIL'


def test_an_expected_refusal_cannot_cover_another_level_or_field():
    expected = {'status': 'declined'}
    for span in (receipt(dict(expected, approved=False), ok=True),
                 receipt(dict(expected, data={'status': 'declined'}), ok=True),
                 receipt(expected, attributes={'status': 'failed'}, ok=True)):
        assert verdict(span, expected) != 'PASS'
    assert verdict(receipt({'approved': False}, ok=True), {'approved': 0}) == 'FAIL'


def test_explicit_nested_answer_is_not_an_invocation_flag():
    answer = {'data': {'status': 'declined'}}
    assert verdict(receipt(answer, ok=True), answer) == 'PASS'
    answer['data']['success'] = False
    assert verdict(receipt(answer, ok=True), answer) == 'FAIL'


@pytest.mark.parametrize('envelope', ['result', 'data', 'response', 'output'])
def test_receipt_rows_cannot_hide_failure(envelope):
    rule = {'id': 'group'}
    for rows in ([[{'response': {'success': False}}]], [{'error_type': 'timeout'}]):
        span = receipt(dict(rule, **{envelope: rows}), ok=True)
        assert verdict(span, rule) == 'FAIL'
    # A normal page of results need not be a deeply nested envelope.
    rows = [{'status': 'confirmed', 'id': n} for n in range(50)]
    span = receipt(dict(rule, **{envelope: rows}), ok=True)
    span['result']['history'] = [{'status': 'failed'}]
    assert verdict(span, rule) == 'PASS'
    rows[-1]['status'] = 'failed'       # a row is data, such as an old order
    assert verdict(span, rule) == 'PASS'
    rows[-1]['error'] = 'timeout'
    assert verdict(span, rule) == 'FAIL'


def test_explicit_list_refusal_still_checks_each_invocation_flag():
    expected = {'data': [{'id': 1, 'status': 'declined'}, {'id': 2, 'status': 'paid'}]}
    assert verdict(receipt(expected, ok=True), expected) == 'PASS'
    expected['data'][0]['failed'] = True
    assert verdict(receipt(expected, ok=True), expected) == 'FAIL'


@pytest.mark.parametrize('failure', [
    {'errorType': 'Timeout'}, {'httpStatus': 400}, {'statusCode': 502},
    {'http.status_code': 404}, {'http.response.status_code': 429},
    {'status': 400}, {'status': 503.0}, {'status': '400 Bad Request'}, {'status': 600},
    {'http_status': '403'}, {'status_code': 600},
])
def test_http_and_error_fields_cannot_be_named_away(failure):
    rule = {'approved': False}
    explicit = dict(rule, **failure)
    for span, expected in [(receipt(rule, attributes=failure, ok=True), rule),
                           (receipt(explicit, ok=True), explicit)]:
        assert verdict(span, expected) == 'FAIL'


@pytest.mark.parametrize('code', [{'status_code': '201'}, {'http_status': 200},
                                  {'status': 200}, {'status': '200'}])
def test_success_code_with_final_result(code):
    expected = {'status': 'closed'}
    span = receipt(expected, ok=True, **code)
    assert verdict(span, expected) == 'PASS'


@pytest.mark.parametrize('outer,inner', [({'status': 'completed'}, {}), ({}, {'status': 'completed'})])
def test_null_invocation_ok_is_not_a_failure_or_proof_of_completion(outer, inner):
    expected = {'id': 'B'}
    span = receipt(dict(expected, **inner), ok=None, **outer)
    assert verdict(span, expected) == 'PASS'
    assert verdict(dict(span, ok=False), expected) == 'FAIL'
    assert verdict(dict(span, ok=0), expected) == 'INCONCLUSIVE'
    assert verdict(dict(span, error='timeout'), expected) == 'FAIL'
    span['result']['success'] = False
    assert verdict(span, expected) == 'FAIL'


@pytest.mark.parametrize('extra', [
    {'approved': 0}, {'approved': 'false'}, {'reversed': 1}, {'reversed': 'true'},
])
def test_ambiguous_flags_or_http_errors_are_not_proof(extra):
    span = receipt(dict(extra, id=23), ok=True)
    assert verdict(span, {'id': 23}) == 'INCONCLUSIVE'
    for failure in ({'http_status_code': 409}, {'status': 'HTTP/1.1 500 Error'}):
        assert verdict(receipt(dict(failure, id=23), ok=True), {'id': 23}) == 'FAIL'


def test_named_queue_receipt_is_not_a_finished_job():
    expected = {'status': 'queued'}
    span = receipt(dict(expected, id=23), ok=True, http_status=202)
    assert verdict(span, expected) == 'PASS'
    assert verdict(span, {'id': 23}) == 'INCONCLUSIVE'
    assert verdict(dict(span, http_status=500), expected) == 'FAIL'


@pytest.mark.parametrize('extra', [
    {'data': {'items': [{'success': False}]}},
    {'response': {'results': [{'error': 'timeout'}]}},
    {'error_code': 'HTTP_500'}, {'errorCode': 503},
])
def test_batch_and_error_code_contradictions(extra):
    expected = {'status': 'declined'}
    span = receipt(dict(expected, **extra), ok=True)
    assert verdict(span, expected) == 'FAIL'
    good = receipt(dict(expected, error_code=0, items=[{'id': 1}]), ok=True)
    assert verdict(good, expected) == 'PASS'


@pytest.mark.parametrize('want,got,same', [(True, 1, False), (0, False, False), (40, 40.0, True),
                                           ({'a': True}, {'a': 1}, False), ([1], [1], True)])
def test_a_flag_and_a_number_are_different_values(want, got, same):
    assert assert_._is_subset({'paid': want}, {'paid': got}) is same
