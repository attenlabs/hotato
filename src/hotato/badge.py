"""``hotato badge``: a README badge from a result hotato already wrote.

Reads one machine result -- ``hotato prove --contracts DIR --format json``
(``hotato.proof.v1``), ``hotato contract verify --format json``
(``contract-verify``), ``hotato suite run`` (``hotato.suite-run``) or ``hotato
test run`` (``hotato.test-run``); the GitHub Action's ``suite-result`` output is
one of these -- and writes a shields.io *endpoint* JSON into the user's own
repository::

    {"color": "green", "label": "voice tested",
     "message": "hotato 12/12 pass", "schemaVersion": 1}

That green "voice tested" form is only for a replay (the pinned caller was
replayed against the agent). A stored clip that was only re-scored reads
``stored clip | hotato 12/12 re-scored`` in grey (red when it fails), and an
empty set reads ``hotato | no contracts``; see ``hotato.evidence_mode``.

shields.io reads that file from the repository's raw URL, so the badge is
hosted by the user's own repository and shields.io; hotato hosts nothing and
this module makes no network call. The README snippet is derived from the git
remote (a GitHub remote maps to ``raw.githubusercontent.com``); any other host
needs ``--url``. Output is deterministic: a pure function of the result file,
the output path and the repository's remote and branch.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from typing import Any, Dict, Optional, Tuple
from urllib.parse import quote

from . import errors as _errors
from . import evidence_mode as _evidence_mode

LABEL = "voice tested"
FROZEN_LABEL = "stored clip"
LINK = "https://hotato.dev/?utm_source=badge"
DEFAULT_OUT = ".github/badges/hotato.json"

_GITHUB_REMOTE = re.compile(
    r"^(?:https?://(?:[^@/]+@)?github\.com/|ssh://git@github\.com/|git@github\.com:)"
    r"(?P<owner>[A-Za-z0-9_.-]+)/(?P<repo>[A-Za-z0-9_.-]+?)(?:\.git)?/?$"
)


def _count_result(doc: Dict[str, Any]) -> Tuple[int, int, bool]:
    """``(passed, total, ok)`` for one machine result; ``ok`` is the gate."""
    kind = doc.get("kind")
    exit_code = doc.get("exit_code")
    if doc.get("schema_version") == "hotato.proof.v1":
        # `hotato prove --format json`: the contracts lane's counts
        lane = next((ln for ln in doc.get("lanes") or [] if ln.get("lane") == "contracts"), None) or {}
        counts = lane.get("counts") or {}
        total = int(counts.get("contracts") or 0)
        passed = int(counts.get("passed") or 0)
        if exit_code is None:
            exit_code = 0 if doc.get("overall") == "pass" else 1
    elif kind == "contract-verify":
        results = doc.get("results") or []
        total = len(results)
        passed = sum(
            1 for r in results
            if r.get("passed") is True
            and r.get("authenticity") != "tampered"
            and (r.get("assertions") or {}).get("exit_code", 0) == 0
        )
    elif kind == "hotato.suite-run":
        counts = doc.get("counts") or {}
        total = int(counts.get("tests") or 0)
        passed = int(counts.get("passed_tests") or 0)
    elif kind == "hotato.test-run":
        results = (doc.get("assertions") or {}).get("results") or []
        total = len(results)
        passed = sum(1 for r in results if r.get("status") == "PASS")
    else:
        raise ValueError(
            f"not a hotato result this command reads (kind={kind!r}); pass the "
            "JSON from `hotato prove --contracts DIR --format json`, `hotato contract verify --format json`, `hotato suite "
            "run`, or a saved test run (the GitHub Action's suite-result)")
    if not isinstance(exit_code, int):
        raise ValueError("the result carries no integer exit_code")
    ok = exit_code == 0 and passed == total and total > 0
    return passed, total, ok


def badge_json(doc: Dict[str, Any]) -> Dict[str, Any]:
    """The shields.io endpoint document for one machine result."""
    passed, total, ok = _count_result(doc)
    mode = _evidence_mode.of(doc)
    if mode == _evidence_mode.DEMO:
        return {"schemaVersion": 1, "label": f"demo {passed}/{total}",
                "message": _evidence_mode.LINE[mode], "color": "lightgrey" if ok else "red"}
    if doc.get("agent_tested") is False and mode is None:
        return {"schemaVersion": 1, "label": "offline suite",
                "message": f"hotato {passed}/{total}", "color": "lightgrey" if ok else "red"}
    if mode == _evidence_mode.NONE and total:
        return {"schemaVersion": 1, "label": "hotato",
                "message": "no recording scored", "color": "red"}
    if mode == _evidence_mode.NONE or (mode is None and doc.get("schema_version") == "hotato.proof.v1"):
        return {"schemaVersion": 1, "label": "hotato",
                "message": "no contracts", "color": "lightgrey"}
    if mode == _evidence_mode.FROZEN:
        # A stored clip re-scored: the agent was not run, so never green and
        # never "voice tested". A failing re-score is still red.
        return {"schemaVersion": 1, "label": FROZEN_LABEL,
                "message": f"hotato {passed}/{total} re-scored",
                "color": "lightgrey" if ok else "red"}
    return {
        "schemaVersion": 1,
        "label": LABEL,
        "message": f"hotato {passed}/{total} pass",
        "color": "green" if ok else "red",
    }


def _git(args, cwd: str) -> Optional[str]:
    try:
        out = subprocess.run(
            ["git", *args], cwd=cwd, capture_output=True, text=True,
            timeout=10, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    return out.stdout.strip() or None


def github_raw_url(out_path: str, *, branch: Optional[str] = None) -> Optional[str]:
    """The raw.githubusercontent.com URL of ``out_path`` from the ``origin``
    remote of the repository that holds it, or ``None`` when that cannot be
    derived (not a git checkout, no origin, or a host other than GitHub).
    Local only: reads git config and refs, never the network."""
    folder = os.path.dirname(os.path.abspath(out_path)) or "."
    while not os.path.isdir(folder):
        folder = os.path.dirname(folder)
    top = _git(["rev-parse", "--show-toplevel"], folder)
    remote = _git(["config", "--get", "remote.origin.url"], folder)
    if not top or not remote:
        return None
    m = _GITHUB_REMOTE.match(remote)
    if not m:
        return None
    if branch is None:
        head = _git(["symbolic-ref", "--short", "refs/remotes/origin/HEAD"], folder)
        if head and head.startswith("origin/"):
            branch = head[len("origin/"):]
        else:
            branch = _git(["symbolic-ref", "--short", "HEAD"], folder) or "main"
    rel = os.path.relpath(os.path.realpath(os.path.abspath(out_path)),
                          os.path.realpath(top))
    if rel.startswith(".."):
        return None
    rel = rel.replace(os.sep, "/")
    return (f"https://raw.githubusercontent.com/{m.group('owner')}/"
            f"{m.group('repo')}/{quote(branch)}/{quote(rel)}")


def readme_snippet(raw_url: str) -> str:
    """The README Markdown for the badge."""
    return (f"[![hotato contracts](https://img.shields.io/endpoint?url="
            f"{quote(raw_url, safe='')})]({LINK})")


def render(result_path: str) -> str:
    """The endpoint JSON text (sorted keys, trailing newline)."""
    with _errors.open_regular(result_path, "r", encoding="utf-8") as fh:
        try:
            doc = json.load(fh)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{result_path} is not JSON ({exc.msg})") from None
    if not isinstance(doc, dict):
        raise ValueError(f"{result_path} is not a hotato result object")
    return json.dumps(badge_json(doc), indent=2, sort_keys=True) + "\n"
