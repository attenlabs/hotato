"""``hotato check --platform``: one "change this" line per incident and
platform, from confirmed settings only, with from/to values when the live
config is read (fixture configs here; no network)."""

import json
import os
from importlib import resources

import pytest

from hotato import cli, fixline

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "fixline")


def _fixture(name):
    with open(os.path.join(FIXTURES, name)) as f:
        return json.load(f)


# One incident per fix kind, shaped as hotato.autopsy builds them.
INCIDENTS = {
    "talk-over": {"kind_key": "talk-over", "scan_kind": "agent_start_during_caller",
                  "measurements": {"overlap_sec": 1.02}},
    "barge-in": {"kind_key": "barge-in", "scan_kind": "overlap_while_agent_talking",
                 "measurements": {"overlap_sec": 2.48},
                 "agent_reaction": {"went_silent_within_search": False,
                                    "after_sec": None}},
    "barge-in-late": {"kind_key": "barge-in", "scan_kind": "overlap_while_agent_talking",
                      "measurements": {"overlap_sec": 1.4},
                      "agent_reaction": {"went_silent_within_search": True,
                                         "after_sec": 1.4}},
    "stopped-for-backchannel": {
        "kind_key": "barge-in", "scan_kind": "overlap_while_agent_talking",
        "measurements": {"overlap_sec": 0.31},
        "agent_reaction": {"went_silent_within_search": True, "after_sec": 0.3}},
    "dead-air": {"kind_key": "dead-air", "scan_kind": "long_response_gap",
                 "measurements": {"gap_sec": 6.2}},
    "dead-air-silence": {"kind_key": "dead-air", "scan_kind": "agent_stop_no_caller",
                         "measurements": {"trailing_silence_sec": 7.0}},
    "latency-spike": {"kind_key": "latency-spike", "scan_kind": "long_response_gap",
                      "measurements": {"gap_sec": 3.1}},
    "echo-suspected": {"kind_key": "echo-suspected",
                       "scan_kind": "echo_correlated_activity", "measurements": {}},
}

# (incident, platform) -> (setting, direction, suggested) with no live config:
# the documented default moved one step.
EXPECTED_DEFAULT = {
    ("talk-over", "vapi"): ("startSpeakingPlan.waitSeconds", "raise", 0.6),
    ("talk-over", "retell"): ("responsiveness", "lower", 0.9),
    ("talk-over", "livekit"): ("turn_handling.endpointing.min_delay", "raise", 0.6),
    ("talk-over", "pipecat"): ("SpeechTimeoutUserTurnStopStrategy.user_speech_timeout", "raise", 0.7),
    ("barge-in", "vapi"): ("stopSpeakingPlan.voiceSeconds", "lower", 0.1),
    ("barge-in", "retell"): ("interruption_sensitivity", "raise", 1),
    ("barge-in", "livekit"): ("turn_handling.interruption.min_duration", "lower", 0.4),
    ("barge-in", "pipecat"): ("VADParams.start_secs", "lower", 0.1),
    ("barge-in-late", "vapi"): ("stopSpeakingPlan.voiceSeconds", "lower", 0.1),
    ("barge-in-late", "retell"): ("interruption_sensitivity", "raise", 1),
    ("barge-in-late", "livekit"): ("turn_handling.interruption.min_duration", "lower", 0.4),
    ("barge-in-late", "pipecat"): ("VADParams.start_secs", "lower", 0.1),
    ("stopped-for-backchannel", "vapi"): ("stopSpeakingPlan.voiceSeconds", "raise", 0.3),
    ("stopped-for-backchannel", "retell"): ("interruption_sensitivity", "lower", 0.9),
    ("stopped-for-backchannel", "livekit"): ("turn_handling.interruption.min_duration", "raise", 0.6),
    ("stopped-for-backchannel", "pipecat"): ("VADParams.start_secs", "raise", 0.3),
    ("dead-air", "livekit"): ("turn_handling.endpointing.max_delay", "lower", 2.5),
    ("dead-air", "pipecat"): ("LLMUserAggregatorParams.user_turn_stop_timeout", "lower", 4.0),
    ("dead-air-silence", "retell"): ("reminder_trigger_ms", "lower", 8000),
    ("latency-spike", "vapi"): ("startSpeakingPlan.transcriptionEndpointingPlan.onNoPunctuationSeconds", "lower", 1.2),
    ("latency-spike", "retell"): ("enable_dynamic_responsiveness", "set", True),
    ("latency-spike", "livekit"): ("turn_handling.endpointing.min_delay", "lower", 0.4),
    ("latency-spike", "pipecat"): ("SpeechTimeoutUserTurnStopStrategy.user_speech_timeout", "lower", 0.5),
    ("echo-suspected", "vapi"): ("backgroundSpeechDenoisingPlan.smartDenoisingPlan.enabled", "set", True),
    ("echo-suspected", "retell"): ("denoising_mode", "set", "noise-and-background-speech-cancellation"),
}

