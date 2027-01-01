"""``hotato.noise_scenes`` and ``--noise``: named, synthesized acoustic scenes
layered on caller variants (docs/REPLAY.md)."""

from __future__ import annotations

import importlib.util as _ilu
import json
import math
import os
import sys
import wave

import pytest

from hotato import cli
from hotato import noise_scenes as N
from hotato import replay as _replay
from hotato import simulate_channel as ch
from hotato import variants as V

_HERE = os.path.dirname(os.path.abspath(__file__))
_spec = _ilu.spec_from_file_location("_tcr", os.path.join(_HERE, "test_contract_replay.py"))
_tcr = _ilu.module_from_spec(_spec)
_spec.loader.exec_module(_tcr)
FAKE_AGENT, _write_stereo = _tcr.FAKE_AGENT, _tcr._write_stereo

RATE = 16000


def _caller(total=6.0):
    n = int(total * RATE)
    return [0.3 * math.sin(2 * math.pi * 220 * i / RATE) if 2.0 <= i / RATE < 4.0 else 0.0
            for i in range(n)]


def _measured_snr(x, y):
    noise = [b - a for a, b in zip(x, y)]
    n_rms = math.sqrt(sum(v * v for v in noise) / len(noise))
    return 20 * math.log10(ch.active_rms(x, RATE) / n_rms)


def test_parse_names_and_errors():
    assert N.parse("babble, tv,babble") == ["babble", "tv"]
    assert N.parse(["wind"]) == ["wind"]
    with pytest.raises(ValueError) as e:
        N.parse("babble,rain")
    for name in N.SCENES:
        assert name in str(e.value)
    with pytest.raises(ValueError):
        N.parse(" , ")


@pytest.mark.parametrize("scene", N.NOISE_SCENES)
def test_scene_deterministic_length_snr_no_clip(scene):
    x = _caller()
    lo, hi = N.SNR_RANGES[scene]
    seen = set()
    for idx in range(4):
        pl = N.plan_scene(scene, 11, idx)
        assert lo <= pl["snr_db"] <= hi
        assert pl == N.plan_scene(scene, 11, idx)
        y = N.apply_scene(x, RATE, pl)
        assert y == N.apply_scene(x, RATE, pl)
        assert len(y) == len(x)
        assert max(abs(v) for v in y) <= 1.0
        assert abs(_measured_snr(x, y) - pl["snr_db"]) < 0.5
        seen.add(pl["scene_seed"])
    assert len(seen) == 4
    assert N.synth(scene, 8000, RATE, 1) != N.synth(scene, 8000, RATE, 2)


def test_loud_caller_is_scaled_not_clipped():
    x = [0.95 * math.sin(2 * math.pi * 220 * i / RATE) for i in range(RATE * 2)]
    y = N.apply_scene(x, RATE, N.plan_scene("babble", 3, 0))
    assert max(abs(v) for v in y) <= 0.99 + 1e-9


def test_scene_spectra():
    def band(sig, lo, hi):
        # energy fraction in [lo, hi] Hz via a DFT of a 1 s slice at a few bins
        seg = sig[RATE:2 * RATE]
        e_all = e_b = 0.0
        for f in range(50, 4000, 50):
            re = sum(v * math.cos(2 * math.pi * f * i / RATE) for i, v in enumerate(seg[::4])
                     ) if False else 0.0
            w = 2 * math.pi * f / RATE
            re = sum(v * math.cos(w * i) for i, v in enumerate(seg[:4000]))
            im = sum(v * math.sin(w * i) for i, v in enumerate(seg[:4000]))
            p = re * re + im * im
            e_all += p
            if lo <= f <= hi:
                e_b += p
        return e_b / e_all
    assert band(N.synth("babble", RATE * 3, RATE, 5), 300, 3400) > 0.8
    assert band(N.synth("wind", RATE * 3, RATE, 5), 50, 600) > 0.9


