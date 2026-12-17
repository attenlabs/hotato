"""Exit 0 only when the `tests` workflow is green for this commit on this release tag.

Used by the two workflows that put a release out:

- publish-pypi-oidc.yml asks once, before it builds anything, and stops when the answer
  is not "success";
- release.yml starts from the same tag push as the tests, so it waits (--wait MINUTES)
  before it creates the GitHub Release.

`tests` waits for neither of them, so nothing can wait in a circle. The newest run counts.
A red run that is re-run and turns green counts as green; then re-run the job that stopped.

Reads GITHUB_REPOSITORY, GITHUB_REF and GITHUB_SHA, and asks GitHub through its command
line tool (GH_TOKEN with `actions: read`). --version X.Y.Z also requires the tag to be
exactly vX.Y.Z.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time

WORKFLOW = "tests.yml"
EVENTS = ("push", "workflow_dispatch")   # both run the full lane on a tag
TAG_RE = re.compile(r"^refs/tags/(v\d+\.\d+\.\d+[A-Za-z0-9.+-]*)$")


def release_tag(ref: str, version: str = "") -> str:
    """The tag `ref` names, or SystemExit when this is not a run of a release tag."""
    m = TAG_RE.match(ref)
    if not m:
        raise SystemExit(f"error: started from {ref or 'no ref'}, not from a release tag (vX.Y.Z)")
    if version and m.group(1) != "v" + version:
        raise SystemExit(f"error: started from tag {m.group(1)}, but the version asked for "
                         f"is {version}")
    return m.group(1)


def newest_run(runs, sha: str, tag: str):
    """The newest `tests` run of this commit on this tag, or None."""
    mine = [r for r in runs if r["head_sha"] == sha and r["head_branch"] == tag
            and r["event"] in EVENTS]
    return max(mine, key=lambda r: r["created_at"], default=None)


def fetch(repo: str, sha: str):
    path = f"repos/{repo}/actions/workflows/{WORKFLOW}/runs?head_sha={sha}&per_page=50"
    out = subprocess.run(["gh", "api", path], capture_output=True, text=True, timeout=60)
    if out.returncode:
        raise RuntimeError(out.stderr.strip() or "the request failed")
    return json.loads(out.stdout)["workflow_runs"]


def check(get, sha: str, tag: str, wait_s: float, *, sleep=time.sleep,
          now=time.monotonic) -> int:
    end = now() + wait_s
    while True:
        try:
            run = newest_run(get(), sha, tag)
            state = "there is no run yet" if run is None else f"the run is {run['status']}"
        except (RuntimeError, OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
            run, state = None, f"GitHub did not answer ({exc})"
        if run is not None and run["status"] == "completed":
            print(f"tests on {tag} at {sha[:12]}: {run['conclusion']} {run['html_url']}")
            return 0 if run["conclusion"] == "success" else 1
        if now() >= end:
            print(f"error: tests on {tag} at {sha[:12]} are not green: {state}", file=sys.stderr)
            return 1
        print(f"waiting for tests on {tag}: {state}", flush=True)
        sleep(30)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--version", default="", help="the tag has to be vVERSION")
    p.add_argument("--wait", type=float, default=0, metavar="MINUTES",
                   help="wait this long for the run to end (default: ask once)")
    a = p.parse_args(argv)
    tag = release_tag(os.environ.get("GITHUB_REF", ""), a.version)
    repo, sha = os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_SHA"]
    return check(lambda: fetch(repo, sha), sha, tag, a.wait * 60)


if __name__ == "__main__":
    sys.exit(main())
