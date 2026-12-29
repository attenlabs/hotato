"""Capture boundaries: a passing recording must belong to this run."""

import asyncio
import os
import sys
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from hotato import turn_checks as tc
from hotato.integrations import livekit, livekit_reporter, pipecat, pipecat_observer
from hotato.livekit_session import LiveKitCallerSession


@pytest.mark.parametrize('limit', [float('nan'), float('inf')])
def test_nonfinite_limit_is_not_a_way_to_disable_a_check(limit):
    with pytest.raises(ValueError, match='max_dead_air_sec'):
        tc._resolve_limits({'max_dead_air_sec': limit})


def test_exact_dead_air_boundary_message():
    check = tc.Check('dead_air', 5., 5., False, at_sec=2.)
    report = tc.TurnTakingReport('call.wav', 10., [check], {}, [], [])
    with pytest.raises(tc.TurnTakingError, match='5.000s at the 5.000s limit at 2.00s'):
        report.assert_ok()


class Recorder:
    _rate = 8000
    first = 0

    def __init__(self):
        self._user = self._bot = self

    async def rendered(self, rate, start):
        return bytes(1600)

    async def write(self, path):
        return True


@pytest.fixture
def capture(monkeypatch):
    client = SimpleNamespace(EvalClientRecorder=Recorder)
    score = Mock(return_value=Mock(spec=tc.TurnTakingReport, unsafe=True))  # unsafe: 3.9 blocks assert_ok
    monkeypatch.setattr(pipecat, 'check_recording', score)
    return pipecat.turn_taking(client_module=client), client, score


def test_reusing_a_block_cannot_pass_on_a_previous_capture(capture, tmp_path):
    block, client, _ = capture
    with block:
        asyncio.run(client.EvalClientRecorder().write(tmp_path / 'call.wav'))
    with pytest.raises(AssertionError, match='no conversation'):
        with block:
            pass
    assert client.EvalClientRecorder is Recorder


def test_early_check_does_not_hide_a_later_recording(capture, tmp_path):
    block, client, score = capture
    with block:
        block.check()
        asyncio.run(client.EvalClientRecorder().write(tmp_path / 'late.wav'))
    score.assert_called_once()
    score.return_value.assert_ok.assert_called_once()


def test_two_sessions_cannot_overwrite_the_first_before_check(capture, tmp_path):
    block, client, _ = capture
    with pytest.raises(AssertionError, match='same|duplicate'):
        with block:
            for _ in range(2):
                asyncio.run(client.EvalClientRecorder().write(tmp_path / 'call.wav'))
    assert client.EvalClientRecorder is Recorder


def test_check_uses_the_recording_directory_not_exit_directory(capture, tmp_path, monkeypatch):
    block, client, score = capture
    other = tmp_path / 'other'
    other.mkdir()
    monkeypatch.chdir(tmp_path)
    with block:
        asyncio.run(client.EvalClientRecorder().write('call.wav'))
        monkeypatch.chdir(other)
    assert os.path.samefile(score.call_args.args[0], tmp_path / 'call.hotato.wav')


def test_bot_recorder_moves_an_older_call_aside(tmp_path):
    path = tmp_path / 'session.wav'
    path.write_bytes(b'previous')
    pipecat.recorder(str(path), processor_cls=Mock())
    assert not path.exists()  # a run without audio must not be checked on it
    assert (tmp_path / 'session.wav.previous').read_bytes() == b'previous'
    pipecat.recorder(path, processor_cls=Mock())  # no older file, a Path: nothing to move
    assert (tmp_path / 'session.wav.previous').read_bytes() == b'previous'


@pytest.mark.parametrize('recorder', [None, SimpleNamespace(recording=False, output_path=None)])
def test_no_livekit_recording_cannot_borrow_another_sessions_file(tmp_path, monkeypatch, recorder):
    (tmp_path / 'audio.ogg').write_bytes(b'previous')
    ctx = SimpleNamespace(session_directory=tmp_path)
    agents = SimpleNamespace(get_job_context=lambda required: ctx)
    monkeypatch.setitem(sys.modules, 'livekit', SimpleNamespace(agents=agents))
    monkeypatch.setitem(sys.modules, 'livekit.agents', agents)
    with pytest.raises(RuntimeError, match='no audio'):
        livekit.recording_path(SimpleNamespace(_recorder_io=recorder))