def test_wind_has_slow_gusts():
    w = N.synth("wind", RATE * 12, RATE, 9)
    win = RATE // 10
    env = [math.sqrt(sum(v * v for v in w[i:i + win]) / win) for i in range(0, len(w) - win, win)]
    assert max(env) > 3 * min(env)


def test_echo_plan_ranges_and_apply_is_noop():
    for i in range(6):
        pl = N.plan_scene("speakerphone_echo", 4, i)
        assert 40 <= pl["delay_ms"] <= 150 and -25 <= pl["atten_db"] <= -12
        assert N.echo_params(pl) == {"delay_ms": pl["delay_ms"], "atten_db": pl["atten_db"]}
        assert N.apply_scene([0.1, 0.2], RATE, pl) == [0.1, 0.2]
    assert N.echo_params(N.plan_scene("tv", 4, 0)) is None


def test_no_noise_plan_and_build_unchanged():
    assert V.plan_variants(8, 7) == V.plan_variants(8, 7, None) == V.plan_variants(8, 7, [])
    assert all("scene" not in s for s in V.plan_variants(8, 7))
    spec = V.plan_variants(5, 7)[4]
    b = V.build_variant(_caller(), RATE, 2.0, spec)
    assert "noise_scene" not in b["applied"] and b["echo"] is None


def test_plan_with_noise_keeps_timing_plan_and_cycles_scenes():
    base = V.plan_variants(6, 7)
    pl = V.plan_variants(6, 7, ["babble", "tv"])
    for a, b in zip(base, pl):
        assert {k: v for k, v in b.items() if k != "scene"} == a
    assert [s["scene"]["scene"] for s in pl] == ["babble", "tv"] * 3
    assert pl == V.plan_variants(6, 7, ["babble", "tv"])


@pytest.mark.parametrize("scene", N.NOISE_SCENES)
def test_build_variant_records_scene_and_keeps_onset(scene):
    spec = V.plan_variants(1, 7, [scene])[0]
    b = V.build_variant(_caller(), RATE, 2.0, spec)
    rec = b["applied"]["noise_scene"]
    assert rec["scene"] == scene and "snr_db" in rec and "scene_seed" not in rec
    plain = V.build_variant(_caller(), RATE, 2.0, V.plan_variants(1, 7)[0])
    assert b["onset_sec"] == plain["onset_sec"]
    assert len(b["samples"]) == len(plain["samples"])
    assert b == V.build_variant(_caller(), RATE, 2.0, spec)


# --- echo in the replay loop --------------------------------------------------

def _tone_caller_wav(tmp_path):
    return _write_stereo(tmp_path / "in.wav", [(4.0, 5.0)], [(0.3, 5.5)])


def test_echo_leaks_agent_audio_into_caller_channel(tmp_path):
    wav = _tone_caller_wav(tmp_path)
    tgt = _replay.parse_target(f"cmd:{sys.executable} {FAKE_AGENT} --buggy")
    kw = dict(contract_id="c/echo", expect="yield", onset_sec=4.0, seed=1)
    plain = _replay.replay_call(wav, tgt, out_wav=str(tmp_path / "p.wav"), **kw)
    echo = {"delay_ms": 100, "atten_db": -20}
    r1 = _replay.replay_call(wav, tgt, out_wav=str(tmp_path / "e1.wav"), echo=echo, **kw)
    r2 = _replay.replay_call(wav, tgt, out_wav=str(tmp_path / "e2.wav"), echo=echo, **kw)
    assert r1["echo"] == {"delay_ms": 100, "atten_db": -20}
    assert r1["caller_pcm_sha256"] == r2["caller_pcm_sha256"] != plain["caller_pcm_sha256"]
    assert r1["agent_pcm_sha256"] == plain["agent_pcm_sha256"]

    def chans(p):
        with wave.open(p) as w:
            import struct
            d = struct.unpack("<%dh" % (w.getnframes() * 2), w.readframes(w.getnframes()))
        return d[0::2], d[1::2]
    c, a = chans(str(tmp_path / "e1.wav"))
    # silent caller stretch 1.0-2.0 s: only the leak is there, 20 dB under the agent
    seg_c, seg_a = c[RATE:2 * RATE], a[RATE:2 * RATE]
    rc = math.sqrt(sum(v * v for v in seg_c) / len(seg_c))
    ra = math.sqrt(sum(v * v for v in seg_a) / len(seg_a))
    assert abs(20 * math.log10(rc / ra) + 20) < 0.5
    # before the agent speaks plus the delay nothing leaks
    assert max(abs(v) for v in c[:int(0.38 * RATE)]) == 0
    # the leak is the agent signal delayed by the delay
    k = int(0.1 * RATE)
    assert all(abs(c[t] - round(a[t - k] * 0.1)) <= 1 for t in range(RATE, RATE + 200))


