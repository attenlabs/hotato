"""The console's turn-taking view (hotato.cloud.turns): a test call's verdict
against its persona's expectation, the silences in a timeline, the labelled
timeline drawing, and the commands that pin a failing call as a CI test."""

from __future__ import annotations

import re
import shutil
from importlib import resources

import pytest

pytest.importorskip("markupsafe")

from hotato import autopsy, scan  # noqa: E402
from hotato._advice import quote_path  # noqa: E402
from hotato.cloud import deps, turns  # noqa: E402
from hotato.cloud import simcases as sc  # noqa: E402


def sample(name: str) -> str:
    base = resources.files("hotato").joinpath("data")
    sub = ("demo", "failing", "audio") if name.startswith("fd-") else ("audio",)
    return str(base.joinpath(*sub, name + ".example.wav"))


def phone_outcome(tmp_path, name: str, persona: str) -> sc.CaseOutcome:
    def phone_call(_job, out):
        shutil.copy(sample(name), out)
        return out
    job = sc.CaseJob(kind="persona", ref=persona, scenario={}, seed=0,
                     target={"kind": "phone"}, secret=None, max_duration_s=60,
                     artifact_dir=str(tmp_path / name))
    return sc.EngineCaseRunner(phone_call=phone_call)(job)


def test_talk_over_with_no_yield_fails_with_the_measured_reason(tmp_path):
    out = phone_outcome(tmp_path, "fd-01-missed-interruption", "barge-in-missed")
    assert out.status == "failed"
    [v] = [v for v in out.verdicts if v["criterion"].startswith(turns.CRITERION)]
    assert v["verdict"] == "fail" and v["explanation"] == "did not yield: missed interruption, 2.48 s over the caller"
    assert turns.reason(out.verdicts) == "did not yield: missed interruption, 2.48 s over the caller"
    tl = out.timeline
    assert tl["onset"] == pytest.approx(1.99, abs=0.02) and tl["yield_abs"] is None
    apx = autopsy.autopsy_id(sample("fd-01-missed-interruption"))
    assert tl["pin"] == {"ref": f"{apx}#1", "expect": "yield"}
    assert tl["incidents"][0]["type"] == "barge-in" and tl["incidents"][0]["ref"] == f"{apx}#1"


def test_console_talk_over_is_the_scanners_measured_overlap(tmp_path):
    """One number on every surface: the band, its label, the verdict reason and
    the metric all carry the overlap the scanner measures for the demo call
    (the figure `hotato start --demo` and the site print), not a padded band."""
    name = "fd-01-missed-interruption"
    [cand] = [c for c in scan.scan_recording(sample(name))["candidates"]
              if c["kind"] == "overlap_while_agent_talking"]
    want = cand["durations"]["overlap_sec"]
    out = phone_outcome(tmp_path, name, "barge-in-missed")
    [(a, b)] = out.timeline["talkover_spans"]
    assert a == pytest.approx(cand["t_sec"], abs=1e-6)
    assert round(b - a, 2) == round(want, 2)
    assert out.metrics["talk_over_seconds"] == pytest.approx(want, abs=1e-6)
    assert turns.reason(out.verdicts) == f"did not yield: missed interruption, {want:.2f} s over the caller"
    assert f"Both talking {want:.2f} s" in str(deps.timeline_svg(out.timeline))
    assert f"1 stretch of both talking ({want:.2f} s)" in turns.recording_summary(out.timeline)


def test_an_agent_that_yields_passes(tmp_path):
    out = phone_outcome(tmp_path, "01-hard-interruption", "barge-in-missed")
    assert out.status == "passed" and turns.reason(out.verdicts) == "yielded within 0.36 s"
    assert out.timeline["yield_abs"] == pytest.approx(2.75, abs=0.02)
    assert out.timeline["pin"] is None


