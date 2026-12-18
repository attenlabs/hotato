# Release checklist

Every gate to clear before a release ships, top to bottom: green means proceed.

## The release path

1. Branch `release-X.Y.Z` from `main`. Set `version` in `pyproject.toml`, write the
   release's entries under a dated `## [X.Y.Z]` heading in `CHANGELOG.md` (with any
   `[Unreleased]` lines). Remake the server's version list with
   `python3 scripts/cloud_constraints.py`. Then run
   `make release-sync`: it carries the version to every lockstep site, smoke-tests the
   built packages and rebuilds the generated files. Commit as `chore: release X.Y.Z`.
2. `make ready`, then tag the tip and push the tag:
   `git tag -a vX.Y.Z -m 'hotato X.Y.Z' && git push origin vX.Y.Z`. The tag goes first
   because the pull request's tests check that the tag the README pins exists.
3. The tag push runs `release.yml`: `sanity` builds, leak-scans and smoke-tests both
   packages and their SBOMs; `tests-green` waits up to 100 minutes for `tests.yml` on the
   tagged commit and fails unless it passed; `github-release` then creates the GitHub
   Release as a draft with that version's `CHANGELOG.md` section and attaches the files.
   Nothing goes to PyPI yet, and the Release stays a draft until step 5.
4. Queue the branch with the title `chore: release X.Y.Z`. It squash-merges with the
   same tree as the tag.
5. Publish to PyPI: dispatch `publish-pypi-oidc.yml` (below), started from the
   tag. It stops before the build unless `tests.yml` has passed on the tagged commit. After
   both uploads, its last job waits until PyPI serves the version of both packages and the
   draft has all five files, then makes the GitHub Release public (Latest only for the
   highest version tag). A successful run starts `mcp-registry.yml`, which publishes
   `server.json` to the MCP registry.
6. Work through the checks below; the release is done when
   `scripts/check_public_surfaces.py --online` exits 0.

## Code and tests

- [ ] `python3 -m pytest -q` fully green on a clean checkout.
- [ ] `python3 scripts/sync_engine.py --check` passes: the vendored `_engine` is byte-identical to upstream.
- [ ] CI is green on the release commit (`.github/workflows/tests.yml`).
- [ ] GitHub Actions stay SHA-pinned: every `uses:` in `.github/workflows/*.yml` references an action by full 40-char commit SHA plus a trailing `# vX.Y.Z` comment, never a mutable `@v4` tag or `@release/v1` branch. Bump the SHA and comment together; never revert to a floating tag. Same rule for the root `action.yml` and `tests/fixtures/action-consumer/workflows/consumer.yml` (`tests/test_action_consumer.py` gates both).
- [ ] Root Action docs match the release: `docs/CI.md` ("The root Action" section) names v1.4.0 as the availability floor (first release to ship `action.yml`, a fixed historical fact) and shows the CURRENT release as the copy-paste example -- the `git ls-remote refs/tags/vX.Y.Z` command, the `# vX.Y.Z` comment on the `attenlabs/hotato@<sha>` pin, and the `hotato==X.Y.Z` pip example must all name the release being cut. `tests/test_version_lockstep.py::test_ci_md_adoption_example_pins_match_pyproject` gates those three; confirm `git ls-remote` prints the SHA the doc documents.
- [ ] Version bumped in EVERY lockstep site: `pyproject.toml`, `src/hotato/__init__.py` (`__version__` -- what `hotato --version` and `hotato describe` self-report), `CITATION.cff` (`version` + `date-released`), the `llms.txt` version line; `CHANGELOG.md` gets a dated entry. `tests/test_version_lockstep.py` gates every site it can see: it parses and compares `pyproject.toml`, `__init__.py`, the `describe` manifest, installed dist metadata, `llms.txt`'s `Version` line, and `CITATION.cff`'s `version:` -- a missed bump anywhere reddens CI.

## README and assets

- [ ] Regenerate README assets before release: `python3 scripts/render_readme_assets.py`.
- [ ] Verify the README screenshot renders: `docs/assets/hotato-demo-report.png` is current, shows the failing demo summary, a timeline, and a fix card, and displays correctly in the GitHub README preview.
- [ ] README badges resolve (the `tests.yml` workflow badge reflects the current run).
- [ ] Verify the site hero matches the README: same tagline, same demo screenshot, same install command on hotato.dev.

## Adapters

- [ ] Adapter last-verified dates are fresh in `docs/ADAPTER-STATUS.md`: re-verify each capture path against the vendor's current API docs and update the date column.
- [ ] Fixmap knob names match the same verified APIs (`src/hotato/fixmap.py`).

## Package

