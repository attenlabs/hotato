"""Report v2: merged problems, ordering, scorecard values, the feedback link
and the audio clips. Everything here is the presentation layer over the
incidents ``autopsy`` already measures."""

import base64
import io
import re
import wave
from urllib.parse import parse_qs, urlparse

import pytest

from hotato import autopsy as A
from hotato import autopsy_view as V


def inc(t, scan_kind, kind_key, severity="WARNING", rank=0, **m):
    reaction = m.pop("reaction", None)
    return {"t_sec": t, "scan_kind": scan_kind, "kind_key": kind_key,
            "severity": severity, "measurements": m, "rank": rank,
            "id": f"apx-aaaaaaaaaaaa#{rank}", "agent_reaction": reaction,
            "kind": kind_key.upper()}


def barge(t, ov, crit=True, rank=0, stopped=False):
    return inc(t, "overlap_while_agent_talking", "barge-in",
               "CRITICAL" if crit else "WARNING", rank, overlap_sec=ov,
               reaction={"went_silent_within_search": stopped,
                         "after_sec": 0.5 if stopped else None})


def talk(t, ov, rank=0):
    return inc(t, "agent_start_during_caller", "talk-over", "WARNING", rank,
               overlap_sec=ov)


def wait(t, gap, rank=0):
    return inc(t, "long_response_gap", "latency-spike", "WARNING", rank,
               gap_sec=gap)


def quiet(t, sec, rank=0):
    return inc(t, "agent_stop_no_caller", "dead-air", "WARNING", rank,
               trailing_silence_sec=sec)


# --- merge ------------------------------------------------------------------

def test_same_family_within_two_seconds_is_one_problem():
    ps = V.merge_problems([talk(10.0, 0.6, 1), talk(11.3, 0.7, 2),
                           talk(20.0, 0.4, 3)])
    assert [p["count"] for p in ps] == [2, 1] or [p["count"] for p in ps] == [1, 2]
    two = next(p for p in ps if p["count"] == 2)
    assert two["t_sec"] == 10.0
    assert two["size_sec"] == 0.7          # the worst value is shown
    assert len(two["incident_ids"]) == 2   # detection is untouched


def test_far_apart_incidents_stay_separate_and_families_do_not_mix():
    ps = V.merge_problems([wait(5.0, 2.5, 1), quiet(5.5, 2.2, 2),
                           wait(9.0, 2.1, 3)])
    assert len(ps) == 3


def test_overlap_incidents_inside_one_caller_turn_merge():
    turns = [(25.0, 31.0)]
    ps = V.merge_problems([barge(26.0, 1.5, rank=1), talk(30.0, 0.4, 2)], turns)
    assert len(ps) == 1 and ps[0]["count"] == 2
    ps = V.merge_problems([barge(26.0, 1.5, rank=1), talk(30.0, 0.4, 2)], None)
    assert len(ps) == 2


def test_ordering_critical_first_then_size():
    ps = V.merge_problems([
        wait(3.0, 4.0, 1),                       # warning, big
        talk(20.0, 0.3, 2),                      # warning, small
        barge(40.0, 0.9, crit=True, rank=3),     # critical, smaller than the wait
        quiet(60.0, 2.2, 4),
    ])
    assert [p["severity"] for p in ps][0] == "CRITICAL"
    assert [p["family"] for p in ps] == ["overlap", "wait", "quiet", "overlap"]
    assert [p["number"] for p in ps] == [1, 2, 3, 4]


# --- scorecard ---------------------------------------------------------------

def test_turn_data_reply_times_and_turns():
    hop = 0.1
    caller = [False] * 200
    agent = [False] * 200
    for i in range(10, 30):
        caller[i] = True          # caller 1.0-3.0
    for i in range(45, 70):
        agent[i] = True           # agent starts 4.5: reply 1.5 s
    for i in range(100, 120):
        caller[i] = True          # caller 10.0-12.0
    for i in range(150, 180):
        agent[i] = True           # agent starts 15.0: reply 3.0 s
    td = V.turn_data(caller, agent, hop)
    assert td["reply_times_sec"] == [1.5, 3.0]
    assert len(td["caller_turns"]) == 2


