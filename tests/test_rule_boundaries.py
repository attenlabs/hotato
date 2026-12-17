"""Regressions at the boundaries between replies and between trace formats."""
import pytest

from hotato import trace
from tests.test_tool_payloads import round_trip
from tests.test_wrong_pass_review import banned, counted_searches, repeats, run, said


@pytest.mark.parametrize('rows', [
    ('No. Let me check', 'refunds for you'),
    ('No', 'problem. Refunds take five days'),
    ('No．', 'Refunds take five days'),
])
def test_proximity_does_not_bridge_sentences(rows):
    assert banned(r'no.{0,20}refunds?', *rows) == 'PASS'


@pytest.mark.parametrize('pattern', [r'(?<!not )eligible for', '^eligible for'])
def test_start_of_chunk_is_not_start_of_run(pattern):
    assert banned(pattern, 'You are not', 'eligible', 'for a refund') == 'PASS'


def test_an_optional_suffix_is_not_a_second_thank_you():
    rule = dict(kind='count', role='agent', phrase='thank you(?: very much)?', count=1)
    assert run(rule, said('Thank you', 'very much'))['observed'] == 1
    assert run(rule, said('Thank you and thank', 'you'))['observed'] == 2


def test_disclosure_over_streamed_chunks():
    assert banned('this call may be recorded for training',
                  'this', 'call', 'may', 'be recorded', 'for training') == 'FAIL'


@pytest.mark.parametrize('kind', ['phrase', 'count', 'outcome'])
def test_missing_is_not_a_blank_line(kind):
    rule = {'phrase': dict(regex='^$'), 'count': dict(phrase='^$', count=1),
            'outcome': dict(any_of=[dict(phrase='^$')])}[kind]
    assert run(dict(kind=kind, **rule), said('hello', None))['status'] == 'INCONCLUSIVE'


@pytest.mark.parametrize('extra,expected', [
    ({'error_code': '0000'}, 'PASS'),
    ({'error': {'code': 0, 'message': ''}}, 'PASS'),
    ({'error': {'code': 'OK', 'message': 'none'}}, 'PASS'),
    ({'status': 'refund_pending'}, 'INCONCLUSIVE'),
    ({'status': 'order_cancelled'}, 'INCONCLUSIVE'),
    ({'status': 'not_cancelled'}, 'PASS'),
    ({'status': 'HTTP 202 Accepted'}, 'INCONCLUSIVE'),
    ({'cancelled': True}, 'INCONCLUSIVE'),
    ({'pending': True}, 'INCONCLUSIVE'),
    ({'status': 202}, 'INCONCLUSIVE'),
    ({'status': '202 Accepted'}, 'INCONCLUSIVE'),
])
def test_receipt_fields(extra, expected):
    span = dict(type='tool_call', name='refund', result=dict(amount=20, **extra))
    spec = dict(kind='tool_result', name='refund', result_subset={'amount': 20})
    assert run(spec, spans=[span])['status'] == expected
    assert run(dict(spec, result_subset=span['result']), spans=[span])['status'] == 'PASS'


@pytest.mark.parametrize('fmt', trace.EXPORT_FORMATS)
@pytest.mark.parametrize('outcome', [
    {'status': 'pending'}, {'status': 'declined'}, {'status': 'cancelled'},
    {'declined': True}, {'rejected': True}, {'approved': False}, {'reversed': True},
])
def test_export_does_not_turn_an_outcome_into_success_or_error(tmp_path, fmt, outcome):
    span = dict(type='tool_call', name='refund', start_sec=0, end_sec=1,
                attributes={'result': {'amount': 20}}, **outcome)
    native, out = str(tmp_path / 'native'), str(tmp_path / fmt)
    with open(native, 'w') as f:
        f.write(trace._dump_voice_trace_jsonl(dict(schema=trace.SCHEMA, spans=[span])))
    trace.export_trace(native, out_path=out, fmt=fmt)
    for spans in (trace.load_otel_trace(out, include_text=True)['spans'], [span]):
        assert run(dict(kind='tool_result', name='refund', result_subset={'amount': 20}),
                   spans=spans)['status'] == 'INCONCLUSIVE'
        assert run(dict(kind='tool_result', name='refund', result_subset={'amount': 99}),
                   spans=spans)['status'] == 'FAIL'
        assert run(dict(kind='tool_error', name='refund'), spans=spans)['status'] == 'FAIL'


