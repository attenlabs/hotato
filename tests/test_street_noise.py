"""Traffic behind the caller is not the caller.

A passing car swings like speech, so its level cannot tell the two apart. A
voice has a pitch and a car has none: sound close to the caller's background
without a pitch is taken off the caller's track, on every path that reads the
recording. It is never done silently, and not where the background is itself
made of voices (a cafe) or steady.

The calls are 12 s long. The agent (a tone) talks from 1.0 to 10.0 s. The
caller's words are the bundled demo caller's, played at 6.0 s.
"""
from __future__ import annotations

import array
import asyncio
import functools
import glob
import json
import math
import os
import random
import shutil
import wave
from types import SimpleNamespace

import pytest

from hotato import (
    analyze,
    autopsy,
    autopsy_view,
    cli,
    monitor_sessions,
    pincmd,
    realtime_hooks,
    scan,
    turn_checks,
)
from hotato.cloud import simcases, timing, turns
from hotato.integrations import livekit_reporter, otel
from tests._turn_audio import SR
from tests.test_cloud_simcases import job
from tests.test_console_score import _evidence_db, _ingest_call, _worker
from tests.test_integrations_livekit_reporter import _session
from tests.test_integrations_pipecat_observer import _observer

DATA = os.path.join(os.path.dirname(os.path.abspath(scan.__file__)), "data")
DEMO = os.path.join(DATA, "demo", "failing", "audio",
                    "fd-01-missed-interruption.example.wav")
RATE, SECONDS = 16000, 12.0
N = int(RATE * SECONDS)
CAR = (2.5, 4.5)
WORDS_AT = 6.0


def _read(path):
    with wave.open(path) as w:
        assert w.getframerate() == RATE
        x = array.array("h")
        x.frombytes(w.readframes(w.getnframes()))
    return [float(v) for v in x[0::2]], [float(v) for v in x[1::2]]


def _scaled(x, db):
    """``x`` at an RMS of ``db`` dBFS."""
    g = 32768 * 10 ** (db / 20) / math.sqrt(sum(v * v for v in x) / len(x))
    return [v * g for v in x]


@functools.lru_cache(maxsize=None)
def _words():
    """The demo caller's first 1.5 s of speech."""
    return tuple(_scaled(_read(DEMO)[0][2 * RATE:int(3.5 * RATE)], -20))


@functools.lru_cache(maxsize=None)
def _rumble(seed=1):
    """Noise with most of its weight below 1 kHz, as traffic has."""
    rng, y, out = random.Random(seed), 0.0, []
    for _ in range(N):
        y += 0.3 * (rng.gauss(0, 1) - y)
        out.append(y)
    return tuple(_scaled(out, 0))


@functools.lru_cache(maxsize=None)
def _babble():
    """Eight bundled voices at once, each starting somewhere else."""
    out = [0.0] * N
    for k, path in enumerate(sorted(glob.glob(os.path.join(DATA, "audio", "*.wav")))[:4]):
        for j, x in enumerate(_read(path)):
            x = [v for v in x if abs(v) > 0] or [0.0]
            at = (2 * k + j) * 7001
            for i in range(N):
                out[i] += x[(i + at) % len(x)]
    return tuple(_scaled(out, 0))


def _call(path, *, bed, loud=(CAR,), up_db=13.0, swing=6.0, sounds=None,
          gap=None):
    """A call with ``bed`` (at 0 dBFS) behind the caller: at -50 dBFS, slowly up
    and down by ``swing`` dB, and ``up_db`` louder in the ``loud`` stretches. ``sounds``
    (start, samples) are the caller's, else the words; ``gap`` silences the agent."""
    c = []
    for i, v in enumerate(bed):
        t = i / RATE
        db = -50 + swing * (2 * abs(t / 3.1 % 1.0 * 2 - 1) - 1)
        for t0, t1 in loud:
            if t0 <= t < t1:
                db = -50 + up_db
        c.append(v * 10 ** (db / 20))
    for start, sound in ((WORDS_AT, _words()),) if sounds is None else sounds:
        for i, v in enumerate(sound):
            c[int(start * RATE) + i] += v
    a = [3000 * math.sin(2 * math.pi * 200 * i / RATE)
         if RATE <= i < 10 * RATE and not (gap and gap[0] <= i / RATE < gap[1]) else 0.0
         for i in range(N)]
    data = array.array("h")
    for x, y in zip(c, a):
        data.extend((max(-32768, min(32767, round(x))), round(y)))
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(data.tobytes())
    return str(path)