# Kinds a platform documents no confirmed setting for: no line at all.
NO_LINE = {("dead-air-silence", "vapi"), ("dead-air-silence", "livekit"),
           ("dead-air-silence", "pipecat"), ("echo-suspected", "livekit"),
           ("echo-suspected", "pipecat")}

DOCS = {
    "vapi": "https://docs.vapi.ai/",
    "retell": "https://docs.retellai.com/",
    "livekit": "https://docs.livekit.io/",
    "pipecat": "https://docs.pipecat.ai/",
}


@pytest.mark.parametrize("name", sorted(INCIDENTS))
@pytest.mark.parametrize("platform", fixline.PLATFORMS)
def test_every_kind_and_platform_without_live_config(name, platform):
    f = fixline.fix_for(INCIDENTS[name], platform)
    key = (name, platform)
    if key in NO_LINE:
        assert f is None
        return
    if name == "dead-air" and platform in ("vapi", "retell"):
        # A wait after the caller finished is pipeline time: the line says
        # so instead of naming a setting that does not exist.
        assert f["setting"] is None
        assert "6.20 s" in f["why"] and "rather than a turn setting" in f["why"]
        assert f["text"].startswith(f"first setting to check ({platform}): no setting; ")
        return
    setting, direction, suggested = EXPECTED_DEFAULT[key]
    assert f["platform"] == platform
    assert f["setting"] == setting
    assert f["direction"] == direction
    assert f["suggested"] == pytest.approx(suggested) if not isinstance(
        suggested, (bool, str)) else f["suggested"] == suggested
    assert f["current"] is None and f["current_source"] is None
    assert f["doc"].startswith(DOCS[platform])
    # one line, one statement, the measured number in the reason
    assert "\n" not in f["text"]
    assert f["text"].startswith(f"first setting to check ({platform}): ")
    assert setting in f["text"]
    assert "from " not in f["text"].split(";")[0]


def test_reasons_carry_the_measured_numbers():
    why = {n: fixline.fix_for(i, "livekit" if n == "dead-air" else "vapi")
           for n, i in INCIDENTS.items()
           if n not in ("dead-air-silence", "echo-suspected")}
    assert "1.02 s of overlap" in why["talk-over"]["why"]
    assert "2.48 s without stopping" in why["barge-in"]["why"]
    assert "1.40 s before stopping" in why["barge-in-late"]["why"]
    assert "0.30 s into a 0.31 s" in why["stopped-for-backchannel"]["why"]
    assert "3.10 s" in why["latency-spike"]["why"]
    assert "6.20 s" in why["dead-air"]["why"]
    silence = fixline.fix_for(INCIDENTS["dead-air-silence"], "retell")
    assert "7.00 s" in silence["why"]


def test_kind_routing_follows_the_scan_kind_not_the_label():
    assert fixline.fix_kind(INCIDENTS["talk-over"]) == "talk-over"
    assert fixline.fix_kind(INCIDENTS["barge-in"]) == "barge-in"
    assert fixline.fix_kind(INCIDENTS["barge-in-late"]) == "barge-in"
    assert fixline.fix_kind(INCIDENTS["stopped-for-backchannel"]) == "stopped-for-backchannel"
    assert fixline.fix_kind(INCIDENTS["latency-spike"]) == "latency-spike"
    assert fixline.fix_kind(INCIDENTS["dead-air"]) == "dead-air"
    # a mono silence finding: who owed the turn is not measured
    assert fixline.fix_kind({"kind_key": "dead-air",
                             "measurements": {"silence_sec": 6}}) is None
    silence = fixline.fix_for(INCIDENTS["dead-air-silence"], "retell")
    assert silence["kind"] == "dead-air"


def _live(platform):
    name = "vapi-assistant.json" if platform == "vapi" else "retell-agent.json"
    return {platform: {"config": _fixture(name), "source": "live",
                       "target": "fixture"}}


