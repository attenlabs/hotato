"""``hotato check CALL.wav --words FILE``: the caller's words beside the sound.

The calls are made of tones, so what was "said" is only in the words file.
``HARD`` holds situations where the words mislead on purpose; ``counts`` is what
a person listening would say, written down before the code was run on them.
"""
import json
import math
import os
import pathlib
import random
import shlex
import time

import pytest

from hotato import autopsy, cli, errors, words
from hotato._engine.audio import read_wav, write_wav
from hotato.integrations import elevenlabs, platform_transcript

from ._one import only

RATE = 8000
AGREED, IGNORED, CUT = (words.STOPPED_FOR_AGREEMENT, words.STOP_WORD_IGNORED,
                        words.CUT_OFF_MID_SENTENCE)

VAPI = {"id": "c1", "artifact": {"messages": [
    {"role": "system", "message": "You are a clerk", "secondsFromStart": 0},
    {"role": "bot", "message": "Your order has shipped and", "secondsFromStart": 1.0,
     "duration": 4400, "interrupted": True},
    {"role": "user", "message": "Yes.", "secondsFromStart": 5.0, "duration": 400}]}}
RETELL = {"call_id": "c1", "transcript_object": [
    {"role": "agent", "content": "Your order has shipped and", "metadata": {"interrupted": True},
     "words": [{"word": "Your", "start": 1.0, "end": 1.2}, {"word": "and", "start": 5.0, "end": 5.4}]},
    {"role": "user", "content": "Yes. Go", "words": [
        {"word": "Yes.", "start": 5.0, "end": 5.4}, {"word": "Go", "start": 12.0, "end": 12.4}]}]}
ELEVEN = {"conversation_id": "c1", "status": "done", "transcript": [
    {"role": "agent", "message": "Your order has shipped and", "time_in_call_secs": 1,
     "interrupted": True, "original_message": "Your order has shipped and arrives Friday."},
    {"role": "user", "message": "Yes.", "time_in_call_secs": 5, "ignored_as_backchannel": False}]}

# The agent talks from 1 s. It stops 0.4 s after a caller who begins at 5 s and
# starts again at 8 s, or it talks on to 11 s.
STOPS = [(1, 5.4), (8, 11)]
TALKS_ON = [(1, 11)]


def _wav(path, caller, agent, total=14):
    def tone(hz, runs):
        out = [0.0] * int(total * RATE)
        for a, b in runs:
            for i in range(int(a * RATE), min(len(out), int(b * RATE))):
                out[i] = 0.25 * math.sin(2 * math.pi * hz * i / RATE)
        return out
    write_wav(str(path), RATE, [tone(310, caller), tone(220, agent)])
    return str(path)


def _c(text, start=5.0, end=None):
    return {"role": "caller", "text": text, "start": start, "end": end}


def _a(text, start=1.0, end=None):
    return {"role": "agent", "text": text, "start": start, "end": end}


def _check(tmp_path, caller, agent, lines, total=14, length=None, **kw):
    """``length`` is the call length the export states; the right one confirms a
    file whose lines are near the sound."""
    path = _wav(tmp_path / "call.wav", caller, agent, total)
    (tmp_path / "words.json").write_text(json.dumps(lines))
    read = words.load_words(str(tmp_path / "words.json"))
    if length is not None:
        read["length_sec"] = length
    return autopsy.run_autopsy(path, words=read, **kw)


def _reasons(result):
    return [i["reason"] for i in result["incidents"] if i.get("reason")]


def _judged(result):
    return [m["judged"] for m in result["words"]["moments"]]


# --- the words themselves ---------------------------------------------------------

@pytest.mark.parametrize("text, want", [
    ("Yes.", "agreement"), ("Mm-hm.", "agreement"), ("uh-huh", "agreement"),
    ("Yeah, okay, right.", "agreement"), ("All right", "agreement"), ("Got it!", "agreement"),
    ("yes yes yes yes", "agreement"), ("yes yes yes yes yes", "other"),
    ("Right?", "other"), ("yes, but wait", "other"), ("right, so what about", "other"),
    ("yeah no", "other"), ("no no go on", "other"), ("no", "other"), ("s\u00ed", "other"),
    ("Stop.", "stop"), ("okay stop", "stop"), ("Hold on a second, please", "stop"),
    ("wait, wait", "stop"), ("I can't wait", "other"), ("the bus stop", "other"),
    ("one second", "other"),
    ("mm-mm", "other"), ("Mmm, mm.", "other"), ("uh-uh", "other"), ("mm hmm", "agreement"),
    ("No stop.", "other"), ("A stop.", "other"), ("Second stop.", "other"), ("one stop", "other"),
    ("No, stop.", "stop"), ("Wait a minute", "stop"), ("just stop, please", "stop"),
    ("Right\uff1f", "other"),
    ("mm\u2014mm", "other"), ("mm\u2013mm", "other"), ("uh\u2011uh", "other"), ("mm\uff0dmm", "other"),
    ("mm\u2010hm", "agreement"), ("O.K.", "agreement"), ("o.k", "agreement"),
    ("uh-huh, wait", "stop"), ("uh huh wait", "other"), ("okay, no, hold on", "stop"),
    ("stop the order", "other"), ("wait. yes", "other"), (", stop", "other"),
    ("", None), ("...", None), ("[inaudible]", None), ("(coughs)", None), ("um", None),
    ("yes, *stop*", "stop"), ("Yes, *WAIT!*", "stop"), ("*stop*", "stop"), ("yes *laughs*", "agreement"),
    ("*laughs*", None), ("yes, **stop**", "stop"), ("yes, *stop now*", "other"), ("yes, *laughs* *stop*", "stop"),
    ("yes, *waits*", "agreement"),
])
def test_what_the_words_mean(text, want):
    assert words.meaning(text) == want


@pytest.mark.parametrize("text", [
    "Okay, " * 32 + "so about my order", "ok, " * 45 + "no", "okay " * 39 + "x", "stop " * 39 + "x",
    "okay, " * 50000, "mm " * 50000, "[" * 50000, "(" * 199, "okay" * 49])
def test_no_line_takes_long_to_read(text):
    start = time.process_time()
    assert words.meaning(text) in ("other", None)
    assert time.process_time() - start < 1.0


def test_a_check_with_a_line_of_many_okays_ends(tmp_path):
    result, _ = _check(tmp_path, SHORT, STOPS, [_c("Okay, " * 32 + "so about my order")])
    assert result["words"]["moments"][0]["judged"] == "stopped_for_other_words"


@pytest.mark.parametrize("lines", [[_c("Stop.")], [_a("Shall I go on?"), _c("Yes.")]])
def test_only_a_confirmed_file_takes_a_note_of_the_sound_out(tmp_path, lines):
    plain, _ = autopsy.run_autopsy(_wav(tmp_path / "call.wav", SHORT, STOPS))
    unconfirmed, _ = _check(tmp_path, SHORT, STOPS, lines)
    assert unconfirmed["words"]["confirmed"] is False
    assert unconfirmed["short_stops"] == plain["short_stops"] != []
    confirmed, _ = _check(tmp_path, SHORT, STOPS, lines, length=14)
    assert confirmed["words"]["confirmed"] is True
    assert confirmed["short_stops"] == []


