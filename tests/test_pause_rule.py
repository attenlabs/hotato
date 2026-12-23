"""Paused and went on is not a yield (src/hotato/pause.py).

A speaker who pauses for half a second around an "mm-hm" and carries on kept the
floor. The engine reads that silence as a yield. These pin the rule that refuses
it, the cases it must leave alone, and that a contract pinned before the rule
keeps the verdict it was pinned with.
"""

import array
import json
import math
import os
import wave

import pytest

from hotato import attest, capture, contract
from hotato._engine.score import ScoreConfig, score_channels
from hotato.benchmark import measure_fixture
from hotato.core import process_exit_code, run_single, run_suite
from hotato.pause import PAUSE_MAX_SEC, apply_pause_rule
from hotato.scan import ScanConfig

SR = 16000
DUR = 8.0
_REAL = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "corpus", "real")

# The agent talks to 2.6 s, is quiet, then talks on. The caller's "mm-hm" sits
# in the agent's turn and is over before the agent comes back.
MM_HM = [(2.4, 2.75)]


def _agent(*spans):
    return [(0.3, 2.6), *spans]


def _track(spans, freq):
    out = [0.0] * int(DUR * SR)
    for a, b in spans:
        for i in range(int(a * SR), min(int(b * SR), len(out))):
            out[i] = 0.3 * math.sin(2 * math.pi * freq * i / SR)
    return out


def _wav(path, caller, agent):
    c, a = _track(caller, 220.0), _track(agent, 330.0)
    pcm = array.array("h")
    for x, y in zip(c, a):
        pcm.append(int(x * 32767))
        pcm.append(int(y * 32767))
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(pcm.tobytes())
    return str(path)


def _event(tmp_path, caller, agent, **kw):
    env = run_single(stereo=_wav(tmp_path / "call.wav", caller, agent),
                     onset_sec=caller[0][0], **kw)
    return env, env["events"][0]


# --- the pause that is not a yield ------------------------------------------

@pytest.mark.parametrize("length", [0.40, 0.50, 0.65])
def test_a_short_pause_the_agent_talks_on_after_is_a_hold(tmp_path, length):
    env, ev = _event(tmp_path, MM_HM, _agent((2.6 + length, 7.5)), expect="hold")
    assert ev["verdict"]["did_yield"] is False
    assert ev["verdict"]["passed"] is True
    assert ev["verdict"]["seconds_to_yield"] is None
    assert ev["signals"]["barge_in"]["did_yield"] is False
    (pause,) = ev["signals"]["pause"]["paused_and_went_on"]
    assert pause["start_sec"] == pytest.approx(2.6, abs=0.03)
    assert pause["length_sec"] == pytest.approx(length, abs=0.03)
    # the reading it replaces stays in the output
    assert ev["signals"]["pause"]["counted_as_yield"]["did_yield"] is True
    assert "resume" not in ev["signals"]


def test_a_yield_label_fails_and_says_what_the_agent_did(tmp_path):
    _, ev = _event(tmp_path, MM_HM, _agent((3.1, 7.5)), expect="yield")
    assert ev["verdict"]["passed"] is False
    (reason,) = ev["verdict"]["reasons"]
    assert "paused for 0." in reason and "went on talking" in reason


def test_a_real_stop_after_the_pause_is_still_found(tmp_path):
    # Paused at 2.6 s, went on, then stopped for the caller's second attempt.
    caller = [*MM_HM, (4.2, 6.5)]
    _, ev = _event(tmp_path, caller, _agent((3.1, 4.6)), expect="yield")
    assert ev["verdict"]["did_yield"] is True
    assert ev["verdict"]["seconds_to_yield"] == pytest.approx(4.6 - 2.4, abs=0.03)
    # both overlaps count: 0.2 s over the "mm-hm", 0.4 s over the second attempt
    assert ev["verdict"]["talk_over_sec"] == pytest.approx(0.6, abs=0.06)
    assert len(ev["signals"]["pause"]["paused_and_went_on"]) == 1


# --- the yields it must leave alone -----------------------------------------

@pytest.mark.parametrize("caller, agent", [
    pytest.param(MM_HM, _agent((3.35, 7.5)), id="silence-long-enough-to-end-a-turn"),
    pytest.param(MM_HM, _agent(), id="agent-never-comes-back"),
    pytest.param([(2.4, 6.0)], _agent((3.1, 7.5)), id="agent-comes-back-over-the-caller"),
    pytest.param([(2.4, 2.98), (3.2, 5.0)], _agent((3.1, 7.5)),
                 id="agent-comes-back-between-two-words"),
    pytest.param(MM_HM, _agent((3.0, 3.03)), id="only-a-click-after-the-stop"),
])
def test_a_real_yield_is_untouched(caller, agent):
    c, a = _track(caller, 220.0), _track(agent, 330.0)
    before = score_channels(c, a, SR, caller_onset_sec=2.4)
    assert before.did_yield is True
    after, block = apply_pause_rule(before, c, a, SR, caller_onset_sec=2.4)
    assert after is before and block is None


def test_an_agent_that_had_not_spoken_yet_did_not_pause():
    c, a = _track([(0.1, 0.3)], 220.0), _track([(0.5, 7.0)], 330.0)
    before = score_channels(c, a, SR, caller_onset_sec=0.1)
    assert before.did_yield is True
    assert apply_pause_rule(before, c, a, SR, caller_onset_sec=0.1) == (before, None)


def test_the_limit_is_the_scan_layers_turn_ending_silence():
    assert PAUSE_MAX_SEC == ScanConfig().turn_end_silence_sec


# --- real speech ------------------------------------------------------------

