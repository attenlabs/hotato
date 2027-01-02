"""One call, one listing: the scan of a recording does not depend on its sample
rate or telephone codec, on where in a talk-over the agent pauses, or on how
long that pause is."""
import struct
import wave
from importlib import resources

import pytest

from hotato._engine.audio import write_wav
from hotato.scan import ScanConfig, activity_tracks, scan_recording, scan_tracks
from hotato.simulate_channel import g711_roundtrip, resample_linear

CUT_IN = "overlap_while_agent_talking"
START = "agent_start_during_caller"
PAD = 15  # frames the voice detector keeps a voice active after its last sound


def _demo(tmp_path, rate, codec=None):
    """The bundled demo call (16 kHz) at another rate, or through a codec."""
    src = resources.files("hotato").joinpath(
        "data/demo/failing/audio/fd-01-missed-interruption.example.wav")
    with src.open("rb") as f, wave.open(f) as w:
        source, raw = w.getframerate(), w.readframes(w.getnframes())
    flat = [x / 32768.0 for x in struct.unpack(f"<{len(raw) // 2}h", raw)]
    sides = [resample_linear(flat[i::2], source, rate) for i in (0, 1)]
    if codec:
        sides = [g711_roundtrip(x, codec) for x in sides]
    path = str(tmp_path / "call.wav")
    write_wav(path, rate, sides)
    return path


@pytest.mark.parametrize("rate, codec", [
    (8000, None), (8000, "mulaw"), (8000, "alaw"), (11025, None), (16000, None),
    (22050, None), (44100, None), (48000, None)])
def test_the_demo_call_is_one_interruption_at_every_rate(tmp_path, rate, codec):
    # Low rates lose the agent's soft "s" sounds: 0.3 s in which it seems quiet.
    path = _demo(tmp_path, rate, codec)
    hit, = scan_recording(path)["candidates"]
    assert hit["kind"] == CUT_IN
    assert hit["t_sec"] == pytest.approx(2.0, abs=0.025)
    assert hit["durations"]["overlap_sec"] == pytest.approx(2.48, abs=0.025)
    # The band a report draws is the same talk-over, in one piece.
    caller, agent, hop, _, _ = activity_tracks(path, trimmed=True, bridged=True)
    both = [i for i, on in enumerate(zip(caller, agent)) if all(on)]
    assert both[-1] - both[0] + 1 == len(both)
    assert len(both) * hop == pytest.approx(hit["durations"]["overlap_sec"], abs=0.011)


def _track(n, *spans):
    return [any(a <= i < b for a, b in spans) for i in range(n)]


def _rows(caller, agent, pad=PAD):
    """The findings on tracks in frames of 0.01 s."""
    def padded(track):
        return [any(track[max(0, i - pad):i + 1]) for i in range(len(track))]

    return scan_tracks(
        padded(caller), padded(agent), 0.01, sample_rate=16000,
        duration_sec=len(caller) / 100, source="t", scan_cfg=ScanConfig(),
        caller_trimmed=caller, agent_trimmed=agent)["candidates"]


def _talk_overs(caller, agent, pad=PAD):
    """(time, kind, overlap) of each talk-over."""
    return sorted((c["t_sec"], c["kind"], c["durations"]["overlap_sec"])
                  for c in _rows(caller, agent, pad) if c["kind"] in (CUT_IN, START))


# Both with the detector's tail pad and on tracks that have none.
@pytest.mark.parametrize("pad", [PAD, 0])
@pytest.mark.parametrize("at", [-30, -24, -20, -12, -5, 0, 1, 5, 12, 20, 24, 25, 40, 120, 220])
def test_an_agent_that_pauses_near_a_cut_in_never_hides_it(at, pad):
    # The caller cuts in for 2.5 s; the agent pauses ``at`` frames after that,
    # for 0.05 to 0.60 s, and talks on.
    caller = _track(1000, (300, 550))
    for pause in range(5, 61):
        agent = _track(1000, (100, 300 + at), (300 + at + pause, 900))
        hits = _talk_overs(caller, agent, pad)
        assert hits, pause
        if pause <= 25 or (pad and pause < 20 + pad):
            # Too short to be a stop: one interruption, measured across it.
            assert hits == [(3.0, CUT_IN, 2.5)], pause


@pytest.mark.parametrize("pad", [PAD, 0])
@pytest.mark.parametrize("at", [1, 4, 5, 10, 20, 24, 25, 40, 90, 200])
def test_an_agent_that_starts_over_the_caller_and_pauses_is_one_start(at, pad):
    caller = _track(800, (50, 370))
    for pause in range(5, 61):
        hits = _talk_overs(caller, _track(800, (140, 140 + at), (140 + at + pause, 650)), pad)
        assert hits, pause
        if pause <= 25 or (pad and pause < 20 + pad):
            assert hits == [(1.4, START, 2.3)], pause