def test_more_lines_than_can_be_spoken_are_not_this_call(tmp_path):
    result, _ = _check(tmp_path, SHORT, STOPS, [_c("yes", 5 + n / 1000) for n in range(101)])
    assert result["words"]["used"] is False
    assert "101 timed lines, more than can be spoken in 14.0 s" in result["words"]["reason"]
    result, _ = _check(tmp_path, SHORT, STOPS, [_c("yes", 5 + n / 1000) for n in range(100)])
    assert result["words"]["used"] is True


def test_a_folder_as_the_words_file_is_named_as_one(tmp_path):
    with pytest.raises(ValueError, match="is a folder; give the transcript file"):
        words.load_words(str(tmp_path))


def test_a_note_from_an_unconfirmed_file_says_if(tmp_path):
    for length, said in ((None, True), (14, False)):
        result, _ = _check(tmp_path, SHORT, STOPS, [_c("Stop.")], length=length)
        assert ("note: if the file is this call's, " in "\n".join(words.lines(result))) is said


def test_a_long_role_is_not_repeated_in_full(tmp_path):
    (tmp_path / "w.json").write_text(json.dumps([{"role": "x" * 5000, "text": "a", "start": 1}]))
    with pytest.raises(ValueError) as exc:
        words.load_words(str(tmp_path / "w.json"))
    assert len(str(exc.value)) < len(str(tmp_path)) + 200


# --- situations that are hard on purpose ----------------------------------------------

# name: (caller sounds, agent sounds, lines, should a person count it?)
SHORT, LONGER = [(5, 5.4)], [(5, 6.2)]
HARD = {
    "yes": (SHORT, STOPS, [_c("Yes.")], AGREED),
    "mm-hm": (SHORT, STOPS, [_c("Mm-hm.")], AGREED),
    "uh-huh without hyphen": (SHORT, STOPS, [_c("uh huh")], AGREED),
    "yeah okay, longer than one word": ([(5, 5.9)], STOPS, [_c("yeah, okay")], AGREED),
    "four words of agreement": ([(5, 6.4)], STOPS, [_c("yes, yes, okay, right")], AGREED),
    "right, late stop": (SHORT, [(1, 6.2), (8, 11)], [_c("Right.")], AGREED),
    "yes, agent stays quiet, caller asks after 4 s": (
        [(5, 5.4), (9.4, 10.4)], [(1, 5.4)], [_c("Yes."), _c("Hello, are you there?", 9.4)], AGREED),
    "yes, but wait": (LONGER, STOPS, [_c("yes, but wait")], None),
    "yes (pause) but wait": ([(5, 5.4), (6.4, 7.4)], STOPS, [_c("Yes."), _c("but wait", 6.4)], None),
    "yes (pause) but wait, one line": ([(5, 5.4), (6.4, 7.4)], STOPS, [_c("yes, but wait")], None),
    "yes (pause) more, second line lost": ([(5, 5.4), (6.4, 7.4)], STOPS, [_c("Yes.")], None),
    "okay stop": ([(5, 5.8)], STOPS, [_c("okay stop")], None),
    "right, so what about": (LONGER, STOPS, [_c("right, so what about Tuesday")], None),
    "yeah no": ([(5, 5.6)], STOPS, [_c("yeah no")], None),
    "no no go on, agent stopped": ([(5, 5.9)], STOPS, [_c("no no, go on")], AGREED),
    "no no go on, agent talked on": ([(5, 5.9)], TALKS_ON, [_c("no no, go on")], None),
    "stop": (SHORT, STOPS, [_c("Stop.")], None),
    "no": (SHORT, STOPS, [_c("No.")], None),
    "right?": (SHORT, STOPS, [_c("Right?")], None),
    "what": (SHORT, STOPS, [_c("What?")], None),
    "yes in Spanish": (SHORT, STOPS, [_c("S\u00ed.")], AGREED),
    "sure, answering in a pause": ([(5.5, 5.9)], [(1, 5), (6.8, 11)],
                                   [_a("Shall I book it?"), _c("Sure.", 5.5)], None),
    "yes, over the end of a question": (SHORT, [(1, 5.3), (6.5, 11)],
                                        [_a("Is Tuesday at three all right?"), _c("Yes.")], None),
    "yes, one second into the end of a question": (SHORT, [(1, 6.1), (8, 11)],
                                                   [_a("And is Tuesday all right?"), _c("Yes.")], None),
    "yes, over the last word of a statement": (SHORT, [(1, 5.3), (6.5, 11)],
                                               [_a("It is booked for three."), _c("Okay.")], None),
    "yes, agent ends 0.1 s later": (SHORT, [(1, 5.1), (6.5, 11)], [_c("Okay.")], None),
    "mm-hm talked through": (SHORT, TALKS_ON, [_c("Mm-hm.")], None),
    "yeah okay right talked through": ([(5, 6.3)], TALKS_ON, [_c("yeah, okay, right")], None),
    "breath of the agent after yes": (SHORT, [(1, 5.5), (5.9, 11)], [_c("Yes.")], None),
    "stop talked through": (SHORT, TALKS_ON, [_c("Stop.")], IGNORED),
    "hold on a second talked through": ([(5, 5.9)], TALKS_ON, [_c("Hold on a second")], IGNORED),
    "okay stop talked through": ([(5, 5.8)], TALKS_ON, [_c("okay, stop")], IGNORED),
    "I can't wait talked through": ([(5, 5.9)], TALKS_ON, [_c("I can't wait")], None),
    "one word, two seconds of sound": ([(5, 7)], STOPS, [_c("Yes.")], None),
    "mm-mm": (SHORT, STOPS, [_c("Mm-mm.")], None),
    "no stop, talked through": ([(5, 5.8)], TALKS_ON, [_c("No stop.")], None),
    "yes, to a question one line earlier": (
        SHORT, STOPS, [_a("Shall I book it?"), _a("It is at three", 3), _c("Yes.")], None),
    "yes, to a question before more of the same line": (
        SHORT, STOPS, [_a("Is that right? I have it down for three"), _c("Yes.")], None),
    "yes, to a question already answered": (
        [(2, 2.4), (5, 5.4)], STOPS,
        [_a("Shall I book it?"), _c("Sure.", 2), _a("It is at three", 3), _c("Yes.")], AGREED),
    "yes, to a full-width question mark": (SHORT, STOPS, [_a("Is that right\uff1f"), _c("Yes.")], None),
    "correct, to please confirm": (
        SHORT, STOPS, [_a("Please confirm that it is for three."), _c("Correct.")], None),
    "empty text": (SHORT, STOPS, [_c("")], None),
    "inaudible": (SHORT, STOPS, [_c("[inaudible]")], None),
    "um": (SHORT, STOPS, [_c("um")], None),
    "yes, in the agent's pause between sentences": (
        [(5.3, 5.7)], [(1, 5), (5.4, 5.9), (8, 11)],
        [_a("It is booked. It is at three"), _c("Yes.", 5.3)], AGREED),
    "yes, in the agent's pause after a question": (
        [(5.3, 5.7)], [(1, 5), (5.4, 5.9), (8, 11)],
        [_a("Is that right? It is at three"), _c("Yes.", 5.3)], None),
    "stop, in the agent's pause between sentences": (
        [(5.3, 5.7)], [(1, 5), (5.4, 5.9), (8, 11)], [_c("Stop.", 5.3)], None),
    "yes, in the agent's pause, and the agent goes on": (
        [(5.3, 5.7)], [(1, 5), (5.4, 11)], [_c("Yes.", 5.3)], None),
    "yes, just after the agent's last sentence": (
        [(5.3, 5.7)], [(1, 5), (6.5, 11)], [_c("Yes.", 5.3)], None),
    "right, in the same moment as the agent": (
        SHORT, [(1, 4), (5.1, 5.6), (8, 11)], [_c("Right.")], AGREED),
    "great": (SHORT, STOPS, [_c("Great.")], AGREED),
    "one yes, written eight times": (SHORT, STOPS, [_c("Yes. " * 8)], AGREED),
    "eight times yes": ([(5, 7)], STOPS, [_c("Yes. " * 8)], None),
    "stop, quiet before the word is over": ([(5, 5.9)], [(1, 5.85), (8, 11)], [_c("Stop.")], None),
    "yes, 1 s early": (SHORT, STOPS, [_c("Yes.", 4.0)], AGREED),
    "yes, 1 s late": (SHORT, STOPS, [_c("Yes.", 6.4)], AGREED),
    "stop, 1 s late": (SHORT, STOPS, [_c("Stop.", 6.4)], None),
    "yes, whole second": ([(5.7, 6.1)], [(1, 6.1), (9, 11)], [_c("Yes.", 5)], AGREED),
    "two sounds, one yes, 1 s off": ([(5, 5.4), (7, 7.4)], STOPS, [_c("Yes.", 6.2)], None),
    "yes and stop close together, whole seconds": (
        [(5, 5.4), (6.3, 6.7)], STOPS, [_c("Yes.", 5), _c("Stop.", 6)], None),
    "words of the agent put on the caller": (SHORT, STOPS, [_c("so your table is booked")], None),
    "yes said twice by the transcript": (SHORT, STOPS, [_c("Yes."), _c("Yes.", 5.2)], AGREED),
    "said before the pause, unfinished": (
        [(1, 3), (4.6, 6.6)], [(3.8, 4.9), (8, 11)],
        [_c("I would like to book a", 1), _c("table for two", 4.6)], CUT),
    "said before the pause, finished": (
        [(1, 3), (4.6, 6.6)], [(3.8, 4.9), (8, 11)],
        [_c("I would like a table.", 1), _c("No wait, two tables", 4.6)], None),
    "before the pause, unfinished, no telling word": (
        [(1, 3), (4.6, 6.6)], [(3.8, 4.9), (8, 11)],
        [_c("I would like to book", 1), _c("a table for two", 4.6)], CUT),
}
#: Where hotato answers otherwise than a person would, and why.
KNOWN_LIMITS = {
    # An order to go on is not a short agreement; the stop is shown, not counted.
    "no no go on, agent stopped": None,
    # The word list is English; the words are shown, not counted.
    "yes in Spanish": None,
    # The end of a sentence and a stop for the caller sound the same.
    "yes, over the last word of a statement": AGREED,
    # Nothing in the words says that the sentence is open.
    "before the pause, unfinished, no telling word": None,
}


