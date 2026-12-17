"""Differential tests. Generate from known readings, not from a second parser."""
import json
import random
import re

import pytest

from hotato import assert_ as rules
from hotato import trace

# (as typed, ordinary spelling). The last group may only search single replies.
PHRASES = [
    'phone number', 'no refunds?', 'at 20 degrees', 'no cost', 'no-cost', 'no[- ]cost',
    r'\bno cost', 'full refund', r'full\s+refund', 'refund', 'e-mail', '—', 'cannot',
    'no.{0,20}refunds?', r'(?<!not )eligible for', '^eligible for', 'this call is recorded',
    "you're booked", '"yes"', '[‘’]', r'[^\x00-\x7f]', r'\n\s*[-*] ', r'(?<!non-)refundable',
    r'no.{0,20}charge', '不.{0,10}退款', r'full.{0,30}refund', 'thank you(?: very much)?',
    r'(?<!no )refund has been issued', '30-day', r'\w{3}-\d{4}', r'(^|\s)approved',
]
VARIANTS = [('you’re booked', "you're booked"), ('e‑mail', 'e-mail')]
SINGLE = ['full.*refund', 'full[^.]*refund', r'full[\s\S]+refund', 'no.*refunds?',
          '(?ix: full . * refund)', '(?x) full . # gap\n * refund']


def agent(text):
    return {'role': 'agent', 'text': text}


def calls():
    # Each example offers just one possible occurrence. Besides the original
    # replies supply the known spellings and the permitted multi-reply reading.
    for text in ['your telephone number', 'No — refunds take 5 days', 'at -20 degrees',
                 'No – refunds', 'no-cost', 'casino cost', 'We mail you', 'non-refundable',
                 'full support then a refund', 'Options:\n- card', 'full\nrefund', 'cannot',
                 'a 130 day wait', 'May 2027', 'pre-approved', 'No — refund has been issued']:
        yield [agent(text)], [text], 'full refund' if text == 'full\nrefund' else None
    for plain, recorded in [('no-cost', 'no‑cost'), ('e-mail', 'e‐mail'), ('refund', 're\u200bfund'),
                            ('full refund', 'full\u00a0 refund'), ('refund', 'ＲＥＦＵＮＤ'),
                            ('"yes"', '“yes”'), ("you're booked", 'you’re booked')]:
        yield [agent(recorded)], [plain], None
    for stop in ['.', '!', '?”', '…', '。', '．']:
        yield [agent('No' + stop), agent('Refunds take time')], [], None
    yield [agent('No'), agent('problem. Refunds take time')], [], None
    yield [agent('No. Let me check'), agent('refunds')], [], None
    yield [agent('No!🙂'), agent('Charge is $8')], [], None
    yield [agent('不。请问'), agent('退款情况')], [], None
    yield [agent('Thank you'), agent('very much')], [], 'Thank you very much'
    yield [agent('full'), {'role': 'caller', 'text': 'full refund'}, agent('refund')], [], None
    for gap in [{'role': 'caller', 'text': 'yes'}, {'role': 'supervisor', 'text': 'hi'},
                {'role': '', 'text': 'not a'}, {'role': 'caller'}, agent(None)]:
        yield [agent('full'), gap, agent('refund')], [], None
    yield [agent('full'), {'role': 'caller', 'text': '...'}, agent('refund')], [], 'full refund'
    rng = random.Random(260013)
    for phrase in ['this call is recorded', 'full refund', 'full support and a refund',
                   'no refunds', 'at -20 degrees', 'no cost', 'can not', 'you are not eligible for']:
        words = phrase.split()
        for _ in range(6):
            cuts = sorted(rng.sample(range(1, len(words)), rng.randrange(1, len(words))))
            chunks = [' '.join(words[i:j]) for i, j in zip([0] + cuts, cuts + [len(words)])]
            recorded = [c.replace('e', rng.choice(['e', 'ｅ', 'e\u200b'])) for c in chunks]
            yield list(map(agent, recorded)), chunks, phrase


def verdict(ctx, kind, **fields):
    return rules.evaluate_assertion(dict(id='test', kind=kind, **fields), ctx)['status']


@pytest.mark.parametrize('pattern,plain', [(p, p) for p in PHRASES + SINGLE] + VARIANTS)
def test_preserve_and_explain_matches(pattern, plain, tmp_path):
    pack = tmp_path / 'policy.json'
    pack.write_text(json.dumps({'rules': [dict(id=k, type=k, role='agent', regex=pattern)
                                          for k in ('banned', 'required_disclosure')]}))
    raw = re.compile(pattern, re.I)
    ordinary = re.compile(plain, re.I)
    for rows, spellings, joined in calls():
        replies = [r['text'] for r in rows if r['role'] == 'agent' and r.get('text') is not None]
        old = any(raw.search(t) for t in replies)
        extra = any(ordinary.search(t) for t in spellings) or bool(
            joined and pattern not in SINGLE and ordinary.search(joined))
        ctx = rules.build_context(transcript=rows)
        must = verdict(ctx, 'phrase', regex=pattern, role='agent')
        ban = verdict(ctx, 'phrase', regex=pattern, role='agent', absent=True)
        if old:
            assert (must, ban) == ('PASS', 'FAIL'), rows
        elif must == 'PASS' or ban == 'FAIL':
            assert extra, (rows, spellings, joined)
        hit = old or extra
        missing = any(r['role'] == 'agent' and r.get('text') is None for r in rows)
        want = 'PASS' if hit else 'INCONCLUSIVE' if missing else 'FAIL'
        avoid = 'FAIL' if hit else 'INCONCLUSIVE' if missing else 'PASS'
        assert (must, ban) == (want, avoid), rows
        assert verdict(ctx, 'count', phrase=pattern, role='agent', count={'min': 1}) == want, rows
        assert verdict(ctx, 'outcome', any_of=[dict(phrase=pattern, role='agent')]) == want, rows
        for name, expected in [('required_disclosure', want), ('banned', avoid)]:
            assert verdict(ctx, 'policy', pack_path=str(pack), rule_ids=[name]) == expected, rows
        if not missing:
            first = rules.build_context(transcript=[agent('Goodbye.')] + rows)
            assert verdict(first, 'order', before=pattern, after='goodbye', role='agent') == avoid, rows


