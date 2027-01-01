"""Pipecat observer: score a bot session's turn-taking when the pipeline ends.

An observer sees every frame the pipeline moves without being a processor in
it, so the pipeline itself does not change. Add it to the worker::

    from hotato.integrations.pipecat_observer import HotatoObserver

    worker = PipelineWorker(pipeline, observers=[HotatoObserver(out_dir="hotato-output")])
    await runner.run(worker)

(``PipelineTask(..., observers=[...])`` on Pipecat releases before 1.3.)

When the pipeline ends (the output transport passes on the ``EndFrame`` or
``CancelFrame``, or the observer is cleaned up) it writes, under
``out_dir/<label>/``:

  session.wav       two channels: what the user sent (channel 0) and what the
                    bot played (channel 1), on one timeline
  turn-taking.json  hotato's turn-taking report (``TurnTakingReport.to_dict``):
                    talk_over, barge_in, dead_air, response_latency, the
                    incidents with their times, and pass/fail per check
  events.jsonl      speaking starts and stops, interruptions, function calls
                    and errors, each with ``t_sec`` on the recording's
                    timeline; metadata only by default
  summary.txt       the one-screen PASS/FAIL summary

What is recorded. User audio: each ``InputAudioRawFrame`` when it first enters
the pipeline (from the input transport). Bot audio: each
``OutputAudioRawFrame`` the output transport passes on, which it does only
after writing that chunk to the transport, so this is the audio that went out
rather than the TTS service's faster-than-real-time output. Each chunk is
placed at its push time on the pipeline clock; a chunk that arrives within
``gap_tolerance_sec`` (0.2 s, the same threshold Pipecat's own
``AudioBufferProcessor`` uses) of the end of the previous one is appended to
it, and a later chunk starts a new run after silence. Times are therefore
accurate to about one audio chunk. Both sides are resampled (nearest sample)
and mixed down to mono at ``sample_rate``.

Content stays out by default: transcription and TTS text are recorded only
with ``include_content=True``, and function-call arguments never are.

Read the result after the run with ``observer.report`` (or ``await
observer.finish()``, which returns the same report on every call once it has
succeeded). ``on_report(report, run_dir)`` (sync or async) is called after the
files are written. A scoring failure (no audio from one side, for example) is
logged and kept on ``observer.error``; it never breaks the pipeline.
``finish()`` called directly raises it.

Run end to end on a real pipeline (tests/test_pipecat_observer_real_pipeline.py)
with pipecat-ai 1.19.0; the failure this fixed was also seen on 1.17.0. API
shapes read from 1.17.0 (``pipecat.observers.base_observer``
``BaseObserver`` / ``FramePushed``; ``pipecat.transports.base_output``
``BaseOutputTransport`` pushing each written audio frame downstream;
``pipecat.pipeline.worker_observer`` calling ``cleanup()`` on shutdown).
Frames and processors are recognised by class name, and Pipecat is imported
only when ``HotatoObserver`` is first used, so this module imports cleanly
without it.
"""

from __future__ import annotations

import array
import asyncio
import inspect
import json
import logging
import os
import sys
import time
from typing import Any, Callable, Dict, FrozenSet, List, Optional

from ..turn_checks import NotJudgedError, TurnTakingReport, check_recording, write_stereo_wav
from . import _clear_verdict

__all__ = ["HotatoObserver", "observer_class"]

logger = logging.getLogger("hotato.pipecat")

DEFAULT_OUT_DIR = "hotato-output"
DEFAULT_SAMPLE_RATE = 16000
DEFAULT_GAP_TOLERANCE_SEC = 0.2
DEFAULT_MAX_EVENTS = 10000

_INSTALL_HINT = (
    "Pipecat is not installed. Install the optional extra:  "
    "pip install 'hotato[pipecat]'"
)

# Frame class name -> event name (metadata).
_STATE_EVENTS = {
    "UserStartedSpeakingFrame": "user_started_speaking",
    "UserStoppedSpeakingFrame": "user_stopped_speaking",
    "BotStartedSpeakingFrame": "bot_started_speaking",
    "BotStoppedSpeakingFrame": "bot_stopped_speaking",
    "InterruptionFrame": "interruption",
}


def _names(obj: Any) -> FrozenSet[str]:
    """Class names along ``obj``'s type's MRO (frames and processors are
    recognised by name, so no Pipecat import is needed to classify them)."""
    return frozenset(k.__name__ for k in type(obj).__mro__)


def _to_mono16(pcm: bytes, channels: int) -> "array.array[int]":
    a = array.array("h")
    a.frombytes(pcm[: len(pcm) - (len(pcm) % 2)])
    if sys.byteorder == "big":
        a.byteswap()
    if channels <= 1:
        return a
    n = len(a) // channels
    return array.array("h", (int(sum(a[i * channels:(i + 1) * channels]) / channels)
                             for i in range(n)))


def _resample(a: "array.array[int]", src: int, dst: int) -> "array.array[int]":
    if src == dst or src <= 0 or not a:
        return a
    n_out = int(len(a) * dst / src)
    last = len(a) - 1
    return array.array("h", (a[min(last, int(i * src / dst))] for i in range(n_out)))


