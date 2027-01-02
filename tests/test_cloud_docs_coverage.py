"""Every HOTATO_CLOUD_ setting the cloud server reads is named in docs/."""

from __future__ import annotations

import ast
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CLOUD = ROOT / "src" / "hotato" / "cloud"
DOCS = ROOT / "docs"
NAME_RE = re.compile(r"HOTATO_CLOUD_[A-Z0-9_]+")


def _cloud_setting_names() -> set[str]:
    """Every HOTATO_CLOUD_ env name read under src/hotato/cloud/.

    Most are plain string constants (``os.environ.get("HOTATO_CLOUD_X")`` or an
    argument to a config helper). The ``_positive`` helpers build their env name
    from the Settings field name (``"HOTATO_CLOUD_" + key.upper()``), so those
    keys are collected too; a plain text search would miss them.
    """
    names: set[str] = set()
    for path in sorted(CLOUD.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                names.update(NAME_RE.findall(node.value))
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "_positive"
                and len(node.args) >= 2
                and isinstance(node.args[1], ast.Constant)
                and isinstance(node.args[1].value, str)
            ):
                names.add("HOTATO_CLOUD_" + node.args[1].value.upper())
    return names


def _documented_text() -> str:
    """Every docs page outside docs/retired/."""
    pages = []
    for path in sorted(DOCS.rglob("*.md")):
        if "retired" in path.relative_to(DOCS).parts:
            continue
        pages.append(path.read_text(encoding="utf-8"))
    return "\n".join(pages)


def test_cloud_setting_names_are_found():
    # A guard so the coverage test below cannot pass vacuously if the paths change.
    names = _cloud_setting_names()
    assert len(names) > 30
    assert "HOTATO_CLOUD_SECRET" in names
    assert "HOTATO_CLOUD_MAX_SCENARIOS" in names  # built by _positive, not a literal


def test_every_cloud_setting_is_named_in_docs():
    docs = _documented_text()
    missing = [
        name
        for name in sorted(_cloud_setting_names())
        if not re.search(r"(?<![A-Z0-9_])" + re.escape(name) + r"(?![A-Z0-9_])", docs)
    ]
    assert not missing, "HOTATO_CLOUD_ settings named on no docs page: " + ", ".join(missing)
    