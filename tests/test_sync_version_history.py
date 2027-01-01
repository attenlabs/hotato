"""scripts/sync_version.py moves the pointers to the current release. A sentence
about a past release ("Files saved by 2.11.1 or older ...") names that release
for good: the next version change must leave it as written."""
import json
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import sync_version  # noqa: E402

# Sentences of the kinds the documentation uses about a past release.
PAST = [
    "Files saved by 9.9.1 or older do not have it; for those, read the old field.",
    "Files saved by 9.9.1 or earlier do not have it.",
    "Results saved by v9.9.1 and older say only which calls were refused.",
    "Until 9.9.1 it was a warning.",
    "Before 9.9.1 the field was missing.",
    "Up to 9.9.1 a refused call was saved without its folder.",
    "Composite Action since v9.9.1.",
    "The field is written since hotato 9.9.1.",
    "Files saved by 9.9.1 or\nolder do not have it.",
]

# Pointers to the current release, in the forms the lockstep sites hold them.
POINTERS = [
    "      - uses: attenlabs/hotato@v9.9.1",
    "          hotato-version: 9.9.1",
    "Adopt the current release (v9.9.1), pinned",
    "git ls-remote https://github.com/attenlabs/hotato refs/tags/v9.9.1",
    "| an exact version, e.g. `9.9.1` | `pip install --no-deps hotato==9.9.1` |",
    '        run: python -m pip install "hotato==9.9.1" pytest',
    "Every block below is verbatim CLI output from hotato 9.9.1, offline. The rows",
    "uvx --from hotato==9.9.1 python -m hotato.benchmark",
    'dependencies = ["hotato>=9.9.1"]',
    "> Version 9.9.1",
    "# version: 9.9.1",
]


def _tree(tmp_path, old, new, ci_text):
    """A stand-in repository: the previous version in server.json, the new one
    in pyproject.toml, and one lockstep site."""
    (tmp_path / "docs").mkdir()
    (tmp_path / "pyproject.toml").write_text(
        f'[project]\nname = "hotato"\nversion = "{new}"\n', encoding="utf-8")
    (tmp_path / "server.json").write_text(json.dumps({"version": old}) + "\n", encoding="utf-8")
    site = tmp_path / "docs" / "CI.md"
    site.write_text(ci_text, encoding="utf-8")
    return site


@pytest.mark.parametrize("sentence", PAST)
def test_a_sentence_about_a_past_release_is_not_moved(tmp_path, monkeypatch, sentence):
    pin = 'run: python -m pip install "hotato=={}"\n'
    site = _tree(tmp_path, "9.9.1", "9.9.2", pin.format("9.9.1") + sentence + "\n")
    monkeypatch.setattr(sync_version, "ROOT", tmp_path)
    assert sync_version.main([]) == 0
    assert site.read_text(encoding="utf-8") == pin.format("9.9.2") + sentence + "\n"


@pytest.mark.parametrize("pointer", POINTERS)
def test_a_pointer_to_the_current_release_still_moves(tmp_path, monkeypatch, pointer):
    site = _tree(tmp_path, "9.9.1", "9.9.2", pointer + "\n")
    monkeypatch.setattr(sync_version, "ROOT", tmp_path)
    assert sync_version.main([]) == 0
    assert site.read_text(encoding="utf-8") == pointer.replace("9.9.1", "9.9.2") + "\n"


def test_check_mode_does_not_report_a_past_sentence_as_lagging(tmp_path, monkeypatch, capsys):
    _tree(tmp_path, "9.9.1", "9.9.2", "Files saved by 9.9.1 or older do not have it.\n")
    monkeypatch.setattr(sync_version, "ROOT", tmp_path)
    # server.json holds the previous version by design, so check mode still exits 1
    assert sync_version.main(["--check"]) == 1
    lag, left = capsys.readouterr().out.splitlines()
    assert lag.endswith("1 file(s) lag: server.json (1)")
    assert left.startswith("left as written") and left.endswith("docs/CI.md (1)")


def test_the_exit_code_sentence_in_docs_ci_survives_the_next_version_change(tmp_path, monkeypatch):
    """`process_exit_code` is new in 2.11.2, so docs/CI.md names 2.11.1 as the
    last release whose saved files lack it. That number must not follow the version."""
    sentence = "Files saved by 2.11.1 or older do not have it"
    with open(os.path.join(ROOT, "docs", "CI.md"), encoding="utf-8") as fh:
        real = fh.read()
    assert sentence in real
    site = _tree(tmp_path, sync_version.pyproject_version(), "99.0.0", real)
    monkeypatch.setattr(sync_version, "ROOT", tmp_path)
    assert sync_version.main([]) == 0
    moved = site.read_text(encoding="utf-8")
    assert sentence in moved
    assert "hotato==99.0.0" in moved  # the pins on the same page did follow