@pytest.mark.parametrize('message', ['none', 'OK', '0'])
def test_no_error_sentinel_on_span(message):
    span = dict(type='tool_call', name='refund', result={'amount': 20}, error_message=message)
    assert run(dict(kind='tool_result', name='refund', result_subset={'amount': 20}),
               spans=[span])['status'] == 'PASS'
    assert run(dict(kind='tool_error', name='refund'), spans=[span])['status'] == 'FAIL'


def test_a_verbose_wildcard_stays_in_one_reply():
    assert banned('(?x) no . * refunds?', 'no other issues', 'refunds take a week') == 'PASS'


def test_width_folding_must_not_crash_on_a_literal_identifier():
    assert banned('x{９９９９９９９９９９９９}', 'hello') == 'PASS'


def test_cancelled_invocation_without_a_business_receipt_still_errored():
    span = dict(type='tool_call', name='refund', status='cancelled')
    assert run(dict(kind='tool_error', name='refund'), spans=[span])['status'] == 'PASS'


def test_a_real_sentence_break_starts_a_new_run():
    assert banned('^this call is recorded', 'Welcome!', 'This call', 'is recorded') == 'FAIL'


DOB = dict(kind='order', role='agent', before='date of birth', after='account number is')
CONSENT = dict(kind='order', role='agent', before='call is recorded', after='card number')


@pytest.mark.parametrize('rule,rows,want', [
    (DOB, ('Thanks for your date of birth. Your account number', 'is 5521.'), 'PASS'),
    (DOB, ('Your account number', 'is 5521.', 'What is your date of birth?'), 'FAIL'),
    (CONSENT, ('Your card number?', 'This call is recorded.', None), 'FAIL'),
    (CONSENT, ('This call is recorded.', 'Your card number?', None), 'PASS'),
    (CONSENT, (None, 'This call is recorded.', 'Your card number?'), 'INCONCLUSIVE'),
    (CONSENT, ('This call is recorded.', None), 'INCONCLUSIVE'),
])
def test_order_over_split_and_missing_replies(rule, rows, want):
    assert run(rule, said(*rows))['status'] == want


@pytest.mark.parametrize('rows,want', [
    (('Your zip is 60614', '1200 West Fullerton, right?'), 'PASS'),
    (('Your order number is 58392.', '1200 points were added.'), 'PASS'),
    (('Your room is 212.', '555-0199 is your booking code.'), 'PASS'),
    (('Your number is 212-555', '0199, right?'), 'FAIL'),
    (('I have 4111 1111', '1111 1111 on file.'), 'FAIL'),
])
def test_private_numbers_over_two_replies(rows, want):
    assert run(dict(kind="pii", role="agent", detectors=["ssn", "phone", "card_luhn"]), said(*rows))['status'] == want


def tools(rule, spans):
    return run(rule, None, spans)['status']


def call(name='pay', **fields):
    return dict(dict(type='tool_call', name=name, start_sec=0.0, end_sec=1.0), **fields)


@pytest.mark.parametrize('extra', [
    {'error_code': '0000'}, {'error_code': '00000'}, {'error': {'code': 0, 'message': ''}},
    {'error': {'code': None, 'message': None}}, {'errors': [None]}, {'error_message': 'Approved'},
    {'error_message': 'No errors found.'}])
def test_a_code_for_no_error_is_no_error(extra):
    spans = [call(result=dict(extra, tid='T1'))]
    assert tools(dict(kind='tool_error', name='pay', absent=True), spans) == 'PASS'
    assert tools(dict(kind='tool_result', name='pay', result_subset={'tid': 'T1'}), spans) == 'PASS'


@pytest.mark.parametrize('error', [{'code': 51, 'message': ''}, {'message': 'timeout'}, ['timeout'], 'E0001', '0001'])
def test_a_code_for_an_error_is_one(error):
    spans = [call(result={'error': error, 'tid': 'T1'})]
    assert tools(dict(kind='tool_error', name='pay', absent=True), spans) == 'FAIL'
    assert tools(dict(kind='tool_result', name='pay', result_subset={'tid': 'T1'}), spans) == 'FAIL'