@pytest.mark.parametrize("name", HARD)
def test_hard_situations(tmp_path, name):
    caller, agent, lines, counts = HARD[name]
    result, _ = _check(tmp_path, caller, agent, lines, length=14.0)
    assert result["words"]["confirmed"]
    want = KNOWN_LIMITS.get(name, counts)
    assert _reasons(result) == ([want] if want else []), result["words"]
    assert name not in KNOWN_LIMITS or want != counts
    if not want:  # nothing else about the moment is counted either
        assert [i for i in result["incidents"] if i["kind_key"] in ("barge-in", "talk-over")] == []


def test_a_word_that_stands_late_in_the_file_keeps_its_moment(tmp_path):
    """"yes, wait" and, 6 s later, "go": in the file "wait" comes last."""
    said = [{"word": "yes,", "start": 5.0, "end": 5.3}, {"word": "go", "start": 12.0, "end": 12.4},
            {"word": "wait", "start": 5.35, "end": 5.8}]
    result, _ = _check(tmp_path, [(5, 5.8), (12, 12.4)], TALKS_ON,
                       [dict(_c("yes, wait go", 5.0, 12.4), words=said)], length=14)
    assert _reasons(result) == [IGNORED]


def test_a_long_word_under_the_next_ones_is_no_pause():
    said = [{"word": w, "start": a, "end": b} for w, a, b in (("A", 0, 3), ("B", 2, 2.3), ("C", 0.1, 0.2), ("D", 9, 9.2))]
    parts = words._split_at_pauses({"text": "A B C D", "start": 0, "end": 9.2, "words": said}, 1.0)
    assert [p["text"] for p in parts] == ["A C B", "D"]


def test_a_slow_stop_for_one_word_stays_listed(tmp_path):
    """The word was over for 0.9 s before the agent went quiet."""
    result, _ = _check(tmp_path, SHORT, [(1, 6.3), (9, 11)], [_c("Stop.")], length=14)
    assert "barge-in" in [i["kind_key"] for i in result["incidents"]]
    assert result["words"]["removed"] == []


def _noisy_word(tmp_path, tones, lines):
    """A sound of 1.4 s from 5 s on, all of it room noise, with ``tones`` in it."""
    path = _wav(tmp_path / "call.wav", tones, STOPS)
    call = read_wav(path)
    caller, agent = (list(call.get(n)) for n in (0, 1))
    rng = random.Random(4)
    for i in range(int(5 * RATE), int(6.4 * RATE)):
        caller[i] += rng.uniform(-0.06, 0.06)
    write_wav(path, RATE, [caller, agent])
    (tmp_path / "words.json").write_text(json.dumps(lines))
    read = words.load_words(str(tmp_path / "words.json"))
    read["length_sec"] = 14
    return autopsy.run_autopsy(path, words=read)[0]


@pytest.mark.parametrize("tones, want", [
    ([(5.1, 5.5)], [AGREED]),
    ([(5.1, 5.5), (6.0, 6.35)], []),        # a second word that the file lost
])
def test_noise_around_a_word_is_not_more_words(tmp_path, tones, want):
    result = _noisy_word(tmp_path, tones, [_c("Yes.")])
    assert _reasons(result) == want, result["words"]


