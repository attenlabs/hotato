"""hotato never sounds sure about a call it could not judge.

One rule set, on the bundled demo call (a caller cuts in at 2.00 s and the
agent talks on) with its audio changed in known ways, and on tone calls whose
timing is known by construction:

  * a caller too quiet against the noise, or recorded too quietly, is "not
    judged", in the text, the JSON, the page, the folder report and the exit
    code; one that can still be heard is judged, with the same finding;
  * one cut-in with a comma in it is one incident at its first word;
  * the agent's voice on the caller's channel is taken out before anything is
    counted, is reported, and cannot be pinned; a leak too loud to take out is
    "not judged";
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
import wave

import pytest

from hotato import analyze, autopsy, channels, cli, pincmd, scan, scanfolder, scangate, turn_checks

DATA = os.path.join(os.path.dirname(os.path.abspath(scan.__file__)), "data")
DEMO = os.path.join(DATA, "demo", "failing", "audio",
                    "fd-01-missed-interruption.example.wav")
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


def _call(path, *, caller_db=0.0, noise_db=None, leak_db=None, level_db=0.0):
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

def test_a_caller_lost_in_noise_is_not_judged_anywhere(here, buried, capsys):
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
        "crosstalk", "caller", True)
    assert fault["level_db"] == pytest.approx(db, abs=2.5)
    assert cand["eligible_actions"] == {}


def test_a_call_with_crosstalk_says_so_and_cannot_be_pinned(here, capsys):
    path = _call(here / "leak.wav", leak_db=-26)
    assert _check(path) == 0
    out = capsys.readouterr().out
    assert "WARNING: crosstalk: the agent's voice is also on the caller's channel" in out
    assert "not pinnable: cross-channel leakage" in out
    res, page = autopsy.run_autopsy(path)
    assert "crosstalk" in page
    with pytest.raises(ValueError, match="leakage"):
        pincmd.run_pin(res["id"], from_dir="hotato-output", out_dir="contracts")


def test_crosstalk_too_loud_to_take_out_is_not_judged(tmp_path):
    res, _page = autopsy.run_autopsy(_call(tmp_path / "loud.wav", leak_db=-5))
    assert res["signal_check"]["judged"] is False
    assert [f["code"] for f in res["signal_check"]["faults"]] == ["crosstalk"]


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
