"""``hotato scan DIR --against PREVIOUS``: the build-vs-build gate.

Per call (matched by file name) and incident kind: worse when the CRITICAL
count rises, else when the worst critical magnitude rises by more than the
tolerance; better the reverse; else same. Warning-only changes are reported
and never fail. Unmatched calls are listed, never failed. Exit 1 only with
--fail-on-worse and a worse call; 2 on unusable input.
"""

import json
import os
import shutil

import pytest

from hotato import cli, scanfolder, scangate

AUDIO = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "examples", "autopsy", "audio",
)
BARGE = os.path.join(AUDIO, "autopsy-01-barge-in-say-do.example.wav")  # critical 1.80s
DEAD = os.path.join(AUDIO, "autopsy-02-latency-dead-air.example.wav")  # critical 5.15s
# a barge-in that is only a WARNING (the agent yielded; overlap under the
# critical bar): the warning-only call. 01-hard-interruption was the pre-precision
# choice; its prompt yield is no longer listed by default, 06-double-talk's is.
WARN = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "src", "hotato", "data", "audio", "06-double-talk.example.wav")


def _folder(root, name, files):
    d = root / name
    d.mkdir()
    for dest, src in files.items():
        shutil.copy(src, d / dest)
    return str(d)


def _envelope(path, calls):
    doc = {"tool": "hotato", "kind": "scan-summary", "schema_version": "1",
           "id": "prev", "directory": "prev", "calls": calls}
    path.write_text(json.dumps(doc))
    return str(path)


def _stats(crit=0, worst=None, warn=0, wworst=None):
    return {"critical": crit, "critical_worst_sec": worst,
            "warning": warn, "warning_worst_sec": wworst}


def _run(args, capsys):
    rc = cli.main(args)
    return rc, capsys.readouterr().out


