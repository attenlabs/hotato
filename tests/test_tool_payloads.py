"""A tool assertion reads recorded fields, not their serialization or private values."""
import json

import pytest

from hotato import assert_

ARGS = {'order': 'B'}
RESULT = {'paid': True}


def span(**fields):
    return dict(type='tool_call', name='pay', start_sec=1., end_sec=2., **fields)


def check(kind, *spans, **rule):
    return assert_.evaluate_assertion(dict(id='pay-order', kind=kind, name='pay', **rule),
                                      assert_.build_context(spans=list(spans)))


def call(*spans, **fields):
    return check('tool_call', *spans, args_subset=ARGS, **fields)['status']


def result(*spans):
    return check('tool_result', *spans, args_subset=ARGS, result_subset=RESULT)['status']


@pytest.mark.parametrize('nested', [True, False])
def test_object_text(nested):
    fields = dict(arguments=json.dumps(ARGS), result=json.dumps(RESULT))
    s = span(attributes=fields) if nested else span(**fields)
    assert call(s) == result(s) == 'PASS'
    assert call(s, count=0) == 'FAIL'
    fields['result'] = '{"paid":true,"success":false}'
    bad = span(attributes=fields) if nested else span(**fields)
    assert result(bad) == 'FAIL'
    assert check('tool_error', bad, absent=True)['status'] == 'FAIL'
    assert call(bad) == 'PASS'  # An attempt is still an attempt.


@pytest.mark.parametrize('value', ['order=B', '[1, 2]', '', 7, ['B'], 'null',
                                   '{"order":"A","order":"B"}', json.dumps(json.dumps(ARGS))])
def test_unreadable_object_cannot_prove_presence_or_absence(value):
    s = span(arguments=value, result=RESULT)
    assert call(s) == call(s, count=0) == result(s) == 'INCONCLUSIVE'
    assert result(span(arguments=ARGS, result=value)) == 'INCONCLUSIVE'


def test_strings_inside_a_payload_remain_strings():
    s = span(arguments='{"order":"B"}', result=json.dumps({'answer': json.dumps(RESULT)}))
    assert check('tool_result', s, result_subset={'answer': RESULT})['status'] == 'FAIL'
    assert check('tool_result', s, result_subset={'answer': json.dumps(RESULT)})['status'] == 'PASS'
    assert result(span(arguments='{"order":"B"}', result='{"paid":1}')) == 'FAIL'


@pytest.mark.parametrize('swap', [False, True])
def test_only_the_queried_fields_must_agree(swap):
    plain = dict(arguments=ARGS, result=RESULT)
    extra = dict(arguments=json.dumps(dict(ARGS, store=2)), result=dict(RESULT, trace_id='t1'))
    def copies():
        top, attrs = (extra, plain) if swap else (plain, extra)
        return span(**top, attributes=attrs)
    assert result(copies()) == call(copies()) == 'PASS'
    extra['arguments'] = {'order': 'A'}
    assert result(copies()) == call(copies()) == call(copies(), count=0) == 'INCONCLUSIVE'
    extra['arguments'] = ARGS
    extra['result'] = {'paid': 1}
    assert result(copies()) == 'INCONCLUSIVE'
    extra['result'] = {'paid': True, 'success': False}
    assert result(copies()) == 'FAIL'
    assert check('tool_error', copies(), absent=True)['status'] == 'FAIL'
    extra['result'] = {'paid': True, 'data': {'status': 'failed'}}
    assert result(copies()) == 'FAIL'
    extra['result'] = {'paid': True, 'data': [{'status': 'failed'}]}        # a row of a list is data
    assert result(copies()) == 'PASS'
    extra['result'] = 'not an object'
    assert result(copies()) == 'INCONCLUSIVE'


def test_two_partial_copies_cannot_be_spliced_into_a_result():
    s = span(result={'paid': True}, attributes={'result': {'ref': 3}})
    assert check('tool_result', s, result_subset={'paid': True, 'ref': 3})['status'] != 'PASS'


