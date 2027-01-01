"""The scan walk's precision defaults, pinned on hand-built activity tracks.

Each case is one situation a listener would not call a problem (or would), and
the default listing must agree. Every threshold is a ScanConfig field (the scan
layer; the scorer's ScoreConfig is untouched), so the same tracks with the
thresholds set to zero list the moment again.
"""
import math
import random
import struct
import wave

import pytest

from hotato import scan
from hotato._engine.vad import VADParams
from hotato.scan import ScanConfig, _scan_vad, scan_tracks

HOP = 0.01


def _track(total_sec, *spans):
    n = int(total_sec / HOP)
    t = [False] * n
    for a, b in spans:
        for i in range(int(a / HOP), min(n, int(b / HOP))):
            t[i] = True
    return t


def _scan(caller, agent, scan_cfg=None, total=None):
    return scan_tracks(caller, agent, HOP, sample_rate=16000,
                       duration_sec=len(caller) * HOP, source="t",
                       scan_cfg=scan_cfg or ScanConfig(), overlap_derivable=True)


def _kinds(res):
    return [c["kind"] for c in res["candidates"]]


OFF = ScanConfig.legacy()


def test_backchannel_the_agent_talks_through_is_not_listed():
    agent = _track(20, (1, 15))
    caller = _track(20, (5.0, 5.5))
    assert _kinds(_scan(caller, agent)) == []
    assert "overlap_while_agent_talking" in _kinds(_scan(caller, agent, OFF))


def test_clean_cut_in_the_agent_yields_to_is_not_listed():
    agent = _track(20, (1, 5.4), (9, 15))
    caller = _track(20, (5.0, 7.5))
    assert "overlap_while_agent_talking" not in _kinds(_scan(caller, agent))
    assert "overlap_while_agent_talking" in _kinds(_scan(caller, agent, OFF))


def test_long_cut_in_the_agent_talks_on_through_is_listed():
    agent = _track(20, (1, 9))
    caller = _track(20, (5.0, 7.5))
    assert "overlap_while_agent_talking" in _kinds(_scan(caller, agent))


def test_an_agent_stopping_for_one_short_word_is_a_note_not_an_incident():
    # "Stop." and "Yes." measure the same: right for one, wrong for the other.
    agent = _track(20, (1, 5.3), (9, 15))
    caller = _track(20, (5.0, 5.3))
    res = _scan(caller, agent)
    assert "overlap_while_agent_talking" not in _kinds(res)
    assert [(s["t_sec"], s["after_sec"]) for s in res["short_stops"]] == [(5.0, 0.3)]
    assert res["short_overlaps"] == []
    note, = [n for n in scan.signal_lines(res) if "one short word" in n]
    assert "not counted" in note and "listen at 5.00 s" in note


def test_a_word_and_a_comma_pause_before_a_sentence_is_not_a_one_word_stop():
    # "No, | that is not what I asked": the agent stops during the pause.
    agent = _track(20, (1, 5.4), (12, 15))
    comma = _scan(_track(20, (5.0, 5.3), (5.8, 7.5)), agent)
    assert comma["short_stops"] == [] and _overlaps(comma["candidates"]) == []
    # Two single words a moment apart are still one word each time.
    twice = _scan(_track(20, (5.0, 5.3), (5.8, 6.1)), agent)
    assert [s["t_sec"] for s in twice["short_stops"]] == [5.0]
    # ... unless they lead to a sentence: "no, | wait, | that is not ..."
    chain = _scan(_track(20, (5.0, 5.3), (5.8, 6.1), (6.6, 8.6)), agent)
    assert chain["short_stops"] == [] and _overlaps(chain["candidates"]) == []
    # A new turn after a real silence does not make the word a sentence.
    later = _scan(_track(20, (5.0, 5.3), (6.5, 8.5)), agent)
    assert [s["t_sec"] for s in later["short_stops"]] == [5.0]


@pytest.mark.parametrize("starts, stops, listed", [
    (5.1, 5.7, 0),      # both begin at once, the agent gives way
    (5.1, 7.0, 1),      # both begin at once, the agent talks on
    (5.2, 5.8, 0),      # the last moment that is not yet a reaction
    (5.21, 5.8, 1),
    (5.4, 6.0, 1),      # the caller was already talking when the agent began
])
def test_an_agent_that_began_with_the_caller_and_gave_way_is_not_listed(starts, stops, listed):
    caller = _track(20, (5.0, 9.0))
    agent = _track(20, (1, 3), (starts, stops), (11, 15))
    assert len(_overlaps(_scan(caller, agent)["candidates"])) == listed


