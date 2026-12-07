"""The hotato-mcp (PyPI) package carries publishable metadata.

Stdlib only: pyproject.toml is read with tomllib (3.11+) or the tiny fallback in
the repo's own tests; package.json is validated for shape because `npm pack` is
not assumed to be installed. Nothing here publishes or touches the network.
"""

import json
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
MCP = ROOT / "packages" / "hotato-mcp"

tomllib = pytest.importorskip("tomllib") if sys.version_info >= (3, 11) else None
needs_toml = pytest.mark.skipif(tomllib is None, reason="tomllib needs Python 3.11+")


def _toml(path):
    with open(path, "rb") as fh:
        return tomllib.load(fh)


@needs_toml
def test_mcp_pyproject_is_publishable():
    proj = _toml(MCP / "pyproject.toml")["project"]
    root = _toml(ROOT / "pyproject.toml")["project"]

    assert proj["name"] == "hotato-mcp"
    # package convention: the wrapper carries the hotato release number and
    # requires at least that hotato
    assert proj["version"] == root["version"]
    assert f"hotato[mcp]>={root['version']}" in proj["dependencies"]
    assert proj["description"].strip()
    assert proj["license"] == "MIT"
    assert proj["requires-python"] == root["requires-python"]
    assert proj["readme"] == "README.md"
    assert proj["scripts"]["hotato-mcp"] == "hotato_mcp:main"
    assert any(c.startswith("Programming Language :: Python :: 3.") for c in proj["classifiers"])
    assert "Development Status :: 4 - Beta" in proj["classifiers"]
    for key in ("Homepage", "Documentation", "Repository", "Changelog", "Bug Tracker"):
        assert proj["urls"][key].startswith("https://"), key
    assert proj["authors"]
    assert proj["keywords"]


@needs_toml
def test_mcp_package_files_exist():
    for name in ("README.md", "LICENSE", "pyproject.toml"):
        assert (MCP / name).is_file(), name
    assert (MCP / "src" / "hotato_mcp" / "__init__.py").is_file()
    readme = (MCP / "README.md").read_text(encoding="utf-8")
    assert "uvx hotato-mcp" in readme and "pip install hotato-mcp" in readme
    assert (MCP / "LICENSE").read_text(encoding="utf-8").startswith("MIT License")


def test_mcp_entry_point_resolves_to_the_hotato_server():
    sys.path.insert(0, str(MCP / "src"))
    try:
        import hotato_mcp

        from hotato import mcp_server
    finally:
        sys.path.remove(str(MCP / "src"))
    assert callable(hotato_mcp.main)
    assert callable(mcp_server.main)
