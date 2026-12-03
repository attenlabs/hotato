#!/usr/bin/env bash
# Regenerate deploy/requirements-cloud.txt, the hosted image's lock: every package the hosted image
# (Dockerfile.cloud) installs, pinned with sha256 hashes for every published
# file of that version, resolved for Python 3.12 on any platform (the image is
# built for linux/amd64 and linux/arm64). Needs uv (pip install uv).
#
#   scripts/lock_cloud_deps.sh            # rewrite the lock (upgrades nothing already pinned)
#   scripts/lock_cloud_deps.sh --upgrade  # move every pin to the newest allowed version
#
# tests/test_cloud_lock.py fails when an extra in pyproject.toml has no pin here.
set -euo pipefail
cd "$(dirname "$0")/.."
# setuptools (the build backend) is locked too, so the image builds hotato
# itself with --no-build-isolation and fetches nothing unhashed. No header:
# Dependabot's pip ecosystem then treats the file as a hashed requirements
# file and updates pins and hashes together.
echo "setuptools>=77" | exec uv pip compile pyproject.toml - \
  --extra cloud --extra sso \
  --universal --python-version 3.12 \
  --generate-hashes --no-header --annotation-style line \
  --output-file deploy/requirements-cloud.txt "$@"