def _codes(result):
    return [f["code"] for f in result["signal_check"]["faults"]]


def _overlaps(result):
    return [c["t_sec"] for c in result["candidates"]
            if c["kind"] in ("overlap_while_agent_talking", "agent_start_during_caller")]


def _heard(path, t0, t1, scan_cfg=None):
    """The share of [t0, t1] in which the caller's track is active."""
    caller, _agent, hop, _sr, _dur = scan.activity_tracks(path, trimmed=True, scan_cfg=scan_cfg)
    part = caller[int(t0 / hop):int(t1 / hop)]
    return sum(part) / len(part)


def test_a_passing_car_is_dropped_and_the_words_after_it_are_kept(tmp_path):
    path = _call(tmp_path / "car.wav", bed=_rumble())
    result = scan.scan_recording(path)
    assert _overlaps(result) == [pytest.approx(WORDS_AT, abs=0.1)]
    assert _heard(path, *CAR) == 0.0
    assert _heard(path, WORDS_AT, WORDS_AT + 1.0) > 0.7


def test_a_thud_is_dropped(tmp_path):
    path = _call(tmp_path / "thud.wav", bed=_rumble(), loud=((3.0, 3.5),))
    assert _heard(path, 3.0, 3.5) == 0.0
    assert _heard(path, WORDS_AT, WORDS_AT + 1.0) > 0.7


def test_in_a_cafe_the_background_has_a_pitch_and_nothing_is_dropped(tmp_path):
    street = scan.scan_recording(_call(tmp_path / "street.wav", bed=_rumble(), up_db=10))
    # The same loud stretch, without a pitch, over voices at other tables. A
    # quiet caller in there could not be told from them, so nothing is judged.
    bed = [r if CAR[0] <= i / RATE < CAR[1] else b
           for i, (r, b) in enumerate(zip(_rumble(), _babble()))]
    path = _call(tmp_path / "cafe.wav", bed=bed, up_db=10)
    cafe = scan.scan_recording(path)
    assert "noise_left_out" in _codes(street) and "noise_left_out" not in _codes(cafe)
    assert _overlaps(cafe)[:2] == [pytest.approx(CAR[0], abs=0.1),
                                   pytest.approx(WORDS_AT, abs=0.1)]
    assert _heard(path, *CAR) > 0.9


def test_over_steady_hiss_nothing_is_dropped(tmp_path):
    # A limit: one car on an otherwise steady line stays listed as the caller.
    result = scan.scan_recording(_call(tmp_path / "hiss.wav", bed=_rumble(), swing=0.0,
                                       up_db=17))
    assert _overlaps(result) == [pytest.approx(CAR[0], abs=0.1),
                                 pytest.approx(WORDS_AT, abs=0.1)]
    assert "noise_left_out" not in _codes(result)


def test_a_voice_no_louder_than_the_car_is_kept(tmp_path):
    path = _call(tmp_path / "quiet.wav", bed=_rumble(),
                 sounds=((WORDS_AT, _scaled(_words(), -37)),))
    off = scan.ScanConfig(pitch_share=None)
    assert _heard(path, *CAR) == 0.0 and _heard(path, *CAR, off) > 0.9
    words = (WORDS_AT, WORDS_AT + 1.5)
    assert _heard(path, *words) > 0.7


def _whisper():
    """A whisper has no pitch: the shape of the words, filled with noise."""
    shape, y = [], 0.0
    for v in _words():
        y += 0.005 * (abs(v) - y)
        shape.append(y)
    return _scaled([e * n for e, n in zip(shape, _rumble(2))], -38)


