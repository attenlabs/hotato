"""The scan walk's precision defaults, pinned on hand-built activity tracks.

Each case is one situation a listener would not call a problem (or would), and
the default listing must agree. Every threshold is a ScoreConfig field, so the
same tracks with the thresholds set to zero list the moment again.
"""
from hotato._engine.score import ScoreConfig
from hotato._engine.vad import VADParams, energy_vad
from hotato.scan import scan_tracks

HOP = 0.01


def _track(total_sec, *spans):
    n = int(total_sec / HOP)
    t = [False] * n
    for a, b in spans:
        for i in range(int(a / HOP), min(n, int(b / HOP))):
            t[i] = True
    return t


def _scan(caller, agent, cfg=None, total=None):
    return scan_tracks(caller, agent, HOP, sample_rate=16000,
                       duration_sec=len(caller) * HOP, source="t",
                       cfg=cfg or ScoreConfig(), overlap_derivable=True)


def _kinds(res):
    return [c["kind"] for c in res["candidates"]]


OFF = ScoreConfig(min_overlap_sec=0.0, backchannel_max_sec=0.0,
                  overyield_max_sec=0.0, yield_ok_sec=0.0, min_burst_sec=0.0,
                  merge_sec=0.0, unbounded_tail_min_sec=0.0)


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


def test_agent_stopping_for_a_one_word_burst_is_listed_as_over_yield():
    agent = _track(20, (1, 5.3), (9, 15))
    caller = _track(20, (5.0, 5.3))
    assert "overlap_while_agent_talking" in _kinds(_scan(caller, agent))


def test_short_bursts_repeated_within_a_few_seconds_are_listed():
    agent = _track(20, (1, 15))
    caller = _track(20, (5.0, 5.4), (7.0, 7.4))
    assert "overlap_while_agent_talking" in _kinds(_scan(caller, agent))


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
    # silent otherwise: the fixed -60 dB gate calls the blip active.
    hop = 0.01
    rms = [10 ** (-100 / 20)] * 600
    for i in range(100, 200):
        rms[i] = 10 ** (-20 / 20)
    for i in range(400, 410):
        rms[i] = 10 ** (-55 / 20)
    assert energy_vad(rms, hop, VADParams()).active[405]
    assert not energy_vad(rms, hop, VADParams(speech_range_db=30.0)).active[405]
    assert energy_vad(rms, hop, VADParams(speech_range_db=30.0)).active[150]