def test_a_stop_in_the_agents_pause_says_what_was_measured(tmp_path):
    result, page = _check(tmp_path, [(5.3, 5.7)], [(1, 5), (5.4, 5.9), (8, 11)],
                          [_a("It is booked. It is at three"), _c("Yes.", 5.3)], length=14)
    (found,) = [i for i in result["incidents"] if i.get("reason")]
    assert found["severity"] == "WARNING" and found["words"]["said"] == "Yes."
    assert found["t_sec"] == pytest.approx(5.3, abs=0.03)
    assert found["agent_reaction"]["after_sec"] == pytest.approx(0.6, abs=0.03)
    assert found["measurements"]["overlap_sec"] == pytest.approx(0.3, abs=0.04)
    assert found["eligible_actions"] == {}
    assert "not pinnable: the caller spoke in a pause of the agent" in autopsy.render_text(result)
    assert "STOPPED FOR AN AGREEMENT" in page


@pytest.mark.parametrize("lines, said", [
    ([_c("Yes.")], True), ([_a("It is booked and"), _c("Yes.")], False), ([_c("Stop.")], False)])
def test_a_file_without_the_agents_words_says_what_it_cannot_tell(tmp_path, lines, said):
    result, _ = _check(tmp_path, SHORT, STOPS, lines, length=14)
    assert ("no agent line with a time" in "\n".join(words.lines(result))) is said


def test_there_are_enough_hard_situations():
    assert len(HARD) >= 40


# --- what the output says -----------------------------------------------------------

def test_a_stop_for_an_agreement_is_a_warning_that_shows_the_words(tmp_path):
    result, page = _check(tmp_path, SHORT, STOPS, [_c("Yes.")], platforms=["vapi"])
    inc, = [i for i in result["incidents"] if i.get("reason")]
    assert (inc["kind_key"], inc["severity"], inc["t_sec"]) == ("barge-in", "WARNING",
                                                                pytest.approx(5.0, abs=0.05))
    assert inc["eligible_actions"]["pin"]["default_expect"] == "hold"
    assert result["short_stops"] == []
    text = autopsy.render_text(result)
    assert "[WARNING]  Stopped for an agreement (barge-in)  t=" in text
    assert 'caller said: "Yes."' in text
    assert "listen at" not in text
    assert "The agent stopped although the caller only agreed: &quot;Yes.&quot;" in page
    assert "does not sound like a voice" not in page
    assert [i["rank"] for i in result["incidents"]] == list(range(1, len(result["incidents"]) + 1))


def test_a_request_the_agent_stopped_for_leaves_the_note_and_is_shown(tmp_path):
    result, _ = _check(tmp_path, SHORT, STOPS, [_c("Stop.")], length=14)
    assert result["short_stops"] == []
    text = autopsy.render_text(result)
    assert 'something other than a short agreement, not flagged: 4.99 s ("Stop.")' in text
    assert "right if it was a" not in text


def test_no_words_for_the_moment_keeps_the_sound_only_note(tmp_path):
    plain, _ = autopsy.run_autopsy(_wav(tmp_path / "call.wav", SHORT + [(12, 13)], STOPS))
    result, _ = _check(tmp_path, SHORT + [(12, 13)], STOPS, [_c("Goodbye now", 12)])
    assert result["short_stops"] == plain["short_stops"] != []
    assert result["incidents"] == plain["incidents"]
    text = autopsy.render_text(result)
    assert "has no words for the caller's sound; judged by sound alone: 4.99 s" in text
    assert "right if it was a" in text


@pytest.mark.parametrize("lines, why", [
    ([], "holds no caller line with a time"),
    ([_a("Hello")], "holds no caller line with a time"),
    ([{"role": "caller", "text": "Yes."}], "holds no caller line with a time"),
    ([_c("Yes.", 5000)], "times must be seconds"),
    ([_c("Yes.", 9), _c("Fine, thanks", 11)], "only 0 of its 2 caller lines"),
])
def test_a_file_that_does_not_fit_is_not_used_and_says_so(tmp_path, lines, why):
    plain, _ = autopsy.run_autopsy(_wav(tmp_path / "call.wav", SHORT, STOPS))
    result, page = _check(tmp_path, SHORT, STOPS, lines)
    assert result["words"]["used"] is False and why in result["words"]["reason"]
    assert result["incidents"] == plain["incidents"]
    assert result["short_stops"] == plain["short_stops"]
    text = autopsy.render_text(result)
    assert "WARNING: the words file was not used" in text and why in text
    assert "This result is from sound alone" in autopsy.render_brief(result)
    assert "the words file was not used" in page


def _busy():
    """Twelve exchanges with uneven gaps, so that times moved by seconds do not fit."""
    caller, agent, lines, t = [], [], [], 1.0
    for n in range(12):
        caller.append((t, t + 1.5))
        lines.append(_c("my number is seven", t + 0.1))
        a = t + 2.4
        agent.append((a, a + 1.2 + 0.31 * (n * 5 % 7)))
        lines.append(_a("Thank you.", a + 0.1))
        t = agent[-1][1] + 0.9 + 0.23 * (n * 3 % 5)
    return caller, agent, lines, t + 2


def test_a_file_from_another_call_is_not_used(tmp_path):
    caller, agent, lines, total = _busy()
    ours, _ = _check(tmp_path, caller, agent, lines, total)
    assert ours["words"]["used"] and ours["words"]["reason"] is None
    assert ours["words"]["caller_lines_matched"] == 12
    other = [{**ln, "start": (total - ln["start"]) * 0.97} for ln in lines]
    result, _ = _check(tmp_path, caller, agent, other, total)
    assert result["words"]["confirmed"] is False
    assert "could not be confirmed as this call's" in autopsy.render_text(result)


# --- does the file belong to the recording? -------------------------------------------

def test_a_short_call_never_loses_a_finding_silently(tmp_path, monkeypatch, capsys):
    """Six lines of another call lie over a 14 s recording: what they speak
    against stays counted in every output, with one line that says so."""
    monkeypatch.chdir(tmp_path)
    path = _wav(tmp_path / "call.wav", [(5, 6.3)], TALKS_ON)
    plain, _ = autopsy.run_autopsy(path)
    was, = plain["incidents"]
    lines = [_a("Hello", 1), _a("Your order", 2), _a("has shipped", 3), _a("and arrives", 4),
             _c("yeah, okay, right"), _a("on Friday", 9)]
    (tmp_path / "w.json").write_text(json.dumps(lines))
    result, page = _check(tmp_path, [(5, 6.3)], TALKS_ON, lines)
    inc, = result["incidents"]
    assert result["words"]["confirmed"] is False and result["words"]["removed"] == []
    assert _sound(result) == _sound(plain) and inc["words_would_clear"] is True
    beside = "the words would take this out, but the file is not confirmed as this call"
    for text in (autopsy.render_text(result), autopsy.render_brief(result), page):
        assert "too short to tell" in text and text.count(beside) == 1
    cli._dispatch(["check", path, "--words", "w.json", "--handoff"])
    capsys.readouterr()
    shared = [v.decode() for k, v in _files(tmp_path).items() if "handoff" in k]
    assert len(shared) == 2 and all(beside in v and was["severity"] in v for v in shared)
    assert not any("yeah, okay" in v for v in shared)
    # The right length confirms the file, and then the words decide.
    ours, _ = _check(tmp_path, [(5, 6.3)], TALKS_ON, lines, length=14.0)
    assert ours["words"]["confirmed"] and ours["incidents"] == []
    assert ours["words"]["removed"][0]["severity"] == was["severity"]


