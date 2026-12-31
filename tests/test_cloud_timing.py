"""hotato cloud's timing layer (hotato.cloud.timing) and its read models:
one definition per turn-timing metric, computed by the engine ``hotato check``
runs, so every number equals the CLI's on the same file; the four fault names;
recompute on read; backfill; pooled per-period and per-agent figures."""

from __future__ import annotations

import ast
import datetime as dt
import json
import os
import shutil
import sys
import wave
from pathlib import Path

import pytest

from hotato.cloud import schemas, timing
from tests._hang import run_process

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


def check_json(path, tmp_path) -> dict:
    """Capture only the CLI's stdout, without redirecting other threads or
    changing the pytest worker's working directory."""
    paths = os.environ.get("PYTHONPATH", "").split(os.pathsep)
    pythonpath = os.pathsep.join([str(ROOT / "src")] + [os.path.abspath(p) for p in paths if p])
    proc = run_process(
        [sys.executable, "-m", "hotato", "check", str(path), "--format", "json"],
        cwd=tmp_path, env=dict(os.environ, PYTHONPATH=pythonpath), capture_output=True,
    )
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    return json.loads(proc.stdout)


def _cli_sizes(cli_out, kind, pred=lambda i: True):
    return [float(next(v for k, v in i["measurements"].items()
                       if k in ("overlap_sec", "gap_sec", "trailing_silence_sec")))
            for i in cli_out["incidents"] if i["kind_key"] == kind and pred(i)]


@pytest.mark.parametrize("name", sorted(FILES))
def test_call_numbers_equal_hotato_check_on_the_same_file(name, tmp_path):
    path = FILES[name]
    got = timing.measure(str(path))
    want = check_json(path, tmp_path)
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
    # slow reply: the CLI's latency-spike incidents, count, moments and sizes
    # (one definition; the reply-time tile's within-threshold count is not it)
    spikes = [i for i in want["incidents"] if i["kind_key"] == "latency-spike"]
    assert got["slow_reply_count"] == len(spikes)
    slow_ev = [e for e in got["events"] if e["fault"] == "slow reply"]
    assert [e["at_s"] for e in slow_ev] == [i["t_sec"] for i in spikes]
    assert sorted(e["size_s"] for e in slow_ev) == sorted(_cli_sizes(want, "latency-spike"))
    # a reply that is the same silence as a CLI gap reads that gap on the page
    cli_gaps = _cli_sizes(want, "latency-spike") + [
        float(i["measurements"]["gap_sec"]) for i in want["incidents"]
        if i["kind_key"] == "dead-air" and "gap_sec" in i["measurements"]]
    for r in got["replies"] or []:
        if "gap_s" in r:
            assert r["gap_s"] in cli_gaps and r["gap_s"] >= r["reply_s"]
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
    # reply time is the engine's (the CLI tile): the same silence as
    # is the CLI's 5.30 s dead air: the page's slowest reply reads 5.30 s
    assert lat["replies"] == [{"end_s": 4.19, "onset_s": 9.49, "reply_s": 5.3,
                               "gap_s": 5.3}]
    assert lat["reply_p50_s"] == lat["reply_p95_s"] == lat["reply_max_s"] == 5.3
    assert lat["slowest_reply_s"] == lat["dead_air_longest_s"] == 5.3
    # a 5.30 s gap is dead air, not a slow reply: the CLI lists no latency spike
    assert lat["slow_reply_count"] == 0 and lat["dead_air_count"] == 1
    [row] = [r for r in timing.fact_rows(lat) if r["fault"] == "slow reply"]
    assert "slowest 5.30 s" in row["value"] and "slowest 5.14" not in row["value"]
    fd2 = timing.measure(str(FILES["fd-02-backchannel-yielded"]))
    # the 0.15 s word the agent went quiet for is a note, not an interruption,
    # and only listed interruptions are added up
    assert fd2["missed_interruption_count"] == 0 and fd2["yielded_interruption_count"] == 0
    assert fd2["overlap_s"] == 0.0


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


