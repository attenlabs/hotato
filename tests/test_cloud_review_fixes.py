"""The review fixes carried by the one-app shell: the project run lock is
renewed while held and reentrant on one thread; the reply-time backfill stamps
what it read so a periodic pass reads nothing twice; agent names come from the
lists already fetched."""

from __future__ import annotations

import datetime as dt
import shutil
import threading
import time
from types import SimpleNamespace

import pytest

pytest.importorskip("sqlalchemy", minversion="2.0")

from sqlalchemy import select  # noqa: E402

from hotato.cloud import agents, monitoring, timing, worker  # noqa: E402
from tests.test_cloud_timing import FILES, _call, _db, _project  # noqa: E402


def test_run_lock_is_renewed_while_held(monkeypatch):
    m, sessions = _db()
    state = SimpleNamespace(sessions=sessions)
    name = "monitor-run:p1"
    with monitoring.project_run_lock(state, "p1", ttl_s=0.6):
        time.sleep(1.3)                         # past two lease lengths
        assert not worker.acquire(sessions, name, "someone-else", 0.6)
    assert worker.acquire(sessions, name, "someone-else", 0.6)   # released at the end


def test_run_lock_is_reentrant_on_one_thread_and_exclusive_across_threads(monkeypatch):
    m, sessions = _db()
    state = SimpleNamespace(sessions=sessions)
    monkeypatch.setattr(monitoring, "RUN_LOCK_POLL_S", 0.02)
    order = []
    with monitoring.project_run_lock(state, "p1", ttl_s=5):
        with monitoring.project_run_lock(state, "p1", ttl_s=5):    # no wait on itself
            order.append("inner")

        def other():
            with monitoring.project_run_lock(state, "p1", ttl_s=5):
                order.append("other")
        t = threading.Thread(target=other)
        t.start()
        time.sleep(0.3)
        order.append("outer-end")
    t.join(timeout=10)
    assert order == ["inner", "outer-end", "other"]


def test_backfill_stamps_calls_and_a_new_recording_clears_the_stamp(tmp_path):
    m, sessions = _db()
    root = tmp_path / "artifacts"
    (root / "calls").mkdir(parents=True)
    shutil.copy(FILES["autopsy-02"], root / "calls" / "c1.wav")
    now = dt.datetime(2026, 12, 6, 12, 0, 0)
    with sessions() as db:
        p = _project(db, m)
        db.add_all([_call(m, p, "c1", now, audio="calls/c1.wav"),
                    _call(m, p, "gone", now, audio="calls/missing.wav")])
        db.commit()
        first = timing.backfill(db, str(root), unmeasured_only=True)
        db.commit()
        assert first == {"measured": 1, "skipped": 1, "failed": 0}
        stamps = db.scalars(select(m.Call.timing_checked_at)).all()
        assert all(s is not None for s in stamps)
        # a periodic pass reads nothing and counts the missing recording no more
        assert timing.backfill(db, str(root), unmeasured_only=True) == {
            "measured": 0, "skipped": 0, "failed": 0}
        gone = db.scalars(select(m.Call).where(m.Call.call_id == "gone")).one()
        shutil.copy(FILES["autopsy-02"], root / "calls" / "new.wav")
        gone.audio_path = "calls/new.wav"           # a recording arrives
        assert gone.timing_checked_at is None
        db.commit()
        assert timing.backfill(db, str(root), unmeasured_only=True)["measured"] == 1


def test_agent_display_names_come_from_fetched_lists():
    agents.remember_names("proj-x", "vapi", [{"id": "a1", "name": " Front desk "},
                                              {"id": "a2", "name": ""}, {"name": "no id"}])
    assert agents.display_name(None, "proj-x", "vapi", "a1") == "Front desk"
    assert agents.display_name(None, SimpleNamespace(id="proj-x"), "vapi", "a1") == "Front desk"
    assert agents.display_name(None, "proj-x", "vapi", "a2") == "a2"        # no name: the id
    assert agents.display_name(None, "proj-x", "retell", "a1") == "a1"      # per platform
    assert agents.display_name(None, "other", "vapi", "a1") == "a1"         # per project
    assert agents.display_name(None, "proj-x", "vapi", None) == "no agent id"
    assert agents.display_name(None, "proj-x", "vapi", agents.NONE_REF) == "no agent id"