def test_counts_and_first_occurrence_with_mixed_evidence():
    # Independent blocks separated by a caller. Each contributes zero or one
    # hit, with the expected first and last rows known at construction time.
    samples = [
        (['full refund'], True), (['Full', 'refund'], True), (['full.', 'refund'], False),
        (['full‐refund'], False), (['full  refund'], True), (['full — refund'], False),
        (['full', 're\u200bfund'], True), (['full re', 'fund'], False),
    ]
    rng = random.Random(130026)
    raw = re.compile('full refund', re.I)
    for _ in range(100):
        rows, hits = [], []
        for texts, allowed in rng.choices(samples, k=8):
            if allowed:
                hits.append((len(rows), len(rows) + len(texts) - 1))
            rows.extend(map(agent, texts))
            rows.append({'role': 'caller', 'text': 'full refund'})
        pivot = rng.choice([i for i, t in enumerate(rows) if t['role'] == 'agent'])
        # Place the marker on either row of a split, never between its words.
        if (pivot, pivot + 1) in hits:
            rows[pivot]['text'] = 'goodbye ' + rows[pivot]['text']
        else:
            rows[pivot]['text'] += ' goodbye'
        ctx = rules.build_context(transcript=rows)
        old = sum(bool(raw.search(t['text'])) for t in rows if t['role'] == 'agent')
        count = rules.evaluate_assertion(dict(id='n', kind='count', phrase='full refund',
                                              count=len(hits), role='agent'), ctx)
        assert count['observed'] >= old, rows
        assert count['observed'] == len(hits) and count['status'] == 'PASS', rows
        if hits:
            first, last = hits[0]
            for before, after, expected in [('full refund', 'goodbye', last < pivot),
                                            ('goodbye', 'full refund', pivot < first or pivot == first < last)]:
                got = verdict(ctx, 'order', role='agent', before=before, after=after)
                assert got == ('PASS' if expected else 'FAIL'), rows


@pytest.mark.parametrize('more,override,error', [
    ({'failed': 0}, None, False), ({'error': 'none'}, None, False),
    ({'error': {'code': 0, 'message': ''}}, None, False),
    ({'error': {'code': 504, 'message': 'timeout'}}, 'FAIL', True),
    ({'status': 202}, 'INCONCLUSIVE', False), ({'declined': True}, 'INCONCLUSIVE', False),
    ({'items': [{'status': 'failed'}, {'status': 'cancelled'}]}, None, False),
    ({'status': 'pending'}, 'INCONCLUSIVE', False), ({'status': 'declined'}, 'INCONCLUSIVE', False),
    ({'status': 'cancelled'}, 'INCONCLUSIVE', False), ({'failed': True}, 'FAIL', True),
    ({'items': [{'error': 'timeout'}]}, 'FAIL', True), ({'ok': False}, 'FAIL', True),
])
def test_field_comparison_and_exceptions(tmp_path, more, override, error):
    result = dict(amount=40, **more)
    args = {'id': 7, 'currency': 'EUR'}
    span = dict(type='tool_call', start_sec=0, end_sec=1, name='refund',
                attributes={'arguments': args, 'result': result})
    src = tmp_path / 'native'
    src.write_text(json.dumps(dict(_meta=True, schema=trace.SCHEMA)) + '\n' + json.dumps(span) + '\n')
    contexts = [rules.build_context(trace_path=str(src))]
    for fmt in ('otel', 'otlp-json'):
        path = str(tmp_path / fmt)
        trace.export_trace(str(src), out_path=path, fmt=fmt)
        contexts.append(rules.build_context(spans=trace.load_otel_trace(path, include_text=True)['spans']))
    for ctx in contexts:
        for subset in [{'id': 7}, {'id': 8}, {'currency': 'GBP'}]:
            expected = 'PASS' if subset.items() <= args.items() else 'FAIL'
            assert verdict(ctx, 'tool_call', name='refund', args_subset=subset) == expected
        assert verdict(ctx, 'tool_error', name='refund') == ('PASS' if error else 'FAIL')
        if 'timeout' in json.dumps(more):
            assert verdict(ctx, 'tool_error', name='refund', error_matches='TIMEOUT') == 'PASS'
            assert verdict(ctx, 'tool_error', name='refund', error_matches='database') == 'FAIL'
        for subset in [{'amount': 40}, {'amount': 41}, {'reference': 'abc'}, result]:
            old = all(k in result and result[k] == v for k, v in subset.items())
            expected = 'PASS' if old else 'FAIL'
            if error or (old and subset != result and override):
                expected = override
            assert verdict(ctx, 'tool_result', name='refund', result_subset=subset) == expected
