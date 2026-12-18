"""A GitHub Release goes public only after PyPI serves the version of both packages.

release.yml (the tag push) builds the Release as a draft with its files and never
publishes it. The last job of publish-pypi-oidc.yml publishes the draft, after both
PyPI uploads and a look at PyPI's JSON API. Text checks only, no PyYAML.
"""
from __future__ import annotations

import os
import re

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORKFLOWS = os.path.join(ROOT, ".github", "workflows")
REPO_GUARD = "github.repository == 'attenlabs/hotato'"


def _text(name):
    path = os.path.join(WORKFLOWS, name)
    if not os.path.exists(path):
        pytest.skip("no workflow files present (minimal sdist?)")
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def _jobs(text):
    """{job name: job text} for the two-space-indented keys under `jobs:`."""
    body = text[text.index("\njobs:\n") + len("\njobs:\n"):]
    parts = re.split(r"(?m)^  ([A-Za-z0-9_-]+):\s*$", body)
    return dict(zip(parts[1::2], parts[2::2]))


def _needs(job):
    m = re.search(r"(?m)^    needs:\s*(.+)$", job)
    if not m:
        return set()
    return {n.strip() for n in m.group(1).strip("[] ").split(",") if n.strip()}


def _permissions(block):
    """The `permissions:` mapping of a job (4-space key) or a workflow (top-level key)."""
    m = re.search(r"(?m)^( *)permissions:\s*\n((?:\1  \S.*\n)+)", block)
    assert m, "no permissions block"
    return {k.strip(): v.split("#")[0].strip()
            for k, v in (line.split(":", 1) for line in m.group(2).splitlines())}


def _steps(job):
    """Run text and name of every step, in order."""
    return re.split(r"(?m)^      - ", job)[1:]


def test_release_yml_never_publishes_the_release():
    text = _text("release.yml")
    assert "--draft=false" not in text
    assert "gh release edit" not in text, "release.yml may not change a Release, only create a draft"
    assert re.search(r"gh release create [^\n]*--draft", text)
    job = _jobs(text)["github-release"]
    assert "gh release upload" in job and "--clobber" in job
    # a re-run on a public Release only checks its files
    assert 'if [ "$state" = false ]' in job and "exit \"$missing\"" in job


def test_publish_workflow_makes_the_release_public_only_after_both_uploads():
    jobs = _jobs(_text("publish-pypi-oidc.yml"))
    publish, release = jobs["publish"], jobs["github-release"]
    assert {"publish", "build-and-verify"} <= _needs(release)
    uploads = [s for s in _steps(publish) if "pypa/gh-action-pypi-publish@" in s]
    assert [re.search(r"packages-dir:\s*(\S+)", s).group(1) for s in uploads] == ["dist/", "dist-mcp/"]
    # nothing else in the workflow touches the Release
    for name, job in jobs.items():
        if name != "github-release":
            assert "gh release" not in job, name


def test_publish_workflow_checks_pypi_for_both_packages_first():
    release = _jobs(_text("publish-pypi-oidc.yml"))["github-release"]
    steps = _steps(release)
    pypi = next(i for i, s in enumerate(steps) if "https://pypi.org/pypi/${pkg}/${VERSION}/json" in s)
    flip = next(i for i, s in enumerate(steps) if "--draft=false" in s)
    assert pypi < flip
    assert re.search(r"for pkg in hotato hotato-mcp; do", steps[pypi])
    assert "exit 1" in steps[pypi], "a version missing on PyPI must stop the job"
    # the version PyPI reports, and that it has files
    assert 'd["info"]["version"] == os.environ["VERSION"]' in steps[pypi] and 'd["urls"]' in steps[pypi]


def test_publishing_the_draft_is_a_no_op_when_public_and_waits_for_every_file():
    release = _jobs(_text("publish-pypi-oidc.yml"))["github-release"]
    flip = next(s for s in _steps(release) if "--draft=false" in s)
    public = flip.index('if [ "$state" = false ]')
    assert "exit 0" in flip[public:flip.index("fi", public)]
    assert public < flip.index("gh release edit")
    for want in ('"hotato-$VERSION-*.whl"', '"hotato-$VERSION.tar.gz"', '"hotato_mcp-$VERSION-*.whl"',
                 '"hotato_mcp-$VERSION.tar.gz"', '"hotato-$VERSION-sbom.zip"'):
        assert want in flip
    # only the highest version tag becomes Latest, as release.yml did before
    assert "sort -V | tail -1" in flip and "latest=--latest=false" in flip
    assert 'gh release edit "$tag" --draft=false "$latest"' in flip


def test_permissions_are_minimal_per_job():
    for name in ("release.yml", "publish-pypi-oidc.yml"):
        text = _text(name)
        assert _permissions(text[:text.index("\njobs:\n")]) == {"contents": "read"}, name
    rel = _jobs(_text("release.yml"))
    pub = _jobs(_text("publish-pypi-oidc.yml"))
    assert _permissions(rel["github-release"]) == {"contents": "write"}
    assert _permissions(pub["github-release"]) == {"contents": "write"}
    assert _permissions(pub["publish"]) == {"contents": "read", "id-token": "write", "attestations": "write"}
    assert _permissions(pub["build-and-verify"]) == {"contents": "read", "actions": "read"}
    for jobs in (rel, pub):
        for name, job in jobs.items():
            if "permissions:" not in job:
                continue
            perms = _permissions(job)
            if name != "publish":
                assert "id-token" not in perms, name
            if name != "github-release":
                assert perms.get("contents") != "write", name


def test_release_jobs_keep_the_repository_guard():
    for name in ("release.yml", "publish-pypi-oidc.yml"):
        job = _jobs(_text(name))["github-release"]
        m = re.search(r"(?m)^    if:\s*(.+)$", job)
        assert m and REPO_GUARD in m.group(1) and "startsWith(github.ref, 'refs/tags/v')" in m.group(1), name