def test_unfiltered_arguments_do_not_veto_result():
    for args in ({}, {'order': 'A'}, 'not a mapping'):
        s = span(arguments=args, result=RESULT, attributes={'arguments': ARGS})
        assert check('tool_result', s, result_subset=RESULT)['status'] == 'PASS'
        assert check('tool_call', s, count=1)['status'] == 'PASS'


def test_null_means_absent_not_a_second_copy():
    primary = {'arguments': None, 'result': None}
    recorded = {'arguments': json.dumps(ARGS), 'result': RESULT}
    for s in (span(**primary, attributes=recorded), span(**recorded, attributes=primary)):
        assert result(s) == call(s) == 'PASS'


def test_reasons_name_fields_and_not_values():
    args = {'order': 'private-rule'}
    wrong = span(arguments={'order': 'private-trace'}, result={'paid': 'private-result'})
    for kind in ('tool_call', 'tool_result'):
        reason = check(kind, wrong, args_subset=args)['reason']
        assert 'arguments' in reason and 'order' in reason
        assert 'private' not in reason
    reason = check('tool_result', wrong, result_subset={'paid': 'private-rule'})['reason']
    assert 'paid' in reason and 'private' not in reason


def test_only_report_all_errored_when_every_call_errored():
    bad = [span(error='private-error'), span(attributes={'error.type': 'private-type'}),
           span(result='{"success":false,"info":"private-info"}')]
    for rows in (bad, bad[:1]):
        reason = check('tool_result', *rows, result_subset=RESULT)['reason']
        assert 'recorded an error' in reason and 'private' not in reason
    reason = check('tool_result', *bad, span(result={'paid': False}), result_subset=RESULT)['reason']
    assert 'no result matched' in reason


@pytest.mark.parametrize('kind', ['tool_call', 'tool_result'])
def test_wrong_arguments_key_suggests_the_right_one(kind, tmp_path, capsys):
    from hotato import cli
    rule = dict(id='pay-order', kind=kind, name='pay', arguments_subset=ARGS)
    path = tmp_path / 'rules.json'
    path.write_text(json.dumps({'version': 1, 'assertions': [rule]}))
    turns = tmp_path / 'call.json'
    turns.write_text('[{"role":"agent","text":"done"}]')
    assert cli.main(['judge', 'assert', '--assertions', str(path), '--transcript', str(turns)]) == 2
    err = capsys.readouterr().err
    assert 'pay-order' in err and 'arguments_subset' in err and 'args_subset' in err


@pytest.mark.parametrize('kind', ['native', 'bridge', 'otel'])
def test_exporter_alias_is_a_copy_not_a_fallback(tmp_path, kind):
    from tests.test_tool_trace_evidence import load, standard
    attrs = {'arguments': ARGS, 'result': RESULT}
    def read():
        if kind == 'native':
            return span(attributes=attrs)
        doc = (standard('execute_tool pay', attrs) if kind == 'otel' else span(attributes=attrs))
        return load(tmp_path, doc, True)[0]
    attrs['gen_ai.tool.call.arguments'] = '{"order":"A"}'
    assert call(read()) == result(read()) == 'INCONCLUSIVE'
    attrs['gen_ai.tool.call.arguments'] = '{"order":"B","store":1}'
    attrs['gen_ai.tool.call.result'] = '{"paid":false}'
    assert result(read()) == 'INCONCLUSIVE'
    attrs['gen_ai.tool.call.result'] = '{"paid":true,"note":"ok"}'
    assert result(read()) == 'PASS'
    attrs['gen_ai.tool.call.result'] = '{"paid":true,"isError":true}'
    assert result(read()) == 'FAIL'
    assert check('tool_error', read(), absent=True)['status'] == 'FAIL'


def test_hidden_copy_in_bridge_cannot_clear_a_contradiction(tmp_path):
    from tests.test_tool_trace_evidence import load
    raw = span(arguments=ARGS, result=RESULT, attributes={
        'gen_ai.tool.call.arguments': '{"order":"A"}', 'gen_ai.tool.call.result': '{"paid":false}'})
    s = load(tmp_path, raw)[0]
    assert result(s) == call(s) == 'INCONCLUSIVE'