def test_a_stop_for_the_second_of_two_words_keeps_its_note():
    # The first word, which the agent talked through, is within a second of it.
    # (Agent runs here end 0.15 s late, the activity track's tail pad.)
    res = _scan(_track(14, (5.0, 5.4), (5.9, 6.2)), _track(14, (2, 6.65), (10, 11)))
    assert _overlaps(res["candidates"]) == []
    assert [s["t_sec"] for s in res["short_stops"]] == [5.9]


@pytest.mark.parametrize("second, listed", [((5.9, 6.31), True), ((5.9, 6.2), False)])
def test_two_pieces_a_comma_apart_are_not_one_short_word(second, listed):
    # 0.63 s and 0.41 s make 1.04 s, longer than a backchannel: the agent
    # talked 1.36 s into it. 0.63 s and 0.30 s could still be "yeah, okay".
    res = _scan(_track(14, (5.0, 5.63), second), _track(14, (3, 6.51), (10, 11)))
    assert [c["t_sec"] for c in _overlaps(res["candidates"])] == ([5.0] if listed else [])
    assert [s["t_sec"] for s in res["short_stops"]] == ([] if listed else [5.9])


def test_a_start_over_a_caller_who_only_paused_at_a_comma_is_listed():
    # The caller's turn began at 2.0 s; the resumption at 5.4 s is no new start.
    agent = _track(14, (0.2, 1.0), (5.5, 6.1), (10, 11))
    listed, = _overlaps(_scan(_track(14, (2.0, 5.0), (5.4, 8.5)), agent)["candidates"])
    assert (listed["kind"], listed["t_sec"]) == ("agent_start_during_caller", 5.5)
    # After a turn end it is one: both begin at once and the agent gives way.
    assert _overlaps(_scan(_track(14, (2.0, 4.6), (5.4, 8.5)), agent)["candidates"]) == []


@pytest.mark.parametrize("then", [(), (5.9, 7.2)])
def test_an_agent_that_stopped_for_a_noise_is_listed(tmp_path, then):
    # ... whether or not the caller speaks right after the noise.
    # The same 0.4 s sound, once with a voice's pitch and once as a crackle.
    rng = random.Random(7)
    sounds = {"voice": lambda i: 0.3 * math.sin(2 * math.pi * 150 * i / 16000),
              "noise": lambda i: 0.3 * rng.uniform(-1, 1)}
    found = {}
    for name, sound in sounds.items():
        rows = []
        for i in range(16000 * 12):
            t = i / 16000
            c = (sound(i) if 5.0 <= t < 5.4 else
                 sounds["voice"](i) if then and then[0] <= t < then[1] else 0.0)
            a = 0.3 * math.sin(2 * math.pi * 210 * i / 16000) if 1 <= t < 5.5 or 9 <= t < 11 else 0.0
            rows.append((c, a))
        path = tmp_path / f"{name}.wav"
        with wave.open(str(path), "wb") as w:
            w.setnchannels(2)
            w.setsampwidth(2)
            w.setframerate(16000)
            w.writeframes(b"".join(struct.pack("<hh", int(c * 32767), int(a * 32767)) for c, a in rows))
        found[name] = scan.scan_recording(str(path))
    assert _overlaps(found["voice"]["candidates"]) == []
    assert len(found["voice"]["short_stops"]) == (0 if then else 1)
    listed, = _overlaps(found["noise"]["candidates"])
    assert listed["t_sec"] == pytest.approx(5.0, abs=0.03) and "listed" not in listed
    assert found["noise"]["short_stops"] == []


def test_short_bursts_the_agent_talks_through_are_not_listed_even_when_repeated():
    # Backchannels come in runs ("mm-hm ... yeah"), so a second short burst within
    # a few seconds is not evidence of a re-attempt: on the held-out calls the
    # re-attempt cue added far more false alarms than it recovered, and it is not
    # used. A quiet interruption the agent talks over is a documented miss.
    agent = _track(20, (1, 15))
    caller = _track(20, (5.0, 5.4), (7.0, 7.4))
    assert _kinds(_scan(caller, agent)) == []
    assert "overlap_while_agent_talking" in _kinds(_scan(caller, agent, OFF))


def test_slow_yield_to_a_one_word_burst_is_listed_whatever_its_length():
    # "Stop." : 0.3 s of caller speech, the agent stops 1.2 s in and stays quiet.
    agent = _track(20, (1, 6.2), (7.5, 15))
    caller = _track(20, (5.0, 5.3))
    cands = _scan(caller, agent)["candidates"]
    assert [c["kind"] for c in cands] == ["overlap_while_agent_talking"]
    assert cands[0]["agent_reaction"]["after_sec"] > 0.75


