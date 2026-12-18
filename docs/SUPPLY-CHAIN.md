# Supply chain: how releases are built and how to verify them

What protects the path from this repository to the package you run,
and the commands to check it yourself. The security policy is in
[`SECURITY.md`](../SECURITY.md); the one-page review packet is
[`SECURITY-PACKET.md`](SECURITY-PACKET.md).

## What is in place

| Piece | How |
|---|---|
| GitHub Actions | every third-party action pinned to a full commit SHA; Dependabot proposes updates |
| Dependency advisories | `pip-audit` over what an install of hotato and hotato-mcp resolves, on every pull request and weekly (`.github/workflows/supply-chain.yml`); the core is standard-library only, so the list grows only when an extra adds a dependency |
| Self-hosted server | `constraints/cloud.txt` names one exact version for every package of the server's install; a `supply-chain.yml` job checks that set with `pip-audit` on every pull request and weekly. It is for Python 3.11 and newer |
| Release gates | `publish-pypi-oidc.yml` refuses to publish unless `tests.yml` passed on the release commit (`scripts/tag_tests_green.py`); `release.yml` creates the GitHub Release only after the same check, as a draft that `publish-pypi-oidc.yml` makes public once PyPI serves the version |
| Scheduled checks | a scheduled run that fails opens an issue (`.github/workflows/scheduled-failure.yml`) |
| Package SBOM | CycloneDX SBOMs for the whole package and per extra (`scripts/gen_sbom.py`), attached to each GitHub Release |
| GitHub Releases | created as a draft for every version tag by `.github/workflows/release.yml`, notes from CHANGELOG.md, with the wheel, sdist and SBOMs attached; made public by `.github/workflows/publish-pypi-oidc.yml` after PyPI has the version |
| PyPI publishing | Trusted Publishing (OIDC) from `.github/workflows/publish-pypi-oidc.yml`: no long-lived PyPI token exists |

Older tags can get their Release with `scripts/backfill_github_releases.sh`.

## Repository settings (owner)

These are GitHub settings, not files, so an owner turns them on:

```bash
gh api -X PUT repos/attenlabs/hotato/private-vulnerability-reporting
gh api -X PUT repos/attenlabs/hotato/vulnerability-alerts
gh api -X PUT repos/attenlabs/hotato/automated-security-fixes
```