def test_vapi_live_config_gives_from_and_to():
    f = fixline.fixes_for(INCIDENTS["talk-over"], ["vapi"], _live("vapi"))[0]
    assert (f["current"], f["suggested"]) == (0.6, pytest.approx(0.8))
    assert f["current_source"] == "live"
    assert "raise startSpeakingPlan.waitSeconds from 0.6 to 0.8 s" in f["text"]
    f = fixline.fixes_for(INCIDENTS["barge-in"], ["vapi"], _live("vapi"))[0]
    assert "from 0.3 to 0.2 s" in f["text"]
    f = fixline.fixes_for(INCIDENTS["latency-spike"], ["vapi"], _live("vapi"))[0]
    assert "onNoPunctuationSeconds from 2.1 to 1.8 s" in f["text"]


def test_vapi_live_field_absent_reads_as_the_documented_default():
    cfg = {"vapi": {"config": {"stopSpeakingPlan": {}}, "source": "live"}}
    f = fixline.fixes_for(INCIDENTS["barge-in"], ["vapi"], cfg)[0]
    assert f["current"] == 0.2 and f["current_source"] == "default"
    assert "from 0.2 (default) to 0.1 s" in f["text"]


def test_vapi_num_words_set_moves_num_words_instead():
    cfg = {"vapi": {"config": {"stopSpeakingPlan": {"numWords": 2}},
                    "source": "live"}}
    f = fixline.fixes_for(INCIDENTS["barge-in"], ["vapi"], cfg)[0]
    assert f["setting"] == "stopSpeakingPlan.numWords"
    assert "lower stopSpeakingPlan.numWords from 2 to 1" in f["text"]
    f = fixline.fixes_for(INCIDENTS["stopped-for-backchannel"], ["vapi"], cfg)[0]
    assert "raise stopSpeakingPlan.numWords from 2 to 3" in f["text"]


def test_retell_live_config_gives_from_and_to():
    live = _live("retell")
    f = fixline.fixes_for(INCIDENTS["barge-in"], ["retell"], live)[0]
    assert "raise interruption_sensitivity from 0.6 to 0.7" in f["text"]
    f = fixline.fixes_for(INCIDENTS["talk-over"], ["retell"], live)[0]
    assert "lower responsiveness from 0.8 to 0.7" in f["text"]
    # responsiveness under 1: raise it before anything else
    f = fixline.fixes_for(INCIDENTS["latency-spike"], ["retell"], live)[0]
    assert "raise responsiveness from 0.8 to 0.9" in f["text"]
    # reminders switched off: switch them on first
    f = fixline.fixes_for(INCIDENTS["dead-air-silence"], ["retell"], live)[0]
    assert "raise reminder_max_count from 0 to 1" in f["text"]
    f = fixline.fixes_for(INCIDENTS["echo-suspected"], ["retell"], live)[0]
    assert ('set denoising_mode from "noise-cancellation" to '
            '"noise-and-background-speech-cancellation"') in f["text"]


def test_a_live_value_finer_than_the_step_is_shown_in_full():
    cfg = {"vapi": {"config": {"stopSpeakingPlan": {"voiceSeconds": 0.25}},
                    "source": "live"}}
    f = fixline.fixes_for(INCIDENTS["barge-in"], ["vapi"], cfg)[0]
    assert "from 0.25 to 0.15 s" in f["text"]


def test_retell_at_its_maximum_says_no_setting_moves_it():
    cfg = {"retell": {"config": {"interruption_sensitivity": 1}, "source": "live"}}
    f = fixline.fixes_for(INCIDENTS["barge-in"], ["retell"], cfg)[0]
    assert f["at_limit"] is True and f["suggested"] is None
    assert "already 1.0, its maximum" in f["text"]


def test_resolve_platforms():
    assert fixline.resolve_platforms(["vapi,retell", "vapi"], None, None) == ["vapi", "retell"]
    assert fixline.resolve_platforms(None, "retell", None) == ["retell"]
    assert fixline.resolve_platforms(None, None, "pipecat") == ["pipecat"]
    assert fixline.resolve_platforms(None, None, "twilio") == []
    assert fixline.resolve_platforms(None, None, None) == []
    with pytest.raises(ValueError):
        fixline.resolve_platforms(["bland"], None, None)


def _fake_fetch(pages):
    calls = []

    def fetch(url, api_key):
        calls.append((url, api_key))
        return pages[url]
    return fetch, calls


