"""The README badge says whether the agent was run: a stored clip that was
only re-scored is never green and never "voice tested"."""

from __future__ import annotations

from hotato import badge


def _proof(mode, passed=1, total=1):
    return {"schema_version": "hotato.proof.v1", "overall": "pass" if passed == total else "fail",
            "exit_code": 0 if passed == total else 1,
            "lanes": [{"lane": "contracts", "mode": mode,
                       "counts": {"contracts": total, "passed": passed}}]}


def test_frozen_pass_is_not_green_and_says_re_scored():
    out = badge.badge_json(_proof("frozen"))
    assert out["color"] != "green"
    assert out["label"] == "stored clip" and out["label"] != "voice tested"
    assert "re-scored" in out["message"] and out["message"] == "hotato 1/1 re-scored"
    assert out["schemaVersion"] == 1


def test_frozen_fail_stays_red():
    out = badge.badge_json(_proof("frozen", passed=0))
    assert out["color"] == "red" and out["label"] == "stored clip"


def test_replay_pass_is_green_voice_tested():
    assert badge.badge_json(_proof("replay", 12, 12)) == {
        "schemaVersion": 1, "label": "voice tested",
        "message": "hotato 12/12 pass", "color": "green"}


def test_no_contracts():
    doc = {"kind": "contract-verify", "count": 0, "results": [], "exit_code": 0,
           "summary": {"passed": 0, "failed": 0}}
    # nothing was checked: never a green pass
    out = badge.badge_json(doc)
    assert out == {"schemaVersion": 1, "label": "hotato",
                   "message": "no contracts", "color": "lightgrey"}


def test_verify_document_lane_decides():
    base = {"kind": "contract-verify", "count": 1, "exit_code": 0,
            "results": [{"passed": True}], "summary": {"passed": 1, "failed": 0}}
    assert badge.badge_json(base)["color"] == "lightgrey"
    assert badge.badge_json({**base, "lane": "replay"})["color"] == "green"
    assert badge.badge_json({**base, "evidence_mode": "frozen"})["label"] == "stored clip"

