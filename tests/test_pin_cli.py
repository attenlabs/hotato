"""``hotato pin <autopsy-ref>``: the graduation bridge from autopsy to CI.

Pinned here:

  * the persisted autopsy envelope (``autopsy-<id>.json`` next to the HTML)
    is content-addressed and deterministic: byte-identical across runs,
    carries the source path and the incidents with onset/kind/scan_kind,
    and never a cost figure (est. cost is a rendering layer, not a fact);
  * the round trip on a rendered example: autopsy -> pin -> the minted
    contract PASSES ``hotato contract verify`` through the existing verify
    logic (no new minting logic anywhere -- pin delegates to
    ``contract.create_contract``);
  * the kind -> expect mapping (BARGE-IN defaults to yield) and the
    ``--expect hold`` human override;
  * EVERY refusal exits 2 with the reason and leaves no artifact: a
    malformed ref, an unknown id, a rank out of range (and rank 0), a
    missing source recording, a changed source recording (the bytes no
    longer hash to the pinned id), a mono-derived incident (contracts
    require the two-channel deterministic path), a bare apx- ref on a call
    with no critical incidents, and the incident kinds that carry no
    yield/hold decision (DEAD AIR / LATENCY SPIKE / ECHO SUSPECTED);
  * ``--from DIR`` resolves envelopes from a non-default store.
"""

import json
import math
import os
import random
import re
import shutil
import struct
import wave
from importlib import resources

import pytest

from hotato import cli

EXAMPLES = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "examples", "autopsy", "audio",
)


def _example(name: str) -> str:
    return os.path.join(EXAMPLES, name + ".example.wav")


def _bundled(sid: str) -> str:
    return str(
        resources.files("hotato").joinpath("data", "audio", sid + ".example.wav")
    )


