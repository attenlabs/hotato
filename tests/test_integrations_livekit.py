"""hotato.integrations.livekit with FAKE LiveKit objects: LiveKit need not be
installed. The fakes copy the shape verified on livekit-agents 1.9.0: an
AgentSession started with audio in a job context holds a ``RecorderIO`` at
``session._recorder_io`` with ``recording`` and ``output_path``; its file has
the user's input on channel 0 and the agent's played audio on channel 1.
"""

import asyncio
import os

import pytest

from hotato import turn_checks as tc
from hotato.integrations import livekit as hl
from tests._turn_audio import SR, bad_call, clean_call


class FakeRecorderIO:
    def __init__(self, output_path, recording=False):
        self.output_path = output_path
        self.recording = recording


class FakeAgentSession:
    def __init__(self, recorder, on_close=None):
        self._recorder_io = recorder
        self.closed = False
        self._on_close = on_close

    async def aclose(self):
        self.closed = True
        if self._on_close:
            self._on_close()
        self._recorder_io.recording = False


def _session_with(tmp_path, pcm, *, recording=False):
    path = os.path.join(str(tmp_path), "session", "audio.wav")
    os.makedirs(os.path.dirname(path))
    rec = FakeRecorderIO(path, recording=recording)
    if recording:
        # the file only appears when the recorder closes, as in LiveKit
        return FakeAgentSession(rec, on_close=lambda: tc.write_stereo_wav(path, *pcm, SR))
    tc.write_stereo_wav(path, *pcm, SR)
    return FakeAgentSession(rec)


def test_assert_turn_taking_closes_a_recording_session_then_passes(tmp_path):
    session = _session_with(tmp_path, clean_call(), recording=True)
    keep = tmp_path / "kept"
    rep = asyncio.run(hl.assert_turn_taking(session, keep_dir=str(keep)))
    assert session.closed
    assert rep.passed and rep.metrics["turns"] == 2
    (kept,) = os.listdir(keep)
    assert kept.startswith("livekit-") and kept.endswith(".wav")


def test_assert_turn_taking_fails_a_bad_session(tmp_path):
    session = _session_with(tmp_path, bad_call())
    with pytest.raises(AssertionError) as ei:
        asyncio.run(hl.assert_turn_taking(session, keep_dir=str(tmp_path / "k"),
                                          max_dead_air_sec=4.0))
    msg = str(ei.value)
    assert "dead_air" in msg and "talk_over" in msg
    assert "hotato check" in msg  # the kept WAV exists, so it is named


def test_check_session_refuses_a_session_still_recording(tmp_path):
    session = _session_with(tmp_path, clean_call(), recording=True)
    with pytest.raises(RuntimeError, match="still recording"):
        hl.check_session(session, keep_dir=str(tmp_path / "k"))


def test_text_only_session_says_there_is_no_audio(tmp_path, monkeypatch):
    class TextOnly:
        _recorder_io = None

    with pytest.raises(RuntimeError, match="text-only"):
        hl.recording_path(TextOnly())


def test_a_path_is_accepted_directly(tmp_path):
    p = tc.write_stereo_wav(tmp_path / "a.wav", *clean_call(), SR)
    rep = hl.check_session(p, keep_dir=str(tmp_path / "k"))
    assert rep.passed


def test_ogg_decodes_through_pyav_when_available(tmp_path):
    av = pytest.importorskip("av")
    np = pytest.importorskip("numpy")
    # Encode an Ogg Opus the way LiveKit's RecorderIO does (stereo, 48 kHz).
    caller, agent = bad_call()
    c = np.frombuffer(caller, dtype="<i2").astype("float32") / 32768.0
    a = np.frombuffer(agent, dtype="<i2").astype("float32") / 32768.0
    # upsample 16k -> 48k by repetition; good enough for an energy VAD
    block = np.stack([np.repeat(c, 3), np.repeat(a, 3)])
    src = str(tmp_path / "audio.ogg")
    with av.open(src, mode="w", format="ogg") as container:
        stream = container.add_stream("libopus" if _has_codec(av, "libopus") else "opus",
                                      rate=48000, layout="stereo")
        if stream.codec_context.name == "opus":
            stream.codec_context.options["strict"] = "experimental"
        frame = av.AudioFrame.from_ndarray(np.ascontiguousarray(block), format="fltp",
                                           layout="stereo")
        frame.sample_rate = 48000
        for pkt in stream.encode(frame):
            container.mux(pkt)
        for pkt in stream.encode(None):
            container.mux(pkt)
    rep = hl.check_session(src, keep_dir=str(tmp_path / "k"))
    # channel order survives the round trip: the agent is the one talking over
    assert {x.name for x in rep.failures} == {"talk_over", "dead_air"}


def _has_codec(av, name):
    try:
        av.Codec(name, "w")
        return True
    except Exception:
        return False


def test_decode_rejects_truncated_wav_before_publish(tmp_path):
    src = tmp_path / 'session.wav'
    dst = tmp_path / 'kept' / 'call.wav'
    src.write_bytes(b'RIFF')
    with pytest.raises(ValueError, match='WAV'):
        hl.decode_to_wav(str(src), str(dst))
    assert not dst.exists()


def test_pyav_output_bound_counts_frames(tmp_path, monkeypatch):
    import sys
    from contextlib import nullcontext
    from types import SimpleNamespace

    src = tmp_path / 'session.ogg'
    src.write_bytes(b'OggS')
    dst = tmp_path / 'kept' / 'call.wav'
    stream = SimpleNamespace(codec_context=SimpleNamespace(channels=2, sample_rate=48000))
    frame = SimpleNamespace(samples=2**31, sample_rate=48000)
    container = SimpleNamespace(streams=SimpleNamespace(audio=[stream]),
                                decode=lambda _: iter([frame]))
    fake = SimpleNamespace(open=lambda *a, **kw: nullcontext(container),
                           AudioResampler=lambda **kw: SimpleNamespace(
                               resample=lambda f: pytest.fail('oversized frame')))
    monkeypatch.setitem(sys.modules, 'av', fake)
    with pytest.raises(ValueError):
        hl.decode_to_wav(str(src), str(dst))
    assert not dst.exists()
