"""The one counting rule: a fault is counted out of the calls where it could be
measured (cloud/counting.py), the same on the issues page and in reports."""
from __future__ import annotations

import datetime as dt
import time
from types import SimpleNamespace

import pytest

for _mod in ("fastapi", "sqlalchemy", "jinja2", "argon2", "cryptography", "httpx", "multipart"):
    pytest.importorskip(_mod)

from hotato.cloud import issues, timing  # noqa: E402

from .test_cloud_issues import add, ago, alice, app, call  # noqa: E402, F401  (fixtures)


def _ns(**kw):
    base = dict(timeline={}, incidents=[], score=None, duration_s=60.0)
    base.update(kw)
    return SimpleNamespace(**base)


def test_judge_follows_timings_own_rules():
    from hotato.cloud import counting
    stereo = _ns(score=0.9)
    mono = _ns()
    with_replies = _ns(score=0.9, timeline={"timing": timing.build(
        incidents=[], duration_s=60.0, replies=[], mode="stereo")})
    mono_replies = _ns(timeline={"timing": timing.build(
        incidents=[], duration_s=60.0, replies=[{"end_s": 1, "onset_s": 2, "reply_s": 1}],
        mode="mono")})
    bad = _ns(timeline={"timing_error": {"schema": timing.SCHEMA, "reason": "x"}})
    two = {timing.TALK_OVER, timing.MISSED}
    unreadable, can, _ = counting.judge(stereo)
    # the scanner reports slow replies without the reply-time list
    assert not unreadable and can == set(timing.FAULTS)
    assert counting.judge(mono)[1] == {timing.DEAD_AIR, timing.SLOW}
    assert counting.judge(with_replies)[1] == set(timing.FAULTS)
    assert counting.judge(mono_replies)[1] == {timing.DEAD_AIR, timing.SLOW}
    assert counting.judge(bad) == (True, frozenset(), frozenset())
    assert not (two & counting.judge(mono)[1])
    spike = _ns(incidents=[{"type": "latency-spike", "at_s": 3, "detail": "gap 2.5s"}])
    assert timing.SLOW in counting.judge(spike)[2]


def test_the_scanner_finds_a_slow_reply_on_a_one_channel_recording(tmp_path):
    """Why a one-channel call counts for slow replies: the real scan reports one."""
    import math
    import struct
    import wave

    from hotato.cloud import counting
    rate = 8000
    say = [int(9000 * math.sin(2 * math.pi * 300 * i / rate)) for i in range(2 * rate)]
    pcm = say + [0] * (3 * rate) + say
    path = tmp_path / "mono.wav"
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(struct.pack(f"<{len(pcm)}h", *pcm))
    block = timing.measure(str(path))
    assert block["mode"] == "mono" and block["replies"] is None
    _, can, found = counting.judge(_ns(timeline={"timing": block}))
    assert found == {timing.SLOW} and can == {timing.SLOW, timing.DEAD_AIR}


def test_issue_counts_only_calls_where_the_fault_can_be_measured(app, alice):  # noqa: F811
    add(app,
        call(alice.pid, "s1", ago(days=1), faults=[("talk-over", 1.0)]),
        call(alice.pid, "s2", ago(days=1)),
        call(alice.pid, "m1", ago(days=1), mono=True),
        call(alice.pid, "m2", ago(days=1), mono=True),
        call(alice.pid, "bad", ago(days=1), unscored=True))
    with app.state.sessions() as db:
        (it,) = issues.compute(db, alice.pid)["issues"]
    # one of the two two-channel calls, not one of five
    assert (it["n_calls"], it["measurable"], it["unmeasured"]) == (1, 2, 3)
    page = alice.c.get(f"/p/{alice.pid}/issues").text
    assert "1 of 2 calls where this can be measured" in page
    assert "3 calls could not be measured" in page


def test_a_fault_nobody_could_measure_is_not_shown_as_zero(app, alice):  # noqa: F811
    add(app, call(alice.pid, "m1", ago(days=1), mono=True, faults=[("dead-air", 6.0)]),
        call(alice.pid, "m2", ago(days=1), mono=True))
    page = alice.c.get(f"/p/{alice.pid}/issues").text
    assert "The agent talked over the caller: not measured" in page
    assert "The agent talked over the caller: 0" not in page
    assert "Long silence on the call: 1 of 2 calls where this can be measured" in page


def test_five_thousand_calls_are_counted_quickly(app, alice):  # noqa: F811
    from hotato.cloud import counting
    t0 = ago(days=2)
    rows = []
    for i in range(5000):
        f = [("talk-over", 2.0)] if i % 7 == 0 else [("dead-air", 6.0)] if i % 11 == 0 else []
        rows.append(call(alice.pid, f"p{i}", t0 + dt.timedelta(seconds=i), faults=f,
                         mono=i % 3 == 0 and not f, unscored=i % 50 == 1))
    add(app, *rows)
    with app.state.sessions() as db:
        start = time.perf_counter()
        data = issues.compute(db, alice.pid)
        took = time.perf_counter() - start
        n = sum(1 for _ in counting.rows(db, alice.pid))
    assert n == 5000 and data["issues"]
    print(f"\ncounting 5000 calls: {took:.2f}s")
    assert took < 10