- [ ] **The tag exists** (step 2 of the release path: `git tag -a vX.Y.Z -m 'hotato X.Y.Z' && git push origin vX.Y.Z`) -- before the build: the build step below is tag-locked and builds from the tag's committed tree, refusing (exit 2) if the tag does not yet exist.
- [ ] Build the release artifacts with `python3 scripts/build_release.py` -- the REQUIRED build step: it checks out the release tag and exports that tag's committed tree into a fresh temporary directory (so only files committed at the tag can enter the artifacts -- generated corpus renders, `examples/reference-agent/.out/`, and other working-tree leftovers cannot), forces `umask 022` for mode-stable bytes, builds with `SOURCE_DATE_EPOCH` from the tagged commit, and writes the sdist, wheel, and their sha256s to `./dist`. It refuses a drifted HEAD by default; `--ref <tag>` selects a specific tag and `--allow-drift` builds from HEAD (never publish an `--allow-drift` build). `tests/test_release_supply_chain.py` holds the same tag-faithfulness invariant in CI.
- [ ] **Run the pre-publish leak scan with the private ban list required**, on the artifacts `scripts/build_release.py` just wrote: `HOTATO_REQUIRE_PRIVATE_BANLIST=1 python3 scripts/check_dist_no_leak.py dist/*.tar.gz dist/*.whl`. Both archives must print `clean` and the summary must read `internal-name check: on`; exit 2 means the private ban list is absent, empty or malformed, and the release stops there. Internal names are not in the repo in any form: they live as sha256 digests in a maintainers-only file outside it (`$HOTATO_PRIVATE_BANLIST`, default `~/.config/hotato/private-banlist.sha256`, mode 600; format in `scripts/private_banlist.py`). CI and the publish workflow run the same scan without that file, so the name check is skipped there with a notice and this local run is where it is enforced before an upload.
- [ ] Install the built wheel in a fresh venv and run `hotato check --demo`. The `release.yml` `sanity` job smoke-tests the installed wheel on every version tag.
- [ ] Generate and validate the SBOM(s), then attach them to the GitHub release: `python3 scripts/gen_sbom.py` writes `dist/hotato.sbom.cdx.json` -- a minimal CycloneDX bill of materials for the core package and every declared dependency, generated offline from `pyproject.toml`. For a per-profile breakdown: `python3 scripts/gen_sbom.py --list-profiles` lists `core` plus each declared extra, and `python3 scripts/gen_sbom.py --profile <name>` writes `dist/hotato.sbom.<name>.cdx.json` (core alone, or core plus that one extra). Validate each with `python3 scripts/gen_sbom.py --check <file>`, then upload `dist/*.cdx.json` alongside the sdist/wheel. CI does all of this automatically: `release.yml` uploads them in the `hotato-release-dist` artifact, `publish-pypi-oidc.yml` in the `hotato-sbom` artifact.
- [ ] Publish to PyPI via **Trusted Publishing (OIDC)**, the default path (see below): dispatch `publish-pypi-oidc.yml` with `version` = the release's `pyproject.toml` version and `confirm` = `PUBLISH`. That workflow builds reproducibly (a second, pinned-backend build has its `sha256sum` compared against the first -- a mismatch fails the run), generates and validates the SBOMs, and uploads the built artifacts; a separate gated `publish` job downloads those exact bytes and the SBOMs, attests build provenance over all of them, and uploads to PyPI with a short-lived OIDC token minted fresh each run.
- [ ] Verify the build-provenance attestation for the published wheel and sdist: `gh attestation verify dist/hotato-<version>-py3-none-any.whl --repo attenlabs/hotato` (and again for `dist/hotato-<version>.tar.gz` and each `hotato.sbom*.cdx.json` from the `hotato-sbom` artifact). This checks the GitHub-signed provenance emitted by the `publish` job's `actions/attest-build-provenance` step, confirming those exact bytes were built by this repo's workflow.
- [ ] Verify the published SBOM(s): download the `hotato-sbom` artifact of the `publish-pypi-oidc.yml` run (these are the attested SBOMs; the ones `release.yml` or a local `gen_sbom.py` run writes carry a different timestamp and will not match the attestation), re-run `python3 scripts/gen_sbom.py --check hotato.sbom.cdx.json` (and each `hotato.sbom.<profile>.cdx.json`) on them, and confirm each SBOM's `metadata.component.version` matches the release version. Attach these files to the GitHub release in place of any SBOM attached earlier.
- [ ] Verify `uvx hotato check --demo --all` works from the published package (fresh machine or cleared uv cache): it renders and opens the failing demo report.
- [ ] Verify `uvx hotato check --demo` (first-run path) works from the published package.
- [ ] On a new minor version, update the supported-versions table in `SECURITY.md`.
- [ ] Check the GitHub Release for `vX.Y.Z`: the `github-release` job in `release.yml` creates it as a draft on the tag push, with that version's CHANGELOG section as notes and the wheel, sdist and SBOMs attached, and the `github-release` job in `publish-pypi-oidc.yml` makes it public once PyPI has the version. If it is still a draft after a green PyPI publish, re-run that last job. If the `release.yml` job did not run, `scripts/backfill_github_releases.sh --tags vX.Y.Z` (dry run) then `--apply`.
- [ ] **Reconcile the public surfaces (release-blocking).** Run `python3 scripts/check_public_surfaces.py --online` from a clean network. It cross-checks the version across `pyproject.toml`, `hotato.__version__`, the git tag, the README Action pin, the CHANGELOG top entry, `llms.txt`, the MCP registry entry `server.json`, the plugin files and the `hotato-mcp` package (offline group A), then asserts PyPI's `/pypi/hotato/<version>/json`, `hotato.dev/release.json`, `hotato.dev/llms.txt`, and the `hotato.dev/` landing page (Googlebot UA, no-cache) all report the shipped version and positioning with no retired overclaim, and that `/pypi/hotato-mcp/<version>/json`, the MCP registry's latest entry, the plugin files on `main` and the GitHub release (published, marked latest) carry the same version (group B). The release is not done until this exits 0. If the site lags, redeploy from the `vX.Y.Z` tag and purge the Cloudflare HTML cache, then re-run. (Group A alone runs in CI with no egress.)

