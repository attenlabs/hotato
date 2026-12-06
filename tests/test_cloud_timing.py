"""hotato cloud's timing layer (hotato.cloud.timing) and its read models:
one definition per turn-timing metric, computed by the engine ``hotato check``
runs, so every number equals the CLI's on the same file; the four fault names;
recompute on read; backfill; pooled per-period and per-agent figures."""

from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import shutil
import wave
from pathlib import Path

import pytest

from hotato import cli
from hotato.cloud import schemas, timing

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "src/hotato/data"
EXAMPLES = ROOT / "examples"
# Every bundled and example two-channel recording with something to measure:
# a reply, a talk-over, a missed interruption, a yielded interruption, dead
# air (answered and unanswered), an echo caveat.
FILES = {
    "fd-01-missed-interruption": DATA / "demo/failing/audio/fd-01-missed-interruption.example.wav",
    "fd-02-backchannel-yielded": DATA / "demo/failing/audio/fd-02-backchannel-yielded.example.wav",
    "06-double-talk": DATA / "audio/06-double-talk.example.wav",
    "07-echo-bleed": DATA / "audio/07-echo-bleed.example.wav",
    "08-rapid-turn-taking": DATA / "audio/08-rapid-turn-taking.example.wav",
    "autopsy-01": EXAMPLES / "autopsy/audio/autopsy-01-barge-in-say-do.example.wav",
    "autopsy-02": EXAMPLES / "autopsy/audio/autopsy-02-latency-dead-air.example.wav",
    "autopsy-03": EXAMPLES / "autopsy/audio/autopsy-03-talk-over.example.wav",
    "lat-02": EXAMPLES / "audio/lat-02-prompt-response-sluggish.example.wav",
    "lat-03": EXAMPLES / "audio/lat-03-prompt-response-overeager.example.wav",
}


def check_json(path, tmp_path, monkeypatch) -> dict:
    """What `hotato check FILE --format json` prints, run in-process."""
    monkeypatch.chdir(tmp_path)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        assert cli.main(["check", str(path), "--format", "json"]) == 0
    return json.loads(out.getvalue())


def _cli_sizes(cli_out, kind, pred=lambda i: True):
    return [float(next(v for k, v in i["measurements"].items()
                       if k in ("overlap_sec", "gap_sec", "trailing_silence_sec")))
            for i in cli_out["incidents"] if i["kind_key"] == kind and pred(i)]


@pytest.mark.parametrize("name", sorted(FILES))
def test_call_numbers_equal_hotato_check_on_the_same_file(name, tmp_path, monkeypatch):
    path = FILES[name]
    got = timing.measure(str(path))
    want = check_json(path, tmp_path, monkeypatch)
    card = want["scorecard"]
    assert got["schema"] == timing.SCHEMA and got["source"] == "recording"
    assert got["duration_s"] == want["duration_sec"]
    # reply time: the CLI's reply-time tile (median, slowest, count, within 2 s)
    rt = card.get("reply_time")
    if rt is None:
        assert got["replies"] == [] and got["reply_p50_s"] is None
    else:
        assert got["reply_count"] == rt["replies"]
        assert round(got["reply_p50_s"], 2) == rt["typical_sec"]
        assert round(got["reply_max_s"], 2) == rt["slowest_sec"]
        assert rt["threshold_sec"] == timing.SLOW_REPLY_S
        assert got["slow_reply_count"] == rt["replies"] - rt["within_threshold"]
    # talk-over: the CLI's talk-over tile and the talk-over incidents' overlap
    assert got["talk_over_count"] == card["talk_over"]["times"]
    assert got["talk_over_s"] == pytest.approx(sum(_cli_sizes(want, "talk-over")), abs=1e-6)
    # missed interruption: the barge-ins the agent did not go quiet for
    missed = _cli_sizes(want, "barge-in", lambda i: "did not go silent" in i["detail"])
    assert got["missed_interruption_count"] == len(missed)
    assert got["missed_interruption_s"] == pytest.approx(sum(missed), abs=1e-6)
    # dead air: the CLI's dead-air incidents, count and longest
    dead = _cli_sizes(want, "dead-air")
    assert got["dead_air_count"] == len(dead)
    assert got["dead_air_longest_s"] == pytest.approx(max(dead, default=0.0), abs=1e-6)
    # every critical fault the CLI lists shows as a failing fact row
    crit = {timing.fault_of(i) for i in want["incidents"] if i["severity"] == "CRITICAL"}
    failing = {r["fault"] for r in timing.fact_rows(got) if r["state"] == "fail"}
    assert crit - {None} <= failing


