"""Permanent adversarial gates for the recompute proof kernel.

Each test is a forgery from the plan's red-team (Mission 1) turned into a
regression gate. They exercise the recompute/manifest/evidence kernel directly
with REAL audio that genuinely scores, so a proof can never again rest on a
hand-written verdict, a re-encoded old call, a dropped fixture, or unrelated
audio reused under the original ids.
"""
import copy
import json

from hotato import core
from hotato import evidence as ev
from hotato import manifest as m
from tests import _trial_audio as ta


def _build_trial(tmp_path):
    """Real before(fail)/after(pass) suite over two fixtures sharing the same
    scripted caller stimulus (only the agent side changes across the fix)."""
    scen = tmp_path / "scen"; bdir = tmp_path / "before"; adir = tmp_path / "after"
    for d in (scen, bdir, adir):
        d.mkdir()
    json.dump({"id": "f1-yield", "caller_onset_sec": 2.0,
               "expected": {"yield": True, "max_time_to_yield_sec": 1.0, "max_talk_over_sec": 1.0}},
              open(scen / "f1-yield.json", "w"))
    json.dump({"id": "f2-hold", "caller_onset_sec": 2.0,
               "expected": {"yield": False, "max_time_to_yield_sec": None, "max_talk_over_sec": None}},
              open(scen / "f2-hold.json", "w"))
    ta.talkover_call(str(bdir / "f1-yield.example.wav"))
    ta.yielded_to_backchannel_call(str(bdir / "f2-hold.example.wav"))
    ta.yielding_call(str(adir / "f1-yield.example.wav"))
    ta.holding_call(str(adir / "f2-hold.example.wav"))
    before = core.run_suite(scenarios_dir=str(scen), audio_dir=str(bdir), suffix=".example.wav")
    after = core.run_suite(scenarios_dir=str(scen), audio_dir=str(adir), suffix=".example.wav")
    json.dump(before, open(bdir / "run.json", "w"))
    json.dump(after, open(adir / "run.json", "w"))
    man = m.build_manifest(before, trial_id="t", nonce="n",
                           policy={"max_talk_over_sec": 1.0, "max_time_to_yield_sec": 1.0}, min_n=1)
    return before, str(bdir), after, str(adir), man


def test_manifest_pins_fixture_universe_and_hash(tmp_path):
    before, bdir, after, adir, man = _build_trial(tmp_path)
    assert m.verify_manifest_hash(man)
    assert len(man["fixtures"]) == 2
    # tampering with the manifest body breaks its hash
    bad = copy.deepcopy(man); bad["policy"]["max_talk_over_sec"] = 99.0
    assert not m.verify_manifest_hash(bad)


def test_evidence_lattice_is_a_minimum_not_an_average():
    """One weak dimension caps the tier; strengths never average it up."""
    strong = {"score_integrity": "recomputed", "audio_identity": "recomputed",
              "policy_integrity": "signed", "fixture_set_integrity": "manifest_complete",
              "input_health": "clean", "channel_mapping": "confirmed", "label_authority": "human",
              "pairing_integrity": "contract_bound", "capture_origin": "runner_attested",
              "opposite_risk_guard": "present_passing"}
    assert ev.evidence_tier(strong) == ev.TIER_ATTESTED
    weak = dict(strong); weak["score_integrity"] = "envelope_only"
    assert ev.evidence_tier(weak) == ev.TIER_ASSERTED   # one weak dim pulls it all the way down
    refuse = dict(strong); refuse["audio_identity"] = "same_pcm"
    assert ev.evidence_tier(refuse) == ev.TIER_NONE


def test_fixture_key_is_collision_free():
    """Minor: an event_id containing the old '::' separator cannot forge
    another fixture's key."""
    a = m.fixture_key({"event_id": "a", "scenario_id": "b::c"})
    b = m.fixture_key({"event_id": "a::b", "scenario_id": "c"})
    assert a != b
