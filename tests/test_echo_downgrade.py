"""An overlap the echo check explains is an echo finding, never a CRITICAL barge-in;
a slow reply's label and sentence agree.

Pinned here, on the bundled demo calls:
  * 07-echo-bleed (the caller channel is the agent's own leaked audio; the label
    says keep talking): ``hotato check`` raises no CRITICAL and no BARGE-IN; the
    overlap is an ECHO SUSPECTED warning that keeps its measured overlap and
    names what the timing walk alone would have called it (``downgraded_from``);
  * the incident count and ranks stay the scanner's, so ``<id>#<rank>`` refs on
    every surface (check, cloud moments) still point at the same moment;
  * the downgraded incident cannot be pinned as a yield/hold contract, and the
    turn-taking checks do not gate on it;
  * calls without echo are untouched: fd-01's CRITICAL barge-in stays;
  * a 2.0..5.0 s reply gap is a LATENCY SPIKE whose sentence says slow reply,
    not dead air; a gap at or over 5.0 s stays DEAD AIR.
"""

import array
import math
import os
import random
import wave

import pytest

from hotato import autopsy, pincmd, scan, turn_checks

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "src", "hotato", "data")
ECHO = os.path.join(DATA, "audio", "07-echo-bleed.example.wav")
RAPID = os.path.join(DATA, "audio", "08-rapid-turn-taking.example.wav")
MISSED = os.path.join(DATA, "demo", "failing", "audio",
                      "fd-01-missed-interruption.example.wav")


def _run(path):
    res, _html = autopsy.run_autopsy(path, embed_audio=False)
    return res


def test_echo_demo_call_has_no_critical_barge_in():
    res = _run(ECHO)
    assert res["summary"]["critical"] == 0
    kinds = [i["kind_key"] for i in res["incidents"]]
    assert "barge-in" not in kinds and "talk-over" not in kinds
    assert set(kinds) == {"echo-suspected"}


def test_echo_downgrade_keeps_the_measurement_and_says_what_it_was():
    res = _run(ECHO)
    down = [i for i in res["incidents"] if i.get("downgraded_from")]
    assert len(down) == 1
    inc = down[0]
    assert inc["severity"] == "WARNING"
    assert inc["kind"] == "ECHO SUSPECTED"
    assert inc["scan_kind"] == "echo_correlated_activity"
    assert inc["downgraded_from"]["kind_key"] == "barge-in"
    assert inc["downgraded_from"]["scan_kind"] == "overlap_while_agent_talking"
    assert inc["measurements"]["overlap_sec"] > 1.0
    assert "not scored as BARGE-IN" in inc["detail"]
    text = autopsy.render_text(res)
    assert "CRITICAL" not in text
    assert "hearing itself" in text


