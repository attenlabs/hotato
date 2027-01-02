"""``hotato prove --ab`` (hotato.ab) and ``hotato improve`` (hotato.improve)."""

from __future__ import annotations

import importlib.util as _ilu
import json
import os
import subprocess
import sys

import pytest

from hotato import ab, ab_handoff, cli, improve, replay

_HERE = os.path.dirname(os.path.abspath(__file__))
_spec = _ilu.spec_from_file_location("_tcr", os.path.join(_HERE, "test_contract_replay.py"))
_tcr = _ilu.module_from_spec(_spec)
_spec.loader.exec_module(_tcr)
FAKE_AGENT, _write_stereo = _tcr.FAKE_AGENT, _tcr._write_stereo
CFG_AGENT = os.path.join(_HERE, "_config_agent.py")


# ---- the statistics (pure) ---------------------------------------------------

def test_wilson_and_newcombe_known_values():
    lo, hi = ab.wilson(8, 10)
    assert round(lo, 3) == 0.490 and round(hi, 3) == 0.943
    d, lo, hi = ab.newcombe_diff(4, 10, 8, 10)
    assert round(d, 2) == 0.4 and lo < 0.4 < hi
    assert -1 <= lo and hi <= 1


def test_mcnemar_exact():
    assert ab.mcnemar_exact(0, 0) == 1.0
    assert ab.mcnemar_exact(0, 5) == pytest.approx(0.0625)
    assert ab.mcnemar_exact(3, 3) == 1.0


def test_compare_trials_verdicts_and_exclusions():
    a = {f"t{i}": False for i in range(12)}
    b = {f"t{i}": True for i in range(12)}
    r = ab.compare_trials(a, b)
    assert r["verdict"] == "b_better" and r["a"]["rate"] == 0.0 and r["b"]["rate"] == 1.0
    assert r["interval"][0] > 0
    assert ab.compare_trials(b, a)["verdict"] == "b_worse"
    same = ab.compare_trials(a, dict(a))
    assert same["verdict"] == "no_difference_detected" and same["difference"] == 0.0
    # too few trials never reach significance
    assert ab.compare_trials({"x": False}, {"x": True})["verdict"] == "no_difference_detected"
    # a trial not scored on one side is left out, and listed
    r = ab.compare_trials({"x": True, "y": None}, {"x": True, "y": True})
    assert r["trials"] == 1 and r["excluded"] == ["y"]
    assert ab.compare_trials({}, {})["verdict"] == "no_trials"
    with pytest.raises(ValueError):
        ab.compare_trials(a, b, confidence=1.0)


# ---- end to end ----------------------------------------------------------------

@pytest.fixture(scope="module")
def contracts(tmp_path_factory):
    d = tmp_path_factory.mktemp("abpin")
    out = d / "contracts"
    for cid in ("ab1", "ab2"):
        wav = _write_stereo(d / f"{cid}.wav", [(2.0, 4.0)], [(0.3, 5.5)])
        assert cli.main(["pin", "--stereo", wav, "--onset", "2.0", "--expect", "yield",
                         "--id", cid, "--out", str(out), "--max-time-to-yield", "1.5"]) == 0
    return str(out)


def _agent(mode):
    return f"cmd:{sys.executable} {FAKE_AGENT} --{mode}"


@pytest.fixture(scope="module")
def judged_contracts(tmp_path_factory):
    # For a rate comparison every variant must be judgeable. Use the demo
    # interruption rather than two equal-level tones. Leave headroom so the
    # added line noise alone does not trip the fake agent's RMS trigger.
    from importlib import resources

    from hotato._engine.audio import read_wav, write_wav
    d = tmp_path_factory.mktemp("abvoice")
    audio = read_wav(str(resources.files("hotato").joinpath(
        "data/demo/failing/audio/fd-01-missed-interruption.example.wav")))
    wav = str(d / "voice.wav")
    write_wav(wav, audio.sample_rate, [[0.3 * x for x in audio.get(0)], audio.get(1)])
    for cid in ("ab1", "ab2"):
        assert cli.main(["pin", "--stereo", wav, "--onset", "2.0", "--expect", "yield",
                         "--id", cid, "--out", str(d), "--max-time-to-yield", "1.5"]) == 0
    return str(d)


@pytest.mark.parametrize("a,b,n,code,verdict", [("buggy", "fixed", 4, 0, "b_better"),
                                                 ("fixed", "buggy", 5, 1, "b_worse")])
def test_ab_clear_winner_despite_unjudged_variants(contracts, tmp_path, capsys, a, b, n, code, verdict):
    # The equal-level tones lose a few pairs to crosstalk or an inaudible onset.
    # Every judged pair agrees, so the missing ones cannot change the answer.
    args = ["ab", "--contracts", contracts, "--agent-a", _agent(a), "--agent-b", _agent(b),
            "--variants", str(n), "--out", str(tmp_path), "--format", "json"]
    assert cli.main(args + ["--fail-on-worse"]) == code
    result = json.loads(capsys.readouterr().out)
    assert result["verdict"] == verdict and result["excluded"] and result["not_judged"]