def test_agent_pause_at_a_sentence_boundary_after_a_backchannel_is_not_a_yield():
    # The same burst, but the agent only pauses 0.35 s between sentences.
    agent = _track(20, (1, 6.2), (6.55, 15))
    caller = _track(20, (5.0, 5.3))
    assert _kinds(_scan(caller, agent)) == []


def test_agent_start_with_under_min_overlap_is_not_listed():
    caller = _track(20, (2.0, 6.0))
    agent = _track(20, (5.9, 12.0))
    assert "agent_start_during_caller" not in _kinds(_scan(caller, agent))
    assert "agent_start_during_caller" in _kinds(_scan(caller, agent, OFF))


def test_caller_pause_then_resume_is_not_a_slow_reply():
    # 1.4 s pause inside one caller turn; the agent answers 3.8 s after the
    # last word. The pause alone must not read as 3-5 s of dead air.
    caller = _track(30, (2.0, 4.0), (5.4, 8.0))
    agent = _track(30, (11.8, 16.0))
    gaps = [c for c in _scan(caller, agent)["candidates"]
            if c["kind"] == "long_response_gap"]
    assert len(gaps) == 1
    assert gaps[0]["t_sec"] == 8.0
    assert gaps[0]["durations"]["gap_sec"] > 3.5


def test_breath_inside_a_sentence_is_one_turn():
    caller = _track(30, (2.0, 4.0), (4.5, 8.0))
    agent = _track(30, (11.8, 16.0))
    cands = _scan(caller, agent)["candidates"]
    assert [c["t_sec"] for c in cands if c["kind"] == "long_response_gap"] == [8.0]


def test_silence_to_the_end_of_a_short_tail_is_not_an_agent_that_stopped():
    agent = _track(20, (1, 9))
    caller = _track(20)
    assert _kinds(_scan(caller, agent)) == []
    long_tail = _scan(_track(40), _track(40, (1, 9)))
    assert _kinds(long_tail) == ["agent_stop_no_caller"]


def test_faint_blip_is_not_speech_with_the_adaptive_gate():
    # Speech near -20 dBFS and a blip near -55 dBFS on a channel that is
    # silent otherwise: the fixed -60 dB gate calls the blip active. The gate
    # lives in the scan layer; the engine's energy_vad is the scorer's, untouched.
    hop = 0.01
    rms = [10 ** (-100 / 20)] * 600
    for i in range(100, 200):
        rms[i] = 10 ** (-20 / 20)
    for i in range(400, 410):
        rms[i] = 10 ** (-55 / 20)
    off = ScanConfig(speech_range_db=None)
    on = ScanConfig(speech_range_db=30.0)
    assert _scan_vad(rms, hop, VADParams(), off).active[405]
    assert not _scan_vad(rms, hop, VADParams(), on).active[405]
    assert _scan_vad(rms, hop, VADParams(), on).active[150]


def test_scorer_vad_has_no_scan_parameters():
    # The scorer's VAD and config carry no scan-only field (the vendored engine
    # stays byte-identical to upstream; see test_engine_parity).
    from hotato._engine.score import ScoreConfig
    assert not hasattr(VADParams(), "speech_range_db")
    assert not [f for f in vars(ScoreConfig()) if f.startswith("scan_")]


def test_a_noise_spike_on_the_caller_channel_does_not_cut_a_response_gap_short():
    # The caller finishes at 4.0 s; a 20 ms spike at 5.0 s (a click, not speech)
    # must not read as the caller speaking again and shorten the 8 s wait.
    caller = _track(30, (2.0, 4.0), (5.0, 5.02))
    agent = _track(30, (12.0, 16.0))
    gaps = [c for c in _scan(caller, agent)["candidates"]
            if c["kind"] == "long_response_gap"]
    assert len(gaps) == 1
    assert gaps[0]["t_sec"] == 4.0
    assert gaps[0]["durations"]["gap_sec"] == 8.0


def test_unlisted_moments_are_kept_as_evidence_not_incidents():
    # A backchannel the agent talks through and a cut-in it yields to promptly
    # are not listed, but they stay in the output under "unlisted", marked
    # "listed": false, for checks that judge a yield or a hold.
    held = _scan(_track(20, (5.0, 5.5)), _track(20, (1, 15)))
    assert held["candidates"] == [] and held["total_candidates"] == 0
    [u] = held["unlisted"]
    assert u["kind"] == "overlap_while_agent_talking" and u["listed"] is False
    assert u["t_sec"] == 5.0 and u["agent_reaction"]["went_silent_within_search"] is False
    yielded = _scan(_track(20, (5.0, 7.5)), _track(20, (1, 5.4), (9, 15)))
    assert "overlap_while_agent_talking" not in _kinds(yielded)
    [u] = yielded["unlisted"]
    assert u["listed"] is False and u["agent_reaction"]["went_silent_within_search"] is True
    assert "_salience" not in u
    # a listed moment is never repeated as unlisted evidence
    listed = _scan(_track(20, (5.0, 7.5)), _track(20, (1, 9)))
    assert _kinds(listed) == ["overlap_while_agent_talking"] and listed["unlisted"] == []


