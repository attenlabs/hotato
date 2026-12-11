"""The docs index and the examples map list everything they sit over.

docs/README.md must link every page in docs/, and every link in it must
resolve. examples/README.md must name every folder under examples/ in its
Layout block, and every example folder that is more than raw fixture data
must carry a README.md that examples/README.md links. A new page or folder
added without an index line fails here, so the indexes cannot drift again
(issues #231, #232, #233).
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"
EXAMPLES = ROOT / "examples"

# Folders that hold only the root battery's labels and audio; examples/README.md
# itself documents them, so they carry no README of their own.
_DATA_ONLY = {"scenarios", "audio"}

_LINK = re.compile(r"\]\(([^)#\s]+)(?:#[^)]*)?\)")


def _links(text: str) -> list[str]:
    return [m for m in _LINK.findall(text) if "://" not in m]


def _example_dirs() -> list[str]:
    return sorted(p.name for p in EXAMPLES.iterdir()
                  if p.is_dir() and not p.name.startswith((".", "_")))


def _layout_block() -> str:
    text = (EXAMPLES / "README.md").read_text(encoding="utf-8")
    m = re.search(r"^## Layout\n.*?^```\n(examples/\n.*?)^```", text, re.M | re.S)
    assert m, "examples/README.md lost its Layout block"
    return m.group(1)


def test_docs_index_links_every_page():
    index = (DOCS / "README.md").read_text(encoding="utf-8")
    linked = {Path(link).name for link in _links(index)}
    pages = sorted(p.name for p in DOCS.glob("*.md") if p.name != "README.md")
    missing = [p for p in pages if p not in linked]
    assert not missing, f"docs/README.md does not link these pages: {missing}"


def test_docs_index_links_resolve():
    index = (DOCS / "README.md").read_text(encoding="utf-8")
    broken = [link for link in _links(index) if not (DOCS / link).exists()]
    assert not broken, f"docs/README.md links to missing files: {broken}"


def test_examples_layout_names_every_folder():
    named = set(re.findall(r"^  ([\w.-]+)/", _layout_block(), re.M))
    missing = [d for d in _example_dirs() if d not in named]
    assert not missing, f"examples/README.md Layout block does not name: {missing}"
    gone = sorted(named - set(_example_dirs()))
    assert not gone, f"examples/README.md Layout block names folders that do not exist: {gone}"


def test_every_example_folder_has_a_linked_readme():
    index = (EXAMPLES / "README.md").read_text(encoding="utf-8")
    linked = set(_links(index))
    no_readme, unlinked = [], []
    for d in _example_dirs():
        if d in _DATA_ONLY:
            continue
        if not (EXAMPLES / d / "README.md").is_file():
            no_readme.append(d)
        elif f"{d}/README.md" not in linked:
            unlinked.append(d)
    assert not no_readme, f"these example folders have no README.md: {no_readme}"
    assert not unlinked, f"examples/README.md does not link these READMEs: {unlinked}"


def test_examples_readme_links_resolve():
    index = (EXAMPLES / "README.md").read_text(encoding="utf-8")
    broken = [link for link in _links(index) if not (EXAMPLES / link).exists()]
    assert not broken, f"examples/README.md links to missing files: {broken}"