def test_ab_buggy_vs_fixed(judged_contracts, tmp_path, capsys):
    contracts = judged_contracts
    rc = cli.main(["ab", "--contracts", contracts,
                   "--agent-a", _agent("buggy"), "--agent-b", _agent("fixed"),
                   "--variants", "4", "--out", str(tmp_path / "o"), "--format", "json"])
    assert rc == 0
    res = json.loads(capsys.readouterr().out)
    assert res["kind"] == "hotato.ab" and res["trials"] == 10
    assert res["a"]["held"] == 0 and res["b"]["held"] == 10
    assert res["verdict"] == "b_better" and res["interval"][0] > 0
    assert (tmp_path / "o" / "ab.json").exists() and (tmp_path / "o" / "ab.md").exists()


@pytest.mark.parametrize("kind,first", [("vapi", None), ("elevenlabs", None), ("cmd", False), ("ws", False)])
def test_a_failed_variant_call_is_left_out_of_ab_only_for_a_hosted_agent(monkeypatch, kind, first):
    """A vendor outage says nothing about the agent; a local agent that dies did fail. prove fails on both."""
    from hotato import contract, variants
    failed = dict(contract="c", id="v0", kind="gain", params={}, held=False, replay_failed=True, why=["replay failed: x"])
    rows = [failed, dict(failed, id="v1", held=True, replay_failed=False, why=[]),
            dict(failed, id="v2", replay_failed=False, why=["too slow"])]
    monkeypatch.setattr(contract, "verify_contracts", lambda *a, **k: {"results": []})
    monkeypatch.setattr(variants, "run_variants", lambda *a, **k: {"variants": rows})
    assert ab.collect_trials("x", {"target": {"kind": kind}}, variants=3) == {"c/v0": first, "c/v1": True, "c/v2": False}
    assert [f["id"] for f in variants.summarize({"variants": rows})["failed"]] == ["v0", "v2"]


def test_ab_labels_tell_two_versions_of_one_command_apart(contracts, tmp_path, capsys):
    out = tmp_path / "o"
    rc = cli.main(["ab", "--contracts", contracts,
                   "--agent-a", _agent("buggy"), "--agent-b", _agent("fixed"),
                   "--out", str(out), "--format", "json"])
    assert rc == 0
    res = json.loads(capsys.readouterr().out)
    a, b = res["agent_a"], res["agent_b"]
    assert a != b and a.endswith("--buggy") and b.endswith("--fixed")
    assert a.startswith("cmd:python") and len(a) <= 80
    title = (out / "ab.md").read_text(encoding="utf-8").splitlines()[0]
    assert title == f"# A/B: {a} vs {b}"


# ---- the before/after page ------------------------------------------------------

@pytest.mark.parametrize("variants", [0, 3])
def test_the_interval_is_called_too_sure_only_with_variants(monkeypatch, tmp_path, variants):
    """The variants of one call are not calls of their own."""
    monkeypatch.setattr(ab, "collect_trials", lambda *a, **k: {"c": True, "d": False})
    (tmp_path / "c").mkdir()
    res = ab.run_ab(str(tmp_path / "c"), _agent("buggy"), _agent("fixed"), variants=variants, out_dir=str(tmp_path / "o"))
    for text in (ab.render_text(res), ab.render_md(res), res["note"]):
        assert text.count(ab.VARIANTS_NOTE) == (1 if variants else 0)


def _one_pin(tmp_path):
    wav = _write_stereo(tmp_path / "private-call-name.wav", [(2.0, 4.0)], [(0.3, 5.5)])
    out = tmp_path / "one"
    assert cli.main(["pin", "--stereo", wav, "--onset", "2.0", "--expect", "yield",
                     "--id", "secret-call-id", "--out", str(out), "--max-time-to-yield", "1.5"]) == 0
    return str(out)


def test_ab_handoff_shows_timings_and_nothing_private(tmp_path, capsys):
    pins, page = _one_pin(tmp_path), tmp_path / "sub" / "before-after.html"
    capsys.readouterr()
    rc = cli.main(["ab", "--contracts", pins, "--agent-a", _agent("buggy"), "--agent-b", _agent("fixed"),
                   "--out", str(tmp_path / "o"), "--handoff", str(page)])
    text = capsys.readouterr().out
    assert rc == 0
    assert "pinned call, A: agent did not yield; talk-over 2.00s" in text
    assert "pinned call, B: agent yielded after " in text
    assert "one call is too few to compare pass rates" in text and "no difference" not in text
    pair, = json.loads((tmp_path / "o" / "ab.json").read_text())["pinned"]
    assert pair["same_caller_audio"] is True and pair["a"]["passed"] is False and pair["b"]["passed"] is True
    html = page.read_text(encoding="utf-8")
    assert "Contains no audio" in html and ">FIXED<" in html and "did not stop for the caller" in html
    assert f"{pair['b']['seconds_to_yield']:.2f} s" in html and "2.00 s" in html
    assert "Pinned calls: 1. FIXED 1. One call shows this call only" in html
    assert "One call is too few" in (tmp_path / "o" / "ab.md").read_text(encoding="utf-8")
    for private in ("secret-call-id", "private-call-name", str(tmp_path), "python", "buggy", "cmd:",
                    os.path.basename(FAKE_AGENT)):
        assert private not in html, private


