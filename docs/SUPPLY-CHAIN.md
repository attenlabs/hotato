# Supply chain: how releases are built and how to verify them

What protects the path from this repository to the package and images you run,
and the commands to check it yourself. The security policy is in
[`SECURITY.md`](../SECURITY.md); the one-page review packet is
[`SECURITY-PACKET.md`](SECURITY-PACKET.md).

## What is in place

| Piece | How |
|---|---|
| GitHub Actions | every third-party action pinned to a full commit SHA; Dependabot proposes updates |
| Hosted image dependencies | `deploy/requirements-cloud.txt`: every package pinned with sha256 hashes, installed with `pip install --require-hashes`; hotato itself built with `--no-deps --no-build-isolation`, so the build fetches nothing unhashed |
| Base images | `python:3.12-slim` pinned by digest in `Dockerfile` and `Dockerfile.cloud`; Dependabot's docker ecosystem proposes new digests; the console image also applies Debian security updates at build time |
| Dependency advisories | `pip-audit` over the hashed lock on every pull request and weekly (`.github/workflows/supply-chain.yml`) |
| Image scan | Trivy over the built `Dockerfile.cloud` image on every pull request; a fixed CRITICAL or HIGH finding fails the check |
| Image signing | images pushed to `ghcr.io/attenlabs/hotato` are signed with Sigstore keyless signing (cosign) by the workflow's GitHub identity |
| Image provenance and SBOM | BuildKit provenance (`mode=max`) and an SPDX SBOM stored with each pushed image, plus a GitHub build-provenance attestation |
| Hosted build | Cloud Build (`autopilot/build/cloudbuild-hosted.yaml`) runs with `requestedVerifyOption: VERIFIED`, which records SLSA provenance for the image in Artifact Registry |
| Package SBOM | CycloneDX SBOMs for the whole package and per extra (`scripts/gen_sbom.py`), attached to each GitHub Release |
| GitHub Releases | created for every version tag by `.github/workflows/release.yml`, notes from CHANGELOG.md, with the wheel, sdist and SBOMs attached |

Signing, provenance and the GitHub Release apply to tags pushed after this
change. Older tags can get their Release with `scripts/backfill_github_releases.sh`.

## Verify a container image

Replace `1.25.0` with the version you run.

Signature (needs [cosign](https://docs.sigstore.dev/cosign/system_config/installation/)):

```bash
cosign verify ghcr.io/attenlabs/hotato:1.25.0-cloud \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  --certificate-identity-regexp '^https://github\.com/attenlabs/hotato/\.github/workflows/docker(-cloud)?\.yml@refs/'
```

Build provenance attestation (needs the GitHub CLI):

```bash
gh attestation verify oci://ghcr.io/attenlabs/hotato:1.25.0-cloud --repo attenlabs/hotato
```

SBOM and BuildKit provenance stored with the image:

```bash
docker buildx imagetools inspect ghcr.io/attenlabs/hotato:1.25.0-cloud --format '{{ json .SBOM }}'
docker buildx imagetools inspect ghcr.io/attenlabs/hotato:1.25.0-cloud --format '{{ json .Provenance }}'
```

## Verify the hosted image (operators)

For the image Cloud Build pushes to Artifact Registry:

```bash
IMAGE=us-central1-docker.pkg.dev/PROJECT_ID/hotato/cloud:TAG
gcloud artifacts docker images describe "$IMAGE" --show-provenance
gcloud artifacts docker images describe "$IMAGE" --show-package-vulnerability
gcloud artifacts sbom export --uri="$IMAGE"
```

The vulnerability and SBOM views need the Container Scanning API turned on for
the project.

## Update the hosted image lock

```bash
pip install uv
scripts/lock_cloud_deps.sh            # after changing the cloud or sso extras
scripts/lock_cloud_deps.sh --upgrade  # move every pin to the newest allowed version
```

`tests/test_cloud_lock.py` fails when an extra in `pyproject.toml` has no pin in
the lock.

## Repository settings (owner)

These are GitHub settings, not files, so an owner turns them on:

```bash
gh api -X PUT repos/attenlabs/hotato/private-vulnerability-reporting
gh api -X PUT repos/attenlabs/hotato/vulnerability-alerts
gh api -X PUT repos/attenlabs/hotato/automated-security-fixes
```
