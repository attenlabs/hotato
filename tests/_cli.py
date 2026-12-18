"""Run a CLI entry point with private stdout and stderr, even after chdir."""

import json
import os
import subprocess
import sys

from hotato import cli

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def run_cli(argv, *, entry=cli.main, env=None, **kwargs):
    """Return (exit code, stdout, stderr). Test entry points can install fakes
    in the child before calling main or _dispatch. Never redirect pytest's streams.
    """
    child = os.environ.copy()
    # An empty sys.path entry follows chdir; keep the test entry points importable.
    child["PYTHONPATH"] = os.pathsep.join([ROOT, *sys.path])
    child["PYTHONIOENCODING"] = "utf-8"
    for key, value in (env or {}).items():
        if value is None:
            child.pop(key, None)
        else:
            child[key] = value
    script = (
        "import json, sys\n"
        f"from {entry.__module__} import {entry.__name__} as entry\n"
        "sys.exit(entry(sys.argv[2:], **json.loads(sys.argv[1])))\n"
    )
    p = subprocess.run([sys.executable, "-c", script, json.dumps(kwargs), *argv],
                       capture_output=True, encoding="utf-8", env=child)
    # A crashing interpreter must not look like an expected verdict of 1.
    assert p.returncode >= 0 and "Traceback (most recent call last):" not in p.stderr, p.stderr
    return p.returncode, p.stdout, p.stderr


def cli_json(argv, *, entry=cli._dispatch):
    rc, out, err = run_cli([*argv, "--format", "json"], entry=entry)
    assert rc == 0, err or out
    return json.loads(out)
