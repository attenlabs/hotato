"""hotato.integrations.livekit_reporter with FAKE LiveKit objects: LiveKit need
not be installed. The fakes copy the shapes verified on livekit-agents 1.9.0:
``AgentSession.on(event, callback)`` with the ``voice/events.py`` event names;
``session._recorder_io`` with ``recording``, ``output_path`` and
``recording_started_at``; ``JobContext.add_shutdown_callback(cb)`` whose
callbacks are awaited with the shutdown reason after the session is closed.
"""

import asyncio
import json
import os
import sys
from types import SimpleNamespace

import pytest

from hotato import turn_checks as tc
from hotato.integrations import livekit_reporter as lr
from tests._turn_audio import SR, bad_call, clean_call

T0 = 1_760_000_000.0


class FakeRecorderIO:
    def __init__(self, output_path, recording):
        self.output_path = output_path
        self.recording = recording
        self.recording_started_at = T0


class FakeAgentSession:
    def __init__(self, recorder, pcm=None):
        self._recorder_io = recorder
        self._pcm = pcm
        self.handlers = {}
        self.closed = 0

    def on(self, name, cb):
        self.handlers.setdefault(name, []).append(cb)
        return cb

    def emit(self, name, ev):
        for cb in self.handlers.get(name, []):
            cb(ev)

    async def aclose(self):
        self.closed += 1
        if self._recorder_io.recording:
            # the file only appears when the recorder closes, as in LiveKit
            tc.write_stereo_wav(self._recorder_io.output_path, *self._pcm, SR)
            self._recorder_io.recording = False


class FakeJobContext:
    def __init__(self):
        self.callbacks = []

    def add_shutdown_callback(self, cb):
        self.callbacks.append(cb)

    async def shutdown(self, session, reason="room closed"):
        # LiveKit 1.9.0 closes the primary session before shutdown callbacks
        await session.aclose()
        await asyncio.gather(*(cb(reason) for cb in self.callbacks))


def _session(tmp_path, pcm, *, recording=True, record=True):
    path = os.path.join(str(tmp_path), "job", "audio.wav")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    rec = FakeRecorderIO(path, recording=recording) if record else None
    return FakeAgentSession(rec, pcm)


def _ev(**kw):
    return SimpleNamespace(**kw)


def _talk(session):
    session.emit("user_state_changed", _ev(old_state="listening", new_state="speaking",
                                           speech_timestamp=T0 + 0.5, created_at=T0 + 0.6))
    session.emit("agent_state_changed", _ev(old_state="thinking", new_state="speaking",
                                            created_at=T0 + 2.6))
    session.emit("function_tools_executed", _ev(
        function_calls=[_ev(name="book_table", call_id="c1", arguments='{"party": 4}')],
        function_call_outputs=[_ev(is_error=False, output="booked")],
        created_at=T0 + 3.0))
    session.emit("user_input_transcribed", _ev(transcript="a table for four", is_final=True,
                                               created_at=T0 + 2.1))
    session.emit("close", _ev(reason=SimpleNamespace(value="job_shutdown"), error=None,
                              created_at=T0 + 10.0))


def _read_events(run_dir):
    with open(os.path.join(run_dir, "events.jsonl"), encoding="utf-8") as fh:
        return [json.loads(line) for line in fh]


def test_attach_subscribes_metadata_events_only_by_default(tmp_path):
    session = _session(tmp_path, clean_call())
    lr.HotatoReporter(out_dir=str(tmp_path)).attach(session)
    assert set(session.handlers) == set(lr.METADATA_EVENTS)
    session2 = _session(tmp_path, clean_call())
    lr.HotatoReporter(out_dir=str(tmp_path), include_content=True).attach(session2)
    assert set(session2.handlers) == set(lr.METADATA_EVENTS + lr.CONTENT_EVENTS)


def test_attach_twice_is_refused(tmp_path):
    rep = lr.HotatoReporter(out_dir=str(tmp_path)).attach(_session(tmp_path, clean_call()))
    with pytest.raises(RuntimeError):
        rep.attach(_session(tmp_path, clean_call()))


def test_job_shutdown_scores_the_session_and_writes_the_files(tmp_path):
    session = _session(tmp_path, clean_call())
    ctx = FakeJobContext()
    seen = []
    out = tmp_path / "out"
    rep = lr.HotatoReporter(out_dir=str(out), label="greeting",
                            on_report=lambda r, d: seen.append((r.passed, d)))
    rep.attach(session, ctx)
    assert len(ctx.callbacks) == 1
    _talk(session)
    asyncio.run(ctx.shutdown(session, reason="room closed"))

    assert rep.error is None and rep.report.passed
    assert rep.report.metrics["turns"] == 2
    assert rep.shutdown_reason == "room closed"
    run_dir = str(out / "greeting")
    assert seen == [(True, run_dir)]
    files = set(os.listdir(run_dir))
    assert {"turn-taking.json", "events.jsonl", "summary.txt"} <= files
    (wav,) = [f for f in files if f.endswith(".wav")]
    assert wav.startswith("livekit-")
    with open(os.path.join(run_dir, "turn-taking.json"), encoding="utf-8") as fh:
        doc = json.load(fh)
    assert doc["kind"] == "turn-taking-check" and doc["passed"] is True
    assert {c["name"] for c in doc["checks"]} >= {"talk_over", "barge_in", "dead_air"}
    with open(os.path.join(run_dir, "summary.txt"), encoding="utf-8") as fh:
        assert fh.read().startswith("hotato turn-taking PASS")