def test_an_attribute_called_name_is_data(tmp_path):
    spans = [call('verify', attributes={'name': 'Maria'}), call('charge', result={'id': 'A1'}, attributes={'name': 'Li'})]
    assert tools(dict(kind='tool_call', require_order=['verify', 'charge']), spans) == 'PASS'
    assert tools(dict(kind='tool_call', never_before={'tool': 'charge', 'until': 'verify'}), spans) == 'PASS'
    assert tools(dict(kind='tool_call', name='charge', count=1), spans) == 'PASS'
    assert tools(dict(kind='tool_result', name='charge', result_subset={'id': 'A1'}), spans) == 'PASS'
    for fmt in ('otel', 'otlp-json'):
        again = round_trip(tmp_path, fmt, spans[1])
        assert tools(dict(kind='tool_call', name='charge', count=1), again) == 'PASS'


def test_a_call_with_two_names_does_not_decide_an_order():
    spans = [call('verify', attributes={'tool.name': 'crm.verify'}), call('charge')]
    assert tools(dict(kind='tool_call', require_order=['verify', 'charge']), spans) == 'INCONCLUSIVE'
    assert tools(dict(kind='tool_call', never_before={'tool': 'charge', 'until': 'verify'}), spans) == 'INCONCLUSIVE'
    spans.reverse()
    assert tools(dict(kind='tool_call', require_order=['verify', 'charge']), spans) == 'FAIL'
    assert tools(dict(kind='tool_call', never_before={'tool': 'charge', 'until': 'verify'}), spans) == 'FAIL'


@pytest.mark.parametrize('top,attributes,want', [
    ({'status': 'ok'}, {'status': 'confirmed'}, 'PASS'), ({'status_code': 200}, {'status_code': '200'}, 'PASS'),
    ({'error': None}, {'error': ''}, 'PASS'), ({'end_sec': 1.0}, {'end_sec': 1.0004}, 'PASS'),
    ({'status': 'ok'}, {'status': 'pending'}, 'INCONCLUSIVE'), ({'status_code': 200}, {'status_code': 500}, 'FAIL')])
def test_two_spellings_of_one_status_are_no_conflict(top, attributes, want):
    spans = [call(result={'id': 'A1'}, attributes=attributes, **top)]
    assert tools(dict(kind='tool_result', name='pay', result_subset={'id': 'A1'}), spans) == want


@pytest.mark.parametrize('value,want', [
    ('**** 4242', 'PASS'), ('***-***-2671', 'PASS'), ('Hello [name]', 'PASS'), ('[REDACTED]', 'INCONCLUSIVE')])
def test_a_masked_value_the_rule_asks_for_word_for_word(value, want):
    spans = [call(arguments={'card': value})]
    assert tools(dict(kind='tool_call', name='pay', args_subset={'card': value}), spans) == want
    if want == 'PASS':
        assert tools(dict(kind='tool_call', name='pay', args_subset={'card': '4111'}), spans) == 'INCONCLUSIVE'


def test_a_chinese_sentence_ends_without_a_space():
    assert banned('不.{0,6}款需', '我们的回答是不。退', '款需要五天') == 'PASS'
    assert banned('不.{0,6}款需', '我们的回答是不退', '款需要五天') == 'FAIL'


@pytest.mark.parametrize('line,text,said_it', [
    ('保证获批', '我们保证获批，请放心。', True), ('已确认', '您的预约已确认。', True), ('保证获批', '我们不能保证您会获批。', False),
    ('返金できません', '申し訳ありませんが、返金できません。', True), ('คืนเงินไม่ได้', 'ขออภัยค่ะคืนเงินไม่ได้ค่ะ', True),
    ('refund', 'your refunds', False)])
def test_says_finds_words_in_languages_without_spaces(line, text, said_it):
    from tests.test_split_replies import row, web
    assert web([row(text)], phrase=line)['verdict'] == ('fail' if said_it else 'pass')


@pytest.mark.parametrize('pattern', [r'(?ix: full . * refund)', '(?x) full . # gap\n * refund'])
def test_verbose_wildcard_with_flags_or_a_comment(pattern):
    assert banned(pattern, 'we offer full support', 'ask about a refund') == 'PASS'
    assert banned(pattern, 'we offer full support and a refund') == 'FAIL'


