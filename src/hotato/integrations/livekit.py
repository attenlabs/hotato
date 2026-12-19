"""LiveKit Agents integration: turn-taking checks on an AgentSession.

LiveKit's pytest helpers (``session.run(user_input=...)`` and
``result.expect``) check what the agent says and which tools it calls; they
do not measure talk-over, cut-offs or dead air from the audio. An
``AgentSession`` that runs with audio inside a job context (a real job, or
``livekit.agents.testing.fake_job_context`` in a test) with recording on
records the session as a two-channel Ogg Opus file: the user's input audio on channel 0
and the agent's played-out audio on channel 1, on one timeline. That is the
channel layout hotato reads (caller ch0, agent ch1), so this module decodes
that file and runs :mod:`hotato.turn_checks` on it.

One line at the end of an audio test::

    from hotato.integrations.livekit import assert_turn_taking

    with fake_job_context(room=room):
        session = AgentSession(...)
        await session.start(agent=MyAgent(), room=room, record=RECORD_AUDIO_ONLY)
        ...                                               # the conversation
        await assert_turn_taking(session, max_dead_air_sec=4.0)   # the added line

``assert_turn_taking`` closes the session first when it is still recording
(the recorder only finishes its file on close), decodes the recording to a
two-channel WAV under ``hotato-output/`` (kept, so a failure can be opened
with ``hotato check``), and raises ``AssertionError`` on a failed check.

Recording is on when ``session.start(record=...)`` turns it on; left unset,
LiveKit defers to the job's server-side setting, which a fake job leaves
off. ``RECORD_AUDIO_ONLY`` (below) records the audio and turns off the
trace, log and transcript keys. In a hosted LiveKit Cloud job the same
options decide what the SDK uploads to LiveKit Cloud.

A text-only test (``session.run(user_input=...)`` with no room) has no audio,
so there is nothing to measure; the call says so instead of passing.

Decoding uses PyAV (``av``), which ``livekit-agents`` already depends on,
and falls back to an ``ffmpeg`` on PATH. Verified against livekit-agents
1.9.0 (``livekit.agents.voice.recorder_io.RecorderIO``: channel 0 =
``record_input``, channel 1 = ``record_output``; ``audio.ogg`` in the job's
``session_directory``).
"""

from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
import wave
from typing import Any, Optional, Union

from .. import audioin
from ..errors import open_regular, require_regular_file
from ..turn_checks import TurnTakingReport, check_recording

__all__ = [
    "DEFAULT_KEEP_DIR",
    "RECORD_AUDIO_ONLY",
    "assert_turn_taking",
    "check_session",
    "decode_to_wav",
    "recording_path",
]

DEFAULT_KEEP_DIR = "hotato-output"
DEFAULT_SAMPLE_RATE = 16000

# For ``AgentSession.start(record=...)``: LiveKit's RecordingOptions default
# every key it is not given to True, so the other keys are named off here.
RECORD_AUDIO_ONLY = {"audio": True, "traces": False, "logs": False, "transcript": False}

_INSTALL_HINT = (
    "LiveKit Agents is not installed. Install the optional extra:  "
    "pip install 'hotato[livekit]'"
)

_NO_AUDIO = (
    "this LiveKit session has no audio recording to measure. hotato reads the "
    "session's own two-channel recording, which LiveKit writes only for an "
    "AgentSession started with audio inside a job context (a real job, or "
    "livekit.agents.testing.fake_job_context(room=...) in a test) with "
    "recording on: session.start(..., record=hotato.integrations.livekit."
    "RECORD_AUDIO_ONLY). Left unset, LiveKit defers to the job's server-side "
    "setting, which a fake job leaves off. A text-only "
    "session.run(user_input=...) test has no audio."
)


def _recorder(session: Any) -> Any:
    return getattr(session, "_recorder_io", None)


def recording_path(session_or_path: Union[str, "os.PathLike[str]", Any]) -> str:
    """The session's two-channel recording file. Accepts a path (returned as
    is), or an ``AgentSession`` whose recorder has finished writing."""
    if isinstance(session_or_path, (str, os.PathLike)):
        return os.fspath(session_or_path)
    rec = _recorder(session_or_path)
    if rec is not None:
        if getattr(rec, "recording", False):
            raise RuntimeError(
                "the LiveKit session is still recording; close it first "
                "(await session.aclose(), or leave its `async with` block). "
                "assert_turn_taking() does this for you.")
        out = getattr(rec, "output_path", None)
        if out is not None:
            return os.fspath(out)
    try:
        from livekit.agents import get_job_context
    except ImportError:
        get_job_context = None
    if get_job_context is not None:
        ctx = get_job_context(required=False)
        if ctx is not None:
            candidate = os.path.join(os.fspath(ctx.session_directory), "audio.ogg")
            if os.path.isfile(candidate):
                return candidate
    raise RuntimeError(_NO_AUDIO)


