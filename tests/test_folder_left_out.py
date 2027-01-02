"""The numbers of a folder describe every call in it, and only calls in the score."""

import json
import os
import shutil

import pytest

from hotato import cli, scanfolder

AUDIO = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "examples", "autopsy", "audio")


@pytest.fixture
def month(tmp_path, monkeypatch):
    """One readable call, and a function that closes a folder. The refusal is
    made by hand, because an administrator can read every folder."""
    monkeypatch.chdir(tmp_path)
    calls = tmp_path / "calls"
    (calls / "night").mkdir(parents=True)
    for path in (calls / "day.wav", calls / "night" / "missed.wav"):
        shutil.copy(os.path.join(AUDIO, "autopsy-01-barge-in-say-do.example.wav"), path)
    scandir, closed = os.scandir, set()

    def deny(path="."):
        if str(path) in closed:
            raise PermissionError(13, "Permission denied", str(path))
        return scandir(path)

    monkeypatch.setattr(os, "scandir", deny)
    return calls, lambda path: closed.add(str(path))


@pytest.mark.parametrize("command", ["check", "scan", "analyze"])
def test_an_unreadable_subfolder_stops_the_run(month, capsys, command):
    calls, close = month
    close(calls / "night")
    assert cli.main([command, str(calls)]) == 2
    out = capsys.readouterr()
    assert repr(str(calls / "night")) in out.err and "Permission denied" in out.err
    assert "100" not in out.out and "clean" not in out.out


@pytest.mark.parametrize("command", ["check", "scan", "analyze"])
def test_an_unreadable_folder_is_not_called_empty(month, capsys, command):
    calls, close = month
    close(calls)
    assert cli.main([command, str(calls)]) == 2
    assert "Permission denied" in capsys.readouterr().err


@pytest.mark.parametrize("name", ["lost+found", ".Trash-1000", ".snapshots",
                                  "System Volume Information", "$RECYCLE.BIN"])
def test_a_system_folder_of_a_drive_is_passed_over(month, capsys, name):
    calls, close = month
    (calls / name).mkdir()
    close(calls / name)
    assert cli.main(["scan", str(calls), "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["counts"]["analyzed"] == 2


def test_the_folder_asked_for_is_never_passed_over(month, capsys):
    calls, close = month
    (calls / "lost+found").mkdir()
    close(calls / "lost+found")
    assert cli.main(["scan", str(calls / "lost+found")]) == 2
    assert "Permission denied" in capsys.readouterr().err


def test_a_folder_that_is_gone_by_now_is_no_fault(month, capsys, monkeypatch):
    calls, _ = month
    (calls / "sync.part").mkdir()
    scandir = os.scandir

    def gone(path="."):
        if str(path) == str(calls / "sync.part") and os.path.isdir(path):
            os.rmdir(path)
        return scandir(path)

    monkeypatch.setattr(os, "scandir", gone)
    assert cli.main(["scan", str(calls), "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["counts"]["analyzed"] == 2


@pytest.mark.parametrize("command", ["check", "scan", "analyze"])
def test_a_linked_subfolder_is_named_once(month, capsys, tmp_path, command):
    calls, _ = month
    (tmp_path / "archive").mkdir()
    shutil.copy(calls / "day.wav", tmp_path / "archive" / "old.wav")
    try:
        (calls / "old").symlink_to(tmp_path / "archive", target_is_directory=True)
    except OSError:
        pytest.skip("links need a right this account lacks")
    assert cli.main([command, str(calls), "--format", "json"]) in (0, 1)
    out = capsys.readouterr()
    assert out.err.count(repr(str(calls / "old"))) == 1
    assert "old.wav" not in out.out
    json.loads(out.out)


def test_which_calls_are_in_the_score():
    in_score = scanfolder._in_score
    assert in_score({"mode": "stereo", "judged": True, "critical": 0})
    assert in_score({"mode": "stereo", "judged": False, "critical": 1})
    assert in_score({"mode": "stereo"})  # stored before "judged" was written
    assert not in_score({"mode": "stereo", "judged": False, "critical": 0})
    assert not in_score({"mode": "mono", "judged": True, "critical": 1})
    assert not in_score({})


def _run(name, faulty, unjudged):
    """A stored run: 20 calls in the score, ``faulty`` of them with a talk-over
    warning, and ``unjudged`` calls outside the score that show one too."""
    clean = {"mode": "stereo", "judged": True, "critical": 0, "kinds": []}
    warned = dict(clean, kinds=["talk-over"])
    calls = ([warned] * faulty + [clean] * (20 - faulty)
             + [dict(warned, judged=False)] * unjudged)
    return {"kind": "scan-summary", "dir_key": "team", "id": name, "policy_sha": "p",
            "recorded_at": "2026-11-30", "counts": {"analyzed": len(calls)},
            "health": {"calls_analyzed": 20}, "calls": calls,
            "categories": [{"kind_key": "talk-over", "kind": "TALK-OVER",
                            "count": faulty + unjudged}]}


@pytest.mark.parametrize("now, before, state", [
    ((1, 15), (1, 0), "RECURRING"),  # the same share: no increase
    ((16, 0), (1, 15), "ELEVATED"),  # a real one is not hidden by the old run
    ((16, 0), (1, 0), "ELEVATED"),
])
def test_an_increase_counts_only_calls_in_the_score(tmp_path, now, before, state):
    (tmp_path / "scan-before.json").write_text(json.dumps(_run("before", *before)))
    prior = scanfolder.load_prior_runs(str(tmp_path), "team", "now")
    alert, = scanfolder.fleet_alerts(_run("now", *now), prior)
    assert alert["state"] == state