def test_read_live_vapi_merges_call_overrides_with_gets_only():
    fetch, calls = _fake_fetch({
        "https://api.vapi.ai/call/call_fixture": _fixture("vapi-call.json"),
        "https://api.vapi.ai/assistant/asst_fixture": _fixture("vapi-assistant.json"),
    })
    rec = fixline.read_live("vapi", call_id="call_fixture", api_key="k", fetch=fetch)
    assert [u for u, _ in calls] == ["https://api.vapi.ai/call/call_fixture",
                                     "https://api.vapi.ai/assistant/asst_fixture"]
    assert rec["config"]["stopSpeakingPlan"]["numWords"] == 2      # override
    assert rec["config"]["stopSpeakingPlan"]["voiceSeconds"] == 0.3  # saved
    assert "overrides" in rec["target"]


def test_read_live_retell_reads_the_version_that_ran():
    fetch, calls = _fake_fetch({
        "https://api.retellai.com/v2/get-call/call_fixture": _fixture("retell-call.json"),
        "https://api.retellai.com/get-agent/agent_fixture?version=3": _fixture("retell-agent.json"),
    })
    rec = fixline.read_live("retell", call_id="call_fixture", api_key="k", fetch=fetch)
    assert calls[-1][0].endswith("?version=3")
    assert rec["config"]["interruption_sensitivity"] == 0.6
    assert rec["target"] == "agent agent_fixture version 3"


def test_live_context_without_credentials_falls_back(tmp_path, monkeypatch):
    monkeypatch.setenv("HOTATO_HOME", str(tmp_path))
    monkeypatch.delenv("VAPI_API_KEY", raising=False)
    live, notes = fixline.live_context("vapi", agent_id="a", call_id=None,
                                       fetch=lambda u, k: pytest.fail("no read"))
    assert live == {}
    assert notes == ["no VAPI_API_KEY: fixes show the direction and a "
                     "suggested value only"]


def test_live_context_with_credentials_reads(tmp_path, monkeypatch):
    monkeypatch.setenv("HOTATO_HOME", str(tmp_path))
    monkeypatch.setenv("RETELL_API_KEY", "test-key")
    fetch, calls = _fake_fetch({
        "https://api.retellai.com/get-agent/agent_fixture": _fixture("retell-agent.json"),
    })
    live, notes = fixline.live_context("retell", agent_id="agent_fixture",
                                       call_id=None, fetch=fetch)
    assert calls == [("https://api.retellai.com/get-agent/agent_fixture", "test-key")]
    assert live["retell"]["config"]["responsiveness"] == 0.8
    assert notes == ["live config: retell agent agent_fixture"]


def test_live_context_read_failure_never_fails_the_check(tmp_path, monkeypatch):
    monkeypatch.setenv("HOTATO_HOME", str(tmp_path))
    monkeypatch.setenv("VAPI_API_KEY", "test-key")

    def boom(url, key):
        raise ValueError("HTTP 404")
    live, notes = fixline.live_context("vapi", agent_id="a", call_id=None, fetch=boom)
    assert live == {} and "could not read the live vapi config" in notes[0]


# --- end to end on the bundled demo call ---------------------------------------

def _demo():
    return str(resources.files("hotato").joinpath(
        "data", "demo", "failing", "audio",
        "fd-01-missed-interruption.example.wav"))


_IF = ' if the caller was interrupting, not saying "mm-hm" (listen at 2.00 s)'
_TAIL = "; the audio shows that it kept going, not why, so this is the first setting to check"