def test_agent_comma_pause_inside_a_talk_over_is_one_talk_over():
    # The caller cuts in at 2.0 s for 2.5 s; the agent talks on through it with
    # a 0.12 s comma pause at 3.0 s. One talk-over, measured across the pause;
    # the agent's run after the pause is not a fresh start.
    caller = _track(10, (2.0, 4.5))
    agent = _track(10, (0.5, 3.0), (3.12, 8.0))
    cands = _scan(caller, agent)["candidates"]
    assert [c["kind"] for c in cands] == ["overlap_while_agent_talking"]
    assert cands[0]["t_sec"] == 2.0
    assert cands[0]["durations"]["overlap_sec"] == 2.5


def test_caller_pause_inside_a_turn_the_agent_talks_over_is_one_talk_over():
    # The mirror case: the caller holds the floor from 1.0 s, the agent starts
    # over them at 2.0 s, and the caller pauses 0.12 s at 3.0 s. The caller's
    # resumed run is the same turn, not a fresh barge-in.
    caller = _track(10, (1.0, 3.0), (3.12, 4.5))
    agent = _track(10, (2.0, 8.0))
    cands = _scan(caller, agent)["candidates"]
    assert [c["kind"] for c in cands] == ["agent_start_during_caller"]
    assert cands[0]["t_sec"] == 2.0
    assert cands[0]["durations"]["overlap_sec"] == 2.5


def test_a_short_hello_in_dead_air_does_not_split_the_wait():
    # The caller finishes at 3.0 s, says "hello?" (0.5 s) at 6.0 s, and the
    # agent answers at 12.0 s: one 9 s wait, not a 3 s and a 5.5 s one.
    caller = _track(16, (1.0, 3.0), (6.0, 6.5))
    agent = _track(16, (12.0, 14.0))
    gaps = [c for c in _scan(caller, agent)["candidates"]
            if c["kind"] == "long_response_gap"]
    assert len(gaps) == 1
    assert gaps[0]["t_sec"] == 3.0
    assert gaps[0]["durations"]["gap_sec"] == 9.0


def test_gap_is_reported_from_the_last_frame_of_energy():
    # The padded caller track carries a 0.2 s detector tail; the gap and its
    # time are read from the trimmed track, so the tail is not counted.
    caller, trimmed = _track(16, (1.0, 3.2)), _track(16, (1.0, 3.0))
    agent = _track(16, (6.0, 8.0))
    res = scan_tracks(caller, agent, HOP, sample_rate=16000, duration_sec=16.0,
                      source="t", scan_cfg=ScanConfig(), overlap_derivable=True,
                      caller_trimmed=trimmed, agent_trimmed=agent)
    [g] = [c for c in res["candidates"] if c["kind"] == "long_response_gap"]
    assert g["t_sec"] == 3.0 and g["durations"]["gap_sec"] == 3.0


def test_agent_starting_in_a_caller_pause_is_one_talk_over():
    # The caller pauses 0.2 s at 3.0 s mid-turn; the agent starts at 3.05 s,
    # inside that pause, and the caller resumes over it until 4.5 s. That is
    # the agent starting over the caller (one talk-over, measured across the
    # pause), not a missed moment and not a caller barge-in.
    caller = _track(10, (1.0, 3.0), (3.2, 4.5))
    agent = _track(10, (3.05, 8.0))
    cands = _scan(caller, agent)["candidates"]
    assert [c["kind"] for c in cands] == ["agent_start_during_caller"]
    assert cands[0]["t_sec"] == 3.05
    assert cands[0]["durations"]["overlap_sec"] == 1.45
    assert cands[0]["durations"]["caller_kept_talking_sec"] == 1.45
    # a pause longer than burst_bridge_sec ends the caller's turn: an agent
    # that starts in it is not starting over the caller
    caller = _track(10, (1.0, 3.0), (3.5, 4.5))
    agent = _track(10, (3.3, 8.0))
    assert "agent_start_during_caller" not in _kinds(_scan(caller, agent))


