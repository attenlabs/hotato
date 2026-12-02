"""Positioning lockstep: the product's promise line must agree across every surface.

The TOTAL-QA congruence audit (2026-07-13) found the canonical description split
across surfaces. test_version_lockstep guards version NUMBERS; this guards the
POSITIONING COPY so they can never drift apart again.

The invariant (2026-07-24 front-door repositioning): every user-facing surface
leads with the promise "Find what broke in your agent calls. Pin it so it never
ships again." (local call forensics and regression guards for AI agents), and
NONE of them still leads with a retired product definition (turn-taking eval,
flight recorder, conversation QA for voice agents, regression testing for voice
agents, the vague "AI engineering platform", or the 2026-07-22 "local-first
testing and observability" identity). The turn-taking wedge survives as a
capability/example, not as the product's identity.
"""
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parent.parent

# (surface path, the text region to check). Each region MUST carry the promise
# and MUST NOT reintroduce a retired product definition.
_SURFACES = [
    ("README.md", 4000),
    ("llms.txt", 2000),
    ("server.json", 1200),
    ("pyproject.toml", 4000),
    ("CITATION.cff", 1200),
    ("src/hotato/__init__.py", 1200),
    ("src/hotato/cli.py", 4200),
]

# The canonical promise line every surface must carry.
_POSITIONING = "find what broke in your agent calls. pin it and ci stays red until you fix it."

# Retired product DEFINITIONS that must not survive as the lead identity. These
# are exact product-definition phrases, not the individual words -- "voice",
# "conversation", and "turn-taking" all still appear legitimately as the wedge.
_RETIRED = [
    "the open turn-taking eval for voice agents",
    "flight recorder for production voice agents",
    "Offline turn-taking analysis and regression evidence for dual-channel",
    "conversation QA for voice agents",
    "regression testing for voice agents",
    "AI engineering platform",
    "local-first testing and observability for AI agents",
]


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
        full = (ROOT / rel).read_text(encoding="utf-8").lower()
        if _POSITIONING not in full:
            missing.append(rel)
    assert not missing, (
        "these surfaces no longer carry the promise 'Find what broke in your "
        "agent calls. Pin it so it never ships again.' (positioning drift): "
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
        "reposition it to the promise 'Find what broke in your agent calls. "
        f"Pin it so it never ships again.': {hits}")


# The canonical tagline (2026-11-30 platform-first README). The site's lockstep
# gate reads it from the README's bold line right under the `# hotato` heading.
_TAGLINE = ("Open-source voice agent testing and monitoring: simulate, evaluate, "
            "monitor, gate CI. Free to self-host, hosted when you want it.")

_TAGLINE_SURFACES = [
    "README.md",
    "README.pypi.md",
    "llms.txt",
    "AGENTS.md",
    "plugins/hotato/skills/hotato/SKILL.md",
    "docs/README.md",
]


def test_readme_tagline_sits_in_the_canonical_slot():
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    m = re.search(r"(?m)^# hotato\n\n\*\*(.+?)\*\*$", text)
    assert m, "README lost the bold tagline line under '# hotato'"
    assert m.group(1) == _TAGLINE


def test_llms_txt_leads_with_the_tagline():
    lines = (ROOT / "llms.txt").read_text(encoding="utf-8").splitlines()
    assert lines[2] == f"> {_TAGLINE}"


def test_every_surface_carries_the_tagline():
    missing = [rel for rel in _TAGLINE_SURFACES
               if _TAGLINE not in (ROOT / rel).read_text(encoding="utf-8")]
    assert not missing, f"these surfaces lost the canonical tagline: {missing}"


def test_readme_leads_with_the_platform_grid():
    head = _head("README.md", 4000)
    for area in ("Scores calls", "Gates CI", "Monitors production", "Simulates callers",
                 "Console", "MCP for coding agents", "Atlas"):
        assert f"- **{area}" in head, f"README feature list lost the {area!r} row"


def test_the_five_dimensions_are_named_consistently():
    # The canonical dimension vocabulary appears wherever the SCORING MODEL is
    # described. llms.txt is deliberately excluded: since the 2026-07-25 front-door
    # cut it leads with the shipped loop (autopsy / scan / <stack> health / pin /
    # prove) and the four-tier evidence contract, and names the dimensions nowhere,
    # so pinning them there would re-introduce the retired testing-platform frame.
    for rel, n in [("README.md", 4000),
                   ("src/hotato/__init__.py", 1200)]:
        head = _head(rel, n).lower()
        for dim in ("outcome", "policy", "conversation", "speech", "reliability"):
            assert dim in head, f"{rel} omits the '{dim}' dimension from its lead"
