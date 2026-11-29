#!/usr/bin/env bash
# Build the billing image and roll it out to the service hotato-billing and the jobs
# hotato-sprint-fulfil and hotato-meter (created by Terraform with billing_enabled = true).
#
#   autopilot/build/deploy-billing.sh          print the commands, run nothing
#   autopilot/build/deploy-billing.sh --go     run them
#
# Env: PROJECT_ID (default: the active gcloud project), REGION (default us-central1).
# Run from anywhere inside the repository; the image is built from the current commit.
set -euo pipefail

GO=0
case "${1:-}" in
  --go) GO=1 ;;
  "") ;;
  *) echo "usage: $0 [--go]" >&2; exit 2 ;;
esac

cd "$(git rev-parse --show-toplevel)"
PROJECT_ID=${PROJECT_ID:-$(gcloud config get-value project 2>/dev/null || true)}
REGION=${REGION:-us-central1}
[ -n "$PROJECT_ID" ] || { echo "set PROJECT_ID or an active gcloud project" >&2; exit 2; }
TAG=$(git rev-parse --short=12 HEAD)
IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/hotato/billing:${TAG}"

if [ "$GO" = 1 ] && [ -n "$(git status --porcelain -- autopilot src pyproject.toml)" ]; then
  echo "uncommitted changes under autopilot/, src/ or pyproject.toml: commit first, the image is tagged ${TAG}" >&2
  exit 3
fi

step() {
  printf '+ %s\n' "$*"
  if [ "$GO" = 1 ]; then "$@"; fi
}

step gcloud builds submit --project "$PROJECT_ID" --config autopilot/build/cloudbuild-billing.yaml \
  --substitutions "_REGION=${REGION},_TAG=${TAG}" .
step gcloud run deploy hotato-billing --project "$PROJECT_ID" --region "$REGION" --image "$IMAGE"
for job in hotato-sprint-fulfil hotato-meter; do
  step gcloud run jobs update "$job" --project "$PROJECT_ID" --region "$REGION" --image "$IMAGE"
done
step gcloud run services describe hotato-billing --project "$PROJECT_ID" --region "$REGION" \
  --format 'value(status.url)'

if [ "$GO" = 0 ]; then
  echo "(printed only; run with --go to build and deploy ${IMAGE})"
fi
