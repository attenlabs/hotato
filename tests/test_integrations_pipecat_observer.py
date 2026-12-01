"""hotato.integrations.pipecat_observer with FAKE Pipecat objects: Pipecat need
not be installed. The fakes copy the shapes verified on pipecat-ai 1.17.0:
``BaseObserver(observe_every_push=...)`` with async ``on_push_frame(data)`` and
``cleanup()``; ``FramePushed`` with ``source``, ``destination``, ``frame``,
``direction``, ``timestamp`` (pipeline clock, ns) and ``first_push``; audio
frames with ``audio``, ``sample_rate`` and ``num_channels``; the output
transport (a ``BaseOutputTransport``) pushing each written audio chunk, then
the ``EndFrame``, downstream. Frames are matched by class name, so plain
classes with Pipecat's names stand in for them.
"""

import array
import asyncio
import json
import os
import sys
from types import SimpleNamespace

import pytest

from hotato.integrations import pipecat_observer as po
from tests._turn_audio import SR, bad_call, clean_call, track


class BaseObserver:
    def __init__(self, *, observe_every_push=True, **kwargs):
        self.observe_every_push = observe_every_push
        self.cleaned = False

    async def cleanup(self):
        self.cleaned = True


class BaseInputTransport:
    pass

class BaseOutputTransport:
    pass

class DailyOutputTransport(BaseOutputTransport):
    pass

class TTSService:
    pass

class STTService:
    pass



class InputAudioRawFrame:
    def __init__(self, audio, sample_rate=SR, num_channels=1):
        self.audio, self.sample_rate, self.num_channels = audio, sample_rate, num_channels


class UserAudioRawFrame(InputAudioRawFrame):
    pass

class OutputAudioRawFrame:
    def __init__(self, audio, sample_rate=SR, num_channels=1):
        self.audio, self.sample_rate, self.num_channels = audio, sample_rate, num_channels


class TTSAudioRawFrame(OutputAudioRawFrame):
    pass

class EndFrame:
    pass

class BotStartedSpeakingFrame:
    pass

class UserStartedSpeakingFrame:
    pass

class TranscriptionFrame:
    def __init__(self, text):
        self.text = text


class FunctionCallInProgressFrame:
    def __init__(self, name, call_id, arguments):
        self.function_name, self.tool_call_id, self.arguments = name, call_id, arguments


INPUT, OUTPUT, TTS, STT = BaseInputTransport(), DailyOutputTransport(), TTSService(), STTService()
CHUNK = 0.02


def _push(obs, source, frame, t_sec, first=True):
    data = SimpleNamespace(source=source, destination=None, frame=frame,
                           direction="DOWNSTREAM", timestamp=int(round(t_sec * 1e9)),
                           first_push=first)
    return obs.on_push_frame(data)


def _chunks(pcm, rate):
    step = int(CHUNK * rate) * 2
    for i in range(0, len(pcm), step):
        yield i / 2 / rate, pcm[i:i + step]


