"""Make and check constraints/cloud.txt: one exact version of every package that the
self-hosted web app (`hotato[cloud,sso,saml]`) installs, for pip's `-c` option.

    python scripts/cloud_constraints.py                    make it again, newest versions (needs uv)
    python scripts/cloud_constraints.py --check            does it fit pyproject.toml? (offline)
    python scripts/cloud_constraints.py --installed FILE   does FILE (`pip list --format=freeze`)
                                                           hold exactly these versions?

Run the first one before each release and after a change to the `cloud`, `sso` or `saml`
extra (--check notices the second). Between releases Dependabot proposes newer versions.
The supply-chain workflow installs the web app with this file, runs --installed, and
audits the result every week.

Made for Python 3.11 and newer: for 3.9 and 3.10 some of these packages exist only in older
versions with known security holes (docs/SELF-HOST.md).
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "constraints", "cloud.txt")
EXTRAS = ("cloud", "sso", "saml")
OURS = {"hotato", "hotato-mcp"}
HEAD = """\
# The versions of every package the self-hosted web app installs on Python 3.11 and
# newer, for pip's -c option:
#     pip install 'hotato[cloud,sso,saml]' -c constraints/cloud.txt
# Made by scripts/cloud_constraints.py from these requirements in pyproject.toml:
"""
PIN_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s;]+)\s*(?:;\s*(.+))?$")


def canonical(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def requirements() -> list:
    """What the three extras ask for, each once, sorted."""
    import tomllib  # Python 3.11+
    with open(os.path.join(ROOT, "pyproject.toml"), "rb") as fh:
        extras = tomllib.load(fh)["project"]["optional-dependencies"]
    return sorted({r for e in EXTRAS for r in extras[e]})


def pins(lines) -> dict:
    """{package: [version, ...]}: more than one where Pythons or systems need different ones."""
    out: dict = {}
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = PIN_RE.match(line)
        if not m:
            raise SystemExit(f"error: not an exact version: {line}")
        out.setdefault(canonical(m.group(1)), []).append(m.group(2))
    return out


def read(path: str) -> list:
    with open(path, encoding="utf-8") as fh:
        return fh.read().splitlines()


def check() -> list:
    """What is wrong with constraints/cloud.txt, judged without a network."""
    from packaging.requirements import Requirement
    lines, want = read(OUT), requirements()
    problems = []
    if [x[4:] for x in lines if x.startswith("#   ") and not x.startswith("#    ")] != want:
        problems.append("the cloud, sso or saml extra changed in pyproject.toml since this "
                        "file was made")
    have = pins(lines)
    for text in want:
        req = Requirement(text)
        versions = have.get(canonical(req.name), [])
        if not versions:
            problems.append(f"{req.name} has no version")
        problems += [f"{req.name}=={v} does not satisfy {text}"
                     for v in versions if not req.specifier.contains(v, prereleases=True)]
    return problems


def check_installed(path: str) -> list:
    have = pins(read(OUT))
    got = {n: v[0] for n, v in pins(read(path)).items() if n not in OURS}
    print(f"third-party packages installed: {len(got)}")
    if not got:
        return ["no third-party package is listed, so there is nothing to check"]
    return [f"{n}=={v} is installed, the file says {' or '.join(have.get(n, ['nothing']))}"
            for n, v in sorted(got.items()) if v not in have.get(n, [])]


def make() -> None:
    cmd = ["uv", "pip", "compile", "pyproject.toml", "--universal", "--python-version", "3.11",
           "--no-header", "--no-annotate", "--upgrade", "--quiet"]
    for e in EXTRAS:
        cmd += ["--extra", e]
    try:
        done = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True)
    except FileNotFoundError:
        raise SystemExit("error: this needs uv: https://docs.astral.sh/uv/") from None
    if done.returncode:
        raise SystemExit(done.stderr)
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(HEAD + "".join(f"#   {r}\n" for r in requirements()) + done.stdout)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0],
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    g = p.add_mutually_exclusive_group()
    g.add_argument("--check", action="store_true")
    g.add_argument("--installed", metavar="FILE")
    a = p.parse_args(argv)
    if a.installed:
        problems = check_installed(a.installed)
    else:
        if not a.check:
            make()
        problems = check()
    for line in problems:
        print(f"error: constraints/cloud.txt: {line}", file=sys.stderr)
    if problems:
        print("make it again with: python scripts/cloud_constraints.py", file=sys.stderr)
    else:
        print(f"constraints/cloud.txt: ok, {len(pins(read(OUT)))} packages")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