def test_many_turns_percentiles_match_the_cli(tmp_path):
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
    cli = check_json(path, tmp_path)
    want = cli["scorecard"]["reply_time"]
    assert got["reply_count"] == want["replies"] == 6
    assert round(got["reply_p50_s"], 2) == want["typical_sec"]
    assert round(got["reply_max_s"], 2) == want["slowest_sec"]
    assert want["replies"] - want["within_threshold"] == 2
    spikes = [i for i in cli["incidents"] if i["kind_key"] == "latency-spike"]
    assert got["slow_reply_count"] == len(spikes) == 2
    vals = [r["reply_s"] for r in got["replies"]]
    # A reply is the scanner's own gap (measured from the caller's last frame of
    # energy), so each sits a small, fixed few frames under the written gap and
    # the order and spacing hold.
    offsets = [g - v for v, g in zip(vals, gaps)]
    assert max(offsets) - min(offsets) <= 0.02 and 0 <= offsets[0] <= 0.25
    s = sorted(vals)
    assert got["reply_p95_s"] == pytest.approx(s[4] + (s[5] - s[4]) * 0.75, abs=1e-3)
    for r in got["replies"]:
        assert r["onset_s"] - r["end_s"] == pytest.approx(r["reply_s"], abs=1e-6)
    slow = [e for e in got["events"] if e["fault"] == "slow reply"]
    assert len(slow) == 2 and all(e["at_s"] is not None for e in slow)
    # a reply is the scanner's gap by definition: the two slow replies are the
    # CLI's two gaps, and the page's slowest reply equals the longest gap
    gapped = [r for r in got["replies"] if "gap_s" in r]
    assert sorted(r["gap_s"] for r in gapped) == sorted(e["size_s"] for e in slow)
    assert got["slowest_reply_s"] == max(e["size_s"] for e in slow) == got["reply_max_s"]
    [row] = [r for r in timing.fact_rows(got) if r["fault"] == "slow reply"]
    assert row["state"] == "warn"
    assert row["value"].startswith("2 response gaps of 2 to 5 s, longest "
                                   f"{got['slowest_reply_s']:.2f} s; 6 replies")
    assert row["value"].endswith(f"slowest {got['slowest_reply_s']:.2f} s")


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
    assert fresh.timeline["timing"] is got and got["reply_p50_s"] == 5.3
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


def test_a_wait_nobody_answered_is_no_slow_reply_in_the_rate():
    """Nine quick replies, one slow reply, and a last wait the recording ends:
    two slow replies on the call, one of the ten measured replies was slow."""
    b = timing.build(incidents=[
        {"type": "latency-spike", "severity": "warning", "at_s": 0.85,
         "detail": "gap=3.15s  next agent onset 4.00s"},
        {"type": "latency-spike", "severity": "warning", "at_s": 57.0,
         "detail": "gap=3.00s  no agent onset before the end of the recording"}],
        duration_s=60.0, replies=[{"end_s": 1, "onset_s": 4, "reply_s": 3.0}]
        + [{"end_s": 10, "onset_s": 10.5, "reply_s": 0.5}] * 9)
    s = timing.summarize([b])
    assert s["slow_reply_count"] == 2 and s["slow_reply_rate"] == 0.1
    # a call where nobody answered at all: no reply, so no rate
    none = timing.build(incidents=[{"type": "latency-spike", "severity": "warning", "at_s": 2.0,
                                    "detail": "gap=2.70s  no agent onset before the end of the "
                                              "recording"}], duration_s=4.7, replies=[])
    s = timing.summarize([none])
    assert s["slow_reply_count"] == 1 and s["slow_reply_rate"] is None
    s = timing.summarize([none, b])
    assert s["slow_reply_count"] == 3 and s["slow_reply_rate"] == 0.1