def test_ab_handoff_never_calls_a_crashed_agent_fixed_or_worse(tmp_path, capsys):
    pins, dead = _one_pin(tmp_path), f"cmd:{sys.executable} -c raise(SystemExit(3))"
    for a, b in ((_agent("buggy"), dead), (dead, _agent("fixed"))):
        page = tmp_path / "p.html"
        assert cli.main(["ab", "--contracts", pins, "--agent-a", a, "--agent-b", b,
                         "--out", str(tmp_path / "o"), "--handoff", str(page)]) == 0
        html = page.read_text(encoding="utf-8")
        assert ">NOT SCORABLE<" in html and ">FIXED<" not in html and ">WORSE<" not in html
        assert "SystemExit" not in html and "Pinned calls: 1. NOT SCORABLE 1." in html


def test_ab_handoff_counts_come_from_the_calls_it_shows(contracts, tmp_path, capsys):
    """Two pins, variants on, and one agent that always crashes."""
    page = tmp_path / "p.html"
    args = ["ab", "--contracts", contracts, "--variants", "1", "--out", str(tmp_path / "o"), "--handoff", str(page)]
    assert cli.main(args + ["--agent-a", _agent("buggy"), "--agent-b", _agent("fixed")]) == 0
    html = page.read_text(encoding="utf-8")
    assert "Pinned calls: 2. FIXED 2." in html and "One call" not in html
    assert "Pinned call 1:" in html and "Pinned call 2:" in html
    assert "this page shows the pinned calls only" in html
    assert "pinned call, A:" not in capsys.readouterr().out
    dead = f"cmd:{sys.executable} -c raise(SystemExit(3))"
    assert cli.main(args + ["--agent-a", dead, "--agent-b", _agent("fixed")]) == 0
    html = page.read_text(encoding="utf-8")
    assert "Pinned calls: 2. NOT SCORABLE 2." in html and "passed" not in html and "SHA-256" not in html


def test_ab_and_its_page_agree_on_an_altered_pin(tmp_path, capsys):
    pins, page = _one_pin(tmp_path), tmp_path / "p.html"
    f, = (os.path.join(d, "contract.json") for d, _, names in os.walk(pins) if "contract.json" in names)
    doc = json.loads(open(f, encoding="utf-8").read())
    doc["policy"]["pass_conditions"]["max_time_to_yield_sec"] = 9.0
    with open(f, "w", encoding="utf-8") as fh:
        json.dump(doc, fh)
    capsys.readouterr()
    assert cli.main(["ab", "--contracts", pins, "--agent-a", _agent("buggy"), "--agent-b", _agent("fixed"),
                     "--out", str(tmp_path / "o"), "--handoff", str(page), "--format", "json"]) == 0
    res = json.loads(capsys.readouterr().out)
    assert [t["b"] for t in res["trial_results"]] == [True], "the pass rate keeps its released rule"
    assert res["pinned"][0]["b"]["passed"] is None
    html = page.read_text(encoding="utf-8")
    assert "NOT SCORABLE 1" in html and "After: no result, the pin was altered." in html
    said = ("looks at timing only. Pinned calls it counts as held although a usable result is missing "
            "or another saved check failed: 1 for B.")
    assert said in ab.render_text(res) and said in ab.render_md(res)


def test_ab_leaves_out_a_call_whose_pin_changed_between_the_two_runs(tmp_path, monkeypatch, capsys):
    pins, real, runs = _one_pin(tmp_path), ab.collect_trials, []
    f, = (os.path.join(d, "contract.json") for d, _, names in os.walk(pins) if "contract.json" in names)

    def edit_after_the_first(*args, **kw):
        out = real(*args, **kw)
        if not runs:
            doc = json.loads(open(f, encoding="utf-8").read())
            doc["policy"]["pass_conditions"]["max_time_to_yield_sec"] = 9.0
            with open(f, "w", encoding="utf-8") as fh:
                json.dump(doc, fh)
        runs.append(dict(out))
        return out

    monkeypatch.setattr(ab, "collect_trials", edit_after_the_first)
    capsys.readouterr()
    assert cli.main(["ab", "--contracts", pins, "--agent-a", _agent("buggy"), "--agent-b", _agent("fixed"),
                     "--out", str(tmp_path / "o"), "--format", "json"]) == 2
    res = json.loads(capsys.readouterr().out)
    assert [list(r.values()) for r in runs] == [[False], [True]]
    assert res["verdict"] == "no_trials" and [(t["a"], t["b"]) for t in res["trial_results"]] == [(None, None)]
    assert "pair: the pin was altered between the two runs" in res["not_judged"]


def test_ab_says_nothing_about_timing_when_the_pass_rate_and_the_page_agree():
    held, not_held = {**_side(True), "held": True}, {**_side(False), "held": False}
    unscored = {**_side(None), "held": None}
    assert ab._timing_only(_result(not_held, held)) == []
    failed_check = {**_side(False, checks="fail"), "held": True}
    line, = ab._timing_only(_result(failed_check, failed_check))
    assert line.endswith("another saved check failed: 1 for A and 1 for B.")
    # B was refused, so the page calls this NOT SCORABLE while the rate still counts A as held.
    refused = {**_side(None), "held": False}
    line, = ab._timing_only(_result(held, refused))
    assert line.endswith(": 1 for A.")
    # A call left out of the pass rate is not counted by it, whatever its checks said.
    left_out = {**_result(failed_check, unscored), "excluded": ["x/pinned"]}
    assert ab._timing_only(left_out) == []