def test_turn_data_reads_reply_from_the_trimmed_caller_end():
    """The padded caller track runs 0.15 s past the caller's last frame of
    energy; the reply is measured from that last frame, not the pad."""
    hop = 0.01
    caller = [False] * 800
    agent = [False] * 800
    for i in range(100, 315):
        caller[i] = True          # padded run 1.00-3.15
    trimmed = [i < 300 and c for i, c in enumerate(caller)]  # energy to 3.00
    for i in range(500, 700):
        agent[i] = True           # agent starts 5.00
    td = V.turn_data(caller, agent, hop, caller_trimmed=trimmed,
                     agent_trimmed=list(agent))
    assert td["reply_times_sec"] == [2.0]
    assert td["reply_spans_sec"] == [(3.0, 5.0)]
    # without the trimmed track the pad is read as speech
    assert V.turn_data(caller, agent, hop)["reply_times_sec"] == [1.85]


def test_scorecard_values():
    incs = [barge(10.0, 1.5, rank=1), barge(40.0, 0.2, crit=False, rank=2, stopped=True),
            talk(20.0, 0.5, 3), wait(30.0, 3.0, 4), quiet(50.0, 2.4, 5)]
    ps = V.merge_problems(incs)
    card = V.build_scorecard(ps, {"reply_times_sec": [1.0, 1.5, 3.0]}, "stereo", 2.0)
    assert card["reply_time"] == {
        "typical_sec": 1.5, "slowest_sec": 3.0, "replies": 3,
        "within_threshold": 2, "threshold_sec": 2.0, "severity": "warning"}
    assert card["interruptions"] == {"caller_interruptions": 2,
                                     "agent_stopped": 1, "severity": "critical"}
    html_tiles = V._tiles(card)
    assert "Barge-in: agent stopped for" in html_tiles and ">1 of 2<" in html_tiles
    assert "1 missed" in html_tiles
    # the talk-over tile names what it counts, so a missed barge-in (the agent
    # talking on through an interruption) never reads as "0 talk-overs"
    assert "Agent cut in on the caller" in html_tiles
    assert "agent started first" not in html_tiles
    assert "the agent started while the caller was still talking" in html_tiles
    assert "Agent talked over the caller" not in html_tiles
    assert card["talk_over"] == {"times": 1, "severity": "warning"}
    assert card["silence"]["gaps"] == 1 and card["silence"]["longest_sec"] == 2.4
    # 2 of 3 replies is under 75%: no reply line, only the clean stretch
    assert "agent replies" not in V.went_well(card, ps, 60.0)
    good = dict(card, reply_time=dict(card["reply_time"], within_threshold=3, replies=4))
    assert V.went_well(good, ps, 60.0).startswith("3 of 4 agent replies started within 2 s")


def test_scorecard_leaves_out_what_cannot_be_measured():
    ps = V.merge_problems([quiet(5.0, 3.0, 1)])
    card = V.build_scorecard(ps, None, "mono", 2.0)
    assert set(card) == {"silence"}
    card = V.build_scorecard([], {"reply_times_sec": []}, "stereo", 2.0)
    assert "reply_time" not in card
    assert V.went_well(card, [], 3.0) is None


# --- feedback link -----------------------------------------------------------

def test_feedback_link_has_no_path_or_file_name():
    ps = V.merge_problems([barge(26.99, 1.48, rank=1), wait(18.0, 2.8, 2)])
    url = V.feedback_url("1.25.2", "2 problems a caller would notice", ps)
    q = parse_qs(urlparse(url).query)
    assert url.startswith("https://github.com/attenlabs/hotato/issues/new?")
    body = q["body"][0] + q["title"][0]
    assert "1.25.2" in body and "0:27" in body and "1.48" in body
    assert "/" not in body and "\\" not in body
    assert ".wav" not in body and ".mp3" not in body


@pytest.fixture(scope="module")
def faulty(tmp_path_factory):
    """A 12 s stereo call: the agent keeps talking over the caller at 5 s."""
    import math
    import struct
    p = tmp_path_factory.mktemp("w") / "my-secret-call-name.wav"
    sr = 8000
    n = sr * 12
    frames = bytearray()
    for i in range(n):
        t = i / sr
        c = 0.4 * math.sin(2 * math.pi * 300 * t) if (1 <= t < 3 or 5 <= t < 7) else 0.0
        a = 0.4 * math.sin(2 * math.pi * 500 * t) if (3.4 <= t < 4.4 or 4.5 <= t < 11) else 0.0
        frames += struct.pack("<hh", int(c * 32767), int(a * 32767))
    with wave.open(str(p), "wb") as w:
        w.setnchannels(2); w.setsampwidth(2); w.setframerate(sr)
        w.writeframes(bytes(frames))
    return str(p)


