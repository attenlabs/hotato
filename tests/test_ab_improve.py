"""``hotato prove --ab`` (hotato.ab) and ``hotato improve`` (hotato.improve)."""

from __future__ import annotations

import importlib.util as _ilu
import json
import os
import subprocess
import sys

import pytest

from hotato import ab, cli, improve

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


def test_ab_buggy_vs_fixed(contracts, tmp_path, capsys):
    rc = cli.main(["ab", "--contracts", contracts,
                   "--agent-a", _agent("buggy"), "--agent-b", _agent("fixed"),
                   "--variants", "4", "--out", str(tmp_path / "o"), "--format", "json"])
    assert rc == 0
    res = json.loads(capsys.readouterr().out)
    assert res["kind"] == "hotato.ab" and res["trials"] == 10
    assert res["a"]["held"] == 0 and res["b"]["held"] == 10
    assert res["verdict"] == "b_better" and res["interval"][0] > 0
    assert (tmp_path / "o" / "ab.json").exists() and (tmp_path / "o" / "ab.md").exists()


def test_ab_same_agent_no_difference_and_fail_on_worse(contracts, tmp_path, capsys):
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