def test_ab_handoff_says_a_call_could_not_be_scored(monkeypatch):
    row = {"id": "c", "expect": "yield", "passed": False, "scorable": False, "not_scorable_reason": "caller silent",
           "measurement": {"did_yield": None, "seconds_to_yield": None, "talk_over_sec": None}}
    side = ab._measured(row)
    html = ab_handoff.render_html(_result(side, _side(True)))
    assert "Before: no result, the call could not be scored." in html and "caller silent" not in html
    assert ">NOT SCORABLE<" in html
    assert 'class="bar"' not in html, "one measured side has nothing to be compared with"
    assert 'class="bar"' in ab_handoff.render_html(_result(_side(False), _side(True)))


def test_ab_keeps_the_variants_of_two_contracts_with_one_id(monkeypatch):
    from hotato import contract, variants
    row = dict(contract="c", id="v0", held=True)
    monkeypatch.setattr(contract, "verify_contracts", lambda *a, **k: {"results": []})
    monkeypatch.setattr(variants, "run_variants", lambda *a, **k: {"variants": [row, dict(row, held=False)]})
    assert ab.collect_trials("x", {"target": {"kind": "cmd"}}, variants=1) == {"c/v0": True, "c/v0#2": False}


@pytest.mark.parametrize("name", ["page.txt", "folder.html", "a-file/page.html", "x" * 300 + ".html"])
def test_ab_handoff_refuses_a_bad_path_before_any_replay(tmp_path, monkeypatch, name):
    (tmp_path / "folder.html").mkdir()
    (tmp_path / "a-file").write_text("")
    monkeypatch.setattr(ab, "run_ab", lambda *a, **k: pytest.fail("an agent was started"))
    assert cli.main(["ab", "--contracts", str(tmp_path), "--agent-a", _agent("buggy"),
                     "--agent-b", _agent("fixed"), "--handoff", str(tmp_path / name)]) == 2


@pytest.mark.skipif(os.name == "nt" or getattr(os, "geteuid", lambda: 1)() == 0, reason="needs folder permissions")
def test_ab_handoff_refuses_a_folder_it_cannot_write(tmp_path):
    shut = tmp_path / "shut"
    shut.mkdir()
    shut.chmod(0o500)
    for path in (shut / "p.html", shut / "new" / "p.html"):
        with pytest.raises(ValueError, match="cannot write there"):
            ab_handoff.check_path(str(path))
    ab_handoff.check_path(str(tmp_path / "ok" / "p.html"))
    assert list((tmp_path / "ok").iterdir()) == []


def _side(passed, stop=0.2, talk=0.2, checks=None):
    return {"passed": passed, "no_result": None if passed is not None else "the replay failed",
            "other_checks": checks, "did_yield": None if passed is None else stop is not None,
            "seconds_to_yield": stop, "talk_over_sec": talk}


def _result(a, b, **pair):
    return {"trials": 1, "a": {"held": 0}, "b": {"held": 1}, "excluded": [], "variants_per_contract": 0,
            "pinned": [{"trial": "x/pinned", "expect": "yield", "same_caller_audio": True,
                        "a": a, "b": b, **pair}]}


@pytest.mark.parametrize("before,after,status", [
    (False, True, "FIXED"), (False, False, "STILL FAILING"), (True, False, "WORSE"),
    (True, True, "PASSES IN BOTH"), (None, True, "NOT SCORABLE"), (False, None, "NOT SCORABLE")])
def test_ab_handoff_status(before, after, status):
    assert ab_handoff.pair_status(_side(before), _side(after)) == status
    assert f">{status}<" in ab_handoff.render_html(_result(_side(before), _side(after)))


def test_ab_handoff_says_when_another_saved_check_is_what_failed():
    html = ab_handoff.render_html(_result(_side(False, checks="not decided"), _side(False, checks="fail")))
    assert ">STILL FAILING<" in html
    assert "Other checks saved with this call</th><td>NOT DECIDED</td><td>FAIL</td>" in html
    assert "Other checks" not in ab_handoff.render_html(_result(_side(False), _side(True)))


def test_ab_terminal_says_when_another_saved_check_failed():
    lines = ab._pinned_lines(_result(_side(False), _side(False, checks="fail")))
    assert "another check" not in lines[0] and lines[1].endswith("; another check saved with it failed")
    lines = ab._pinned_lines(_result(_side(None), _side(True, checks="not decided")))
    assert lines[0] == "pinned call, A: no result: the replay failed"
    assert lines[1].endswith("; another check saved with it could not be decided")


def test_ab_page_result_cells_and_the_time_limit():
    html = ab_handoff.render_html(_result(_side(False, stop=None, talk=3.0), _side(True)))
    assert "<th>Result</th><td>FAIL</td><td>PASS</td>" in html
    assert "or after 3 seconds if it does not stop" in html


