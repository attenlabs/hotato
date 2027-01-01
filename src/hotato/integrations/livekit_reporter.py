"""LiveKit Agents reporter: score every AgentSession's turn-taking at shutdown.

Attach it to a session before ``session.start()``. It listens to the
session's public events, and when the job shuts down it scores the session's
own two-channel recording (user on channel 0, agent on channel 1) with
:mod:`hotato.turn_checks` and writes the report next to an event log::

    from hotato.integrations.livekit import RECORD_AUDIO_ONLY
    from hotato.integrations.livekit_reporter import HotatoReporter

    async def entrypoint(ctx: JobContext):
        session = AgentSession(stt=..., llm=..., tts=..., vad=...)
        HotatoReporter(out_dir="hotato-output").attach(session, ctx)
        await session.start(agent=MyAgent(), room=ctx.room, record=RECORD_AUDIO_ONLY)

Per session, under ``out_dir/<label>/``:

  turn-taking.json  hotato's turn-taking report (``TurnTakingReport.to_dict``):
                    talk_over, barge_in, dead_air, response_latency, the
                    incidents with their times, and pass/fail per check
  events.jsonl      one line per session event, metadata only by default,
                    each with ``at`` (Unix time) and ``t_sec`` (seconds on
                    the recording's timeline, so an event lines up with an
                    incident in the report)
  livekit-<sha>.wav the decoded recording; ``hotato check`` opens it
  summary.txt       the one-screen PASS/FAIL summary

What it reads. The audio is LiveKit's own session recording (``RecorderIO``,
``audio.ogg`` in the job's session directory), which LiveKit writes only when
recording is on: ``session.start(record=RECORD_AUDIO_ONLY)`` (or ``True``).
The events are the documented ``AgentSession.on(...)`` events. Content stays
out by default: transcripts, conversation items and tool arguments/outputs are
recorded only with ``include_content=True``; without it the reporter does not
subscribe to the transcript events at all.

When it runs. With a ``JobContext`` (passed, or found with
``get_job_context``) it registers a shutdown callback. LiveKit closes the
primary session, and with it the recorder, before it runs shutdown callbacks
(``ipc/job_proc_lazy_main.py`` ``_shutdown_job`` in livekit-agents 1.9.0), so
the file is complete when the reporter reads it. Without a job context (a test,
or your own lifecycle) call ``await reporter.finish()``: it closes the session
first when it is still recording. ``finish()`` runs once; a second call (or the
shutdown callback after a manual call) returns the same report.

A shutdown-time failure (no recording, a decode error) is logged and kept on
``reporter.error``; it never breaks the job's shutdown. ``finish()`` called
directly raises it.

Verified against livekit-agents 1.9.0 (``voice/events.py`` event types,
``voice/recorder_io`` ``recording_started_at``, ``job.py``
``add_shutdown_callback``). LiveKit is imported only to look up the job
context, so this module imports cleanly without it.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import time
from typing import Any, Callable, Dict, List, Optional

from ..turn_checks import NotJudgedError, TurnTakingReport
from . import _clear_verdict
from .livekit import DEFAULT_KEEP_DIR, check_session

__all__ = [
    "CONTENT_EVENTS",
    "METADATA_EVENTS",
    "HotatoReporter",
]

logger = logging.getLogger("hotato.livekit")

# AgentSession event names (livekit-agents 1.9.0 ``voice/events.py``
# ``EventTypes``). Metadata only: states, timings, names, reasons.
METADATA_EVENTS = (
    "user_state_changed",
    "agent_state_changed",
    "agent_false_interruption",
    "overlapping_speech",
    "user_transcription_timeout",
    "function_tools_executed",
    "speech_created",
    "error",
    "close",
)
# Subscribed only with include_content=True.
CONTENT_EVENTS = ("user_input_transcribed", "conversation_item_added")

DEFAULT_MAX_EVENTS = 10000


def _value(x: Any) -> Any:
    """An enum's value, a plain value as is."""
    return getattr(x, "value", x)


