"""Four stops an outsider met on 24 December 2026 with only the public page of
2.11.1: each test follows the page, or reads what the program wrote."""
import importlib.util
import json
import os
import re
import shutil
from pathlib import Path

import pytest

from hotato import cli
from tests._hang import guarded

ROOT = Path(__file__).resolve().parents[1]
README = ROOT / "README.md"
BENCHMARK = ROOT / "docs" / "BENCHMARK.md"


def _version(root=ROOT):
    text = (root / "pyproject.toml").read_text(encoding="utf-8")
    return re.search(r'(?m)^version\s*=\s*"([^"]+)"', text)[1]


def _release_recipe(path):
    """The shell block that clones hotato and runs the benchmark."""
    blocks = re.findall(r"```bash\n(.*?)```", path.read_text(encoding="utf-8"), re.S)
    found = [b for b in blocks if "git clone" in b and "hotato.benchmark" in b]
    assert len(found) == 1, f"{path.name}: {len(found)} release recipes"
    return found[0]


def _runs_the_release(recipe, version):
    return (f"--branch v{version} " in recipe
            and f"uvx --from hotato=={version} python -m hotato.benchmark" in recipe
            and "PYTHONPATH" not in recipe)


def test_benchmark_recipe_clones_the_tag_and_runs_the_published_package():
    assert _runs_the_release(_release_recipe(BENCHMARK), _version())
    assert "[Run the benchmark yourself](docs/BENCHMARK.md)" in README.read_text(encoding="utf-8")


def test_release_sync_fills_the_tag_into_the_benchmark_recipe(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "hotato_sync_version", ROOT / "scripts" / "sync_version.py")
    sync = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sync)
    (tmp_path / "docs").mkdir()
    for rel in ("server.json", "README.md", "docs/BENCHMARK.md"):
        shutil.copy(ROOT / rel, tmp_path / rel)
    (tmp_path / "pyproject.toml").write_text('version = "98.7.6"\n', encoding="utf-8")
    monkeypatch.setattr(sync, "ROOT", tmp_path)
    assert sync.main([]) == 0
    assert _runs_the_release(_release_recipe(tmp_path / "docs/BENCHMARK.md"), "98.7.6")