@pytest.mark.parametrize("rate", [8000, 16000])
@pytest.mark.parametrize("stop, listed", [(0.62, False), (0.70, False), (0.85, True)])
def test_a_prompt_stop_is_judged_on_the_time_it_reports(tmp_path, rate, stop, listed):
    # 0.62 s was listed as a barge-in: the 0.75 s limit was held against a stop
    # time with the activity track's tail pad in it.
    import math
    import struct
    import wave

    def tone(t, spans, hz):
        on = any(a <= t < b for a, b in spans)
        swing = 0.55 + 0.45 * math.sin(2 * math.pi * hz / 60 * t)
        return int(9000 * swing * math.sin(2 * math.pi * hz * t)) if on else 0

    path = str(tmp_path / "stop.wav")
    with wave.open(path, "wb") as w:
        w.setparams((2, 2, rate, 0, "NONE", "NONE"))
        w.writeframes(b"".join(
            struct.pack("<hh", tone(i / rate, [(3.0, 5.0)], 190), tone(i / rate, [(0.5, 3.0 + stop)], 130))
            for i in range(6 * rate)))
    res = scan.scan_recording(path)
    rows = {True: res["candidates"], False: res["unlisted"]}
    hit, = [c for c in rows[listed] if c["kind"] == "overlap_while_agent_talking"]
    assert not [c for c in rows[not listed] if c["kind"] == "overlap_while_agent_talking"]
    assert hit["agent_reaction"]["after_sec"] == pytest.approx(stop, abs=0.04)


def _record(tmp_path, caller, agent, *, rate=16000, leak=0.0, noise=(), total=None):
    """A two-channel WAV of two made voices: a pitch, its overtones and
    syllables of uneven length. ``leak`` puts each voice on the other's channel
    too; ``noise`` is a list of (start, end) crackles on the caller's channel."""
    import math
    import random
    import struct
    import wave

    n = int((total or max(b for _, b in caller + agent) + 1.5) * rate)

    def voice(spans, hz, seed):
        rng, out = random.Random(seed), [0.0] * n
        for a, b in spans:
            t = a
            while t < b:
                end = min(b, t + rng.uniform(0.09, 0.24))
                loud = rng.uniform(0.35, 1.0)
                for i in range(int(t * rate), min(n, int(end * rate))):
                    x = 2 * math.pi * hz * i / rate
                    out[i] = loud * (math.sin(x) + 0.5 * math.sin(2 * x) + 0.3 * math.sin(3 * x))
                t = end
        return out

    c, a = voice(caller, 190, 3), voice(agent, 120, 8)
    rng = random.Random(5)
    crackle = [0.0] * n
    for s, e in noise:
        for i in range(int(s * rate), int(e * rate)):
            crackle[i] = rng.gauss(0, 0.35)
    path = str(tmp_path / "call.wav")
    with wave.open(path, "wb") as w:
        w.setparams((2, 2, rate, 0, "NONE", "NONE"))
        w.writeframes(b"".join(
            struct.pack("<hh", int(9000 * (c[i] + leak * a[i] + crackle[i])), int(9000 * (a[i] + leak * c[i])))
            for i in range(n)))
    return path


OVERLAPS = ("overlap_while_agent_talking", "agent_start_during_caller")


def _overlaps(rows):
    return [c for c in rows if c["kind"] in OVERLAPS]


@pytest.mark.parametrize("pause, stops", [(0.3, 0), (0.8, 1)])
def test_a_breath_near_the_limit_is_not_a_stop(pause, stops):
    # A 0.3 s word; the agent goes quiet 0.68 s after it began, for a breath or
    # for good (0.15 s tail pad on the activity track).
    n = 6.0
    res = scan_tracks(
        _track(n, (2.0, 2.45)), _track(n, (0.5, 2.83), (2.68 + pause + 0.15, 5.0)), HOP,
        sample_rate=16000, duration_sec=n, source="t", scan_cfg=ScanConfig(), overlap_derivable=True,
        caller_trimmed=_track(n, (2.0, 2.3)),
        agent_trimmed=_track(n, (0.5, 2.68), (2.68 + pause + 0.15, 5.0)))
    assert len(res["short_stops"]) == stops and _overlaps(res["candidates"]) == []


def test_two_leaks_do_not_invent_an_interruption(tmp_path):
    # Each voice 15 dB down on the other's channel: the first leak found hid the
    # second when the caller talked more than the agent, and every agent turn
    # was listed as talking over the caller.
    path = _record(tmp_path, [(0.4, 4.6), (7.0, 11.2), (13.6, 17.4)],
                   [(5.1, 6.6), (11.7, 13.2), (17.9, 19.4)], leak=0.178)
    res = scan.scan_recording(path)
    assert not _overlaps(res["candidates"])
    assert {f["channel"] for f in res["signal_check"]["faults"] if f["code"] == "crosstalk"} == {"caller", "agent"}