def _web_metric_labels():
    """``hotato.cloud.web.METRIC_LABELS``, read from the source: importing the
    module needs the [cloud] extra, which an install without extras does not have."""
    source = (ROOT / "src/hotato/cloud/web.py").read_text(encoding="utf-8")
    found = [node.value for node in ast.parse(source).body if isinstance(node, ast.Assign)
             and [getattr(t, "id", None) for t in node.targets] == ["METRIC_LABELS"]]
    assert len(found) == 1
    return ast.literal_eval(found[0])


def test_no_label_claims_a_reply_the_recording_may_not_hold():
    labels = _web_metric_labels()
    assert labels["latency_gap_s"] == schemas.METRIC_LABELS["latency_gap_s"]
    for words in (timing.FAULT_WORDS["slow-reply"], labels["latency_gap_s"]):
        assert "before a reply" not in words and "waited" not in words


def test_summarize_pools_turns_not_call_figures():
    a = timing.build(incidents=[], duration_s=60.0, replies=[
        {"end_s": 1, "onset_s": 1.5, "reply_s": 0.5}] * 9)
    b = timing.build(incidents=[{"type": "dead-air", "severity": "critical", "at_s": 3,
                                 "detail": "gap=5.50s  next agent onset 8.50s"},
                                {"type": "talk-over", "severity": "critical", "at_s": 9,
                                 "detail": "overlap=1.20s"},
                                {"type": "latency-spike", "severity": "warning", "at_s": 0.85,
                                 "detail": "gap=3.15s  next agent onset 4.00s"}],
                     duration_s=120.0, replies=[{"end_s": 1, "onset_s": 4, "reply_s": 3.0}])
    s = timing.summarize([a, b])
    assert s["calls"] == 2 and s["turns"] == 10
    assert s["reply_p50_s"] == 0.5  # pooled: 9 of 10 turns at 0.5 s
    assert s["reply_p95_s"] == pytest.approx(0.5 + (3.0 - 0.5) * 0.55)
    assert s["slow_reply_count"] == 1 and s["slow_reply_rate"] == 0.1
    assert s["talk_over_rate"] == pytest.approx(1.2 / 3.0)
    assert s["dead_air_calls"] == 1 and s["dead_air_rate"] == 0.5
    assert s["faults"]["dead air"] == 1 and s["faults"]["talk-over"] == 1
    assert b["replies"][0]["gap_s"] == 3.15 and b["slowest_reply_s"] == 3.15
    # no calls: every sum and count is None (a gap in a line), never 0
    empty = timing.summarize([])
    assert empty["calls"] == 0
    for k, v in empty.items():
        if k == "calls":
            continue
        if k == "faults":
            assert v == {f: None for f in timing.FAULTS}
        else:
            assert v is None, k
    # only calls that leave talk-over unmeasured: talk-over is None, not 0
    mono = timing.build(incidents=[], duration_s=30.0, replies=None, mode="mono")
    s = timing.summarize([mono])
    assert s["talk_over_s"] is None and s["faults"]["talk-over"] is None
    assert s["faults"]["dead air"] == 0 and s["slow_reply_count"] == 0


# ------------------------------------------------------------------ schemas