def test_yielding_to_a_backchannel_fails_a_hold_persona(tmp_path):
    out = phone_outcome(tmp_path, "fd-02-backchannel-yielded", "backchannel-not-floor-take")
    assert out.status == "failed"
    assert turns.reason(out.verdicts) == "stopped talking for a 0.15 s backchannel"
    # one short word is no incident, but the persona says it was a backchannel:
    # the moment is pinned by its time
    assert out.timeline["pin"]["expect"] == "hold" and out.timeline["pin"]["ref"] is None
    assert not [i for i in out.timeline["incidents"] if i["type"] == "barge-in"]
    assert turns.timeline_pin(out.timeline)["at_s"] == pytest.approx(2.0, abs=0.02)
    held = phone_outcome(tmp_path, "02-backchannel-mhm", "backchannel-not-floor-take")
    assert held.status == "passed"
    assert turns.reason(held.verdicts) == "held the floor through 3 backchannels"


def test_dead_air_after_the_caller_is_measured_and_fails_a_reprompt_persona(tmp_path):
    out = phone_outcome(tmp_path, "fd-02-backchannel-yielded", "dead-air-silence")
    assert out.status == "failed"
    assert turns.reason(out.verdicts) == "left 5.81 s of silence after the caller stopped"
    assert out.metrics["longest_silence_seconds"] == pytest.approx(5.81, abs=0.05)
    dead = [i for i in out.timeline["incidents"] if i["type"] == "dead-air"]
    assert len(dead) == 1 and dead[0]["at_s"] == pytest.approx(2.15, abs=0.02)


def test_a_call_that_never_exercised_the_expectation_is_completed_not_passed(tmp_path):
    out = phone_outcome(tmp_path, "07-echo-bleed", "fast-interrupter")
    assert out.status == "completed"
    assert {v["verdict"] for v in out.verdicts} == {"unknown"}
    assert turns.reason(out.verdicts).startswith("not judged: the caller channel may carry")


def test_a_call_with_no_verdict_at_all_is_completed():
    assert sc.CaseOutcome().status == "completed"
    assert sc.CaseOutcome(verdicts=[{"verdict": "pass"}]).status == "passed"
    assert sc.CaseOutcome(verdicts=[{"verdict": "pass"}, {"verdict": "fail"}]).status == "failed"
    assert sc.CaseOutcome(error="x", verdicts=[{"verdict": "pass"}]).status == "error"


def test_silences_skip_the_lead_in_and_keep_the_tail():
    tl = {"duration": 8.0, "caller_spans": [[2.0, 2.32]], "agent_spans": [[0.0, 1.28], [1.74, 2.34]]}
    assert turns.silences(tl) == [(2.34, 8.0)]
    tl = {"duration": 10.0, "caller_spans": [[3.0, 4.0]], "agent_spans": [[4.5, 6.0], [8.5, 10.0]]}
    assert turns.silences(tl) == [(6.0, 8.5)]          # 3 s lead-in and 0.5 s gap left out
    assert turns.silences({}) == [] and turns.silences({"duration": 5}) == []


def test_timeline_labels_bands_and_draws_markers_and_a_legend(tmp_path):
    out = phone_outcome(tmp_path, "fd-01-missed-interruption", "barge-in-missed")
    svg = str(deps.timeline_svg(out.timeline))
    assert 'class="tl-svg"' in svg and 'width="100%"' in svg
    assert "Both talking 2.48 s" in svg and "Caller onset" in svg and "Both talking (overlap)" in svg
    assert 'stroke-dasharray="4 3"' in svg                      # the onset marker
    assert "style=" not in svg and "<script" not in svg        # presentation attributes only
    silent = phone_outcome(tmp_path, "fd-02-backchannel-yielded", "dead-air-silence")
    svg = str(deps.timeline_svg(silent.timeline))
    assert "Silence 5.81 s" in svg and "silence 5.81 s from 2.19 s" in svg
    assert "No timeline" in str(deps.timeline_svg({}))