def test_check_demo_prints_one_change_line_per_platform(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOTATO_HOME", str(tmp_path))
    assert cli.main(["check", _demo(), "--platform", "vapi,retell",
                     "--platform", "livekit", "--platform", "pipecat"]) == 0
    out = capsys.readouterr().out
    lines = [ln.strip() for ln in out.splitlines() if ln.strip().startswith("first setting to check ")]
    assert lines == [
        "first setting to check (vapi): lower stopSpeakingPlan.voiceSeconds to 0.1 s" + _IF + "; "
        "talked over the caller for 2.48 s without stopping"+_TAIL,
        "first setting to check (retell): raise interruption_sensitivity to 1.0, its "
        "maximum" + _IF + "; talked over the caller for 2.48 s without stopping"+_TAIL,
        "first setting to check (livekit): lower turn_handling.interruption.min_duration "
        "to 0.4 s" + _IF + "; talked over the caller for 2.48 s without stopping"+_TAIL,
        "first setting to check (pipecat): lower VADParams.start_secs to 0.1 s" + _IF + "; talked "
        "over the caller for 2.48 s without stopping"+_TAIL,
    ]
    report = [ln for ln in out.splitlines() if "report:" in ln][0].split()[-1]
    html = open(report).read()
    assert html.count('class="row fixline"') == 4
    assert "First setting to check (Vapi).</b> Lower stopSpeakingPlan.voiceSeconds to 0.1 s" in html
    # the persisted envelope stays the measured facts only
    env = json.load(open(os.path.join(os.path.dirname(os.path.dirname(report)), "autopsy-" + os.path.basename(report)[len("listen-"):-len(".html")] + ".json")))
    assert "fix" not in env["incidents"][0] and "fix_context" not in env


def test_check_demo_json_carries_the_fix_field(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOTATO_HOME", str(tmp_path))
    monkeypatch.delenv("VAPI_API_KEY", raising=False)
    assert cli.main(["check", _demo(), "--from", "vapi", "--agent-id", "a",
                     "--format", "json"]) == 0
    d = json.loads(capsys.readouterr().out)
    (fix,) = d["incidents"][0]["fix"]
    assert fix["platform"] == "vapi" and fix["kind"] == "barge-in"
    assert fix["setting"] == "stopSpeakingPlan.voiceSeconds"
    assert fix["direction"] == "lower" and fix["suggested"] == pytest.approx(0.1)
    assert d["fix_context"]["platforms"] == ["vapi"]
    assert d["fix_context"]["notes"][0].startswith("no VAPI_API_KEY")


def test_check_without_a_platform_adds_no_fix_field(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert cli.main(["check", _demo(), "--format", "json"]) == 0
    d = json.loads(capsys.readouterr().out)
    assert "fix" not in d["incidents"][0] and "fix_context" not in d


def test_agent_id_without_from_is_a_usage_error(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert cli.main(["check", _demo(), "--agent-id", "a"]) == 2


def test_check_with_out_keeps_the_fix_line(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    out = tmp_path / "r.html"
    assert cli.main(["check", _demo(), "--platform", "pipecat",
                     "--out", str(out)]) == 0
    assert "first setting to check (pipecat): lower VADParams.start_secs" in capsys.readouterr().out
    assert 'data-platform="pipecat"' in out.read_text()


@pytest.mark.parametrize("kind", ["talk-over", "latency-spike"])
def test_a_pipecat_wait_names_the_strategy_that_has_it(kind):
    """Pipecat's default turn detector has no user_speech_timeout."""
    fix = fixline.fix_for(INCIDENTS[kind], "pipecat")
    assert "user_speech_timeout" in fix["text"]
    assert "only if the bot uses SpeechTimeoutUserTurnStopStrategy" in fix["text"]


@pytest.mark.parametrize("kind", ["talk-over", "latency-spike"])
def test_drawer_keeps_pipecat_condition(kind):
    from hotato.autopsy_view import _fix_slot

    fix = fixline.fix_for(INCIDENTS[kind], "pipecat")
    slot = _fix_slot({"representative": {"fix": [fix]}})
    assert "only if the bot uses SpeechTimeoutUserTurnStopStrategy" in slot
    assert slot.lower().count("first setting to check") == 1


def test_drawer_separates_platforms_even_at_live_limit():
    from hotato.autopsy_view import _fix_slot

    live = {"retell": {"config": {"interruption_sensitivity": 1}}}
    fixes = fixline.fixes_for(INCIDENTS["barge-in"], fixline.PLATFORMS, live)
    slot = _fix_slot({"representative": {"fix": fixes}})
    assert slot.lower().count("first setting to check") == 1
    lines = slot.split("<br>")
    assert len(lines) == 4
    assert "lower stopSpeakingPlan.voiceSeconds to 0.1 s (Vapi)" in lines[0]
    assert "its maximum; no retell setting moves this further (Retell)" in lines[1]
    assert "lower turn_handling.interruption.min_duration to 0.4 s (LiveKit)" in lines[2]
    assert "lower VADParams.start_secs to 0.1 s (Pipecat)" in lines[3]


def test_echo_and_short_sounds_are_not_proven_causes():
    assert 'may' in fixline.fix_for(INCIDENTS['echo-suspected'], 'vapi')['why']
    assert 'may' in fixline.fix_for(INCIDENTS['stopped-for-backchannel'], 'vapi')['why']


def test_published_fix_advice_does_not_infer_a_cause():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    # the demo call's cut-in is at 2.00 s
    advice = fixline.fix_for(dict(INCIDENTS['barge-in'], t_sec=2.0), 'vapi')['text']
    for name in ('docs/FIX.md', 'docs/MIGRATE.md', 'examples/livekit-pytest/README.md', 'llms-full.txt'):
        text = (root / name).read_text(encoding="utf-8")
        assert 'so the stop threshold is too high' not in text, name
        assert advice in text, name