def test_event_carries_a_validated_timing_block():
    block = timing.measure(str(FILES["autopsy-02"]))
    ev = {"schema": schemas.EVENT_SCHEMA, "call_id": "c1", "stack": "vapi", "agent_id": None,
          "started_at": None, "duration_s": 14.0, "score": None, "incidents": [],
          "alerts_fired": [], "report_path": None, "scored_at": "2026-12-06T10:00:00Z",
          "timing": json.loads(json.dumps(block))}
    got = schemas.validate_event(ev)["timing"]
    assert got["reply_p50_s"] == 5.3 and got["replies"] == block["replies"]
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
                                    "detail": "overlap=1.50s"},
                                   {"type": "latency-spike", "severity": "warning", "at_s": 20,
                                    "detail": "gap=2.60s  next agent onset 22.60s"}],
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
        assert s["reply_p50_s"] == 0.4 and s["slow_reply_count"] == 1
        assert s["dead_air_calls"] == 1 and s["dead_air_rate"] == pytest.approx(1 / 3, abs=1e-4)
        assert s["talk_over_rate"] == pytest.approx(1.5 / 4.0)
        assert s["faults"] == {"talk-over": 1, "missed interruption": 1, "dead air": 1,
                               "slow reply": 1}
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
        # an empty day: sums and counts are None too (a gap, never 0)
        assert series[0]["talk_over_s"] is None and series[0]["slow_reply_count"] is None
        assert series[0]["faults"] == {f: None for f in timing.FAULTS}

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
        assert c1.timeline["timing"]["reply_p50_s"] == 5.3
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
    assert vals["reply_p50_s"] == 5.3 and vals["dead_air_longest_s"] == 5.3
    evals = [dict(e) for e in evaluators.catalogue()]
    res = {r["key"]: r for r in evaluators.evaluate(evals, "call", vals)}
    # one slow-reply verdict: the CLI's latency spikes (none on autopsy-02, its
    # 5.30 s gap is dead air), showing the page's slowest reply, 5.30 s
    assert res["slow_reply_count"]["verdict"] == "pass"
    assert res["slow_reply_count"]["value"] == 5.3 and res["slow_reply_count"]["unit"] == "s"
    assert res["reply_max_s"]["verdict"] == "measured" and res["reply_max_s"]["value"] == 5.3
    assert res["reply_max_s"]["label"] == "Reply time: max"
    assert res["dead_air_longest_s"]["verdict"] == "fail"
    assert res["talk_over_max_s"]["verdict"] == "pass"
    assert res["reply_p50_s"]["verdict"] == "measured"
    # the retired score never has a value, so it shows no result even when on
    evals = [dict(e, enabled=True) for e in evaluators.catalogue()]
    assert "score" not in {r["key"] for r in evaluators.evaluate(evals, "call", vals)}


# ------------------------------------------- one slow-reply definition (HOLD)

CORPUS = ROOT / "corpus"
GAP_FILES = {
    # the caller paused 3.99 s mid-utterance: the CLI's latency spike, no reply
    "mup-pause-4s": CORPUS / "classes/mid-utterance-pause/audio/mup-pause-4s.example.wav",
    # 4.65 s with no agent onset before the end: a latency spike, no reply
    "vapi-default-07": CORPUS / "vapi-defaults/audio/vapi-default-07-correction.example.wav",
    "autopsy-02": FILES["autopsy-02"],
}


def _gap_recording(name, tmp_path):
    """Give the CLI and all subsequent reads the same private copy of the WAV."""
    path = GAP_FILES[name]
    if not path.is_file():
        pytest.skip(f"{path.relative_to(ROOT)} not present (partial checkout / sdist)")
    return shutil.copyfile(path, tmp_path / path.name)


@pytest.mark.parametrize("name", sorted(GAP_FILES))
def test_slow_reply_is_the_cli_latency_spike_on_every_path(name, tmp_path):
    """The page (measured), recompute on read (stored incidents), a producer's
    block (upsert) and the alert rules count the same slow replies: the CLI's
    latency-spike incidents."""
    from hotato import autopsy
    from hotato import monitor as core_monitor

    path = _gap_recording(name, tmp_path)
    cli = check_json(path, tmp_path)
    want = sum(1 for i in cli["incidents"] if i["kind_key"] == "latency-spike")
    result, _html = autopsy.run_autopsy(str(path), embed_audio=False)
    measured = timing.measure(str(path), result)
    stored, _extra = core_monitor._event_incidents(result)
    call = _Call(stored, duration_s=result["duration_sec"])
    call.score = core_monitor.call_score(stored)
    recomputed = timing.call_timing(call)
    producer = timing.from_event(schemas.validate_timing(json.loads(json.dumps(measured))),
                                 stored, result["duration_sec"])
    for block in (measured, recomputed, producer):
        assert block["slow_reply_count"] == want
        assert block["faults"]["slow reply"] == want
        ev = [e for e in block["events"] if e["fault"] == "slow reply"]
        assert len(ev) == want and all(e["type"] == "latency-spike" for e in ev)
    # the alert rule a "slow reply" name saves matches the same incidents
    [rule] = schemas.validate_rules([{"id": "r", "when": {"incident_type": "slow reply",
                                                         "severity_at_least": "warning"},
                                      "window": None, "channels": ["slack"],
                                      "cooldown_min": 0}])
    hits = [i for i in stored if i["type"] == rule["when"]["incident_type"]]
    assert len(hits) == want
    if name != "autopsy-02":
        assert want == 1
        [row] = [r for r in timing.fact_rows(measured) if r["fault"] == "slow reply"]
        assert row["state"] == "warn" and row["value"].startswith("1 response gap of 2 to 5 s")