### Publishing path: PyPI Trusted Publishing (OIDC) -- DEFAULT

`.github/workflows/publish-pypi-oidc.yml` is the default publish path: a
`workflow_dispatch`-only workflow that builds with a pinned, reproducible
backend, runs the full test suite, `twine check`s the artifacts, runs a
second-build `sha256sum` reproducibility check, generates and validates the
CycloneDX SBOMs, and publishes via
[PyPI Trusted Publishing](https://docs.pypi.org/trusted-publishers/) with a
short-lived GitHub OIDC token minted fresh each run. It requires a `version`
input matching `pyproject.toml` and a `confirm` input equal to `PUBLISH`; the
`publish` job runs under the `pypi` GitHub Environment with `id-token: write`
and `attestations: write` granted only there, and attests build provenance
over the exact artifacts before uploading.

**One-time operator action**, required before this path can publish:
register the Trusted Publisher on PyPI for `attenlabs/hotato` + workflow
`publish-pypi-oidc.yml`. Until then, PyPI rejects the OIDC token, so a
dispatch builds, tests, and attests cleanly, then stops at the upload step
-- safe by construction, since the workflow never holds a credential that
could leak. **hotato is already on PyPI**, so this is the existing-project
flow, not the pending-publisher flow for unpublished names:

1. Sign in to PyPI as an owner/maintainer of the `hotato` project and open
   `https://pypi.org/manage/project/hotato/settings/publishing/`.
2. Under "Add a new publisher", choose GitHub and fill in:
   - Owner: `attenlabs`
   - Repository name: `hotato`
   - Workflow filename: `publish-pypi-oidc.yml`
   - Environment name: `pypi`
3. Save. Nothing is stored on either side; PyPI accepts only OIDC tokens
   minted by that exact repo/workflow/environment combination.
4. In the GitHub repo, create the `pypi` environment if it does not already
   exist (Settings > Environments > New environment, name `pypi`).
   Optionally add required reviewers there, for a human-approval gate on
   top of the `confirm`/`version` checks already in the workflow.
5. To cut a release this way: dispatch `publish-pypi-oidc.yml` with `version`
   set to the release's `pyproject.toml` version and `confirm` set to
   `PUBLISH`.

### Fallback: manual token upload (twine)

When Trusted Publishing isn't available -- the publisher isn't registered
yet, and a release still has to go out -- publish by hand with a
project-scoped API token. Build the SAME way the OIDC path does: a pinned
backend plus `SOURCE_DATE_EPOCH` from the release commit, so the
hand-uploaded wheel is byte-reproducible instead of carrying wall-clock ZIP
timestamps no rebuild can match:

```bash
python3 -m pip install "pip==26.1.2" "build==1.2.2.post1" "setuptools==83.0.0" "wheel==0.46.2" "twine==6.2.0"
python3 scripts/build_release.py  # git-archive export of the release TAG (tag-locked); umask 022; SOURCE_DATE_EPOCH from the tagged commit
python3 -m twine check --strict dist/*.tar.gz dist/*.whl
HOTATO_REQUIRE_PRIVATE_BANLIST=1 python3 scripts/check_dist_no_leak.py dist/*.tar.gz dist/*.whl  # names check may not be skipped
python3 -m twine upload dist/*.tar.gz dist/*.whl    # token scoped to the `hotato` project
```

This path uses a long-lived credential and skips build-provenance
attestation. Prefer the OIDC path above; treat twine as the fallback, and
still attach the generated `dist/*.cdx.json` SBOMs to the GitHub release.

**Reproducibility scope (what holds).** The wheel is byte-for-byte
reproducible ONLY when built with the exact backend pins above and
`SOURCE_DATE_EPOCH`; both publish paths do this, and the OIDC workflow
rebuilds a second time and compares the wheel's raw `sha256sum` to prove
it. The sdist is content-reproducible, not byte-reproducible: setuptools
does not normalize the gzip mtime or the tar member mtimes, so its
`.tar.gz` bytes vary run-to-run even at a fixed `SOURCE_DATE_EPOCH`. What
stays stable is its CONTENT (member names, modes, file bytes), which the
workflow compares instead -- a changed or injected file fails, timestamp
noise does not.

## After release

- [ ] Smoke-test the README quickstart commands exactly as written.
- [ ] File follow-ups for anything that needed a manual touch, so the next release is one pass.