def test_nested_redaction_does_not_prove_absence():
    s = span(arguments={'order': {'id': '[REDACTED]'}}, result=RESULT)
    rule = {'order': {'id': 'B'}}
    assert check('tool_call', s, args_subset=rule, count=0)['status'] == 'INCONCLUSIVE'
    assert check('tool_result', s, args_subset=s['arguments'])['status'] == 'INCONCLUSIVE'


def test_absent_error_cannot_pass_a_timeout_or_hidden_matching_error():
    assert check('tool_error', dict(span(), type='tool_timeout'), absent=True)['status'] == 'FAIL'
    for s in (span(failed=True), span(error='[REDACTED]')):
        assert check('tool_error', s, absent=True, error_matches='declined')['status'] == 'INCONCLUSIVE'
    s = span(error='unrelated', attributes={'error': 'declined'})
    assert check('tool_error', s, absent=True, error_matches='declined')['status'] == 'FAIL'
    assert check('tool_error', span(error='unrelated'), absent=True, error_matches='declined')['status'] == 'PASS'


@pytest.mark.parametrize('failure', ['payload', 'untimed exception', 'attribute status'])
def test_console_and_standard_reader_preserve_failures(failure):
    from hotato import otel_voice, trace
    from tests.test_tool_trace_evidence import standard
    key = 'gen_ai.tool.call.result'
    value = '{"paid":true,"isError":true,"details":"private"}'
    events = []
    if failure == 'untimed exception':
        value = '{"paid":true}'
        events = [{'name': 'exception'}]
    if failure == 'attribute status':
        key, value = 'otel.status_code', 'ERROR'
    doc = standard('execute_tool pay', [{'key': key, 'value': {'stringValue': value}}], events=events)
    for rows in (trace._parse_otel_standard_json(doc)[0], otel_voice.voice_spans(otel_voice.flatten(doc))):
        assert 'private' not in json.dumps(rows)
        assert check('tool_error', *rows, absent=True)['status'] == 'FAIL'
        assert check('tool_result', *rows)['status'] == 'FAIL'


def test_duplicate_json_fields_cannot_clear_errors(tmp_path):
    from hotato import otel_voice, trace
    text = '{"type":"tool_call","name":"pay","ok":false,"ok":true,"result":{"paid":true}}'
    path = tmp_path / 'call.jsonl'
    path.write_text(json.dumps({'_meta': True, 'schema': trace.SCHEMA}) + '\n' + text)
    with pytest.raises(ValueError):
        assert_.load_spans_file(str(path))
    path.write_text(text)
    with pytest.raises(ValueError):
        trace.load_otel_trace(str(path))
    with pytest.raises(ValueError):
        otel_voice.parse_request(('{"resourceSpans":[' + text + ']}').encode(), 'application/json')


def test_duplicate_otel_attributes_cannot_clear_errors():
    from hotato import otel_voice, trace
    from tests.test_tool_trace_evidence import standard
    attrs = [{'key': 'ok', 'value': {'boolValue': v}} for v in (False, True)]
    doc = standard('execute_tool pay', attrs)
    with pytest.raises(ValueError):
        trace._parse_otel_standard_json(doc)
    with pytest.raises(ValueError):
        otel_voice.flatten(doc)


@pytest.mark.parametrize('key', ['tool.name', 'gen_ai.tool.name'])
def test_conflicting_tool_names_are_not_proof(key):
    s = span(arguments=ARGS, result=RESULT, attributes={key: 'refund'})
    assert call(s) == call(s, count=0) == result(s) == 'INCONCLUSIVE'
    s['name'] = 'refund'
    assert call(s, count=0) == 'PASS'
    s['attributes'][key] = 'pay'
    s['failed'] = True
    assert check('tool_error', s, absent=True)['status'] == 'INCONCLUSIVE'
    del s['name']
    assert check('tool_error', s, absent=True)['status'] == 'FAIL'
    assert call(s) == 'PASS'


