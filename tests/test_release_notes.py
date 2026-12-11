"""scripts/release_notes.py: the changelog section, and the --release template
release.yml wraps around it (tagline, demo line, upgrade lines, highlights,
the changelog), with the SBOMs zipped into one asset."""
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import release_notes  # noqa: E402

CHANGELOG = """# Changelog

## [Unreleased]

## [9.1.0](https://example.invalid/compare) (2026-12-11)

### Documentation
- A docs line.

### Added
- `--brief` on check. More detail follows here.
- A second addition.

### Fixed
- A fix. With detail.
- Another fix.

## [9.0.0](https://example.invalid/compare) (2026-12-01)

### Highlights
- The one that matters.

### Added
- Something else.
"""


def test_section_only_by_default():
    out = release_notes.notes(CHANGELOG, "v9.1.0")
    assert out.startswith("### Documentation")
    assert "## [9.0.0]" not in out


def test_release_body_runs_in_the_plan_order():
    body = release_notes.release_body(CHANGELOG, "v9.1.0")
    order = [
        f"**{release_notes.TAGLINE}**",
        "uvx hotato check --demo --brief",
        "pip install -U hotato==9.1.0",
        "uses: attenlabs/hotato@v9.1.0",
        "**In this release**",
        "/v9.1.0/docs/media/hotato-check-demo.gif",
        "## Changelog",
        "### Documentation",
        "hotato-9.1.0-sbom.zip",
    ]
    at = [body.index(s) for s in order]
    assert at == sorted(at), order


def test_highlights_take_first_sentences_of_added_then_fixed():
    body = release_notes.notes(CHANGELOG, "9.1.0")
    assert release_notes.highlights(body) == [
        "`--brief` on check.", "A second addition.", "A fix."]


def test_a_highlights_subsection_wins():
    body = release_notes.notes(CHANGELOG, "9.0.0")
    assert release_notes.highlights(body) == ["The one that matters."]


def test_the_tagline_is_the_readme_one():
    with open(os.path.join(ROOT, "README.md"), encoding="utf-8") as fh:
        assert f"**{release_notes.TAGLINE}**" in fh.read()


def test_cli_release_flag_and_missing_version(tmp_path):
    cl = tmp_path / "CHANGELOG.md"
    cl.write_text(CHANGELOG, encoding="utf-8")
    script = os.path.join(ROOT, "scripts", "release_notes.py")
    r = subprocess.run([sys.executable, script, "v9.1.0", "--release", "--changelog", str(cl)],
                       capture_output=True, text=True)
    assert r.returncode == 0 and r.stdout.startswith("**")
    r = subprocess.run([sys.executable, script, "1.0.0", "--changelog", str(cl)],
                       capture_output=True, text=True)
    assert r.returncode == 1


def test_release_workflow_uses_the_template_and_zips_the_sboms():
    with open(os.path.join(ROOT, ".github", "workflows", "release.yml"), encoding="utf-8") as fh:
        wf = fh.read()
    assert 'release_notes.py "$GITHUB_REF_NAME" --release' in wf
    assert "-sbom.zip" in wf and '"$SBOM_ZIP"' in wf
    assert "dist/*.cdx.json --clobber" not in wf
    # the sanity job still builds and uploads every SBOM as its artifact
    assert "dist/*.cdx.json\n          if-no-files-found: error" in wf
