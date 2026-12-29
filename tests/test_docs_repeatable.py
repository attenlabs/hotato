"""What the documentation shows can be repeated: the first example of the
`hotato check` guide prints what the program prints, its pin commands name that
recording, and no page, message, schema or report names a docs page that is not
there."""

import pathlib
import re
import shutil

from hotato import cli

ROOT = pathlib.Path(__file__).resolve().parent.parent
GUIDE = ROOT / "docs" / "AUTOPSY.md"
EXAMPLE = "examples/autopsy/audio/autopsy-01-barge-in-say-do.example.wav"
# Files hotato writes into the reader's own project, and one file of a machine
# the case study describes.
NOT_OURS = {"HOTATO.md", "SKILL.md", "TUNED-ARM.md"}


def test_first_example_of_the_check_guide_prints_what_check_prints(
        tmp_path, monkeypatch, capsys):
    shown = re.search(r"```bash\nhotato check (\S+)\n```\n\n```\n(.*?)```",
                      GUIDE.read_text(encoding="utf-8"), re.DOTALL)
    assert shown and shown.group(1) == EXAMPLE
    copy = tmp_path / EXAMPLE
    copy.parent.mkdir(parents=True)
    shutil.copyfile(ROOT / EXAMPLE, copy)
    monkeypatch.chdir(tmp_path)
    assert cli.main(["check", EXAMPLE]) == 0
    # Windows prints its own path form.
    out = capsys.readouterr().out.replace("\\", "/")
    assert out.strip() == shown.group(2).strip()


def test_the_check_guide_pins_its_own_example():
    text = GUIDE.read_text(encoding="utf-8")
    shown = re.search(r"pin: (apx-[0-9a-f]{12})", text).group(1)
    pins = re.findall(r"^hotato pin (apx-\S+)", text, re.MULTILINE)
    assert pins
    assert set(pins) <= {shown, shown + "#1"}


def _sources():
    yield from (ROOT / n for n in ("README.md", "AGENTS.md", "METHODOLOGY.md"))
    yield from (p for p in (ROOT / "docs").rglob("*.md")
                if not {"retired", "upstream-drafts"} & set(p.relative_to(ROOT).parts))
    for suffix in ("*.py", "*.json", "*.html"):
        yield from (ROOT / "src" / "hotato").rglob(suffix)
        yield from (ROOT / "examples").rglob(suffix)


def _missing_pages(text, folder):
    """Pages under docs/ named by path, and pages named in capitals without one."""
    # A link counts by its target: its label may keep the short name.
    text = re.sub(r"\[`?docs/[^\]]+\]\(([^)#\s]+)[^)]*\)",
                  lambda m: "" if (folder / m.group(1)).exists() else m.group(0), text)
    out = [n for n in re.findall(r"docs/(?:[\w-]+/)*[\w-]+\.md", text)
           if not (ROOT / n).exists() and not (folder / n).exists()]
    have = {p.name for d in (ROOT, ROOT / "docs", ROOT / "docs" / "retired", folder) for p in d.glob("*.md")}
    for name in re.findall(r"(?<![\w/.<{*-])[A-Z][A-Z0-9_-]+\.md\b", text):
        if name not in have and name not in NOT_OURS:
            out.append(name)
    return out


def test_every_docs_page_named_anywhere_exists():
    missing = [f"{p.relative_to(ROOT)}: {n}" for p in _sources()
               for n in _missing_pages(p.read_text(encoding="utf-8"), p.parent)]
    assert not missing, missing


def test_the_page_check_sees_each_way_of_naming_a_page():
    docs = ROOT / "docs"
    assert _missing_pages("see docs/NOPE.md, NOPE_PAGE.md, docs/scenarios/nope.md", docs) == [
        "docs/NOPE.md", "docs/scenarios/nope.md", "NOPE_PAGE.md"]
    assert _missing_pages("[`docs/X.md`](retired/NOPE.md)", docs) == ["docs/X.md"]
    assert _missing_pages("[`docs/APPLY.md`](retired/APPLY.md), CI.md and docs/CI.md", docs) == []