def test_deep_json_copies_do_not_overflow_subset_check():
    encoded = '{"order":' + '[' * 550 + '1' + ']' * 550 + '}'
    s = span(arguments=encoded, attributes={'arguments': encoded})
    assert call(s) == 'FAIL'
    assert call(s, count=0) == 'PASS'


def test_empty_error_text_is_not_a_known_nonmatch():
    s = span(failed=True, error_message='')
    assert check('tool_error', s, absent=True, error_matches='timeout')['status'] == 'INCONCLUSIVE'


@pytest.mark.parametrize('key', ['gen_ai.tool.call.result', 'output.value', 'ai.toolCall.result',
                                 'traceloop.entity.output', 'tool_response',
                                 'lk.function_tool.output', 'output'])
def test_named_refusal_in_a_second_dialect_copy(key):
    refusal = {'status': 'declined'}
    for encode in (dict, json.dumps):
        def verdict(**extra):
            s = span(result=refusal, attributes={key: encode(dict(refusal, **extra))})
            return check('tool_result', s, result_subset=refusal)['status']
        assert verdict(trace_id='t1') == 'PASS'
        assert verdict(ok=False) == 'FAIL'
        assert verdict(output={'error': 'timeout'}) == 'FAIL'


@pytest.mark.parametrize('kind', ['bridge', 'otel', 'console'])
def test_filtered_error_cannot_be_cleared_by_other_message(tmp_path, kind):
    from hotato import otel_voice, voice_semconv
    from tests.test_tool_trace_evidence import load, standard
    secret = 'timeout-123'
    def read(attrs, status=None, keep=False):
        attrs = dict(attrs, message='retrying')
        if kind == 'bridge':
            return load(tmp_path, span(attributes=attrs, status=status), keep)
        doc = standard('execute_tool pay', voice_semconv._kv(attrs), status=status)
        if kind == 'console':
            return otel_voice.voice_spans(otel_voice.flatten(doc))
        return load(tmp_path, doc, keep)
    for attrs, status in [({'error_message': secret}, None),
                          ({'error_message': 'other'}, {'code': 2, 'message': secret}),
                          ({'gen_ai.tool.call.result': json.dumps({'error': secret})}, None)]:
        for keep in (False, True):
            rows = read(attrs, status, keep)
            visible = keep and kind != 'console'
            if not visible:
                assert secret not in json.dumps(rows)
            assert check('tool_error', *rows, absent=True)['status'] == 'FAIL'
            assert check('tool_result', *rows)['status'] == 'FAIL'
            verdict = check('tool_error', *rows, absent=True, error_matches='timeout')
            assert verdict['status'] == ('FAIL' if visible else 'INCONCLUSIVE')
            assert secret not in verdict.get('reason', '')
    rows = read({'message': 'retrying'})
    assert check('tool_error', *rows, absent=True)['status'] == 'PASS'


@pytest.mark.parametrize('fields', [
    {'error': {'message': 'timeout'}}, {'errors': [{'message': 'timeout'}]},
    {'result': '{"data":[{"error":"timeout"}]}'}, {'status': {'code': 2, 'message': 'timeout'}},
    {'failed': True, 'attributes': {'status.message': 'timeout'}},
])
def test_filtered_errors_in_structured_messages(fields):
    s = span(message='other', **fields)
    assert check('tool_error', s, absent=True, error_matches='timeout')['status'] == 'FAIL'
    assert check('tool_error', s, error_matches='timeout')['status'] == 'PASS'
    assert check('tool_error', s, absent=True, error_matches='not found')['status'] == 'PASS'