def _resample_24k(pcm):
    a = array.array("h")
    a.frombytes(pcm)
    return array.array("h", (a[int(i * 2 / 3)] for i in range(len(a) * 3 // 2))).tobytes()


def _spans_only(pcm, spans, rate):
    """The chunks of pcm inside the speaking spans: an output transport sends
    nothing between bot utterances."""
    for t, chunk in _chunks(pcm, rate):
        if any(a <= t < b for a, b in spans):
            yield t, chunk


async def _run(obs, caller, agent, agent_spans, *, burst=False, extra=None):
    """Feed a call through the observer as Pipecat would, in time order."""
    agent24 = _resample_24k(agent)
    pushes = [(t, INPUT, InputAudioRawFrame(c), True) for t, c in _chunks(caller, SR)]
    for a, b in agent_spans:
        for t, c in _spans_only(agent24, [(a, b)], 24000):
            when = a if burst else t + CHUNK  # pushed after the write
            pushes.append((when, OUTPUT, OutputAudioRawFrame(c, 24000), True))
            # the TTS service's own push of the same audio is not playback
            pushes.append((a - 0.3, TTS, TTSAudioRawFrame(c, 24000), True))
    pushes += extra or []
    pushes.sort(key=lambda p: p[0])
    for t, src, frame, first in pushes:
        await _push(obs, src, frame, max(0.0, t), first)
        if isinstance(frame, InputAudioRawFrame):  # passed on by STT: not first
            await _push(obs, STT, frame, max(0.0, t), False)
    end = max(p[0] for p in pushes) + 0.5
    await _push(obs, OUTPUT, EndFrame(), end)


CLEAN_SPANS = [(2.6, 5.0), (7.5, 9.5)]
BAD_SPANS = [(1.2, 4.5), (12.8, 15.0)]


def _observer(tmp_path, **kw):
    return po.observer_class(BaseObserver)(out_dir=str(tmp_path / "out"), **kw)


def test_clean_call_passes_and_writes_the_files(tmp_path):
    seen = []
    obs = _observer(tmp_path, label="clean", on_report=lambda r, d: seen.append(d))
    assert obs.observe_every_push is True
    asyncio.run(_run(obs, *clean_call(), CLEAN_SPANS))
    assert obs.error is None
    rep = obs.report
    assert rep.passed and rep.metrics["turns"] == 2
    run_dir = str(tmp_path / "out" / "clean")
    assert seen == [run_dir]
    assert {"session.wav", "turn-taking.json", "events.jsonl", "summary.txt"} <= set(
        os.listdir(run_dir))
    with open(os.path.join(run_dir, "turn-taking.json"), encoding="utf-8") as fh:
        assert json.load(fh)["passed"] is True


def test_bad_call_fails_talk_over_and_dead_air(tmp_path):
    obs = _observer(tmp_path, max_dead_air_sec=4.0)
    asyncio.run(_run(obs, *bad_call(), BAD_SPANS))
    assert obs.error is None and not obs.report.passed
    assert {c.name for c in obs.report.failures} == {"talk_over", "dead_air"}
    talk = obs.report.check("talk_over")
    assert abs(talk.at_sec - 1.2) < 0.1


def test_a_burst_of_bot_audio_is_laid_end_to_end(tmp_path):
    """A transport that accepts audio faster than real time pushes a whole
    utterance at once: it is placed from its first push, contiguous."""
    obs = _observer(tmp_path)
    asyncio.run(_run(obs, *clean_call(), CLEAN_SPANS, burst=True))
    assert obs.report.passed and obs.report.metrics["turns"] == 2


def test_events_metadata_only_by_default(tmp_path):
    extra = [
        (0.5, INPUT, UserStartedSpeakingFrame(), True),
        (2.6, OUTPUT, BotStartedSpeakingFrame(), True),
        (2.6, OUTPUT, BotStartedSpeakingFrame(), True),  # pushed both ways
        (2.2, STT, TranscriptionFrame("a table for four"), True),
        (2.3, TTS, FunctionCallInProgressFrame("book_table", "c1", {"party": 4}), True),
    ]
    obs = _observer(tmp_path)
    asyncio.run(_run(obs, *clean_call(), CLEAN_SPANS, extra=extra))
    with open(os.path.join(obs.run_dir, "events.jsonl"), encoding="utf-8") as fh:
        text = fh.read()
    events = [json.loads(line) for line in text.splitlines()]
    assert [e["event"] for e in events] == [
        "user_started_speaking", "function_call_started", "bot_started_speaking"]
    assert events[1]["function"] == "book_table" and events[1]["call_id"] == "c1"
    assert events[0]["t_sec"] == 0.5 and events[2]["t_sec"] == 2.6
    assert "a table for four" not in text and "party" not in text


def test_transcripts_only_on_request(tmp_path):
    extra = [(2.2, STT, TranscriptionFrame("a table for four"), True)]
    obs = _observer(tmp_path, include_content=True)
    asyncio.run(_run(obs, *clean_call(), CLEAN_SPANS, extra=extra))
    with open(os.path.join(obs.run_dir, "events.jsonl"), encoding="utf-8") as fh:
        events = [json.loads(line) for line in fh]
    assert events == [{"event": "user_transcript", "text": "a table for four", "t_sec": 2.2}]


def test_cleanup_scores_once_and_calls_the_base(tmp_path):
    obs = _observer(tmp_path)

    async def run():
        await _run(obs, *clean_call(), CLEAN_SPANS)
        first = obs.report
        await obs.cleanup()
        return first, await obs.finish()

    first, again = asyncio.run(run())
    assert first is again and obs.cleaned


def test_cleanup_without_an_end_frame_still_scores(tmp_path):
    obs = _observer(tmp_path)
    caller, agent = clean_call()

    async def run():
        for t, c in _chunks(caller, SR):
            await _push(obs, INPUT, InputAudioRawFrame(c), t)
        for t, c in _spans_only(agent, CLEAN_SPANS, SR):
            await _push(obs, OUTPUT, OutputAudioRawFrame(c), t)
        await obs.cleanup()

    asyncio.run(run())
    assert obs.report is not None and obs.report.passed


def test_no_bot_audio_is_kept_as_the_error(tmp_path, caplog):
    obs = _observer(tmp_path)
    caller = track([(0.5, 2.0)], 3.0)

    async def run():
        for t, c in _chunks(caller, SR):
            await _push(obs, INPUT, InputAudioRawFrame(c), t)
        with caplog.at_level("ERROR", logger="hotato.pipecat"):
            await _push(obs, OUTPUT, EndFrame(), 3.5)

    asyncio.run(run())
    assert isinstance(obs.error, RuntimeError) and "no bot audio" in str(obs.error)
    assert "could not score" in caplog.text
    with pytest.raises(RuntimeError):
        asyncio.run(obs.finish())


def test_stereo_frames_are_mixed_down():
    tr = po._Track(SR, 0.2)
    pcm = array.array("h", [100, 300] * 10).tobytes()
    tr.push(0.0, InputAudioRawFrame(pcm, SR, 2))
    assert list(tr.samples) == [200] * 10


def test_without_pipecat_the_observer_names_the_extra(monkeypatch):
    monkeypatch.setitem(sys.modules, "pipecat", None)
    monkeypatch.setitem(sys.modules, "pipecat.observers", None)
    monkeypatch.setitem(sys.modules, "pipecat.observers.base_observer", None)
    with pytest.raises(ImportError, match=r"hotato\[pipecat\]"):
        po.HotatoObserver()