def _decode_with_av(src: str, dst: str, sample_rate: int) -> None:
    import av  # livekit-agents depends on PyAV

    limit = audioin._decode_limit(os.path.getsize(src))
    # LiveKit records Ogg Opus. Do not probe arbitrary input protocols.
    with open_regular(src) as fh, av.open(fh, format="ogg") as container:
        if not container.streams.audio:
            raise ValueError("LiveKit recording has no audio stream")
        stream = container.streams.audio[0]
        channels = stream.codec_context.channels
        audioin._check_layout(channels, stream.codec_context.sample_rate)
        if channels != 2:
            raise ValueError(f"{src!r} has {channels} channels; expected two-channel LiveKit audio")
        resampler = av.AudioResampler(format="s16", layout="stereo", rate=sample_rate)
        with wave.open(dst, "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            remaining = limit - 44

            def emit(frame):
                nonlocal remaining
                for out in resampler.resample(frame):
                    if not 0 < out.samples <= remaining // 4:
                        raise ValueError("LiveKit decoded audio exceeds the WAV size limit")
                    remaining -= out.samples * 4
                    wf.writeframes(out.to_ndarray().tobytes())

            for frame in container.decode(stream):
                audioin._check_layout(channels, frame.sample_rate)
                if not 0 < frame.samples <= min(1 << 20, limit // 4):
                    raise ValueError("invalid LiveKit audio frame size")
                emit(frame)
            emit(None)


def decode_to_wav(src: str, dst: str, *, sample_rate: int = DEFAULT_SAMPLE_RATE) -> str:
    """Decode a LiveKit Ogg Opus recording or copy a valid WAV. Publish only
    complete files; do not follow existing output links."""
    require_regular_file(src)
    audioin._check_layout(2, sample_rate)
    parent = os.path.dirname(dst) or "."
    os.makedirs(parent, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=parent) as stage:
        tmp = os.path.join(stage, "session.wav")
        if src.lower().endswith(".wav"):
            with audioin._open_wav(src) as wf:
                while wf.readframes(4096):  # also check float samples
                    pass
            shutil.copyfile(src, tmp)
        else:
            try:
                import av  # noqa: F401
            except ImportError:
                audioin.ffmpeg_to_wav(src, "Ogg", stage, "session.wav", stereo_rate=sample_rate)
            else:
                try:
                    _decode_with_av(src, tmp, sample_rate)
                except (OSError, EOFError, OverflowError, wave.Error) as exc:
                    raise ValueError(f"could not decode LiveKit audio {src!r}") from exc
        with audioin._open_wav(tmp):
            pass
        os.replace(tmp, dst)
    return dst


def _kept_name(src: str) -> str:
    h = hashlib.sha256()
    with open_regular(src, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return f"livekit-{h.hexdigest()[:12]}.wav"


def check_session(
    session_or_path: Any,
    *,
    keep_dir: str = DEFAULT_KEEP_DIR,
    label: Optional[str] = None,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    **limits: Optional[float],
) -> TurnTakingReport:
    """Decode the session's recording into ``keep_dir`` and return the
    :class:`~hotato.turn_checks.TurnTakingReport` (never asserts). The
    session must be closed already; see :func:`assert_turn_taking`."""
    src = recording_path(session_or_path)
    if not os.path.isfile(src):
        raise RuntimeError(f"{src!r}: the recording file does not exist. " + _NO_AUDIO)
    dst = os.path.join(keep_dir, _kept_name(src))
    decode_to_wav(src, dst, sample_rate=sample_rate)
    return check_recording(dst, label=label, **limits)


async def assert_turn_taking(
    session: Any,
    *,
    close: bool = True,
    keep_dir: str = DEFAULT_KEEP_DIR,
    label: Optional[str] = None,
    **limits: Optional[float],
) -> TurnTakingReport:
    """Close the session if it is still recording (``close=True``), then check
    its recording and raise ``AssertionError`` on a failed check. Returns the
    report when every check passes."""
    rec = _recorder(session)
    if close and rec is not None and getattr(rec, "recording", False):
        await session.aclose()
    report = check_session(session, keep_dir=keep_dir, label=label, **limits)
    return report.assert_ok()