@pytest.mark.parametrize("rate", [8000, 16000])
def test_a_crackle_is_not_a_caller(tmp_path, rate):
    agent, noise = [(0.5, 9.0)], [(3.0, 4.4)]
    path = _record(tmp_path, [(10.0, 12.0)], agent, rate=rate, noise=noise)
    res = scan.scan_recording(path)
    assert not _overlaps(res["candidates"])
    kept, = _overlaps(res["unlisted"])
    assert kept["caller_voice"] is False and kept["listed"] is False
    # The same stretch spoken by the caller is the missed interruption it is.
    path = _record(tmp_path, noise + [(10.0, 12.0)], agent, rate=rate)
    assert len(_overlaps(scan.scan_recording(path)["candidates"])) == 1


def test_an_agent_that_stops_for_a_crackle_stays_listed(tmp_path):
    path = _record(tmp_path, [(10.0, 12.0)], [(0.5, 3.95)], noise=[(3.0, 4.4)])
    hit, = _overlaps(scan.scan_recording(path)["candidates"])
    assert hit["agent_reaction"]["after_sec"] == pytest.approx(0.95, abs=0.05)


def test_agent_comes_in_just_before_the_caller_breathes():
    # 0.15 s of overlap, a 0.18 s breath, then 1.2 s more over the agent.
    caller = _track(6.0, (0.30, 1.56), (1.74, 2.95))
    res = _scan(caller, _track(6.0, (1.41, 4.0)))
    hit, = _overlaps(res["candidates"])
    assert hit["kind"] == "agent_start_during_caller"
    assert hit["durations"]["overlap_sec"] == pytest.approx(1.54, abs=0.02)
    # A caller who really had finished is not talked over.
    assert not _overlaps(_scan(_track(6.0, (0.30, 1.56)), _track(6.0, (1.41, 4.0)))["candidates"])


def _hesitant_agent(first, pause, least):
    # The caller talks from 0.5 to 3.7 s. The agent comes in at 1.4 s, says
    # ``first`` seconds, pauses, and talks on over the caller (times in frames).
    n, caller, agent = 700, [False] * 700, [False] * 700
    caller[50:370] = [True] * 320
    agent[140:140 + first] = [True] * first
    agent[140 + first + pause:650] = [True] * (510 - first - pause)
    return [c for c in scan_tracks(
        caller, agent, HOP, sample_rate=16000, duration_sec=n * HOP, source="t",
        scan_cfg=ScanConfig(min_overlap_sec=least))["candidates"]
        if c["kind"] == "agent_start_during_caller"]


@pytest.mark.parametrize("least", [0.20, 0.25, 0.30])
@pytest.mark.parametrize("first", [5, 10, 15, 19, 20, 21, 24, 25, 26, 29, 30, 31, 50])
def test_an_agent_that_hesitates_after_its_first_sound_is_listed(first, least):
    # Whatever the length of the hesitation: 0.05 to 0.60 s.
    for pause in range(5, 61):
        hits = _hesitant_agent(first, pause, least)
        assert hits, (first, pause)
        if pause <= 25:
            # Up to burst_bridge_sec it is one start, dated from its first sound.
            assert [c["t_sec"] for c in hits] == [1.4]
            assert hits[0]["durations"]["overlap_sec"] == 2.3


@pytest.mark.parametrize("pause", [0.15, 0.20, 0.27])
def test_a_hesitating_agent_is_listed_in_a_recording(tmp_path, pause):
    path = _record(tmp_path, [(0.5, 3.7)], [(1.4, 1.6), (1.6 + pause, 7.0)])
    hit, = _overlaps(scan.scan_recording(path)["candidates"])
    assert hit["kind"] == "agent_start_during_caller"


@pytest.mark.parametrize("agent", [
    [(2.0, 2.2)],                          # one short sound over the caller
    [(2.0, 2.1), (2.3, 2.4)],              # two, 0.2 s of sound together
    [(2.0, 2.1), (2.3, 2.4), (2.8, 2.9)],  # the third is another start
    [(3.8, 3.9), (4.1, 7.0)],              # over the caller's last 0.1 s only
    [(3.85, 3.95), (4.1, 7.0)],            # the same, and the rest is a reply
])
def test_short_sounds_over_the_caller_are_still_not_listed(agent):
    assert _overlaps(_scan(_track(8, (0.5, 3.9)), _track(8, *agent))["candidates"]) == []


