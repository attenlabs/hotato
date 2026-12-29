"""Contracts proof wording, independent of audio and agent processes."""

import json
import unittest
from unittest.mock import patch
from xml.etree import ElementTree

from hotato import contract, prove


def _row(expect="yield", passed=False, talk=0.06, yielded=True, **extra):
    return dict(id="PRIVATE", dir="/PRIVATE", expect=expect, passed=passed,
                scorable=True, verdict_eligible=True,
                measurement=dict(did_yield=yielded, talk_over_sec=talk,
                                 seconds_to_yield=talk if yielded else None), **extra)


def _proof(*rows, replay=True, assertions_failed=0):
    # As verify_contracts counts: a changed contract fails whatever its timing says.
    failed = sum(not r["passed"] or r.get("authenticity") == "tampered" for r in rows)
    tampered = sum(r.get("authenticity") == "tampered" for r in rows)
    result = dict(kind="contract-verify", lane="replay" if replay else "frozen",
                  count=len(rows), results=list(rows), tampered=tampered,
                  refused=sum(not r.get("verdict_eligible", True) for r in rows),
                  summary=dict(passed=len(rows) - failed, failed=failed),
                  assertions_failed=assertions_failed,
                  exit_code=int(bool(assertions_failed or failed)))
    with patch.object(contract, "verify_contracts", return_value=result):
        lane = prove._lane_contracts("contracts", {} if replay else None)
    return dict(schema_version=prove.SCHEMA_VERSION, name="proof", lanes=[lane],
                overall=lane["verdict"], exit_code=result["exit_code"],
                claim_scope="test_suite", evidence_authority="measured",
                created_at="", content_id="", hotato_version="test")


class ProofReasons(unittest.TestCase):
    def check_reason(self, proof, reason, junit=True):
        lane = proof["lanes"][0]
        self.assertEqual(lane["verdict"], "fail")
        self.assertNotIn("PRIVATE", json.dumps(proof))
        self.assertEqual(prove._replay_line(lane), reason)
        for render in (prove.render_text, prove.render_md):
            self.assertEqual(render(proof).count(reason), 1)
        lines = prove.render_brief(proof).splitlines()
        self.assertTrue(all(len(line) <= 80 for line in lines))
        self.assertEqual(" ".join(line.strip() for line in lines[1:]), reason)
        failure = ElementTree.fromstring(prove.render_junit(proof)).find(".//failure")
        if junit:
            self.assertIn(reason.removeprefix("Pinned call: "), failure.get("message"))

    def test_hold(self):
        proof = _proof(_row("hold"))
        self.assertEqual(proof["lanes"][0]["measurement"], _row()["measurement"])
        self.check_reason(proof, "Pinned call: expected hold (keep talking); "
                          "agent yielded after 0.06s; talk-over 0.06s")

    def test_hold_with_an_agent_that_was_silent(self):
        self.check_reason(_proof(_row("hold", talk=0.0)),
                          "Pinned call: expected hold (keep talking); "
                          "agent not talking at the saved caller time")

    def test_pass_and_single_yield_unchanged(self):
        for row, expected in [(_row("hold", True, yielded=False), "did not yield"),
                              (_row(passed=True), "yielded after 0.06s"),
                              (_row(talk=0.06), "yielded after 0.06s")]:
            lane = _proof(row)["lanes"][0]
            self.assertNotIn("failed_because", lane)
            self.assertEqual(prove._replay_line(lane),
                             f"Pinned call: agent {expected}; talk-over 0.06s")

    def test_worst_failed_measurement_only(self):
        rows = [_row("hold"), _row(talk=1.2, yielded=False), _row(passed=True, talk=2)]
        for batch in (rows, rows[::-1]):
            self.check_reason(_proof(*batch),
                              "2 of 3 failed; one of them: agent did not yield; talk-over 1.20s")

    def test_tied_talk_over_uses_longer_wait(self):
        # Compact result rows like test_notify's, without optional flags.
        late = dict(expect="yield", passed=False, measurement=dict(
            did_yield=True, seconds_to_yield=1.8, talk_over_sec=0.06))
        self.check_reason(_proof(_row("hold"), late),
                          "2 of 2 failed; one of them: agent yielded after 1.80s; talk-over 0.06s")

    def test_resumed_overlap_still_reports_the_longest(self):
        a, b = _row(), _row()
        a["measurement"]["resumed_overlap_sec"] = 1.1
        b["measurement"]["resumed_overlap_sec"] = 1.3
        self.check_reason(_proof(a, b, _row(talk=2)),
                          "3 of 3 failed; one of them: agent stopped, then talked over the caller "
                          "again for 1.30s (limit 0.815s)")

    def test_changed_contracts_are_counted_apart(self):
        bad = _row(authenticity="tampered", authenticity_reason="PRIVATE")
        bad["measurement"] = {}
        self.check_reason(_proof(bad), "contract changed after pinning (tampered)")
        self.check_reason(_proof(bad, _row(passed=True)),
                          "1 of 2 failed; 1 changed after pinning (tampered)")
        timing_passed = _row(passed=True, authenticity="tampered")
        self.check_reason(_proof(timing_passed, _row(talk=2, yielded=False), _row(passed=True)),
                          "2 of 3 failed; 1 changed after pinning (tampered); "
                          "one other: agent did not yield; talk-over 2.00s")

    def test_a_changed_call_that_was_not_judged_gives_no_wrong_count(self):
        both = _row(authenticity="tampered", signal_issue="same signal")
        self.check_reason(_proof(both, _row(talk=2, yielded=False)),
                          "1 changed after pinning (tampered); one other: "
                          "agent did not yield; talk-over 2.00s. "
                          "Replay not judged: same signal", junit=False)

    def test_a_call_that_was_not_judged_stays_named(self):
        proof = _proof(_row(signal_issue="same signal", talk=9), _row("hold"))
        self.assertEqual(proof["lanes"][0]["counts"]["not_judged"], 1)
        self.check_reason(proof, "1 of 2 failed: expected hold (keep talking); "
                          "agent yielded after 0.06s; talk-over 0.06s. "
                          "Replay not judged: same signal", junit=False)

    def test_no_usable_timing(self):
        bad = _row(replay={"error": "the agent process PRIVATE"})
        bad.update(scorable=False, measurement={})
        self.check_reason(_proof(bad, _row(passed=True)),
                          "1 of 2 failed: replay failed: agent process stopped early; check its stderr")
        refused = _row(verdict_ineligible_reason="PRIVATE")
        refused.update(verdict_eligible=False, measurement={})
        self.check_reason(_proof(refused, _row(passed=True)),
                          "1 of 2 failed: channel mapping unconfirmed (refused)")
        self.check_reason(_proof(refused, bad, _row(talk=2, yielded=False)),
                          "3 of 3 failed; one of them: agent did not yield; talk-over 2.00s")

    def test_assertions_are_named_beside_the_timing(self):
        good = _row(passed=True)
        self.check_reason(_proof(good, good, assertions_failed=1),
                          "Embedded assertions failed in 1 of 2")
        self.check_reason(_proof(good, _row(talk=2, yielded=False), assertions_failed=1),
                          "1 of 2 failed: agent did not yield; talk-over 2.00s. "
                          "Embedded assertions failed in 1 of 2")