class _Track:
    """One party's audio laid out on the shared timeline."""

    def __init__(self, rate: int, tolerance_sec: float):
        self.rate = rate
        self.tolerance = int(tolerance_sec * rate)
        self.samples = array.array("h")

    def push(self, t_sec: float, frame: Any) -> None:
        audio = getattr(frame, "audio", b"") or b""
        if not audio:
            return
        src_rate = int(getattr(frame, "sample_rate", self.rate) or self.rate)
        channels = int(getattr(frame, "num_channels", 1) or 1)
        data = _resample(_to_mono16(audio, channels), src_rate, self.rate)
        start = max(0, int(round(t_sec * self.rate)))
        if start > len(self.samples) + self.tolerance:
            self.samples.frombytes(bytes(2 * (start - len(self.samples))))
        self.samples.extend(data)

    def pcm(self) -> bytes:
        out = array.array("h", self.samples)
        if sys.byteorder == "big":
            out.byteswap()
        return out.tobytes()


class _HotatoObserverMixin:
    """The observer's logic; combined with Pipecat's ``BaseObserver`` by
    :func:`observer_class`."""

    def __init__(
        self,
        *,
        out_dir: str = DEFAULT_OUT_DIR,
        label: Optional[str] = None,
        include_content: bool = False,
        sample_rate: int = DEFAULT_SAMPLE_RATE,
        gap_tolerance_sec: float = DEFAULT_GAP_TOLERANCE_SEC,
        max_events: int = DEFAULT_MAX_EVENTS,
        on_report: Optional[Callable[[TurnTakingReport, str], Any]] = None,
        **limits: Optional[float],
    ):
        super().__init__(observe_every_push=True)  # type: ignore[call-arg]
        self.out_dir = out_dir
        self.label = label
        self.include_content = include_content
        self.sample_rate = sample_rate
        self.max_events = max_events
        self.on_report = on_report
        self.limits = limits
        self.events: List[Dict[str, Any]] = []
        self.dropped_events = 0
        self.report: Optional[TurnTakingReport] = None
        self.error: Optional[BaseException] = None
        self.run_dir: Optional[str] = None
        self._user = _Track(sample_rate, gap_tolerance_sec)
        self._bot = _Track(sample_rate, gap_tolerance_sec)
        self._t0_ns: Optional[int] = None
        self._first_ns: Optional[int] = None
        self._wall_start: Optional[float] = None
        self._done = False
        self._lock: Optional[asyncio.Lock] = None

    # -- frames ----------------------------------------------------------------

    def _t(self, ts_ns: int) -> float:
        return (ts_ns - (self._t0_ns or 0)) / 1e9

    async def on_push_frame(self, data: Any) -> None:
        if self._done:
            return
        frame = data.frame
        names = _names(frame)
        ts = int(getattr(data, "timestamp", 0) or 0)
        first = bool(getattr(data, "first_push", True))
        if self._first_ns is None:
            self._first_ns = ts
        from_output = "BaseOutputTransport" in _names(data.source)
        if "InputAudioRawFrame" in names:
            if first:
                self._audio(self._user, ts, frame)
            return
        if "OutputAudioRawFrame" in names:
            if from_output:
                self._audio(self._bot, ts, frame)
            return
        if from_output and ("EndFrame" in names or "CancelFrame" in names):
            try:
                await self.finish()
            except Exception as exc:  # kept on self.error
                logger.error("hotato: could not score this Pipecat session: %s", exc)
            return
        if first:
            self._event(names, frame, ts)

    def _audio(self, track: _Track, ts: int, frame: Any) -> None:
        if self._t0_ns is None:
            self._t0_ns = ts
            self._wall_start = time.time()
        track.push(self._t(ts), frame)

    def _event(self, names: FrozenSet[str], frame: Any, ts: int) -> None:
        rec: Dict[str, Any] = {}
        for cls, ev in _STATE_EVENTS.items():
            if cls in names:
                rec["event"] = ev
                break
        else:
            if "FunctionCallInProgressFrame" in names:
                rec["event"] = "function_call_started"
            elif "FunctionCallResultFrame" in names:
                rec["event"] = "function_call_finished"
            elif "ErrorFrame" in names:
                rec = {"event": "error", "fatal": getattr(frame, "fatal", None)}
            elif self.include_content and "TranscriptionFrame" in names:
                rec = {"event": "user_transcript", "text": getattr(frame, "text", None)}
            elif self.include_content and "TTSTextFrame" in names:
                rec = {"event": "bot_text", "text": getattr(frame, "text", None)}
            else:
                return
            if rec["event"].startswith("function_call"):
                rec["function"] = getattr(frame, "function_name", None)
                rec["call_id"] = getattr(frame, "tool_call_id", None)
        rec["ts_ns"] = ts
        if len(self.events) >= self.max_events:
            self.dropped_events += 1
            return
        prev = self.events[-1] if self.events else None
        # the output transport pushes a bot speaking frame both ways: keep one
        if prev and prev["event"] == rec["event"] and rec["event"] in _STATE_EVENTS.values() \
                and abs(prev["ts_ns"] - ts) < 50_000_000:
            return
        self.events.append(rec)

    # -- the end ---------------------------------------------------------------

    async def cleanup(self) -> None:
        try:
            await self.finish()
        except Exception as exc:
            logger.error("hotato: could not score this Pipecat session: %s", exc)
        parent = getattr(super(), "cleanup", None)
        if parent is not None:
            result = parent()
            if inspect.isawaitable(result):
                await result

    async def finish(self) -> TurnTakingReport:
        """Write the recording and events, score the recording and return the
        report. A successful run is final and later calls return its report. A
        failed run (including one cancelled at shutdown) is retried by the next
        call, for example ``cleanup()``."""
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            if not self._done:
                try:
                    self.report = await self._finish_once()
                except BaseException as exc:
                    # not done: cleanup() may retry (a cancelled first attempt
                    # at shutdown must not be the final answer)
                    self.error = exc
                    raise
                self.error = None
                self._done = True
        if self.error is not None:
            raise self.error
        assert self.report is not None
        return self.report

    async def _finish_once(self) -> TurnTakingReport:
        run_dir = os.path.join(self.out_dir, self._run_name())
        os.makedirs(run_dir, exist_ok=True)
        _clear_verdict(run_dir)
        self.run_dir = run_dir
        self._write_events(run_dir)
        if not self._user.samples or not self._bot.samples:
            missing = [side for side, tr in (("user", self._user), ("bot", self._bot))
                       if not tr.samples]
            raise RuntimeError(
                f"no {' or '.join(missing)} audio reached the observer: the user side "
                "is the InputAudioRawFrame from the input transport, the bot side the "
                "OutputAudioRawFrame the output transport passes on. Is the observer "
                "on the PipelineWorker that runs this pipeline, with audio in and out?")
        wav = os.path.join(run_dir, "session.wav")
        write_stereo_wav(wav, self._user.pcm(), self._bot.pcm(), self.sample_rate)
        # Inline, not asyncio.to_thread: this runs on the EndFrame/CancelFrame push,
        # inside Pipecat's observer proxy task, which Pipecat cancels as the
        # pipeline shuts down. An awaited thread hop is cancelled with it and no
        # report is written. The scan is CPU work on a finished recording.
        try:
            report = check_recording(wav, label=self.label, **self.limits)
        except NotJudgedError as exc:
            report = exc.report  # written down like any call that did not pass
        with open(os.path.join(run_dir, "turn-taking.json"), "w", encoding="utf-8") as fh:
            json.dump(report.to_dict(), fh, indent=2, sort_keys=True)
            fh.write("\n")
        summary = report.summary()
        if not report.passed:
            summary += "\n" + report.failure_message()
        with open(os.path.join(run_dir, "summary.txt"), "w", encoding="utf-8") as fh:
            fh.write(summary + "\n")
        (logger.info if report.passed else logger.warning)("%s", summary)
        if self.on_report is not None:
            result = self.on_report(report, run_dir)
            if inspect.isawaitable(result):
                await result
        return report

    def _run_name(self) -> str:
        if self.label:
            safe = "".join(c if c.isalnum() or c in "-_." else "-" for c in self.label)
            return safe.strip(".") or "session"
        stamp = self._wall_start if self._wall_start is not None else time.time()
        return "pipecat-" + time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(stamp))

    def _write_events(self, run_dir: str) -> None:
        with open(os.path.join(run_dir, "events.jsonl"), "w", encoding="utf-8") as fh:
            for ev in self.events:
                line = {k: v for k, v in ev.items() if k != "ts_ns"}
                line["t_sec"] = None if self._t0_ns is None else round(self._t(ev["ts_ns"]), 3)
                fh.write(json.dumps(line, sort_keys=True, default=str) + "\n")
            if self.dropped_events:
                fh.write(json.dumps({"event": "hotato_dropped_events",
                                     "count": self.dropped_events}) + "\n")


_CLASS_CACHE: Dict[Any, type] = {}


def observer_class(base: Optional[type] = None) -> type:
    """The ``HotatoObserver`` class built on Pipecat's ``BaseObserver`` (or on
    ``base``, for tests). Raises ``ImportError`` with the install line when
    Pipecat is missing."""
    if base is None:
        try:
            from pipecat.observers.base_observer import BaseObserver as base
        except ImportError as exc:
            raise ImportError(_INSTALL_HINT) from exc
    cls = _CLASS_CACHE.get(base)
    if cls is None:
        cls = type("HotatoObserver", (_HotatoObserverMixin, base), {
            "__module__": __name__,
            "__doc__": _HotatoObserverMixin.__doc__,
        })
        _CLASS_CACHE[base] = cls
    return cls


def HotatoObserver(**kwargs: Any) -> Any:  # noqa: N802 - reads as the class it builds
    """A Pipecat observer that records both sides and scores the session when
    the pipeline ends. Keyword limits are those of
    :func:`hotato.turn_checks.check_recording`; the other options are
    ``out_dir``, ``label``, ``include_content``, ``sample_rate``,
    ``gap_tolerance_sec``, ``max_events`` and ``on_report``."""
    return observer_class()(**kwargs)