def test_ab_keeps_a_refused_score_as_a_failure_in_the_gate(monkeypatch):
    """A broken new version must not leave the pass rate: --fail-on-worse reads it."""
    from hotato import contract
    row = {"id": "c", "expect": "yield", "passed": False, "scorable": True, "verdict_eligible": False,
           "assertions": None, "measurement": {"did_yield": None, "seconds_to_yield": None, "talk_over_sec": None}}
    monkeypatch.setattr(contract, "verify_contracts", lambda *a, **k: {"results": [row, dict(row, passed=True)]})
    pinned = []
    assert ab.collect_trials("x", {"target": {"kind": "cmd"}}, pinned=pinned) == {
        "c/pinned": False, "c/pinned#2": True}, "two contracts with one id both count"
    monkeypatch.setattr(contract, "verify_contracts", lambda *a, **k: {"results": [row]})
    assert ab.collect_trials("x", {"target": {"kind": "cmd"}}) == {"c/pinned": False}
    assert len(pinned) == 2 and pinned[0]["no_result"] == "the score was refused"
    assert len(ab._pair_pinned(pinned, pinned)) == 2, "two contracts with one id stay two calls"
    assert ab._pair_pinned(pinned, pinned[:1]) == []
    assert [p["held"] for p in pinned] == [False, True]


def test_ab_prints_the_comparison_even_when_the_page_cannot_be_written(contracts, tmp_path, monkeypatch, capsys):
    def full(*a):
        raise ValueError("disk full")
    monkeypatch.setattr(ab_handoff, "write", full)
    assert cli.main(["ab", "--contracts", contracts, "--agent-a", _agent("buggy"), "--agent-b", _agent("fixed"),
                     "--out", str(tmp_path / "o"), "--handoff", str(tmp_path / "p.html")]) == 2
    assert "B held 2 of 2" in capsys.readouterr().out


def test_ab_handoff_refuses_different_caller_audio_and_audio_bytes(tmp_path, monkeypatch):
    heard = [{"trial": "k", "expect": "yield", "caller_pcm_sha256": h, **_side(True)} for h in ("x", "y", "x", None)]
    same = [ab._pair_pinned(heard[:1], [h])[0]["same_caller_audio"] for h in heard]
    assert same == [True, False, True, None]
    with pytest.raises(ValueError, match="no call can be paired"):
        ab_handoff.render_html({**_result(_side(False), _side(True)), "pinned": []})
    res = _result(_side(False), _side(True), same_caller_audio=False)
    with pytest.raises(ValueError, match="same caller audio"):
        ab_handoff.write(res, str(tmp_path / "p.html"), cli._atomic_write_text)
    monkeypatch.setattr(ab_handoff, "render_html", lambda r: '<audio src="data:audio/wav;base64,UklGRg">')
    with pytest.raises(ValueError, match="possible audio"):
        ab_handoff.write(res, str(tmp_path / "p.html"), cli._atomic_write_text)
    assert not (tmp_path / "p.html").exists()


@pytest.mark.parametrize("change", [
    {"scorable": False}, {"verdict_eligible": False}, {"authenticity": "tampered"},
    {"assertions": {"exit_code": 2, "summary": {"deterministic": {"inconclusive": 1}}}}])
def test_a_refused_measurement_is_not_a_result(change):
    row = {"id": "c", "expect": "yield", "passed": True, "scorable": True, "verdict_eligible": True,
           "authenticity": "unsigned", "assertions": None,
           "measurement": {"did_yield": True, "seconds_to_yield": 0.2, "talk_over_sec": 0.2}}
    assert ab._measured(row)["passed"] is True
    for code, undecided, passed, shown in ((1, 0, False, "fail"), (0, 0, True, "pass"), (0, 1, True, "not decided")):
        got = ab._measured({**row, "assertions": {
            "exit_code": code, "summary": {"deterministic": {"inconclusive": undecided}}}})
        assert (got["passed"], got["other_checks"]) == (passed, shown)
    refused = ab._measured({**row, **change})
    assert refused["passed"] is None and refused["did_yield"] is None


def test_prove_names_the_pinned_call_and_its_timing():
    from hotato import prove
    entry = {"lane": "contracts", "measurement": _side(True)}
    assert prove._replay_line(entry) == "Pinned call: agent yielded after 0.20s; talk-over 0.20s"
    entry["measurement"] = _side(False, stop=None, talk=2.0)
    assert prove._replay_line(entry) == "Pinned call: agent did not yield; talk-over 2.00s"


def test_agent_labels():
    def t(*argv):
        return {"kind": "cmd", "argv": list(argv), "display": "cmd:" + os.path.basename(argv[0])}

    def labels(a, b):
        return ab.agent_labels(t(*a), t(*b))

    assert labels(["/usr/bin/python3", "agent.py", "--v1"], ["/usr/bin/python3", "agent.py", "--v2"]) == (
        "cmd:python3 ... --v1", "cmd:python3 ... --v2")
    # a changed value keeps its flag; settings whose names merely contain a word
    # like "tokens" or "keyframes" stay visible
    assert labels(["python", "a.py", "--max-tokens", "256"], ["python", "a.py", "--max-tokens", "512"]) == (
        "cmd:python ... --max-tokens 256", "cmd:python ... --max-tokens 512")
    assert labels(["python", "a.py", "--keyframes", "3"], ["python", "a.py", "--keyframes", "5"])[1].endswith("5")
    # two interpreters with the same name: the directory is what differs
    la, lb = labels(["/opt/a/python", "agent.py"], ["/opt/b/python", "agent.py"])
    assert la == "cmd:python ... /opt/a/python" and lb == "cmd:python ... /opt/b/python"
    # B adds a flag: A is the base
    assert labels(["python", "a.py"], ["python", "a.py", "--fast"]) == ("cmd:python (A)", "cmd:python ... --fast")