def _pinned_demo(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("PYTHONPATH", str(ROOT / "src"))
    monkeypatch.chdir(tmp_path)
    assert cli.main(["check", "--demo"]) == 0
    apx = re.search(r"pin: (apx-[0-9a-f]{12})", capsys.readouterr().out)[1]
    assert cli.main(["pin", apx]) == 0
    capsys.readouterr()


def _prove(capsys, *extra):
    """Exit code and the document at the path the ``proof:`` line names."""
    code = cli.main(["prove", "--contracts", "contracts", *extra])
    path = re.search(r"(?m)^proof: (.+)$", capsys.readouterr().out)[1]
    return code, Path(path)


def test_replay_proof_survives_the_frozen_run(tmp_path, monkeypatch, capsys):
    _pinned_demo(tmp_path, monkeypatch, capsys)
    code, replayed = _prove(capsys, "--replay-agent", "demo")
    assert code == 0
    code, frozen = _prove(capsys)
    assert code == 1
    assert json.loads(replayed.read_text(encoding="utf-8"))["overall"] == "pass"
    assert json.loads(frozen.read_text(encoding="utf-8"))["overall"] == "fail"
    assert "ran hotato's demo agent, not yours" in replayed.with_name("proof.md").read_text(
        encoding="utf-8")


def test_name_proof_keeps_the_old_replay_folder(tmp_path, monkeypatch, capsys):
    _pinned_demo(tmp_path, monkeypatch, capsys)
    old = Path(".hotato", "proofs", "proof", "proof.json")
    _, named = _prove(capsys, "--replay-agent", "demo", "--name", "proof")
    assert named == old
    _, default = _prove(capsys, "--replay-agent", "demo")
    assert default != old
    # only the folder differs: the document and its content id are the same
    assert named.read_bytes() == default.read_bytes()


def test_replacing_a_proof_of_the_other_kind_is_said_on_stderr(tmp_path, monkeypatch, capsys):
    """`--name proof` sends a replay and a run without an agent to one folder, where
    the later one replaces the earlier. That still works, but never without a word."""
    _pinned_demo(tmp_path, monkeypatch, capsys)
    frozen = ["prove", "--contracts", "contracts"]
    replay = [*frozen, "--replay-agent", "demo", "--name", "proof"]

    def notes():
        return [line for line in capsys.readouterr().err.splitlines() if "replaces it" in line]

    assert cli.main(frozen) == 1
    assert notes() == []  # nothing was there to replace

    assert cli.main(replay) == 0  # the exit code is unchanged
    (note,) = notes()
    assert "held the proof of a run without an agent" in note  # what is being replaced
    # how to keep both: the two default folders
    assert f'a replay is saved in {Path(".hotato", "proofs", "proof-replay")}, ' in note
    assert f'a run without an agent in {Path(".hotato", "proofs", "proof")}.' in note

    assert cli.main(frozen) == 1  # and the other way round
    (note,) = notes()
    assert "held the proof of a replay against the agent" in note

    assert cli.main(frozen) == 1  # the same kind again: nothing to say
    assert notes() == []


@pytest.mark.parametrize("damaged", [
    '{"schema_version": "hotato.proof.v1", "lanes": 5}',
    '{"schema_version": "hotato.proof.v1", "lanes": [{"lane": "contracts", "counts": [1]}]}',
    "[" * 200000 + "]" * 200000,
], ids=["lanes-a-number", "counts-a-list", "very-deep-json"])
def test_a_damaged_earlier_proof_does_not_stop_the_new_one(tmp_path, monkeypatch, capsys, damaged):
    _pinned_demo(tmp_path, monkeypatch, capsys)
    frozen = ["prove", "--contracts", "contracts"]
    assert cli.main(frozen) == 1
    saved = Path(".hotato", "proofs", "proof", "proof.json")
    saved.write_text(damaged, encoding="utf-8")
    capsys.readouterr()

    assert cli.main(frozen) == 1  # the exit code of the run
    assert "replaces it" not in capsys.readouterr().err
    assert json.loads(saved.read_text(encoding="utf-8"))["schema_version"] == "hotato.proof.v1"


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="named pipes need a POSIX system")
def test_the_replacement_note_never_waits_on_a_named_pipe(tmp_path):
    """A named pipe where the earlier proof would be: the note reads nothing and
    returns. A plain open would wait there for a writer that never comes."""
    pipe = tmp_path / "proof.json"
    os.mkfifo(pipe)
    assert guarded(cli._note_replaced_proof, str(pipe), "{}", str(tmp_path)) is None


def test_readme_installs_once():
    top, quickstart = README.read_text(encoding="utf-8").split("\n## Quickstart\n")
    assert not re.search(r"\b(?:pip|pipx|uv tool) install hotato\b", top)
    assert "Without uv, start at [Quickstart](#quickstart) step 1." in top
    step = quickstart.split("\n2. **")[0]
    assert "uv tool install hotato" in step and "pip install hotato" in step
    assert "without installing it" in top  # why an install follows `uvx`


def test_report_zero_does_not_deny_the_overlap_beside_it(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert cli.main(["check", "--demo"]) == 0
    out = capsys.readouterr().out
    page = Path(re.search(r"report: (\S+\.html)", out)[1]).read_text(encoding="utf-8")
    assert "overlap=2.48s" in out
    tile = re.search(r'data-tile="talk_over">(.*?)</div></div>', page, re.S)[1]
    title, count, note = re.findall(r'<div class="[kvn]">([^<]*)', tile)
    assert count == "0 times"
    assert title == "Agent cut in on the caller"  # not "talk-over", which reads as any overlap
    assert "overlap after the caller cut in counts under barge-in" in note
