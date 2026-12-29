"""Pipecat integration: turn-taking checks on a Pipecat eval or bot session.

Pipecat Evals checks what the bot says and does; it does not measure
talk-over, cut-offs or dead air from the audio. Its own recording
(``record_path=`` / ``record: true``) is mixed down to ONE channel, which
cannot say who talked over whom. This module keeps the two parties apart and
runs :mod:`hotato.turn_checks` on the result.

Two ways in, both one line:

1. Around an existing Pipecat Evals run (the eval client's side)::

       from hotato.integrations.pipecat import turn_taking

       with turn_taking(max_dead_air_sec=4.0):          # the added line
           result = await session.run()                 # record_path set as usual

   While the block runs, the eval client's recorder also writes a two-channel
   copy next to each recording (``run.wav`` -> ``run.hotato.wav``; user on
   channel 0, bot on channel 1); Pipecat's own mono file is left as it was.
   On leaving the block every recording is checked, and a failed check raises
   ``AssertionError`` with the measured numbers. A block that recorded
   nothing raises too, so a misconfigured eval cannot pass silently.

2. Inside a Pipecat bot pipeline (the bot's side), after ``transport.output()``::

       from hotato.integrations.pipecat import recorder

       rec = recorder("hotato-output/session.wav")      # the added line
       pipeline = Pipeline([transport.input(), stt, llm, tts, transport.output(), rec])
       ...
       check_recording("hotato-output/session.wav").assert_ok()

   ``recorder`` is a stock ``AudioBufferProcessor`` (user and bot tracks kept
   separate) that writes the stereo WAV when recording stops (EndFrame or
   CancelFrame).

What is measured: the timeline Pipecat's recorder builds. The eval recorder
lays each side's audio out from when it was produced or received and closes
up pauses shorter than its 0.2 s gap threshold inside one side's audio; the
bot-side ``AudioBufferProcessor`` inserts silence to keep the two tracks in
step. The checks read those timelines as they are.

Verified against pipecat-ai 1.19.0 (``pipecat.evals.client`` /
``pipecat.evals.client_transport.EvalClientRecorder`` and
``pipecat.processors.audio.audio_buffer_processor.AudioBufferProcessor``).
Pipecat is imported only when one of these functions runs.
"""

from __future__ import annotations

import os
from typing import Any, Callable, List, Optional

from ..turn_checks import TurnTakingReport, check_recording, write_stereo_wav

__all__ = [
    "STEREO_SUFFIX",
    "recorder",
    "stereo_path_for",
    "turn_taking",
]

STEREO_SUFFIX = ".hotato.wav"

_INSTALL_HINT = (
    "Pipecat is not installed. Install the optional extra:  "
    "pip install 'hotato[pipecat]'  (Pipecat Evals also needs its own "
    "extras; see https://docs.pipecat.ai)"
)


def stereo_path_for(record_path: str) -> str:
    """The two-channel copy's path for a Pipecat recording path."""
    base, _ext = os.path.splitext(os.fspath(record_path))
    return base + STEREO_SUFFIX


def _import_eval_client():
    try:
        import pipecat.evals.client as client_mod
    except ImportError as exc:  # pragma: no cover - exercised via fakes
        raise ImportError(_INSTALL_HINT) from exc
    return client_mod


def _make_stereo_recorder(base: type, recordings: List[str],
                          on_error: Callable[[BaseException], None],
                          unwritten: List[Any]) -> type:
    """A subclass of Pipecat's ``EvalClientRecorder`` whose ``write`` also
    writes the two sides as separate channels. The mono file Pipecat writes is
    untouched: ``super().write`` runs first and its return value is kept."""

    class HotatoStereoEvalRecorder(base):  # type: ignore[misc, valid-type]
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            # Pipecat makes one per session it should record, and does not even
            # call write() for a session without audio.
            unwritten.append(self)

        async def write(self, path):  # noqa: D401 - same contract as base
            written = await super().write(path)
            if not written:
                return written
            unwritten[:] = [r for r in unwritten if r is not self]
            try:
                user, bot = self._user, self._bot
                rate = self._rate
                firsts = [t.first for t in (user, bot) if t.first is not None]
                start = min(firsts)
                user_pcm = await user.rendered(rate, start)
                bot_pcm = await bot.rendered(rate, start)
                out = os.path.abspath(stereo_path_for(path))
                if out in recordings:
                    raise RuntimeError(
                        f"two sessions used the same recording path {out!r}; "
                        "give each eval a distinct record_path")
                write_stereo_wav(out, user_pcm, bot_pcm, rate)
                recordings.append(out)
            except AttributeError as exc:
                on_error(RuntimeError(
                    "hotato could not read the two sides from this Pipecat "
                    "version's EvalClientRecorder (verified on pipecat-ai "
                    f"1.19.0): {exc}"))
            except Exception as exc:  # never break the eval run itself
                on_error(exc)
            return written

    HotatoStereoEvalRecorder.__name__ = "HotatoStereoEvalRecorder"
    HotatoStereoEvalRecorder.__qualname__ = "HotatoStereoEvalRecorder"
    return HotatoStereoEvalRecorder