def test_agent_labels_never_show_the_value_of_a_shared_option():
    for shared in ("--token=hunter2", "--db-password=hunter2", "-phunter2", "--x=hunter2"):
        targets = [{"kind": "cmd", "display": "cmd:python", "argv": ["python", "a.py", shared, last]}
                   for last in ("one", "two")]
        assert "hunter2" not in "".join(ab.agent_labels(*targets))
    targets = [{"kind": "cmd", "display": "cmd:python", "argv": ["python", "--mode", m]} for m in ("one", "two")]
    assert ab.agent_labels(*targets) == ("cmd:python ... --mode one", "cmd:python ... --mode two")


def test_an_error_about_a_command_never_repeats_its_arguments():
    for spec in ("python bot.py --token=hunter2", "python bot.py --token=hunter2 --url=http://h/x",
                 "cmd:API_KEY=hunter2 python bot.py", "cmd:API_KEY=hunter2/x python bot.py"):
        with pytest.raises(ValueError) as err:
            replay.parse_target(spec)
        assert "hunter2" not in str(err.value) and "cmd:" in str(err.value)
    with pytest.raises(ValueError, match="'http' is not a replay target"):
        replay.parse_target("http://h/x?key=hunter2")
    with pytest.raises(ValueError, match="without a kind such as cmd:"):
        replay.parse_target("C:/agents/bot.exe")
    with pytest.raises(ValueError, match="demo:fixed or demo:buggy"):
        replay.parse_target("demo:other")
    slow = improve.cmd_proposer(f'"{sys.executable}" -c "import time; time.sleep(30)" --token=hunter2', timeout=0.2)
    missing = improve.cmd_proposer("API_KEY=hunter2 python tune.py")
    for propose in (slow, missing):
        with pytest.raises(ValueError, match="the proposer command") as err:
            propose({})
        assert "hunter2" not in str(err.value)


@pytest.mark.parametrize("argv", [["check"], ["scan"], [], ["check", "--format", "json"], ["scan", "--format", "json"]])
def test_an_error_about_a_web_address_never_repeats_its_key(argv, capsys):
    argv = argv[:1] + ["https://user:hunter2@files.example/call.wav?sig=hunter2"] + argv[1:]
    try:
        assert cli.main(argv) == 2
    except SystemExit as exc:
        assert exc.code == 2
    out = "".join(capsys.readouterr())
    assert "hunter2" not in out and "files.example/call.wav" in out


def test_only_addresses_with_a_key_are_shortened():
    from hotato.errors import hide_url_keys

    for url in ("https://h/a?%70age=hunter2", "https://h/a#/hunter2", "https://h/a?;k=hunter2", "wss://u:hunter2@h/a",
                "http://[::1]:80/a?k=hunter2", "http://h/a?k=1 and (https://h/b?k=hunter2)."):
        text = hide_url_keys("'" + url + "' is not a directory")
        assert "hunter2" not in text and text.endswith("is not a directory"), text
    for text in ("why? #1 me@h.example", "calls/a?b#c@d.wav", "ws://host:port/path", "see https://h/a.", "(http://[::1]:80/a)",
                 "Is it https://h/a?"):
        assert hide_url_keys(text) == text


def test_agent_labels_never_show_a_credential():
    def t(*argv):
        return {"kind": "cmd", "argv": list(argv), "display": "cmd:" + os.path.basename(argv[0])}

    s1, s2 = "Q" * 6 + "one", "Q" * 6 + "two"      # fake credentials, made at runtime
    tok = "s" + "k-" + "Q" * 10
    hdr = "Author" + "ization: " + "Bear" + "er "
    url = "htt" + "ps://u:%s@h/x?sig=%s"
    mixed1, mixed2 = "abcdEFGH1234ijklMNOP5678", "zyxwVUTS9876rqpoNMLK5432"
    cases = [
        (["--api-key", tok, "--v1"], ["--api-key", tok, "--v2"]),
        (["-k", s1], ["-k", s2]),
        (["--api-key", s1], ["--api-key=" + s2]),
        (["-H", hdr + s1], ["-H", hdr + s2]),
        (["--pass", s1], ["--pass", s2]),
        (["--url=" + url % (s1, 1)], ["--url=" + url % (s2, 2)]),
        (["MYPASS=" + s1], ["MYPASS=" + s2]),
        (["--opt", "key:" + s1], ["--opt", "key:" + s2]),
        (["--v1", mixed1], ["--v2", mixed2]),
        (["Bear" + "er", s1], ["Bear" + "er", s2]),
        (["PW=" + s1], ["PW=" + s2]),
        (["--api-key", "-" + s1], ["--api-key", "-" + s2]),
        (["--api-key", "--", s1], ["--api-key", "--", s2]),
        (["--data=pass" + "word=" + s1], ["--data=pass" + "word=" + s2]),
    ]
    for a, b in cases:
        la, lb = ab.agent_labels(t("python", "a.py", *a), t("python", "a.py", *b))
        assert "QQQQQQ" not in la + lb and mixed1 not in la and mixed2 not in lb, (la, lb)
        assert la != lb, (la, lb)
    ws = {"kind": "ws", "display": "ws://127.0.0.1:9000/agent"}
    assert ab.agent_labels(ws, ws) == ("ws://127.0.0.1:9000/agent",) * 2


