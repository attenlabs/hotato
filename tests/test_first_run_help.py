"""The next step after a first check should work as printed."""
import json
import re
from pathlib import Path

from ._cli import run_cli
from .test_readme_pytest_snippet import _run

GUIDE = Path(__file__).resolve().parents[1] / "docs" / "GETTING-STARTED.md"


def test_mistyped_check_option_points_to_the_right_help():
    rc, out, err = run_cli(["check", "--demo", "--platfrom", "vapi"])
    assert rc == 2 and not out
    assert "--platfrom" in err and "hotato check --help" in err
    rc, out, _ = run_cli(["check", "--help"])
    assert rc == 0 and "--platform" in out


def test_mistyped_check_option_keeps_json_error():
    rc, out, err = run_cli(["check", "--demo", "--breif", "--format", "json"])
    assert rc == 2 and not err
    error = json.loads(out)
    assert error["error_code"] == "usage_error" and "--breif" in error["message"]
    assert "--help" not in error["message"]


def test_empty_recording_folder_offers_the_bundled_call(tmp_path):
    for command in ("check", "scan"):
        rc, out, err = run_cli([command, str(tmp_path)])
        assert rc == 2 and not out
        assert "no call recordings" in err and "*.wav" in err
        assert "hotato check --demo" in err


def test_guide_demo_transcript_matches_stdout(tmp_path):
    guide = GUIDE.read_text(encoding="utf-8")
    transcript = re.search(r"```console\n(.*?)```", guide, re.S)[1]
    result = _run(["check", "--demo", "--platform", "vapi"], tmp_path)
    assert result.returncode == 0
    assert result.stdout.replace("\\", "/").startswith(transcript)


def test_dead_air_does_not_claim_an_unrecorded_reply():
    from hotato.scan import candidate_plain_english

    gap = {"kind": "long_response_gap", "durations": {"gap_sec": 5.81},
           "agent_reaction": {"next_agent_onset_sec": None}}
    text = candidate_plain_english(gap)
    assert "5.81 s" in text and "no reply" in text and "responded" not in text
    gap["agent_reaction"]["next_agent_onset_sec"] = 7.96
    assert "5.81 s of dead air before the agent responded" in candidate_plain_english(gap)
