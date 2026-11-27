"""hotato.turn_checks: the pass/fail layer the framework integrations share."""

import os
import wave

import pytest

from hotato import turn_checks as tc
from hotato.autopsy import run_autopsy
from tests._turn_audio import SR, bad_call, clean_call, track


def test_clean_call_passes_with_latency_per_turn(tmp_path):
    c, a = clean_call()
    rep = tc.check_tracks(c, a, SR, keep_path=tmp_path / "clean.wav")
    assert rep.passed, rep.failure_message()
    assert rep.assert_ok() is rep
    assert [x.name for x in rep.checks] == ["talk_over", "barge_in", "dead_air"]
    assert rep.metrics["turns"] == 2
    lat = [x["latency_sec"] for x in rep.response_latencies]
    assert all(0.2 < v < 0.8 for v in lat), lat
    assert rep.metrics["response_latency_max_sec"] == max(lat)
    assert "PASS" in rep.summary()


def test_bad_call_fails_talk_over_and_dead_air_with_numbers(tmp_path):
    c, a = bad_call()
    path = tmp_path / "bad.wav"
    rep = tc.check_tracks(c, a, SR, keep_path=path, label="bad call")
    assert not rep.passed
    failed = {x.name for x in rep.failures}
    assert failed == {"talk_over", "dead_air"}
    assert rep.check("talk_over").measured_sec > 1.5
    assert 5.5 < rep.check("dead_air").measured_sec < 6.5
    with pytest.raises(AssertionError) as ei:
        rep.assert_ok()
    msg = str(ei.value)
    assert "talk_over" in msg and "dead_air" in msg and "bad call" in msg
    assert "hotato autopsy" in msg
    assert isinstance(ei.value, tc.TurnTakingError)


def test_default_limits_agree_with_autopsy_critical(tmp_path):
    # A failed default check <=> a CRITICAL autopsy incident on the same file.
    for name, (c, a) in {"clean": clean_call(), "bad": bad_call()}.items():
        p = tc.write_stereo_wav(tmp_path / f"{name}.wav", c, a, SR)
        rep = tc.check_recording(p)
        result, _html = run_autopsy(p)
        assert rep.passed == (result["summary"]["critical"] == 0), name
        assert rep.metrics["critical_count"] == result["summary"]["critical"]


def test_limits_can_tighten_loosen_and_gate_latency(tmp_path):
    c, a = clean_call()
    p = tc.write_stereo_wav(tmp_path / "clean.wav", c, a, SR)
    assert not tc.check_recording(p, max_response_latency_sec=0.1).passed
    assert tc.check_recording(p, max_response_latency_sec=2.0).passed
    c, a = bad_call()
    p = tc.write_stereo_wav(tmp_path / "bad.wav", c, a, SR)
    rep = tc.check_recording(p, max_talk_over_sec=None, max_dead_air_sec=10.0)
    assert rep.passed
    assert "talk_over" not in [x.name for x in rep.checks]


def test_barge_in_the_agent_never_yields_fails(tmp_path):
    # The agent talks 0.5-8 s; the caller comes in at 2 s for 2 s and the
    # agent keeps going straight through it.
    c = track([(2.0, 4.0)], 10.0, seed=1)
    a = track([(0.5, 8.0)], 10.0, freq=330.0, seed=2)
    rep = tc.check_tracks(c, a, SR)
    assert not rep.check("barge_in").passed
    assert rep.check("barge_in").measured_sec > 1.0


def test_recording_ending_on_an_unanswered_turn_is_reported_not_failed(tmp_path):
    c = track([(0.5, 2.0), (5.0, 6.0)], 14.0, seed=1)
    a = track([(2.5, 4.5)], 14.0, freq=330.0, seed=2)
    rep = tc.check_tracks(c, a, SR)
    assert rep.check("dead_air").passed
    assert any(g["kind"] == "unanswered_turn" for g in rep.unbounded_gaps)


def test_mono_is_refused_with_the_reason(tmp_path):
    p = tmp_path / "mono.wav"
    with wave.open(str(p), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SR)
        wf.writeframes(track([(0.5, 2.0)], 4.0))
    with pytest.raises(ValueError, match="channel 0"):
        tc.check_recording(p)


def test_unknown_limit_and_bad_values_are_refused(tmp_path):
    c, a = clean_call()
    p = tc.write_stereo_wav(tmp_path / "x.wav", c, a, SR)
    with pytest.raises(TypeError):
        tc.check_tracks(c, a, SR, max_silence=3.0)
    with pytest.raises(ValueError):
        tc.check_recording(p, max_dead_air_sec=-1)


def test_write_stereo_wav_pads_the_shorter_track(tmp_path):
    p = tc.write_stereo_wav(tmp_path / "s.wav", b"\x01\x00" * 10, b"\x02\x00" * 4, 8000)
    with wave.open(p, "rb") as wf:
        assert wf.getnchannels() == 2 and wf.getnframes() == 10
        frames = wf.readframes(10)
    assert frames[:4] == b"\x01\x00\x02\x00"
    assert frames[-4:] == b"\x01\x00\x00\x00"
    with pytest.raises(ValueError):
        tc.write_stereo_wav(tmp_path / "odd.wav", b"\x01", b"", 8000)


def test_to_dict_is_json_ready_and_temp_recording_hint(tmp_path):
    import json

    c, a = bad_call()
    rep = tc.check_tracks(c, a, SR)
    d = json.loads(json.dumps(rep.to_dict()))
    assert d["kind"] == "turn-taking-check" and d["passed"] is False
    assert not os.path.exists(rep.source)
    assert "keep_path=" in rep.failure_message()


def test_pytest_fixture(hotato_turn_taking, tmp_path):
    c, a = clean_call()
    p = tc.write_stereo_wav(tmp_path / "clean.wav", c, a, SR)
    assert hotato_turn_taking(p).passed
    c, a = bad_call()
    p = tc.write_stereo_wav(tmp_path / "bad.wav", c, a, SR)
    with pytest.raises(AssertionError):
        hotato_turn_taking(p)
