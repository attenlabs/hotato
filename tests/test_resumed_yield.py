"""A first stop does not excuse a second critical overlap on the same turn."""
import math

import pytest

from hotato import core
from hotato._engine.score import ScoreConfig


def _score(*resumes, caller=((2, 4.5),), legacy=False, want_yield=True):
    rate = 8000

    def tone(hz, runs):
        samples = [0.] * (rate * 7)
        for start, end in runs:
            for i in range(round(rate * start), round(rate * end)):
                samples[i] = 0.35 * math.sin(math.tau * hz * i / rate)
        return samples

    result, pause, engine = core._score_pair(
        tone(220, caller), tone(330, ((0.3, 2),) + resumes), rate, 2, ScoreConfig(),
        short_pauses_yield=legacy)
    event = core._event_from_result(
        event_id='test', result=result, pause=pause, engine_result=engine, stack=None,
        expected={'yield': want_yield, 'max_time_to_yield_sec': 1.5, 'max_talk_over_sec': 1.5})
    return event['verdict']


@pytest.mark.parametrize('legacy', [False, True])
def test_first_stop_followed_by_critical_overlap(legacy):
    verdict = _score((2.7, 5.5), legacy=legacy)
    assert verdict['did_yield'] and verdict['seconds_to_yield'] == 0
    assert not verdict['passed'], verdict
    assert '1.81' in verdict['reasons'][0]


def test_only_overlap_with_this_caller_turn_counts():
    assert _score()['passed']
    assert _score((2.5, 2.7))['passed']  # one short acknowledgement
    assert _score((4.6, 6.8))['passed']  # long answer
    assert _score((4.6, 6.8), caller=((2, 4), (5, 6.5)))['passed']
    assert _score((3.7, 6.8))['passed']  # 0.81 s overlap, not the whole reply
    assert not _score((3.69, 6.8))['passed']  # 0.82 s
    assert not _score((2.5, 2.7), (3, 4.3))['passed']
    assert not _score((2.7, 5.5), want_yield=False)['passed']  # still yielded


@pytest.mark.parametrize('resumes, caller', [
    (((2.7, 3.4), (3.6, 4.5)), ((2, 4.5),)),            # the agent's comma pause
    (((2.7, 5.5),), ((2, 3.3), (3.5, 4.5))),            # the caller's breath
])
def test_a_short_pause_does_not_split_the_talk_over(resumes, caller):
    assert not _score(*resumes, caller=caller)['passed']


def test_a_pause_is_bridged_but_not_counted():
    # 0.6 s of both voices and the caller's 0.25 s breath: 0.85 s, but not of talk-over.
    assert _score((4.02, 6.8), caller=((2, 4), (4.25, 4.85)))['passed']
    assert _score((2.7, 3.0), (3.25, 3.55))['passed']  # two short acknowledgements


def test_prove_says_why_for_stored_clips(tmp_path, monkeypatch):
    from hotato import contract, prove
    rows = [{'passed': False, 'measurement': {'did_yield': True, 'seconds_to_yield': 0.0, 'talk_over_sec': 0.0,
                             'resumed_overlap_sec': s}} for s in (1.2, 1.81)]
    res = {'count': 2, 'results': rows, 'summary': {'passed': 0, 'failed': 2}, 'tampered': 0,
           'refused': 0, 'assertions_failed': 0, 'exit_code': 1, 'evidence_mode': 'frozen'}
    monkeypatch.setattr(contract, 'verify_contracts', lambda *a, **k: res)
    entry = prove._lane_contracts(str(tmp_path))
    assert 'again for 1.81s' in entry['failed_because']
    assert prove._replay_line(entry).startswith('2 of 2 failed; one of them: ')


def test_the_fix_does_not_ask_for_a_quicker_stop():
    from hotato.fixmap import classify_event
    from hotato.pause import resumed_text
    fix = classify_event(expected_yield=True, did_yield=True,
                         reasons=[f'agent {resumed_text(1.81)}'])
    assert 'too early' in fix['title']


def test_every_report_says_why():
    from hotato import contract, pr_report, prove
    row = {'id': 'c', 'dir': 'c', 'expect': 'yield', 'passed': False, 'scorable': True,
           'verdict_eligible': True, 'authenticity': 'intact', 'assertions': None,
           'measurement': {'did_yield': True, 'seconds_to_yield': 0.0, 'talk_over_sec': 0.0,
                           'resumed_overlap_sec': 1.81}}
    doc = {'kind': 'contract-verify', 'dir': 'c', 'count': 1, 'results': [row],
           'summary': {'passed': 0, 'failed': 1}, 'tampered': 0, 'refused': 0,
           'assertions_failed': 0, 'exit_code': 1, 'evidence_mode': 'frozen'}
    said = 'talked over the caller again for 1.81s'
    for render in (contract.render_verify_text, contract.render_verify_junit,
                   contract.render_verify_html, contract.render_verify_pr_comment,
                   contract.render_verify_step_summary):
        assert said in render(doc), render.__name__
    assert said in prove.measurement_line(row['measurement'])
    assert said in pr_report._contract_evidence(row)


def test_a_failed_variant_says_why():
    from hotato import variants
    contract = {"policy": {"pass_conditions": {}}, "label": {"expected_behavior": "yield"}}
    event = {"verdict": {"passed": False, "did_yield": True},
             "signals": {"resumed_overlap_sec": 1.2}}
    assert variants._why(contract, event) == [
        "agent stopped, then talked over the caller again for 1.20s (limit 0.815s)"]


@pytest.mark.parametrize("agent", [
    ((0.2, 2.3), (2.8, 4.4)),   # stops, then talks over the caller again
    ((0.2, 2.3), (2.75, 6.0)),  # pauses for 0.45 s and goes on
])
def test_the_exit_code_field_never_says_0_for_a_test_that_fails(tmp_path, agent):
    # 2.7 passed the first one. A script that reads only this field must not.
    import struct
    import wave
    path = str(tmp_path / "call.wav")
    caller = ((2, 4.5),) if agent[1][1] < 5 else ((2, 2.6),)

    def at(hz, runs, i):
        on = any(a <= i / 8000 < b for a, b in runs)
        return int(9000 * math.sin(math.tau * hz * i / 8000)) if on else 0

    with wave.open(path, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(b"".join(struct.pack("<hh", at(220, caller, i), at(330, agent, i))
                               for i in range(7 * 8000)))
    env = core.run_single(stereo=path, onset_sec=2.0, expect="yield")
    assert env["summary"]["failed"] == 1, env["events"][0]["verdict"]
    assert env["exit_code"] == 1 and core.process_exit_code(env) == 1