def _two_voices_one_rhythm(dst, agent_turns=((0.5, 5.5), (6.0, 6.8))):
    """Caller and agent as two different sounds (noise and a tone) whose loudness
    moves together for a while. No audio is copied from one to the other. The
    agent speaks twice, because in a recording with one exchange the two waves
    are compared and no echo is suspected here."""
    sr, rng = 16000, random.Random(7)
    out = array.array("h")
    for i in range(int(7.0 * sr)):
        t = i / sr
        loud = 0.55 + 0.45 * math.sin(2 * math.pi * 1.7 * t)
        talks = any(start <= t < end for start, end in agent_turns)
        agent = 9000 * loud * math.sin(2 * math.pi * 210 * t) if talks else 0
        caller = 9000 * loud * rng.uniform(-1, 1) if 2.0 <= t < 5.0 else 0
        out.extend((int(caller), int(agent)))
    with wave.open(dst, "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(out.tobytes())
    return dst


def test_echo_is_reported_as_a_suspicion_never_as_a_fact(tmp_path):
    """Two people in one rhythm set off the echo check too, so the report may
    not say that the audio is a copy or that the agent was right to go on."""
    for path in (ECHO, _two_voices_one_rhythm(str(tmp_path / "rhythm.wav"))):
        down = [i for i in _run(path)["incidents"] if i.get("downgraded_from")]
        assert down, path
        for inc in down:
            text = inc["plain_english"]
            assert "may be the agent hearing itself" in text
            assert "listen" in text
            assert f"it is a real {inc['downgraded_from']['kind_key']}" in text
            assert "is a lag-shifted copy" not in text
            assert "keeping talking is correct" not in text
            assert "possibly the agent's own audio" in inc["detail"]


def test_no_surface_states_the_echo_as_a_fact(tmp_path, capsys):
    from hotato import cli
    from hotato.cloud import turns
    wav = _two_voices_one_rhythm(str(tmp_path / "rhythm.wav"))
    page = tmp_path / "report.html"
    cli.main(["check", wav, "--no-audio", "--out", str(page)])
    capsys.readouterr()
    cli.main(["check", wav])
    text = capsys.readouterr().out
    assert "possibly leaked audio" in text and "caveat about leaked audio" not in text
    html = page.read_text(encoding="utf-8")
    assert "voice may be coming back on the caller channel" in html
    assert "voice comes back on the caller channel" not in html
    assert "may carry" in turns._not_exercised(next(iter(turns.EXPECTS)), True)[0]["explanation"]


def test_two_voices_in_one_exchange_are_a_barge_in_not_an_echo(tmp_path):
    """The same moment without the agent's second turn: the waves differ, so it
    is the caller, and the agent talked on."""
    path = _two_voices_one_rhythm(str(tmp_path / "one.wav"), agent_turns=((0.5, 5.5),))
    found = [(i["kind_key"], i["severity"]) for i in _run(path)["incidents"]]
    assert found == [("barge-in", "CRITICAL")]


def test_echo_covered_only_flags_overlaps_inside_an_echo_run():
    cands = scan.scan_recording(ECHO)["candidates"]
    cov = autopsy.echo_covered(cands)
    assert cov and all(cands[i]["kind"] == "overlap_while_agent_talking"
                       for i in cov)
    assert autopsy.echo_covered(scan.scan_recording(MISSED)["candidates"]) == {}


def test_scorecard_does_not_count_echo_as_an_interruption():
    card = _run(ECHO)["scorecard"]
    assert card["interruptions"]["caller_interruptions"] == 0
    assert card["interruptions"]["severity"] != "critical"


@pytest.mark.parametrize("leak_measured, reason", [
    (True, "cross-channel leakage"),      # the whole call's fault is named first
    (False, "ECHO SUSPECTED")])
def test_downgraded_echo_is_not_pinnable(tmp_path, monkeypatch, leak_measured, reason):
    monkeypatch.chdir(tmp_path)
    res = _run(ECHO)
    os.makedirs(autopsy.OUT_DIR, exist_ok=True)
    import json

    with open(res["envelope_path"], "w", encoding="utf-8") as fh:
        doc = dict(autopsy.envelope_dict(res), source_path=res["source_path"])
        assert all(i["crosstalk_verdict_refused"] for i in doc["incidents"])
        for inc in doc["incidents"]:
            inc["crosstalk_verdict_refused"] = leak_measured
        json.dump(doc, fh)
    rank = next(i["rank"] for i in res["incidents"] if i.get("downgraded_from"))
    with pytest.raises(ValueError, match=reason):
        pincmd.run_pin(f"{res['id']}#{rank}", from_dir=autopsy.OUT_DIR,
                       out_dir=str(tmp_path / "contracts"))


def test_turn_checks_do_not_gate_on_echo():
    rep = turn_checks.check_recording(ECHO)
    by = {c.name: c for c in rep.checks}
    assert by["barge_in"].passed and by["barge_in"].measured_sec is None
    assert by["talk_over"].passed


def test_real_missed_interruption_stays_critical():
    res = _run(MISSED)
    assert res["incidents"][0]["kind_key"] == "barge-in"
    assert res["incidents"][0]["severity"] == "CRITICAL"
    assert not any(i.get("downgraded_from") for i in res["incidents"])


# --- slow reply: label and sentence agree ------------------------------------

def _with_reply_gap(dst, extra_sec):
    """08-rapid-turn-taking with ``extra_sec`` of silence inserted after the
    caller's turn ends (3.6 s), so the agent's reply comes that much later."""
    with wave.open(RAPID) as w:
        params = w.getparams()
        sr = w.getframerate()
        a = array.array("h")
        a.frombytes(w.readframes(w.getnframes()))
    cut = 2 * int(3.8 * sr)
    out = a[:cut] + array.array("h", [0] * (2 * int(extra_sec * sr))) + a[cut:]
    with wave.open(dst, "wb") as o:
        o.setparams(params)
        o.writeframes(out.tobytes())
    return dst


def test_latency_spike_sentence_says_slow_reply(tmp_path):
    res = _run(_with_reply_gap(str(tmp_path / "gap3.wav"), 3.0))
    gaps = [i for i in res["incidents"] if i["scan_kind"] == "long_response_gap"]
    assert len(gaps) == 1
    inc = gaps[0]
    assert inc["kind"] == "LATENCY SPIKE"
    assert 2.0 <= inc["measurements"]["gap_sec"] < autopsy.DEAD_AIR_CRITICAL_SEC
    assert "dead air" not in inc["plain_english"]
    assert "slow reply" in inc["plain_english"]


def test_dead_air_sentence_still_says_dead_air(tmp_path):
    res = _run(_with_reply_gap(str(tmp_path / "gap6.wav"), 6.0))
    gaps = [i for i in res["incidents"] if i["scan_kind"] == "long_response_gap"]
    assert len(gaps) == 1
    assert gaps[0]["kind"] == "DEAD AIR"
    assert gaps[0]["severity"] == "CRITICAL"
    assert "dead air" in gaps[0]["plain_english"]