def test_echo_delay_is_raised_to_one_frame(tmp_path):
    wav = _tone_caller_wav(tmp_path)
    tgt = _replay.parse_target(f"cmd:{sys.executable} {FAKE_AGENT} --buggy")
    r = _replay.replay_call(wav, tgt, out_wav=str(tmp_path / "o.wav"), contract_id="c",
                            expect="yield", onset_sec=4.0, frame_ms=60,
                            echo={"delay_ms": 40, "atten_db": -12})
    assert r["echo"]["delay_ms"] == 60


def test_echo_refused_for_stack_targets_in_variants(tmp_path):
    with pytest.raises(ValueError, match="speakerphone_echo"):
        V.run_variants(str(tmp_path), {"target": {"kind": "livekit"}}, 2,
                       noise=["speakerphone_echo"])


# --- CLI ----------------------------------------------------------------------

@pytest.fixture(scope="module")
def contracts(tmp_path_factory):
    d = tmp_path_factory.mktemp("npin")
    wav = _write_stereo(d / "incident.wav", [(2.0, 4.0)], [(0.3, 5.5)])
    out = d / "contracts"
    assert cli.main(["pin", "--stereo", wav, "--onset", "2.0", "--expect", "yield",
                     "--id", "npin", "--out", str(out), "--max-time-to-yield", "1.5"]) == 0
    return str(out)


def _prove(contracts, out, extra, mode="--fixed", n=4):
    return cli.main(["prove", "--contracts", contracts, "--replay-agent",
                     f"cmd:{sys.executable} {FAKE_AGENT} {mode}", "--variants", str(n),
                     "--out", str(out), "--replay-out", str(out) + "-r", "--format", "json"]
                    + list(extra))


def test_cli_unknown_scene_is_exit_2_with_names(contracts, tmp_path):
    import argparse
    with pytest.raises(SystemExit) as e:
        _prove(contracts, tmp_path / "x", ["--noise", "babble,rain"])
    assert e.value.code == 2
    with pytest.raises(argparse.ArgumentTypeError) as m:  # the message the usage error carries
        N.parse_arg("babble,rain")
    for name in N.SCENES:
        assert name in str(m.value)


def test_cli_noise_needs_variants(contracts, tmp_path):
    with pytest.raises(ValueError, match="--variants"):
        from hotato import prove as _prove_mod
        _prove_mod.run_prove(contracts=contracts, noise=["babble"],
                             replay=_replay.parse_target(f"cmd:{sys.executable} {FAKE_AGENT} --fixed"))


def test_cli_noise_records_scene_per_variant(contracts, tmp_path, monkeypatch):
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1765000000")
    assert _prove(contracts, tmp_path / "a", ["--noise", "babble,tv,wind,speakerphone_echo"],
                  n=4) in (0, 1, 2)
    proof = json.loads((tmp_path / "a" / "proof.json").read_text())
    rows = next(l for l in proof["lanes"] if l["lane"] == "variants")["variants"]
    assert [r["scene"] for r in rows] == ["babble", "tv", "wind", "speakerphone_echo"]
    assert [r["params"]["noise_scene"]["scene"] for r in rows] == [r["scene"] for r in rows]
    assert "snr_db" in rows[0]["params"]["noise_scene"]
    echo = rows[3]["params"]["noise_scene"]
    assert 40 <= echo["delay_ms"] <= 150 and -25 <= echo["atten_db"] <= -12
    assert _prove(contracts, tmp_path / "b", ["--noise", "babble,tv,wind,speakerphone_echo"],
                  n=4) in (0, 1, 2)
    assert (tmp_path / "a" / "proof.json").read_bytes() == (tmp_path / "b" / "proof.json").read_bytes()