def test_a_pause_is_not_counted_toward_the_shortest_talk_over():
    # 0.1 s of both, a 0.2 s pause of the agent, 0.1 s of both.
    caller = _track(1000, (300, 420))
    agent = _track(1000, (100, 310), (330, 340))
    assert _talk_overs(caller, agent) == []


def test_two_talk_overs_a_second_apart_are_two():
    # The agent starts over the caller, stops for 0.55 s, and does it again.
    caller = _track(800, (130, 500))
    assert _talk_overs(caller, _track(800, (300, 345), (400, 460))) == [
        (3.0, START, 0.45), (4.0, START, 0.6)]


def test_a_caller_who_cuts_in_at_an_agent_stop_is_talked_over_once():
    # The agent stops for 0.38 s. The caller begins in that stop, and the agent
    # goes on over them: one moment, not a cut-in and a start.
    caller = _track(600, (81, 116), (158, 340))
    assert len(_talk_overs(caller, _track(600, (99, 139), (177, 271)))) == 1


def test_a_short_second_overlap_is_not_a_second_talk_over():
    # The agent stops; what follows within the second has 0.2 s of both.
    caller = _track(900, (494, 562), (568, 742), (760, 822), (845, 882))
    agent = _track(900, (512, 627), (716, 722), (764, 771), (793, 822), (862, 900))
    assert [t for t, _, _ in _talk_overs(caller, agent)] == [5.12, 7.64]


def test_a_caller_who_takes_a_breath_is_not_talked_over_twice():
    # The agent comes in and talks on. The caller pauses for 0.3 s, less than a
    # turn end, and goes on: still the one talk-over.
    hits = _talk_overs(_track(1000, (100, 340), (370, 600)), _track(1000, (300, 900)))
    assert hits == [(3.7, CUT_IN, 2.3)]  # the longer part stands for both


def test_an_agent_that_comes_in_right_after_a_caller_sound_is_not_a_start_over_the_caller():
    # The caller is quiet for up to 0.25 s and makes another sound. A noisy line
    # broken into short pieces looks the same, so an agent that comes in within
    # the detector's tail pad after the first sound is not listed.
    for pause in range(5, 26):
        for before in range(min(pause, PAD)):
            caller = _track(800, (50, 140 - before), (140 - before + pause, 370))
            assert _talk_overs(caller, _track(800, (140, 650))) == [], (pause, before)


def test_an_agent_that_comes_in_later_in_a_short_pause_of_the_caller_is_listed():
    # Past the tail pad and inside a pause of at most 0.25 s, as in 2.11.2.
    for pause in range(PAD + 1, 26):
        for before in range(PAD, pause):
            caller = _track(800, (50, 140 - before), (140 - before + pause, 370))
            assert _talk_overs(caller, _track(800, (140, 650))) == [
                (1.4, START, 2.3)], (pause, before)


def test_a_start_in_a_short_pause_of_the_caller_is_judged_on_the_overlap_it_reports():
    # The caller goes on 0.05 s after the agent came in. The agent gives way.
    caller = _track(800, (60, 120), (145, 300))
    assert _talk_overs(caller, _track(800, (140, 169))) == [(1.4, START, 0.29)]
    assert _talk_overs(caller, _track(800, (140, 164))) == []


def test_how_long_the_caller_kept_talking_ends_with_that_turn():
    # The caller goes on to 3.70 s and says something else at 10 s.
    for pause in range(PAD + 1, 26):
        for before in range(PAD, pause):
            caller = _track(1300, (50, 140 - before), (140 - before + pause, 370), (1000, 1200))
            row, = [c for c in _rows(caller, _track(1300, (140, 650))) if c["kind"] == START]
            assert row["durations"]["caller_kept_talking_sec"] == (370 + PAD - 140) / 100


@pytest.mark.parametrize("first", [5, 10, 20, 40])
def test_a_start_that_is_not_listed_does_not_hide_the_agents_next_sound(first):
    # The agent comes in 0.05 s into a 0.10 s pause of the caller, which is not
    # listed, pauses for more than burst_bridge_sec, and talks on over them.
    caller = _track(800, (50, 135), (145, 370))
    for pause in range(26, 61):
        at = 140 + first + pause
        assert _talk_overs(caller, _track(800, (140, 140 + first), (at, 650))) == [
            (at / 100, START, (370 - at) / 100)], pause


@pytest.mark.parametrize("breath", [16, 20, 25])
@pytest.mark.parametrize("rest", [40, 80, 95])
def test_a_caller_who_goes_on_after_a_breath_is_no_backchannel(breath, rest):
    # Only the part after the breath is short. The agent makes a sound at the
    # breath, pauses for more than burst_bridge_sec and talks over that part.
    resume = 210 + breath
    caller = _track(800, (120, 210), (resume, resume + rest))
    for pause in range(26, 35):
        at = 223 + pause
        both = min(resume + rest, at + 70) - max(resume, at)
        if both < 25:
            continue
        rows = _talk_overs(caller, _track(800, (215, 223), (at, at + 70)))
        assert len(rows) == 1, pause