def _write_mono_wav(path, active_spans, duration_sec=14.0, sr=16000):
    """A deterministic one-channel WAV (the same shape test_autopsy uses):
    a 220 Hz tone plus seeded noise inside each active span."""
    rng = random.Random(7)
    n = int(duration_sec * sr)
    active = [False] * n
    for a, b in active_spans:
        for i in range(int(a * sr), min(n, int(b * sr))):
            active[i] = True
    frames = []
    for i in range(n):
        if active[i]:
            v = 0.4 * math.sin(2 * math.pi * 220 * i / sr) + 0.1 * rng.uniform(-1, 1)
        else:
            v = 0.0005 * rng.uniform(-1, 1)
        frames.append(int(max(-1.0, min(1.0, v)) * 32767))
    with wave.open(path, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(struct.pack("<%dh" % len(frames), *frames))


def _autopsy(path, capsys):
    """Run autopsy on ``path`` in the current cwd and return the apx id."""
    assert cli._dispatch(["check", str(path)]) == 0
    out = capsys.readouterr().out
    return re.search(r"pin: (apx-[0-9a-f]{12})", out).group(1)


def _no_bundles(out_dir="contracts"):
    """A refused pin leaves no artifact: no bundle dirs under ``out_dir``."""
    if not os.path.isdir(out_dir):
        return True
    return not [n for n in os.listdir(out_dir) if n.endswith(".hotato")]


# --- the persisted envelope ---------------------------------------------------

def test_autopsy_writes_a_deterministic_envelope(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    src = tmp_path / "call.wav"
    shutil.copy(_example("autopsy-01-barge-in-say-do"), src)
    apx = _autopsy(src, capsys)
    env_path = os.path.join("hotato-output", f"autopsy-{apx}.json")
    assert os.path.isfile(env_path)
    env1 = open(env_path, "rb").read()
    apx2 = _autopsy(src, capsys)
    assert apx2 == apx
    assert open(env_path, "rb").read() == env1  # byte-identical across runs
    env = json.loads(env1.decode("utf-8"))
    assert env["kind"] == "autopsy"
    assert env["id"] == apx
    assert "source_path" not in env
    assert json.loads((tmp_path / "hotato-output" / "local" / f"autopsy-{apx}.json").read_text()) == {
        "source_path": str(src)}
    assert env["mode"] == "stereo"
    for inc in env["incidents"]:
        assert inc["scan_kind"]
        assert isinstance(inc["t_sec"], float)


def test_envelope_carries_no_cost_figures_even_under_cost_config(
        tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    cfg = tmp_path / "costs.json"
    cfg.write_text(json.dumps(
        {"currency": "USD", "per_incident": {"barge-in": 2.0}}))
    src = tmp_path / "call.wav"
    shutil.copy(_example("autopsy-01-barge-in-say-do"), src)
    assert cli._dispatch(["check", str(src), "--cost-config", str(cfg)]) == 0
    out = capsys.readouterr().out
    assert "est. cost" in out  # the rendered surface prices it
    apx = re.search(r"pin: (apx-[0-9a-f]{12})", out).group(1)
    env_text = open(os.path.join("hotato-output", f"autopsy-{apx}.json"),
                    encoding="utf-8").read()
    assert '"est_cost"' not in env_text
    assert "$" not in env_text


# --- the round trip: autopsy -> pin -> contract verify PASSES ------------------

def test_pin_round_trip_contract_verify_passes(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    src = tmp_path / "yielding-call.wav"
    # the bundled 06-double-talk: a BARGE-IN warning where the agent yielded
    # (0.91 s, slower than a prompt yield but inside the default bounds), so the
    # pinned yield expectation holds under re-scoring (01-hard-interruption's
    # 0.36 s yield is a clean barge-in and is not listed by the default scan)
    shutil.copy(_bundled("06-double-talk"), src)
    apx = _autopsy(src, capsys)
    assert cli._dispatch(["pin", f"{apx}#1"]) == 0
    out = capsys.readouterr().out
    assert f"hotato pin: {apx}#1 -> Stopped after the caller cut in (barge-in)" in out
    assert "expect: yield (from the incident kind" in out
    assert "created hotato contract:" in out
    m = re.search(r"dir:\s+(\S+\.hotato)", out)
    assert m and os.path.isdir(m.group(1))
    assert "hotato prove --contracts contracts" in out
    # the existing verify logic passes the minted bundle
    assert cli._dispatch(["contract", "verify", "contracts"]) == 0
    verify_out = capsys.readouterr().out
    assert "[RE-SCORED]" in verify_out


def test_bare_ref_pins_the_top_critical_incident(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    src = tmp_path / "barge.wav"
    shutil.copy(_example("autopsy-01-barge-in-say-do"), src)
    apx = _autopsy(src, capsys)
    assert cli._dispatch(["pin", apx, "--format", "json"]) == 0
    result = json.loads(capsys.readouterr().out)
    # #1: the barge-in is the only incident this clip yields. The 1.94 s of
    # trailing silence that used to sit next to it (and above it, since the
    # list is ordered by raw magnitude across kinds) was measured agent-run to
    # agent-run and against the yield hangover rather than the reportable-gap
    # floor; neither survives, so the CRITICAL incident `pin` selects is also
    # the top of the list.
    assert result["pin"]["ref"] == f"{apx}#1"
    assert result["pin"]["incident_kind"] == "BARGE-IN"
    assert result["pin"]["expect"] == "yield"
    assert result["pin"]["expect_source"] == "incident kind"
    assert result["prove"] == "hotato prove --contracts contracts"
    # the bundle exists and carries the candidate-kind provenance (the ref
    # itself is an identifier, redacted unless --include-identifiers)
    cjson = json.loads(open(
        os.path.join(result["dir"], "contract.json"),
        encoding="utf-8").read())
    assert cjson["source"]["candidate_kind"] == "overlap_while_agent_talking"


def test_expect_hold_override_is_the_humans_call(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    src = tmp_path / "call.wav"
    shutil.copy(_bundled("06-double-talk"), src)
    apx = _autopsy(src, capsys)
    assert cli._dispatch(["pin", f"{apx}#1", "--expect", "hold",
                     "--id", "mhm-was-fine-001", "--format", "json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["pin"]["expect"] == "hold"
    assert result["pin"]["expect_source"] == "--expect"
    assert result["id"] == "mhm-was-fine-001"


def test_pin_resolves_from_a_custom_store_with_from(tmp_path, monkeypatch,
                                                    capsys):
    monkeypatch.chdir(tmp_path)
    src = tmp_path / "call.wav"
    shutil.copy(_bundled("06-double-talk"), src)
    apx = _autopsy(src, capsys)
    os.rename("hotato-output", "elsewhere")
    assert cli._dispatch(["pin", f"{apx}#1", "--from", "elsewhere"]) == 0
    capsys.readouterr()


# --- refusals: exit 2, the reason, no artifact ---------------------------------

def test_malformed_ref_is_refused(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert cli._dispatch(["pin", "not-a-ref"]) == 2
    assert "is not an autopsy ref" in capsys.readouterr().err
    assert cli._dispatch(["pin", "apx-cc33f46fad58#0"]) == 2
    assert "ranks start at 1" in capsys.readouterr().err
    assert _no_bundles()


def test_unknown_id_is_refused(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert cli._dispatch(["pin", "apx-000000000000"]) == 2
    err = capsys.readouterr().err
    assert "unknown autopsy id apx-000000000000" in err
    assert "hotato check" in err
    assert _no_bundles()


@pytest.mark.parametrize("ref", ["apx-000000000000#2", "apx-000000000000"])
def test_unknown_id_names_the_same_incident_in_its_command(ref, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert cli._dispatch(["pin", ref]) == 2
    assert f"hotato pin {ref} --from PATH-TO-THAT-FOLDER" in capsys.readouterr().err


def test_rank_out_of_range_is_refused(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    src = tmp_path / "call.wav"
    shutil.copy(_example("autopsy-03-talk-over"), src)
    apx = _autopsy(src, capsys)
    assert cli._dispatch(["pin", f"{apx}#9"]) == 2
    err = capsys.readouterr().err
    assert "out of range" in err
    assert "numbered 1..1" in err
    assert _no_bundles()


def test_missing_source_file_is_refused(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    src = tmp_path / "call.wav"
    shutil.copy(_example("autopsy-03-talk-over"), src)
    apx = _autopsy(src, capsys)
    os.remove(src)
    assert cli._dispatch(["pin", f"{apx}#1"]) == 2
    assert "is not a file on this machine" in capsys.readouterr().err
    assert _no_bundles()


def test_changed_source_file_is_refused(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    src = tmp_path / "call.wav"
    shutil.copy(_example("autopsy-03-talk-over"), src)
    apx = _autopsy(src, capsys)
    with open(src, "ab") as fh:
        fh.write(b"\x00")  # the file on disk is no longer the analyzed bytes
    assert cli._dispatch(["pin", f"{apx}#1"]) == 2
    err = capsys.readouterr().err
    assert "changed since the autopsy" in err
    assert apx in err
    assert _no_bundles()


def test_mono_derived_incident_refuses_to_pin(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    mono = tmp_path / "mono.wav"
    _write_mono_wav(str(mono), [(0.5, 2.0), (8.5, 10.0)])
    apx = _autopsy(mono, capsys)
    assert cli._dispatch(["pin", apx]) == 2
    err = capsys.readouterr().err
    assert "mono" in err
    assert "two-channel deterministic path" in err
    assert _no_bundles()


def test_dead_air_incident_has_no_decision_to_pin(tmp_path, monkeypatch,
                                                  capsys):
    monkeypatch.chdir(tmp_path)
    src = tmp_path / "call.wav"
    shutil.copy(_example("autopsy-02-latency-dead-air"), src)
    apx = _autopsy(src, capsys)
    assert cli._dispatch(["pin", apx]) == 2
    err = capsys.readouterr().err
    assert "DEAD AIR" in err
    assert "different moment" in err
    assert "BARGE-IN or TALK-OVER" in err
    assert _no_bundles()


def test_bare_ref_with_no_critical_incidents_is_refused(
        tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    src = tmp_path / "call.wav"
    # 06-double-talk (yielded after 0.91 s): one WARNING barge-in, zero criticals
    shutil.copy(_bundled("06-double-talk"), src)
    apx = _autopsy(src, capsys)
    assert cli._dispatch(["pin", apx]) == 2
    err = capsys.readouterr().err
    assert "no critical barge-in or talk-over" in err
    assert f"{apx}#1" in err
    assert _no_bundles()


def test_talk_over_pins_and_stays_red_until_fixed(tmp_path, monkeypatch,
                                                  capsys):
    # A critical TALK-OVER pins (exit 0); the minted contract records the
    # measured failure, so it is the red gate the graduation path promises.
    monkeypatch.chdir(tmp_path)
    src = tmp_path / "call.wav"
    shutil.copy(_example("autopsy-03-talk-over"), src)
    apx = _autopsy(src, capsys)
    assert cli._dispatch(["pin", apx, "--format", "json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["pin"]["incident_kind"] == "TALK-OVER"
    assert result["contract"]["measurement"]["passed"] is False
    assert cli._dispatch(["contract", "verify", "contracts"]) == 1
    capsys.readouterr()


def test_pin_does_not_write_the_os_login_into_the_contract(
        tmp_path, monkeypatch, capsys):
    """A contract is committed by teams: without --reviewer it must say
    ``unsigned``, never the unix login; --reviewer still names the person."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("USER", "someones-login")
    monkeypatch.delenv("HOTATO_REVIEWER", raising=False)
    src = tmp_path / "yielding-call.wav"
    shutil.copy(_bundled("06-double-talk"), src)
    apx = _autopsy(src, capsys)
    assert cli._dispatch(["pin", f"{apx}#1"]) == 0
    capsys.readouterr()
    blobs = [open(os.path.join(d, f)).read()
             for d, _, fs in os.walk("contracts") for f in fs
             if f.endswith(".json")]
    assert blobs and not any("someones-login" in b for b in blobs)
    assert any('"reviewer": "unsigned"' in b for b in blobs)
    assert cli._dispatch(["pin", f"{apx}#1", "--reviewer", "Ada", "--force"]) == 0
    capsys.readouterr()
    assert any('"reviewer": "Ada"' in open(os.path.join(d, f)).read()
               for d, _, fs in os.walk("contracts") for f in fs
               if f.endswith(".json"))


# --- yield timing limits: saved, refused when bad, strict boundary -----------

def _pin_json(tmp_path, monkeypatch, capsys, *flags):
    monkeypatch.chdir(tmp_path)
    src = tmp_path / "call.wav"
    shutil.copy(_bundled("06-double-talk"), src)
    apx = _autopsy(src, capsys)
    rc = cli._dispatch(["pin", f"{apx}#1", "--format", "json", *flags])
    return rc


def test_pin_saves_default_and_explicit_limits(tmp_path, monkeypatch, capsys):
    assert _pin_json(tmp_path, monkeypatch, capsys,
                     "--max-talk-over", "0.7") == 0
    pin = json.loads(capsys.readouterr().out)["pin"]
    assert pin["max_talk_over_sec"] == 0.7
    assert pin["max_time_to_yield_sec"] == 1.5


def test_pin_saves_explicit_max_time_to_yield(tmp_path, monkeypatch, capsys):
    assert _pin_json(tmp_path, monkeypatch, capsys, "--max-time-to-yield",
                     "0.8", "--force") == 0
    pin = json.loads(capsys.readouterr().out)["pin"]
    assert pin["max_time_to_yield_sec"] == 0.8
    assert pin["max_talk_over_sec"] == 1.5


@pytest.mark.parametrize("flag", ["--max-time-to-yield", "--max-talk-over"])
@pytest.mark.parametrize("bad", ["0", "-1", "nan"])
def test_pin_refuses_non_positive_limits(tmp_path, monkeypatch, capsys,
                                         flag, bad):
    rc = _pin_json(tmp_path, monkeypatch, capsys, f"{flag}={bad}")
    assert rc != 0
    assert _no_bundles()


@pytest.mark.parametrize("flag", ["--max-time-to-yield", "--max-talk-over"])
def test_pin_refuses_limits_with_expect_hold(tmp_path, monkeypatch, capsys,
                                             flag):
    rc = _pin_json(tmp_path, monkeypatch, capsys, "--expect", "hold",
                   flag, "1.0")
    assert rc != 0
    assert _no_bundles()


def _scored(time_to_yield, talk_over):
    from hotato._engine.score import ScoreResult
    return ScoreResult(caller_onset_sec=1.0, agent_talking_at_onset=True,
                       did_yield=True, time_to_yield_sec=time_to_yield,
                       talk_over_sec=talk_over, hop_sec=0.01)


@pytest.mark.parametrize("measure", ["time_to_yield", "talk_over"])
def test_limit_boundary_at_limit_passes_just_over_fails(measure):
    from hotato._engine.score import evaluate
    limit = 1.5
    exp = {"yield": True, "max_time_to_yield_sec": limit,
           "max_talk_over_sec": limit}

    def verdict(v):
        kw = {"time_to_yield": 0.1, "talk_over": 0.1}
        kw[measure] = v
        return evaluate(_scored(kw["time_to_yield"], kw["talk_over"]), exp)

    assert verdict(limit).passed
    assert not verdict(limit + 0.01).passed


def test_pinning_an_observed_stop_does_not_claim_a_failure(tmp_path, monkeypatch, capsys):
    from tests.test_contract_replay import _write_stereo

    monkeypatch.chdir(tmp_path)
    src = tmp_path / 'call.wav'
    _write_stereo(src, [(2, 4)], [(0.3, 3)])
    apx = _autopsy(src, capsys)
    assert cli.main(['pin', apx + '#1']) == 0
    out = capsys.readouterr().out
    assert 'Stopped after the caller cut in' in out and 'stays red' not in out
    assert 'stored clip within limits: True' in out and 'passed:   True' not in out
    assert cli.main(['pin', apx + '#1', '--brief', '--force']) == 0
    brief = capsys.readouterr().out
    assert 'clip' in brief and 'passes now' not in brief