def test_driver_close_cannot_mask_body_error():
    session = LiveKitCallerSession.__new__(LiveKitCallerSession)
    session._state_lock = threading.Lock()
    session._closed = False
    session._close_timeout = 1
    session._driver = Mock()
    session._driver.close.side_effect = RuntimeError('close failed')
    with pytest.raises(KeyError, match='session failed'):
        with session:
            raise KeyError('session failed')
    session._driver.close.assert_called_once()


@pytest.mark.parametrize('framework', ['livekit', 'pipecat'])
def test_early_end_does_not_mix_new_events_with_old_pass(tmp_path, framework):
    previous = tmp_path / 'same'
    previous.mkdir()
    (previous / 'summary.txt').write_text('PASS')
    (previous / 'events.jsonl').write_text('old events')
    if framework == 'livekit':
        reporter = livekit_reporter.HotatoReporter(out_dir=str(tmp_path), label='same')
        reporter.attach(Mock(_recorder_io=None), ctx=Mock())
    else:
        class Base:
            def __init__(self, **kw):
                pass
        reporter = pipecat_observer.observer_class(Base)(out_dir=str(tmp_path), label='same')
    with pytest.raises(RuntimeError, match='audio'):
        asyncio.run(reporter.finish())
    assert reporter.run_dir == str(previous)  # the folder the user named, with no old PASS in it
    assert (previous / 'events.jsonl').read_text() != 'old events'
    assert not os.path.exists(os.path.join(reporter.run_dir, 'summary.txt'))


def test_failed_open_has_no_secondary_wave_destructor_error(tmp_path, monkeypatch):
    import gc
    gc.collect()
    errors = []
    monkeypatch.setattr(sys, 'unraisablehook', errors.append)
    with pytest.raises(OSError):
        tc.write_stereo_wav(tmp_path, b'', b'', 8000)
    gc.collect()
    assert not errors


def test_cancelled_finish_cannot_cancel_later_shutdown(tmp_path):
    async def drive():
        session = Mock(_recorder_io=SimpleNamespace(recording=True))
        started = asyncio.Event()

        async def wait_for_close():
            started.set()
            await asyncio.Event().wait()

        session.aclose = wait_for_close
        reporter = livekit_reporter.HotatoReporter(out_dir=str(tmp_path))
        reporter.attach(session, ctx=Mock())
        task = asyncio.create_task(reporter.finish())
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert isinstance(reporter.error, asyncio.CancelledError)
        await reporter._on_shutdown('done')

    asyncio.run(drive())


def test_one_success_cannot_hide_a_session_without_audio(capture, tmp_path):
    # As in Pipecat 1.19.0: the recorder is made, and write() is never called without audio.
    block, client, _ = capture
    with pytest.raises(AssertionError, match='1 of 2 sessions'):
        with block:
            assert asyncio.run(client.EvalClientRecorder().write(tmp_path / 'ok.wav'))
            client.EvalClientRecorder()
            block.assert_ok()  # inside the block that session may still be running
    assert client.EvalClientRecorder is Recorder


def test_a_session_without_audio_can_be_accepted(capture, tmp_path):
    _, client, _ = capture
    with pipecat.turn_taking(client_module=client, require_recording=False):
        asyncio.run(client.EvalClientRecorder().write(tmp_path / 'ok.wav'))
        client.EvalClientRecorder()


def test_a_shutdown_waiting_on_a_cancelled_finish_is_not_cancelled(tmp_path):
    async def drive():
        session = Mock(_recorder_io=SimpleNamespace(recording=True))
        started = asyncio.Event()

        async def wait_for_close():
            started.set()
            await asyncio.Event().wait()

        session.aclose = wait_for_close
        reporter = livekit_reporter.HotatoReporter(out_dir=str(tmp_path))
        reporter.attach(session, ctx=Mock())
        task = asyncio.create_task(reporter.finish())
        await started.wait()
        shutdown = asyncio.create_task(reporter._on_shutdown('done'))
        await asyncio.sleep(0)
        task.cancel()
        await shutdown
        assert task.cancelled() and not shutdown.cancelled()

    asyncio.run(drive())
