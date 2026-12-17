"""Fail when a public command of the last release is gone without 90 days' notice.

    python scripts/check_removals.py

docs/VERSIONING.md, "Deprecation": something public keeps working for at least 90 days after
the release that deprecated it. This compares two lists of public commands (`hotato describe`):
the one of the last release, read from its git tag, and the one of this tree. A command that
is missing needs an entry in CHANGELOG.md: its full name, as `hotato NAME`, under "Deprecated"
in a release at least 90 days old.

It does not check the rest of the rule (two further minor releases, a major release for the
removal) and it does not look at flags. It needs git history with tags, and stops with an
error when there is no release tag. Standard library only.
"""

from __future__ import annotations

import datetime as dt
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DAYS = 90
TAG = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")


def number(tag: str) -> tuple:
    m = TAG.match(tag)
    return tuple(int(x) for x in m.groups()) if m else ()


def last_release(tags, here, version: str) -> str:
    """The newest release tag that is not on this commit (``here``) and not newer than this
    tree's own version, so that a branch older than the last release is not held to it."""
    old = [t for t in tags if number(t) and t not in here and number(t) <= number("v" + version)]
    return max(old, key=number, default="")


def public(manifest: dict) -> set:
    """Every public command and subcommand by its full name, without the removed ones."""
    found = set()

    def walk(commands):
        for c in commands:
            if "removed" not in c:
                found.add(c["name"])
                walk(c.get("subcommands") or [])

    walk([c for c in manifest["subcommands"] if c.get("surface") == "public"])
    return found


def deprecated(changelog: str) -> dict:
    """{command: date of the first release that lists it under "Deprecated"}."""
    out: dict = {}
    for part in re.split(r"^## ", changelog, flags=re.M)[1:]:
        date = re.search(r"\d{4}-\d\d-\d\d", part.split("\n", 1)[0])
        section = re.search(r"^### Deprecated\n(.*?)(?=^### |\Z)", part, re.M | re.S)
        if date and section:
            day = dt.date.fromisoformat(date.group())
            for name in re.findall(r"`hotato ([a-z][a-z -]*?)`", section.group(1)):
                out[name] = min(day, out.get(name, day))
    return out


def problems(before: set, now: set, noticed: dict, today: dt.date) -> list:
    out = []
    for name in sorted(before - now):
        day = noticed.get(name)
        if day is None:
            out.append(f"`hotato {name}` is gone and CHANGELOG.md never listed it under Deprecated")
        elif (today - day).days < DAYS:
            out.append(f"`hotato {name}` is gone {(today - day).days} days after {day}, "
                       f"when it was deprecated; the notice is {DAYS} days")
    return out


def _git(*args) -> bytes:
    return subprocess.run(["git", "-C", ROOT, *args], check=True, capture_output=True).stdout


def _manifest(src: str, cwd: str) -> dict:
    # what `hotato describe` prints, without the commands other installed packages register
    code = ("import json; from hotato import cli; "
            "print(json.dumps(cli.build_capability_manifest(entry_points=False)))")
    done = subprocess.run([sys.executable, "-c", code], cwd=cwd,
                          env=dict(os.environ, PYTHONPATH=src), check=True,
                          capture_output=True, text=True, encoding="utf-8")
    return json.loads(done.stdout)


def main() -> int:
    with open(os.path.join(ROOT, "pyproject.toml"), encoding="utf-8") as fh:
        version = re.search(r'^version = "([^"]+)"', fh.read(), re.M).group(1)
    tag = last_release(_git("tag", "--list").decode().split(),
                       _git("tag", "--points-at", "HEAD").decode().split(), version)
    if not tag:
        print("error: no release tag to compare with; fetch the history with its tags",
              file=sys.stderr)
        return 2
    with tempfile.TemporaryDirectory() as tmp:
        with tarfile.open(fileobj=io.BytesIO(_git("archive", tag, "src"))) as tar:
            tar.extractall(tmp)  # this repository's own files
        before = public(_manifest(os.path.join(tmp, "src"), tmp))
        now = public(_manifest(os.path.join(ROOT, "src"), tmp))
    with open(os.path.join(ROOT, "CHANGELOG.md"), encoding="utf-8") as fh:
        found = problems(before, now, deprecated(fh.read()), dt.date.today())
    for line in found:
        print(f"error: {line} (docs/VERSIONING.md)", file=sys.stderr)
    if not found:
        print(f"every public command of {tag} is here or had {DAYS} days' notice "
              f"({len(before)} commands)")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