def test_recompute_on_read_of_a_call_with_no_channel_record_is_unmeasured():
    """A mono call (or one whose mode was never stored) that was never
    backfilled: talk-over and interruptions read unmeasured, not pass."""
    quiet = _Call([{"type": "latency-spike", "severity": "warning", "at_s": 2.0,
                    "detail": "silence=2.50s  from t=2.00s to t=4.50s"}])
    quiet.score = None  # the monitor scores two-channel calls only
    t = timing.call_timing(quiet)
    assert t["mode"] == "unknown" and t["talk_over_count"] is None
    rows = {r["fault"]: r for r in timing.fact_rows(t)}
    assert rows["talk-over"]["state"] == "unmeasured"
    assert rows["missed interruption"]["state"] == "unmeasured"
    assert rows["slow reply"]["count"] == 1 and rows["dead air"]["state"] == "pass"
    scored = _Call([])
    scored.score = 100.0  # a two-channel call the monitor scored clean
    assert timing.fact_rows(timing.call_timing(scored))[0]["state"] == "pass"
    mono = timing.measure(str(CORPUS / "classes/mid-utterance-pause/audio/"
                                       "mup-pause-4s.caller.wav"))
    assert mono["mode"] == "mono" and mono["talk_over_count"] is None


def test_backfill_marks_unmeasurable_recordings_and_skips_them_next_run(tmp_path):
    m, sessions = _db()
    root = tmp_path / "artifacts"
    (root / "calls").mkdir(parents=True)
    shutil.copy(FILES["autopsy-02"], root / "calls" / "ok.wav")
    (root / "calls" / "notes.wav").write_text("not a recording")
    head = (FILES["autopsy-02"]).read_bytes()[:60]
    (root / "calls" / "cut.wav").write_bytes(head)  # a truncated WAV
    shutil.copy(FILES["autopsy-02"], root / "calls" / "audio.mp3")
    (root / "calls" / "audio.mp3").write_bytes(b"ID3" + b"\0" * 400)
    now = dt.datetime(2026, 12, 6, 12, 0, 0)
    with sessions() as db:
        p = _project(db, m)
        db.add_all([_call(m, p, "ok", now, audio="calls/ok.wav"),
                    _call(m, p, "notes", now, audio="calls/notes.wav"),
                    _call(m, p, "cut", now, audio="calls/cut.wav"),
                    _call(m, p, "mp3", now, audio="calls/audio.mp3"),
                    _call(m, p, "gone", now, audio="calls/missing.wav")])
        db.commit()
        assert timing.backfill(db, str(root)) == {"measured": 1, "skipped": 1, "failed": 3}
        db.commit()
        from sqlalchemy import select
        by = {c.call_id: c for c in db.scalars(select(m.Call))}
        for cid in ("notes", "cut", "mp3"):
            assert timing.failed(by[cid]), cid
            assert "timing" not in by[cid].timeline
            assert by[cid].timeline["duration"] == 60.0  # the rest is kept
        assert timing.failed(by["ok"]) is None
        # a rerun measures nothing and fails nothing
        assert timing.backfill(db, str(root)) == {"measured": 0, "skipped": 4, "failed": 0}
        # ensure does not retry a marked recording either
        assert timing.ensure(by["notes"], str(root / "calls" / "notes.wav"))["source"] == \
            "incidents"


