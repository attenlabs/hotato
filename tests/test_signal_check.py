"""hotato never sounds sure about a call it could not judge.

One rule set, on the bundled demo call (a caller cuts in at 2.00 s and the
agent talks on) with its audio changed in known ways, and on tone calls whose
timing is known by construction:

  * a caller too quiet against the noise, or recorded too quietly, is "not
    judged", in the text, the JSON, the page, the folder report and the exit
    code; one that can still be heard is judged, with the same finding;
  * one cut-in with a comma in it is one incident at its first word;
  * the agent's voice on the caller's channel is taken out before anything is
    counted, is reported, and cannot be pinned; a leak that could hide the
    other voice is "not judged", whichever way it runs;
  * a party who talks nearly all the time is not noise;
  * a yield or hold verdict carries the same warning, and never passes a call
    that could not be judged;
  * the recording level alone changes nothing;
  * a short overlap is shown and not counted, and no report says the caller
    did not interrupt;
  * a clean call carries none of these lines.
"""
from __future__ import annotations

import array
import functools
import glob
import json
import math
import os
import random
import re
import shutil
import sys
import wave

import pytest

from hotato import (
    analyze,
    autopsy,
    channels,
    cli,
    incident_actions,
    mcp_server,
    pincmd,
    scan,
    scanfolder,
    scangate,
    signal_check,
    turn_checks,
)

DATA = os.path.join(os.path.dirname(os.path.abspath(scan.__file__)), "data")
DEMO = os.path.join(DATA, "demo", "failing", "audio",
                    "fd-01-missed-interruption.example.wav")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CLEAN = sorted(p for p in glob.glob(os.path.join(DATA, "audio", "*.wav"))
               if "echo" not in p)


def _write(path, caller, agent, rate):
    data = array.array("h")
    for c, a in zip(caller, agent):
        data.append(max(-32768, min(32767, round(c))))
        data.append(max(-32768, min(32767, round(a))))
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(data.tobytes())
    return str(path)


@functools.lru_cache(maxsize=1)
def _demo():
    with wave.open(DEMO) as w:
        rate = w.getframerate()
        a = array.array("h")
        a.frombytes(w.readframes(w.getnframes()))
    return list(a[0::2]), list(a[1::2]), rate


def _call(path, *, caller_db=0.0, noise_db=None, leak_db=None, level_db=0.0,
          agent_noise_db=None):
    """The demo call with the caller turned down, noise on the caller's channel
    (dBFS RMS), the agent's voice leaked onto it 0.12 s later, or all of it
    recorded at another level."""
    c, a, rate = _demo()
    g, all_g = 10 ** (caller_db / 20), 10 ** (level_db / 20)
    c = [x * g for x in c]
    if leak_db is not None:
        k, lg = int(0.12 * rate), 10 ** (leak_db / 20)
        c = [x + lg * (a[i - k] if i >= k else 0) for i, x in enumerate(c)]
    if noise_db is not None:
        rng, s = random.Random(5), 32768 * 10 ** (noise_db / 20)
        c = [x + rng.gauss(0, s) for x in c]
    if agent_noise_db is not None:
        rng, s = random.Random(5), 32768 * 10 ** (agent_noise_db / 20)
        a = [x + rng.gauss(0, s) for x in a]
    return _write(path, [x * all_g for x in c], [x * all_g for x in a], rate)


def _tones(path, caller, agent, seconds=12.0, rate=8000):
    def track(runs, hz):
        out = [0.0] * int(seconds * rate)
        for t0, t1 in runs:
            for i in range(int(t0 * rate), int(t1 * rate)):
                out[i] = 6000 * math.sin(2 * math.pi * hz * i / rate)
        return out
    return _write(path, track(caller, 300), track(agent, 200), rate)


def _found(path):
    return [(c["kind"], round(c["t_sec"], 1), c["durations"].get("overlap_sec"))
            for c in scan.scan_recording(path)["candidates"]]


def _check(*argv):
    return cli.main(["check", *argv])