def _real_labels():
    folder = os.path.join(_REAL, "scenarios")
    for name in sorted(os.listdir(folder)):
        with open(os.path.join(folder, name), encoding="utf-8") as fh:
            yield json.load(fh)


@pytest.mark.skipif(not os.path.isdir(os.path.join(_REAL, "audio")),
                    reason="the real recordings are not in the source package")
def test_real_clips_lose_two_false_yields_and_no_real_one():
    counts = {}
    for off in (True, False):
        for label in _real_labels():
            ev = run_single(
                stereo=os.path.join(_REAL, "audio", label["audio"]),
                onset_sec=label["caller_onset_sec"],
                expect="yield" if label["expected"]["yield"] else "hold",
                short_pauses_yield=off)["events"][0]
            key = (label["expected"]["yield"], off)
            counts[key] = counts.get(key, 0) + ev["verdict"]["did_yield"]
    assert counts == {(False, True): 6, (False, False): 4,   # of 7 holds
                      (True, True): 6, (True, False): 6}     # of 6 takes
    # The README states the figure measured here.
    holds = sum(not label["expected"]["yield"] for label in _real_labels())
    with open(os.path.join(_REAL, "..", "..", "README.md"), encoding="utf-8") as fh:
        assert f"{counts[(False, False)]} of {holds} real clips" in fh.read()


# --- callers of the scorer --------------------------------------------------

def test_off_is_the_engines_own_reading(tmp_path):
    path = _wav(tmp_path / "call.wav", MM_HM, _agent((3.1, 7.5)))
    ev = run_single(stereo=path, onset_sec=2.4, expect="hold",
                    short_pauses_yield=True)["events"][0]
    raw = score_channels(_track(MM_HM, 220.0), _track(_agent((3.1, 7.5)), 330.0), SR,
                         caller_onset_sec=2.4, cfg=ScoreConfig())
    assert (ev["verdict"]["did_yield"], ev["verdict"]["seconds_to_yield"],
            ev["verdict"]["talk_over_sec"]) == (
                raw.did_yield, raw.time_to_yield_sec, raw.talk_over_sec)
    assert ev["verdict"]["passed"] is False and "pause" not in ev["signals"]


def test_the_frozen_exit_bit_keeps_the_2_7_reading(tmp_path):
    env, _ = _event(tmp_path, MM_HM, _agent((3.1, 7.5)), expect="hold")
    assert env["summary"]["failed"] == 0 and env["summary"]["regression"] is False
    assert env["exit_code"] == 1       # 2.7 failed this hold
    assert process_exit_code(env) == 0  # the verdict a CI job acts on


def test_a_scored_pull_fails_on_a_yield_that_was_only_a_pause(tmp_path):
    # No onset label here, so the caller's first sound is the onset.
    path = _wav(tmp_path / "call.wav", MM_HM, _agent((3.1, 7.5)))
    res = capture._score_pulled({"pulled": [{"id": "a", "path": path}]}, stack="vapi")
    assert res["recordings"][0]["failed"] == 1
    assert res["exit_code"] == 1


def test_suite_and_benchmark_read_the_same_answer(tmp_path):
    scen, audio = tmp_path / "scenarios", tmp_path / "audio"
    scen.mkdir()
    audio.mkdir()
    sc = {"id": "paused", "category": "should_not_yield", "caller_onset_sec": 2.4,
          "expected": {"yield": False}}
    (scen / "paused.json").write_text(json.dumps(sc), encoding="utf-8")
    path = _wav(audio / "paused.example.wav", MM_HM, _agent((3.1, 7.5)))
    (ev,) = run_suite(scenarios_dir=str(scen), audio_dir=str(audio))["events"]
    assert ev["verdict"]["passed"] is True
    row = measure_fixture(sc, path)
    assert row["confusion_cell"] == "correct_hold"
    assert row["pause"] == ev["signals"]["pause"]


# --- contracts keep the rule they were pinned under -------------------------

def _pin(tmp_path):
    path = _wav(tmp_path / "call.wav", MM_HM, _agent((3.1, 7.5)))
    contract.create_contract(stereo=path, contract_id="mm-hm", expect="hold",
                             onset_sec=2.4, out_dir=str(tmp_path / "contracts"))
    return tmp_path / "contracts" / "mm-hm.hotato"


def _verify(bundle):
    (res,) = contract.verify_contracts(str(bundle.parent))["results"]
    return res


def test_a_new_contract_is_pinned_and_verified_under_the_rule(tmp_path):
    bundle = _pin(tmp_path)
    doc = json.loads((bundle / "contract.json").read_text(encoding="utf-8"))
    assert doc["scorer"]["config_marker"] == attest.PAUSE_RULE_SCORER_CONFIG_MARKER
    assert doc["measurement"]["did_yield"] is False
    res = _verify(bundle)
    assert res["passed"] is True and res["measurement"]["did_yield"] is False


@pytest.mark.parametrize("scorer", [
    {"package_version": "2.10.0", "config_marker": "default-score-config"}, None])
def test_an_older_contract_keeps_its_verdict(tmp_path, scorer):
    bundle = _pin(tmp_path)
    doc = json.loads((bundle / "contract.json").read_text(encoding="utf-8"))
    del doc["scorer"], doc["attestation"]
    if scorer:
        doc["scorer"] = scorer
        attest.embed_attestation(doc, bundle_dir=str(bundle))
    else:
        (bundle / attest.ATTESTATION_NAME).unlink()
    (bundle / "contract.json").write_text(json.dumps(doc), encoding="utf-8")
    res = _verify(bundle)
    assert res["authenticity"] != "tampered"
    assert res["passed"] is False and res["measurement"]["did_yield"] is True
