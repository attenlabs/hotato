#!/usr/bin/env python3
"""Time to first finding: how long the README quickstart takes, from a fresh
virtualenv, to report its first finding.

What it does:

  1. builds a wheel from this checkout (not timed: a user's
     ``pip install hotato`` downloads the published wheel; this is the stand-in
     for that download, built offline with ``--no-build-isolation`` when the
     host has setuptools, else with pip's normal isolated build);
  2. creates a fresh temporary virtualenv (timed separately, reported as
     ``venv_seconds``);
  3. runs the README's ``## Quickstart`` section, every ```bash fence in it
     in order (the fences may be indented under a numbered list), command by
     command, exactly as written, inside that venv and in an empty working
     directory, and stops after the command that reports the first finding.
     The one substitution: ``uv tool install hotato`` (or ``pipx``/``pip install
     hotato``) installs the wheel from
     step 1 (``--no-index``, so nothing is fetched);
  4. stamps the moment the first finding appears on stdout: the first
     incident line (``[CRITICAL]`` / ``[WARNING]``) or, failing that, the
     first ``apx-`` id.

``seconds_to_first_finding`` runs from the start of the first README command
(the install) to that line. Prints one JSON object; ``--out FILE`` also writes
it. Exit 0 when a finding was reported, 1 when none was, 2 on a setup error.
``tests/test_time_to_first_finding.py`` runs the same walk, so a README edit
that breaks the path fails the test suite, not only this measurement.
Stdlib only.

    python3 scripts/time_to_first_finding.py [--out ttff.json]
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FINDING = re.compile(r"\[(CRITICAL|WARNING)\]|\bapx-[0-9a-f]{6,}")


QUICKSTART = "## Quickstart"
FENCE = re.compile(r"^([ \t]*)```bash[ \t]*\n(.*?)^[ \t]*```", re.S | re.M)
STEP_TIMEOUT = 300


def readme_commands(readme: str) -> list:
    """Every command of the README's quickstart, in order: each ```bash fence
    of the ``## Quickstart`` section (indented fences dedented), one command a
    line, with trailing ``# comments`` dropped."""
    with open(readme, encoding="utf-8") as fh:
        text = fh.read()
    start = text.find("\n" + QUICKSTART + "\n")
    if start < 0:
        raise SystemExit(f"README.md has no '{QUICKSTART}' section")
    end = text.find("\n## ", start + 1)
    section = text[start:end if end >= 0 else len(text)]
    cmds = []
    for indent, body in FENCE.findall(section):
        for line in body.splitlines():
            if line.startswith(indent):
                line = line[len(indent):]
            line = line.split(" #", 1)[0].strip()
            if line and not line.startswith("#"):
                cmds.append(line)
    if not cmds:
        raise SystemExit(f"README.md '{QUICKSTART}' has no ```bash commands")
    return cmds


def walk(cmds: list, argv_of, cwd: str, env: dict) -> dict:
    """Run ``cmds`` in order until one prints a finding; stop after that
    command. ``argv_of(cmd)`` gives the argv to run. The clock starts at the
    first command."""
    steps = []
    first = None
    first_line = None
    start = time.monotonic()
    for cmd in cmds:
        t0 = time.monotonic()
        proc = subprocess.Popen(argv_of(cmd), cwd=cwd, env=env,
                                stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True)
        # a command that hangs (a prompt, a network wait) is killed, not waited on
        timer = threading.Timer(STEP_TIMEOUT, proc.kill)
        timer.start()
        try:
            for line in proc.stdout:
                if first is None and FINDING.search(line):
                    first = time.monotonic() - start
                    first_line = line.strip()
            code = proc.wait()
        finally:
            timer.cancel()
        steps.append({"command": cmd, "exit_code": code,
                      "seconds": round(time.monotonic() - t0, 3)})
        if first is not None:
            break
    return {"steps": steps, "first": first, "first_line": first_line,
            "total": time.monotonic() - start}


def build_wheel(dest: str) -> str:
    # An in-tree setuptools build leaves build/ and src/*.egg-info behind;
    # remove only what this build created.
    leftovers = [os.path.join(ROOT, "build"),
                 os.path.join(ROOT, "src", "hotato.egg-info")]
    fresh = [p for p in leftovers if not os.path.exists(p)]
    try:
        return _build_wheel(dest)
    finally:
        for p in fresh:
            shutil.rmtree(p, ignore_errors=True)


def _build_wheel(dest: str) -> str:
    base = [sys.executable, "-m", "pip", "wheel", "--no-deps", "-q", "-w", dest]
    r = subprocess.run(base + ["--no-build-isolation", "--no-index", ROOT],
                       capture_output=True, text=True)
    if r.returncode != 0:
        r = subprocess.run(base + [ROOT], capture_output=True, text=True)
    if r.returncode != 0:
        raise SystemExit("could not build a wheel from the checkout:\n" + r.stderr)
    wheels = [f for f in os.listdir(dest) if f.endswith(".whl")]
    if len(wheels) != 1:
        raise SystemExit(f"expected one wheel in {dest}, found {wheels}")
    return os.path.join(dest, wheels[0])


def _venv_bin(venv: str) -> str:
    return os.path.join(venv, "Scripts" if os.name == "nt" else "bin")


def _argv(cmd: str, bindir: str, wheel: str) -> list:
    argv = shlex.split(cmd)
    if argv[:2] in (["pip", "install"], ["pipx", "install"]) or argv[:3] == ["uv", "tool", "install"]:
        rest = [wheel if a == "hotato" else a
                for a in argv[3 if argv[0] == "uv" else 2:]]
        return [os.path.join(bindir, "python"), "-m", "pip", "install", "-q",
                "--no-index", "--disable-pip-version-check"] + rest
    exe = os.path.join(bindir, argv[0])
    return [exe if os.path.exists(exe) else argv[0]] + argv[1:]


def run(out_path=None) -> int:
    cmds = readme_commands(os.path.join(ROOT, "README.md"))
    with tempfile.TemporaryDirectory(prefix="hotato-ttff-") as tmp:
        wheel = build_wheel(os.path.join(tmp, "wheel"))
        venv = os.path.join(tmp, "venv")
        t = time.monotonic()
        subprocess.run([sys.executable, "-m", "venv", venv], check=True)
        venv_seconds = time.monotonic() - t
        bindir = _venv_bin(venv)
        work = os.path.join(tmp, "work")
        os.makedirs(work)
        env = dict(os.environ)
        env.pop("PYTHONPATH", None)
        env["PATH"] = bindir + os.pathsep + env.get("PATH", "")
        env["VIRTUAL_ENV"] = venv

        w = walk(cmds, lambda cmd: _argv(cmd, bindir, wheel), work, env)
    first, total = w["first"], w["total"]

    result = {
        "seconds_to_first_finding": None if first is None else round(first, 3),
        "first_finding": w["first_line"],
        "readme_commands_seconds": round(total, 3),
        "venv_seconds": round(venv_seconds, 3),
        "steps": w["steps"],
        "quickstart_commands": len(cmds),
        "install_source": "wheel built from this checkout, installed --no-index",
        "machine": {
            "system": platform.system(),
            "release": platform.release(),
            "machine": platform.machine(),
            "processor": platform.processor() or None,
            "cpu_count": os.cpu_count(),
            "python": platform.python_version(),
        },
    }
    text = json.dumps(result, indent=2)
    print(text)
    if out_path:
        with open(out_path, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
    return 0 if first is not None else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--out", metavar="FILE", help="also write the JSON here")
    args = ap.parse_args(argv)
    return run(args.out)


if __name__ == "__main__":
    sys.exit(main())