@pytest.fixture
def here(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.fixture
def buried(tmp_path):
    """The caller turned down 30 dB under steady noise: nothing can be heard."""
    return _call(tmp_path / "buried.wav", caller_db=-30, noise_db=-42)


# --- 1. a caller too quiet to hear --------------------------------------------

def test_a_caller_lost_in_noise_is_not_judged_anywhere(here, buried, capsys, monkeypatch):
    assert _check(buried) == 2
    out = capsys.readouterr()
    assert "not judged: the caller is too quiet" in out.out
    assert "not judged: the caller is too quiet" in out.err
    assert "no overlap onsets" not in out.out

    assert _check(buried, "--brief") == 2
    brief = capsys.readouterr().out
    assert "not judged" in brief and "\n0 incidents\n" not in "\n" + brief

    assert _check(buried, "--format", "json") == 2
    doc = json.loads(capsys.readouterr().out)
    sig = doc["signal_check"]
    assert sig["judged"] is False
    assert sig["message"].startswith("not judged: ")
    assert [(f["code"], f["channel"], f["judged"]) for f in sig["faults"]] == [
        ("too_quiet", "caller", False)]
    assert doc["total_incidents"] == 0

    # The file sent to engineering says so too.
    assert _check(buried, "--handoff", "sent") == 2
    capsys.readouterr()
    pair = {os.path.splitext(f)[1]: open(os.path.join("sent", f), encoding="utf-8").read()
            for f in os.listdir("sent")}
    assert "do not read it as clean" in pair[".html"]
    assert "No incidents were found" not in pair[".html"]
    assert json.loads(pair[".json"])["signal_check"]["judged"] is False
    assert _check(buried, "--handoff", "sent", "--format", "json") == 2
    assert json.loads(capsys.readouterr().out)["signal_check"]["judged"] is False

    # A tool calling over MCP gets the reason, not "check failed", for the
    # call and for its folder.
    monkeypatch.chdir(os.path.dirname(buried))
    server = mcp_server.build_server()
    for args in ({"recording": os.path.basename(buried)},
                 {"recording": ".", "fail_on": "critical"}):
        reply = server.tools["check"](**args)
        assert reply["exit_code"] == 2 and reply["ok"] is False
        assert "not judged" in json.dumps(reply["result"]), args
        assert "stderr" not in reply

    _res, page = autopsy.run_autopsy(buried)
    assert "<h1>Not judged" in page
    assert "No turn-taking problems found" not in page
    assert "no problems found</span>" not in page


def test_a_finding_in_a_call_too_quiet_to_finish_says_so(here, capsys):
    path = _call(here / "partly.wav", caller_db=-49.5)
    assert _check(path) == 0
    out = capsys.readouterr().out
    assert "[CRITICAL] Did not stop when interrupted" in out
    assert "WARNING: not fully judged: the caller is recorded too quiet" in out
    # the gate on that level is still the level's exit
    assert _check(path, "--fail-on", "critical") == 1


def test_a_caller_heard_over_noise_is_found_where_the_clean_call_has_it(tmp_path):
    noisy = _call(tmp_path / "noisy.wav", caller_db=-14, noise_db=-49)
    res = scan.scan_recording(noisy)
    cand = [c for c in res["candidates"]
            if c["kind"] == "overlap_while_agent_talking"]
    assert len(cand) == 1 and abs(cand[0]["t_sec"] - 2.0) <= 0.25
    assert res["signal_check"] == {"judged": True, "message": None, "faults": []}


# --- 2. one cut-in, one incident ----------------------------------------------

def test_a_comma_does_not_make_two_interruptions(tmp_path):
    one = _tones(tmp_path / "one.wav", [(3.0, 3.8), (4.1, 5.6)], [(0.5, 11.0)])
    assert _found(one) == [("overlap_while_agent_talking", 3.0,
                            pytest.approx(2.6, abs=0.35))]
    long = _tones(tmp_path / "long.wav", [(3.0, 4.3), (4.7, 6.1)], [(0.5, 11.0)])
    assert [f[1] for f in _found(long)] == [3.0]


def test_two_interruptions_stay_two(tmp_path):
    two = _tones(tmp_path / "two.wav", [(2.0, 3.4), (6.0, 7.6)], [(0.5, 11.0)])
    assert sorted(f[1] for f in _found(two)) == [2.0, 6.0]


def test_a_click_before_the_cut_in_is_not_its_start(tmp_path):
    click = _tones(tmp_path / "click.wav", [(3.0, 3.3), (3.8, 5.4)], [(0.5, 11.0)])
    assert [f[1] for f in _found(click)] == [3.8]


@pytest.mark.parametrize("words", [
    [(3.0, 3.16), (3.23, 5.2)],
    [(3.0, 3.16), (3.5, 5.6)],                    # "Stop, wait", clipped by noise
    [(3.0, 3.14), (3.4, 3.54), (3.8, 5.6)],       # "no, no, listen"
    [(3.0 + 0.39 * i, 3.17 + 0.39 * i) for i in range(5)] + [(4.95, 5.85)]])
@pytest.mark.parametrize("agent_end", [4.7, 5.25, 6.2, 11.0])
def test_short_first_words_are_still_the_start(tmp_path, words, agent_end):
    """However many there are, and whether or not the agent then stops."""
    word = _tones(tmp_path / "word.wav", words, [(0.5, agent_end)])
    assert [f[1] for f in _found(word) if f[0] == "overlap_while_agent_talking"] == [3.0]


# --- 3. the swap warning needs a margin ---------------------------------------

def test_a_caller_who_opens_and_talks_about_as_long_is_not_swapped():
    # Two channels with about the same talk time are an ordinary call the
    # caller opened, once each side has had two turns or more.
    turns = {"turns": 3, "longest_sec": 2.2}
    res = channels.swap_check(0.4, 3.0, 5.5, 5.4, turns, turns, 0, 1)
    assert res["suspected"] is False and res["reason"] is None
    really = channels.swap_check(0.4, 3.0, 9.0, 5.4, turns, turns, 0, 1)
    assert really["fired"] == "first-speaker"


# --- 4. crosstalk --------------------------------------------------------------

@pytest.mark.parametrize("db", [-32, -26, -20, -14])
def test_the_agents_voice_on_the_callers_channel_changes_no_finding(tmp_path, db):
    path = _call(tmp_path / "leak.wav", leak_db=db)
    res = scan.scan_recording(path)
    assert [c["kind"] for c in res["candidates"]] == ["overlap_while_agent_talking"]
    cand = res["candidates"][0]
    assert cand["t_sec"] == pytest.approx(2.0, abs=0.03)
    assert cand["durations"]["overlap_sec"] == pytest.approx(2.48, abs=0.1)
    fault, = res["signal_check"]["faults"]
    assert (fault["code"], fault["channel"], fault["judged"]) == (
        "crosstalk", "caller", db <= -20)     # louder, it hides a quiet voice
    assert fault["level_db"] == pytest.approx(db, abs=2.5)
    assert cand["eligible_actions"] == {}


def test_a_call_with_crosstalk_says_so_and_cannot_be_pinned(here, capsys, monkeypatch):
    path = _call(here / "leak.wav", leak_db=-26)
    monkeypatch.chdir(here)
    _call(here / "loud.wav", leak_db=-8)
    reply = mcp_server.build_server().tools["check"](recording="loud.wav", fail_on="critical")
    assert reply["exit_code"] == 2 and reply["stderr"].startswith("Not judged: cross-channel leakage")
    assert _check(path) == 0
    out = capsys.readouterr().out
    assert "WARNING: crosstalk: the agent's voice is also on the caller's channel" in out
    assert "not pinnable: cross-channel leakage" in out
    res, page = autopsy.run_autopsy(path)
    assert "crosstalk" in page
    with pytest.raises(ValueError, match="leakage"):
        pincmd.run_pin(res["id"], from_dir="hotato-output", out_dir="contracts")


def test_a_moment_made_of_noise_cannot_be_pinned(here, capsys):
    # The noise is counted as the caller talking: the cut-in at 2.0 s is lost
    # and a talk-over at the start of the call is found in its place.
    path = _call(here / "noisy.wav", noise_db=-26)
    assert _check(path) == 0
    out = capsys.readouterr().out
    assert "not fully judged" in out and "not pinnable: noise or other voices counted as talking" in out
    res, _page = autopsy.run_autopsy(path)
    assert [i["eligible_actions"] for i in res["incidents"]] == [{}] * len(res["incidents"])
    assert not any(c["eligible_actions"] for c in scan.scan_recording(path)["candidates"])
    with pytest.raises(ValueError, match="may not be the caller"):
        pincmd.run_pin(res["id"], from_dir="hotato-output", out_dir="contracts")
    assert not os.path.exists("contracts")


def test_a_moment_named_by_hand_can_be_pinned_over_noise(here):
    # Noise on the agent's channel: the caller's cut-in is still found at 2.0 s.
    path = _call(here / "noisy.wav", agent_noise_db=-26)
    assert _check(path) == 0
    res, _page = autopsy.run_autopsy(path)
    with pytest.raises(ValueError, match="may not be the caller"):
        pincmd.run_pin(res["id"], from_dir="hotato-output", out_dir="contracts")
    assert cli.main(["pin", "--stereo", path, "--onset", "2.0", "--expect", "yield",
                     "--id", "by-hand", "--out", "contracts"]) == 0


def test_naming_the_second_lifts_no_other_refusal(here, capsys):
    # The same noisy call with its two channels swapped: the channels cannot be
    # confirmed, and noise is no reason to forget that.
    c, a, rate = _demo()
    rng, s = random.Random(5), 32768 * 10 ** (-26 / 20)
    path = _write(here / "swapped.wav", [x + rng.gauss(0, s) for x in a], c, rate)
    assert cli.main(["pin", "--stereo", path, "--onset", "2.0", "--expect", "yield",
                     "--id", "by-hand", "--out", "contracts"]) == 2
    assert "could not be confirmed" in capsys.readouterr().err
    assert not os.path.isdir("contracts") or os.listdir("contracts") == []
    # check gives the same reason, not the noise
    assert _check(path) == 0
    res, _page = autopsy.run_autopsy(path)
    with pytest.raises(ValueError, match="could not be confirmed"):
        pincmd.run_pin(res["id"], from_dir="hotato-output", out_dir="contracts")
    capsys.readouterr()
    assert cli.main(["check", path, "--rank"]) == 0
    out = capsys.readouterr().out
    assert "not pinnable: channel mapping not confirmed" in out and "noise is counted" not in (
        "".join(row for row in out.splitlines() if "not pinnable" in row))


def test_the_dashboard_offers_no_pin_that_check_refused(here):
    from hotato import monitor
    from hotato.cloud import schemas, turns

    for noise_db, offered in ((-26, False), (-45, True)):
        res, _page = autopsy.run_autopsy(_call(here / "call.wav", noise_db=noise_db))
        sent, _extra = monitor._event_incidents(res)
        event = {"schema": schemas.EVENT_SCHEMA, "call_id": "c1", "stack": "generic",
                 "agent_id": None, "started_at": None, "duration_s": None, "score": None,
                 "incidents": sent, "alerts_fired": [], "report_path": None,
                 "scored_at": "2026-12-23T00:00:00Z"}
        rows = schemas.validate_event(event)["incidents"]
        assert [turns.is_pinnable(row) for row in rows[:1]] == [offered]


def test_a_cut_in_heard_over_some_noise_can_be_pinned(here):
    res, _page = autopsy.run_autopsy(_call(here / "some.wav", noise_db=-45))
    assert res["incidents"][0]["eligible_actions"]


def test_crosstalk_too_loud_to_take_out_is_not_judged(tmp_path):
    res, _page = autopsy.run_autopsy(_call(tmp_path / "loud.wav", leak_db=-5))
    assert res["signal_check"]["judged"] is False
    assert [f["code"] for f in res["signal_check"]["faults"]] == ["crosstalk"]


def _hidden(path):
    """The caller cuts in 20 dB quieter than usual, under a leak of -8 dB."""
    return _call(path, caller_db=-20, leak_db=-8)


def test_a_talk_over_hidden_by_a_leak_never_reads_as_clean(here, capsys):
    path = _hidden(here / "hidden.wav")
    assert _check(path) == 2
    out = capsys.readouterr().out
    assert "not judged: crosstalk" in out and "an interruption can be missed" in out
    assert "crossed the bar" not in out
    res, page = autopsy.run_autopsy(path)
    assert res["total_incidents"] == 0 and res["signal_check"]["judged"] is False
    for clean in ("PASS", "o problems", "What went well"):
        assert clean not in page, clean


@pytest.mark.parametrize("db", [-20, -30])
def test_nothing_found_after_a_leak_was_taken_out_is_not_clean(here, capsys, db):
    c, a = _voices([(0.5, 3.0), (6.5, 9.0)], [(3.6, 6.0), (9.6, 11.5)])
    g = 10 ** (db / 20)
    c = [x + g * (a[i - 320] if i >= 320 else 0) for i, x in enumerate(c)]
    os.mkdir("calls")
    path = _write("calls/leak.wav", c, a, 8000)
    assert _check(path) == 2
    assert "do not read it as clean" in " ".join(capsys.readouterr().out.split())
    assert _check("calls") == 0
    out = capsys.readouterr().out
    assert "[not judged]" in out and "0 clean, 1 not judged" in out
    assert _check("calls", "--fail-on", "warning") == 2
    assert "PASS" not in autopsy.run_autopsy(path)[1]


def test_a_silence_found_in_a_leaked_call_does_not_vouch_for_the_caller(tmp_path):
    # The leak is taken out and only dead air is left: whether a quiet caller
    # spoke over the agent is still unknown.
    c, a = _voices([(0.5, 2.0)], [(5.0, 11.5)])
    c = [x + 0.05 * (a[i - 320] if i >= 320 else 0) for i, x in enumerate(c)]
    res = scan.scan_recording(_write(tmp_path / "leak.wav", c, a, 8000))
    assert [x["kind"] for x in res["candidates"]] == ["long_response_gap"]
    assert res["signal_check"]["judged"] is False
    assert res["signal_check"]["message"].startswith("not fully judged: crosstalk")


@pytest.mark.parametrize("db", [-28, -20, -14, -8])
def test_no_leak_is_too_loud_to_refuse_the_pin(tmp_path, db):
    res, _page = autopsy.run_autopsy(_call(tmp_path / "leak.wav", leak_db=db))
    assert res["incidents"]
    for inc in res["incidents"]:
        assert inc["eligible_actions"] == {} and inc["crosstalk_verdict_refused"] is True


def test_nobody_replies_to_a_caller_who_never_speaks(tmp_path):
    _c, a = _voices([], [(1.0, 5.0), (6.9, 11.0)])
    c = [0.2 * (a[i - 960] if i >= 960 else 0) for i in range(len(a))]
    _res, page = autopsy.run_autopsy(_write(tmp_path / "alone.wav", c, a, 8000))
    assert "Reply time" not in page


def test_no_row_of_a_leaked_call_is_offered_for_pinning():
    row = {"kind": "dead-air", "t_sec": 1.0, "end_sec": 9.0}
    with pytest.raises(incident_actions.ActionRefused) as err:
        incident_actions.check_action(incident_actions.normalize(
            dict(row, verdict_eligible=False, crosstalk_verdict_refused=True)))
    assert "leakage" in str(err.value) and "BARGE-IN" not in str(err.value)
    with pytest.raises(incident_actions.ActionRefused, match="BARGE-IN or TALK-OVER"):
        incident_actions.check_action(incident_actions.normalize(row))


def test_a_page_that_is_not_judged_shows_no_zero_and_no_green(tmp_path):
    _res, page = autopsy.run_autopsy(_hidden(tmp_path / "hidden.wav"))
    tiles = re.findall(r'<div class="tile ([a-z]*)" data-tile="(\w+)">(.*?)</div></div>', page)
    assert {name for _cls, name, _body in tiles} >= {"interruptions", "talk_over", "silence"}
    assert all("not judged" in body for _cls, _name, body in tiles)
    assert {cls for cls, _name, _body in tiles} == {"unjudged"}
    assert "0 times" not in page and "0 gaps" not in page


@pytest.mark.parametrize("db", [-3, -4, -5, -8])
def test_the_callers_voice_on_the_agents_channel_invents_nothing(tmp_path, db):
    # Turns that never overlap; the agent's channel also carries the caller.
    c, a = _voices([(0.5, 3.0), (6.5, 9.0)], [(3.6, 6.0), (9.6, 11.5)])
    g = 10 ** (db / 20)
    a = [y + g * (c[i - 320] if i >= 320 else 0) for i, y in enumerate(a)]
    res = scan.scan_recording(_write(tmp_path / "leak.wav", c, a, 8000))
    assert [x["kind"] for x in res["candidates"]] == []
    assert res["signal_check"]["judged"] is False
    assert [(f["code"], f["channel"]) for f in res["signal_check"]["faults"]] == [
        ("crosstalk", "agent")]


def test_two_equal_voices_are_not_a_leak():
    # 0.8 s of one voice against another at the same level fits a copy by chance.
    path = os.path.join(ROOT, "corpus", "suites", "silver", "audio", "sv-bc-longack.example.wav")
    assert scan.scan_recording(path)["signal_check"]["faults"] == []


@pytest.mark.parametrize("name", [
    "suites/silver/audio/sv-bc-mid", "suites/gold/audio/gl-8k-bc-single",
    "suites/gold-defects/audio/gld-hi-missed-noise-006", "classes/noise-hold/audio/nh-tv-hold"])
def test_the_silence_between_two_words_is_not_noise(name):
    path = os.path.join(ROOT, "corpus", *f"{name}.example.wav".split("/"))
    assert scan.scan_recording(path)["signal_check"]["faults"] == []


def test_the_leak_is_not_listed_as_the_caller_speaking(tmp_path):
    def spoken(path):
        _res, page = autopsy.run_autopsy(path)
        return [float(x) for x in re.findall(r"speaks ([\d.]+)", page)]
    clean, leaky = spoken(DEMO), spoken(_call(tmp_path / "leak.wav", leak_db=-14))
    assert clean and leaky == pytest.approx(clean, abs=0.15)


# --- one party talks nearly all the time ----------------------------------------

def _voices(caller, agent, seconds=12.0, rate=8000):
    """Two made voices: a wandering pitch with overtones and syllables."""
    def track(runs, hz, beat):
        rng, out, phase = random.Random(hz), [0.0] * int(seconds * rate), 0.0
        for t0, t1 in runs:
            for i in range(int(t0 * rate), int(t1 * rate)):
                t = i / rate
                phase += 2 * math.pi * hz * (1 + 0.15 * math.sin(2.1 * t)) / rate
                loud = 0.65 + 0.35 * math.sin(2 * math.pi * beat * t)
                out[i] = 5000 * loud * sum(math.sin(k * phase) / k for k in (1, 2, 3, 4))
        return [x + rng.gauss(0, 4) for x in out]
    return track(caller, 210, 3.1), track(agent, 120, 3.7)


@pytest.mark.parametrize("runs", [[(0.0, 12.0)], [(0.3, 12.0)], [(0.0, 5.9), (6.3, 12.0)]])
@pytest.mark.parametrize("who", ["caller", "agent"])
def test_a_party_who_talks_all_the_time_is_judged(tmp_path, runs, who):
    long, short = _voices(runs, [(6.0, 6.2)])
    pair = (long, short) if who == "caller" else (short, long)
    res = scan.scan_recording(_write(tmp_path / "long.wav", *pair, 8000))
    assert res["signal_check"]["faults"] == []


@pytest.mark.parametrize("who", ["caller", "agent"])
def test_loud_noise_all_the_time_is_still_not_judged(tmp_path, who):
    c, a = _voices([(1.0, 4.0)], [(5.0, 9.0)])
    rng = random.Random(3)
    c, a = ([x + rng.gauss(0, 2500) for x in side] if name == who else side
            for name, side in (("caller", c), ("agent", a)))
    res = scan.scan_recording(_write(tmp_path / "noise.wav", c, a, 8000))
    assert [(f["code"], f["channel"], f["judged"])
            for f in res["signal_check"]["faults"]] == [("too_quiet", who, False)]


@pytest.mark.parametrize("runs", [[(1.0, 1.6), (5.0, 6.0)], [(0.3, 6.0), (7.0, 11.5)]])
@pytest.mark.parametrize("sd", [300, 900, 1500, 2400, 4000])
def test_hiss_is_never_taken_for_talking(tmp_path, runs, sd):
    caller, agent = _voices(runs, [(6.2, 6.8)])
    truth = _found(_write(tmp_path / "clean.wav", caller, agent, 8000))
    rng = random.Random(1)
    noisy = [x + rng.gauss(0, sd) for x in caller]
    path = _write(tmp_path / "hiss.wav", noisy, agent, 8000)
    judged = scan.scan_recording(path)["signal_check"]["judged"]
    assert not judged or [f[:2] for f in _found(path)] == [f[:2] for f in truth]


def test_hiss_under_backchannels_is_right_or_says_so(tmp_path):
    src = os.path.join(ROOT, "examples", "audio", "bc-01-repeated-backchannels.example.wav")
    with wave.open(src) as w:
        rate, a = w.getframerate(), array.array("h", w.readframes(w.getnframes()))
    for sd in (900, 1500, 2400, 3000):
        rng = random.Random(1)
        path = _write(tmp_path / f"{sd}.wav", [x + rng.gauss(0, sd) for x in a[0::2]],
                      a[1::2], rate)
        res = scan.scan_recording(path)
        if sd == 900:
            assert res["candidates"] == [] and res["signal_check"]["judged"], sd
            continue
        assert res["signal_check"]["judged"] is False, sd
        text = " ".join(f["message"] for f in res["signal_check"]["faults"])
        assert ("counted as talking" if sd < 3000 else "too quiet") in text, sd


# --- a yield or hold verdict ------------------------------------------------------

def test_a_hold_verdict_does_not_pass_a_call_it_could_not_judge(here, buried, capsys):
    assert _check(buried, "--onset", "2.0", "--expect", "hold") == 2
    out = capsys.readouterr().out
    assert "[PASS]" not in out and "1/1" not in out
    assert "not judged: the caller is too quiet against the background noise" in out
    assert "measured all the same: did_yield=False" in out
    _check(buried, "--onset", "2.0", "--expect", "hold", "--out", "r.html")
    with open("r.html", encoding="utf-8") as fh:
        page = fh.read()
    assert "ALL PASS" not in page and "not judged: the caller is too quiet" in page


def test_a_failed_verdict_keeps_its_exit_and_carries_the_warning(here, buried, capsys):
    assert _check(buried, "--onset", "2.0", "--expect", "yield") == 1
    out = capsys.readouterr().out
    assert "[FAIL]" in out
    assert "WARNING: not fully judged: the caller is too quiet" in out


def test_a_verdict_on_a_clear_call_is_unchanged(here, capsys):
    assert _check(DEMO, "--onset", "2.0", "--expect", "hold", "--format", "json") == 0
    event, = json.loads(capsys.readouterr().out)["events"]
    assert event["verdict"]["passed"] is True and "signal_check" not in event


# --- 5. check's number and the contract's -------------------------------------

def test_pin_says_why_its_number_is_not_checks(here, capsys):
    assert _check("--demo") == 0
    assert cli.main(["pin", "apx-6b6440627a76"]) == 0
    out = capsys.readouterr().out
    assert "talk_over=2.50s" in out
    assert "(check's 2.48s is the overlap inside the caller's speech;" in out


# --- 6. the recording level ----------------------------------------------------

@pytest.mark.parametrize("db", [-24, -36])
def test_a_quiet_recording_gets_the_loud_ones_findings(tmp_path, db):
    loud = scan.scan_recording(DEMO)["candidates"]
    res = scan.scan_recording(_call(tmp_path / "q.wav", level_db=db))
    assert res["candidates"] == loud
    assert res["signal_check"]["judged"] is True


def test_the_low_level_warning_reaches_check_and_the_folder(here, capsys):
    os.mkdir("calls")
    path = _call(here / "calls" / "q.wav", level_db=-36)
    assert _check(path, "--brief", "--fail-on", "warning") == 1
    assert "WARNING: signal level very low" in capsys.readouterr().out
    _check("calls")
    assert "signal level very low" in capsys.readouterr().out


def test_a_recording_under_the_gate_is_not_judged(tmp_path):
    res = scan.scan_recording(_call(tmp_path / "q.wav", level_db=-58))
    assert res["signal_check"]["judged"] is False
    assert "recorded too quiet" in res["signal_check"]["message"]


# --- 7. short overlaps ---------------------------------------------------------

@pytest.fixture
def stop_word(tmp_path):
    return _tones(tmp_path / "stop.wav", [(0.3, 1.2), (6.5, 7.2)], [(2.0, 11.0)])


def test_a_short_overlap_is_shown_and_not_counted(here, stop_word, capsys):
    assert _check(stop_word, "--fail-on", "warning") == 0
    out = capsys.readouterr().out
    assert re.search(r'note: 1 short overlap \(0\.7\d s\) not counted: could be an '
                     r'"mm-hm" or a "stop"; listen at 6\.[45]\d s', out), out
    res, page = autopsy.run_autopsy(stop_word)
    assert res["total_incidents"] == 0
    short, = res["short_overlaps"]
    assert short["t_sec"] == pytest.approx(6.5, abs=0.03)
    assert short["overlap_sec"] == pytest.approx(0.7, abs=0.03)
    assert "did not interrupt" not in page
    assert "1 short overlap" in page and "listen at" in page


def test_no_page_says_the_caller_did_not_interrupt():
    for path in CLEAN:
        _res, page = autopsy.run_autopsy(path)
        assert "did not interrupt" not in page, path


def test_a_setting_is_advised_only_if_it_was_an_interruption():
    res, page = autopsy.run_autopsy(DEMO, platforms=["vapi"], stack="vapi")
    text = res["incidents"][0]["fix"][0]["text"]
    assert text.startswith("first setting to check (vapi): lower ")
    assert ('to 0.1 s if the caller was interrupting, not saying "mm-hm" '
            '(listen at 2.00 s);') in text
    assert "to 0.1 s if the caller was interrupting" in page


# --- clean calls stay free of all of it ----------------------------------------

@pytest.mark.parametrize("path", CLEAN + [DEMO], ids=os.path.basename)
def test_a_clean_call_carries_no_warning(path):
    res, _page = autopsy.run_autopsy(path)
    assert res["signal_check"] == {"judged": True, "message": None, "faults": []}
    assert "input_warnings" not in res
    assert "WARNING:" not in autopsy.render_text(res)


# --- folders, gates and the other readers ----------------------------------------

@pytest.fixture
def folder(here, buried, stop_word):
    os.mkdir("calls")
    shutil.move(buried, "calls/buried.wav")
    shutil.move(stop_word, "calls/stop.wav")
    with wave.open(DEMO) as w, wave.open("calls/mono.wav", "wb") as o:
        o.setnchannels(1)
        o.setsampwidth(2)
        o.setframerate(w.getframerate())
        a = array.array("h")
        a.frombytes(w.readframes(w.getnframes()))
        o.writeframes(a[0::2].tobytes())
    return "calls"


def test_a_folder_keeps_not_judged_and_silence_only_apart_from_clean(folder, capsys):
    assert _check(folder) == 0
    out = capsys.readouterr().out
    rows = {ln.split("]")[0].strip(" ["): ln for ln in out.splitlines() if "] " in ln}
    assert "buried.wav" in rows["not judged"]
    assert "mono.wav" in rows["silence only"]
    assert "stop.wav" in rows["clean"] and "1 short overlap" in rows["clean"]
    assert "1 clean, 1 not judged, 1 checked for silence only" in out
    # a gate must not pass on a call nobody could judge
    assert _check(folder, "--fail-on", "warning") == 2
    assert "buried.wav not judged" in capsys.readouterr().err


def test_a_call_that_was_not_judged_leaves_the_score(folder):
    result, _raw = scanfolder.run_scan_folder(folder)
    assert result["health"]["calls_analyzed"] == 1
    assert result["counts"]["not_judged"] == 1
    assert [r["file"] for r in result["not_judged"]] == ["buried.wav"]
    assert "not judged (with the reason" in scanfolder.render_text(result, [])
    assert "Not judged" in scanfolder.build_scan_report_html(result, [])
    os.remove(os.path.join(folder, "stop.wav"))
    os.remove(os.path.join(folder, "mono.wav"))
    only, _raw = scanfolder.run_scan_folder(folder)
    assert only["health"]["critical_free_call_rate"] is None
    assert "could not be judged" in only["health"]["headline"]


def test_a_folder_marks_every_call_with_crosstalk(here, capsys):
    os.mkdir("calls")
    _call("calls/faint.wav", leak_db=-26)
    _hidden("calls/hidden.wav")
    shutil.copy(DEMO, "calls/plain.wav")
    _check("calls")
    out = capsys.readouterr().out
    rows = {ln.split("] ")[1].split()[0]: ln for ln in out.splitlines() if "] " in ln}
    assert "crosstalk)" in rows["faint.wav"] and "crosstalk)" in rows["hidden.wav"]
    assert "crosstalk" not in rows["plain.wav"]
    assert "26 dB lower" in out and "; 2 with crosstalk" in out

    result, _raw = scanfolder.run_scan_folder("calls")
    text = scanfolder.render_text(result, [])
    assert re.search(r"faint\.wav .*, crosstalk", text)
    assert re.search(r"hidden\.wav .*, not judged, crosstalk", text)
    page = scanfolder.build_scan_report_html(scanfolder.shared_summary(result), [])
    assert page.count('<span class="cnum">crosstalk</span>') == 2
    # each reason once, and no file name in the copy that can be shared
    assert page.count("not judged: crosstalk") == 1
    assert "hidden.wav" not in page and "faint.wav" not in page


def test_the_build_gate_does_not_read_not_judged_as_better():
    bad = {"source": "a.wav", "judged": True, "critical": 1, "kind_stats": {
        "barge-in": {"critical": 1, "critical_worst_sec": 2.0, "warning": 0}}}
    blind = {"source": "a.wav", "judged": False, "critical": 0, "kind_stats": {}}
    gate = scangate.compare_runs([blind], {"a.wav": bad}, {"source": "folder"})
    assert gate["tally"]["better"] == 0 and gate["not_judged"] == ["a.wav"]
    assert "not judged in one of the runs" in scangate.render_text(gate)


def test_the_other_readers_do_not_pass_a_call_they_could_not_judge(here, buried):
    with pytest.raises(ValueError, match="not judged"):
        turn_checks.check_recording(buried)
    assert "not judged" in scan.render_text(scan.scan_recording(buried))
    os.mkdir("one")
    shutil.copy(buried, "one/buried.wav")
    rep, files = analyze.analyze_folder("one")
    assert rep["scanned"][0]["not_judged"].startswith("not judged: ")
    page = analyze.build_dashboard_html(rep, files)
    assert "the caller is too quiet" in page


@pytest.mark.parametrize("role", ["caller", "agent"])
def test_the_mcp_tool_names_the_silent_channel_and_no_path(here, monkeypatch, role):
    import wave
    from array import array

    path = _call(here / "secret-name.wav")
    with wave.open(str(path)) as w:
        params, data = w.getparams(), array("h", w.readframes(w.getnframes()))
    for i in range(0 if role == "caller" else 1, len(data), 2):
        data[i] = 0
    with wave.open(str(path), "wb") as w:
        w.setparams(params)
        w.writeframes(data.tobytes())
    monkeypatch.chdir(here)
    reply = mcp_server.build_server().tools["check"](recording="secret-name.wav")
    assert reply["exit_code"] == 2
    assert reply["stderr"].startswith(f"Not judged: {role} channel has no detected speech.")
    assert reply["result"]["message"] == reply["stderr"]
    assert "secret-name" not in str(reply)


@pytest.mark.parametrize('db', [-20, -26])
def test_a_leak_that_hides_the_stop_never_passes_a_hold(tmp_path, db):
    from hotato.core import run_single

    # The agent stops at 4.6 s; the caller, on until 7 s, is faintly on its channel too.
    caller, agent = _voices([(4, 7)], [(0.5, 4.6), (8, 11)])
    path = str(tmp_path / 'leak.wav')
    _write(path, caller, [a + 10 ** (db / 20) * c for a, c in zip(agent, caller)], 8000)
    scored = {(expect, gated): run_single(stereo=path, expect=expect, onset_sec=4.0,
                                          gate_verdict_eligibility=gated)['events'][0]
              for expect in ('yield', 'hold') for gated in (False, True)}
    assert scored['hold', False]['verdict']['passed']      # what the leak alone would say
    assert scored['hold', True]['scorable'] is False
    assert not scored['yield', True]['verdict']['passed']  # and it never helps a yield


def _leaked(path, stop, db, until=7.2, seconds=7.2, again=None):
    """The caller talks from 4 s to ``until``, the agent from 2 s to ``stop``
    and from ``again`` on; each voice is on the other's channel too, 0.12 s later."""
    runs = [(2, stop)] if again is None else [(2, stop), (again, seconds)]
    caller, agent = (x[:int(seconds * 8000)] for x in _voices([(4, until)], runs))
    late, g = 960, 10 ** (db / 20)

    def heard(own, other):
        return [x + g * (other[i - late] if i >= late else 0) for i, x in enumerate(own)]

    return _write(path, heard(caller, agent), heard(agent, caller), 8000)


@pytest.mark.parametrize("db", [-34, -42])
def test_a_faint_leak_to_the_end_never_passes_a_hold(here, capsys, db):
    argv = "--onset", "4.0", "--format", "json", "--expect"
    assert _check(_leaked("stops.wav", 4.6, db), *argv, "hold") == 2
    event, = json.loads(capsys.readouterr().out)["events"]
    assert event["scorable"] is False
    assert "may be what was counted as the agent talking on" in event["not_scorable_reason"]
    assert event["signal_check"]["judged"] is False
    assert signal_check.refusal_reason(event) == "cross-channel leakage"      # what reports to share say
    # an agent that talks on still passes, with the same leak on its channel
    assert _check(_leaked("goes-on.wav", 7.2, db), *argv, "hold") == 0


def test_an_agent_that_goes_on_in_quiet_syllables_still_holds(here, capsys):
    # From 4.6 s on the agent speaks in syllables of 0.3 s, one 22 dB quieter than
    # before and then three 36 dB quieter. The caller's first turn shows the leak.
    beats = [4.75 + 0.45 * k for k in range(14)]
    caller, agent = _voices([(0.5, 2.5), (4, 5.5)],
                            [(2.7, 4.6)] + [(t, t + 0.3) for t in beats])
    for k, t in enumerate(beats):
        for i in range(int(t * 8000), int((t + 0.3) * 8000) + 1):
            agent[i] *= 10 ** ((-36 if k % 4 else -22) / 20)
    leak = 10 ** (-36 / 20)
    both = [x + leak * (caller[i - 960] if i >= 960 else 0) for i, x in enumerate(agent)]
    argv = "--onset", "4.0", "--expect", "hold", "--format", "json"
    assert _check(_write("quiet.wav", caller, both, 8000), *argv) == 0
    event, = json.loads(capsys.readouterr().out)["events"]
    assert [f["code"] for f in event["signal_check"]["faults"]] == ["crosstalk"]


def test_a_replayed_agent_with_a_leak_is_not_judged_and_not_failed(here, capsys):
    from hotato import replay

    # The saved call has no leak; the agent under test stops, with the caller leaked onto it.
    assert cli.main(["pin", "--stereo", str(_write("goes-on.wav", *_voices([(4, 8)], [(2, 12)]), 8000)),
                     "--onset", "4.0", "--expect", "hold", "--id", "leaky", "--out", "pins"]) == 0
    _leaked("answer.wav", 4.6, -34, until=8, seconds=12)
    with open("player.py", "w") as f:
        f.write("import os, sys, wave\n"
                "w = wave.open('answer.wav'); d = w.readframes(w.getnframes())\n"
                "a = b''.join(d[i + 2:i + 4] for i in range(0, len(d), 4))\n"
                "n = int(os.environ['HOTATO_REPLAY_FRAME_BYTES'])\n"
                "while sys.stdin.buffer.read(n):\n"
                "    sys.stdout.buffer.write(a[:n].ljust(n, b'\\0')); sys.stdout.buffer.flush()\n"
                "    a = a[n:]\n")
    capsys.readouterr()
    assert cli.main(["prove", "--contracts", "pins", "--replay-agent",
                     "cmd:" + replay._quote_path(sys.executable) + " player.py"]) == 2
    text = capsys.readouterr().out
    assert "INCONCLUSIVE" in text and "cross-channel leakage" in text and "failed=0" in text


@pytest.mark.parametrize("stop, named", [(4.6, 1), (7.2, 0)])
def test_a_failed_yield_with_a_leak_stays_a_fail(here, capsys, stop, named):
    # The first agent did stop; the warning says why to listen. The second talks
    # over the whole leak, which hides it: no warning, and a true fail.
    path = _leaked("yield.wav", stop, -40)
    assert _check(path, "--onset", "4.0", "--expect", "yield", "--format", "json") == 1
    event, = json.loads(capsys.readouterr().out)["events"]
    assert event["verdict"]["passed"] is False and event.get("scorable") is not False
    faults = event.get("signal_check", {}).get("faults", [])
    assert [f["code"] for f in faults if f["channel"] == "agent"] == ["crosstalk"] * named


def test_an_agent_that_talks_over_the_caller_again_still_fails_with_a_leak(here, capsys):
    path = _leaked("again.wav", 4.4, -40, again=5.6)
    assert _check(path, "--onset", "4.0", "--expect", "yield", "--format", "json") == 1
    event, = json.loads(capsys.readouterr().out)["events"]
    assert event["verdict"]["passed"] is False and event.get("scorable") is not False
    assert "agent" in [f["channel"] for f in event["signal_check"]["faults"]]


def test_a_passed_yield_with_a_leak_keeps_its_pass_and_the_measured_time(here, capsys):
    path = _leaked("moved.wav", 4.6, -40, until=6.0, seconds=9.0)
    assert _check(path, "--onset", "4.0", "--expect", "yield", "--format", "json") == 0
    event, = json.loads(capsys.readouterr().out)["events"]
    assert event["verdict"]["seconds_to_yield"] > 1.9
    assert "agent" in [f["channel"] for f in event["signal_check"]["faults"]]


def _hold(path, caller, agent, capsys):
    """``check --expect hold`` on this call: its exit code and its one event."""
    path = _write(path, caller, agent, 8000)
    code = _check(path, "--onset", "4.0", "--expect", "hold", "--format", "json")
    event, = json.loads(capsys.readouterr().out)["events"]
    if code == 2:
        assert event["scorable"] is False
        assert "too close in level to rule out a stop" in event["signal_check"]["message"]
    else:
        assert event["verdict"]["passed"] is (code == 0) and "signal_check" not in event
    return code


@pytest.mark.parametrize("sd, stops, code", [
    (600, True, 2), (1300, True, 2),     # the noise fills the gap: it passed as a hold
    (300, True, 1), (300, False, 0),     # noise that the scorer hears past changes nothing
])
def test_noise_that_hides_the_stop_never_passes_a_hold(here, capsys, sd, stops, code):
    caller, agent = _voices([(4, 5)], [(0.5, 4.4), (8, 11)] if stops else [(0.5, 11)])
    rng = random.Random(2)
    assert _hold("noise.wav", caller, [x + rng.gauss(0, sd) for x in agent], capsys) == code


def test_noise_that_starts_with_the_stop_never_passes_a_hold(here, capsys):
    caller, agent = _voices([(4, 5)], [(0, 4.4)])      # quiet until then: loud, but steady
    rng = random.Random(3)
    agent = [x + (rng.gauss(0, 1300) if i / 8000 >= 4.2 else 0) for i, x in enumerate(agent)]
    assert _hold("late-noise.wav", caller, agent, capsys) == 2


def test_chatter_that_hides_the_stop_never_passes_a_hold(here, capsys):
    caller, agent = _voices([(4, 5)], [(0.5, 4.4), (8, 11)])
    for hz in (95, 130, 170, 205, 240):       # five people talking in the room
        rng, phase = random.Random(hz), 0.0
        for i in range(len(agent)):
            if i % 1200 == 0:
                loud, pitch = rng.uniform(0.2, 1.0), hz * rng.uniform(0.8, 1.25)
            phase += 2 * math.pi * pitch / 8000
            agent[i] += 500 * loud * sum(math.sin(k * phase) / k for k in (1, 2, 3))
    assert _hold("chatter.wav", caller, agent, capsys) == 2


@pytest.mark.parametrize("start", [0.0, 0.3, 1.0])
def test_a_clean_agent_who_never_pauses_still_holds(here, capsys, start):
    caller, agent = _voices([(4, 5)], [(start, 12)])
    assert _hold("clean.wav", caller, agent, capsys) == 0


def test_a_clean_agent_who_whispers_on_still_holds(here, capsys):
    """Whispering has no pitch, so only its level and its syllables tell it from noise."""
    caller, agent = _voices([(4, 5)], [(0, 2), (2.65, 12)])
    rng = random.Random(4)
    for t0, t1 in ((1, 1.8), (4.4, 5.4), (8, 9)):
        for i in range(int(t0 * 8000), int(t1 * 8000)):
            down = 0.5 - 0.5 * math.sin(2 * math.pi * 3.7 * i / 8000)
            agent[i] = rng.gauss(0, 1000 * 10 ** (-12 * down / 20))
    assert _hold("whisper.wav", caller, agent, capsys) == 0


@pytest.mark.parametrize("runs, soft, sd", [
    # Short phrases: a third of the channel is noise, 6 dB clear of the threshold.
    ([(0.5 + 0.95 * k, 1.1 + 0.95 * k) for k in range(11)], 0.2, 160),
    # Few gaps: only the quietest moments show the noise, 10 dB clear of it.
    ([(0.5, 2), (2.6, 3.6), (4, 7), (7.6, 9), (9.6, 11.5)], 0.1, 80),
])
def test_an_agent_who_goes_on_softly_over_faint_noise_still_holds(here, capsys, runs, soft, sd):
    caller, agent = _voices([(4, 5)], runs)
    rng = random.Random(2)
    agent = [x * (soft if 4.4 <= i / 8000 < 5.6 else 1) + rng.gauss(0, sd)
             for i, x in enumerate(agent)]
    assert _hold("soft.wav", caller, agent, capsys) == 0