class turn_taking:
    """Context manager: capture every Pipecat Evals recording made inside the
    block as a two-channel WAV and assert the turn-taking checks on exit.

    Keyword limits are those of :func:`hotato.turn_checks.check_recording`
    (``max_talk_over_sec``, ``max_barge_in_overlap_sec``, ``max_dead_air_sec``,
    ``max_response_latency_sec``). ``assert_on_exit=False`` only collects:
    read ``.recordings`` / call ``.check()`` yourself. Works as ``with`` or
    ``async with``. Not safe to nest or to use from two threads at once: it
    swaps one module attribute for the duration of the block.
    """

    def __init__(self, *, label: Optional[str] = None, assert_on_exit: bool = True,
                 require_recording: bool = True, client_module: Any = None,
                 **limits: Optional[float]):
        self.label = label
        self.assert_on_exit = assert_on_exit
        self.require_recording = require_recording
        self.limits = limits
        self.recordings: List[str] = []
        self.errors: List[BaseException] = []
        self._client_module = client_module
        self._saved: Any = None
        self._reports: List[TurnTakingReport] = []
        self._unwritten: List[Any] = []

    # -- patch / restore ---------------------------------------------------

    def _enter(self) -> "turn_taking":
        mod = self._client_module or _import_eval_client()
        base = getattr(mod, "EvalClientRecorder", None)
        if base is None:
            raise RuntimeError(
                "pipecat.evals.client has no EvalClientRecorder; hotato's "
                "Pipecat Evals capture is verified on pipecat-ai 1.19.0")
        if getattr(base, "_hotato_stereo", False):
            raise RuntimeError("hotato turn_taking() blocks cannot be nested")
        self._client_module = mod
        self._saved = base
        # Each entry owns its captures, even when a fixture reuses the manager.
        self.recordings = []
        self.errors = []
        self._reports = []
        self._unwritten = []
        cls = _make_stereo_recorder(base, self.recordings, self.errors.append, self._unwritten)
        cls._hotato_stereo = True
        mod.EvalClientRecorder = cls
        return self

    def _exit(self, exc_type) -> bool:
        if self._client_module is not None and self._saved is not None:
            self._client_module.EvalClientRecorder = self._saved
            self._saved = None
        if exc_type is None and self.assert_on_exit:
            self.assert_ok()
        return False

    def __enter__(self) -> "turn_taking":
        return self._enter()

    def __exit__(self, exc_type, exc, tb) -> bool:
        return self._exit(exc_type)

    async def __aenter__(self) -> "turn_taking":
        return self._enter()

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return self._exit(exc_type)

    # -- results -------------------------------------------------------------

    def check(self) -> List[TurnTakingReport]:
        """Run the checks on every captured recording (once; cached)."""
        # check() can also be called before the last recorder has written.
        for p in self.recordings[len(self._reports):]:
            self._reports.append(
                check_recording(p, label=self.label or os.path.basename(p), **self.limits)
            )
        return list(self._reports)

    def assert_ok(self) -> List[TurnTakingReport]:
        if self.errors:
            raise AssertionError(
                f"hotato could not capture the eval audio: {self.errors[0]}")
        if not self.recordings and self.require_recording:
            raise AssertionError(
                "hotato turn_taking(): no conversation audio was recorded inside "
                "the block. Pass record_path= to the eval session (or set "
                "record: true in the suite) and run an audio-mode scenario; a "
                "text-mode scenario has no audio to measure.")
        # Inside the block a session may still be running, so ask only after it.
        if self._unwritten and self.require_recording and self._saved is None:
            raise AssertionError(
                f"hotato turn_taking(): {len(self._unwritten)} of "
                f"{len(self._unwritten) + len(self.recordings)} sessions in the block "
                "recorded no conversation audio, so nothing was checked for them. "
                "require_recording=False accepts that.")
        reports = self.check()
        for r in reports:
            r.assert_ok()
        return reports


def recorder(path: str, *, sample_rate: int = 16000,
             processor_cls: Any = None,
             on_written: Optional[Callable[[str], None]] = None) -> Any:
    """A Pipecat ``AudioBufferProcessor`` that writes the session as a
    two-channel WAV at ``path`` (user ch0, bot ch1) when recording stops.
    Place it after ``transport.output()``. Recording starts with the pipeline
    (``auto_start_recording=True``). An older file at ``path`` is moved
    to ``path + ".previous"`` first, so a run without audio cannot be checked on
    an earlier call."""
    if processor_cls is None:
        try:
            from pipecat.processors.audio.audio_buffer_processor import (
                AudioBufferProcessor as processor_cls,
            )
        except ImportError as exc:  # pragma: no cover - exercised via fakes
            raise ImportError(_INSTALL_HINT) from exc

    proc = processor_cls(sample_rate=sample_rate, num_channels=2,
                         auto_start_recording=True)
    if os.path.isfile(path):
        os.replace(path, os.fspath(path) + ".previous")
    user = bytearray()
    bot = bytearray()
    state = {"rate": sample_rate}

    async def _on_tracks(_proc, user_audio, bot_audio, rate, _num_channels):
        user.extend(user_audio)
        bot.extend(bot_audio)
        state["rate"] = rate

    async def _on_stopped(_proc):
        if not user and not bot:
            return
        write_stereo_wav(path, bytes(user), bytes(bot), state["rate"])
        user.clear()
        bot.clear()
        if on_written is not None:
            on_written(path)

    proc.add_event_handler("on_track_audio_data", _on_tracks)
    proc.add_event_handler("on_recording_stopped", _on_stopped)
    return proc
