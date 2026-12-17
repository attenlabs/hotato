"""Evidence must survive trace import and stay on its own invocation."""
import json

import pytest

from hotato import assert_, trace

ARGS = {'day': 'Friday'}
RESULT = {'status': 'confirmed'}
SECRET = 'private-1234'


def evaluate(spans, kind, **fields):
    rule = dict(id='visit', kind=kind, name='book', **fields)
    return assert_.evaluate_assertion(rule, assert_.build_context(spans=spans))['status']


def standard(name='execute_tool book', attrs=None, **fields):
    span = dict(name=name, startTimeUnixNano='100', endTimeUnixNano='1000000100',
                attributes=attrs or {}, **fields)
    return {'resourceSpans': [{'scopeSpans': [{'spans': [span]}]}]}


def load(tmp_path, doc, include_text=False):
    src = tmp_path / 'source.json'
    src.write_text(json.dumps(doc))
    return trace.load_otel_trace(str(src), include_text=include_text)['spans']


EXCEPTION = {'name': 'exception', 'timeUnixNano': '500',
             'attributes': {'exception.message': SECRET, 'exception.stacktrace': SECRET}}


@pytest.mark.parametrize('code,exception,error_type,failed', [
    (2, False, False, True), ('STATUS_CODE_ERROR', False, False, True),
    (None, False, True, True), (None, True, False, True), (0, True, False, True),
    (1, True, False, False), ('STATUS_CODE_OK', False, True, True),
    (1, False, False, False), ('STATUS_CODE_UNSET', False, False, False),
])
def test_otel_outcome(tmp_path, code, exception, error_type, failed):
    attrs = {'gen_ai.tool.name': 'book', 'arguments': ARGS, 'result': RESULT}
    if error_type:
        attrs['error.type'] = 'TimeoutError'
    doc = standard(attrs=attrs, status={'code': code, 'message': SECRET},
                   events=[EXCEPTION] if exception else [])
    spans = load(tmp_path, doc, include_text=True)
    assert evaluate(spans, 'tool_error', absent=True) == ('FAIL' if failed else 'PASS')
    assert evaluate(spans, 'tool_result', result_subset=RESULT) == ('FAIL' if failed else 'PASS')
    assert SECRET not in json.dumps(load(tmp_path, doc))


def test_name_only_and_private_status_message(tmp_path):
    doc = standard(status={'code': 2, 'message': SECRET})
    hidden = load(tmp_path, doc)
    assert SECRET not in json.dumps(hidden)
    assert evaluate(hidden, 'tool_error') == 'PASS'
    visible = load(tmp_path, doc, include_text=True)
    assert evaluate(visible, 'tool_error', error_matches=SECRET) == 'PASS'


@pytest.mark.parametrize('name,attributes', [
    ('execute_tool book', {'gen_ai.tool.name': 'book'}),
    ('execute_tool book', {'gen_ai.usage.prompt_tokens': 1, 'gen_ai.tool.name': 'book'}),
    ('book', {'openinference.span.kind': 'TOOL', 'tool.name': 'book'}),
    ('book.tool', {'traceloop.span.kind': 'tool', 'traceloop.entity.name': 'book'}),
    ('ai.toolCall', {'ai.toolCall.name': 'book'}),
    ('running tool', {'logfire.msg': 'call', 'gen_ai.tool.name': 'book'}),
    ('function_tool', {'lk.function_tool.name': 'book'}),
    ('tool_call', {'conversation.id': 'x', 'tool.name': 'book'}),
    ('tool_call', {'tool.name': 'book'}),
])
def test_failure_in_each_dialect(tmp_path, name, attributes):
    for code, result in [(2, 'FAIL'), (1, 'PASS')]:
        spans = load(tmp_path, standard(name, attributes, status={'code': code}))
        assert evaluate(spans, 'tool_error', absent=True) == result


def native(**fields):
    return dict(type='tool_call', name='book', start_sec=0., end_sec=1., **fields)


@pytest.mark.parametrize('bad', [
    {'status': {'code': 2, 'message': SECRET}}, {'events': [EXCEPTION]},
    {'attributes': {'error.type': 'TimeoutError'}}, {'failed': True},
    {'success': False}, {'attributes': {'isError': True}}, {'status_code': 503},
])
def test_bridge_signals(tmp_path, bad):
    span = native(arguments=ARGS, result=RESULT, **bad)
    spans = load(tmp_path, span)
    assert evaluate(spans, 'tool_error', absent=True) == 'FAIL'
    assert evaluate(spans, 'tool_result', result_subset=RESULT) == 'FAIL'
    assert SECRET not in json.dumps(spans)
    good = load(tmp_path, native(status={'code': 1}, events=[EXCEPTION], arguments=ARGS, result=RESULT))
    assert evaluate(good, 'tool_error', absent=True) == 'PASS'
    assert SECRET not in json.dumps(good)


