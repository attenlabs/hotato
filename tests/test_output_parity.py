"""Regression cases for disagreements between reports of one recording."""
import json
import os
import random
import struct
import wave

import pytest

from hotato.cli import main


def recording(tmp_path, caller, agent, seconds, level=12000):
    randomizer = random.Random(42)
    frames = bytearray()
    for tick in range(seconds * 100):
        active = [any(lo <= tick / 100 < hi for lo, hi in side) for side in (caller, agent)]
        for _ in range(80):
            for speaking in active:
                n = int((2 * randomizer.random() - 1) * level) if speaking else 0
                frames.extend(struct.pack('<h', n))
    path = tmp_path / 'call.wav'
    with wave.open(str(path), 'wb') as w:
        w.setparams((2, 2, 8000, 0, 'NONE', ''))
        w.writeframes(frames)
    return str(path)


def test_csv_refusal_is_not_silent(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    path = recording(tmp_path, [(1, 3)], [(.2, .7), (1.6, 3.6)], 5)
    assert main(['check', path, '--format', 'csv', '--out', 'tables', '--fail-on', 'critical']) == 2
    out, err = capsys.readouterr()
    assert 'NOT SCORABLE' in err and 'not talking at the caller onset' in err
    assert '1 critical' in out
    assert json.loads((tmp_path / 'tables/envelope.json').read_text())['process_exit_code'] == 2


@pytest.mark.parametrize('surface', ['handoff', 'scan'])
def test_low_input_warning(tmp_path, monkeypatch, capsys, surface):
    monkeypatch.chdir(tmp_path)
    path = recording(tmp_path, [(1, 3)], [(.2, .7), (1.6, 3.6)], 5, level=500)
    if surface == 'handoff':
        assert main(['check', path, '--handoff', 'send.html']) == 0
        doc = json.loads((tmp_path / 'send.json').read_text())
        text = (tmp_path / 'send.html').read_text()
    else:
        assert main(['scan', '--stereo', path, '--out', 'all.json']) == 0
        doc = json.loads((tmp_path / 'all.json').read_text())
        text = capsys.readouterr().out
    assert 'signal level very low' in text
    assert 'signal level very low' in doc['input_warnings'][0]


def test_csv_passing_moment_does_not_hide_whole_call_failure(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    path = recording(tmp_path, [(1, 2), (4, 6)], [(.2, 1.3), (4.6, 6.5)], 8)
    assert main(['check', path, '--format', 'csv', '--out', 'tables', '--fail-on', 'critical']) == 1
    events = (tmp_path / 'tables/events.csv').read_text()
    assert 'The whole call has 1 critical' in events
    env = json.loads((tmp_path / 'tables/envelope.json').read_text())
    assert env['summary']['passed'] == 1
    assert env['whole_call']['summary']['critical'] == 1
    assert env['whole_call']['incidents']
    assert 'call.wav' not in json.dumps(env['whole_call'])
    assert env['process_exit_code'] == 1
    assert "report: " + os.path.join("tables", "events.csv") in capsys.readouterr().out


def test_csv_exit_field_is_the_exit_of_the_command(tmp_path, monkeypatch):
    # The first moment fails on its own; only an incident at the limit may fail the call.
    monkeypatch.chdir(tmp_path)
    path = recording(tmp_path, [(1, 2)], [(.2, 1.3)], 5)
    for level in ('critical', 'warning'):
        code = main(['check', path, '--format', 'csv', '--out', level, '--fail-on', level])
        assert json.loads((tmp_path / level / 'envelope.json').read_text())['process_exit_code'] == code