def test_no_flag_path_matches_explicit_none(contracts, tmp_path, monkeypatch):
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1765000000")
    assert _prove(contracts, tmp_path / "a", []) == 0
    proof = json.loads((tmp_path / "a" / "proof.json").read_text())
    rows = next(l for l in proof["lanes"] if l["lane"] == "variants")["variants"]
    assert all("scene" not in r and "noise_scene" not in r["params"] for r in rows)
    from hotato import prove as _p
    again = _p.run_prove(contracts=contracts, variants=4, noise=None,
                         replay={**_replay_opts(tmp_path), })
    assert again["lanes"][-1]["variants"][0]["caller_sha256"] == rows[0]["caller_sha256"]


def _replay_opts(tmp_path):
    return {"target": _replay.parse_target(f"cmd:{sys.executable} {FAKE_AGENT} --fixed"),
            "out_dir": str(tmp_path / "again")}


# --- documented ranges, drawn many times ---------------------------------------------
# These pin the numbers the docs state (docs/REPLAY.md), not the module's own tables.

_DOC_SNR = {"babble": (6, 18), "tv": (8, 20), "wind": (5, 18)}


@pytest.mark.parametrize("scene", sorted(_DOC_SNR))
def test_documented_snr_range_is_reached_at_both_ends_and_never_left(scene):
    lo, hi = _DOC_SNR[scene]
    seen = {N.plan_scene(scene, s, i)["snr_db"] for s in range(12) for i in range(40)}
    assert min(seen) == lo and max(seen) == hi
    assert all(isinstance(v, int) for v in seen)


def test_documented_echo_range_is_reached_at_both_ends_and_never_left():
    plans = [N.plan_scene("speakerphone_echo", s, i) for s in range(12) for i in range(40)]
    delays = {p["delay_ms"] for p in plans}
    atten = {p["atten_db"] for p in plans}
    assert min(delays) == 40 and max(delays) == 150 and all(d % 10 == 0 for d in delays)
    assert min(atten) == -25 and max(atten) == -12
    assert all(isinstance(p["delay_ms"], int) and isinstance(p["atten_db"], int) for p in plans)
    assert all(1 <= p["scene_seed"] < 2 ** 31 for p in plans)


def test_the_four_scene_names_and_the_echo_split_are_as_documented():
    assert N.SCENES == ("babble", "tv", "wind", "speakerphone_echo")
    assert N.NOISE_SCENES == ("babble", "tv", "wind") and N.ECHO_SCENE == "speakerphone_echo"
    with pytest.raises(ValueError):
        N.synth("speakerphone_echo", 100, RATE, 1)


def _peak_rate_per_sec(env, rate):
    peaks = sum(1 for i in range(1, len(env) - 1) if env[i - 1] < env[i] >= env[i + 1]
                and env[i] > env[i - 1] + 1e-9)
    return peaks / (len(env) / rate)


def test_babble_uses_five_to_eight_streams_each_modulated_at_three_to_six_hz(monkeypatch):
    import copy
    real = N._syllabic_envelope
    calls, rates = [], []

    def spy(n, rate, r, **kw):
        probe = copy.deepcopy(r)  # same draws, but always talking: the modulation alone
        rates.append(_peak_rate_per_sec(real(n, rate, probe, **{**kw, "always_on": True}), rate))
        calls.append(1)
        return real(n, rate, r, **kw)

    monkeypatch.setattr(N, "_syllabic_envelope", spy)
    counts = set()
    for seed in range(40):
        calls.clear()
        N._babble(8000, 800, __import__("random").Random(seed))
        counts.add(len(calls))
    assert counts == {5, 6, 7, 8}
    # a 10 s probe window per stream would be slow: 800 Hz x 10 s is enough to count peaks
    assert rates and all(2.5 <= f <= 6.5 for f in rates), (min(rates), max(rates))
    assert max(rates) > 5.0 and min(rates) < 3.5  # the whole 3-6 Hz span is used, not one value


