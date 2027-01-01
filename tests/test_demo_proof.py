"""Saved proofs must identify the stand-in even without the original command."""
import json
import shlex
import sys
import xml.etree.ElementTree as ET
from unittest.mock import patch

import pytest

from hotato import badge, evidence_mode, pr_report, prove, replay
from hotato.demo_agent import demo_replay_target


def _prove(spec):
    # Identical measurements, even for different targets. No agent or file I/O.
    result = dict(kind='contract-verify', lane='replay', exit_code=0, count=1,
                  results=[dict(passed=True)])
    lane = dict(lane='contracts', mode='replay', verdict='pass', counts=dict(contracts=1, passed=1))
    with patch('hotato.replay_hosted.reserve_calls'), \
            patch.object(prove, '_deterministic_created_at', return_value='now'), \
            patch.object(prove, '_lane_contracts', return_value=lane):
        proof = prove.run_prove(contracts='contracts', replay=dict(target=replay.parse_target(spec)),
                                sink={'contracts': result})
    return json.loads(prove.serialize(proof)), result


@pytest.mark.parametrize('spec', ['demo', 'demo:fixed', 'demo:buggy', demo_replay_target()])
def test_standin_notice_survives_serialization(spec):
    saved, result = _prove(spec)
    first = prove.render_text(saved).splitlines()[0]
    assert "hotato's demo agent" in first and 'not yours' in first
    assert 'cmd:' in first
    notice = saved['replay_notice']
    assert notice and notice in first and result['replay_notice'] == notice
    assert saved['lanes'][0]['mode'] == 'replay'
    assert saved['overall'] == 'pass' and saved['exit_code'] == 0
    assert saved['content_id'] == prove.compute_content_id(saved)
    assert notice in pr_report.render_pr_report(result).splitlines()[1]
    for render in (prove.render_brief, prove.render_md):
        assert notice in render(saved).splitlines()[0]
    assert len(prove.render_brief(saved).splitlines()[0]) <= 80
    xml = ET.fromstring(prove.render_junit(saved))
    for tag in ('testsuite', 'testcase'):
        assert notice in xml.find('.//' + tag).get('name')
    for doc in (saved, result):
        assert notice in evidence_mode.sentence(evidence_mode.of(doc))
        assert notice in evidence_mode.headline(evidence_mode.of(doc))
        endpoint = badge.badge_json(doc)
        assert endpoint['color'] != 'green' and notice in endpoint['message']


def test_real_target_with_demo_in_argument_keeps_old_proof():
    cmd = 'cmd:' + shlex.join([sys.executable, 'agent.py', '-m', 'hotato.demo_agent'])
    proof, result = _prove(cmd)
    assert 'replay_notice' not in proof and 'replay_notice' not in result
    assert prove.render_text(proof).splitlines()[0] == 'PASS: pinned caller replayed against the agent.'
    assert badge.badge_json(proof)['label'] == 'voice tested'