def test_ensure_marks_a_recording_it_cannot_measure(tmp_path):
    bad = tmp_path / "bad.wav"
    bad.write_text("nope")
    call = _Call([], timeline={"duration": 3.0})
    assert timing.ensure(call, str(bad))["source"] == "incidents"
    assert timing.failed(call)
    good = timing.measure(str(FILES["autopsy-02"]))
    timing.store(call, good)
    assert timing.failed(call) is None and call.timeline["timing"] is good


def _event(cid, incidents=(), **kw):
    return dict({"schema": schemas.EVENT_SCHEMA, "call_id": cid, "stack": "vapi",
                 "agent_id": None, "started_at": None, "duration_s": 14.0, "score": None,
                 "incidents": list(incidents), "alerts_fired": [], "report_path": None,
                 "scored_at": "2026-12-06T10:00:00Z"}, **kw)


def test_upsert_call_stores_the_event_timing_block():
    m, sessions = _db()
    from hotato import autopsy
    from hotato import monitor as core_monitor
    from hotato.cloud import monitoring

    result, _html = autopsy.run_autopsy(str(FILES["autopsy-02"]), embed_audio=False)
    stored, _x = core_monitor._event_incidents(result)
    event = monitoring.attach_timing(_event("c1", stored), result, str(FILES["autopsy-02"]))
    assert event["timing"]["reply_p50_s"] == 5.3
    with sessions() as db:
        p = _project(db, m)
        monitoring.upsert_call(db, p, schemas.validate_event(event))
        monitoring.upsert_call(db, p, schemas.validate_event(_event("c2", stored)))
        db.commit()
        from sqlalchemy import select
        by = {c.call_id: c for c in db.scalars(select(m.Call))}
        got = timing.call_timing(by["c1"])
        assert got["source"] == "recording" and got["reply_p50_s"] == 5.3
        assert got["slowest_reply_s"] == got["dead_air_longest_s"] == 5.3
        assert timing.call_timing(by["c2"])["source"] == "incidents"
    # the hook never raises: no recording, or one it cannot read, is no block
    assert monitoring.timing_for_scored(result, None) is None
    assert monitoring.timing_for_scored(None, str(FILES["autopsy-02"])) is None
    assert "timing" not in monitoring.attach_timing(_event("c3"), result, "/nonexistent.wav")


def test_the_cloud_monitor_measures_timing_when_it_scores_a_call(tmp_path):
    m, sessions = _db()
    from hotato import monitor as core_monitor
    from hotato.cloud import monitoring

    def lister(stack, creds, since=None, limit=50):
        return [{"id": "call-1", "created": 1765000000.0, "agent_id": "a1"}]

    def fetcher(stack, cid, creds, dest, allow_mono=False):
        shutil.copy(FILES["autopsy-02"], dest)
        return dest

    with sessions() as db:
        p = _project(db, m)
        row = m.ProjectMonitor(project_id=p.id, provider="vapi")
        db.add(row)
        db.flush()
        now = dt.datetime(2026, 12, 6, 12, 0, 0)
        store = monitoring.DbStore(db, p, row, str(tmp_path / "work"), 0.0, now)
        mon = monitoring.CloudMonitor("vapi", store, [], core_monitor.Destinations(use_env=False),
                                      lister=lister, fetcher=fetcher,
                                      clock=lambda: 1765000100.0, link_for=lambda cid: "")
        summary = mon.run_cycle()
        assert summary["scored"] == 1
        from sqlalchemy import select
        call = db.scalars(select(m.Call).where(m.Call.call_id == "call-1")).one()
        t = timing.call_timing(call)
        assert t["source"] == "recording" and t["reply_p50_s"] == 5.3
        assert t["slowest_reply_s"] == 5.3 and store.timing_by_call == {}


