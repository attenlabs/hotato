"""The hosted image's dependency lock (deploy/requirements-cloud.txt) pins,
with hashes, every package the cloud and sso extras name, and Dockerfile.cloud
installs from it with --require-hashes on a digest-pinned base."""

from __future__ import annotations

import os
import re

try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    tomllib = None

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOCK = os.path.join(ROOT, "deploy", "requirements-cloud.txt")


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _lock_entries() -> dict:
    text = open(LOCK, encoding="utf-8").read().replace("\\\n", " ")
    out = {}
    for line in text.splitlines():
        m = re.match(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==(\S+)", line)
        if m:
            out[_norm(m.group(1))] = line
    return out


def test_every_lock_entry_is_exactly_pinned_with_hashes():
    entries = _lock_entries()
    assert entries
    for name, line in entries.items():
        assert "--hash=sha256:" in line, f"{name} has no hash"


@pytest.mark.skipif(tomllib is None, reason="tomllib needs Python 3.11+")
def test_every_cloud_and_sso_requirement_is_locked():
    data = tomllib.load(open(os.path.join(ROOT, "pyproject.toml"), "rb"))
    extras = data["project"]["optional-dependencies"]
    entries = _lock_entries()
    wanted = extras["cloud"] + extras["sso"] + data["build-system"]["requires"]
    for req in wanted:
        name = _norm(re.split(r"[\[<>=!~; ]", req, maxsplit=1)[0])
        assert name in entries, f"{req} is not in deploy/requirements-cloud.txt; " \
                                "run scripts/lock_cloud_deps.sh"


def test_dockerfile_cloud_installs_the_lock_with_hashes_on_a_pinned_base():
    text = open(os.path.join(ROOT, "Dockerfile.cloud"), encoding="utf-8").read()
    froms = re.findall(r"(?m)^FROM\s+(\S+)", text)
    assert froms and all("@sha256:" in f for f in froms), froms
    assert "--require-hashes -r /tmp/requirements-cloud.txt" in text
    assert "--no-deps --no-build-isolation ." in text
