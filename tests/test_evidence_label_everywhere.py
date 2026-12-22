"""One ``evidence_mode`` (replay | frozen | none), read by every renderer.

A pass from a stored clip must say the agent was not run, on every surface a
reader can see it (prove text/brief/md/JUnit, contract verify text/JUnIt/step
summary/PR comment, the PR report, the Action's job summary, the README
badge). A replay result must carry none of that wording.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import sys

import pytest

from hotato import badge, cli
from hotato import contract as _contract
from hotato import evidence_mode as _em
from hotato import pr_report as _pr
from hotato import prove as _prove
from hotato import replay as _replay
from tests.test_contract_replay import FAKE_AGENT, _write_stereo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SPEC = importlib.util.spec_from_file_location(
    "_action_summary", os.path.join(ROOT, "ci", "action", "summary.py"))
_summary = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(_summary)

# What a stored-clip result must say, in whichever words the surface uses.
MARKER = re.compile(r"frozen clip|stored clip|agent not run|did not test", re.I)


@pytest.fixture(scope="module")
def passing(tmp_path_factory):
    """A pinned moment the stored clip passes: the agent yields at 2.2 s."""
    d = tmp_path_factory.mktemp("evidence")
    wav = _write_stereo(d / "ok.wav", [(2.0, 4.0)], [(0.3, 2.2)])
    out = d / "contracts"
    assert cli.main(["contract", "create", "--stereo", wav, "--id", "ok-001",
                     "--onset", "2.0", "--expect", "yield",
                     "--out", str(out)]) == 0
    return str(out)


def _opts(tmp_path):
    return {"target": _replay.parse_target(f"cmd:{sys.executable} {FAKE_AGENT} --fixed"),
            "out_dir": str(tmp_path / "r"), "seed": None, "frame_ms": 20,
            "pace": "lockstep", "timeout": 10.0}


@pytest.fixture(scope="module")
def results(passing, tmp_path_factory):
    tmp = tmp_path_factory.mktemp("replay")
    return {
        "frozen": {"proof": _prove.run_prove(contracts=passing),
                   "verify": _contract.verify_contracts(passing)},
        "replay": {"proof": _prove.run_prove(contracts=passing, replay=_opts(tmp)),
                   "verify": _contract.verify_contracts(passing, replay=_opts(tmp))},
    }


def _render_all(r):
    proof, verify = r["proof"], r["verify"]
    # the Action summary reads the contract-verify document
    summary_md, _ = _summary.render(verify, verify["exit_code"], {"reproduce": "x"})
    return {
        "prove text": _prove.render_text(proof),
        "prove brief": _prove.render_brief(proof),
        "prove md": _prove.render_md(proof),
        "prove junit": _prove.render_junit(proof),
        "verify text": _contract.render_verify_text(verify),
        "verify junit": _contract.render_verify_junit(verify),
        "verify step summary": _contract.render_verify_step_summary(verify),
        "verify pr comment": _contract.render_verify_pr_comment(verify),
        "pr report": _pr.render_pr_report(verify),
        "action job summary": summary_md,
        "badge": json.dumps(badge.badge_json(verify)),
        "badge from proof": json.dumps(badge.badge_json(proof)),
    }


SURFACES = ["prove text", "prove brief", "prove md", "prove junit", "verify text",
            "verify junit", "verify step summary", "verify pr comment",
            "pr report", "action job summary", "badge", "badge from proof"]


@pytest.mark.parametrize("surface", SURFACES)
def test_frozen_result_says_the_agent_was_not_run(results, surface):
    assert MARKER.search(_render_all(results["frozen"])[surface]), surface


@pytest.mark.parametrize("surface", SURFACES)
def test_replay_result_carries_no_stored_clip_wording(results, surface):
    assert not MARKER.search(_render_all(results["replay"])[surface]), surface


def test_both_documents_derive_the_same_mode(results):
    assert _em.of(results["frozen"]["proof"]) == _em.of(results["frozen"]["verify"]) == "frozen"
    assert _em.of(results["replay"]["proof"]) == _em.of(results["replay"]["verify"]) == "replay"
    assert results["frozen"]["verify"]["evidence_mode"] == "frozen"
    assert results["replay"]["verify"]["evidence_mode"] == "replay"


def test_action_summary_first_line_names_the_evidence(results):
    md, _ = _summary.render(results["frozen"]["verify"], 0, {})
    assert md.splitlines()[2] == "Evidence: stored clip re-scored; agent not run"
    md, _ = _summary.render(results["replay"]["verify"], 0, {})
    assert md.splitlines()[2] == "Evidence: pinned caller replayed against the agent"


def test_junit_names_and_property(results):
    frozen = _contract.render_verify_junit(results["frozen"]["verify"])
    assert 'name="hotato contracts (stored clips, agent not run)"' in frozen
    assert '<property name="hotato.evidence" value="frozen"/>' in frozen
    replay = _contract.render_verify_junit(results["replay"]["verify"])
    assert '<property name="hotato.evidence" value="replay"/>' in replay
    assert "stored clips" not in replay
    p = _prove.render_junit(results["frozen"]["proof"])
    assert 'value="frozen"' in p and "stored clips, agent not run" in p


def test_unknown_kinds_get_no_label():
    assert _em.of({"kind": "hotato.suite-run"}) is None
    assert _em.sentence(None) is None


@pytest.mark.parametrize('surface', ['prove text', 'prove brief', 'prove md', 'verify text',
                                     'verify step summary', 'verify pr comment', 'pr report',
                                     'action job summary'])
def test_frozen_success_headline_is_not_a_pass(results, surface):
    text = _render_all(results['frozen'])[surface]
    assert not re.search(r'\bPASS\b|Every case passed', text)
    assert 're-scored' in text.lower()


def test_frozen_html_is_neutral(results):
    html = _contract.render_verify_html(results['frozen']['verify'])
    assert 'PASSED' not in html and '>PASS<' not in html and '#3fb950' not in html
    assert 'agent' in html


def test_explicit_replay_wins_over_legacy_keys(results):
    verify = dict(results['frozen']['verify'], evidence_mode='replay', exit_code=1)
    verify['results'] = [dict(verify['results'][0], passed=False)]
    for render in (_contract.render_verify_text, _contract.render_verify_step_summary,
                   _contract.render_verify_html, _contract.render_verify_pr_comment, _pr.render_pr_report):
        text = render(verify)
        assert 'replayed' in text and not MARKER.search(text)


def test_refused_proof_is_not_a_rescore(tmp_path):
    proof = _prove.run_prove(contracts=str(tmp_path))
    for render in (_prove.render_text, _prove.render_md, _prove.render_brief):
        text = render(proof)
        assert 'nothing' in text.lower() and not MARKER.search(text)
    assert 'value="none"' in _prove.render_junit(proof)


def test_legacy_proof_junit(results):
    proof = dict(results['frozen']['proof'])
    lane = dict(proof['lanes'][0])
    lane.pop('mode')
    proof['lanes'] = [lane]
    assert 'value="frozen"' in _prove.render_junit(proof)


def test_empty_verify_is_not_a_pass_or_replay(results):
    v = dict(results['replay']['verify'], results=[], count=0, evidence_mode='none',
             summary={'passed': 0, 'failed': 0})
    md, status = _summary.render(v, 0, {})
    assert status == 'inconclusive'
    for text in (md, _contract.render_verify_html(v), _contract.render_verify_text(v),
                 _contract.render_verify_pr_comment(v), _contract.render_verify_step_summary(v),
                 _pr.render_pr_report(v)):
        assert 'nothing' in text.lower() and 'PASS' not in text and 'replayed' not in text


def test_no_explicit_contract_label_on_other_results():
    assert _em.of({'kind': 'hotato.test-run', 'evidence_mode': 'replay'}) is None


def test_release_notes_name_machine_changes():
    with open(os.path.join(ROOT, 'CHANGELOG.md'), encoding='utf-8') as f:
        notes = f.read().split('## [2.10.0]', 1)[1].split('\n## [', 1)[0]
    for field in ('evidence_mode', 'hotato.evidence', 'testsuite', 'fix', 'why', 'text'):
        assert field in notes


def test_notify_distinguishes_the_two_lanes(results):
    from hotato.notify import contract_verify_payload

    for mode in ('frozen', 'replay'):
        text = contract_verify_payload(results[mode]['verify'])['text']
        assert _em.LINE[mode] in text
        if mode == 'frozen':
            assert '1/1 within limits' in text and 'pass' not in text


def test_a_replay_that_never_recorded_is_not_a_test(passing, tmp_path):
    opts = _opts(tmp_path)
    opts['target'] = _replay.parse_target(f'cmd:{sys.executable} {FAKE_AGENT} --crash')
    sink = {}
    proof = _prove.run_prove(contracts=passing, replay=opts, sink=sink)
    verify = sink['contracts']
    assert verify['results'][0]['replay']['error']
    assert _em.of(proof) == _em.of(verify) == 'none'
    for name, text in _render_all({'proof': proof, 'verify': verify}).items():
        assert not re.search('voice tested|replayed against|stored clip|new recording scored', text, re.I), name
    assert 'replay failed' in _contract.render_verify_text(verify)
    assert badge.badge_json(proof)['color'] == badge.badge_json(verify)['color'] == 'red'


def test_proof_without_contracts_and_mock_suite_do_not_claim_voice_tested():
    for doc in ({'schema_version': 'hotato.proof.v1', 'lanes': [], 'exit_code': 0},
                {'kind': 'hotato.suite-run', 'agent_tested': False, 'exit_code': 0,
                 'counts': {'tests': 1, 'passed_tests': 1}}):
        out = badge.badge_json(doc)
        assert out['label'] != 'voice tested' and out['color'] != 'green'


def test_contract_bundle_artifacts_do_not_claim_a_live_test(passing):
    from pathlib import Path

    directory = next(Path(passing).glob('*.hotato'))
    junit = (directory / 'ci/junit.xml').read_text()
    assert 'agent not run' in junit and 'value="frozen"' in junit
    workflow = (directory / 'ci/github-action.yml').read_text()
    assert 'agent not run' in workflow and '--step-summary' in workflow
    card = (directory / 'evidence/card.svg').read_text()
    assert 'PASSED' not in card and 'stored clip' in card.lower()


def test_failed_rescore_carries_the_same_boundary(results):
    verify = dict(results['frozen']['verify'], exit_code=1, assertions_failed=1)
    text = _contract.render_verify_text(verify)
    assert _contract._STORED_EVIDENCE_CAVEAT in text
    assert 'These contracts pin known failures' not in text


def test_job_summary_handles_bad_count_without_claiming_pass(results):
    doc = dict(results['frozen']['verify'], count='?')
    md, status = _summary.render(doc, 0, {})
    assert status in ('error', 'inconclusive') or 'agent not run' in md


def test_summary_missing_reader_never_claims_pass(results, monkeypatch):
    monkeypatch.setattr(_summary, '_em', None)
    md, _ = _summary.render(results['frozen']['verify'], 0, {})
    assert 'PASS' not in md and 'evidence mode unavailable' in md.lower()