def _type_name(x: Any) -> Optional[str]:
    return None if x is None else type(x).__name__


def _event_fields(name: str, ev: Any, include_content: bool) -> Dict[str, Any]:
    """The recorded fields for one event: metadata always, content only on
    request. Unknown shapes degrade to the event name and time."""
    g = lambda attr, default=None: getattr(ev, attr, default)  # noqa: E731
    out: Dict[str, Any] = {}
    if name in ("user_state_changed", "agent_state_changed"):
        out["old_state"] = _value(g("old_state"))
        out["new_state"] = _value(g("new_state"))
        if g("speech_timestamp") is not None:
            out["speech_at"] = g("speech_timestamp")
    elif name == "agent_false_interruption":
        out["resumed"] = g("resumed")
    elif name == "overlapping_speech":
        out["is_interruption"] = g("is_interruption")
        if g("detected_at") is not None:
            out["detected_at"] = g("detected_at")
    elif name == "user_transcription_timeout":
        out["speech_duration"] = g("speech_duration")
    elif name == "function_tools_executed":
        calls = list(g("function_calls") or [])
        outputs = list(g("function_call_outputs") or [])
        out["tools"] = [getattr(c, "name", None) for c in calls]
        out["call_ids"] = [getattr(c, "call_id", None) for c in calls]
        out["errors"] = [bool(getattr(o, "is_error", False)) for o in outputs]
        if include_content:
            out["arguments"] = [getattr(c, "arguments", None) for c in calls]
            out["outputs"] = [getattr(o, "output", None) for o in outputs]
    elif name == "speech_created":
        out["source"] = _value(g("source"))
        out["user_initiated"] = g("user_initiated")
    elif name == "error":
        err = g("error")
        out["error"] = _type_name(err)
        out["source"] = _type_name(g("source"))
        if err is not None and hasattr(err, "recoverable"):
            out["recoverable"] = err.recoverable
    elif name == "close":
        out["reason"] = _value(g("reason"))
        out["error"] = _type_name(g("error"))
    elif name == "user_input_transcribed":
        out["is_final"] = g("is_final")
        out["transcript"] = g("transcript")
    elif name == "conversation_item_added":
        item = g("item")
        out["item_type"] = getattr(item, "type", None)
        out["role"] = getattr(item, "role", None)
        text = getattr(item, "text_content", None)
        out["text"] = text if isinstance(text, (str, type(None))) else str(text)
    return out