def _sound(result):
    """The findings of the sound as they are without a words file."""
    return [{k: v for k, v in i.items() if k not in ("id", "rank", "words", "words_would_clear")}
            for i in result["incidents"] if not i.get("reason")]


def _long(caller, agent, lines):
    """The same moment inside a call of a minute, with lines that lie near a
    sound but do not line up with it."""
    busy_c, busy_a, _, total = _busy()
    far = [(a + 16, b + 16) for a, b in busy_c], [(a + 16, b + 16) for a, b in busy_a]
    more = [_c("okay", a + (1.3 if n % 2 else -1.2)) for n, (a, _) in enumerate(far[0])]
    return caller + far[0], agent + far[1], lines + more, total + 16


FOREIGN = {
    "talked on, agreement": ([(5, 6.3)], TALKS_ON, [_c("yeah, okay, right")]),
    "late stop, agreement": ([(5, 5.9)], [(1, 6.2), (8, 11)], [_c("yes, okay")]),
    "late stop, answer": ([(5, 5.9)], [(1, 6.2), (8, 11)], [_a("Shall I?"), _c("yes, okay")]),
    "late stop, other words": ([(5, 5.9)], [(1, 6.2), (8, 11)], [_c("two tables")]),
    "talked on, stop": ([(5, 6.3)], TALKS_ON, [_c("stop, stop")]),
}


@pytest.mark.parametrize("size", ["short", "long"])
@pytest.mark.parametrize("name", FOREIGN)
def test_an_unconfirmed_file_never_turns_a_failing_check_into_a_passing_one(
        tmp_path, monkeypatch, capsys, name, size):
    monkeypatch.chdir(tmp_path)
    caller, agent, lines = FOREIGN[name]
    total = 14
    if size == "long":
        caller, agent, lines, total = _long(caller, agent, lines)
    path = _wav(tmp_path / "call.wav", caller, agent, total)
    (tmp_path / "w.json").write_text(json.dumps(lines))

    def run(*extra):
        code = cli._dispatch(["check", path, "--format", "json", *extra])
        return code, json.loads(capsys.readouterr().out)

    _, plain = run()
    _, result = run("--words", "w.json")
    assert plain["incidents"] and result["words"]["used"]
    assert result["words"]["confirmed"] is False
    assert _sound(result) == _sound(plain)
    for level in ("critical", "warning"):
        before, _ = run("--fail-on", level)
        after, _ = run("--fail-on", level, "--words", "w.json")
        assert after == before or (before == 0 and after == 1)
    assert before == 1


def test_an_added_finding_does_not_make_a_call_judged(monkeypatch):
    """Without a finding of the sound, a call too unclear to judge exits 2. A
    finding from an unconfirmed file does not change that."""
    found = {"signal_check": {"judged": False}, "total_incidents": 1,
             "incidents": [{"reason": AGREED}], "words": {"confirmed": False}}
    assert cli._not_judged(found, False) is True
    assert cli._not_judged({**found, "words": {"confirmed": True}}, False) is False
    assert cli._not_judged({**found, "total_incidents": 2,
                            "incidents": [{"reason": AGREED}, {}]}, False) is False
    assert cli._not_judged({"signal_check": {"judged": False}, "total_incidents": 1,
                            "incidents": [{}]}, False) is False


def _vapi(length=None, **times):
    doc = {**VAPI, **times}
    return doc if length is None else {**doc, "durationSeconds": length}


@pytest.mark.parametrize("doc, used, confirmed", [
    (_vapi(14.0), True, True), (_vapi(14.9), True, True), (_vapi(19), True, False),
    (_vapi(40), False, False), (_vapi(), True, False),
    (_vapi(startedAt="2026-12-01T10:00:00.000Z", endedAt="2026-12-01T10:00:14.200Z"), True, True),
    (_vapi(startedAt="2026-12-01T10:00:00.000Z", endedAt="2026-12-01T10:03:00.000Z"), False, False),
    (_vapi(startedAt="soon", endedAt=7), True, False),
])
def test_the_length_the_platform_states_is_compared(tmp_path, doc, used, confirmed):
    result, _ = _check(tmp_path, SHORT, STOPS, doc)
    assert (result["words"]["used"], result["words"]["confirmed"]) == (used, confirmed)
    if not used:
        assert "the recording is 14.0 s long" in result["words"]["reason"]


def test_every_platform_states_a_length():
    assert platform_transcript.retell_length_sec({"duration_ms": 14000}) == 14.0
    assert platform_transcript.retell_length_sec(
        {"start_timestamp": 1700000000000, "end_timestamp": 1700000014000}) == 14.0
    assert platform_transcript.vapi_length_sec({"durationSeconds": 14}) == 14.0
    assert platform_transcript.vapi_length_sec([]) is None


def test_the_same_length_does_not_confirm_times_that_do_not_fit(tmp_path):
    caller, agent, lines, total = _busy()
    path = _wav(tmp_path / "call.wav", caller, agent, total)
    other = [{**ln, "start": (total - ln["start"]) * 0.97} for ln in lines]
    result, _ = autopsy.run_autopsy(path, words={"source": "Vapi", "length_sec": total,
                                                 "lines": other})
    assert result["words"]["confirmed"] is False


def test_few_lines_say_that_they_cannot_confirm_the_call(tmp_path):
    result, _ = _check(tmp_path, SHORT, STOPS, [_c("Yes.")])
    assert "could not be confirmed as this call's: 1 timed line is too few to tell" in autopsy.render_text(result)


def test_a_one_channel_recording_says_the_words_were_not_used(tmp_path):
    path = tmp_path / "mono.wav"
    write_wav(str(path), RATE, [[0.25 * math.sin(i / 5) if i < 3 * RATE else 0.0
                                 for i in range(12 * RATE)]])
    result, _ = autopsy.run_autopsy(str(path), words={"source": "list", "lines": [_c("Yes.", 1)]})
    assert "one mixed channel" in autopsy.render_text(result)


def test_terminal_codes_and_markup_in_the_words_are_harmless(tmp_path):
    result, page = _check(tmp_path, SHORT, STOPS, [_c("<b>stop</b>\x1b[31m now\nnow")])
    assert "\x1b" not in autopsy.render_text(result)
    assert "<b>stop</b>" not in page


# --- the files hotato reads ----------------------------------------------------------

@pytest.mark.parametrize("doc, source", [
    (VAPI, "Vapi"), ({"message": VAPI}, "Vapi"),
    (RETELL, "Retell"), ({"event": "call_ended", "call": RETELL}, "Retell"),
    (ELEVEN, "ElevenLabs"),
    (elevenlabs.conversation_to_call_record(ELEVEN), "hotato call record"),
    ([{"role": "assistant", "text": "Your order has shipped and", "start": 1},
      {"role": "user", "text": "Yes.", "start": 5}], "list"),
    ({"segments": [{"speaker": "caller", "text": "Yes.", "start": 5, "end": 5.4}]}, "list"),
])
def test_every_export_gives_the_same_finding(tmp_path, doc, source):
    result, _ = _check(tmp_path, SHORT + [(12, 12.4)], STOPS, doc)
    assert result["words"]["source"] == source
    assert _reasons(result) == [AGREED]
    inc = next(i for i in result["incidents"] if i.get("reason"))
    assert inc["words"]["said"] == "Yes."
    if source != "list":
        assert inc["words"]["reported_by_platform"]["agent"]["interrupted"] is True
        assert "reported by the platform: " in autopsy.render_text(result)