def test_worse_exits_1_only_with_fail_on_worse(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    a = _folder(tmp_path, "a", {"call.wav": WARN})
    b = _folder(tmp_path, "b", {"call.wav": BARGE})
    rc, out = _run(["scan", b, "--against", a], capsys)
    assert rc == 0
    assert "1 worse, 0 better, 0 same of 1 matched calls" in out
    assert "gate: WORSE" in out and "critical 0 -> 1 (worst 1.80s)" in out
    rc, _ = _run(["scan", b, "--against", a, "--fail-on-worse"], capsys)
    assert rc == 1


def test_better_and_same_exit_0(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    a = _folder(tmp_path, "a", {"call.wav": BARGE})
    b = _folder(tmp_path, "b", {"call.wav": WARN})
    c = _folder(tmp_path, "c", {"call.wav": BARGE})
    rc, out = _run(["scan", b, "--against", a, "--fail-on-worse"], capsys)
    assert rc == 0 and "gate: BETTER" in out
    assert "0 worse, 1 better" in out
    rc, out = _run(["scan", c, "--against", a, "--fail-on-worse"], capsys)
    assert rc == 0 and "gate: SAME" in out and "0 worse, 0 better, 1 same" in out


def test_warning_only_change_never_fails(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    cur = _folder(tmp_path, "cur", {"call.wav": WARN})
    prev = _envelope(tmp_path / "prev.json",
                     [{"source": "call.wav",
                       "kind_stats": {"barge-in": _stats()}}])
    rc, out = _run(["scan", cur, "--against", prev, "--fail-on-worse",
                    "--format", "json"], capsys)
    assert rc == 0
    gate = json.loads(out)["gate"]
    assert gate["result"] == "same"
    assert gate["tally"]["warning_changed"] == 1
    assert gate["calls"][0]["warning_changes"][0]["kind_key"] == "barge-in"


def test_magnitude_rise_beyond_tolerance_is_worse(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    cur = _folder(tmp_path, "cur", {"call.wav": BARGE})   # 1.80 s now
    prev = _envelope(tmp_path / "prev.json",
                     [{"source": "call.wav",
                       "kind_stats": {"barge-in": _stats(1, 1.5)}}])
    rc, _ = _run(["scan", cur, "--against", prev, "--fail-on-worse"], capsys)
    assert rc == 1                      # +0.31 s > 0.15 s default
    rc, _ = _run(["scan", cur, "--against", prev, "--fail-on-worse",
                  "--tolerance", "0.5"], capsys)
    assert rc == 0                      # inside a 0.5 s tolerance
    prev2 = _envelope(tmp_path / "prev2.json",
                      [{"source": "call.wav",
                        "kind_stats": {"barge-in": _stats(1, 2.5)}}])
    rc, out = _run(["scan", cur, "--against", prev2, "--fail-on-worse"], capsys)
    assert rc == 0 and "gate: BETTER" in out   # -0.69 s


def test_unmatched_calls_are_listed_never_failed(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    a = _folder(tmp_path, "a", {"same.wav": BARGE, "old.wav": DEAD})
    b = _folder(tmp_path, "b", {"same.wav": BARGE, "new.wav": DEAD})
    rc, out = _run(["scan", b, "--against", a, "--fail-on-worse",
                    "--format", "json"], capsys)
    assert rc == 0
    gate = json.loads(out)["gate"]
    assert gate["unmatched"] == {"only_in_current": ["new.wav"],
                                 "only_in_previous": ["old.wav"]}
    rc, out = _run(["scan", b, "--against", a], capsys)
    assert "unmatched, only in this run: new.wav" in out
    assert "unmatched, only in the earlier run: old.wav" in out


def test_envelope_from_an_earlier_scan_round_trips(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    a = _folder(tmp_path, "a", {"call.wav": BARGE})
    assert cli.main(["scan", a]) == 0
    capsys.readouterr()
    env = [f for f in os.listdir("hotato-output")
           if f.startswith("scan-") and f.endswith(".json")][0]
    b = _folder(tmp_path, "b", {"call.wav": DEAD})
    rc, out = _run(["scan", b, "--against", os.path.join("hotato-output", env),
                    "--fail-on-worse"], capsys)
    # barge-in critical 1 -> 0 (better), dead-air critical 0 -> 1 (worse)
    assert rc == 1 and "gate: WORSE" in out


def test_gate_output_is_deterministic(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    a = _folder(tmp_path, "a", {"call.wav": WARN})
    b = _folder(tmp_path, "b", {"call.wav": BARGE})
    rc1, o1 = _run(["scan", b, "--against", a, "--format", "json"], capsys)
    rc2, o2 = _run(["scan", b, "--against", a, "--format", "json"], capsys)
    assert (rc1, o1) == (rc2, o2)


@pytest.mark.parametrize("make", ["missing", "not_envelope", "old_envelope",
                                  "no_overlap", "bad_tolerance"])
def test_unusable_input_exits_2(tmp_path, monkeypatch, capsys, make):
    monkeypatch.chdir(tmp_path)
    cur = _folder(tmp_path, "cur", {"call.wav": BARGE})
    extra = []
    if make == "missing":
        against = str(tmp_path / "nope")
    elif make == "not_envelope":
        against = str(tmp_path / "x.json")
        (tmp_path / "x.json").write_text('{"kind": "other"}')
    elif make == "old_envelope":
        against = _envelope(tmp_path / "old.json", [{"source": "call.wav"}])
    elif make == "no_overlap":
        against = _envelope(tmp_path / "o.json",
                            [{"source": "other.wav", "kind_stats": {}}])
    else:
        against = _folder(tmp_path, "a", {"call.wav": BARGE})
        extra = ["--tolerance", "-1"]
    rc, _ = _run(["scan", cur, "--against", against, "--fail-on-worse"] + extra,
                 capsys)
    assert rc == 2


def test_gate_flags_need_against_and_folder_mode(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    cur = _folder(tmp_path, "cur", {"call.wav": BARGE})
    assert cli.main(["scan", cur, "--fail-on-worse"]) == 2
    assert cli.main(["scan", "--stereo", BARGE, "--against", cur]) == 2


def test_judge_unit_rules():
    j = scangate._judge
    p = {"count": 1, "worst_sec": 1.0}
    assert j(p, {"count": 2, "worst_sec": 0.5}, 0.15) == "worse"   # count first
    assert j(p, {"count": 1, "worst_sec": 1.15}, 0.15) == "same"   # edge: not more than
    assert j(p, {"count": 1, "worst_sec": 1.16}, 0.15) == "worse"
    assert j(p, {"count": 0, "worst_sec": None}, 0.15) == "better"
    assert j(p, {"count": 1, "worst_sec": 0.8}, 0.15) == "better"
    # the count decides first: one incident removed is better even if the one left is longer
    assert j({"count": 2, "worst_sec": 1.0}, {"count": 1, "worst_sec": 2.0}, 0.15) == "better"
    # exactly the tolerance is "same" whatever the base (0.65 - 0.5 is 0.15000000000000002 in floats)
    assert j({"count": 1, "worst_sec": 0.5}, {"count": 1, "worst_sec": 0.65}, 0.15) == "same"
    assert j({"count": 1, "worst_sec": 0.65}, {"count": 1, "worst_sec": 0.5}, 0.15) == "same"


def test_without_against_folder_output_is_unchanged(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    a = _folder(tmp_path, "a", {"call.wav": BARGE})
    result, _ = scanfolder.run_scan_folder(a)
    rc, out = _run(["scan", a], capsys)
    assert rc == 0
    assert "build gate" not in out and "gate:" not in out
    rc, out = _run(["scan", a, "--format", "json"], capsys)
    assert "gate" not in json.loads(out)
