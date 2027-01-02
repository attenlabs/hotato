"""turn_taking and assert_turn_taking on the REAL Pipecat and LiveKit recorders.

test_integrations_pipecat.py and test_integrations_livekit.py use stand-ins with
the frameworks' names, so they keep passing when a new framework release changes
its recorder. These tests record short calls at real time with Pipecat's own
``EvalClientRecorder`` and with a LiveKit ``AgentSession`` inside
``fake_job_context``. No server, model or key is needed.

Each half skips when its framework is not installed.
"""

import asyncio
import time

import pytest

from tests._turn_audio import SR, track

CHUNK = 0.02
STEP = int(CHUNK * SR) * 2
DUR = 4.5
CLEAN = ((0.4, 1.8), (2.3, 4.0))  # caller, agent: the answer comes 0.5 s later
BAD = ((0.3, 2.6), (1.1, 3.8))  # the agent starts 1.5 s before the caller ends


def _feed(spans, seed):
    """[(start time, pcm chunk)] for the speaking span only."""
    pcm = track([spans], DUR, freq=220.0 if seed == 1 else 330.0, seed=seed)
    a, b = (round(t / CHUNK) for t in spans)
    return [(i * CHUNK, pcm[i * STEP:(i + 1) * STEP]) for i in range(a, b)]


async def _at(t0, offset):
    await asyncio.sleep(max(0.0, t0 + offset - time.monotonic()))


def _check(report, name):
    return [c for c in report.to_dict()["checks"] if c["name"] == name][0]


# -- Pipecat Evals -----------------------------------------------------------


def _pipecat_call(call, path, **limits):
    pytest.importorskip("pipecat.evals.client")
    import pipecat.evals.client as client

    from hotato.integrations.pipecat import turn_taking

    async def main():
        with turn_taking(assert_on_exit=False, **limits) as tt:
            # The eval client builds its recorder by this module-level name.
            rec = client.EvalClientRecorder(SR)
            t0 = time.monotonic()

            async def side(add, spans, seed):
                for offset, pcm in _feed(spans, seed):
                    await _at(t0, offset)
                    add(pcm, SR)

            await asyncio.gather(side(rec.add_user, call[0], 1), side(rec.add_bot, call[1], 2))
            assert await rec.write(str(path))
        return tt

    return asyncio.run(main())


def test_pipecat_recorder_clean_call_passes(tmp_path):
    tt = _pipecat_call(CLEAN, tmp_path / "run.wav")
    assert tt.errors == []
    assert tt.recordings == [str(tmp_path / "run.hotato.wav")]
    tt.assert_ok()


def test_pipecat_recorder_talk_over_fails(tmp_path):
    tt = _pipecat_call(BAD, tmp_path / "run.wav")
    assert tt.errors == []
    (report,) = tt.check()
    assert _check(report, "talk_over")["measured_sec"] == pytest.approx(1.5, abs=0.25)
    with pytest.raises(AssertionError, match="talk_over"):
        tt.assert_ok()


# -- LiveKit Agents ----------------------------------------------------------


def _livekit_call(call, keep_dir):
    pytest.importorskip("livekit.agents")
    from livekit import rtc
    from livekit.agents import Agent, AgentSession
    from livekit.agents.testing import fake_job_context
    from livekit.agents.voice import io

    from hotato.integrations.livekit import RECORD_AUDIO_ONLY, assert_turn_taking

    def frame(pcm):
        return rtc.AudioFrame(data=pcm, sample_rate=SR, num_channels=1,
                              samples_per_channel=len(pcm) // 2)

    class Caller(io.AudioInput):
        """The caller's microphone: one 20 ms frame every 20 ms."""

        def __init__(self):
            super().__init__(label="caller")
            self.pcm = track([call[0]], DUR, seed=1)
            self.i = 0
            self.t0 = None

        async def __anext__(self):
            if self.t0 is None:
                self.t0 = time.monotonic()
            self.i += 1
            await _at(self.t0, self.i * CHUNK)
            chunk = self.pcm[(self.i - 1) * STEP:self.i * STEP]
            return frame(chunk if len(chunk) == STEP else b"\0" * STEP)

    class Speaker(io.AudioOutput):
        """The agent's loudspeaker: it reports when a segment played."""

        def __init__(self):
            super().__init__(label="speaker", sample_rate=SR,
                             capabilities=io.AudioOutputCapabilities(pause=False))

        async def capture_frame(self, frame):
            await super().capture_frame(frame)

        def flush(self):
            super().flush()

        def clear_buffer(self):
            pass

    async def main():
        mic, speaker = Caller(), Speaker()
        with fake_job_context():
            session = AgentSession()
            session.input.audio, session.output.audio = mic, speaker
            await session.start(agent=Agent(instructions="test"), record=RECORD_AUDIO_ONLY)
            while mic.t0 is None:
                await asyncio.sleep(0.005)
            begin, end = call[1]
            await _at(mic.t0, begin)
            speaker.on_playback_started(created_at=time.time())
            for offset, pcm in _feed(call[1], 2):
                await _at(mic.t0, offset)
                await session.output.audio.capture_frame(frame(pcm))
            session.output.audio.flush()
            await _at(mic.t0, end)
            speaker.on_playback_finished(playback_position=end - begin, interrupted=False)
            await _at(mic.t0, DUR)
            return await assert_turn_taking(session, keep_dir=str(keep_dir))

    return asyncio.run(main())


def test_livekit_session_clean_call_passes(tmp_path):
    report = _livekit_call(CLEAN, tmp_path)
    assert report.passed
    assert report.metrics["turns"] >= 1


def test_livekit_session_talk_over_fails(tmp_path):
    with pytest.raises(AssertionError, match=r"talk_over: 1\.[3-7]\d*s"):
        _livekit_call(BAD, tmp_path)
