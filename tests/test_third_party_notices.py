"""THIRD-PARTY-NOTICES.md covers every package an extra can install, and ships in
the wheel next to LICENSE and NOTICE."""

import os
import re

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LEDGER = os.path.join(ROOT, "THIRD-PARTY-NOTICES.md")


def _extras():
    tomllib = pytest.importorskip("tomllib")
    with open(os.path.join(ROOT, "pyproject.toml"), "rb") as fh:
        return tomllib.load(fh)


def test_every_package_an_extra_installs_has_a_row():
    from packaging.requirements import Requirement

    text = open(LEDGER, encoding="utf-8").read()
    named = {m.lower() for m in re.findall(r"`([A-Za-z0-9_.\-]+)`", text)}
    missing = set()
    for extra, reqs in _extras()["project"]["optional-dependencies"].items():
        if extra == "dev":
            continue
        for r in reqs:
            name = Requirement(r).name.lower()
            if name not in named:
                missing.add("%s (hotato[%s])" % (name, extra))
    assert not missing, "add a row to THIRD-PARTY-NOTICES.md for: %s" % sorted(missing)


def test_the_notices_ship_in_the_wheel():
    files = _extras()["project"]["license-files"]
    for f in ("LICENSE", "NOTICE", "THIRD-PARTY-NOTICES.md"):
        assert f in files and os.path.exists(os.path.join(ROOT, f))
