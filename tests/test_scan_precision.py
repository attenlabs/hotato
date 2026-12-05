"""The scan walk's precision defaults, pinned on hand-built activity tracks.

Each case is one situation a listener would not call a problem (or would), and
the default listing must agree. Every threshold is a ScanConfig field (the scan
layer; the scorer's ScoreConfig is untouched), so the same tracks with the
thresholds set to zero list the moment again.
"""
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


def test_agent_stopping_for_a_one_word_burst_is_listed_as_over_yield():
    agent = _track(20, (1, 5.3), (9, 15))
    caller = _track(20, (5.0, 5.3))
    assert "overlap_while_agent_talking" in _kinds(_scan(caller, agent))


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
