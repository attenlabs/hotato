"""HotatoObserver on a REAL Pipecat pipeline, end to end (no stand-in classes).

The unit tests in test_integrations_pipecat_observer.py use plain classes with
Pipecat's names. They cannot see Pipecat's own shutdown: it cancels the
observer's proxy task as the pipeline ends, which used to cancel the scoring
(a thread hop awaited inside that task) and leave no turn-taking.json or
summary.txt. This test runs real BaseInputTransport / BaseOutputTransport
subclasses in a real PipelineTask with a sample clock and checks the files.

Skips when pipecat-ai is not installed (``pip install 'hotato[pipecat]'``).
"""

import asyncio
import json
import math
import os
import struct

import pytest

pytest.importorskip("pipecat")

from pipecat.frames.frames import (  # noqa: E402
    EndFrame,
    InputAudioRawFrame,
    StartFrame,
    TTSAudioRawFrame,
)
from pipecat.pipeline.pipeline import Pipeline  # noqa: E402
from pipecat.pipeline.runner import PipelineRunner  # noqa: E402
from pipecat.pipeline.task import PipelineTask  # noqa: E402
from pipecat.processors.frame_processor import FrameProcessor  # noqa: E402
from pipecat.transports.base_input import BaseInputTransport  # noqa: E402
from pipecat.transports.base_output import BaseOutputTransport  # noqa: E402
from pipecat.transports.base_transport import TransportParams  # noqa: E402

from hotato.integrations.pipecat_observer import HotatoObserver  # noqa: E402

SR = 16000
CHUNK = 0.02
DUR = 4.0
# caller speaks 0.3-2.3 s; the agent starts at 0.8 s: 1.5 s talk-over
CALLER = (0.3, 2.3)
AGENT = (0.8, 3.0)


def _voice(a, b, f0):
    out = bytearray()
    for i in range(int(DUR * SR)):
        t = i / SR
        v = 0.0
        if a <= t < b:
            env = 0.6 + 0.4 * abs(math.sin(2 * math.pi * 4 * t))
            v = 0.25 * env * sum(math.sin(2 * math.pi * f0 * k * t) / k for k in range(1, 6))
        out += struct.pack("<h", int(max(-1, min(1, v)) * 32767))
    return bytes(out)


CALLER_PCM = _voice(*CALLER, 140)
AGENT_PCM = _voice(*AGENT, 210)
STEP = int(CHUNK * SR) * 2


def _active(chunk):
    return any(abs(x) > 40 for x in struct.unpack("<%dh" % (len(chunk) // 2), chunk))


class WavIn(BaseInputTransport):
    async def start(self, frame: StartFrame):
        await super().start(frame)
        await self.set_transport_ready(frame)
        self.create_task(self._feed())

    async def _feed(self):
        for i in range(0, len(CALLER_PCM), STEP):
            await self.push_audio_frame(InputAudioRawFrame(
                audio=CALLER_PCM[i:i + STEP], sample_rate=SR, num_channels=1))
            await asyncio.sleep(0)  # yield to transport tasks, not a timing assumption


class AgentSource(FrameProcessor):
    async def process_frame(self, frame, direction):
        await super().process_frame(frame, direction)
        await self.push_frame(frame, direction)
        if isinstance(frame, StartFrame):
            self.create_task(self._speak())

    async def _speak(self):
        await self.caller_started.wait()
        for i in range(0, len(AGENT_PCM), STEP):
            chunk = AGENT_PCM[i:i + STEP]
            if _active(chunk):
                await self.push_frame(TTSAudioRawFrame(audio=chunk, sample_rate=SR, num_channels=1))
            await asyncio.sleep(0)  # yield to transport tasks, not a timing assumption


class WavOut(BaseOutputTransport):
    async def start(self, frame: StartFrame):
        await super().start(frame)
        await self.set_transport_ready(frame)

    async def write_audio_frame(self, frame):
        return True


def _run(out_dir):
    obs = HotatoObserver(out_dir=out_dir, label="real")

    async def main():
        p = TransportParams(audio_in_enabled=True, audio_out_enabled=True,
                            audio_in_sample_rate=SR, audio_out_sample_rate=SR)
        source = AgentSource()
        source.caller_started = asyncio.Event()
        delivered = asyncio.Event()
        # The bot only sends active chunks, starting at AGENT[0]. Timestamp the
        # actual frames delivered by Pipecat, not the scheduling of its tasks.
        offsets = {obs._user: 0, obs._bot: int(AGENT[0] * SR)}
        record = obs._audio

        def audio(track, _ts, frame):
            record(track, offsets[track] * 1_000_000_000 // SR, frame)
            offsets[track] += len(frame.audio) // 2
            if track is obs._user:
                source.caller_started.set()
            if offsets[obs._user] >= DUR * SR and offsets[obs._bot] >= AGENT[1] * SR:
                delivered.set()

        obs._audio = audio
        task = PipelineTask(Pipeline([WavIn(p), source, WavOut(p)]), observers=[obs])

        async def ender():
            await delivered.wait()
            await task.queue_frame(EndFrame())

        end = asyncio.create_task(ender())
        try:
            await asyncio.wait_for(PipelineRunner(handle_sigint=False).run(task), timeout=120)
            await end
        except asyncio.TimeoutError:
            pytest.fail("hang guard: real Pipecat pipeline did not finish")
        finally:
            end.cancel()

    asyncio.run(main())
    return obs


def test_observer_writes_every_file_on_a_real_pipeline(tmp_path):
    obs = _run(str(tmp_path))
    run_dir = tmp_path / "real"
    assert obs.error is None, repr(obs.error)
    assert sorted(os.listdir(run_dir)) == [
        "events.jsonl", "session.wav", "summary.txt", "turn-taking.json"]
    doc = json.loads((run_dir / "turn-taking.json").read_text())
    assert doc["passed"] is False
    talk_over = [c for c in doc["checks"] if c["name"] == "talk_over"][0]
    assert talk_over["passed"] is False
    assert talk_over["measured_sec"] == pytest.approx(1.5, abs=0.25)
    assert "FAIL" in (run_dir / "summary.txt").read_text()
    assert obs.report is not None and obs.report.passed is False


def test_failed_scoring_is_retried_by_cleanup(tmp_path, monkeypatch):
    """A first attempt that dies (a cancel at shutdown) is not the final answer."""
    from hotato.integrations import pipecat_observer as po

    obs = _run(str(tmp_path / "a"))
    assert obs.error is None
    real_check = po.check_recording
    calls = {"n": 0}

    def flaky(*a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            raise asyncio.CancelledError()
        return real_check(*a, **k)

    obs2 = HotatoObserver(out_dir=str(tmp_path / "b"), label="retry")
    obs2._user, obs2._bot = obs._user, obs._bot
    monkeypatch.setattr(po, "check_recording", flaky)

    async def go():
        with pytest.raises(asyncio.CancelledError):
            await obs2.finish()
        assert obs2.report is None
        await obs2.cleanup()

    asyncio.run(go())
    assert obs2.report is not None and obs2.error is None
    assert (tmp_path / "b" / "retry" / "summary.txt").is_file()
    assert calls["n"] == 2
