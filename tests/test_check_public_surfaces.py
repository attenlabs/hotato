"""``scripts/check_public_surfaces.py``: the release-blocking public-surface
reconciliation gate.

Group A (local cross-source consistency) is exercised end to end against a
TEMP fake-repo layout: every in-repo surface that names the version is written
into a tmp tree, and the gate must (a) pass when they all agree and (b) FAIL
when any single source drifts. Group B is not unit-tested against the live
network here; only its pure parsing helper (``check_pypi_doc``) is asserted on
a fixture JSON, so no test ever performs I/O against pypi.org / hotato.dev.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SCRIPT = os.path.join(_ROOT, "scripts", "check_public_surfaces.py")


def _load_module():
    spec = importlib.util.spec_from_file_location("check_public_surfaces", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


cps = _load_module()

VERSION = "1.15.1"


def _write_fake_repo(root, *, version=VERSION, overrides=None):
    """Materialize a minimal repo layout naming ``version`` across every group-A
    surface. ``overrides`` maps a surface key to a REPLACEMENT version string so
    a single source can be drifted while the rest stay in lockstep."""
    overrides = overrides or {}

    def v(key):
        return overrides.get(key, version)

    root = str(root)
    (pkg := os.path.join(root, "src", "hotato"))  # noqa: F841
    os.makedirs(os.path.join(root, "src", "hotato"), exist_ok=True)

    with open(os.path.join(root, "pyproject.toml"), "w", encoding="utf-8") as fh:
        fh.write(f'[project]\nname = "hotato"\nversion = "{v("pyproject")}"\n')

    with open(os.path.join(root, "src", "hotato", "__init__.py"), "w",
              encoding="utf-8") as fh:
        fh.write(f'__version__ = "{v("init")}"\n')

    with open(os.path.join(root, "README.md"), "w", encoding="utf-8") as fh:
        fh.write(
            "# hotato\n\n```yaml\n"
            f"      - uses: attenlabs/hotato@v{v('readme_pin')}\n"
            "        with:\n"
            "          contracts: contracts/\n"
            f"          hotato-version: {v('readme_input')}\n"
            "```\n"
        )

    with open(os.path.join(root, "CHANGELOG.md"), "w", encoding="utf-8") as fh:
        fh.write(
            "# Changelog\n\n## [Unreleased]\n\n"
            f"## [{v('changelog')}] - 2026-07-22\n\n### Changed\n- stuff\n\n"
            "## [1.6.0] - 2026-01-01\n- older\n"
        )

    with open(os.path.join(root, "llms.txt"), "w", encoding="utf-8") as fh:
        fh.write(f"# hotato\n\n> some index text\n>\n> Version {v('llms')}\n")

    def dump(rel, doc):
        path = os.path.join(root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(doc, fh)

    dump("server.json", {
        "name": "io.github.attenlabs/hotato", "version": v("server"),
        "packages": [{"identifier": "hotato", "version": v("server_pkg")}],
    })
    dump(os.path.join("plugins", "hotato", ".claude-plugin", "plugin.json"),
         {"name": "hotato", "version": v("plugin")})
    dump(os.path.join(".claude-plugin", "marketplace.json"),
         {"name": "hotato", "plugins": [{"name": "hotato", "version": v("marketplace")}]})
    os.makedirs(os.path.join(root, "packages", "hotato-mcp"), exist_ok=True)
    with open(os.path.join(root, "packages", "hotato-mcp", "pyproject.toml"), "w",
              encoding="utf-8") as fh:
        fh.write(f'[project]\nname = "hotato-mcp"\nversion = "{v("mcp_pkg")}"\n')

    return root


def test_group_a_passes_when_all_sources_agree(tmp_path):
    root = _write_fake_repo(tmp_path)
    ok, lines = cps.run_group_a(cps.Path(root), VERSION)
    assert ok, "\n".join(lines)
    # Every file-backed source resolved to the shipped version (git tag is n/a
    # in a non-git tmp tree, which is not a failure).
    assert all("MISMATCH" not in line for line in lines)


@pytest.mark.parametrize(
    "drift_key",
    ["pyproject", "init", "readme_pin", "readme_input", "changelog", "llms",
     "server", "server_pkg", "plugin", "marketplace", "mcp_pkg"],
)
def test_group_a_fails_on_single_source_drift(tmp_path, drift_key):
    """A drift in ANY single in-repo surface must fail group A -- this is the
    whole point of the gate: a publisher signal cannot hide a stale source."""
    root = _write_fake_repo(tmp_path, overrides={drift_key: "9.9.9"})
    ok, lines = cps.run_group_a(cps.Path(root), VERSION)
    assert not ok, f"expected drift in {drift_key} to fail:\n" + "\n".join(lines)
    assert any("MISMATCH" in line for line in lines)


def test_group_a_git_tag_is_na_without_repo(tmp_path):
    """The git-tag source reports n/a (not a mismatch) when the tree is not a
    git checkout, so group A is clean pre-tag."""
    root = _write_fake_repo(tmp_path)
    rows = cps.collect_local_sources(cps.Path(root), VERSION)
    git_rows = [(label, val) for label, val in rows if "git tag" in label]
    assert git_rows and git_rows[0][1] is None


def test_read_changelog_top_skips_unreleased(tmp_path):
    root = _write_fake_repo(tmp_path)
    assert cps.read_changelog_top(cps.Path(root)) == VERSION


# --------------------------------------------------------------------------- #
# Group B: only the pure parsing helper, on a fixture JSON. No network.
# --------------------------------------------------------------------------- #
def _pypi_fixture(**over):
    doc = {
        "info": {
            "version": VERSION,
            "summary": "Regression tests for voice agents. Find the calls "
                       "where your voice agent broke. Keep them fixed.",
        },
        "urls": [{"filename": "hotato-1.15.1.tar.gz"}],
    }
    doc["info"].update(over.get("info", {}))
    if "urls" in over:
        doc["urls"] = over["urls"]
    return doc


def test_check_pypi_doc_clean_fixture_passes():
    assert cps.check_pypi_doc(_pypi_fixture(), VERSION) == []


def test_check_pypi_doc_flags_version_mismatch():
    doc = _pypi_fixture(info={"version": "1.14.0"})
    problems = cps.check_pypi_doc(doc, VERSION)
    assert any("info.version" in p for p in problems)


def test_check_pypi_doc_flags_empty_urls():
    doc = _pypi_fixture(urls=[])
    problems = cps.check_pypi_doc(doc, VERSION)
    assert any("urls" in p for p in problems)


def test_check_pypi_doc_flags_retired_overclaim():
    doc = _pypi_fixture(info={
        "summary": "everything you use a hosted platform for, on your machine. "
                   "find the calls where your voice agent broke",
    })
    problems = cps.check_pypi_doc(doc, VERSION)
    assert any("retired overclaim" in p for p in problems)


def test_check_pypi_doc_flags_missing_required_phrase():
    doc = _pypi_fixture(info={"summary": "a local tool for voice stuff"})
    problems = cps.check_pypi_doc(doc, VERSION)
    assert any("required phrase" in p for p in problems)


def test_check_release_json_and_llms_and_site_helpers():
    assert cps.check_release_json({"version": VERSION}, VERSION) == []
    assert cps.check_release_json({"version": "1.14.0"}, VERSION) != []

    assert cps.check_llms_text(f"...\n> Version {VERSION}\n", VERSION) == []
    assert cps.check_llms_text("no version line here", VERSION) != []


def test_check_site_html_positioning_markers():
    good = ("<title>hotato</title>"
            "<h1>Hotato: call forensics and regression guards for AI agents</h1>"
            "<p>changelog: 1.6.0, 1.7.0 released earlier</p>")
    assert cps.check_site_html(good, VERSION) == []

    # Old version strings elsewhere on the page are NOT a failure.
    assert "1.6.0" in good and cps.check_site_html(good, VERSION) == []

    missing_marker = "<title>hotato</title><h1>voice tools</h1>"
    assert cps.check_site_html(missing_marker, VERSION) != []

    stale_title = ("<title>hotato -- regression testing for voice agents</title>"
                   "<h1>Hotato: call forensics and regression guards for AI agents</h1>")
    problems = cps.check_site_html(stale_title, VERSION)
    assert any("<title>" in p for p in problems)


# --------------------------------------------------------------------------- #
# Registry, plugin and GitHub release surfaces (row 1 of the 9 Dec plan)
# --------------------------------------------------------------------------- #
def test_group_a_reads_registry_plugin_and_mcp_package(tmp_path):
    root = cps.Path(_write_fake_repo(tmp_path))
    assert cps.read_server_json_version(root) == VERSION
    assert cps.read_server_json_package_version(root) == VERSION
    assert cps.read_plugin_json_version(root) == VERSION
    assert cps.read_marketplace_version(root) == VERSION
    assert cps.read_mcp_package_version(root) == VERSION


def test_group_a_flags_an_unparseable_manifest(tmp_path):
    root = _write_fake_repo(tmp_path)
    with open(os.path.join(root, "server.json"), "w", encoding="utf-8") as fh:
        fh.write("{not json")
    ok, lines = cps.run_group_a(cps.Path(root), VERSION)
    assert not ok
    assert any("server.json" in line and "MISMATCH" in line for line in lines)


def test_group_a_new_sources_are_na_when_absent(tmp_path):
    root = _write_fake_repo(tmp_path)
    os.remove(os.path.join(root, "server.json"))
    ok, lines = cps.run_group_a(cps.Path(root), VERSION)
    assert ok, "\n".join(lines)


def test_repo_itself_is_reconciled_offline():
    ok, lines = cps.run_group_a(cps.Path(_ROOT), cps.read_pyproject_version(cps.Path(_ROOT)))
    assert ok, "\n".join(lines)


def _registry_fixture(version=VERSION, pkg_version=None):
    return {"server": {
        "name": "io.github.attenlabs/hotato", "version": version,
        "packages": [{"identifier": "hotato", "version": pkg_version or version}],
    }, "_meta": {}}


def test_check_registry_doc():
    assert cps.check_registry_doc(_registry_fixture(), VERSION) == []
    assert any("version is" in p for p in cps.check_registry_doc(_registry_fixture("0.4.1"), VERSION))
    assert any("pins" in p for p in
               cps.check_registry_doc(_registry_fixture(pkg_version="0.4.1"), VERSION))
    wrong = _registry_fixture()
    wrong["server"]["name"] = "io.github.someone/else"
    assert any("name is" in p for p in cps.check_registry_doc(wrong, VERSION))


def test_check_plugin_and_marketplace_docs():
    assert cps.check_plugin_doc({"version": VERSION}, VERSION) == []
    assert cps.check_plugin_doc({"version": "1.0.0"}, VERSION) != []
    good = {"plugins": [{"name": "other", "version": "0.1.0"},
                        {"name": "hotato", "version": VERSION}]}
    assert cps.check_marketplace_doc(good, VERSION) == []
    assert cps.check_marketplace_doc({"plugins": []}, VERSION) != []


def test_check_mcp_pypi_doc():
    assert cps.check_mcp_pypi_doc({"info": {"version": VERSION}, "urls": [{}]}, VERSION) == []
    problems = cps.check_mcp_pypi_doc({"info": {"version": "1.0.0"}, "urls": []}, VERSION)
    assert len(problems) == 2


def test_check_github_release():
    tag = {"tag_name": f"v{VERSION}", "draft": False, "prerelease": False}
    assert cps.check_github_release(tag, {"tag_name": f"v{VERSION}"}, VERSION) == []
    assert any("latest release" in p for p in
               cps.check_github_release(tag, {"tag_name": "v9.9.9"}, VERSION))
    draft = dict(tag, draft=True)
    assert any("draft" in p for p in
               cps.check_github_release(draft, {"tag_name": f"v{VERSION}"}, VERSION))
    pre = dict(tag, prerelease=True)
    assert any("prerelease" in p for p in
               cps.check_github_release(pre, {"tag_name": f"v{VERSION}"}, VERSION))


def test_group_b_reports_each_new_surface_from_fixtures(monkeypatch):
    docs = {
        cps._PYPI_URL.format(version=VERSION): _pypi_fixture(),
        cps._RELEASE_JSON_URL: {"version": VERSION},
        cps._PYPI_MCP_URL.format(version=VERSION): {"info": {"version": VERSION}, "urls": [{}]},
        cps._REGISTRY_URL: _registry_fixture(),
        cps._RAW_BASE + cps._PLUGIN_PATH: {"version": VERSION},
        cps._RAW_BASE + cps._MARKETPLACE_PATH: {"plugins": [{"name": "hotato", "version": VERSION}]},
        cps._GH_RELEASE_TAG_URL.format(version=VERSION):
            {"tag_name": f"v{VERSION}", "draft": False, "prerelease": False},
        cps._GH_RELEASE_LATEST_URL: {"tag_name": f"v{VERSION}"},
    }
    texts = {
        cps._LLMS_URL: f"> Version {VERSION}\n",
        cps._SITE_URL: "<title>hotato</title>call forensics and regression guards for AI agents",
    }

    def fake_fetch(url, timeout=15.0, headers=None):
        if url in docs:
            return json.dumps(docs[url]).encode("utf-8")
        if url in texts:
            return texts[url].encode("utf-8")
        raise cps.SurfaceError(f"{url} -> unexpected in test")

    monkeypatch.setattr(cps, "_fetch_bytes", fake_fetch)
    ok, lines = cps.run_group_b(VERSION)
    assert ok, "\n".join(lines)
    for label in ("MCP registry", "plugin.json", "marketplace.json", "GitHub release",
                  "hotato-mcp"):
        assert any(label in line and "OK" in line for line in lines), label

    docs[cps._GH_RELEASE_LATEST_URL] = {"tag_name": "v9.9.9"}
    ok, lines = cps.run_group_b(VERSION)
    assert not ok and any("GitHub release" in line and "STALE" in line for line in lines)


def test_default_run_does_no_network_and_passes_offline(monkeypatch, capsys):
    """Without --online group B never opens a socket, so an offline make ready
    (or a no-egress CI job) cannot fail on it."""
    def no_network(*_a, **_k):
        raise AssertionError("network used without --online")

    monkeypatch.setattr(cps.urllib.request, "urlopen", no_network)
    monkeypatch.setattr(cps, "_fetch_bytes", no_network)
    assert cps.main([]) == cps.EXIT_OK
    assert "SKIPPED" in capsys.readouterr().out


def test_online_run_offline_fails_closed_with_a_line_not_a_traceback(monkeypatch, capsys):
    def offline(req, timeout=15.0):
        raise cps.urllib.error.URLError("network is unreachable")

    monkeypatch.setattr(cps.urllib.request, "urlopen", offline)
    assert cps.main(["--online"]) == cps.EXIT_FAIL
    out = capsys.readouterr().out
    assert "UNREACHABLE" in out
    assert re.search(r"\bregistry\.modelcontextprotocol\.io\b", out)
