"""hotato.integrations.pipecat with FAKE Pipecat objects: Pipecat itself
need not be installed. The fakes copy the shape verified on pipecat-ai 1.17.0:
``pipecat.evals.client`` looks ``EvalClientRecorder`` up as a module global
when an audio-mode run records, and the recorder keeps the two sides as
``_user`` / ``_bot`` tracks with ``first`` and ``async rendered(rate, start)``.
"""

import asyncio
import os
import types
import wave

import pytest

from hotato.integrations import pipecat as hp
from tests._turn_audio import SR, bad_call, clean_call


class _FakeTrack:
    def __init__(self, pcm: bytes, first: float):
        self._pcm = pcm
        self.first = first if pcm else None

    async def rendered(self, out_rate, start):
        lead = int((self.first - start) * out_rate) * 2
        return b"\x00" * lead + self._pcm


class FakeEvalClientRecorder:
    """Pipecat's recorder: writes the two sides MIXED to one channel."""

    def __init__(self, sample_rate):
        self._rate = sample_rate
        self._user = _FakeTrack(b"", 0.0)
        self._bot = _FakeTrack(b"", 0.0)

    def load(self, user_pcm, bot_pcm):
        self._user = _FakeTrack(user_pcm, 100.0)
        self._bot = _FakeTrack(bot_pcm, 100.0)

    async def write(self, path):
        if self._user.first is None and self._bot.first is None:
            return False
        n = max(len(self._user._pcm), len(self._bot._pcm))
        with wave.open(str(path), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(self._rate)
            wf.writeframes(b"\x00" * n)
        return True


def _fake_client_module():
    return types.SimpleNamespace(EvalClientRecorder=FakeEvalClientRecorder)


def _run_eval(mod, record_path, pcm):
    """What an audio-mode Pipecat eval does with record_path set: build the
    recorder by its module-global name, feed it, write on stop()."""
    rec = mod.EvalClientRecorder(SR)
    rec.load(*pcm)
    return asyncio.run(rec.write(record_path))


def test_clean_eval_passes_and_keeps_pipecats_mono_file(tmp_path):
    mod = _fake_client_module()
    record = tmp_path / "run.wav"
    with hp.turn_taking(client_module=mod) as cap:
        assert mod.EvalClientRecorder is not FakeEvalClientRecorder
        assert _run_eval(mod, str(record), clean_call()) is True
    assert mod.EvalClientRecorder is FakeEvalClientRecorder  # restored
    stereo = tmp_path / "run.hotato.wav"
    assert cap.recordings == [str(stereo)]
    with wave.open(str(record), "rb") as wf:
        assert wf.getnchannels() == 1  # Pipecat's own artifact untouched
    with wave.open(str(stereo), "rb") as wf:
        assert wf.getnchannels() == 2
    (rep,) = cap.check()
    assert rep.passed and rep.metrics["turns"] == 2


def test_bad_eval_fails_on_exit_with_the_numbers(tmp_path):
    mod = _fake_client_module()
    with pytest.raises(AssertionError) as ei:
        with hp.turn_taking(client_module=mod, max_dead_air_sec=4.0):
            _run_eval(mod, str(tmp_path / "bad.wav"), bad_call())
    assert "dead_air" in str(ei.value) and "talk_over" in str(ei.value)
    assert mod.EvalClientRecorder is FakeEvalClientRecorder


def test_no_recording_inside_the_block_is_a_failure_not_a_pass():
    mod = _fake_client_module()
    with pytest.raises(AssertionError, match="record_path"):
        with hp.turn_taking(client_module=mod):
            pass


def test_async_with_and_collect_only(tmp_path):
    mod = _fake_client_module()

    async def scenario():
        async with hp.turn_taking(client_module=mod, assert_on_exit=False) as cap:
            rec = mod.EvalClientRecorder(SR)
            rec.load(*bad_call())
            await rec.write(str(tmp_path / "a.wav"))
        return cap

    cap = asyncio.run(scenario())
    (rep,) = cap.check()
    assert not rep.passed


def test_an_exception_in_the_block_propagates_and_restores():
    mod = _fake_client_module()
    with pytest.raises(KeyError):
        with hp.turn_taking(client_module=mod):
            raise KeyError("eval broke")
    assert mod.EvalClientRecorder is FakeEvalClientRecorder


def test_nesting_is_refused():
    mod = _fake_client_module()
    with hp.turn_taking(client_module=mod, require_recording=False):
        with pytest.raises(RuntimeError, match="nested"):
            hp.turn_taking(client_module=mod).__enter__()


def test_a_recorder_shape_change_is_reported_not_swallowed(tmp_path):
    class OtherRecorder(FakeEvalClientRecorder):
        async def write(self, path):
            del self._user  # a future Pipecat without the attribute
            return True

    mod = types.SimpleNamespace(EvalClientRecorder=OtherRecorder)
    with pytest.raises(AssertionError, match="1.17.0"):
        with hp.turn_taking(client_module=mod):
            rec = mod.EvalClientRecorder(SR)
            asyncio.run(rec.write(str(tmp_path / "x.wav")))


def test_stereo_path_for():
    # Only the extension changes; the caller's own separators are kept, so the
    # expected value is not built with os.path.join (a backslash on Windows).
    assert hp.stereo_path_for("runs/a/scenario.wav") == "runs/a/scenario.hotato.wav"
    assert hp.stereo_path_for(os.path.join("runs", "b.wav")) == os.path.join(
        "runs", "b.hotato.wav")


class FakeAudioBufferProcessor:
    """Pipecat's AudioBufferProcessor surface the recorder uses."""

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.handlers = {}

    def add_event_handler(self, name, handler):
        self.handlers.setdefault(name, []).append(handler)

    async def emit(self, name, *args):
        for h in self.handlers.get(name, []):
            await h(self, *args)


def test_bot_side_recorder_writes_stereo_and_checks(tmp_path):
    out = tmp_path / "bot-session.wav"
    seen = []
    proc = hp.recorder(str(out), processor_cls=FakeAudioBufferProcessor,
                       on_written=seen.append)
    assert proc.kwargs == {"sample_rate": 16000, "num_channels": 2,
                           "auto_start_recording": True}
    user, bot = bad_call()
    half = len(user) // 2 & ~1

    async def drive():
        # buffer_size > 0: two chunks, then the stop.
        await proc.emit("on_track_audio_data", user[:half], bot[:half], SR, 2)
        await proc.emit("on_track_audio_data", user[half:], bot[half:], SR, 2)
        await proc.emit("on_recording_stopped")

    asyncio.run(drive())
    assert seen == [str(out)]
    from hotato.turn_checks import check_recording

    rep = check_recording(out)
    assert {c.name for c in rep.failures} == {"talk_over", "dead_air"}
