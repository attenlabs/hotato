"""``hotato.variants`` + ``prove --variants N``: caller-timing variants built
from a pinned real call, replayed against the agent."""

from __future__ import annotations

import hashlib
import importlib.util as _ilu
import json
import math
import os
import sys

import pytest

from hotato import cli
from hotato import prove as _prove
from hotato import variants as V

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


@pytest.mark.parametrize("n,code", [(4, 0), (5, 2)])
def test_byte_reproducible_and_seeded(contracts, tmp_path, monkeypatch, n, code):
    monkeypatch.setenv("SOURCE_DATE_EPOCH", "1765000000")
    for name, seed in (("a", "5"), ("b", "5"), ("c", "6")):
        # The fifth variant adds noise: this agent stops before the onset.
        assert _run(contracts, "--fixed", tmp_path / name, n=n,
                    extra=["--variants-seed", seed]) == code
        if code == 2:
            doc = json.loads((tmp_path / name / "proof.json").read_text())
            assert doc["overall"] == "inconclusive"
            assert doc["lanes"][-1]["counts"]["not_scorable"] == 1
    def h(n):
        return hashlib.sha256((tmp_path / n / "proof.json").read_bytes()).hexdigest()

    assert h("a") == h("b") != h("c")


def test_variants_needs_replay_agent(contracts, tmp_path):
    with pytest.raises(ValueError):
        _prove.run_prove(contracts=contracts, variants=3)


@pytest.mark.parametrize("dies", [
    "sys.exit('api-key-MARKER')",                                    # at once
    "sys.stdin.buffer.read(640); sys.exit('api-key-MARKER')",        # mid-call
    "print('api-key-MARKER', file=sys.stderr, flush=True); sys.stdin.buffer.read()",  # no answer
])
def test_what_a_failing_agent_prints_stays_out_of_every_file(tmp_path, capsys, monkeypatch, dies):
    from hotato import contract, pr_report
    from hotato import replay as _replay
    from hotato.investigate import demo_recording_path
    real = _replay.replay_call
    monkeypatch.setattr(_replay, "replay_call",
                        lambda *a, **k: real(*a, **{**k, "timeout": 1.0}))
    agent = tmp_path / "agent.py"
    agent.write_text("import sys\n" + dies + "\n", encoding="utf-8")
    pins, out = str(tmp_path / "contracts"), tmp_path / "out"
    out.mkdir()
    contract.create_contract(stereo=demo_recording_path(), contract_id="c", expect="yield",
                             onset_sec=2.0, out_dir=pins)
    target = f"cmd:{sys.executable} {agent} --token arg-MARKER"
    assert cli.main([
        "prove", "--contracts", pins, "--variants", "2", "--replay-agent", target,
        "--replay-out", str(tmp_path / "rec"), "--out", str(out / "proof"),
        "--contracts-result", str(out / "r.json"), "--contracts-junit", str(out / "r.xml"),
        "--step-summary", str(out / "s.md"), "--pr-comment", str(out / "c.md")]) == 1
    printed = capsys.readouterr()
    assert "MARKER" not in printed.out + printed.err
    verify = ["contract", "verify", pins, "--replay", "--agent", target,
              "--replay-out", str(tmp_path / "rec2")]
    assert cli.main([*verify, "--html", str(out / "v.html"),
                     "--junit", str(out / "v.xml"), "--step-summary", str(out / "vs.md"),
                     "--pr-comment", str(out / "vc.md")]) == 1
    files = [f for f in out.rglob("*") if f.is_file()]
    assert len(files) >= 10
    for f in files:
        assert "MARKER" not in f.read_text(encoding="utf-8"), f.name
    assert "replay failed: " in (out / "r.json").read_text(encoding="utf-8")
    # The report in your own terminal still shows it, the JSON result does not.
    assert "api-key-MARKER" in capsys.readouterr().out
    assert cli.main([*verify, "--format", "json"]) == 1
    printed = capsys.readouterr()
    assert "MARKER" not in printed.out + printed.err
    result = contract.verify_contracts(pins, replay={
        "target": _replay.parse_target(target), "out_dir": str(tmp_path / "rec3")})
    assert "MARKER" not in repr(result)
    # A result file of hotato 2.11.1 or older holds it: what reads one leaves it out.
    doc = json.loads(printed.out)
    for r in doc["results"]:
        r["replay"]["error"] = "the agent process died; agent stderr: api-key-MARKER"
        r["not_scorable_reason"] = "replay failed: " + r["replay"]["error"]
    raw = json.dumps(doc)
    spec = _ilu.spec_from_file_location("_gate", os.path.join(_HERE, "..", "ci", "action", "gate.py"))
    gate = _ilu.module_from_spec(spec)
    spec.loader.exec_module(gate)
    kept = gate._without_agent_output(raw)
    assert "MARKER" not in kept and json.loads(kept)["exit_code"] == 1
    assert gate._without_agent_output("not json") == "not json"
    # The sentences of this hotato stay as they are, each one.
    texts = [words for _, words in _replay._PUBLIC_ERRORS]
    texts.append(_replay.public_error("something else")[len("replay failed: "):])
    for words in texts:
        fixed = json.dumps({"results": [{"replay": {"error": words},
                                         "not_scorable_reason": "replay failed: " + words}]})
        assert gate._without_agent_output(fixed) == fixed, words
    # `prove` writes the result itself; annotations and summary are made from it.
    leaf = tmp_path / "contract-verify.json"
    leaf.write_text(raw, encoding="utf-8")
    gate._clean_result_leaf(leaf.name, None, str(tmp_path))
    notes = gate.contract_annotations(json.loads(leaf.read_text(encoding="utf-8")))
    assert notes and "MARKER" not in leaf.read_text(encoding="utf-8") + "".join(notes)
    spec = _ilu.spec_from_file_location("_app_ci", os.path.join(_HERE, "..", "ci", "action", "app_ci.py"))
    app_ci = _ilu.module_from_spec(spec)
    spec.loader.exec_module(app_ci)
    said = app_ci.outcome("pass", json.loads(raw)["results"][0])
    assert said[0] == "error" and said[1].startswith("replay failed: ") and "MARKER" not in said[1]
    (tmp_path / "raw.json").write_text(raw, encoding="utf-8")
    cli.main(["record", "render", str(tmp_path / "raw.json"), "--all", "--out", str(tmp_path / "records")])
    records = [f for f in (tmp_path / "records").rglob("*") if f.is_file()]
    assert len(records) >= 4
    for f in records:
        assert "MARKER" not in f.read_text(encoding="utf-8"), f.name
    assert any("replay failed: " in f.read_text(encoding="utf-8") for f in records)
    old = {"results": [{"id": "c", "scorable": False, "not_scorable_reason":
                        "replay failed: the agent process died; agent stderr: MARKER"}]}
    (unit, *_) = pr_report._contract_units(old)
    assert "MARKER" not in json.dumps(unit) and "agent process stopped early" in json.dumps(unit)
