"""``hotato.variants`` + ``prove --variants N``: caller-timing variants built
from a pinned real call, replayed against the agent."""

from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
import sys

import pytest

from hotato import cli
from hotato import prove as _prove
from hotato import replay as _replay
from hotato import variants as V

import importlib.util as _ilu

_HERE = os.path.dirname(os.path.abspath(__file__))
_spec = _ilu.spec_from_file_location("_tcr", os.path.join(_HERE, "test_contract_replay.py"))
_tcr = _ilu.module_from_spec(_spec)
_spec.loader.exec_module(_tcr)
FAKE_AGENT, _write_stereo = _tcr.FAKE_AGENT, _tcr._write_stereo

RATE = 16000


def _caller(onset=2.0, dur=2.0, total=6.0):
    n = int(total * RATE)
    return [0.3 * math.sin(2 * math.pi * 220 * i / RATE)
            if onset <= i / RATE < onset + dur else 0.0 for i in range(n)]


def test_plan_is_pure_and_prefix_stable():
    a, b = V.plan_variants(8, 7), V.plan_variants(8, 7)
    assert a == b
    assert V.plan_variants(5, 7) == a[:5]
    assert [v["kind"] for v in a[:5]] == list(V.KINDS)
    assert V.plan_variants(8, 8) != a
    with pytest.raises(ValueError):
        V.plan_variants(0, 1)


def test_find_turn():
    b0, b1 = V.find_turn(_caller(), RATE, 2.0)
    assert abs(b0 / RATE - 2.0) < 0.03 and abs(b1 / RATE - 4.0) < 0.03
    with pytest.raises(ValueError):
        V.find_turn([0.0] * RATE, RATE, None)


@pytest.mark.parametrize("kind", V.KINDS)
def test_each_kind_changes_the_caller_deterministically(kind):
    x = _caller()
    spec = next(s for s in V.plan_variants(10, 3) if s["kind"] == kind)
    v1, v2 = V.build_variant(x, RATE, 2.0, spec), V.build_variant(x, RATE, 2.0, spec)
    assert v1["pcm"] == v2["pcm"] and v1["onset_sec"] == v2["onset_sec"]
    assert v1["pcm"] != V._ch.to_pcm16(x)
    if kind == "onset_shift":
        d = v1["applied"]["shift_ms"] / 1000
        assert abs(v1["onset_sec"] - (2.0 + d)) < 0.01
        b0, _ = V.find_turn(v1["samples"], RATE, v1["onset_sec"])
        assert abs(b0 / RATE - v1["onset_sec"]) < 0.03
    if kind == "mid_pause":
        assert len(v1["samples"]) > len(x)
    if kind == "turn_shorter":
        assert V.find_turn(v1["samples"], RATE, 2.0)[1] < V.find_turn(x, RATE, 2.0)[1]
    if kind == "turn_longer":
        assert V.find_turn(v1["samples"], RATE, 2.0)[1] > V.find_turn(x, RATE, 2.0)[1]


def test_summarize_is_pure():
    res = {"variants": [
        {"contract": "c", "id": "v01-a", "kind": "a", "held": True, "why": []},
        {"contract": "c", "id": "v02-b", "kind": "b", "held": False, "why": ["x"]}]}
    s = V.summarize(res)
    assert s["headline"] == "held on 1 of 2 scored variants"
    assert s["failed"] == [{"contract": "c", "id": "v02-b", "kind": "b", "why": ["x"]}]
    assert V.summarize(res) == s


def test_not_scorable_is_not_a_failure():
    rows = [{"contract": "c", "id": f"v0{i}-line_noise", "kind": "line_noise",
             "held": True, "why": []} for i in range(1, 8)]
    rows.append({"contract": "c", "id": "v05-line_noise", "kind": "line_noise",
                 "held": False, "scored": False,
                 "why": ["agent not talking at caller onset"]})
    s = V.summarize({"variants": rows})
    assert s["failed"] == [] and s["scored"] == 7
    assert s["headline"] == ("held on 7 of 7 scored variants (1 not scorable: "
                             "v05 line_noise, agent not talking at caller onset)")


@pytest.fixture(scope="module")
def contracts(tmp_path_factory):
    d = tmp_path_factory.mktemp("vpin")
    wav = _write_stereo(d / "incident.wav", [(2.0, 4.0)], [(0.3, 5.5)])
    out = d / "contracts"
    rc = cli.main(["pin", "--stereo", wav, "--onset", "2.0", "--expect", "yield",
                   "--id", "vpin", "--out", str(out), "--max-time-to-yield", "1.5"])
    assert rc == 0
    return str(out)


def _run(contracts, mode, out, n=5, extra=()):
    argv = ["prove", "--contracts", contracts, "--replay-agent",
            f"cmd:{sys.executable} {FAKE_AGENT} {mode}", "--variants", str(n),
            "--out", str(out), "--replay-out", str(out) + "-replay", "--format", "json"]
    return cli.main(argv + list(extra))


def test_fixed_agent_holds_buggy_agent_fails(contracts, tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1765000000")
    assert _run(contracts, "--fixed", tmp_path / "ok", n=4) == 0
    ok = json.loads((tmp_path / "ok" / "proof.json").read_text())
    lane = next(l for l in ok["lanes"] if l["lane"] == "variants")
    assert lane["verdict"] == "pass" and lane["counts"]["held"] == 4
    assert _run(contracts, "--buggy", tmp_path / "bad", n=4) == 1
    bad = json.loads((tmp_path / "bad" / "proof.json").read_text())
    lane = next(l for l in bad["lanes"] if l["lane"] == "variants")
    s = V.summarize(lane)
    assert s["headline"] == "held on 0 of 4 scored variants"
    assert all(f["why"] for f in s["failed"])
    assert "held on 0 of 4 scored variants" in _prove.render_text(bad)


def test_byte_reproducible_and_seeded(contracts, tmp_path, monkeypatch):
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1765000000")
    for name, seed in (("a", "5"), ("b", "5"), ("c", "6")):
        assert _run(contracts, "--fixed", tmp_path / name, n=5,
                      extra=["--variants-seed", seed]) in (0, 1)
    h = lambda n: hashlib.sha256((tmp_path / n / "proof.json").read_bytes()).hexdigest()
    assert h("a") == h("b") != h("c")


def test_variants_needs_replay_agent(contracts, tmp_path):
    with pytest.raises(ValueError):
        _prove.run_prove(contracts=contracts, variants=3)