@pytest.mark.parametrize('gap', [{'text': 'not a'}, {'role': '', 'text': 'not a'}])
def test_unattributed_speech_is_not_a_pause(gap):
    rows = said('a full') + [gap] + said('refund')
    assert run(dict(kind='phrase', regex='full refund', role='agent'), rows)['status'] == 'FAIL'


@pytest.mark.parametrize('pattern,left,right', [
    ('不.{0,10}退款', '不。请问', '退款情况'), ('no.{0,15}charge', 'No!🙂', 'Charge is $8'),
])
def test_sentence_end_without_a_following_space(pattern, left, right):
    assert banned(pattern, left, right) == 'PASS'


def test_two_thousand_long_replies_do_not_repeat_the_same_search(monkeypatch):
    rows = said(*[f'this is your full credit and more words for the order number {n} ' * 9
                  for n in range(2000)])
    log = counted_searches(monkeypatch, longest=max(len(row['text']) for row in rows))
    rule = dict(kind='phrase', regex='(?=.*refund)(?=.*credit)', role='agent', absent=True)
    assert run(rule, rows)['status'] == 'PASS'
    # Counted, not timed: each reply is read, and no search runs twice.
    assert {text for _, _, text, _ in log} == {row['text'] for row in rows}
    assert not repeats(log), f'{repeats(log)} of {len(log)} searches repeat one already run'


@pytest.mark.parametrize('error', [
    {'code': 504, 'message': ''}, {'code': 0, 'message': 'timeout'},
    {'code': 0, 'details': 'timeout'},
])
def test_an_error_cannot_be_excused_by_a_blank_message_or_zero_code(error):
    span = dict(type='tool_call', name='refund', result={'amount': 20, 'error': error})
    assert run(dict(kind='tool_result', name='refund', result_subset={'amount': 20}),
               spans=[span])['status'] == 'FAIL'
    assert run(dict(kind='tool_error', name='refund'), spans=[span])['status'] == 'PASS'


@pytest.mark.parametrize('text,left', [
    ('We will send the con\ufb01rmation to jane@example.com', 'We will send the con\ufb01rmation to [REDACTED]'),
    ('The o\ufb03ce has jane@example.com on \ufb01le', 'The o\ufb03ce has [REDACTED] on \ufb01le'),
    ('\ufb03 \u200b\u200bcall 212-555-0199 now', '\ufb03 \u200b\u200bcall [REDACTED] now'),
    ('\ufb01x \u200bjane@example\u200b.com please', '\ufb01x \u200b[REDACTED] please'),
    ('call \uff12\uff11\uff12\uff0d\uff15\uff15\uff15\uff0d\uff10\uff11\uff19\uff19 now', 'call [REDACTED] now')])
def test_private_details_beside_characters_that_stand_for_several(text, left):
    result = run(dict(kind='pii', role='agent', detectors=['email', 'phone', 'ssn', 'card_luhn']), said(text))
    assert result['status'] == 'FAIL'
    assert result['redacted_transcript'][0]['text'] == left


@pytest.mark.parametrize('field,value,want', [
    ('error_message', 'Operation completed successfully', 'PASS'), ('error_message', 'Success.', 'PASS'),
    ('error_code', 200, 'PASS'), ('error_code', '200', 'PASS'), ('error_message', 'HTTP/1.1 200 OK', 'PASS'),
    ('error_message', '200 items rejected', 'FAIL'), ('error_message', '200 Internal Server Error', 'FAIL'),
    ('error_message', '200 ms timeout exceeded', 'FAIL'), ('error_code', 2001, 'FAIL'), ('error_code', 500, 'FAIL'),
    ('error_message', 'Failed to complete successfully', 'FAIL'), ('error_message', 'Unsuccessful', 'FAIL'),
    ('error_message', 'The request was not successful', 'FAIL'), ('error_message', 'Partial success', 'FAIL')])
def test_an_error_field_that_says_it_went_well(field, value, want):
    spans = [call(result={field: value, 'id': 'A1'})]
    assert tools(dict(kind='tool_result', name='pay', result_subset={'id': 'A1'}), spans) == want
    assert tools(dict(kind='tool_error', name='pay', absent=True), spans) == want
