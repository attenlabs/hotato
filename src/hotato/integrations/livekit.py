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
with ``hotato autopsy``), and raises ``AssertionError`` on a failed check.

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
import subprocess
import wave
from typing import Any, Optional, Union

from ..errors import open_regular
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

    with av.open(src) as container:
        stream = container.streams.audio[0]
        channels = stream.codec_context.channels
        if channels < 2:
            raise ValueError(
                f"{src!r} has {channels} channel; LiveKit's session recording "
                "is two-channel (user ch0, agent ch1)")
        resampler = av.AudioResampler(format="s16", layout="stereo", rate=sample_rate)
        with wave.open(dst, "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            for frame in container.decode(stream):
                for out in resampler.resample(frame):
                    wf.writeframes(out.to_ndarray().tobytes())
            for out in resampler.resample(None):
                wf.writeframes(out.to_ndarray().tobytes())


def _decode_with_ffmpeg(src: str, dst: str, sample_rate: int) -> None:
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise RuntimeError(
            "decoding the LiveKit recording needs PyAV (pip install "
            "'hotato[livekit]') or ffmpeg on PATH")
    subprocess.run(
        [ffmpeg, "-nostdin", "-loglevel", "error", "-y", "-i", src,
         "-ac", "2", "-ar", str(sample_rate), "-c:a", "pcm_s16le", dst],
        check=True,
    )


def decode_to_wav(src: str, dst: str, *, sample_rate: int = DEFAULT_SAMPLE_RATE) -> str:
    """Decode a recording (LiveKit writes Ogg Opus) to a 16-bit two-channel
    WAV, channel order preserved. A ``.wav`` source is copied as is."""
    parent = os.path.dirname(dst)
    if parent:
        os.makedirs(parent, exist_ok=True)
    if src.lower().endswith(".wav"):
        shutil.copyfile(src, dst)
        return dst
    try:
        import av  # noqa: F401
    except ImportError:
        _decode_with_ffmpeg(src, dst, sample_rate)
    else:
        _decode_with_av(src, dst, sample_rate)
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
