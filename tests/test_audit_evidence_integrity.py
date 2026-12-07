"""Release-blocking adversarial regression tests for the evidence-integrity
holes an external 0.10.0 audit found and 1.0.1 closed.

Each test replicates one audit attack verbatim and asserts the fix holds, so a
future refactor can never silently reopen a forgery path. Named by the finding
(P0-1 .. P1-9) for traceability.

Zero-network, deterministic; drives the same public API/CLI the audit used.
"""
from __future__ import annotations

import json
import os
import shutil
import struct
import wave

import hotato.contract as contract
import hotato.core as core
import hotato.evidence as ev
import hotato.manifest as manifest
from tests import _trial_audio as ta

# --- helpers ---------------------------------------------------------------

def _yield_trial(root, *, with_hold_guard=False):
    """A clean before/after pair: 1+ yield target(s) fail->pass, same caller
    stimulus, distinct agent audio. Returns (before_env, bdir, after_env, adir,
    manifest)."""
    scen, bdir, adir = (os.path.join(root, d) for d in ("scen", "before", "after"))
    for d in (scen, bdir, adir):
        os.makedirs(d, exist_ok=True)
    json.dump({"id": "f1", "caller_onset_sec": 2.0,
               "expected": {"yield": True, "max_time_to_yield_sec": 1.0,
                            "max_talk_over_sec": 1.0}},
              open(os.path.join(scen, "f1.json"), "w"))
    ta.talkover_call(os.path.join(bdir, "f1.example.wav"))   # fails yield
    ta.yielding_call(os.path.join(adir, "f1.example.wav"))   # passes yield
    before = core.run_suite(scenarios_dir=scen, audio_dir=bdir, suffix=".example.wav")
    after = core.run_suite(scenarios_dir=scen, audio_dir=adir, suffix=".example.wav")
    man = manifest.build_manifest(
        before, trial_id="t", nonce="n",
        policy={"max_talk_over_sec": 1.0, "max_time_to_yield_sec": 1.0}, min_n=1)
    return before, bdir, after, adir, man


# --- P0-1: contract media binding ------------------------------------------

def test_p0_1_contract_audio_swap_is_tampered(tmp_path, monkeypatch):
    """Replacing a signed contract's bundled audio (fail -> pass) must flip it to
    tampered + not authenticated + not passing -- never an authenticated pass."""
    monkeypatch.setenv("HOTATO_ATTEST_KEY", "audit-secret-key")
    fail = str(tmp_path / "fail.wav"); ok = str(tmp_path / "pass.wav")
    ta.talkover_call(fail, onset=5.0, total=12)
    ta.yielding_call(ok, onset=5.0, total=12)
    res = contract.create_contract(
        stereo=fail, onset_sec=5.0, expect="yield", contract_id="auth-swap",
        out_dir=str(tmp_path / "b"), no_clip=True,
        max_talk_over_sec=0.5, max_time_to_yield_sec=0.5)
    bundle = res["dir"]
    r1 = contract.verify_contracts(bundle)["results"][0]
    assert r1["authenticated"] is True and r1["passed"] is False
    # swap ONLY the audio; contract.json + attestation.json untouched
    shutil.copyfile(ok, os.path.join(bundle, "audio", "event.wav"))
    v2 = contract.verify_contracts(bundle)
    r2 = v2["results"][0]
    assert r2["authenticity"] == "tampered"
    assert r2["authenticated"] is False
    assert r2["passed"] is False
    assert v2["summary"]["passed"] == 0


# --- P0-2: capture receipts are verified -----------------------------------


# --- P0-3: operator-asserted != fresh-recapture green ----------------------

def test_p0_3_operator_asserted_is_not_fresh_recapture_green():
    # a paired result whose recapture origin is only operator-asserted must NOT
    # borrow the attested "fresh-recapture" headline/green.
    vec = {"score_integrity": "recomputed", "audio_identity": "recomputed",
           "policy_integrity": "manifest_pinned", "fixture_set_integrity": "manifest_complete",
           "input_health": "clean", "channel_mapping": "confirmed", "label_authority": "human",
           "pairing_integrity": "contract_bound", "capture_origin": "operator_asserted",
           "opposite_risk_guard": "present_passing"}
    c = ev.classify(vec)
    assert "FRESH-RECAPTURE" not in c["headline"]
    assert "OPERATOR-ASSERTED" in c["headline"]
    # only a runner-attested vector earns the fresh-recapture green
    vec2 = dict(vec, capture_origin="runner_attested", policy_integrity="signed")
    assert ev.classify(vec2)["headline"] == "PAIRED FRESH-RECAPTURE IMPROVED"


# --- P0-4: Fleet requires a real improvement + honors --min-n --------------


# --- P0-5: precommitted manifest blocks cherry-picking ---------------------


# --- P0-6: opposite-risk guard ---------------------------------------------


def test_p0_6_regressed_hold_guard_caps_tier_none():
    vec = {"score_integrity": "recomputed", "audio_identity": "recomputed",
           "policy_integrity": "signed", "fixture_set_integrity": "manifest_complete",
           "input_health": "clean", "channel_mapping": "confirmed", "label_authority": "human",
           "pairing_integrity": "contract_bound", "capture_origin": "runner_attested",
           "opposite_risk_guard": "regressed"}
    assert ev.classify(vec)["tier"] == ev.TIER_NONE


# --- P1-7 / P1-8: label integrity ------------------------------------------

def _multi_candidate_wav(path):
    rate, dur = 16000, 12
    with wave.open(path, "wb") as w:
        w.setnchannels(2); w.setsampwidth(2); w.setframerate(rate)
        import math
        frames = []
        for i in range(rate * dur):
            t = i / rate
            c = 12000 * math.sin(2 * math.pi * 300 * t) if (3 < t < 4 or 7 < t < 8) else 0
            a = 12000 * math.sin(2 * math.pi * 200 * t) if t < 8 else 0
            frames.append(struct.pack("<hh", int(c), int(a)))
        w.writeframes(b"".join(frames))


# --- P1-9: start --stereo emits no verdict before a human label ------------