def test_wind_gusts_are_slow(monkeypatch):
    rate = 2000
    w = N.synth("wind", rate * 60, rate, 4)
    win = rate // 20
    env = [math.sqrt(sum(v * v for v in w[i:i + win]) / win) for i in range(0, len(w) - win, win)]
    mean = sum(env) / len(env)
    dev = [e - mean for e in env]
    step = 20.0  # envelope samples per second

    def power(f):
        re = sum(d * math.cos(2 * math.pi * f * k / step) for k, d in enumerate(dev))
        im = sum(d * math.sin(2 * math.pi * f * k / step) for k, d in enumerate(dev))
        return re * re + im * im
    slow = sum(power(f / 20.0) for f in range(1, 45))      # 0.05-2.2 Hz
    fast = sum(power(f / 4.0) for f in range(13, 40))      # 3.25-10 Hz
    assert slow > 20 * fast


def test_tv_has_a_tonal_bed_under_modulated_speech_band_noise():
    tv = N.synth("tv", RATE * 4, RATE, 3)
    assert abs(N._rms(tv) - N._rms(N.synth("tv", RATE * 4, RATE, 3))) == 0
    talk_only = N._speech_band(N._modulated_streams(
        RATE * 4, RATE, __import__("random").Random(3), 2, on_range=(1.0, 3.0),
        off_range=(0.1, 0.5), depth=0.7), RATE)
    assert tv != talk_only and len(tv) == len(talk_only)


# --- the scale-down that keeps a loud caller from clipping -------------------------------

def test_a_loud_caller_is_scaled_down_by_exactly_what_it_takes_to_stay_at_099():
    x = [0.98 * math.sin(2 * math.pi * 220 * i / RATE) for i in range(RATE * 2)]
    pl = N.plan_scene("babble", 3, 0)
    mixed = ch.mix_at_snr(x, N.synth("babble", len(x), RATE, pl["scene_seed"]),
                          float(pl["snr_db"]), RATE)
    peak = max(abs(v) for v in mixed)
    assert peak > 0.99  # without the scale-down this would clip
    y = N.apply_scene(x, RATE, pl)
    assert max(abs(v) for v in y) == pytest.approx(0.99, abs=1e-9)
    assert all(abs(a - b * 0.99 / peak) < 1e-9 for a, b in zip(y, mixed))


def test_a_quiet_caller_is_not_touched_by_the_scale_down():
    x = [0.2 * math.sin(2 * math.pi * 220 * i / RATE) for i in range(RATE * 2)]
    pl = N.plan_scene("wind", 3, 1)
    mixed = ch.mix_at_snr(x, N.synth("wind", len(x), RATE, pl["scene_seed"]),
                          float(pl["snr_db"]), RATE)
    assert max(abs(v) for v in mixed) <= 0.99
    assert N.apply_scene(x, RATE, pl) == mixed


# --- which scene goes to which variant ----------------------------------------------------

def test_scene_i_is_the_listed_scene_i_mod_len_with_its_own_plan():
    order = ["wind", "speakerphone_echo", "babble", "tv"]
    plan = V.plan_variants(9, 21, order)
    for i, spec in enumerate(plan):
        assert spec["scene"]["scene"] == order[i % 4]
        assert spec["scene"] == N.plan_scene(order[i % 4], 21, i)
    other = V.plan_variants(9, 22, order)
    assert [s["scene"]["scene_seed"] for s in plan] != [s["scene"]["scene_seed"] for s in other]


