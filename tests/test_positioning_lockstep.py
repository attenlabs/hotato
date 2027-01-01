"""Positioning lockstep: the product's promise line must agree across every surface.

The TOTAL-QA congruence audit (2026-07-13) found the canonical description split
across surfaces. test_version_lockstep guards version NUMBERS; this guards the
POSITIONING COPY so they can never drift apart again.

The invariant (voice and copy deck, 11 Dec 2026): every user-facing surface
carries the statement "Your voice agent talks over people. hotato has the
timestamps." and the line "It finds where on your real calls, names the setting
to change, and replays the caller against your agent in CI.", and NONE of them still leads with a retired product definition (turn-taking eval, flight recorder,
conversation QA for voice agents, the vague "AI engineering platform", the
2026-07-22 "local-first testing and observability" identity, the 2026-07-24
promise, the 2026-11-30 platform-first tagline, the 2026-12-03 "Regression
tests for voice agents" tagline or the 2026-12-10 category headline). The PyPI
summary in pyproject.toml leads with search words instead of the statement. The README's front page is the Find / Pin /
Prove loop.
"""
import pathlib
import re

from hotato.scan import DEFAULT_MIN_GAP_SEC

ROOT = pathlib.Path(__file__).resolve().parent.parent

# (surface path, the text region to check). Each region MUST carry the promise
# and MUST NOT reintroduce a retired product definition.
_SURFACES = [
    ("README.md", 4000),
    ("llms.txt", 2000),
    ("pyproject.toml", 4000),
    ("CITATION.cff", 1200),
    ("src/hotato/__init__.py", 1200),
    ("src/hotato/cli.py", 4200),
]

# The canonical statement every surface must carry.
_POSITIONING = "your voice agent talks over people. hotato has the timestamps."

# Retired product DEFINITIONS that must not survive as the lead identity. These
# are exact product-definition phrases, not the individual words -- "voice",
# "conversation", and "turn-taking" all still appear legitimately as the wedge.
_RETIRED = [
    "the open turn-taking eval for voice agents",
    "flight recorder for production voice agents",
    "Offline turn-taking analysis and regression evidence for dual-channel",
    "conversation QA for voice agents",
    "AI engineering platform",
    "local-first testing and observability for AI agents",
    "Find what broke in your agent calls. Pin it and CI stays red until you fix it.",
    "Open-source voice agent testing and monitoring: simulate, evaluate, monitor, gate CI.",
    "Regression tests for voice agents. Find the calls where your voice agent broke. Keep them fixed.",
    "The open-source test suite for voice agents.",
    "Your voice agent cuts callers off.",
]

# Surfaces that lead with search words (a package index summary), so they are
# held to the retired list but not to the statement.
_SEARCH_LED = {"pyproject.toml"}


def _head(rel, n):
    # The lead is the prose, so a centred banner/badge block at the top of a
    # Markdown surface does not count against the window: adding a badge must
    # never push the five dimensions out of the README's lead.
    text = (ROOT / rel).read_text(encoding="utf-8")
    if text.lstrip().startswith('<div align="center">'):
        end = text.find("</div>")
        if end != -1:
            text = text[end + len("</div>"):]
    return text[:n]


def test_every_surface_says_the_promise():
    missing = []
    for rel, _n in _SURFACES:
        if rel in _SEARCH_LED:
            continue
        full = (ROOT / rel).read_text(encoding="utf-8").lower()
        if _POSITIONING not in full:
            missing.append(rel)
    assert not missing, (
        "these surfaces no longer carry the statement 'Your voice agent talks "
        "over people. hotato has the timestamps.' (positioning drift): "
        f"{missing}")


def test_no_surface_leads_with_a_retired_product_definition():
    hits = []
    for rel, _n in _SURFACES:
        full = (ROOT / rel).read_text(encoding="utf-8")
        for phrase in _RETIRED:
            if phrase in full:
                hits.append(f"{rel}: {phrase!r}")
    assert not hits, (
        "a surface still leads with a retired product definition; "
        f"reposition it to the 2.0 pitch: {hits}")


# The canonical pitch (11 Dec 2026): one statement + one line (the hero rule). The
# site's lockstep gate reads the statement from the README's bold line right
# under the `# hotato` heading, and the line from the paragraph after it.
_STATEMENT = "Your voice agent talks over people. hotato has the timestamps."
_LINE = ("It finds where on your real calls, names the setting to check, "
         "and replays the caller against your agent in CI.")
_TAGLINE = f"{_STATEMENT} {_LINE}"

# The README (and its PyPI build) lead with the statement as the bold tagline;
# the Find / Pin / Prove loop line is the paragraph after it.
_README_HEADLINE = _STATEMENT

_TAGLINE_SURFACES = [
    "llms.txt",
    "AGENTS.md",
    "docs/README.md",
]


def test_readme_headline_sits_in_the_canonical_slot():
    for rel in ("README.md", "README.pypi.md"):
        text = (ROOT / rel).read_text(encoding="utf-8")
        m = re.search(r"(?m)^# hotato\n\n\*\*(.+?)\*\*\n\n(.+)$", text)
        assert m, f"{rel} lost the bold headline under '# hotato'"
        assert m.group(1) == _README_HEADLINE


def test_llms_txt_leads_with_the_tagline():
    lines = (ROOT / "llms.txt").read_text(encoding="utf-8").splitlines()
    # line 3 names the category (open-source testing for voice agents); the
    # tagline follows within the first five lines
    assert lines[2].startswith("> hotato is an open-source (MIT)")
    assert f"> {_TAGLINE}" in lines[:5]


def test_every_surface_carries_the_tagline():
    missing = [rel for rel in _TAGLINE_SURFACES
               if _STATEMENT not in (ROOT / rel).read_text(encoding="utf-8")
               or _LINE not in (ROOT / rel).read_text(encoding="utf-8")]
    assert not missing, f"these surfaces lost the canonical tagline: {missing}"


def test_readme_leads_with_the_five_step_first_run():
    # the quickstart is the first run (decision 1 of the 7 Dec 2026 reshape):
    # install, the demo, then Find, Pin, Prove, ending at the GitHub Action
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    loop = text.index("## Quickstart")
    end = text.index("\n## ", loop + 1)
    steps = re.findall(r"^\d\. \*\*([A-Za-z ]+)\.\*\*", text[loop:end], re.M)
    assert steps == ["Install", "Try the demo", "Find", "Pin", "Prove"], steps
    assert "attenlabs/hotato@v" in text[loop:end], "the quickstart lost the GitHub Action"
    assert "under a minute" in text[loop:end]
    # 2.0.0 is the core: the platform rows moved to a private repo
    for area in ("Scores calls", "Monitors production",
                 "Local viewer", "MCP for coding agents"):
        assert f"- **{area}" not in text, f"README still sells {area!r}"




def test_package_summary_names_the_limit_for_a_slow_reply():
    # A reply is reported as slow from about DEFAULT_MIN_GAP_SEC of silence
    # ("about": a reply just past it can go unreported), so the package
    # summary names that limit and follows it when the default changes.
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    summary = next(line for line in text.splitlines()
                   if line.startswith("description = "))
    agreed = f"replies slower than about {DEFAULT_MIN_GAP_SEC:g} seconds"
    assert agreed in summary, summary
