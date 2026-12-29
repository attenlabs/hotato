"""Reporting regressions: presentation must not re-decide the evidence."""
import xml.etree.ElementTree as ET

import pytest

from hotato import contract


def verification(*rows):
    failed = sum(not r['passed'] or r.get('authenticity') == 'tampered' for r in rows)
    assertions = sum(bool((r.get('assertions') or {}).get('exit_code')) for r in rows)
    return dict(kind='contract-verify', dir='contracts', evidence_mode='frozen',
                count=len(rows), results=list(rows), exit_code=int(bool(failed or assertions)),
                summary=dict(passed=len(rows)-failed, failed=failed), assertions_failed=assertions,
                tampered=sum(r.get('authenticity') == 'tampered' for r in rows))


def edited(audio=False):
    return dict(id='edited', expect='hold', scorable=True, passed=not audio,
                authenticity='tampered', authenticity_reason='audio changed' if audio else 'body edited',
                measurement=dict(did_yield=None if audio else False, seconds_to_yield=None,
                                 talk_over_sec=None if audio else 1.31))


@pytest.mark.parametrize('audio', [False, True])
def test_junit_integrity_failure_even_when_timing_passes(audio):
    row = edited(audio)
    xml = ET.fromstring(contract.render_verify_junit(verification(row)))
    assert xml.attrib['failures'] == '1'
    failure, = xml.findall('testcase/failure')
    assert row['authenticity_reason'] in failure.attrib['message']
    assert 'pass_conditions' not in failure.attrib['message']


def test_red_integrity_summary_lists_the_failed_contract():
    v = verification(edited())
    assert '| `edited` | hold | false | n/a | 1.31s | tampered |' in contract.render_verify_step_summary(v)
    assert 'Caught `edited`' in contract.render_verify_pr_comment(v)


def test_no_timeline_inferred_from_withheld_readings():
    from hotato import pr_report
    v = verification(edited(audio=True))
    for md in (contract.render_verify_pr_comment(v), pr_report.render_pr_report(v)):
        assert 'no timeline' in md
        assert 'agent   ===' not in md


def asserted():
    row = dict(edited(), authenticity='unsigned', id='booking')
    row['assertions'] = dict(exit_code=1, results=[dict(id='twice', status='FAIL', reason='once')])
    return row


def test_pr_counts_contracts_not_assertion_rows():
    from hotato import pr_report
    md = pr_report.render_pr_report(verification(asserted()))
    assert '1 contract, 2 checks with embedded assertions:' in md and '2 contracts:' not in md
    assert 'embedded assertions failed' in md


def test_step_summary_identifies_failing_assertion_contract():
    md = contract.render_verify_step_summary(verification(asserted(), edited()))
    assert '`booking`' in md and '`edited`' in md


def test_folder_advisory_and_mono_scope(tmp_path, monkeypatch, capsys):
    import json
    import random
    import struct
    import wave

    from hotato.cli import main

    monkeypatch.chdir(tmp_path)
    calls = tmp_path / 'calls'
    calls.mkdir()
    rng = random.Random(42)
    for name, sides, seconds in [('right', [[(.2, 3), (4, 6)], [(3.2, 3.6), (6.2, 6.6)]], 7),
                                  ('mono', [[(1, 2), (8, 9)]], 10)]:
        samples = bytearray()
        for i in range(seconds * 8000):
            for turns in sides:
                active = any(a <= i / 8000 < b for a, b in turns)
                samples.extend(struct.pack('<h', rng.randint(-12000, 12000) if active else 0))
        with wave.open(str(calls / (name + '.wav')), 'wb') as w:
            w.setparams((len(sides), 2, 8000, 0, 'NONE', ''))
            w.writeframes(samples)
    assert main(['check', 'calls']) == 0
    text = capsys.readouterr().out
    assert '[swapped?] right.wav' in text and '[clean]' not in text
    assert '0 clean, 1 maybe with swapped channels' in text
    assert 'only silences were measured' in text and '1 critical' in text
    folder = tmp_path / 'hotato-output'
    docs = [json.loads(p.read_text()) for p in folder.glob('autopsy-*.json')]
    right, = [d for d in docs if d['mode'] == 'stereo']
    page = (folder / ('autopsy-' + right['id'] + '.html')).read_text()
    assert '>PASS<' not in page and 'No turn-taking problems found' not in page
    assert '<h1>Check the channels first' in page
    # Naming the caller's side settles the doubt.
    assert main(['check', 'calls', '--caller-channel', 'left']) == 0
    assert '[clean]    right.wav' in capsys.readouterr().out


def test_integrity_failure_is_included_in_summary_count():
    v = verification(edited())
    for render in (contract.render_verify_step_summary, contract.render_verify_pr_comment):
        text = render(v)
        assert '0/1' in text or '0 of 1' in text
        assert 'Counted as failing: 1 tampered' in text


def test_result_without_rows_still_makes_a_comment():
    v = dict(verification(asserted()), results=[])
    del v['results']
    assert '1 with a failing embedded assertion.' in contract.render_verify_pr_comment(v)