@pytest.mark.parametrize('args_key,result_key', [
    ('gen_ai.tool.call.arguments', 'gen_ai.tool.call.result'), ('input.value', 'output.value'),
    ('ai.toolCall.args', 'ai.toolCall.result'), ('lk.function_tool.arguments', 'lk.function_tool.output'),
    ('traceloop.entity.input', 'traceloop.entity.output'), ('tool_arguments', 'tool_response'),
])
def test_structured_dialect_payload(tmp_path, args_key, result_key):
    attrs = {args_key: json.dumps(ARGS), result_key: json.dumps(RESULT)}
    doc = standard(attrs=attrs, status={'code': 1})
    visible = load(tmp_path, doc, include_text=True)
    assert evaluate(visible, 'tool_result', args_subset=ARGS, result_subset=RESULT) == 'PASS'
    attrs[result_key] = json.dumps(dict(RESULT, isError=True, detail=SECRET))
    for keep in (True, False):
        spans = load(tmp_path, doc, include_text=keep)
        assert evaluate(spans, 'tool_error', absent=True) == 'FAIL'
        assert evaluate(spans, 'tool_result', result_subset=RESULT) == 'FAIL'
        if not keep:
            assert SECRET not in json.dumps(spans)


def test_bridge_roundtrip_does_not_clear_failure(tmp_path):
    source = tmp_path / 'call.jsonl'
    source.write_text(trace._dump_voice_trace_jsonl({'schema': trace.SCHEMA,
                      'spans': [native(ok=False, error=SECRET)]}))
    path = tmp_path / 'bridge.jsonl'
    trace.export_trace(str(source), out_path=str(path))
    assert SECRET not in path.read_text()
    assert evaluate(trace.load_otel_trace(str(path))['spans'], 'tool_error') == 'PASS'


def test_argument_conflict_is_not_an_invocation_error():
    spans = [native(arguments=ARGS, attributes={'arguments': {'day': 'Monday'}})]
    assert evaluate(spans, 'tool_error') != 'PASS'
    assert evaluate([native(result={'status': 'declined'})], 'tool_error', absent=True) == 'PASS'


def test_console_conversion_preserves_failure_without_message():
    from hotato import otel_voice
    attrs = [{'key': 'gen_ai.tool.name', 'value': {'stringValue': 'book'}}]
    records = otel_voice.flatten(standard('tool_call', attrs,
                                          status={'code': 2, 'message': SECRET}))
    spans = otel_voice.voice_spans(records)
    assert SECRET not in json.dumps(spans)
    assert evaluate(spans, 'tool_error') == 'PASS'


def result_check(spans):
    return evaluate(spans, 'tool_result', args_subset=ARGS, result_subset=RESULT)


def test_default_import_redaction_and_explicit_opt_in(tmp_path):
    for code in (1, 2):
        doc = standard(attrs={'gen_ai.tool.call.arguments': json.dumps(ARGS),
                              'gen_ai.tool.call.result': json.dumps(RESULT)}, status={'code': code})
        hidden = load(tmp_path, doc)
        assert hidden[0]['attributes']['hotato.content.redacted'] is True
        assert 'Friday' not in json.dumps(hidden) and 'confirmed' not in json.dumps(hidden)
        assert result_check(hidden) == ('FAIL' if code == 2 else 'INCONCLUSIVE')
        assert evaluate(hidden, 'tool_call', args_subset=ARGS, count=0) == 'INCONCLUSIVE'
        assert evaluate(hidden, 'tool_call', count=1) == 'PASS'
        assert result_check(load(tmp_path, doc, True)) == ('FAIL' if code == 2 else 'PASS')


@pytest.mark.parametrize('possible', [native(), native(arguments=ARGS), native(result=RESULT),
    native(result=None, arguments=ARGS), native(arguments=None, result=RESULT),
    native(attributes={'hotato.content.redacted': True, 'arguments': {}, 'result': {}}),
])
def test_result_possible_is_not_false_or_true(possible):
    good = native(arguments=ARGS, result=RESULT)
    wrong = [native(arguments={'day': 'Monday'}), native(result={'status': 'scheduled'}),
             native(arguments=ARGS, ok=False), native(error='timeout')]
    assert result_check([possible]) == 'INCONCLUSIVE'
    assert result_check(wrong) == 'FAIL'
    assert result_check(wrong + [possible]) == 'INCONCLUSIVE'
    assert result_check([possible, good]) == 'PASS'
    assert result_check([good, possible]) == 'PASS'
    assert result_check([dict(possible, failed=True)]) == 'FAIL'


def test_no_call_and_no_recorded_result_differ():
    assert evaluate([], 'tool_result') == 'FAIL'
    assert evaluate([native()], 'tool_result') == 'INCONCLUSIVE'
    assert evaluate([native(error='bad')], 'tool_result') == 'FAIL'
    assert evaluate([native(result=RESULT)], 'tool_result') == 'PASS'