def test_an_elevenlabs_webhook_is_read_like_the_conversation(tmp_path):
    hook = {"type": "post_call_transcription", "event_timestamp": 1,
            "data": {k: v for k, v in ELEVEN.items() if k != "status"}}
    result, _ = _check(tmp_path, SHORT, STOPS, hook)
    assert result["words"]["source"] == "ElevenLabs" and _reasons(result) == [AGREED]


def test_a_line_spoken_in_several_voices_keeps_its_text():
    doc = {**ELEVEN, "transcript": [{"role": "agent", "message": None, "time_in_call_secs": 1,
                                     "multivoice_message": {"parts": [
                                         {"text": "Shall I", "voice_label": "A"}, {"text": None}, 7,
                                         {"text": "book it?", "voice_label": "B"}]}}]}
    seg, = elevenlabs.conversation_to_call_record(doc)["transcript"]["segments"]
    assert seg["text"] == "Shall I book it?"


@pytest.mark.parametrize("duration, end", [(4.4, 5.4), (4400, 5.4), (0.4, 1.4)])
def test_a_vapi_duration_is_read_in_seconds_or_milliseconds(duration, end):
    seg, = platform_transcript.vapi_segments({"messages": [
        {"role": "bot", "message": "Hi", "secondsFromStart": 1.0, "duration": duration}]})
    assert seg["end"] == pytest.approx(end)


def test_a_file_with_a_byte_order_mark_is_read(tmp_path):
    (tmp_path / "w.json").write_text(json.dumps([_c("Yes.")]), encoding="utf-8-sig")
    assert words.load_words(str(tmp_path / "w.json"))["lines"][0]["text"] == "Yes."


def test_control_characters_in_the_platform_text_are_taken_out(tmp_path):
    line = _a("Your order")
    line["reported_by_platform"] = {"interrupted": True, "original_message": "Your\x1b[31m\norder"}
    result, page = _check(tmp_path, SHORT, STOPS, [line, _c("Yes.")])
    inc = next(i for i in result["incidents"] if i.get("reason"))
    assert inc["words"]["reported_by_platform"]["agent"] == {
        "interrupted": True, "original_message": "Your [31m order"}
    assert "\x1b" not in autopsy.render_text(result) + page


def test_platform_flags_alone_create_no_finding(tmp_path):
    flagged = json.loads(json.dumps(VAPI))
    flagged["artifact"]["messages"][2]["message"] = "Stop."
    flagged["artifact"]["messages"][2]["interrupted"] = True
    result, _ = _check(tmp_path, SHORT, STOPS, flagged)
    assert _reasons(result) == []


def test_the_call_record_keeps_what_the_platform_reported():
    agent, caller = elevenlabs.conversation_to_call_record(ELEVEN)["transcript"]["segments"]
    assert agent["reported_by_platform"] == {
        "interrupted": True, "original_message": "Your order has shipped and arrives Friday."}
    assert caller["reported_by_platform"] == {"ignored_as_backchannel": False}
    assert "reported_by_platform" not in platform_transcript.vapi_segments(VAPI)[1]


@pytest.mark.parametrize("content, why", [
    ("{", "not valid JSON"), ('{"a": 1}', "not a file hotato can read"),
    ('[{"role": "robot", "text": "x", "start": 1}]', "use caller or agent"), ("[1]", "not an object"),
    ('[{"role": "user", "text": "x", "start": "5.0"}]', "line 1: start must be a number of seconds"),
    ('[{"role": "user", "text": "x", "start": 1, "end": "0:05"}]', "line 1: end must be a number"),
    ('[{"role": "user", "text": "x", "start": 1' + "0" * 400 + "}]", "start must be a number"),
    ('[{"role": "user", "text": "x", "start": 1' + "0" * 5000 + "}]", "thousands of digits"),
    ('[{"role": "user", "text": 5, "start": 1}]', "line 1: text must be a string"),
    ('[{"role": "user", "text": "x", "start": 1, "words": 3}]', "line 1: words must be a list"),
    ('[{"role": "user", "text": "x", "start": 1, "words": [{"word": "x", "start": 1}]}]',
     'each entry of words needs "word", "start" and "end"'),
])
def test_an_unreadable_file_is_refused(tmp_path, monkeypatch, capsys, content, why):
    monkeypatch.chdir(tmp_path)
    path = _wav(tmp_path / "call.wav", SHORT, STOPS)
    (tmp_path / "w.json").write_text(content)
    assert cli.main(["check", path, "--words", "w.json"]) == 2
    assert why in capsys.readouterr().err
    assert not (tmp_path / "hotato-output").exists()


@pytest.mark.parametrize("extra", [
    ["--rank"], ["--trust-only"], ["--onset", "5", "--expect", "hold"],
    ["--format", "csv", "--out", "x"], ["--out", "r.html", "--score-yield"]])
def test_modes_that_would_ignore_the_words_refuse_them(tmp_path, monkeypatch, capsys, extra):
    monkeypatch.chdir(tmp_path)
    path = _wav(tmp_path / "call.wav", SHORT, STOPS)
    (tmp_path / "w.json").write_text(json.dumps([_c("Yes.")]))
    try:
        code = cli._dispatch(["check", path, "--words", "w.json", *extra])
    except SystemExit as exc:
        code = exc.code
    except ValueError:
        code = 2
    assert code == 2


def test_a_folder_and_no_recording_refuse_the_words(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "w.json").write_text("[]")
    for argv in (["check", str(tmp_path), "--words", "w.json"], ["check", "--words", "w.json"]):
        assert cli.main(argv) == 2
        assert "--words" in capsys.readouterr().err


# --- privacy, pin, and nothing changed without the option ----------------------------


def _files(root):
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*"))
            if p.is_file()}


FINDINGS = {
    AGREED: (SHORT, STOPS, [_a("zebra talk"), _c("Uh huh")]),
    IGNORED: ([(5, 5.9)], TALKS_ON, [_a("zebra talk"), _c("Hang on a sec")]),
    CUT: ([(1, 3), (4.6, 6.6)], [(3.8, 4.9), (8, 11)],
          [_c("violet walrus and", 1), _a("zebra talk", 3.8), _c("purple", 4.6)]),
}