def test_report_never_leaks_the_file_name_into_the_feedback_link(faulty, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    result, html = A.run_autopsy(faulty)
    link = re.search(r'href="(https://github.com/attenlabs/hotato/issues/new[^"]*)"', html).group(1)
    assert "secret" not in link and ".wav" not in link
    assert result["problems"] and "scorecard" in result


# --- audio -------------------------------------------------------------------

def test_listening_page_warns_once_only_with_audio(faulty):
    result = dict(source="call.wav", duration_sec=12, mode="stereo", channels=2,
                  total_incidents=1)
    problems = V.merge_problems([barge(5, 2, rank=1)])

    def page(clips):
        return V.render_page(result, [("caller", [0.1]), ("agent", [0.2])],
                             problems, {}, clips, 0, version="test")

    wav, _ = V.extract_clip(faulty, 4, 8)
    html = page({1: base64.b64encode(wav).decode("ascii")})
    warning = "This HTML file contains call audio. Do not share it."
    assert html.index("<body>") < html.index(warning) < html.index("<h1>")
    assert "--handoff" in html and "data:audio/wav" in html
    assert warning not in page({})

    from hotato import handoff
    local = handoff.label_local_view(html)
    assert warning not in local and local.count("Not for sharing") == 1
    assert "--handoff" in local and "data:audio/wav" in local


def test_clip_is_16k_stereo_and_the_right_moment(faulty):
    np = pytest.importorskip("numpy")
    wav, ch = V.extract_clip(faulty, 4.0, 8.0)
    with wave.open(io.BytesIO(wav), "rb") as w:
        assert (w.getnchannels(), w.getsampwidth(), w.getframerate()) == (2, 2, 16000)
        assert w.getnframes() == 4 * 16000
        clip = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").reshape(-1, 2) / 32768.0
    with wave.open(faulty, "rb") as w:
        sr = w.getframerate()
        w.setpos(4 * sr)
        src = np.frombuffer(w.readframes(4 * sr), dtype="<i2").reshape(-1, 2) / 32768.0
    # caller left (active 5-7 s => 1-3 s into the clip), agent right
    def env(x, a, b, sr_):
        return float(np.sqrt(np.mean(x[int(a * sr_):int(b * sr_)] ** 2)))
    assert env(clip[:, 0], 1.2, 2.8, 16000) > 0.2 and env(clip[:, 0], 3.2, 3.9, 16000) < 0.01
    assert env(clip[:, 1], 0.0, 0.4, 16000) > 0.2 and env(clip[:, 1], 0.0, 4.0, 16000) > 0.2
    # same energy per window as the source at its own rate
    for a, b in ((1.2, 2.8), (3.2, 3.9)):
        assert abs(env(clip[:, 0], a, b, 16000) - env(src[:, 0], a, b, sr)) < 0.03


def test_clip_window_is_two_seconds_each_side_and_at_most_six():
    p = {"t_sec": 10.0, "end_sec": 11.0}
    assert V.clip_window(p, 100.0) == (8.0, 13.0)
    assert V.clip_window({"t_sec": 1.0, "end_sec": 1.5}, 100.0)[0] == 0.0
    w0, w1 = V.clip_window({"t_sec": 10.0, "end_sec": 30.0}, 100.0)
    assert w1 - w0 <= V.CLIP_MAX_SEC


def test_audio_cap_embeds_worst_first_and_counts_the_rest():
    ps = V.merge_problems([wait(10.0 * i, 3.0 + i, i + 1) for i in range(1, 12)])
    chosen, left = V.plan_clips(ps, 200.0, 2)
    assert chosen and left > 0 and len(chosen) + left == len(ps)
    assert sum(c["bytes"] for c in chosen) <= V.AUDIO_CAP_BYTES
    assert [c["number"] for c in chosen] == sorted(c["number"] for c in chosen)
    assert chosen[0]["number"] == 1       # worst problem is always first in


def test_report_embeds_decodable_audio_and_no_audio_flag(faulty, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    result, html = A.run_autopsy(faulty, embed_audio=True)
    clips = re.findall(r'src="data:audio/wav;base64,([A-Za-z0-9+/=]+)"', html)
    assert clips
    total = sum(len(c) for c in clips)
    assert total <= V.AUDIO_CAP_BYTES
    for c in clips:
        with wave.open(io.BytesIO(base64.b64decode(c)), "rb") as w:
            assert w.getframerate() == 16000 and w.getnchannels() == 2
            assert w.getnframes() / 16000 <= V.CLIP_MAX_SEC + 0.01
    _r, html2 = A.run_autopsy(faulty, embed_audio=False)
    assert "data:audio" not in html2 and "Play the moment" not in html2


def test_drawer_has_one_heading_for_platform_advice():
    from hotato import fixline

    incident = barge(2, 2.52)
    fixline.attach([incident], ["vapi", "retell"], None)
    slot = V._fix_slot({"representative": incident})
    assert slot.lower().count("first setting to check") == 1
    assert "lower stopSpeakingPlan.voiceSeconds to 0.1 s (Vapi)" in slot
    assert "raise interruption_sensitivity to 1.0, its maximum (Retell)" in slot

    live = {"retell": {"config": {"interruption_sensitivity": 1}}}
    fixline.attach([incident], ["retell"], live)
    assert "no retell setting moves this further" in V._fix_slot({"representative": incident})


def test_fix_map_covers_slow_reply_and_agent_silence():
    from hotato import fixmap
    for intent in ("slow_reply", "agent_silence"):
        fx = fixmap.gap_fix(intent, "vapi")
        assert fx["knob"]["parameter"] and fx["knob"]["direction"]
    ps = V.merge_problems([wait(5.0, 3.0, 1), quiet(30.0, 2.5, 2)])
    for p in ps:
        text, trade, generic = V._fix(p, None)
        assert text and generic is False


def test_tiles_count_the_events_the_cards_list():
    incs = [talk(10.0, 0.6, 1), talk(11.3, 0.7, 2), talk(40.0, 0.4, 3),
            barge(20.0, 1.0, rank=4), barge(21.0, 0.5, rank=5, stopped=True),
            quiet(50.0, 2.5, 6), quiet(50.5, 2.1, 7)]
    ps = V.merge_problems(incs)
    card = V.build_scorecard(ps, None, "stereo", 2.0)
    assert card["talk_over"]["times"] == 3          # not 2 merged problems
    assert card["interruptions"]["caller_interruptions"] == 2
    assert card["interruptions"]["agent_stopped"] == 1
    assert card["silence"]["gaps"] == 2
    listed = sum(len(p["members"]) for p in ps)
    assert listed == len(incs)


def test_small_print_glosses_each_technical_term_once():
    ps = V.merge_problems([barge(5.0, 1.0, rank=1), barge(30.0, 1.0, rank=2)])
    seen = set()
    first = V._smallprint(ps[0], seen)
    second = V._smallprint(ps[1], seen)
    assert "barge-in (did not stop when interrupted: the caller cut in while the agent was talking)" in first
    assert "(the caller speaks" not in second and "barge-in at" in second


def _demo_wav():
    from pathlib import Path

    import hotato
    return str(Path(hotato.__file__).parent / "data" / "demo" / "failing" / "audio"
               / "fd-01-missed-interruption.example.wav")


def test_demo_report_has_one_player_per_problem_and_no_network(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    result, html = A.run_autopsy(_demo_wav(), embed_audio=True)
    n_problems = len(re.findall(r'<section class="card pcard', html))
    assert n_problems >= 1
    assert html.count("<audio ") == n_problems
    assert html.count('class="play"') == n_problems
    # Nothing is fetched: the only absolute URLs are plain links the reader follows.
    assert not re.search(r'(?:src|srcset|data|poster)=["\']https?:', html)
    assert not re.search(r'<(?:link|script|iframe|img|source|video)\b[^>]*https?://', html)
    assert "url(http" not in html and "@import" not in html


def test_demo_report_no_audio_has_zero_players(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    _r, html = A.run_autopsy(_demo_wav(), embed_audio=False)
    assert html.count("<audio") == 0 and 'class="play"' not in html


def test_stopped_barge_in_never_says_did_not_stop():
    incident = barge(5, 0.4, crit=False, stopped=True)
    assert 'did not stop' not in A.display_kind(incident).lower()
    assert 'did not stop' not in V._smallprint(V.merge_problems([incident])[0], set())


def test_barge_title_times_the_stop_not_the_short_caller_word():
    # The caller finished first: only the first 240 ms were overlap.
    item = inc(1.39, "overlap_while_agent_talking", "barge-in", overlap_sec=0.24,
               reaction={"went_silent_within_search": True, "after_sec": 0.83})
    problem = V.merge_problems([item])[0]
    assert "0.83\u00a0s before stopping" in V._title(problem)
    assert "overlap 0.24 s, agent stopped after 0.83 s" in V._smallprint(problem)