def test_known_demo_calls(tmp_path):
    """The figures the walkthrough's demo calls carry, pinned."""
    fd1 = timing.measure(str(FILES["fd-01-missed-interruption"]))
    assert fd1["faults"] == {"talk-over": 0, "missed interruption": 1, "dead air": 0,
                             "slow reply": 0}
    assert fd1["missed_interruption_s"] == 2.48 and fd1["talk_over_s"] == 0.0
    assert fd1["overlap_s"] == 2.48
    lat = timing.measure(str(FILES["autopsy-02"]))
    assert lat["replies"] == [{"end_s": 4.35, "onset_s": 9.49, "reply_s": 5.14}]
    assert lat["reply_p50_s"] == lat["reply_p95_s"] == lat["reply_max_s"] == 5.14
    assert lat["slow_reply_count"] == 1 and lat["dead_air_count"] == 1
    fd2 = timing.measure(str(FILES["fd-02-backchannel-yielded"]))
    # the 0.15 s cut-in the agent went quiet for is no fault, but it is overlap
    assert fd2["missed_interruption_count"] == 0 and fd2["yielded_interruption_count"] == 1
    assert fd2["overlap_s"] == 0.15


def _tone_call(path: Path, turns, sr=16000, dur=None):
    """A two-channel WAV: caller (ch0) and agent (ch1) noise bursts at the
    given [(who, start, end)] times."""
    import random
    dur = dur or max(e for _w, _s, e in turns) + 1.0
    n = int(dur * sr)
    rnd = random.Random(7)
    ch = {"caller": [0] * n, "agent": [0] * n}
    for who, s, e in turns:
        for i in range(int(s * sr), int(e * sr)):
            ch[who][i] = int(rnd.uniform(-1, 1) * 9000)
    frames = bytearray()
    for i in range(n):
        frames += ch["caller"][i].to_bytes(2, "little", signed=True)
        frames += ch["agent"][i].to_bytes(2, "little", signed=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(bytes(frames))
    return path


def test_many_turns_percentiles_match_the_cli(tmp_path, monkeypatch):
    """Six caller turns with replies of 0.4 to 3.0 s: P50 and P95 by linear
    interpolation, slow replies over 2.0 s, each reply placed on the call."""
    gaps = [0.4, 0.6, 0.8, 1.2, 2.5, 3.0]
    turns, t = [], 0.5
    for g in gaps:
        turns.append(("caller", t, t + 1.2))
        t += 1.2 + g
        turns.append(("agent", t, t + 1.5))
        t += 1.5 + 0.8
    path = _tone_call(tmp_path / "turns.wav", turns)
    got = timing.measure(str(path))
    want = check_json(path, tmp_path, monkeypatch)["scorecard"]["reply_time"]
    assert got["reply_count"] == want["replies"] == 6
    assert round(got["reply_p50_s"], 2) == want["typical_sec"]
    assert round(got["reply_max_s"], 2) == want["slowest_sec"]
    assert got["slow_reply_count"] == want["replies"] - want["within_threshold"] == 2
    vals = [r["reply_s"] for r in got["replies"]]
    # The engine reads the end of a turn on its VAD track, whose hang-over puts
    # the caller's end a fixed few frames after the last sample; every reply
    # carries the same offset from the written gap, so the order and spacing hold.
    offsets = [g - v for v, g in zip(vals, gaps)]
    assert max(offsets) - min(offsets) <= 0.02 and 0 <= offsets[0] <= 0.25
    s = sorted(vals)
    assert got["reply_p95_s"] == pytest.approx(s[4] + (s[5] - s[4]) * 0.75, abs=1e-3)
    for r in got["replies"]:
        assert r["onset_s"] - r["end_s"] == pytest.approx(r["reply_s"], abs=1e-6)
    slow = [e for e in got["events"] if e["fault"] == "slow reply"]
    assert len(slow) == 2 and all(e["at_s"] is not None for e in slow)
    [row] = [r for r in timing.fact_rows(got) if r["fault"] == "slow reply"]
    assert row["state"] == "warn" and row["value"].startswith("2 of 6 replies")


def test_fault_names_map_every_old_name():
    assert set(timing.FAULTS) == {"talk-over", "missed interruption", "dead air", "slow reply"}
    for old, new in (("barge-in", "missed interruption"), ("latency-spike", "slow reply"),
                     ("latency spike", "slow reply"), ("dead-air", "dead air"),
                     ("talk-over", "talk-over"), ("missed-interruption", "missed interruption"),
                     ("slow-reply", "slow reply"), ("Dead air", "dead air")):
        assert timing.fault_name(old) == new
    assert timing.fault_name("stability score") is None
    assert timing.fault_name("echo-suspected") is None
    yielded = {"type": "barge-in", "detail": "overlap=0.91s  agent went silent after 0.91s"}
    missed = {"type": "barge-in", "detail": "overlap=2.48s  agent did not go silent within 3.0s"}
    assert timing.fault_of(yielded) is None and timing.fault_of(missed) == "missed interruption"


def test_glossary_defines_every_metric_with_its_threshold():
    g = {e["key"]: e for e in timing.glossary()}
    for key in ("reply_time", "reply_p50", "reply_p95", "slow_reply", "talk_over",
                "missed_interruption", "dead_air", "talk_over_rate", "dead_air_rate",
                "slow_reply_rate", "overlap"):
        assert g[key]["name"] and g[key]["definition"], key
    assert "end of the caller's speech" in g["reply_time"]["definition"]
    assert g["slow_reply"]["threshold_s"] == 2.0 and "2 s" in g["slow_reply"]["definition"]
    assert g["dead_air"]["threshold_s"] == 5.0
    assert {e["key"] for e in timing.glossary() if e["fault"]} == {
        "slow_reply", "talk_over", "missed_interruption", "dead_air"}
    json.dumps(timing.glossary())  # machine-readable as is


class _Call:
    def __init__(self, incidents, duration_s=60.0, timeline=None):
        self.incidents, self.duration_s, self.timeline = incidents, duration_s, timeline


def test_recompute_on_read_from_stored_incidents():
    """A call stored before the timing layer (or pushed without a recording)
    gets the same fault counts from its stored incidents; reply times need the
    recording and read as not measured."""
    call = _Call([
        {"type": "barge-in", "severity": "critical", "at_s": 2.0,
         "detail": "overlap=2.48s  agent did not go silent within 3.0s"},
        {"type": "barge-in", "severity": "warning", "at_s": 9.0,
         "detail": "overlap=0.30s  agent went silent after 0.31s"},
        {"type": "talk-over", "severity": "warning", "at_s": 12.0,
         "detail": "overlap=0.49s  caller kept talking 0.64s"},
        {"type": "latency-spike", "severity": "warning", "at_s": 20.0,
         "detail": "gap=3.10s  next agent onset 23.10s"},
        {"type": "dead-air", "severity": "critical", "at_s": 30.0,
         "detail": "gap=6.20s  next agent onset 36.20s"},
        {"type": "echo-suspected", "severity": "warning", "at_s": 40.0, "detail": "WARNING"},
    ])
    t = timing.call_timing(call)
    assert t["source"] == "incidents" and t["replies"] is None and t["reply_p50_s"] is None
    assert t["faults"] == {"talk-over": 1, "missed interruption": 1, "dead air": 1,
                           "slow reply": 1}
    assert t["talk_over_s"] == 0.49 and t["talk_over_rate"] == 0.49
    assert t["missed_interruption_s"] == 2.48 and t["overlap_s"] == pytest.approx(3.27)
    assert t["dead_air_longest_s"] == 6.2 and t["longest_silence_s"] == 6.2
    rows = {r["fault"]: r for r in timing.fact_rows(t)}
    assert rows["missed interruption"]["state"] == "fail"
    assert rows["missed interruption"]["value"] == "1, 2.48 s in all, longest 2.48 s"
    assert rows["talk-over"]["state"] == "warn"
    assert rows["slow reply"]["value"].startswith("1 response gap of 2 to 5 s")
    # ensure measures and stores once when the recording is there
    fresh = _Call([], duration_s=14.0, timeline={"duration": 14.0})
    assert timing.ensure(fresh, None)["source"] == "incidents"
    got = timing.ensure(fresh, str(FILES["autopsy-02"]))
    assert fresh.timeline["timing"] is got and got["reply_p50_s"] == 5.14
    assert fresh.timeline["duration"] == 14.0
    # a stored current block wins over the incidents
    m = timing.measure(str(FILES["autopsy-02"]))
    call.timeline = {"duration": 14.0, "timing": m}
    assert timing.call_timing(call) is m


def test_one_source_per_fact_on_a_call_with_only_an_interruption():
    """The walkthrough's contradiction: "Talk-over: pass, none" beside
    "Talk-over, total 5.63 s". The overlap is a missed interruption, and the
    talk-over row and the talk-over seconds now read the same block."""
    t = timing.measure(str(FILES["fd-01-missed-interruption"]))
    rows = {r["fault"]: r for r in timing.fact_rows(t)}
    assert rows["talk-over"]["state"] == "pass" and t["talk_over_s"] == 0.0
    assert rows["missed interruption"]["state"] == "fail"
    assert rows["missed interruption"]["value"] == "1, 2.48 s in all, longest 2.48 s"


def test_summarize_pools_turns_not_call_figures():
    a = timing.build(incidents=[], duration_s=60.0, replies=[
        {"end_s": 1, "onset_s": 1.5, "reply_s": 0.5}] * 9)
    b = timing.build(incidents=[{"type": "dead-air", "severity": "critical", "at_s": 3,
                                 "detail": "gap=5.50s  next agent onset 8.50s"},
                                {"type": "talk-over", "severity": "critical", "at_s": 9,
                                 "detail": "overlap=1.20s"}],
                     duration_s=120.0, replies=[{"end_s": 1, "onset_s": 4, "reply_s": 3.0}])
    s = timing.summarize([a, b])
    assert s["calls"] == 2 and s["turns"] == 10
    assert s["reply_p50_s"] == 0.5  # pooled: 9 of 10 turns at 0.5 s
    assert s["reply_p95_s"] == pytest.approx(0.5 + (3.0 - 0.5) * 0.55)
    assert s["slow_reply_count"] == 1 and s["slow_reply_rate"] == 0.1
    assert s["talk_over_rate"] == pytest.approx(1.2 / 3.0)
    assert s["dead_air_calls"] == 1 and s["dead_air_rate"] == 0.5
    assert s["faults"]["dead air"] == 1 and s["faults"]["talk-over"] == 1
    empty = timing.summarize([])
    assert empty["reply_p50_s"] is None and empty["dead_air_rate"] is None


# ------------------------------------------------------------------ schemas

def test_event_carries_a_validated_timing_block():
    block = timing.measure(str(FILES["autopsy-02"]))
    ev = {"schema": schemas.EVENT_SCHEMA, "call_id": "c1", "stack": "vapi", "agent_id": None,
          "started_at": None, "duration_s": 14.0, "score": None, "incidents": [],
          "alerts_fired": [], "report_path": None, "scored_at": "2026-12-06T10:00:00Z",
          "timing": json.loads(json.dumps(block))}
    got = schemas.validate_event(ev)["timing"]
    assert got["reply_p50_s"] == 5.14 and got["replies"] == block["replies"]
    assert got["faults"] == block["faults"] and got["events"] == block["events"]
    assert "timing" not in schemas.validate_event(dict(ev, timing=None))
    with pytest.raises(schemas.SchemaError, match="timing.schema"):
        schemas.validate_event(dict(ev, timing={"schema": "x"}))
    with pytest.raises(schemas.SchemaError, match="reply_p95_s"):
        schemas.validate_timing({"schema": timing.SCHEMA, "reply_p95_s": -1})
    with pytest.raises(schemas.SchemaError, match="events.0..fault"):
        schemas.validate_timing({"schema": timing.SCHEMA, "events": [{"fault": "barge-in"}]})


def test_alert_rules_take_the_fault_names():
    rules = schemas.validate_rules([
        {"id": f"r{i}", "when": {"incident_type": name, "severity_at_least": "critical"},
         "window": None, "channels": ["slack"], "cooldown_min": 0}
        for i, name in enumerate(("missed-interruption", "slow reply", "dead-air",
                                  "talk-over", "barge-in"))])
    assert [r["when"]["incident_type"] for r in rules] == [
        "barge-in", "latency-spike", "dead-air", "talk-over", "barge-in"]
    assert set(schemas.FAULT_KEYS) == {timing.FAULT_KEYS[f] for f in timing.FAULTS}
    for stored, key in schemas.INCIDENT_FAULT_KEY.items():
        assert timing.FAULT_KEYS[timing.fault_name(stored)] == key


# ----------------------------------------------------- database read models

def _db():
    pytest.importorskip("sqlalchemy", minversion="2.0")
    from hotato.cloud import db as m
    engine = m.make_engine("sqlite://")
    m.ensure_schema(engine)
    return m, m.make_session_factory(engine)


def _project(db, m):
    org = m.Org(name="Acme")
    db.add(org)
    db.flush()
    p = m.Project(org_id=org.id, name="P")
    db.add(p)
    db.flush()
    return p


def _call(m, p, cid, ts, *, agent="a1", duration=60.0, incidents=(), block=None,
          audio=None):
    return m.Call(project_id=p.id, call_id=cid, stack="vapi", agent_id=agent, ts=ts,
                  scored_at=ts, duration_s=duration, score=None, incidents=list(incidents),
                  alerts_fired=[], audio_path=audio, n_incidents=len(incidents),
                  timeline={"duration": duration, **({"timing": block} if block else {})})


def test_queries_summary_by_agent_series_and_sort():
    m, sessions = _db()
    from hotato.cloud import queries
    now = dt.datetime(2026, 12, 6, 12, 0, 0)
    fast = timing.build(incidents=[], duration_s=60.0,
                        replies=[{"end_s": 1, "onset_s": 1.4, "reply_s": 0.4}] * 4)
    slow = timing.build(incidents=[{"type": "dead-air", "severity": "critical", "at_s": 3,
                                    "detail": "gap=6.00s  next agent onset 9.00s"},
                                   {"type": "talk-over", "severity": "critical", "at_s": 9,
                                    "detail": "overlap=1.50s"}],
                        duration_s=120.0,
                        replies=[{"end_s": 1, "onset_s": 3.5, "reply_s": 2.5}] * 2)
    with sessions() as db:
        p = _project(db, m)
        db.add_all([
            _call(m, p, "c1", now - dt.timedelta(hours=1), agent="a1", block=fast),
            _call(m, p, "c2", now - dt.timedelta(days=1, hours=1), agent="a2", block=slow,
                  duration=120.0, incidents=[
                      {"type": "dead-air", "severity": "critical", "at_s": 3.0,
                       "detail": "gap=6.00s  next agent onset 9.00s"},
                      {"type": "talk-over", "severity": "critical", "at_s": 9.0,
                       "detail": "overlap=1.50s"}]),
            # stored before the timing layer: recomputed from incidents on read
            _call(m, p, "c3", now - dt.timedelta(days=2), agent="a1", incidents=[
                {"type": "barge-in", "severity": "critical", "at_s": 1.0,
                 "detail": "overlap=1.00s  agent did not go silent within 3.0s"}]),
            _call(m, p, "old", now - dt.timedelta(days=40), agent="a1", block=slow),
        ])
        db.flush()
        s = queries.timing_summary(db, p.id, since="7d", now=now)
        assert s["calls"] == 3 and s["turns"] == 6
        assert s["reply_p50_s"] == 0.4 and s["slow_reply_count"] == 2
        assert s["dead_air_calls"] == 1 and s["dead_air_rate"] == pytest.approx(1 / 3, abs=1e-4)
        assert s["talk_over_rate"] == pytest.approx(1.5 / 4.0)
        assert s["faults"] == {"talk-over": 1, "missed interruption": 1, "dead air": 1,
                               "slow reply": 2}
        assert queries.timing_summary(db, p.id, since="all", now=now)["calls"] == 4
        assert queries.timing_summary(db, p.id, since="7d", agent="a2", now=now)["calls"] == 1

        by = {r["agent_id"]: r for r in queries.timing_by_agent(db, p.id, since="7d", now=now)}
        assert by["a1"]["calls"] == 2 and by["a1"]["reply_p95_s"] == 0.4
        assert by["a2"]["reply_p50_s"] == 2.5 and by["a2"]["dead_air_rate"] == 1.0

        series = queries.timing_series(db, p.id, days=7, now=now)
        assert [d["day"] for d in series][-1] == "2026-12-06" and len(series) == 7
        assert series[-1]["calls"] == 1 and series[-1]["reply_p50_s"] == 0.4
        assert series[-2]["reply_p50_s"] == 2.5
        assert series[0]["calls"] == 0 and series[0]["reply_p50_s"] is None

        from sqlalchemy import select
        calls = list(db.scalars(select(m.Call).where(m.Call.project_id == p.id)))
        order = [c.call_id for c in queries.sort_by_timing(calls, "reply_p95_s")]
        assert order[:2] in (["c2", "old"], ["old", "c2"]) and order[2] == "c1" and order[3] == "c3"
        order = [c.call_id for c in queries.sort_by_timing(calls, "missed_interruption_count",
                                                           descending=True)]
        assert order[0] == "c3"
        with pytest.raises(ValueError):
            queries.sort_by_timing(calls, "score")
        ov = queries.overview(db, p.id, now=now)
        assert ov["timing_7d"]["calls"] == 3
        recent = queries.recent_incidents(db, p.id)
        assert {r["fault"] for r in recent} == {"missed interruption", "dead air", "talk-over"}
        assert all(r["fault"] in timing.FAULTS for r in recent)


def test_backfill_measures_stored_recordings_once(tmp_path):
    m, sessions = _db()
    root = tmp_path / "artifacts"
    (root / "calls").mkdir(parents=True)
    shutil.copy(FILES["autopsy-02"], root / "calls" / "c1.wav")
    now = dt.datetime(2026, 12, 6, 12, 0, 0)
    with sessions() as db:
        p = _project(db, m)
        db.add_all([_call(m, p, "c1", now, audio="calls/c1.wav"),
                    _call(m, p, "gone", now, audio="calls/missing.wav"),
                    _call(m, p, "escape", now, audio="../../etc/passwd"),
                    _call(m, p, "none", now)])
        db.commit()
        assert timing.backfill(db, str(root)) == {"measured": 1, "skipped": 2, "failed": 0}
        db.commit()
        from sqlalchemy import select
        c1 = db.scalars(select(m.Call).where(m.Call.call_id == "c1")).one()
        assert c1.timeline["timing"]["reply_p50_s"] == 5.14
        assert c1.timeline["timing"]["source"] == "recording"
        assert c1.timeline["duration"] == 60.0  # the rest of the timeline is kept
        assert timing.backfill(db, str(root)) == {"measured": 0, "skipped": 2, "failed": 0}


def test_evaluators_read_the_timing_block():
    pytest.importorskip("sqlalchemy", minversion="2.0")
    from hotato.cloud import evaluators
    cat = evaluators.by_key()
    keys = set(cat)
    assert cat["score"]["enabled"] is False and "retired" in cat["score"]["label"]
    assert {"reply_p50_s", "reply_p95_s", "reply_max_s", "talk_over_max_s",
            "missed_interruption_max_s", "dead_air_longest_s", "talk_over_rate"} <= keys
    block = timing.measure(str(FILES["autopsy-02"]))
    call = _Call([], duration_s=14.0, timeline={"timing": block})
    call.score = None
    vals = evaluators.call_metrics(call)
    assert vals["reply_p50_s"] == 5.14 and vals["dead_air_longest_s"] == 5.3
    evals = [dict(e) for e in evaluators.catalogue()]
    res = {r["key"]: r for r in evaluators.evaluate(evals, "call", vals)}
    assert res["reply_max_s"]["verdict"] == "fail" and res["reply_max_s"]["rule"] == "<= 2"
    assert res["dead_air_longest_s"]["verdict"] == "fail"
    assert res["talk_over_max_s"]["verdict"] == "pass"
    assert res["reply_p50_s"]["verdict"] == "measured"
    # the retired score never has a value, so it shows no result even when on
    evals = [dict(e, enabled=True) for e in evaluators.catalogue()]
    assert "score" not in {r["key"] for r in evaluators.evaluate(evals, "call", vals)}