def test_events_are_metadata_only_and_on_the_recording_timeline(tmp_path):
    session = _session(tmp_path, clean_call())
    rep = lr.HotatoReporter(out_dir=str(tmp_path / "out")).attach(session)
    _talk(session)
    asyncio.run(rep.finish())
    events = _read_events(rep.run_dir)
    assert [e["event"] for e in events] == [
        "user_state_changed", "agent_state_changed", "function_tools_executed", "close"]
    user, agent, tools, close = events
    assert user["new_state"] == "speaking" and user["t_sec"] == 0.6
    assert user["speech_at"] == T0 + 0.5
    assert agent["t_sec"] == 2.6
    assert tools["tools"] == ["book_table"] and tools["errors"] == [False]
    assert "arguments" not in tools and "outputs" not in tools
    assert close["reason"] == "job_shutdown" and close["error"] is None
    text = open(os.path.join(rep.run_dir, "events.jsonl"), encoding="utf-8").read()
    assert "a table for four" not in text and "party" not in text


def test_content_is_recorded_only_on_request(tmp_path):
    session = _session(tmp_path, clean_call())
    rep = lr.HotatoReporter(out_dir=str(tmp_path / "out"), include_content=True).attach(session)
    _talk(session)
    asyncio.run(rep.finish())
    by_name = {e["event"]: e for e in _read_events(rep.run_dir)}
    assert by_name["user_input_transcribed"]["transcript"] == "a table for four"
    assert by_name["function_tools_executed"]["arguments"] == ['{"party": 4}']


def test_a_bad_session_reports_the_failures_without_raising(tmp_path):
    session = _session(tmp_path, bad_call())
    ctx = FakeJobContext()
    rep = lr.HotatoReporter(out_dir=str(tmp_path / "out"), max_dead_air_sec=4.0)
    rep.attach(session, ctx)
    asyncio.run(ctx.shutdown(session))
    assert rep.error is None and not rep.report.passed
    assert {c.name for c in rep.report.failures} == {"talk_over", "dead_air"}
    summary = open(os.path.join(rep.run_dir, "summary.txt"), encoding="utf-8").read()
    assert "FAIL" in summary and "hotato autopsy" in summary


def test_finish_closes_a_recording_session_and_runs_once(tmp_path):
    session = _session(tmp_path, clean_call(), recording=True)
    calls = []

    async def on_report(report, run_dir):
        calls.append(run_dir)

    rep = lr.HotatoReporter(out_dir=str(tmp_path / "out"), on_report=on_report).attach(session)

    async def run():
        first, second = await asyncio.gather(rep.finish(), rep.finish())
        third = await rep.finish()
        return first, second, third

    first, second, third = asyncio.run(run())
    assert session.closed == 1
    assert first is second is third
    assert len(calls) == 1
    assert os.path.basename(rep.run_dir).startswith("livekit-2025")


def test_no_recording_is_logged_at_shutdown_and_raised_by_finish(tmp_path, caplog):
    session = _session(tmp_path, clean_call(), record=False)
    ctx = FakeJobContext()
    rep = lr.HotatoReporter(out_dir=str(tmp_path / "out")).attach(session, ctx)
    session.aclose = lambda: asyncio.sleep(0)
    with caplog.at_level("ERROR", logger="hotato.livekit"):
        async def shut():
            await asyncio.gather(*(cb("done") for cb in ctx.callbacks))

        asyncio.run(shut())
    assert isinstance(rep.error, RuntimeError)
    assert "no audio recording" in str(rep.error)
    assert "could not score" in caplog.text
    with pytest.raises(RuntimeError):
        asyncio.run(rep.finish())
    # the event log is still written for diagnosis
    assert os.path.isfile(os.path.join(rep.run_dir, "events.jsonl"))


def test_event_cap_counts_what_it_drops(tmp_path):
    session = _session(tmp_path, clean_call())
    rep = lr.HotatoReporter(out_dir=str(tmp_path / "out"), max_events=2).attach(session)
    for i in range(5):
        session.emit("agent_state_changed", _ev(old_state="a", new_state="b",
                                                created_at=T0 + i))
    asyncio.run(rep.finish())
    events = _read_events(rep.run_dir)
    assert len(events) == 3
    assert events[-1] == {"event": "hotato_dropped_events", "count": 3}


def test_no_job_context_without_livekit(monkeypatch):
    monkeypatch.setitem(sys.modules, "livekit", None)
    monkeypatch.setitem(sys.modules, "livekit.agents", None)
    assert lr.HotatoReporter._running_job_context() is None