def test_ab_same_agent_no_difference_and_fail_on_worse(judged_contracts, tmp_path, capsys):
    contracts = judged_contracts
    base = ["ab", "--contracts", contracts, "--out", str(tmp_path / "o")]
    assert cli.main(base + ["--agent-a", _agent("fixed"), "--agent-b", _agent("fixed")]) == 0
    assert "no difference detected" in capsys.readouterr().out
    worse = base + ["--agent-a", _agent("fixed"), "--agent-b", _agent("buggy"),
                    "--variants", "5", "--fail-on-worse"]
    assert cli.main(worse) == 1
    assert "B is worse" in capsys.readouterr().out


def test_ab_refuses_bad_input(contracts, tmp_path, capsys):
    assert cli.main(["ab", "--contracts", str(tmp_path / "nope"),
                     "--agent-a", _agent("fixed"), "--agent-b", _agent("fixed")]) == 2
    assert cli.main(["ab", "--contracts", contracts, "--confidence", "2",
                     "--agent-a", _agent("fixed"), "--agent-b", _agent("fixed")]) == 2


def _config_agent():
    return f"cmd:{sys.executable} {CFG_AGENT} {{config}}"


def test_improve_sweep_keeps_the_better_and_writes_a_patch(contracts, tmp_path, capsys):
    cfg = tmp_path / "agent.json"
    cfg.write_text(json.dumps({"mode": "buggy", "voice": "a"}, indent=2) + "\n")
    before = cfg.read_text()
    rc = cli.main(["improve", "--contracts", contracts, "--config", str(cfg),
                   "--agent", _config_agent(), "--proposer", "sweep:mode=late,fixed",
                   "--rounds", "3", "--variants", "2", "--out", str(tmp_path / "o"),
                   "--format", "json"])
    assert rc == 0
    res = json.loads(capsys.readouterr().out)
    assert res["improved"] and res["baseline_rate"] == 0.0 and res["best_rate"] == 1.0
    assert cfg.read_text() == before  # never written
    patch = (tmp_path / "o" / "improve.patch").read_text()
    assert '-  "mode": "buggy"' in patch and '+  "mode": "fixed"' in patch
    assert patch.startswith("--- a/agent.json")
    assert json.loads((tmp_path / "o" / "best-agent.json").read_text())["mode"] == "fixed"
    # the patch applies to the original
    (tmp_path / "w").mkdir()
    (tmp_path / "w" / "agent.json").write_text(before)
    subprocess.run(["patch", "-p1", "-i", str(tmp_path / "o" / "improve.patch")],
                   cwd=tmp_path / "w", check=True, capture_output=True)
    assert json.loads((tmp_path / "w" / "agent.json").read_text())["mode"] == "fixed"


def test_improve_counts_a_candidate_that_dies_as_failed(contracts, tmp_path, monkeypatch):
    """Dropping the trials a candidate crashed on would let a crashing config win."""
    cfg = tmp_path / "agent.json"
    cfg.write_text('{"a": 1}\n', encoding="utf-8")
    runs = iter([{"x/pinned": True, "x/v1": False, "y/pinned": None},
                 {"x/pinned": True, "x/v1": None, "y/pinned": None}])
    monkeypatch.setattr(improve, "_run_suite", lambda *a, **k: next(runs))
    res = improve.run_improve(contracts, str(cfg), "cmd:agent {config}",
                              lambda ctx: {"config": '{"a": 2}\n', "rationale": "r"},
                              rounds=1, out_dir=str(tmp_path / "o"))
    assert res["improved"] is False and res["history"][1]["kept"] is False
    assert res["history"][1]["rate"] == 0.5


def test_improve_compares_each_round_with_the_best_config_so_far(contracts, tmp_path, monkeypatch):
    """A later candidate that dies on a trial an earlier kept one fixed is not an improvement."""
    cfg = tmp_path / "agent.json"
    cfg.write_text('{"a": 0}\n', encoding="utf-8")
    runs = iter([{"p": None, "v1": True, "v2": False},    # your config: dies on p
                 {"p": True, "v1": True, "v2": False},    # round 1: completes p, kept
                 {"p": None, "v1": True, "v2": True}])    # round 2: dies on p again
    texts = iter(['{"a": 1}\n', '{"a": 2}\n'])
    monkeypatch.setattr(improve, "_run_suite", lambda *a, **k: next(runs))
    res = improve.run_improve(contracts, str(cfg), "cmd:agent {config}",
                              lambda ctx: {"config": next(texts), "rationale": "r"},
                              rounds=2, out_dir=str(tmp_path / "o"))
    assert [h["kept"] for h in res["history"]] == [True, True, False]
    assert res["best_rate"] == 0.6667


def test_improve_drops_a_worse_candidate(contracts, tmp_path, capsys):
    cfg = tmp_path / "agent.json"
    cfg.write_text(json.dumps({"mode": "fixed"}) + "\n")
    rc = cli.main(["improve", "--contracts", contracts, "--config", str(cfg),
                   "--agent", _config_agent(), "--proposer", "sweep:mode=buggy",
                   "--out", str(tmp_path / "o"), "--format", "json"])
    res = json.loads(capsys.readouterr().out)
    assert rc == 0 and not res["improved"] and res["patch"] is None
    assert (tmp_path / "o" / "improve.patch").read_text() == ""
    assert [h["kept"] for h in res["history"]] == [True]  # full rate: loop stops at once


