"""An agent start in a caller pause is a listening cue, not an incident."""
import json
import math

from hotato import autopsy, cli, scan
from hotato._engine.audio import write_wav


def _track(*runs):
    active = [False] * 600  # 10 ms frames, end exclusive
    for start, stop in runs:
        active[start:stop] = [True] * (stop - start)
    return active


def _scan(caller, agent, **kwargs):
    return scan.scan_tracks(caller, agent, 0.01, sample_rate=8000,
                            duration_sec=6.0, source="call.wav", **kwargs)


def test_pause_start_includes_each_boundary_and_only_the_measured_burst():
    def notes(end=100, start=150, resume=300, stop=350, length=100):
        c = _track((20, end), (resume, resume + length))
        return _scan(c, _track((start, stop)))["pause_starts"]

    assert notes() == [{"agent_start_sec": 1.5, "caller_resume_sec": 3.0,
                        "agent_stop_after_sec": 0.5}]
    assert not notes(end=101)     # 0.49 s of caller silence before the agent
    assert notes(end=51, start=250)      # 1.99 s: still early
    assert not notes(end=50, start=250)  # 2.00 s: a slow reply, which is listed
    assert not notes(resume=301)  # caller returns 1.51 s after agent start
    assert not notes(stop=351)    # 0.51 s to stop
    assert not notes(length=99)   # resumed burst, including overlap, is 0.99 s
    assert notes(stop=302)        # a prompt yield still qualifies
    assert not notes(start=300)   # simultaneous onset is not a resumption over it
    assert not notes(stop=300)    # a handoff, not an interruption
    assert not notes(stop=299)


def test_pause_start_requires_prior_speech_and_overlap_not_a_padded_tail():
    c = _track((20, 100), (300, 440))
    a = _track((180, 310))
    assert not _scan(_track((300, 440)), a)["pause_starts"]
    assert not _scan(c, a, overlap_derivable=False)["pause_starts"]
    assert not _scan(c, a, agent_trimmed=_track((180, 295)))["pause_starts"]
    assert not _scan(c, a, caller_trimmed=_track((20, 100), (300, 395)))["pause_starts"]


def test_a_breath_of_the_agent_is_not_a_stop():
    # It goes quiet as the caller goes on, then talks on over the caller.
    c = _track((20, 100), (300, 600))
    for back, noted in ((379, False), (380, True)):  # 0.49 and 0.50 s of quiet
        assert bool(_scan(c, _track((180, 330), (back, 560)))["pause_starts"]) is noted


def test_a_short_sound_inside_a_slow_reply_does_not_make_it_early():
    agent = _track((380, 440))
    res = _scan(_track((20, 100), (290, 310), (420, 560)), agent)
    assert [c["kind"] for c in res["candidates"]] == ["long_response_gap"]
    assert res["pause_starts"] == []
    assert _scan(_track((20, 310), (420, 560)), agent)["pause_starts"]


def test_a_slow_reply_is_not_also_an_early_answer(tmp_path):
    # The caller waits 4 s for the answer and then cuts in at once.
    rate = 8000

    def tone(hz, *runs):
        return [0.25 * math.sin(2 * math.pi * hz * i / rate)
                if any(a <= i / rate < b for a, b in runs) else 0.0 for i in range(9 * rate)]

    write_wav(str(tmp_path / "late.wav"), rate, [tone(310, (0.9, 2.0), (6.5, 8.0)), tone(220, (6.0, 6.73))])
    result, _ = autopsy.run_autopsy(str(tmp_path / "late.wav"), embed_audio=False)
    assert result["pause_starts"] == []
    assert "latency-spike" in [i["kind_key"] for i in result["incidents"]]