def test_run_variants_replays_the_scene_each_variant_was_planned_with(contracts, tmp_path):
    tgt = _replay.parse_target(f"cmd:{sys.executable} {FAKE_AGENT} --fixed")
    res = V.run_variants(contracts, {"target": tgt, "out_dir": str(tmp_path)}, 4,
                         noise=["tv", "wind"])
    assert [r["scene"] for r in res["variants"]] == ["tv", "wind", "tv", "wind"]
    assert [r["params"]["noise_scene"]["scene"] for r in res["variants"]] == ["tv", "wind", "tv", "wind"]


# --- noise and the cap travel through ab, improve, the SDK and MCP -------------------------

def _two_contracts(tmp_path, contracts, *, mono_copies=0):
    import shutil
    d = tmp_path / "suite"
    d.mkdir()
    src = next(p for p in sorted(os.listdir(contracts)) if p.endswith(".hotato"))
    shutil.copytree(os.path.join(contracts, src), d / "a.hotato")
    for k in range(mono_copies):
        shutil.copytree(os.path.join(contracts, src), d / f"m{k}.hotato")
        cj = d / f"m{k}.hotato" / "contract.json"
        doc = json.loads(cj.read_text())
        doc["source"]["recording_type"] = "diarized-mono"
        cj.write_text(json.dumps(doc))
    return str(d)


def test_ab_hands_noise_and_the_cap_to_both_agents_and_the_trials(contracts, tmp_path, monkeypatch):
    from hotato import ab
    seen = []
    monkeypatch.setattr(ab, "collect_trials", lambda c, replay, variants, seed, noise, pinned=None, issues=None, inputs=None:
                        seen.append((replay["max_calls"], variants, list(noise or []))) or {"x/pinned": True})
    agent = f"cmd:{sys.executable} {FAKE_AGENT} --fixed"
    res = ab.run_ab(contracts, agent, agent, variants=2, noise=["babble", "tv"], max_calls=7,
                    out_dir=str(tmp_path / "o"))
    assert seen == [(7, 2, ["babble", "tv"])] * 2
    assert res["noise"] == ["babble", "tv"]
    assert "noise" not in ab.run_ab(contracts, agent, agent, out_dir=str(tmp_path / "p"))


def test_ab_cli_passes_the_flags_through(contracts, tmp_path, monkeypatch, capsys):
    from hotato import ab
    got = {}

    def fake(c, a, b, **kw):
        got.update(kw)
        return {"verdict": "no_difference_detected"}

    monkeypatch.setattr(ab, "run_ab", fake)
    monkeypatch.setattr(ab, "render_md", lambda r: "")
    monkeypatch.setattr(ab, "render_text", lambda r: "")
    assert cli.main(["ab", "--contracts", contracts, "--agent-a", "cmd:x", "--agent-b", "cmd:y",
                     "--variants", "3", "--noise", "wind,tv", "--replay-max-calls", "9",
                     "--replay-allow-remote", "--out", str(tmp_path / "o")]) == 0
    assert got["noise"] == ["wind", "tv"] and got["max_calls"] == 9
    assert got["variants"] == 3 and got["allow_remote"] is True


def test_ab_refuses_noise_without_variants(contracts):
    from hotato import ab
    with pytest.raises(ValueError, match="--variants"):
        ab.run_ab(contracts, "cmd:x", "cmd:y", noise=["tv"])


def test_improve_runs_every_round_with_the_same_noise(contracts, tmp_path, monkeypatch):
    from hotato import ab, improve
    cfg = tmp_path / "cfg.txt"
    cfg.write_text("a\n")
    seen = []
    results = iter([{"x/pinned": False}, {"x/pinned": True}])
    monkeypatch.setattr(ab, "collect_trials", lambda c, replay, variants, seed, noise, pinned=None, issues=None, inputs=None:
                        seen.append((variants, list(noise or []))) or next(results))
    improve.run_improve(contracts, str(cfg), f"cmd:{sys.executable} {FAKE_AGENT} {{config}}",
                        lambda ctx: {"config": "b\n", "rationale": "r"}, rounds=1, variants=2,
                        noise=["wind"], out_dir=str(tmp_path / "o"))
    assert seen == [(2, ["wind"]), (2, ["wind"])]  # the baseline and the candidate
    with pytest.raises(ValueError, match="--variants"):
        improve.run_improve(contracts, str(cfg), "cmd:x {config}", lambda c: None,
                            noise=["wind"], out_dir=str(tmp_path / "p"))