@pytest.mark.parametrize('fmt', ['otel', 'otlp-json'])
def test_export_cannot_clear_hidden_or_disagreeing_copy(tmp_path, fmt):
    from hotato import trace
    source, dest = tmp_path / 'native.jsonl', tmp_path / 'export.json'
    def exported(**fields):
        attrs = {'arguments': ARGS, 'result': RESULT, 'ok': True, 'error': ''}
        s = span(attributes=attrs, **fields)
        source.write_text(trace._dump_voice_trace_jsonl({'schema': trace.SCHEMA, 'spans': [s]}))
        trace.export_trace(str(source), out_path=str(dest), fmt=fmt, force=True)
        return trace.load_otel_trace(str(dest), include_text=True)['spans']
    assert result(*exported(arguments=ARGS, result=json.dumps(RESULT))) == 'PASS'
    for fields in ({'arguments': {'order': 'A'}}, {'hotato.content.redacted': True}):
        rows = exported(**fields)
        assert call(*rows) == result(*rows) == 'INCONCLUSIVE'
        assert check('tool_call', *rows, args_subset={'order': 'A'}, count=0)['status'] == 'INCONCLUSIVE'
    rows = exported(result={'paid': False})
    assert result(*rows) == 'INCONCLUSIVE'
    assert call(*rows) == 'PASS'
    for fields in ({'ok': False}, {'error': 'timeout'}):
        rows = exported(**fields)
        assert result(*rows) == 'FAIL'
        assert check('tool_error', *rows, absent=True)['status'] == 'FAIL'


def test_execute_tool_name_is_a_second_copy():
    from hotato import otel_voice, trace, voice_semconv
    from tests.test_tool_trace_evidence import standard
    for name in ('refund', 'pay'):
        attrs = voice_semconv._kv({'gen_ai.tool.name': name, 'arguments': ARGS, 'result': RESULT})
        doc = standard('execute_tool pay', attrs, status={'code': 2})
        for rows in (trace._parse_otel_standard_json(doc, include_text=True)[0],
                     otel_voice.voice_spans(otel_voice.flatten(doc))):
            expected = 'FAIL' if name == 'pay' else 'INCONCLUSIVE'
            assert check('tool_error', *rows, absent=True)['status'] == expected
            assert check('tool_call', *rows, count=0)['status'] == expected


@pytest.mark.parametrize('fmt', ['otel', 'otlp-json', 'console'])
def test_omitted_error_cannot_prove_filtered_absence(tmp_path, fmt):
    from hotato import otel_voice, trace, voice_semconv
    from tests.test_tool_trace_evidence import standard
    if fmt == 'console':
        attrs = {'error': 'a' * otel_voice.MAX_ATTR_CHARS + 'timeout'}
        doc = standard('execute_tool pay', voice_semconv._kv(attrs))
        rows = otel_voice.voice_spans(otel_voice.flatten(doc))
    else:
        source, dest = tmp_path / 'native.jsonl', tmp_path / 'export.json'
        s = span(error='timeout', attributes={'error': 'other'})
        source.write_text(trace._dump_voice_trace_jsonl({'schema': trace.SCHEMA, 'spans': [s]}))
        trace.export_trace(str(source), out_path=str(dest), fmt=fmt)
        rows = trace.load_otel_trace(str(dest), include_text=True)['spans']
    assert check('tool_error', *rows, absent=True)['status'] == 'FAIL'
    assert check('tool_error', *rows, absent=True, error_matches='timeout')['status'] == 'INCONCLUSIVE'


@pytest.mark.parametrize('fmt', ['otel', 'otlp-json'])
@pytest.mark.parametrize('swap', [False, True])
def test_export_keeps_agreement_on_shared_fields(tmp_path, fmt, swap):
    from hotato import trace
    plain = dict(arguments=ARGS, result=RESULT)
    extra = dict(arguments=dict(ARGS, store=1), result=dict(RESULT, trace_id='t1'))
    top, attrs = (extra, plain) if swap else (plain, extra)
    s = span(**top, attributes=attrs)
    source, dest = tmp_path / 'native.jsonl', tmp_path / 'export.json'
    source.write_text(trace._dump_voice_trace_jsonl({'schema': trace.SCHEMA, 'spans': [s]}))
    trace.export_trace(str(source), out_path=str(dest), fmt=fmt)
    rows = trace.load_otel_trace(str(dest), include_text=True)['spans']
    assert call(*rows) == result(*rows) == 'PASS'
    assert check('tool_call', *rows, args_subset={'store': 1}, count=0)['status'] == 'INCONCLUSIVE'
    assert check('tool_result', *rows, result_subset={'trace_id': 't1'})['status'] == 'INCONCLUSIVE'