@pytest.mark.parametrize("flags", [["--handoff"], ["--out", "shared.html"], ["--out", "shared.md"]])
@pytest.mark.parametrize("kind", FINDINGS)
def test_no_kind_of_finding_puts_a_word_in_a_shared_file(tmp_path, monkeypatch, capsys, kind, flags):
    monkeypatch.chdir(tmp_path)
    caller, agent, lines = FINDINGS[kind]
    path = _wav(tmp_path / "call.wav", caller, agent)
    (tmp_path / "w.json").write_text(json.dumps(lines))
    cli._dispatch(["check", path, "--words", "w.json", "--format", "json"])
    assert kind in [i.get("reason") for i in json.loads(capsys.readouterr().out)["incidents"]]
    before = set(_files(tmp_path))
    cli._dispatch(["check", path, "--words", "w.json", *flags])
    capsys.readouterr()
    shared = {k: v for k, v in _files(tmp_path).items() if k not in before}
    assert shared
    for name, data in shared.items():
        for text in (ln["text"] for ln in lines):
            assert text.encode() not in data, name


@pytest.mark.parametrize("flags", [["--handoff"], ["--out", "shared.html"], ["--out", "shared.md"]])
def test_shared_files_hold_no_word_of_the_transcript(tmp_path, monkeypatch, capsys, flags):
    monkeypatch.chdir(tmp_path)
    path = _wav(tmp_path / "call.wav", [(5, 5.4), (9, 9.4)], [(1, 5.4), (7, 13)])
    lines = [_a("zebra talk", 1), _c("Okay.", 5), _c("violet", 9)]
    lines[0]["reported_by_platform"] = {"original_message": "zebra walrus", "interrupted": True}
    (tmp_path / "w.json").write_text(json.dumps(lines))
    assert cli._dispatch(["check", path, "--words", "w.json", "--format", "json", *flags]) == 0
    out = capsys.readouterr().out
    written = {k: v for k, v in _files(tmp_path).items() if k not in ("w.json", "call.wav")}
    assert written
    for name, data in [("stdout", out.encode()), *written.items()]:
        for word in (b"Okay.", b"violet", b"zebra", b"walrus"):
            assert word not in data, name
    assert "the caller only agreed" in out