@pytest.mark.parametrize('count,alone,with_match', [
    (None, 'INCONCLUSIVE', 'PASS'), (0, 'INCONCLUSIVE', 'FAIL'),
    (1, 'INCONCLUSIVE', 'INCONCLUSIVE'), (2, 'FAIL', 'INCONCLUSIVE'),
    ({'min': 1}, 'INCONCLUSIVE', 'PASS'), ({'max': 1}, 'PASS', 'INCONCLUSIVE'),
    ({'min': 2, 'max': 3}, 'FAIL', 'INCONCLUSIVE'),
])
def test_call_count_uses_whole_possible_range(count, alone, with_match):
    def check(spans, **fields):
        if count is not None:
            fields['count'] = count
        return evaluate(spans, 'tool_call', args_subset=ARGS, **fields)
    for unknown in (native(), native(attributes={'hotato.content.redacted': True}),
                    native(arguments=ARGS, attributes={'arguments': {'day': 'Sunday'}})):
        calls = [unknown, native(arguments={'day': 'Monday'})]
        assert check(calls) == alone
        assert check(calls + [native(attributes={'arguments': ARGS})]) == with_match
        assert check(calls, require_order=['cancel', 'book']) == 'FAIL'


def test_redacted_rows_do_not_clear_count_zero_or_prove_equality():
    for missing in (native(arguments={}, attributes={'hotato.content.redacted': True}),
                    native(arguments={'day': '[REDACTED]'})):
        assert evaluate([missing], 'tool_call', args_subset=ARGS, count=0) == 'INCONCLUSIVE'
        assert result_check([dict(missing, result=RESULT)]) == 'INCONCLUSIVE'
    assert evaluate([native(arguments={})], 'tool_call', args_subset=ARGS, count=0) == 'PASS'


@pytest.mark.parametrize('status', [1000, 1000.0, '1000', 12345, '12345', 200, '200'])
def test_only_three_digits_can_be_http_status(status):
    spans = [native(result={'status': status}, ok=True)]
    assert evaluate(spans, 'tool_result', result_subset={'status': status}) == 'PASS'
    assert evaluate(spans, 'tool_result') == 'PASS'


@pytest.mark.parametrize('status', [400, '400', 999, '999'])
def test_three_digit_http_failure_still_fails(status):
    spans = [native(result={'status': status}, ok=True)]
    assert evaluate(spans, 'tool_result', result_subset={'status': status}) == 'FAIL'


@pytest.mark.parametrize('fields,failed', [
    ({'status': 'ok', 'events': [EXCEPTION]}, False),
    ({'status': {'code': 'STATUS_CODE_ERROR', 'message': SECRET}}, True),
    ({'events': [EXCEPTION]}, True),
    ({'attributes': {'status': {'code': 2, 'message': SECRET}}}, True),
])
def test_native_and_imported_bridge_agree(tmp_path, fields, failed):
    span = native(arguments=ARGS, result=RESULT, ok=True, **fields)
    imported = load(tmp_path, span)
    assert SECRET not in json.dumps(imported)
    for spans in ([span], imported):
        assert evaluate(spans, 'tool_error', absent=True) == ('FAIL' if failed else 'PASS')
        assert result_check(spans) == ('FAIL' if failed else 'PASS')


def test_importing_a_bridge_again_does_not_restore_private_text(tmp_path):
    spans = load(tmp_path, standard(status={'code': 2, 'message': SECRET}), True)
    assert SECRET in json.dumps(spans)
    imported = load(tmp_path, spans)
    assert SECRET not in json.dumps(imported)
    assert evaluate(imported, 'tool_error') == 'PASS'


def test_console_keeps_name_and_exception_on_parent():
    from hotato import otel_voice
    records = otel_voice.flatten(standard(events=[EXCEPTION]))
    assert evaluate(otel_voice.voice_spans(records), 'tool_error') == 'PASS'


@pytest.mark.parametrize('status', [2, 'STATUS_CODE_ERROR'])
def test_flat_bridge_otel_status(tmp_path, status):
    spans = load(tmp_path, native(status=status, result=RESULT, arguments=ARGS))
    assert evaluate(spans, 'tool_error', absent=True) == 'FAIL'
    assert result_check(spans) == 'FAIL'


def test_opted_in_tool_payload_does_not_leak_on_default_reimport(tmp_path):
    doc = standard(attrs={'gen_ai.tool.call.arguments': json.dumps(ARGS),
                          'gen_ai.tool.call.result': json.dumps(dict(RESULT, details=SECRET))})
    visible = load(tmp_path, doc, True)
    assert result_check(visible) == 'PASS'
    for source in (visible, standard('tool_call', visible[0]['attributes'])):
        hidden = load(tmp_path, source)
        assert SECRET not in json.dumps(hidden)
        assert result_check(hidden) == 'INCONCLUSIVE'