def _call(path, *stops):
    count = len(stops)
    rate = 8000
    caller, agent = [[0.0] * (rate * (4 * count + 1)) for _ in range(2)]
    for j, stop in enumerate(stops):
        for track, hz, start, end in ((caller, 310, 0.9, 1.2),
                                      (agent, 220, 1.8, stop),
                                      (caller, 310, 2.6, 4.0)):
            for i in range(round(rate * start), round(rate * end)):
                track[4 * j * rate + i] = 0.25 * math.sin(2 * math.pi * hz * i / rate)
    write_wav(str(path), rate, [caller, agent])
    return str(path)


def test_pause_start_needs_more_than_a_shared_analysis_window(tmp_path):
    # Even with no silence, adjacent sounds can light the same 20 ms window.
    for end in (2.50, 2.599, 2.60):
        path = _call(tmp_path / 'handoff.wav', end)
        assert scan.scan_recording(path)["pause_starts"] == []
    path = _call(tmp_path / 'overlap.wav', 2.62)
    assert len(scan.scan_recording(path)["pause_starts"]) == 1


def test_pause_start_is_neither_a_gate_nor_a_pin(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    path = _call(tmp_path / 'call.wav', 2.83)
    assert cli.main(["check", path, "--fail-on", "warning"]) == 0
    text = capsys.readouterr().out
    assert "note: the agent may have answered before the caller had finished, not counted" in text
    assert "listen at 1.79 s" in text
    assert "WARNING" not in text
    assert cli.main(["check", path, "--format", "json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["total_incidents"] == 0 and not result["incidents"]
    assert result["summary"] == {"critical": 0, "warning": 0}
    assert not result["short_overlaps"]
    note, = result["pause_starts"]
    assert abs(note["agent_start_sec"] - 1.8) < 0.02
    assert abs(note["caller_resume_sec"] - 2.6) < 0.02
    assert abs(note["agent_stop_after_sec"] - 0.23) < 0.02
    assert cli.main(["check", str(tmp_path)]) == 0
    assert "1 answer begun in a caller's pause not counted" in capsys.readouterr().out
    assert cli.main(["pin", result["id"]]) == 2
    assert not (tmp_path / 'contracts').exists()


def test_pause_start_text_caps_at_five_json_keeps_every_one(tmp_path):
    result, page = autopsy.run_autopsy(_call(tmp_path / 'many.wav', *([2.77] * 7)))
    assert len(result["pause_starts"]) == 7
    for text in (autopsy.render_text(result), autopsy.render_brief(result), page):
        assert text.count("the agent may have answered") == 1
        assert "listen at 1.79 s, 5.79 s, 9.79 s, 13.79 s, 17.79 s and 2 more" in text
    assert result["total_incidents"] == 0


def test_pause_start_before_a_real_incident_leaves_rank_one_pinnable(
        tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    path = _call(tmp_path / 'two.wav', 2.83, 5.0)
    assert cli.main(["check", path, "--fail-on", "critical", "--format", "json"]) == 1
    result = json.loads(capsys.readouterr().out)
    assert len(result["pause_starts"]) == 1
    assert result["summary"] == {"critical": 1, "warning": 0}
    assert cli.main(["pin", result["id"], "--format", "json"]) == 0
    pinned = json.loads(capsys.readouterr().out)["pin"]
    assert pinned["ref"] == result["id"] + "#1"
    assert pinned["incident_kind"] == "BARGE-IN"


def test_the_next_sentence_of_an_answer_is_not_a_start():
    # The agent answers, pauses between two sentences, and is interrupted just
    # after it began the second one: an ordinary interruption.
    c = _track((20, 100), (300, 440))
    assert _scan(c, _track((200, 310)))["pause_starts"]
    assert not _scan(c, _track((130, 180), (200, 310)))["pause_starts"]
    assert not _scan(c, _track((90, 180), (200, 310)))["pause_starts"]
    # Its answer to an earlier turn, over before this caller burst ended, is no answer to it.
    c = _track((20, 60), (120, 160), (300, 440))
    assert _scan(c, _track((70, 110), (215, 310)))["pause_starts"]
