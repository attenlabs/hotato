"""Write the README badge JSON from the gate's machine result (opt-in step,
``badge: <path>``). Standalone and FAIL-OPEN: every missing precondition (no
result, a bad path, an unreadable result) prints a note and exits 0, so the
badge can never change the gate's exit code.

The badge code is the pinned Action revision's own ``hotato.badge`` (imported
from ``<action path>/src``), whatever ``hotato-version`` the gate ran, so an
older exact pin still gets a badge. No network call; the JSON lands in the
workspace and committing it stays the workflow's choice.

Inputs, all from the environment (never shell-evaluated):

* ``HOTATO_BADGE_OUT``     -- workspace-relative path to write.
* ``HOTATO_BADGE_RESULT``  -- workspace-relative machine result (the gate's
  ``suite-result`` output).
* ``HOTATO_BADGE_BRANCH``  -- branch for the raw URL (the default branch).
* ``HOTATO_ACTION_PATH``, ``GITHUB_WORKSPACE``, ``GITHUB_REPOSITORY``,
  ``GITHUB_OUTPUT``, ``GITHUB_STEP_SUMMARY``.
"""

from __future__ import annotations

import os
import sys


def _env(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def _inside(workspace: str, rel: str) -> str:
    if not rel or os.path.isabs(rel):
        raise ValueError(f"{rel!r} is not a workspace-relative path")
    full = os.path.realpath(os.path.join(workspace, rel))
    if os.path.commonpath([full, workspace]) != workspace:
        raise ValueError(f"{rel!r} leaves the workspace")
    return full


def _append(env_name: str, text: str) -> None:
    path = _env(env_name)
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(text)


def main() -> int:
    try:
        workspace = os.path.realpath(_env("GITHUB_WORKSPACE") or os.getcwd())
        out_rel, result_rel = _env("HOTATO_BADGE_OUT"), _env("HOTATO_BADGE_RESULT")
        out = _inside(workspace, out_rel)
        result = _inside(workspace, result_rel)
        sys.path.insert(0, os.path.join(_env("HOTATO_ACTION_PATH"), "src"))
        from hotato import badge  # the pinned revision's own code

        text = badge.render(result)
        os.makedirs(os.path.dirname(out), exist_ok=True)
        with open(out, "w", encoding="utf-8") as fh:
            fh.write(text)
        rel = os.path.relpath(out, workspace).replace(os.sep, "/")
        snippet = ""
        repo, branch = _env("GITHUB_REPOSITORY"), _env("HOTATO_BADGE_BRANCH") or "main"
        if repo:
            raw = f"https://raw.githubusercontent.com/{repo}/{branch}/{rel}"
            snippet = badge.readme_snippet(raw)
        _append("GITHUB_OUTPUT", f"badge={rel}\n")
        print(f"hotato: wrote badge JSON {rel}")
        if snippet:
            print(snippet)
            _append("GITHUB_STEP_SUMMARY",
                    f"\nREADME badge (commit `{rel}` to `{branch}`):\n\n"
                    f"```markdown\n{snippet}\n```\n")
    except Exception as exc:  # fail-open by contract
        print(f"hotato: badge not written ({exc})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
