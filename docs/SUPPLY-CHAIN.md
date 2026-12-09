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
| Package SBOM | CycloneDX SBOMs for the whole package and per extra (`scripts/gen_sbom.py`), attached to each GitHub Release |
| GitHub Releases | created for every version tag by `.github/workflows/release.yml`, notes from CHANGELOG.md, with the wheel, sdist and SBOMs attached |
| PyPI publishing | Trusted Publishing (OIDC) from `.github/workflows/publish-pypi-oidc.yml`: no long-lived PyPI token exists |

Older tags can get their Release with `scripts/backfill_github_releases.sh`.

## Repository settings (owner)

These are GitHub settings, not files, so an owner turns them on:

```bash
gh api -X PUT repos/attenlabs/hotato/private-vulnerability-reporting
gh api -X PUT repos/attenlabs/hotato/vulnerability-alerts
gh api -X PUT repos/attenlabs/hotato/automated-security-fixes
```
