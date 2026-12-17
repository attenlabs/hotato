import datetime as dt
import json
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest

from hotato.cloud import simcases
from hotato.sim_test import SimError
from tests import test_live_replies as live
from tests.test_live_replies import check, message


def test_dropped_not_passed():
    out = simcases.CaseOutcome(metrics={'replies_incomplete': True},
                               verdicts=[{'verdict': 'pass'}])
    assert out.status == 'completed'


@pytest.mark.parametrize('text', [None, '', '  ', 123])
def test_missing_event(text):
    out, _, _ = live.LiveReplies().run_call([[(10, message('Hello')), (20, message(text))]])
    assert check(out)['verdict'] == 'unknown'


@pytest.mark.parametrize('role', ['system', 'tool', ' User '])
def test_not_an_agent(role):
    with pytest.raises(SimError):
        live.LiveReplies().run_call([[(10, message('Hello', role=role))]])


def test_future_tool():
    with pytest.raises(SimError):
        live.LiveReplies().run_call([[(10, message('Hello')), (20, {'kind': 'tool_result', 'name': 'pay', 'turn_index': 1})]])


def test_wrong_http_turn(monkeypatch):
    from hotato import chat_sim
    opener = Mock()
    response = SimpleNamespace(read=lambda: b'{"turn_index":1,"text":"Hello"}')
    from contextlib import nullcontext
    opener.open.return_value = nullcontext(response)
    monkeypatch.setattr('urllib.request.build_opener', lambda *args: opener)
    with pytest.raises(ValueError):
        chat_sim._post_turn('http://localhost', {'turn_index': 0}, 1)


def test_partial_compare():
    pytest.importorskip('fastapi')
    from hotato.cloud import repeats as r
    a = r.TestResult('a', 'A', [r.PASS, r.FAIL])
    b = r.TestResult('a', 'A', [r.PASS, r.UNSCORED])
    result = r.compare([a], [b])
    assert not result['passing'] and result['unscored']


@pytest.mark.parametrize('verdicts', [[{'verdict':'unknown'}], [{'verdict':'pass'}, {}]])
def test_unscored(verdicts):
    pytest.importorskip('fastapi')
    from hotato.cloud import repeats as r
    assert r.outcome_of_run({'verdicts': verdicts}) == r.UNSCORED


def test_precision():
    pytest.importorskip('fastapi')
    from hotato.cloud import dashboards as d
    start = dt.datetime(2026, 1, 1)
    cfg = dict(kind='single', stat='count', figure='reply_p50_s', limit=1.9999999, agent='')
    values = [2.0]
    c = d.cell(SimpleNamespace(values=lambda *args: (values, 1, 0)), cfg, start, start+dt.timedelta(days=1))
    link, count = d.calls_link('p', cfg, c)
    threshold = float(parse_qs(urlsplit(link).query)['metric_value'][0])
    assert sum(x > threshold for x in values) == count
    assert float(d._values(cfg)['limit']) == cfg['limit']


def test_duplicate_keys():
    from tests.test_console_checks import documents
    _, test, _ = documents()
    text = json.dumps(test).replace('"rubric":', '"rubric": [{"id":"lost"}], "rubric":')
    with pytest.raises(simcases.FormError, match='[Dd]uplicate'):
        simcases.parse_cases_text(text)


def test_metadata_turn():
    with pytest.raises(SimError):
        live.LiveReplies().run_call([[(10, message('Hello', metadata={'turn_index': 1}))]])


def test_missing_repeat():
    pytest.importorskip('fastapi')
    from hotato.cloud import repeats as r
    db = Mock()
    case = SimpleNamespace(case_id='t', id='c', name='T', repeats=2,
                           runs=[{'verdicts': [{'verdict': 'pass'}]}])
    db.scalars.side_effect = [[case], []]
    run = SimpleNamespace(id='r', agent_stack='testset')
    test, = r.tests_of_run(db, run)
    assert test.tally.unscored == 1
    assert test.tally.bucket != r.EVERY


def test_no_stored_verdict():
    pytest.importorskip('fastapi')
    from hotato.cloud import repeats as r
    db = Mock()
    case = SimpleNamespace(case_id='t', id='c', name='T', repeats=1, passed=1,
                           criteria=[], runs=[])
    db.scalars.side_effect = [[case], []]
    run = SimpleNamespace(id='r', agent_stack='testset')
    test, = r.tests_of_run(db, run)
    assert test.tally.unscored == 1


def test_hangup_stops_script():
    from tests.test_live_hangup import CLOSED, call
    agent, _ = call('Goodbye.', CLOSED)
    with pytest.raises(SimError):
        agent.send('Are you still there?')


def test_missing_agent_turn():
    out = simcases.CaseOutcome(metrics={'caller_turns': 2},
                               transcript=[{'role': 'agent', 'text': 'hello'}])
    assert check(out)['verdict'] == 'unknown'


def test_missing_script_reply():
    from hotato import chat_sim
    from hotato.simulate_pack import load_scenario
    agent = Mock()
    agent.send.return_value = SimpleNamespace(text=123, tool_calls=[])
    with pytest.raises(ValueError):
        chat_sim.drive_target(load_scenario('barge-in-missed'), 0, agent)


def test_hangup_never_sends_again():
    from tests.test_live_hangup import CLOSED, call
    agent, _ = call('Goodbye.', CLOSED)
    agent._session.send_text = Mock()
    with pytest.raises(SimError):
        agent.send('Another question')
    agent._session.send_text.assert_not_called()
