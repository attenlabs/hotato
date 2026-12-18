"""Agent-facing docs: llms.txt / llms-full.txt build determinism, server.json
validity, and schema-URL / footgun consistency across every surface an agent
reads first (llms.txt, docs/AUTOPSY.md, `hotato
describe`).
"""

import importlib.util
import json
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

ENVELOPE_SCHEMA_URL = "https://hotato.dev/schema/envelope.v1.json"
ERROR_SCHEMA_URL = "https://hotato.dev/schema/error.v1.json"
ENVELOPE_V2_SCHEMA_URL = "https://hotato.dev/schema/envelope.v2.json"


def _read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as fh:
        return fh.read()


def _load_build_script():
    spec = importlib.util.spec_from_file_location(
        "build_llms_full", os.path.join(ROOT, "scripts", "build_llms_full.py")
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# llms-full.txt: deterministic build, checked-in copy up to date
# ---------------------------------------------------------------------------


def test_build_llms_full_is_deterministic():
    build_llms_full = _load_build_script()
    first = build_llms_full.build()
    second = build_llms_full.build()
    assert first == second


def test_llms_full_txt_committed_copy_is_up_to_date():
    build_llms_full = _load_build_script()
    fresh = build_llms_full.build()
    committed = _read("llms-full.txt")
    assert committed == fresh, (
        "llms-full.txt is stale; regenerate with "
        "python3 scripts/build_llms_full.py"
    )


def test_llms_full_txt_has_a_file_boundary_header_per_source_file():
    build_llms_full = _load_build_script()
    content = _read("llms-full.txt")
    headers = re.findall(r"^FILE: (.+)$", content, re.MULTILINE)
    assert "README.md" in headers
    assert "METHODOLOGY.md" in headers
    assert "docs/AUTOPSY.md" in headers
    assert "src/hotato/schema/counterexample-oracle.v1.json" in headers
    assert "src/hotato/schema/reduction-certificate.v1.json" in headers
    assert "src/hotato/schema/counterexample.v1.json" in headers
    assert "src/hotato/schema/envelope.v1.json" in headers
    # Every doc the build script itself resolves via `_tracked_docs_md()` is
    # represented. Reuse that helper (git ls-files in a checkout, filesystem
    # glob in a git-less extracted sdist tree) rather than reimplementing its
    # environment detection here.
    on_disk = set(build_llms_full._tracked_docs_md())
    assert on_disk.issubset(set(headers))
    # schema file is last, README is first.
    assert headers[0] == "README.md"
    assert headers[-1] == "src/hotato/schema/envelope.v1.json"


def test_build_llms_full_check_flag(tmp_path):
    script = os.path.join(ROOT, "scripts", "build_llms_full.py")
    out = tmp_path / "llms-full.txt"
    r1 = subprocess.run(
        [sys.executable, script, "--out", str(out), "--check"],
        capture_output=True, text=True,
    )
    assert r1.returncode == 1  # does not exist yet -> stale

    r2 = subprocess.run(
        [sys.executable, script, "--out", str(out)],
        capture_output=True, text=True,
    )
    assert r2.returncode == 0
    assert out.exists()

    r3 = subprocess.run(
        [sys.executable, script, "--out", str(out), "--check"],
        capture_output=True, text=True,
    )
    assert r3.returncode == 0


# ---------------------------------------------------------------------------
# server.json
# ---------------------------------------------------------------------------


def test_server_json_is_the_registry_entry_for_hotato_mcp():
    server = json.loads(_read("server.json"))
    assert server["name"] == "io.github.attenlabs/hotato"
    assert server["$schema"].startswith("https://static.modelcontextprotocol.io/")
    assert len(server["description"]) <= 100
    pkg = server["packages"][0]
    # the package the registry's install config runs is the server itself:
    # `uvx hotato-mcp`, no arguments (`uvx hotato` would start the CLI)
    assert (pkg["registryType"], pkg["identifier"], pkg["runtimeHint"]) == ("pypi", "hotato-mcp", "uvx")
    assert "packageArguments" not in pkg
    assert pkg["transport"]["type"] == "stdio"


def test_readme_carries_the_mcp_name_ownership_marker():
    # The MCP registry checks namespace ownership through a `mcp-name:` line in
    # the PyPI description, which is built from the README.
    name = json.loads(_read("server.json"))["name"]
    assert f"mcp-name: {name}" in _read("README.md")
    assert f"mcp-name: {name}" in _read("README.pypi.md")
    # server.json names hotato-mcp, so the registry reads that package's description
    assert f"mcp-name: {name}" in _read("packages/hotato-mcp/README.md")


# ---------------------------------------------------------------------------
# The uvx --from footgun: every doc must use the correct form, and any
# mention of the bare form must be inside an explicit self-correction note.
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Schema URL consistency: envelope/error $id, `hotato describe`, and every doc
# that quotes a schema URL must all agree.
# ---------------------------------------------------------------------------


def test_envelope_and_error_schema_ids_match_the_hosted_urls():
    envelope = json.loads(_read("src", "hotato", "schema", "envelope.v1.json"))
    error = json.loads(_read("src", "hotato", "schema", "error.v1.json"))
    assert envelope["$id"] == ENVELOPE_SCHEMA_URL
    assert error["$id"] == ERROR_SCHEMA_URL
    envelope_v2 = json.loads(_read("src", "hotato", "schema", "envelope.v2.json"))
    assert envelope_v2["$id"] == ENVELOPE_V2_SCHEMA_URL


def test_describe_schema_urls_match_the_shipped_schema_files():
    import io
    from contextlib import redirect_stdout

    from hotato.cli import main as cli_main

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cli_main(["describe", "--format", "json"])
    assert rc == 0
    manifest = json.loads(buf.getvalue())
    assert manifest["schemas"]["envelope"] == ENVELOPE_SCHEMA_URL
    assert manifest["schemas"]["error"] == ERROR_SCHEMA_URL
    assert manifest["schemas"]["envelope_v2"] == ENVELOPE_V2_SCHEMA_URL
    assert set(manifest["schemas"]) == {"envelope", "envelope_v2", "error"}


def test_llms_txt_quotes_the_schema_urls():
    for path in [("llms.txt",)]:
        text = _read(*path)
        assert ENVELOPE_SCHEMA_URL in text, f"{path} missing envelope schema URL"


# ci/github_action.yml is the drop-in consumer workflow now; its checks live in
# tests/test_ci_dropin_workflow.py.


# ---------------------------------------------------------------------------
# CITATION.cff
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# fix trial honesty: "what this does not stop" is real doc content, not just
# in-memory strings, and it survives into the single-fetch agent context dump.
# ---------------------------------------------------------------------------

FIX_TRIAL_HONEST_SENTENCE = (
    "A green fix trial does not prove the audio was freshly captured for "
    "the scenario claimed, that the same policy and labels were used "
    "throughout, that any omitted fixture was safe to omit, that the named "
    "revision or clone existed, that the patch was applied to it, or that "
    "the deployed agent improved."
)


def _collapse_ws(text: str) -> str:
    # Markdown source wraps prose across lines at ~80 columns like every
    # other paragraph in these docs; a sentence checked for verbatim
    # presence has to be compared whitespace-insensitively, not line-by-line.
    return re.sub(r"\s+", " ", text)


def test_fix_trial_honest_sentence_is_in_the_doc():
    assert FIX_TRIAL_HONEST_SENTENCE in _collapse_ws(
        _read("docs", "retired", "FIX-TRIAL.md"))


def test_fix_trial_honest_sentence_stays_with_the_retired_page_and_out_of_llms_full_txt():
    # fix trial is retired: its page moved to docs/retired/, which the agent
    # context dump (built from README + the top-level docs/*.md) leaves out. The
    # boundary sentence stays on the page itself.
    assert FIX_TRIAL_HONEST_SENTENCE in _collapse_ws(_read("docs", "retired", "FIX-TRIAL.md"))
    assert FIX_TRIAL_HONEST_SENTENCE not in _collapse_ws(_read("llms-full.txt"))


def test_fix_trial_and_recapture_docs_both_name_the_same_residual_limits():
    # The three concrete residuals (fabricated-but-fresh stimulus, manifest
    # integrity != authenticity, transcode-changes-PCM) and the
    # signatures-not-implemented note must appear in both docs, not just one:
    # a reader who only opens RECAPTURE.md (the manual path) must not miss
    # the same boundaries a reader of FIX-TRIAL.md (the automated path) sees.
    fix_trial = _read("docs", "retired", "FIX-TRIAL.md")
    recapture = _read("docs", "RECAPTURE.md")
    for doc in (fix_trial, recapture):
        assert "What this does not stop" in doc
        assert "integrity" in doc and "authenticity" in doc
        assert "signature" in doc.lower()
        assert "resample" in doc.lower() or "re-encode" in doc.lower()


def test_citation_cff_is_valid_and_version_matches_pyproject():
    # Regex checks only (no PyYAML dependency; see the release.yml test above
    # for the same reasoning). CITATION.cff is a small flat mapping, so a
    # `^key: value$` scan is unambiguous.
    citation = _read("CITATION.cff")
    assert re.search(r"^cff-version:\s*\S+", citation, re.MULTILINE)
    assert re.search(r"^title:\s*\S", citation, re.MULTILINE)
    assert re.search(r"^license:\s*MIT\s*$", citation, re.MULTILINE)

    m = re.search(r'^version:\s*(\S+)\s*$', citation, re.MULTILINE)
    assert m, "no version: line in CITATION.cff"
    citation_version = m.group(1)

    pyproject = _read("pyproject.toml")
    pm = re.search(r'(?m)^version\s*=\s*"([^"]+)"', pyproject)
    assert citation_version == pm.group(1)