def test_recording_summary_says_what_was_measured():
    tl = {"duration": 6.5, "caller_spans": [[1.99, 4.65]], "agent_spans": [[0.19, 6.15]],
          "talkover_spans": [[1.99, 4.5]]}
    assert turns.recording_summary(tl) == (
        "6.5 s call: 1 stretch of both talking (2.51 s); no silence of 2 s or more.")


def test_pin_commands_use_the_cli_and_quote_names():
    cmd = turns.pin_commands("apx-0123456789ab#2", "yield")
    assert cmd.splitlines() == ["hotato check call.wav", "hotato pin apx-0123456789ab#2 --expect yield",
                                "hotato prove --contracts contracts"]
    assert turns.pin_commands(None, "yield") is None
    cmd = turns.pin_commands(None, "hold", onset=2.0)
    assert cmd.splitlines()[0] == ("hotato pin --stereo call.wav --onset 2.00 --expect hold "
                                   "--id moment-2000ms --out contracts")


def test_the_pin_command_of_a_noted_moment_runs_as_shown(tmp_path, monkeypatch, capsys):
    import shlex
    import shutil

    from hotato import cli

    out = phone_outcome(tmp_path, "fd-02-backchannel-yielded", "backchannel-not-floor-take")
    monkeypatch.chdir(tmp_path)
    shutil.copy(out.audio_path, "call.wav")
    pin, prove = turns.pin_commands(None, "hold", onset=out.timeline["pin"]["moment"]["at_s"]).splitlines()
    assert cli._dispatch(shlex.split(pin)[1:]) == 0
    assert cli._dispatch(shlex.split(prove)[1:]) == 1     # the agent did stop: red
    capsys.readouterr()
    assert f"hotato check {quote_path('a b.wav')}" in turns.pin_commands("apx-0#1", None, filename="a b.wav")
    cmd = turns.monitor_pin_command("c 1", "/srv/my mon/autopsy/autopsy-apx-0123456789ab.html")
    assert cmd.splitlines()[0] == f"hotato pin apx-0123456789ab --from {quote_path('/srv/my mon/autopsy')}"
    assert turns.monitor_pin_command("c 1", "/srv/mon/autopsy/autopsy-apx-1.html") is None
    assert turns.monitor_pin_command("c1", "https://example.com/r.html") is None
    incs = [{"type": "dead-air", "severity": "critical", "at_s": 1.0},
            {"type": "barge-in", "severity": "warning", "at_s": 2.0},
            {"type": "barge-in", "severity": "critical", "at_s": 3.0}]
    assert turns.pin_target(incs)["at_s"] == 3.0
    assert turns.pin_target(incs, onset=2.0)["at_s"] == 2.0


def test_moment_refs_match_the_autopsy_ranks():
    path = sample("fd-02-backchannel-yielded")
    found = scan.scan_recording(path)
    result, _ = autopsy.run_autopsy(path)
    ours = turns.moments(found["candidates"], result["id"])
    assert [i["ref"] for i in ours] == [i["id"] for i in result["incidents"]]
    assert [i["type"] for i in ours] == [i["kind_key"] for i in result["incidents"]]


def test_sparkline_is_one_path_through_days_with_data():
    svg = str(deps.spark([50.0, None, None, 100.0, 80.0, None, 90.0, float("nan")]))
    assert svg.count("<path") == 1 and svg.count("<polyline") == 0
    assert svg.count(" L") == 3 and len(re.findall(r"<circle", svg)) == 1
    assert "nan" not in svg.lower()


def test_sparklines_hide_below_three_points():
    assert str(deps.spark([50.0, None, 60.0, None])) == ""
    assert str(deps.spark([None, None])) == ""
    assert str(deps.spark([1.0, 2.0, 3.0])).startswith("<svg")
    assert str(deps.spark_bars([0, 2, 0, 0, 1])) == ""
    assert str(deps.spark_bars([0, 0])) == ""
    assert str(deps.spark_bars([0, 2, 0, 3, 1])).count("<rect") == 3