def test_the_pause_of_a_hesitating_agent_is_not_counted_as_overlap():
    # 0.1 s, a 0.2 s pause, then 0.10 or 0.20 s more before the caller ends.
    def hits(end):
        return _overlaps(_scan(_track(8, (0.5, end)), _track(8, (2.0, 2.1), (2.3, 6.0)))["candidates"])
    assert hits(2.40) == [] and len(hits(2.50)) == 1


@pytest.mark.parametrize("copy, echo", [(0.1, False), (0.9, True), (None, True)])
def test_one_late_stop_is_an_echo_only_when_the_waves_match(copy, echo):
    # One exchange: the loudness of two steady voices looks alike at some delay,
    # and the caller came in 1.3 s after the agent. Without audio, the caveat stays.
    agent, caller = _track(5.0, (0.3, 2.7)), _track(5.0, (1.6, 3.2))
    rms_c, rms_a = ([0.1 if on else 0.001 for on in track] for track in (caller, agent))
    res = scan_tracks(caller, agent, HOP, sample_rate=16000, duration_sec=5.0, source="t",
                      scan_cfg=ScanConfig(), overlap_derivable=True, rms_c=rms_c, rms_a=rms_a,
                      copy_corr=None if copy is None else lambda *_: copy)
    assert ("echo_correlated_activity" in _kinds(res)) is echo
    assert "overlap_while_agent_talking" in _kinds(res)