def test_improve_cli_passes_noise_through(contracts, tmp_path, monkeypatch):
    from hotato import improve
    got = {}

    def fake(*a, **kw):
        got.update(kw)
        return {"improved": False}

    monkeypatch.setattr(improve, "run_improve", fake)
    monkeypatch.setattr(improve, "make_proposer", lambda spec: None)
    monkeypatch.setattr(improve, "render_text", lambda r: "")
    assert cli.main(["improve", "--contracts", contracts, "--config", "c", "--agent", "cmd:x {config}",
                     "--variants", "2", "--noise", "tv", "--out", str(tmp_path / "o")]) == 0
    assert got["noise"] == ["tv"] and got["variants"] == 2


def test_prove_cli_passes_noise_and_the_cap_to_the_run(contracts, tmp_path, monkeypatch):
    from hotato import prove
    got = {}

    def fake(**kw):
        got.update(kw)
        raise ValueError("stop here")

    monkeypatch.setattr(prove, "run_prove", fake)
    _prove(contracts, tmp_path / "z", ["--noise", "babble", "--replay-max-calls", "5"], n=2)
    assert got["noise"] == ["babble"] and got["replay"]["max_calls"] == 5 and got["variants"] == 2


def test_sdk_replay_hands_max_calls_to_the_verifier(contracts, tmp_path, monkeypatch):
    from hotato import contract, sdk
    got = {}
    real = contract.verify_contracts
    monkeypatch.setattr(contract, "verify_contracts",
                        lambda path, **kw: got.update(kw["replay"]) or real(path, **kw))
    sdk.replay(contracts, f"cmd:{sys.executable} {FAKE_AGENT} --fixed", max_calls=6,
               out_dir=str(tmp_path / "o"))
    assert got["max_calls"] == 6


def test_sdk_replay_cap_refuses_a_hosted_run_before_any_request(contracts, tmp_path, monkeypatch):
    from hotato import sdk
    suite = _two_contracts(tmp_path, contracts)
    shutil_copy = __import__("shutil").copytree
    shutil_copy(os.path.join(suite, "a.hotato"), os.path.join(suite, "b.hotato"))
    monkeypatch.setenv("VAPI_API_KEY", "k")
    monkeypatch.setenv("HOTATO_VAPI_API_BASE", "http://127.0.0.1:9")  # nothing listens: any request would fail
    with pytest.raises(ValueError, match="would place 2 Vapi calls, more than --replay-max-calls 1"):
        sdk.replay(suite, "vapi:asst-0123456789", max_calls=1, out_dir=str(tmp_path / "o"))


def test_mcp_ab_and_tune_carry_noise_into_the_command(monkeypatch):
    from hotato import commands, mcp_tools
    monkeypatch.setattr(commands, "registered_names",
                        lambda: frozenset({"ab", "improve", "simulate", "persona"}))
    tool = mcp_tools.get_tool("improve")
    ab_argv = mcp_tools.build_argv(tool, {"contracts": "c", "agent_a": "cmd:a", "agent_b": "cmd:b",
                                          "variants": 3, "noise": "babble,tv"})[0]
    assert ab_argv[ab_argv.index("--noise") + 1] == "babble,tv"
    assert ab_argv[ab_argv.index("--variants") + 1] == "3"
    tune_argv = mcp_tools.build_argv(tool, {"mode": "tune", "contracts": "c", "agent": "cmd:a {config}",
                                            "config": "p", "variants": 2, "noise": "wind"})[0]
    assert tune_argv[tune_argv.index("--noise") + 1] == "wind"


# --- the call budget counts only what is replayed --------------------------------------------