def test_improve_cmd_proposer(contracts, tmp_path, capsys):
    prop = tmp_path / "prop.py"
    prop.write_text(
        "import json, sys\n"
        "ctx = json.load(sys.stdin)\n"
        "cfg = json.loads(ctx['config']); cfg['mode'] = 'fixed'\n"
        "print(json.dumps({'config': json.dumps(cfg), 'rationale': 'yield sooner'}))\n")
    cfg = tmp_path / "agent.json"
    cfg.write_text(json.dumps({"mode": "buggy"}))
    rc = cli.main(["improve", "--contracts", contracts, "--config", str(cfg),
                   "--agent", _config_agent(), "--proposer", f"cmd:{sys.executable} {prop}",
                   "--out", str(tmp_path / "o"), "--format", "json"])
    res = json.loads(capsys.readouterr().out)
    assert rc == 0 and res["improved"] and res["history"][1]["rationale"] == "yield sooner"


def test_improve_refuses(contracts, tmp_path):
    cfg = tmp_path / "a.json"
    cfg.write_text("{}")
    common = ["improve", "--contracts", contracts, "--config", str(cfg),
              "--out", str(tmp_path / "o")]
    assert cli.main(common + ["--agent", "ws://127.0.0.1:1", "--proposer", "sweep:a=1"]) == 2
    assert cli.main(common + ["--agent", _config_agent(), "--proposer", "bogus"]) == 2
    assert cli.main(["improve", "--contracts", contracts, "--config", str(tmp_path / "x"),
                     "--agent", _config_agent(), "--proposer", "sweep:a=1"]) == 2


def test_llm_proposer_uses_the_local_model(monkeypatch):
    class Fake:
        def chat_json(self, messages, **kw):
            assert "voice" in messages[0]["content"]
            return {"config": '{"voice": "b"}', "rationale": "try b"}

    from hotato import llm
    monkeypatch.setattr(llm, "client", lambda **kw: Fake())
    out = improve.llm_proposer()({"config": '{"voice": "a"}', "failures": [], "history": []})
    assert out["rationale"] == "try b"


def test_prove_ab_is_the_ab_command(contracts, tmp_path, capsys):
    """`prove --ab` folds into `ab` (the fold lives in retire.py, WP12)."""
    from hotato import retire
    if retire.fold(cli.build_parser(), ["prove", "--ab"]) is None:
        pytest.skip("the prove --ab fold is not in retire.py yet")
    rc = cli.main(["prove", "--ab", "--contracts", contracts,
                   "--agent-a", _agent("fixed"), "--agent-b", _agent("fixed"),
                   "--out", str(tmp_path / "o"), "--format", "json"])
    assert rc == 0 and json.loads(capsys.readouterr().out)["kind"] == "hotato.ab"


def test_runs_are_kept_in_the_results_store(contracts, tmp_path, monkeypatch, capsys):
    from hotato import store
    monkeypatch.setenv("HOTATO_STORE", str(tmp_path / "s.db"))
    cli.main(["ab", "--contracts", contracts, "--agent-a", _agent("fixed"),
              "--agent-b", _agent("fixed"), "--out", str(tmp_path / "o1")])
    cfg = tmp_path / "a.json"
    cfg.write_text(json.dumps({"mode": "buggy"}))
    cli.main(["improve", "--contracts", contracts, "--config", str(cfg),
              "--agent", _config_agent(), "--proposer", "sweep:mode=fixed",
              "--out", str(tmp_path / "o2")])
    cli.main(["release", "compare", "a", "b", "--registry", str(tmp_path / "reg")])
    capsys.readouterr()
    with store.open_store() as db:
        for kind in ("ab", "improve", "release"):
            runs = db.runs(kind=kind)
            assert len(runs) == 1 and runs[0]["status"] == "done"
            res = db.results(run_id=runs[0]["id"])
            assert len(res) == 1 and res[0]["kind"] == kind
            assert res[0]["payload"]["kind"].startswith("hotato.")


def test_a_cmd_proposer_keeps_windows_backslashes(monkeypatch):
    """--proposer cmd: splits like an --agent cmd: target: on Windows a backslash is a path
    separator, not an escape (shlex.split would turn C:\\Py\\python.exe into C:Pypython.exe)."""
    import types

    from hotato import replay

    seen = []

    def run(argv, **k):
        seen.append(argv)
        return types.SimpleNamespace(returncode=0, stdout=json.dumps({"config": "{}"}), stderr="")
    monkeypatch.setattr(improve.subprocess, "run", run)
    monkeypatch.setattr(replay.os, "name", "nt")
    improve.cmd_proposer(r'"C:\Py 3\python.exe" C:\a\prop.py')({"config": "{}"})
    assert seen == [[r"C:\Py 3\python.exe", r"C:\a\prop.py"]]


def test_ab_help_explains_exit_codes(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["ab", "--help"])
    assert exc.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    assert "Without --fail-on-worse, 0 only means the comparison ran" in help_text
    assert "read the verdict" in help_text
    assert "2 = unusable input" in help_text
    assert "unjudged recordings could change the answer" in help_text
    assert "with --fail-on-worse, an agent did not complete its calls" in help_text
