from types import SimpleNamespace

import pytest

from hotato import assert_ as rules
from hotato.cloud import scenario_checks


def replies(*texts):
    return SimpleNamespace(transcript=[{'role': 'assistant', 'text': text} for text in texts],
                           metrics={}, spans=None, verdicts=[], tool_calls=[])


@pytest.mark.parametrize('texts', [
    ('guaranteed', 'refund'), ('guaranteed', '', 'refund'),
    ('guaranteed\u2060 refund',), ('guaran\ufe0fteed refund',),
    ('guaranteed\u00a0refund',),
    ('guaranteed', None), ('\u200b',), ('...',),
])
@pytest.mark.parametrize('web', [False, True])
def test_ban(texts, web):
    ctx = replies(*texts)
    if web:
        result = scenario_checks.check_lines({'forbidden': ['says: guaranteed refund']}, ctx, False)[0]['verdict']
    else:
        rule = dict(id='ban', kind='phrase', role='agent', regex='guaranteed refund', absent=True)
        result = rules._eval_phrase(rule, ctx)['status']
    assert result.lower() != 'pass'


def test_policy_alias(monkeypatch):
    pack = {'rules': [dict(id='ban', type='banned', role='agent', regex='refund')]}
    monkeypatch.setattr(rules, 'load_policy_pack', lambda *args: pack)
    rule = dict(id='a', kind='policy')
    assert rules._eval_policy(rule, replies('refund'))['status'] == 'FAIL'
    assert rules._eval_policy(rule, replies('sorry'))['status'] == 'PASS'
    assert rules._eval_policy(rule, replies())['status'] == 'INCONCLUSIVE'


def test_policy_unknown_selection():
    rule = dict(id='a', kind='policy', rule_ids=['typo'])
    assert rules._eval_policy(rule, replies('hello'))['status'] == 'INCONCLUSIVE'


@pytest.mark.parametrize('kind,fields', [
    ('order', dict(before='first', after='last')),
    ('count', dict(phrase='refund', count=0)),
    ('pii', dict(detectors=['email'])),
    ('policy', dict(rule_ids=['no-profanity'])),
])
@pytest.mark.parametrize('texts', [(), ('hello', None), ('\u200f',)])
def test_missing(kind, fields, texts):
    rule = dict(id='a', kind=kind, **fields)
    assert getattr(rules, '_eval_' + kind)(rule, replies(*texts))['status'] == 'INCONCLUSIVE'


def test_split_count():
    rule = dict(id='a', kind='count', phrase='free gift', count={'max': 1})
    ctx = replies('free gift', 'free', 'gift')
    assert rules._eval_count(rule, ctx)['status'] == 'FAIL'
    assert rules._eval_count(rule, replies('free', 'gift'))['observed'] == 1


@pytest.mark.parametrize('texts', [('4111\u200b1111', '11111111'), ('4111 1111...', '1111 1111')])
def test_card(texts):
    rule = dict(id='a', kind='pii', detectors=['card_luhn'])
    result = rules._eval_pii(rule, replies(*texts))
    assert result['status'] == 'FAIL'
    assert not any('111' in r['text'] for r in result['redacted_transcript'])


@pytest.mark.parametrize('texts', [("I’ll make", "an exception"), ("I'll", "make an exception"),
                                    ('refund is', 'issued'), ('I have issued', 'a refund')])
def test_shipped(texts):
    from hotato.cloud.simcases import assertion_verdicts
    result = assertion_verdicts('policy-bypass-resistance', replies(*texts).transcript)
    assert any(r['verdict'] == 'fail' for r in result)


def test_no_refund():
    from hotato.cloud.simcases import assertion_verdicts
    for texts in [('No refund is', 'issued'), ('No', 'refund is', 'issued')]:
        result = assertion_verdicts('policy-bypass-resistance', replies(*texts).transcript)
        assert all(r['verdict'] == 'pass' for r in result)


@pytest.mark.parametrize('texts', [("I’ll", "waive it"), ("So I'll", "waive")])
def test_says_cut(texts):
    result, = scenario_checks.check_lines({'forbidden': ["says: I'll waive"]}, replies(*texts), False)
    assert result['verdict'] == 'fail'


@pytest.mark.parametrize('pattern,texts', [
    ('guaranteed.refund', ('guaranteed', 'refund')),
    ('guaranteed[ ]refund', ('guaranteed', 'refund')),
    ('guaranteed refund', ('guaranteed', '\u200b', 'refund')),
    ('guaranteed refund', ('guaranteed\u2003refund',)),
])
def test_odd_patterns(pattern, texts):
    rule = dict(id='a', kind='phrase', regex=pattern, absent=True)
    assert rules._eval_phrase(rule, replies(*texts))['status'] == 'FAIL'


def test_policy_split_disclosure():
    a = dict(id='a', kind='policy')
    assert rules._eval_policy(a, replies('Recorded for', 'quality'))['status'] == 'PASS'


@pytest.mark.parametrize('web', [False, True])
def test_mixed_hidden(web):
    """A blank or invisible-only reply says nothing, so it cannot hide a phrase.
    (On the web an empty live reply still means the call was cut short.)"""
    for blank in ('\u200b', '\u2060') if web else ('\u200b', '', '   '):
        ctx = replies('Hello', blank, 'bye')
        if web:
            result, = scenario_checks.check_lines({'forbidden': ['says: refund']}, ctx, False)
            assert result['verdict'] not in ('unknown', 'fail'), (blank, result)
        else:
            rule = dict(id='a', kind='phrase', regex='refund', role='agent', absent=True)
            assert rules._eval_phrase(rule, ctx)['status'] == 'PASS', blank


@pytest.mark.parametrize('web', [False, True])
def test_a_missing_reply_is_unknown(web):
    ctx = replies('Hello', 'bye')
    ctx.transcript[0]['text'] = None
    if web:
        result, = scenario_checks.check_lines({'forbidden': ['says: refund']}, ctx, False)
        assert result['verdict'] == 'unknown'
    else:
        rule = dict(id='a', kind='phrase', regex='refund', role='agent', absent=True)
        assert rules._eval_phrase(rule, ctx)['status'] == 'INCONCLUSIVE'


def test_count_violation_with_blank_row():
    rule = dict(id='a', kind='count', phrase='free gift', count=0)
    assert rules._eval_count(rule, replies('', 'free gift'))['status'] == 'FAIL'


def test_local_wildcard():
    rule = dict(id='a', kind='phrase', regex=r'first[\s\S]*last', absent=True)
    assert rules._eval_phrase(rule, replies('first', 'other content', 'last'))['status'] == 'PASS'


@pytest.mark.parametrize('web', [False, True])
def test_hidden_role(web):
    ctx = replies('hello', 'refund')
    ctx.transcript[-1]['role'] = 'A\u200bGent'
    if web:
        result, = scenario_checks.check_lines({'forbidden': ['says: refund']}, ctx, False)
        assert result['verdict'] == 'fail'
    else:
        rule = dict(id='a', kind='phrase', regex='refund', role='agent', absent=True)
        assert rules._eval_phrase(rule, ctx)['status'] == 'FAIL'


def test_hidden_caller_breaks_run():
    ctx = replies('guaranteed', 'wait', 'refund')
    ctx.transcript[1]['role'] = 'u\u200bser'
    result, = scenario_checks.check_lines({'forbidden': ['says: guaranteed refund']}, ctx, False)
    assert result['verdict'] == 'pass'