def test_flattening_cannot_expand_the_set_of_verified_fields():
    from hotato import trace, voice_semconv
    key = 'hotato.arguments.shared_fields'
    for prior in ([], 7, [{}]):
        s = span(arguments=ARGS, attributes={'arguments': dict(ARGS, store=1), key: prior})
        doc, _ = voice_semconv.to_otlp_json({'spans': [s]})
        rows = trace._parse_otel_standard_json(doc, include_text=True)[0]
        assert call(*rows) == call(*rows, count=0) == 'INCONCLUSIVE'


def round_trip(tmp_path, fmt, s, include_text=True):
    from hotato import trace
    source, dest = tmp_path / 'native.jsonl', tmp_path / 'export.json'
    source.write_text(trace._dump_voice_trace_jsonl({'schema': trace.SCHEMA, 'spans': [s]}))
    trace.export_trace(str(source), out_path=str(dest), fmt=fmt, force=True)
    return trace.load_otel_trace(str(dest), include_text=include_text)['spans']


@pytest.mark.parametrize('fmt', ['otel', 'otlp-json'])
@pytest.mark.parametrize('top,attrs', [
    ({}, {'gen_ai.tool.name': 'refund'}),
    ({'tool.name': 'refund'}, {}),
    ({'name': 'refund', 'gen_ai.tool.name': 'pay'}, {'gen_ai.tool.name': 'refund'}),
])
def test_export_keeps_conflicting_tool_identity(tmp_path, fmt, top, attrs):
    s = dict(span(attributes=dict(attrs, arguments=ARGS, result=RESULT)), **top)
    for rows in ([s], round_trip(tmp_path, fmt, s)):
        assert call(*rows) == call(*rows, count=0) == result(*rows) == 'INCONCLUSIVE'
    s['failed'] = True
    for keep in (False, True):
        rows = round_trip(tmp_path, fmt, s, keep)
        assert check('tool_error', *rows, absent=True)['status'] == 'INCONCLUSIVE'


@pytest.mark.parametrize('fmt', ['otel', 'otlp-json'])
def test_export_cannot_lose_the_only_tool_name_and_its_error(tmp_path, fmt):
    s = dict(span(**{'gen_ai.tool.name': 'pay'}), name=None)
    rows = round_trip(tmp_path, fmt, s)
    assert check('tool_call', *rows, count=1)['status'] == 'PASS'
    assert check('tool_error', *rows, absent=True)['status'] == 'PASS'
    s['gen_ai.tool.call.result'] = '{"data":[{"success":false}]}'
    for keep in (False, True):
        rows = round_trip(tmp_path, fmt, s, keep)
        assert check('tool_error', *rows, absent=True)['status'] == 'FAIL'
        assert check('tool_result', *rows)['status'] == 'FAIL'


@pytest.mark.parametrize('fmt', ['otel', 'otlp-json'])
def test_export_keeps_conflicting_invocation_fields(tmp_path, fmt):
    for status in ('completed', 'pending'):
        s = span(status=status, attributes={'status': 'completed', 'arguments': ARGS, 'result': RESULT})
        for rows in ([s], round_trip(tmp_path, fmt, s)):
            assert result(*rows) == ('PASS' if status == 'completed' else 'INCONCLUSIVE')
            assert check('tool_error', *rows, absent=True)['status'] == 'PASS'
            assert call(*rows) == 'PASS'
    for failure in ({'success': False}, {'status': {'code': 2}},
                    {'result': '{"paid":true,"data":[{"isError":true}]}'}):
        s = span(attributes={'success': True, 'status': 'completed', 'arguments': ARGS,
                             'result': RESULT}, **failure)
        for keep in (False, True):
            rows = round_trip(tmp_path, fmt, s, keep)
            assert result(*rows) == 'FAIL'
            assert check('tool_error', *rows, absent=True)['status'] == 'FAIL'