MISSED = "so a whisper or a quiet word can be missed"


def test_a_whisper_lost_with_the_noise_makes_the_call_say_so(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    path = _call(tmp_path / "whisper.wav", bed=_rumble(), loud=(),
                 sounds=((3.0, _whisper()), (WORDS_AT, _words())))
    result = scan.scan_recording(path)
    assert _overlaps(result) == [pytest.approx(WORDS_AT, abs=0.1)]     # it is lost
    assert _codes(result) == ["noise_left_out"]                        # and said
    spans = result["signal_check"]["faults"][0]["left_out"]            # and where
    assert spans[0] == [pytest.approx(3.0, abs=0.2), pytest.approx(4.5, abs=0.2)]
    assert all(e <= WORDS_AT or s >= WORDS_AT + 1.4 for s, e in spans)
    assert not result["signal_check"]["judged"]
    assert cli.main(["check", path]) == 0
    assert MISSED in capsys.readouterr().out


def test_a_call_with_noise_left_out_passes_no_gate(tmp_path, monkeypatch, capsys):
    # The agent talks through the whisper at 4.0 s, which is lost with the noise. The
    # words at 10.3 s come after the agent, so only a short silence is left to find.
    monkeypatch.chdir(tmp_path)
    path = _call(tmp_path / "whisper.wav", bed=_rumble(), loud=(), gap=(7.0, 9.6),
                 sounds=((4.0, _whisper()), (10.3, _words())))
    assert cli.main(["check", path, "--fail-on", "critical"]) == 2
    assert MISSED in capsys.readouterr().err
    report = turn_checks.check_recording(path, max_dead_air_sec=None)
    assert not report.failures and not report.passed
    assert report.to_dict()["not_judged"] == report.not_judged
    assert "NOT JUDGED" in report.summary() and MISSED in report.summary()
    with pytest.raises(turn_checks.TurnTakingError, match="no check failed.*\n.*" + MISSED):
        report.assert_ok()
    for shape in (report.to_dict(), autopsy.run_autopsy(path)[0]):
        sent = otel.normalize(shape)
        assert not sent["passed"] and MISSED in otel._failure_text(sent)
    folder = analyze.analyze_folder(str(tmp_path))[0]
    assert MISSED in folder["scanned"][0]["not_judged"]


def test_a_counted_finding_still_fails_over_noise(tmp_path):
    path = _call(tmp_path / "car.wav", bed=_rumble())
    report = turn_checks.check_recording(path, max_barge_in_overlap_sec=0.1)
    assert [c.name for c in report.failures] == ["barge_in"]
    with pytest.raises(turn_checks.TurnTakingError, match="1 check.s. failed"):
        report.assert_ok()


def test_a_simulated_call_over_noise_keeps_its_failures_and_loses_its_passes():
    verdicts = [{"criterion": "a", "verdict": "pass", "explanation": "yielded"},
                {"criterion": "b", "verdict": "fail", "explanation": "did not yield"}]
    assert turns.without_unclear_passes(verdicts, {"judged": True}) == verdicts
    unclear = turns.without_unclear_passes(
        verdicts, {"judged": False, "message": "not fully judged: too loud"})
    assert [(v["verdict"], v["explanation"]) for v in unclear] == [
        ("unknown", "not judged: too loud"), ("fail", "did not yield")]


def test_a_stretch_without_a_pitch_as_short_as_an_s_is_kept(tmp_path):
    path = _call(tmp_path / "s.wav", bed=_rumble(), loud=((3.0, 3.2),))
    assert _heard(path, 3.05, 3.15) > 0.9
    assert _heard(path, 3.05, 3.15, scan.ScanConfig(pitchless_min_sec=0.0)) == 0.0


def test_a_caller_who_only_whispers_is_not_erased(tmp_path):
    # Nothing on the channel has a pitch: noise alone, or a whisper. Nobody can say.
    path = _call(tmp_path / "all.wav", bed=_rumble(), sounds=())
    assert _heard(path, *CAR) > 0.9
    assert "noise_left_out" not in _codes(scan.scan_recording(path))


def test_every_reader_of_the_recording_leaves_the_car_out(tmp_path, monkeypatch):
    # The caller ends at 7.5 s, a car passes, the agent answers at 9.0 s. With the
    # car as the caller's last words the reply would take 0.2 s.
    monkeypatch.chdir(tmp_path)
    path = _call(tmp_path / "reply.wav", bed=_rumble(), loud=((8.0, 8.8),), gap=(5.0, 9.0))
    result, _page = autopsy.run_autopsy(path)
    hosted = [r["reply_s"] for r in timing.measure(path, result)["replies"]]
    assert hosted == [pytest.approx(1.5, abs=0.15)]
    assert _heard(path, 8.0, 8.8) == 0.0
    seen = []
    real = autopsy_view.scan_turn_data
    monkeypatch.setattr(autopsy_view, "scan_turn_data",
                        lambda *args, **kw: seen.append(real(*args, **kw)) or seen[-1])
    autopsy.run_autopsy(path)
    assert seen[0]["reply_times_sec"] == hosted
    assert not any(t0 < 8.8 and t1 > 8.0 for t0, t1 in seen[0]["caller_turns"])


def test_where_noise_was_left_out_only_a_named_moment_can_be_pinned(tmp_path, monkeypatch):
    # A saved test counts all sound on the caller's channel, the car too.
    monkeypatch.chdir(tmp_path)
    path = _call(tmp_path / "car.wav", bed=_rumble())
    assert not any(c["eligible_actions"] for c in scan.scan_recording(path)["candidates"])
    assert cli.main(["check", path]) == 0
    result, _page = autopsy.run_autopsy(path)
    with pytest.raises(ValueError, match="may not be the caller") as refused:
        pincmd.run_pin(result["id"], from_dir="hotato-output", out_dir="contracts")
    command = str(refused.value).split("yourself: hotato ")[1].split(" (--expect hold")[0]
    assert cli.main(command.replace("CALL.wav", path).replace("SECONDS", "6.0").split()) == 0


def test_the_gate_can_be_turned_off(tmp_path):
    path = _call(tmp_path / "car.wav", bed=_rumble())
    off = scan.scan_recording(path, scan_cfg=scan.ScanConfig(pitch_share=None))
    assert _overlaps(off) == [pytest.approx(CAR[0], abs=0.1), pytest.approx(WORDS_AT, abs=0.1)]
    assert "noise_left_out" not in _codes(off)
    assert "noise_left_out" in _codes(scan.scan_recording(path))


def _nothing_found(tmp_path):
    """The agent talks through a whisper that is lost with the noise."""
    path = _call(tmp_path / "lost.wav", bed=_rumble(), loud=(),
                 sounds=((4.0, _whisper()), (10.3, _words())))
    assert not scan.scan_recording(path)["candidates"]
    return path


def _pcm(path):
    return [array.array("h", (int(v) for v in x)).tobytes() for x in _read(path)]


def _written(run_dir):
    with open(os.path.join(run_dir, "turn-taking.json"), encoding="utf-8") as fh:
        doc = json.load(fh)
    with open(os.path.join(run_dir, "summary.txt"), encoding="utf-8") as fh:
        assert "NOT JUDGED" in fh.read()
    assert not doc["passed"] and MISSED in doc["not_judged"]


def test_the_live_recorders_write_down_a_call_that_was_not_judged(tmp_path):
    path = _nothing_found(tmp_path)
    with pytest.raises(turn_checks.NotJudgedError, match=MISSED) as refused:
        turn_checks.check_recording(path)
    assert not refused.value.report.passed
    caller, agent = _pcm(path)

    rec = realtime_hooks.RealtimeRecorder("openai-realtime", out_dir=str(tmp_path / "rt"))
    rec.caller_audio(caller, RATE, 0.0)
    rec.agent_audio(agent, RATE, 0.0, queued=False)
    assert not rec.finish().passed
    _written(rec.run_dir)

    assert SR == RATE
    session = _session(tmp_path, (caller, agent))
    seen = []
    rep = livekit_reporter.HotatoReporter(out_dir=str(tmp_path / "lk"),
                                          on_report=lambda r, d: seen.append(r.passed))
    rep.attach(session)
    asyncio.run(rep.finish())
    assert seen == [False]
    _written(rep.run_dir)

    obs = _observer(tmp_path)
    for name, pcm in (("_user", caller), ("_bot", agent)):
        setattr(obs, name, SimpleNamespace(samples=len(pcm) // 2, pcm=lambda pcm=pcm: pcm))
    obs.sample_rate = RATE
    assert not asyncio.run(obs.finish()).passed
    _written(obs.run_dir)
    assert len(monitor_sessions.find_sessions(str(tmp_path / "out"), "pipecat")) == 1


def test_a_noisy_run_on_either_side_leaves_the_pair_not_judged(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    for name in ("before", "after", "quiet"):
        os.mkdir(name)
    _call(tmp_path / "before" / "call.wav", bed=_rumble(), loud=(), gap=(7.0, 9.6),
          sounds=((4.0, _whisper()), (10.3, _words())))
    _call(tmp_path / "after" / "call.wav", bed=_rumble())
    gate = ["--against", "before", "--fail-on-worse"]
    # a new critical finding gets no verdict against a run that was not judged
    assert cli.main(["scan", "after", *gate]) == 2
    assert "gate: NOT_JUDGED" in capsys.readouterr().out
    shutil.copy("before/call.wav", "quiet/call.wav")
    assert cli.main(["scan", "quiet", *gate]) == 2                  # nothing was compared
    assert "gate: NOT_JUDGED" in capsys.readouterr().out
    # a noisy run after a judged one gets no verdict either
    assert cli.main(["scan", "before", "--against", "after"]) == 2
    assert "gate: NOT_JUDGED" in capsys.readouterr().out


def test_a_hosted_phone_call_over_noise_gets_no_pass(tmp_path, monkeypatch):
    # The agent stops for the words at 6.0 s: a pass, had no noise been left out.
    path = _call(tmp_path / "yields.wav", bed=_rumble(), gap=(6.4, 9.6))

    def verdicts(folder):
        return simcases.EngineCaseRunner(phone_call=lambda j, to: shutil.copy(path, to) and to)(
            job("persona", "barge-in-missed", tmp=tmp_path / folder, target={
                "kind": "phone", "to_number": "+14155550100", "from_number": "+14155550199"})).verdicts

    seen = verdicts("c1")
    assert any("not judged: " in v["explanation"] for v in seen)
    assert "pass" not in {v["verdict"] for v in seen}
    monkeypatch.setattr(turns, "without_unclear_passes", lambda found, _check: found)
    assert "pass" in {v["verdict"] for v in verdicts("c2")}


def test_the_console_says_why_a_scored_call_was_not_judged(tmp_path):
    path = _call(tmp_path / "gap.wav", bed=_rumble(), loud=(), gap=(7.0, 9.6),
                 sounds=((4.0, _whisper()), (10.3, _words())))
    evidence = _evidence_db(tmp_path)
    _ingest_call(evidence, "call-a", audio_path=path)
    worker, sidecar = _worker(tmp_path, evidence.path)
    assert worker.run_once()["scored"] == 1
    record = sidecar.get_score("call-a")
    assert record["state"] == "SCORED" and MISSED in record["audio"]["not_judged"]


def test_the_exported_trace_says_why_the_call_was_not_judged(tmp_path):
    pytest.importorskip("opentelemetry.sdk.trace")
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    exporter, provider = InMemorySpanExporter(), TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    with pytest.raises(turn_checks.NotJudgedError) as refused:
        turn_checks.check_recording(_nothing_found(tmp_path))
    refused.value.report.to_otel(tracer_provider=provider)
    (root,) = [s for s in exporter.get_finished_spans() if s.name == "hotato.turn_taking"]
    assert root.attributes["hotato.passed"] is False
    assert MISSED in root.attributes["hotato.not_judged"]
