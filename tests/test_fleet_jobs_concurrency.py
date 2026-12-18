"""Regression test for the enqueue() concurrent-race defect (finding #8).

Two separate sqlite3 connections to the SAME fleet.db (the real production
shape: two processes/threads, each with its own connection) call
JobQueue.enqueue() with the identical idempotency key at the same instant.
Before the fix, enqueue() did a bare SELECT (get) then a bare INSERT with no
atomic BEGIN IMMEDIATE, so the two steps were not serialized and the loser of
the race got a raw, unhandled sqlite3.IntegrityError (or, under tighter
contention, sqlite3.OperationalError: database is locked) instead of the
documented dedup contract. The fix wraps the check-then-insert in the same
BEGIN IMMEDIATE pattern claim() already uses, plus a busy timeout and an
IntegrityError catch as defense-in-depth.
"""
import threading
import time

from hotato.fleet.jobs import JobQueue
from hotato.fleet.registry import Registry

# A hang fails after this long. It is no speed limit: a loaded or slow runner can take
# many seconds to finish both calls, as on 17 Dec 2026, and passes. The SQLite busy
# window is 30 s, so two threads still running at 120 s are stuck, not slow.
HANG_SECONDS = 120


def _race(home, key):
    """Two threads, each with its OWN Registry (own sqlite3 connection, created and used
    inside that thread) on the SAME fleet.db, call enqueue() with one key at once: the
    "two threads/processes, each with its own sqlite3 connection" shape the finding
    reproduced live. sqlite3 forbids sharing one connection across threads, so sharing
    one would not reproduce the defect. Returns (results, errors)."""
    results = []
    errors = []
    barrier = threading.Barrier(2)

    def worker():
        reg = None
        try:
            reg = Registry(home=home)
            q = JobQueue(reg.conn)
            barrier.wait()  # line both threads up to hit enqueue() at once
            results.append(q.enqueue(workspace_id="ws1", capability="score", operation="s",
                                     source_pcm_hash=key))
        except Exception as exc:  # the exact defect under test, or a failed set-up
            errors.append(exc)
            # A worker that fails before the barrier breaks it, so the other one stops
            # waiting at once instead of blocking there for ever.
            barrier.abort()
        finally:
            if reg is not None:
                reg.close()

    # daemon=True so that a thread stuck for any reason can never keep the interpreter
    # alive at shutdown: the failure surfaces as an assertion, not a 95-minute CI hang
    # (which is exactly how this test's own regression first manifested).
    threads = [threading.Thread(target=worker, daemon=True),
               threading.Thread(target=worker, daemon=True)]
    for t in threads:
        t.start()
    deadline = time.monotonic() + HANG_SECONDS
    for t in threads:
        t.join(timeout=max(0.0, deadline - time.monotonic()))
    stuck = sum(t.is_alive() for t in threads)
    assert not stuck, f"{stuck} enqueue() thread(s) still running after {HANG_SECONDS} s: a hang"
    assert len(results) + len(errors) == 2, (
        f"a thread ended with neither a result nor an error: {results!r} {errors!r}")
    return results, errors


def test_enqueue_concurrent_same_idempotency_key_never_raises(tmp_path):
    home = str(tmp_path)
    results, errors = _race(home, "race-key")

    assert not errors, (
        f"enqueue() leaked an exception under concurrent same-key contention: {errors!r}")
    assert len(results) == 2

    # Both calls converge on the ONE logical job (the documented dedup
    # contract), never a raw traceback, and never two rows for one key.
    assert results[0]["job_id"] == results[1]["job_id"]
    assert sorted(r["deduped"] for r in results) == [False, True]

    jid = results[0]["job_id"]
    reg = Registry(home=home)
    row_count = reg.conn.execute(
        "SELECT COUNT(*) c FROM jobs WHERE job_id=?", (jid,)).fetchone()["c"]
    assert row_count == 1  # no double-insert / corruption regardless of race outcome
    reg.close()


def test_enqueue_repeated_races_stay_clean(tmp_path):
    """Run the race many times over fresh keys to make the repro reliable
    (a single race can get lucky/unlucky depending on OS thread scheduling)."""
    home = str(tmp_path)
    errors = []
    for i in range(20):
        results, raised = _race(home, f"race-key-{i}")
        errors += raised
        if not raised:
            assert results[0]["job_id"] == results[1]["job_id"]

    assert not errors, f"enqueue() leaked exceptions across repeated races: {errors!r}"