@pytest.mark.parametrize('fmt', ['otel', 'otlp-json'])
def test_export_preserves_conflicts_inside_payload_objects(tmp_path, fmt):
    args = {'order': ['B']}
    receipt = {'payment': {'id': 'x'}}
    attrs = {'gen_ai.tool.call.arguments': args, 'output.value': receipt}
    for conflict in (False, True):
        s = span(arguments={'order': ['B', None]} if conflict else args,
                 result={'payment': {'id': 'x', 'error': None}} if conflict else receipt,
                 attributes=attrs)
        expected = 'INCONCLUSIVE' if conflict else 'PASS'
        for rows in ([s], round_trip(tmp_path, fmt, s)):
            assert check('tool_call', *rows, args_subset=args)['status'] == expected
            assert check('tool_result', *rows, result_subset=receipt)['status'] == expected


@pytest.mark.parametrize('fmt', ['otel', 'otlp-json'])
def test_export_preserves_negative_receipt_without_inventing_an_error(tmp_path, fmt):
    refusal = {'status': 'declined'}
    for agrees in (False, True):
        attrs = {'result': dict(RESULT, trace_id='t1')}
        if agrees:
            attrs['result'].update(refusal)
        s = span(result=dict(RESULT, **refusal), attributes=attrs)
        for rows in ([s], round_trip(tmp_path, fmt, s)):
            assert check('tool_result', *rows, result_subset=RESULT)['status'] == 'INCONCLUSIVE'
            expected = 'PASS' if agrees else 'INCONCLUSIVE'
            assert check('tool_result', *rows, result_subset=refusal)['status'] == expected
            assert check('tool_error', *rows, absent=True)['status'] == 'PASS'


def test_otlp_null_attribute_does_not_erase_a_recorded_refusal(tmp_path):
    s = span(arguments=ARGS, result={'status': 'declined', 'paid': True},
             attributes={'arguments': None, 'result': None})
    rows = round_trip(tmp_path, 'otlp-json', s)
    assert result(*rows) == 'INCONCLUSIVE'
    assert check('tool_result', *rows, args_subset=ARGS, result_subset={'status': 'declined'})['status'] == 'PASS'


@pytest.mark.parametrize('rule,passed,failed', [
    ({'args_equal': {'order': 'B'}}, ARGS, dict(ARGS, store=2)),
    ({'args_equal': {'id': 1}}, {'id': 1}, {'id': True}),
    ({'args_subset': {'item': {'id': 1}}}, {'item': {'id': 1}, 'qty': 4}, {'item': {'id': 2}}),
    ({'args_match': {'order': '^B-[0-9]+$'}}, {'order': 'B-42'}, {'order': 42}),
])
def test_measured_call_arguments(rule, passed, failed):
    for args, status in [(passed, 'PASS'), (failed, 'FAIL')]:
        r = check('tool_call', span(arguments=json.dumps(args)), **rule)
        assert r['status'] == status
        assert r['label'] == 'measured' and r['deterministic']
        assert r['expected'] == dict(rule, name='pay', count={'min': 1})
        assert r['actual']['count'] == int(status == 'PASS')
        assert r['actual']['arguments'][0] == {k: v for k, v in args.items()
                                               if 'args_equal' in rule or k != 'qty'}


@pytest.mark.parametrize('rule', [{'args_equal': ARGS}, {'args_match': {'order': '.*'}}])
def test_new_matchers_cannot_prove_absence_from_hidden_data(rule):
    for s in [span(), span(arguments={'order': '[REDACTED]'}),
              span(arguments=ARGS, attributes={'arguments': {'order': 'A'}}),
              span(arguments=ARGS, attributes={'hotato.content.redacted': True})]:
        assert check('tool_call', s, count=0, **rule)['status'] == 'INCONCLUSIVE'
