"""The hotato-mcp (PyPI) and @hotato/sdk (npm) packages carry publishable metadata.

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
SDK = ROOT / "sdk" / "typescript"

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


def test_sdk_package_json_is_publishable():
    pkg = json.loads((SDK / "package.json").read_text(encoding="utf-8"))

    assert pkg["name"] == "@hotato/sdk"
    assert re.fullmatch(r"\d+\.\d+\.\d+", pkg["version"])
    assert pkg["license"] == "MIT"
    assert pkg.get("private") is not True
    assert pkg["description"].strip()
    assert pkg["publishConfig"]["access"] == "public"
    assert pkg["repository"]["url"].endswith("attenlabs/hotato.git")
    assert pkg["repository"]["directory"] == "sdk/typescript"
    assert pkg["homepage"].startswith("https://")
    assert pkg["bugs"]["url"].startswith("https://")
    assert pkg["engines"]["node"]

    # entry points point inside dist, and dist is what ships
    assert pkg["type"] == "module"
    assert pkg["main"] == "./dist/index.js"
    assert pkg["types"] == "./dist/index.d.ts"
    assert pkg["exports"]["."] == {"types": "./dist/index.d.ts", "default": "./dist/index.js"}
    assert "dist" in pkg["files"]
    assert "README.md" in pkg["files"] and "LICENSE" in pkg["files"]

    # zero runtime dependencies; the build runs before every publish
    assert not pkg.get("dependencies")
    assert "npm run build" in pkg["scripts"]["prepublishOnly"]


def test_sdk_package_files_exist():
    for name in ("README.md", "LICENSE", "tsconfig.json", "package-lock.json"):
        assert (SDK / name).is_file(), name
    assert (SDK / "src" / "index.ts").is_file()
    readme = (SDK / "README.md").read_text(encoding="utf-8")
    assert "npm install @hotato/sdk" in readme
    cfg = (SDK / "tsconfig.json").read_text(encoding="utf-8")
    assert '"declaration"' in cfg and "dist" in cfg
