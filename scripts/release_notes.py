#!/usr/bin/env python3
"""Print one version's section of CHANGELOG.md, for a GitHub Release body.

    python3 scripts/release_notes.py 1.24.0                  # from ./CHANGELOG.md
    python3 scripts/release_notes.py v1.24.0 --changelog F   # from another copy
    git show v1.23.0:CHANGELOG.md | python3 scripts/release_notes.py 1.23.0 --changelog -

    python3 scripts/release_notes.py v2.3.0 --release        # the full Release body

--release wraps the section in the release template, in this order: the
tagline, the one-line demo, the upgrade lines, two or three highlights with the
demo GIF, then the changelog section. The highlights are the section's
"### Highlights" bullets when it has them, else the first sentence of its first
three Added / Changed / Fixed bullets. Everything comes from the changelog and
the version; nothing is typed by hand at release time.

Exit 1 when the changelog has no "## [<version>]" heading. Stdlib only.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def notes(changelog: str, version: str) -> str:
    version = version[1:] if version.startswith("v") else version
    heading = re.compile(r"^## \[(?P<v>[^\]]+)\]", re.M)
    marks = list(heading.finditer(changelog))
    for i, m in enumerate(marks):
        if m.group("v") == version:
            end = marks[i + 1].start() if i + 1 < len(marks) else len(changelog)
            body = changelog[m.end():end]
            # drop the rest of the heading line (" - 2026-12-01") and link refs
            body = body.split("\n", 1)[1] if "\n" in body else ""
            body = re.sub(r"(?m)^\[[^\]]+\]: \S+\s*$", "", body)
            return body.strip() + "\n"
    raise LookupError(f"no '## [{version}]' section in the changelog")


TAGLINE = "Your voice agent talks over people. hotato has the timestamps."
REPO = "attenlabs/hotato"
_HIGHLIGHT_KINDS = ("Added", "Changed", "Fixed")


def _subsections(body: str) -> list[tuple[str, list[str]]]:
    """(heading, bullets) for each "### Heading" in a changelog section."""
    out: list[tuple[str, list[str]]] = []
    for line in body.splitlines():
        if line.startswith("### "):
            out.append((line[4:].strip(), []))
        elif out and line.startswith("- "):
            out[-1][1].append(line[2:].strip())
        elif out and out[-1][1] and line.startswith("  ") and line.strip():
            out[-1][1][-1] += " " + line.strip()
    return out


def _first_sentence(text: str) -> str:
    # a full stop followed by a space and a capital or a backtick ends it
    m = re.search(r"\.\s+(?=[A-Z`])", text)
    return text[:m.end()].strip() if m else text.strip()


def highlights(body: str, n: int = 3) -> list[str]:
    subs = _subsections(body)
    for heading, bullets in subs:
        if heading.lower() == "highlights" and bullets:
            return bullets[:n]
    picked: list[str] = []
    for kind in _HIGHLIGHT_KINDS:
        for heading, bullets in subs:
            if heading == kind:
                picked.extend(_first_sentence(b) for b in bullets)
    return picked[:n]


def release_body(changelog: str, version: str) -> str:
    version = version[1:] if version.startswith("v") else version
    body = notes(changelog, version)
    lines = [
        f"**{TAGLINE}**",
        "",
        "```bash",
        "uvx hotato check --demo --brief",
        "```",
        "",
        "**Upgrade**",
        "",
        "```bash",
        f"pip install -U hotato=={version}",
        "```",
        "",
        f"GitHub Action: `uses: {REPO}@v{version}` · MCP server: `uvx hotato-mcp`",
        "",
    ]
    picks = highlights(body)
    if picks:
        lines += ["**In this release**", ""] + [f"- {h}" for h in picks] + [""]
    lines += [
        "![hotato check finds the talk-over on the bundled call, then pin and prove]"
        f"(https://raw.githubusercontent.com/{REPO}/v{version}/docs/media/hotato-check-demo.gif)",
        "",
        "## Changelog",
        "",
        body.rstrip(),
        "",
        "The SBOMs (CycloneDX, one per dependency profile) are in the attached "
        f"`hotato-{version}-sbom.zip`.",
    ]
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("version", help="1.24.0 or v1.24.0")
    ap.add_argument("--changelog", default=str(REPO_ROOT / "CHANGELOG.md"),
                    help="changelog path, or - for stdin")
    ap.add_argument("--release", action="store_true",
                    help="print the full GitHub Release body (the template around the section)")
    args = ap.parse_args(argv)
    text = sys.stdin.read() if args.changelog == "-" else Path(args.changelog).read_text(encoding="utf-8")
    try:
        sys.stdout.write(release_body(text, args.version) if args.release
                         else notes(text, args.version))
    except LookupError as exc:
        print(exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
