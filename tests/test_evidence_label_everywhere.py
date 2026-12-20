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