@pytest.mark.parametrize("name, slow, verdict, slowest", [
    ("autopsy-02", 0, "pass", 5.3),     # 5.30 s gap: dead air, not a slow reply
    ("mup-pause-4s", 1, "fail", 0.39),  # the CLI latency spike of 3.99 s; one 0.39 s reply
])
def test_call_page_panel_gives_the_slow_reply_verdict_of_the_fact_rows(
        name, slow, verdict, slowest, tmp_path):
    """evaluators.for_call (the call page panel): the Slow reply evaluator
    judges the CLI's latency spikes and shows the fact rows' slowest reply,
    even with an old saved threshold on the reply-time max."""
    m, sessions = _db()
    from hotato.cloud import evaluators

    path = _gap_recording(name, tmp_path)
    cli = check_json(path, tmp_path)
    assert sum(1 for i in cli["incidents"] if i["kind_key"] == "latency-spike") == slow
    block = timing.measure(str(path))
    with sessions() as db:
        p = _project(db, m)
        db.add(m.ProjectEvaluators(project_id=p.id, config={
            "reply_max_s": {"enabled": True, "op": "<=", "threshold": 2.0}}))
        call = _call(m, p, "c1", dt.datetime(2026, 12, 6, 12, 0, 0), block=block)
        db.add(call)
        db.flush()
        res = {r["key"]: r for r in evaluators.for_call(db, p.id, call)}
    [row] = [r for r in timing.fact_rows(block) if r["fault"] == "slow reply"]
    assert row["count"] == slow and row["state"] == ("pass" if slow == 0 else "warn")
    assert f"slowest {slowest:.2f} s" in row["value"]
    sr = res["slow_reply_count"]
    assert sr["label"] == "Slow reply" and sr["verdict"] == verdict
    assert sr["value"] == slowest == block["slowest_reply_s"]
    mx = res["reply_max_s"]
    assert mx["verdict"] == "measured" and mx["value"] == slowest and mx["rule"] is None
    slow_verdicts = [r for r in res.values() if "slow" in r["label"].lower()
                     and r["verdict"] in ("pass", "fail")]
    assert len(slow_verdicts) == 1


def test_a_saved_call_threshold_on_longest_silence_judges_dead_air():
    """longest_silence_s is a case metric now; a call threshold a project saved
    on it carries to dead_air_longest_s unless that has one of its own."""
    m, sessions = _db()
    from hotato.cloud import evaluators

    with sessions() as db:
        p = _project(db, m)
        row = m.ProjectEvaluators(project_id=p.id, config={
            "longest_silence_s": {"enabled": True, "op": "<=", "threshold": 3.0}})
        db.add(row)
        db.flush()
        ev = {e["key"]: e for e in evaluators.settings(db, p.id)}
        assert ev["dead_air_longest_s"]["threshold"] == 3.0
        assert ev["dead_air_longest_s"]["op"] == "<=" and ev["dead_air_longest_s"]["enabled"]
        assert ev["longest_silence_s"]["threshold"] == 3.0  # the case metric keeps it
        row.config = {"longest_silence_s": {"enabled": True, "op": "<=", "threshold": 3.0},
                      "dead_air_longest_s": {"enabled": True, "op": "<", "threshold": 6.0}}
        db.flush()
        ev = {e["key"]: e for e in evaluators.settings(db, p.id)}
        assert ev["dead_air_longest_s"]["threshold"] == 6.0
        row.config = {}
        db.flush()
        ev = {e["key"]: e for e in evaluators.settings(db, p.id)}
        assert ev["dead_air_longest_s"]["threshold"] == timing.DEAD_AIR_S


def test_slow_reply_detail_names_a_wait_counted_as_dead_air():
    pytest.importorskip("sqlalchemy", minversion="2.0")
    from hotato.cloud import evaluators

    block = timing.measure(str(FILES["autopsy-02"]))
    call = _Call([], duration_s=14.0, timeline={"timing": block})
    call.score = None
    res = {r["key"]: r for r in evaluators.evaluate(
        evaluators.catalogue(), "call", evaluators.call_metrics(call))}
    assert res["slow_reply_count"]["detail"] == \
        "0 slow replies (5.30 s wait counted as dead air)"
    assert res["slow_reply_count"]["definition"] == timing.GLOSSARY["slow_reply"]["definition"]
