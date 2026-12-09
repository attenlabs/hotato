"""Every non-Python file under src/hotato ships in the wheel: each is matched by a
glob in pyproject.toml's [tool.setuptools.package-data]. A file that is not
matched works from a checkout and is missing after `pip install` (the console
templates were, once)."""
from __future__ import annotations

import fnmatch
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PKG = ROOT / "src" / "hotato"


def _globs():
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    block = text.split("[tool.setuptools.package-data]", 1)[1].split("\n[", 1)[0]
    body = re.split(r"(?m)^\]", block.split("hotato = [", 1)[1], maxsplit=1)[0]
    return re.findall(r'^\s*"([^"]+)"', body, re.M)


def test_every_asset_under_the_package_is_package_data():
    globs = _globs()
    missing = []
    for f in PKG.rglob("*"):
        if not f.is_file() or f.suffix in (".py", ".pyc") or "__pycache__" in f.parts:
            continue
        rel = f.relative_to(PKG).as_posix()
        if not any(fnmatch.fnmatchcase(rel, g) for g in globs):
            missing.append(rel)
    assert not missing, "not in package-data, so missing after pip install: %s" % missing[:20]