def test_wave_match_tells_an_echo_from_a_person(tmp_path):
    # The agent's own voice, 0.2 s late and 20 dB down, audible only from 2.0 s.
    import struct
    import wave

    path = _record(tmp_path, [(2.0, 3.2)], [(0.5, 3.5)])
    assert scan._copy_corr(path, 0, 1, 200, 320, HOP, 0.5) < scan.MAX_STRANGER_CORR
    with wave.open(path) as w:
        params, data = w.getparams(), w.readframes(w.getnframes())
    agent = struct.unpack(f"<{len(data) // 2}h", data)[1::2]
    late = [0 if i < 2.0 * 16000 else agent[i - 3200] // 10 for i in range(len(agent))]
    with wave.open(path, "wb") as w:
        w.setparams(params)
        w.writeframes(b"".join(struct.pack("<hh", *pair) for pair in zip(late, agent)))
    assert scan._copy_corr(path, 0, 1, 200, 320, HOP, 0.5) > 0.9


def _talk_over(caller_spans, voiced, floor=None):
    """An agent that comes in at 1.4 s; ``voiced`` says which frames hold a
    voice, ``floor`` is the background under the caller's 0.1."""
    caller = _track(8.0, *caller_spans)
    return scan_tracks(caller, _track(8.0, (1.4, 6.0)), HOP, sample_rate=16000, duration_sec=8.0,
                       source="t", scan_cfg=ScanConfig(), overlap_derivable=True,
                       rms_c=None if floor is None else [0.1 if on else floor for on in caller],
                       caller_voice=lambda at: any(voiced(i * HOP) for i in at))


def test_a_word_that_ends_without_a_pitch_is_still_a_word():
    # Only the end of the word lies under the agent, and it holds no pitch.
    assert len(_overlaps(_talk_over([(0.9, 1.75)], lambda t: t < 1.3)["candidates"])) == 1
    assert not _overlaps(_talk_over([(0.9, 1.75)], lambda t: False)["candidates"])


def test_a_long_sound_without_a_pitch_stays_listed():
    # A whisper has no pitch either.
    assert len(_overlaps(_talk_over([(0.9, 3.2)], lambda t: False)["candidates"])) == 1


@pytest.mark.parametrize("floor, listed", [(0.001, 0), (0.03, 1)])
def test_a_voice_in_noise_is_not_taken_for_noise(floor, listed):
    # The background hides the pitch of a voice 10 dB above it.
    assert len(_overlaps(_talk_over([(0.9, 1.75)], lambda t: False, floor)["candidates"])) == listed


def test_a_wait_is_listed_on_the_length_it_reports():
    # 2.07 s was reported and not listed: the 2.0 s limit was held against the
    # wait without the caller track's tail pad.
    def waits(gap, total=6.0):
        caller, agent = _track(total, (0.3, 1.70)), _track(total, (1.55 + gap, 5.5))
        res = scan_tracks(caller, agent, HOP, sample_rate=16000, duration_sec=total, source="t",
                          scan_cfg=ScanConfig(), overlap_derivable=True,
                          caller_trimmed=_track(total, (0.3, 1.55)))
        return [c["durations"]["gap_sec"] for c in res["candidates"] if c["kind"] == "long_response_gap"]

    assert waits(2.07) == [pytest.approx(2.07, abs=0.011)]
    assert waits(1.97) == []
    # The recording just ends 2.07 s after the caller: nobody waited that long.
    assert waits(9.0, total=3.62) == []


def _wait_incident(agent_spans, caller_spans, total):
    from hotato import autopsy, fixline

    res = scan_tracks(_track(total, *caller_spans), _track(total, *agent_spans), HOP,
                      sample_rate=16000, duration_sec=total, source="t",
                      scan_cfg=ScanConfig(), overlap_derivable=True)
    inc = next(i for i in autopsy.incidents_from_candidates(res["candidates"])
               if i["scan_kind"] == "long_response_gap")
    return inc, fixline.fix_for(inc, "vapi"), autopsy._headline(inc)


def _card_title(inc):
    from hotato import autopsy_view

    return autopsy_view._title({"representative": inc, "members": [inc]})


def _pin_refusal(inc):
    from hotato import incident_actions as rule

    with pytest.raises(rule.ActionRefused) as exc:
        rule.check_action(rule.normalize(inc), "pin", None, [])
    return exc.value.message


def test_a_wait_without_a_reply_claims_no_reply_time():
    # The recording ends 2.7 s after the caller: nobody replied, so no reply
    # took 2.7 s, and no setting is blamed for it.
    inc, fix, headline = _wait_incident([(0.25, 1.8)], [(2.3, 4.3)], 7.0)
    assert "respond" not in inc["plain_english"] and "took" not in headline
    assert "did not speak again before the recording ended" in inc["plain_english"]
    assert fix is None
    assert _card_title(inc).endswith("and the recording ended with no answer")
    assert "to reply" not in _pin_refusal(inc)


@pytest.mark.parametrize("total, severity", [(7.0, "WARNING"), (12.0, "CRITICAL")])
def test_a_wait_without_a_reply_says_that_the_call_may_have_been_over(total, severity):
    # A goodbye and an agent that died sound the same: the finding stays, and
    # its text names both.
    inc, fix, _ = _wait_incident([(0.25, 1.8)], [(2.3, 4.3)], total)
    assert inc["severity"] == severity and fix is None
    assert "after a goodbye, this is only the recording running on" in inc["plain_english"]


def test_a_wait_the_caller_ends_is_not_a_reply():
    inc, fix, headline = _wait_incident([(0.25, 1.8), (9.5, 11.0)], [(2.3, 4.3), (7.0, 9.0)], 11.5)
    assert "spoke again before the agent" in inc["plain_english"]
    assert "spoke again before the agent" in headline
    assert _card_title(inc).endswith("and spoke again before the agent")
    assert "to reply" not in _pin_refusal(inc)
    assert "had not replied" in fix["why"]
    # The same when the recording ends before the agent speaks again.
    inc, _, _ = _wait_incident([(0.25, 1.8)], [(2.3, 4.3), (7.0, 9.0)], 9.5)
    assert _card_title(inc).endswith("and spoke again before the agent")


def test_a_reply_keeps_its_time():
    inc, fix, headline = _wait_incident([(0.25, 1.8), (7.0, 9.0)], [(2.3, 4.3)], 9.5)
    assert "took 2.70 s to respond" in inc["plain_english"] and "took 2.70 s" in headline
    assert "took 2.70 s to reply" in fix["why"]


@pytest.mark.parametrize("total, words", [
    (4.0, "recording ended 1.71s later, with no lasting stop by the agent"),
    (8.0, "agent did not go silent within 3.0s")])
def test_a_stop_is_not_denied_past_the_end_of_the_recording(total, words):
    res = scan_tracks(_track(total, (2.3, 8.0)), _track(total, (0.25, 8.0)), HOP,
                      sample_rate=16000, duration_sec=total, source="t",
                      scan_cfg=ScanConfig(), overlap_derivable=True)
    (c,) = _overlaps(res["candidates"])
    assert words in scan.candidate_detail(c)
    assert ("within 3.0 s" in scan.candidate_plain_english(c)) is (total == 8.0)


@pytest.mark.parametrize("caller, agent, total, gone, there", [
    ((2.3, 4.3), (0.25, 1.8), 7.0, ["slow reply", "agent answering"], "no reply"),
    ((2.3, 4.0), (0.25, 4.0), 4.0, ["did not stop within 3 s"], "with no lasting stop by the agent")])
def test_the_report_page_does_not_go_past_the_recording(tmp_path, monkeypatch, caller, agent,
                                                        total, gone, there):
    from hotato import cli

    path = _record(tmp_path, [caller], [agent], total=total)
    monkeypatch.chdir(tmp_path)
    cli._dispatch(["check", path, "--out", "r.html"])
    page = (tmp_path / "r.html").read_text(encoding="utf-8")
    assert there in page and not [words for words in gone if words in page]