def test_the_stored_finding_holds_no_words_and_pins_as_a_hold(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    path = _wav(tmp_path / "call.wav", SHORT, STOPS)
    (tmp_path / "w.json").write_text(json.dumps([_c("Okay.")]))
    assert cli._dispatch(["check", path, "--words", "w.json", "--format", "json"]) == 0
    result = json.loads(capsys.readouterr().out)
    stored = (tmp_path / "hotato-output" / f"autopsy-{result['id']}.json").read_text()
    assert "Okay." not in stored and AGREED in stored
    rank = next(i["rank"] for i in result["incidents"] if i.get("reason"))
    assert cli._dispatch(["pin", f"{result['id']}#{rank}", "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["pin"]["expect"] == "hold"


def test_a_stop_in_the_agents_pause_has_no_pin(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    caller, agent, lines, _ = HARD["yes, in the agent's pause between sentences"]
    path = _wav(tmp_path / "call.wav", caller, agent)
    (tmp_path / "w.json").write_text(json.dumps(lines))
    assert cli._dispatch(["check", path, "--words", "w.json", "--format", "json"]) == 0
    result = json.loads(capsys.readouterr().out)
    inc = next(i for i in result["incidents"] if i.get("reason"))
    assert inc["kind_key"] == "barge-in" and inc["eligible_actions"] == {}
    assert cli.main(["pin", inc["id"]]) == 2
    assert "in a pause between two of the agent's sentences" in capsys.readouterr().err
    assert not (tmp_path / "contracts").exists()


def test_a_cut_off_in_a_pause_has_no_pin(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    caller, agent, lines, _ = HARD["said before the pause, unfinished"]
    path = _wav(tmp_path / "call.wav", caller, agent)
    (tmp_path / "w.json").write_text(json.dumps(lines))
    assert cli._dispatch(["check", path, "--words", "w.json", "--format", "json"]) == 0
    result = json.loads(capsys.readouterr().out)
    inc = next(i for i in result["incidents"] if i.get("reason"))
    assert inc["kind_key"] == "talk-over" and inc["eligible_actions"] == {}
    assert cli.main(["pin", inc["id"]]) == 2
    assert not (tmp_path / "contracts").exists()


@pytest.mark.parametrize("fmt", ["text", "json"])
def test_without_the_option_nothing_changes(tmp_path, monkeypatch, capsys, fmt):
    """The words code is not entered, and a run with the option leaves nothing
    behind that a later run without it would show."""
    monkeypatch.chdir(tmp_path)
    path = _wav(tmp_path / "call.wav", SHORT, STOPS)
    (tmp_path / "w.json").write_text(json.dumps([_c("Yes.")]))
    argv = ["check", path, "--format", fmt]
    with monkeypatch.context() as m:
        m.setattr(words, "apply", None)
        m.setattr(words, "load_words", None)
        assert cli._dispatch(argv) == 0
    first, files = capsys.readouterr().out, _files(tmp_path)
    assert "words" not in first.replace("w.json", "")
    assert cli._dispatch([*argv, "--words", "w.json"]) == 0
    assert capsys.readouterr().out != first
    assert cli._dispatch(argv) == 0
    assert capsys.readouterr().out == first and _files(tmp_path) == files


def _read_with_words(tmp_path, monkeypatch, *flags):
    """A call whose only finding a confirmed transcript takes out."""
    monkeypatch.chdir(tmp_path)
    path = _wav(tmp_path / "call.wav", [(5, 6.3)], TALKS_ON)
    doc = {"schema": "hotato.call-record.v1", "duration_sec": 14.0, "transcript": {"segments": [
        {"role": "agent", "text": "zebra talk", "start": 1, "end": 11},
        {"role": "caller", "text": "yeah, okay, right", "start": 5, "end": 6.3}]}}
    (tmp_path / "call.json").write_text(json.dumps(doc))
    return cli._dispatch(["check", path, "--words", "call.json", *flags])


def test_a_handoff_says_what_the_transcript_took_out(tmp_path, monkeypatch, capsys):
    assert _read_with_words(tmp_path, monkeypatch, "--handoff", "shared.html") == 0
    doc = json.loads((tmp_path / "shared.json").read_text())
    page = (tmp_path / "shared.html").read_text()
    took, = doc["words"]["removed"]
    assert doc["incidents"] == [] and doc["words"]["confirmed"]
    assert "Read with a transcript of the call." in page
    assert f"{took['severity']} {took['kind']} at {took['t_sec']:.2f} s" in page
    assert "the caller only agreed" in page and "yeah, okay" not in page + json.dumps(doc)
    # The same command without the transcript lists the finding again.
    assert "--words <transcript>" in doc["how_to_reproduce"] and "--words &lt;transcript&gt;" in page


def test_a_handoff_without_a_transcript_names_none(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    path = _wav(tmp_path / "call.wav", [(13, 13.4)], [(1, 5.4), (6, 11)])
    cli._dispatch(["check", path, "--handoff", "shared.html"])
    page = (tmp_path / "shared.html").read_text()
    assert "transcript of the call" not in page and "--words" not in page


@pytest.mark.parametrize("flags", [["--handoff", "call.html"], ["--handoff", "call.json"],
                                   ["--handoff", "./call.htm"], ["--out", "call.json"], ["--out", "call.wav"]])
def test_no_result_is_written_over_a_file_the_check_reads(tmp_path, monkeypatch, capsys, flags):
    monkeypatch.chdir(tmp_path)
    before = None
    real = cli._refuse_to_overwrite_an_input

    def look(args):
        nonlocal before
        before = _files(tmp_path)
        real(args)
    monkeypatch.setattr(cli, "_refuse_to_overwrite_an_input", look)
    try:
        code = _read_with_words(tmp_path, monkeypatch, *flags)
    except SystemExit as exc:
        code = exc.code
    except ValueError as exc:
        code, said = 2, str(exc)
    else:
        said = capsys.readouterr().err
    assert code == 2 and "which it reads" in said
    assert _files(tmp_path) == before


def _finding_id(tmp_path, monkeypatch):
    """The id in the names that hotato gives its own files for this call."""
    assert _read_with_words(tmp_path, monkeypatch, "--handoff", "first") == 0
    return only((tmp_path / "first").glob("handoff-*.json")).stem


@pytest.mark.parametrize("case", ["folder", "folder link", "no name", "renamed", "local copy"])
def test_a_transcript_survives_a_result_that_would_get_its_name(tmp_path, monkeypatch, capsys, case):
    """The names hotato chooses itself are known only once the call is measured."""
    name = _finding_id(tmp_path, monkeypatch)
    text = (tmp_path / "call.json").read_text()
    words, flags = {
        "folder": (f"h/{name}.json", ["--handoff", "h"]),
        "folder link": (f"h/{name}.json", ["--handoff", "h"]),
        "no name": (f"hotato-output/{name}.json", ["--handoff"]),
        "renamed": ("x-contains-audio.json", ["--include-audio", "--out", "x.json"]),
        "local copy": (f"hotato-output/local/{name.replace('handoff', 'listen')}.html", []),
    }[case]
    (tmp_path / words).parent.mkdir(parents=True, exist_ok=True)
    if case == "folder link":
        (tmp_path / words).symlink_to(tmp_path / "call.json")
    else:
        (tmp_path / words).write_text(text)
    capsys.readouterr()
    assert cli._dispatch(["check", "call.wav", "--words", words, *flags]) == 2
    assert "which it reads" in capsys.readouterr().err
    assert (tmp_path / words).read_text() == text == (tmp_path / "call.json").read_text()
    assert not list(tmp_path.rglob("*.part")) and not list((tmp_path / "h").glob("*.html"))


@pytest.mark.parametrize("flags", [
    ["--onset", "5", "--expect", "hold", "--out", "call.wav"],
    ["--onset", "5", "--expect", "hold", "--dump-frames", "call.wav"],
    ["--onset", "5", "--expect", "hold", "--dump-frames", "./link"],
    ["--score-yield", "--out", "call.wav"],
    ["--format", "csv", "--out", "csv"],
])
def test_a_recording_is_never_replaced_by_a_result(tmp_path, monkeypatch, capsys, flags):
    monkeypatch.chdir(tmp_path)
    path = pathlib.Path(_wav(tmp_path / "call.wav", [(5, 6.3)], TALKS_ON))
    sound = path.read_bytes()
    (tmp_path / "link").symlink_to(path)
    (tmp_path / "csv").mkdir()
    os.link(path, tmp_path / "csv" / "envelope.json")
    assert cli._dispatch(["check", "call.wav", *flags]) == 2
    assert "which it reads" in capsys.readouterr().err
    assert path.read_bytes() == sound and sorted(p.name for p in (tmp_path / "csv").iterdir()) == ["envelope.json"]


def test_a_folder_check_replaces_no_recording_in_it(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "calls").mkdir()
    path = pathlib.Path(_wav(tmp_path / "calls" / "a.wav", [(5, 6.3)], TALKS_ON))
    sound = path.read_bytes()
    assert cli._dispatch(["check", "calls", "--out", "calls/a.wav"]) == 2
    assert "which it reads" in capsys.readouterr().err and path.read_bytes() == sound
    for _ in range(2):                                   # a report beside them, also over the last one
        assert cli._dispatch(["check", "calls", "--out", "calls/report.html"]) != 2


def test_results_may_replace_earlier_results(tmp_path, monkeypatch, capsys):
    for flags in (["--handoff", "h"], ["--handoff"], ["--out", "r.html"], ["--out", "r.md"], []):
        for _ in range(2):
            assert _read_with_words(tmp_path, monkeypatch, *flags) == 0
    assert errors._READS.get() == ()


def test_the_line_for_engineering_keeps_the_transcript(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert _read_with_words(tmp_path, monkeypatch) == 0
    (tmp_path / "my call's.json").write_text((tmp_path / "call.json").read_text())
    capsys.readouterr()
    assert cli._dispatch(["check", "call.wav", "--words", "my call's.json"]) == 0
    line = capsys.readouterr().out.split("to send this call to engineering: ")[1].splitlines()[0]
    argv = shlex.split(line)
    assert argv[0] == "hotato" and argv[3:5] == ["--words", "my call's.json"]
    assert cli._dispatch(argv[1:]) == 0
    doc = json.loads(only((tmp_path / "hotato-output").glob("handoff-*.json")).read_text())
    assert doc["words"]["used"] and doc["incidents"] == []


def test_a_handoff_with_retests_also_names_the_transcript():
    from hotato import handoff
    whole = "hotato check <recording> --caller-channel 1 --agent-channel 0"
    swapped = {"caller_channel": 1, "agent_channel": 0}
    assert handoff._repeat(True, swapped, False) == "Run the retest command on it; "
    assert handoff._repeat(False, swapped, False).endswith(f"To see the same result, run {whole}; ")
    for retest in (True, False):
        assert f"To see the same result, run {whole} --words <transcript>" in handoff._repeat(retest, swapped, True)
    assert "by the sound alone" in handoff._repeat(True, swapped, True)


def test_the_older_report_route_replaces_no_recording(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    path = pathlib.Path(_wav(tmp_path / "call.wav", [(5, 6.3)], TALKS_ON))
    sound = path.read_bytes()
    assert cli._dispatch(["report", "--stereo", "call.wav", "--out", "call.wav"]) == 2
    assert "which it reads" in capsys.readouterr().err and path.read_bytes() == sound


@pytest.mark.parametrize("over", ["res.json", "agent.py"])
def test_a_fix_plan_replaces_neither_the_result_nor_the_config(tmp_path, monkeypatch, capsys, over):
    monkeypatch.chdir(tmp_path)
    _wav(tmp_path / "call.wav", [(5, 6.3)], TALKS_ON)
    cli._dispatch(["check", "call.wav", "--onset", "5", "--expect", "yield", "--format", "json"])
    (tmp_path / "res.json").write_text(capsys.readouterr().out)
    (tmp_path / "agent.py").write_text("allow_interruptions = True\n")
    before = _files(tmp_path)
    argv = ["check", "--fix-plan", "res.json", "--stack", "livekit", "--config", "agent.py"]
    assert cli._dispatch([*argv, "--out", over]) == 2
    assert "which it reads" in capsys.readouterr().err and _files(tmp_path) == before
    assert cli._dispatch([*argv, "--out", "plan.json"]) == 0
