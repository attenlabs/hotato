"""What a first check tells the person holding the recording."""

import pytest

from hotato import autopsy, autopsy_view, channels, fixline, incident_actions


def test_mono_zero_does_not_clear_the_call_for_talk_over():
    result = dict(source="mixed.wav", mode="mono", channels=1, duration_sec=7,
                  incidents=[], total_incidents=0, summary={}, report_path="call.html")
    brief = autopsy.render_brief(result)
    assert "silence only" in brief and "separate channels" in brief
    assert "0 incidents" in brief
    full = autopsy.render_text(result)
    assert "--trust-only --diarize" in full and "does not score" in full
    assert "hotato[diarize]" in full


def test_report_points_to_pin_before_replay():
    inc = dict(id="apx-0123456789ab#2", rank=2, t_sec=2, severity="CRITICAL",
               kind_key="barge-in", scan_kind="overlap_while_agent_talking",
               measurements={"overlap_sec": 2.5},
               agent_reaction={"went_silent_within_search": False})
    fixline.attach([inc], ["vapi"], None)

    def page(eligible):
        inc["eligible_actions"] = incident_actions.eligible_actions_json(
            incident_actions.normalize(inc, verdict_eligible=eligible))
        result = dict(source="call.wav", mode="stereo", channels=2, duration_sec=6,
                      total_incidents=1)
        return autopsy_view.render_page(
            result, [("caller", [0.1]), ("agent", [0.2])],
            autopsy_view.merge_problems([inc]), {}, {}, 0, version="test")

    html = page(True)
    # Card 1 represents incident 2. The command must pin the incident.
    assert '>hotato pin apx-0123456789ab#2</code>' in html and "pin:" in html
    assert html.count("hotato pin ") == 1
    assert "hotato pin ID" not in html and "Replace ID" not in html
    assert "--replay-agent ..." not in html
    blocked = page(False)
    assert "hotato pin" not in blocked and "hotato prove" not in blocked


@pytest.mark.parametrize("caller,agent,flag", [
    (0, 1, "--caller-channel right"),
    (1, 0, "--caller-channel left"),
    (2, 3, "--caller-channel 3 --agent-channel 2"),
])
def test_timeline_shows_selected_channels_and_how_to_swap(caller, agent, flag):
    mapping = channels.mapping_block(caller, agent, caller != 0)
    result = dict(source="call.wav", mode="stereo", channels=max(caller, agent) + 1,
                  duration_sec=6, total_incidents=0, channel_mapping=mapping)
    html = autopsy_view.render_page(result, [("caller", [0.1]), ("agent", [0.2])],
                                   [], {}, {}, 0, version="test")
    legend = html.split('<div class="legend">', 1)[1].split("</div>", 1)[0]
    assert f'caller: {mapping["caller_side"]}' in legend
    assert f'agent: {mapping["agent_side"]}' in legend
    assert f"<code>{flag}</code>" in legend


def test_mono_timeline_has_no_swap_instruction():
    result = dict(source="mixed.wav", mode="mono", channels=1, duration_sec=6,
                  total_incidents=0, channel_mapping=channels.mapping_block(None, None, False))
    html = autopsy_view.render_page(result, [("audio", [0.1])], [], {}, {}, 0, version="test")
    assert "mixed audio" in html and "--caller-channel" not in html


def test_unknown_platform_can_still_check_the_recording():
    with pytest.raises(ValueError) as err:
        fixline.resolve_platforms(["twilio"], None, None)
    message = str(err.value)
    assert "twilio" in message and all(p in message for p in fixline.PLATFORMS)
    assert "omit --platform" in message.lower()
    assert "--platform vapi" not in message
    assert fixline.resolve_platforms(None, None, None) == []
