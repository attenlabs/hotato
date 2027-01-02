"""A JUnit file lists every failing test and can be read whatever a test is called."""
import json
import random
import struct
import wave
import xml.etree.ElementTree as ET

import pytest

from hotato import cli, contract, suite_run
from hotato.baseline import _jesc
from tests.test_junit_output import _build_suite


@pytest.mark.parametrize('escape', [_jesc, contract._jesc, suite_run._jesc])
def test_any_name_can_be_read_back(escape):
    name = 'a&<]]>"\t\n\r\x1b\udcff\uffff\x01'
    assert ET.fromstring(f'<t name="{escape(name)}"/>').get('name') == (
        'a&<]]>"\t\n\r' + r'\x1b\udcff\uffff\x01')


def test_failing_test_without_a_dimension_is_listed(tmp_path, monkeypatch):
    monkeypatch.setenv('HOTATO_HOME', str(tmp_path / 'home'))
    path = _build_suite(tmp_path)
    test = tmp_path / 'refund-broken.test.json'
    doc = json.loads(test.read_text())
    for assertion in doc['assertions']['deterministic']:
        assertion.pop('dimension')
    doc['id'] = 'refund\x01broken'
    test.write_text(json.dumps(doc))
    report = tmp_path / 'x.xml'
    assert cli.main(['suite', 'run', path, '--no-registry', '--agent', 'test',
                     '--junit', str(report)]) == 1
    root = ET.parse(report).getroot()
    case, = [c for c in root.iter('testcase') if c.get('name') == r'refund\x01broken']
    assert case.find('failure') is not None
    assert int(root.get('tests')) == len(list(root.iter('testcase')))


def test_slow_reply_limit_sets_the_exit_field(tmp_path):
    rng = random.Random(1)
    call = tmp_path / 'call.wav'
    with wave.open(str(call), 'wb') as w:
        w.setparams((2, 2, 8000, 0, 'NONE', ''))
        w.writeframes(b''.join(struct.pack(
            '<hh', rng.randint(-9000, 9000) if 1 <= i / 8000 < 2 else 0,
            rng.randint(-9000, 9000) if .2 <= i / 8000 < 1.3 or 2.8 <= i / 8000 < 3.6 else 0)
            for i in range(32000)))
    for limit, code in (('0.1', 1), ('2', 0)):
        out = tmp_path / limit
        assert cli.main(['check', str(call), '--onset', '1', '--format', 'csv', '--out', str(out),
                         '--max-response-gap', limit]) == code
        assert json.loads((out / 'envelope.json').read_text())['process_exit_code'] == code