def test_a_diarized_mono_contract_is_not_counted_in_the_call_budget(contracts, tmp_path, capsys):
    from hotato import contract, replay_hosted
    suite = _two_contracts(tmp_path, contracts, mono_copies=2)
    bundles = contract.discover_bundles(suite)
    assert len(bundles) == 3 and contract.count_replayable(bundles) == 1
    target = {"kind": "vapi", "paid_calls": True}
    replay = {"target": target, "max_calls": 1}
    replay_hosted.reserve_calls([replay], suite)  # 1 replayable contract: inside a cap of 1
    err = capsys.readouterr().err
    assert "places 1 paid Vapi call (cap 1" in err and replay["calls_reserved"] is True
    # and with variants: 1 contract x (1 + 2) = 3 calls, not 9
    with pytest.raises(ValueError, match="would place 3 Vapi calls, more than --replay-max-calls 2"):
        replay_hosted.reserve_calls([{"target": target, "max_calls": 2}], suite, variants=2)


def test_the_variants_lane_counts_only_replayable_contracts(contracts, tmp_path, monkeypatch, capsys):
    suite = _two_contracts(tmp_path, contracts, mono_copies=1)
    monkeypatch.setenv("VAPI_API_KEY", "k")
    monkeypatch.setenv("HOTATO_VAPI_API_BASE", "http://127.0.0.1:9")
    tgt = _replay.parse_target("vapi:asst-0123456789")
    res = V.run_variants(suite, {"target": tgt, "out_dir": str(tmp_path / "o"), "max_calls": 2}, 2)
    assert "places 2 Vapi calls (cap 2" in capsys.readouterr().err
    assert [s["contract"] for s in res["skipped"]] and len(res["variants"]) == 2


# --- the echo scene is refused wherever it cannot be fed back -------------------------------------

@pytest.mark.parametrize("kind", ["livekit", "pipecat"])
def test_echo_is_refused_for_both_stack_targets_by_the_variants_lane(contracts, tmp_path, kind):
    with pytest.raises(ValueError, match="speakerphone_echo"):
        V.run_variants(contracts, {"target": {"kind": kind, "display": kind}, "out_dir": str(tmp_path)},
                       2, noise=["babble", "speakerphone_echo"])


@pytest.mark.parametrize("kind", ["livekit", "pipecat"])
def test_echo_is_refused_for_both_stack_targets_by_prove(contracts, tmp_path, kind):
    from hotato import prove
    with pytest.raises(ValueError, match="speakerphone_echo"):
        prove.run_prove(contracts=contracts, variants=2, noise=["speakerphone_echo"],
                        replay={"target": {"kind": kind, "display": kind}, "out_dir": str(tmp_path)})


@pytest.mark.parametrize("kind", ["livekit", "pipecat"])
@pytest.mark.parametrize("side", ["a", "b"])
def test_echo_is_refused_for_both_stack_targets_by_ab_on_either_side(contracts, tmp_path,
                                                                      monkeypatch, kind, side):
    from hotato import ab

    def opts(target, out_dir, pace, allow_remote, max_calls=None):
        picked = kind if target == side else "cmd"
        return {"target": {"kind": picked, "display": picked}, "out_dir": out_dir, "max_calls": None}

    monkeypatch.setattr(ab, "_replay_opts", opts)
    monkeypatch.setattr(ab, "collect_trials", lambda *a, **k: pytest.fail("ran before refusing"))
    with pytest.raises(ValueError, match="speakerphone_echo"):
        ab.run_ab(contracts, "a", "b", variants=2, noise=["speakerphone_echo"], out_dir=str(tmp_path))


def test_echo_is_allowed_for_a_cmd_ws_and_hosted_target():
    for kind in ("cmd", "ws", "vapi", "elevenlabs"):
        V.check_noise_target(["speakerphone_echo"], {"kind": kind})
    V.check_noise_target(["babble"], {"kind": "livekit"})
    V.check_noise_target(None, {"kind": "pipecat"})
