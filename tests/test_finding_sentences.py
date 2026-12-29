"""A finding's sentence says what the agent did, not the opposite.

Two were wrong in the ten calls of a paid-check rehearsal: an agent that paused
between two sentences and talked on "went silent", and an agent that stopped for
a "right" said at such a pause "started before the caller finished".
"""

import array
import math
import wave

import pytest

from hotato import analyze, autopsy, cli, fixline, monitor, turn_checks
from hotato import scan as scan_mod
from hotato.cloud import timing

SR = 16000


def _write(path, caller, agent, seconds=11):
    pcm = array.array("h")
    for i in range(seconds * SR):
        for spans, freq in ((caller, 220.0), (agent, 330.0)):
            on = any(a <= i / SR < b for a, b in spans)
            pcm.append(int(11000 * math.sin(2 * math.pi * freq * i / SR)) if on else 0)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(pcm.tobytes())
    return str(path)


def _finding(tmp_path, caller, agent):
    scan = scan_mod.scan_recording(
        _write(tmp_path / "c.wav", caller, agent))
    (cand,) = scan["candidates"]
    inc = autopsy._incident_from_candidate(cand)
    return cand, {
        "detail": inc["detail"], "sentence": inc["plain_english"],
        "label": autopsy.display_kind(inc), "headline": autopsy._headline(inc),
        "line": scan_mod._line(1, cand), "card": analyze._detail_text(cand)}


def test_an_agent_that_paused_and_talked_on_did_not_go_silent(tmp_path):
    cand, says = _finding(tmp_path, [(4.0, 5.15)], [(0.5, 5.0), (5.45, 10.5)])
    assert cand["kind"] == "overlap_while_agent_talking"
    for text in says.values():
        assert "went silent after" not in text and "going quiet" not in text
        assert "Stopped after" not in text and "did not stop," not in text
    assert "agent went silent for 0.4" in says["detail"]
    assert says["detail"].endswith("s, then talked on")
    assert "agent went silent for 0.4" in says["sentence"]
    assert says["sentence"].endswith("s, then talked on")
    assert says["label"] == "Did not stop when interrupted (barge-in)"
    assert "Did not stop when interrupted" in says["line"]
    assert "talked on" in says["card"]


def test_a_late_stop_followed_by_a_quick_answer_is_a_warning(tmp_path):
    # The agent talks over the caller for 1.35 s, falls silent 0.15 s before the
    # caller ends and answers 0.25 s after. It went quiet, late: not critical.
    cand, says = _finding(tmp_path, [(4.0, 5.5)], [(0.5, 5.35), (5.75, 10.5)])
    assert cand["agent_reaction"]["paused_and_went_on_sec"] == pytest.approx(0.4, abs=0.05)
    assert cand["durations"]["overlap_sec"] > autopsy.TALK_OVER_CRITICAL_SEC
    inc = autopsy._incident_from_candidate(cand)
    assert inc["severity"] == "WARNING"
    # A rule on missed interruptions still sees it: the pause was no yield.
    assert not scan_mod.says_yielded(says["detail"])
    assert not monitor.yielded({"type": "barge-in", "detail": says["detail"]})
    assert timing.fault_of({"kind_key": "barge-in", "detail": says["detail"]}) == timing.MISSED


def test_a_late_stop_followed_by_a_quick_answer_fails_no_turn_taking_check(tmp_path):
    late = _write(tmp_path / "late.wav", [(4.0, 5.5)], [(0.5, 5.35), (5.75, 10.5)])
    gate = {c.name: c for c in turn_checks.check_recording(late).checks}["barge_in"]
    assert gate.passed, gate
    # An agent that never stopped still fails it.
    never = _write(tmp_path / "never.wav", [(4.0, 5.5)], [(0.5, 10.5)])
    gate = {c.name: c for c in turn_checks.check_recording(never).checks}["barge_in"]
    assert not gate.passed


def test_the_platform_advice_for_a_paused_agent_does_not_say_it_kept_going(tmp_path):
    cand, _ = _finding(tmp_path, [(4.0, 5.15)], [(0.5, 5.0), (5.45, 10.5)])
    why = fixline._why(fixline.BARGE_IN, autopsy._incident_from_candidate(cand))
    assert "went silent for 0.4" in why and "and talked on" in why
    assert "without stopping" not in why and "kept going" not in why


def _page(tmp_path, monkeypatch, caller, agent):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOTATO_NO_BROWSER", "1")
    cli.main(["check", _write(tmp_path / "c.wav", caller, agent), "--out", "r.html"])
    return (tmp_path / "r.html").read_text(encoding="utf-8")