class HotatoReporter:
    """Record an ``AgentSession``'s events and score its recording at the end.

    Keyword limits are those of :func:`hotato.turn_checks.check_recording`
    (``max_talk_over_sec``, ``max_barge_in_overlap_sec``, ``max_dead_air_sec``,
    ``max_response_latency_sec``). ``on_report(report, run_dir)`` (sync or
    async) is called after the files are written, for example to post the
    result to your own CI or store.
    """

    def __init__(
        self,
        *,
        out_dir: str = DEFAULT_KEEP_DIR,
        label: Optional[str] = None,
        include_content: bool = False,
        max_events: int = DEFAULT_MAX_EVENTS,
        on_report: Optional[Callable[[TurnTakingReport, str], Any]] = None,
        **limits: Optional[float],
    ):
        self.out_dir = out_dir
        self.label = label
        self.include_content = include_content
        self.max_events = max_events
        self.on_report = on_report
        self.limits = limits
        self.events: List[Dict[str, Any]] = []
        self.dropped_events = 0
        self.report: Optional[TurnTakingReport] = None
        self.error: Optional[BaseException] = None
        self.run_dir: Optional[str] = None
        self.shutdown_reason: Optional[str] = None
        self._session: Any = None
        self._done = False
        self._lock: Optional[asyncio.Lock] = None

    # -- wiring ---------------------------------------------------------------

    def attach(self, session: Any, ctx: Any = None) -> "HotatoReporter":
        """Subscribe to ``session``'s events and, when a job context is given
        or running, score the session at job shutdown. Call before
        ``session.start()`` so no early event is missed. Returns ``self``."""
        if self._session is not None:
            raise RuntimeError("this HotatoReporter is already attached to a session")
        self._session = session
        names = METADATA_EVENTS + (CONTENT_EVENTS if self.include_content else ())
        for name in names:
            session.on(name, self._listener(name))
        if ctx is None:
            ctx = self._running_job_context()
        if ctx is not None:
            ctx.add_shutdown_callback(self._on_shutdown)
        return self

    @staticmethod
    def _running_job_context() -> Any:
        try:
            from livekit.agents import get_job_context
        except ImportError:
            return None
        try:
            return get_job_context(required=False)
        except Exception:  # an older signature, or no worker: test/manual flow
            return None

    def _listener(self, name: str) -> Callable[[Any], None]:
        def on_event(ev: Any = None) -> None:
            if len(self.events) >= self.max_events:
                self.dropped_events += 1
                return
            try:
                fields = _event_fields(name, ev, self.include_content)
            except Exception:  # never let a reporter break the session
                fields = {}
            at = getattr(ev, "created_at", None)
            rec = {"event": name, "at": at if isinstance(at, (int, float)) else time.time()}
            rec.update(fields)
            self.events.append(rec)
        on_event.__name__ = f"hotato_{name}"
        return on_event

    async def _on_shutdown(self, reason: str) -> None:
        self.shutdown_reason = reason
        try:
            await self.finish()
        except Exception as exc:  # already kept on self.error
            logger.error("hotato: could not score this LiveKit session: %s", exc)

    # -- the end of the session ------------------------------------------------

    async def finish(self) -> TurnTakingReport:
        """Close the session if it is still recording, score the recording,
        write the files and return the report. Runs once; later calls return
        the first result (or raise the first error)."""
        if self._session is None:
            raise RuntimeError("attach(session) first")
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            if not self._done:
                self._done = True
                try:
                    self.report = await self._finish_once()
                except BaseException as exc:
                    self.error = exc
                    raise
        if isinstance(self.error, asyncio.CancelledError):
            # That was another task's cancellation: raised here it would cancel this one,
            # for example the shutdown of the job.
            raise RuntimeError("scoring this session was cancelled") from self.error
        if self.error is not None:
            raise self.error
        assert self.report is not None
        return self.report

    async def _finish_once(self) -> TurnTakingReport:
        session = self._session
        rec = getattr(session, "_recorder_io", None)
        if rec is not None and getattr(rec, "recording", False):
            await session.aclose()
        started = getattr(rec, "recording_started_at", None)
        run_dir = os.path.join(self.out_dir, self._run_name(started))
        os.makedirs(run_dir, exist_ok=True)
        _clear_verdict(run_dir)
        self.run_dir = run_dir
        self._write_events(run_dir, started)
        try:
            report = await asyncio.to_thread(
                check_session, session, keep_dir=run_dir, label=self.label, **self.limits)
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

    def _run_name(self, started: Optional[float]) -> str:
        if self.label:
            safe = "".join(c if c.isalnum() or c in "-_." else "-" for c in self.label)
            return safe.strip(".") or "session"
        stamp = started if isinstance(started, (int, float)) else time.time()
        return "livekit-" + time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(stamp))

    def _write_events(self, run_dir: str, started: Optional[float]) -> None:
        origin = started if isinstance(started, (int, float)) else None
        with open(os.path.join(run_dir, "events.jsonl"), "w", encoding="utf-8") as fh:
            for ev in self.events:
                line = dict(ev)
                line["t_sec"] = None if origin is None else round(ev["at"] - origin, 3)
                fh.write(json.dumps(line, sort_keys=True, default=str) + "\n")
            if self.dropped_events:
                fh.write(json.dumps({"event": "hotato_dropped_events",
                                     "count": self.dropped_events}) + "\n")
