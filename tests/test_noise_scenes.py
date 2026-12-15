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