def test_the_report_page_of_a_paused_agent_says_what_the_finding_says(tmp_path, monkeypatch):
    cand, says = _finding(tmp_path, [(4.0, 5.5)], [(0.5, 5.35), (5.75, 10.5)])
    page = _page(tmp_path, monkeypatch, [(4.0, 5.5)], [(0.5, 5.35), (5.75, 10.5)])
    pause = cand["agent_reaction"]["paused_and_went_on_sec"]
    assert f"agent went silent for {pause:.2f} s, then talked on" in page
    assert "did not stop within 3 s" not in page
    # The headline's seconds are the ones both talked, before the silence.
    over = cand["durations"]["overlap_sec"]
    assert over == pytest.approx(5.35 - 4.0, abs=0.05)
    assert f"the agent kept talking {over:.2f}\u00a0s" in page


def test_the_report_page_of_an_agent_that_never_stopped_is_unchanged(tmp_path, monkeypatch):
    page = _page(tmp_path, monkeypatch, [(4.0, 5.5)], [(0.5, 10.5)])
    assert "agent did not stop within 3 s" in page
    assert "then talked on" not in page


def test_a_leak_does_not_turn_a_stop_into_a_pause(tmp_path):
    # The agent stopped at 4.1 s and answered at 5.26 s, 0.53 s after the caller.
    # The caller's voice on the agent's channel, 20 dB lower, fills that silence.
    from hotato import simulate_channel as ch
    from hotato._engine.audio import write_wav
    from hotato.simulate_voices import speech_shaped

    def voice(f0, seed, spans):
        v = speech_shaped(9 * SR, SR, f0=f0, seed=seed)
        return [x if any(a <= i / SR < b for a, b in spans) else 0.0 for i, x in enumerate(v)]

    c = voice(210, 33, [(3.12, 4.73)])
    a = voice(130, 83, [(0.3, 4.11), (5.26, 8.5)])
    g = ch.db_to_amp(-20)
    path = str(tmp_path / "leak.wav")
    write_wav(path, SR, [[x + g * y for x, y in zip(c, a)], [y + g * x for x, y in zip(c, a)]])
    cand = next(x for x in scan_mod.scan_recording(path)["candidates"]
                if x["kind"] == "overlap_while_agent_talking")
    assert cand["agent_reaction"]["went_silent_within_search"] is True
    assert "paused_and_went_on_sec" not in cand["agent_reaction"]


def test_a_stop_after_the_pause_is_the_stop_that_is_reported(tmp_path):
    cand, says = _finding(tmp_path, [(4.0, 5.15), (6.0, 8.0)],
                          [(0.5, 5.0), (5.4, 6.5), (8.6, 10.5)])
    assert cand["agent_reaction"]["after_sec"] == pytest.approx(2.5, abs=0.05)
    assert "agent went silent after 2.5" in says["detail"]


def test_a_real_stop_keeps_its_sentence(tmp_path):
    cand, says = _finding(tmp_path, [(4.0, 6.0)], [(0.5, 5.0), (6.8, 10.5)])
    assert "agent went silent after 1.0" in says["detail"]
    assert says["label"] == "Stopped after the caller cut in (barge-in)"
    assert set(cand["agent_reaction"]) == {
        "went_silent_within_search", "after_sec", "search_window_sec"}


def test_a_stop_for_a_word_said_at_the_agents_pause_is_called_a_stop(tmp_path):
    cand, says = _finding(tmp_path, [(4.5, 5.6)],
                          [(0.5, 4.0), (4.52, 5.34), (6.4, 10.5)])
    assert cand["kind"] == "agent_start_during_caller"
    for text in says.values():
        assert "Started before the caller finished" not in text
        assert "started talking while the caller" not in text
        assert "started over the caller" not in text and "fresh run" not in text
        assert "stopped" in text.lower()
    assert says["label"] == "Stopped after the caller cut in (talk-over)"
    assert "paused for 0.5" in says["sentence"] and "stopped 0.8" in says["sentence"]


@pytest.mark.parametrize("caller, agent", [
    pytest.param([(1.0, 6.0)], [(4.0, 10.5)], id="agent-had-not-spoken"),
    pytest.param([(3.0, 6.0)], [(0.5, 2.0), (4.0, 10.5)], id="caller-had-the-turn"),
    pytest.param([(4.3, 5.6)], [(0.5, 4.0), (4.5, 10.5)], id="agent-talked-on"),
])
def test_an_agent_that_came_in_too_early_keeps_its_sentence(tmp_path, caller, agent):
    cand, says = _finding(tmp_path, caller, agent)
    assert cand["agent_reaction"] is None
    assert says["label"] == "Started before the caller finished (talk-over)"
    assert "started talking while the caller still had the floor" in says["sentence"]
