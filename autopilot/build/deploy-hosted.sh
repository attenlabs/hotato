#!/usr/bin/env bash
# Build the Hotato Cloud image (Dockerfile.cloud at the repository root: the team app that
# python -m hotato.cloud serves) and roll it out to the Cloud Run service hotato-cloud
# (created by Terraform with hosted_enabled = true, infra/hosted.tf).
#
#   autopilot/build/deploy-hosted.sh                print the commands, run nothing
#   autopilot/build/deploy-hosted.sh --go           build, push, deploy, health-check, print the URL
#   autopilot/build/deploy-hosted.sh secrets        print the one-time secret steps, run nothing
#   autopilot/build/deploy-hosted.sh secrets --go   set the database password and add a first
#                                                   version of each hosted secret that has none
#
# The secrets step never prints a value and never replaces a secret that already has a version.
# Env: PROJECT_ID (default: the active gcloud project), REGION (default us-central1).
# Run from anywhere inside the repository; the image is built from the current commit.
set -euo pipefail

GO=0
MODE=deploy
for arg in "$@"; do
  case "$arg" in
    --go) GO=1 ;;
    secrets) MODE=secrets ;;
    *) echo "usage: $0 [secrets] [--go]" >&2; exit 2 ;;
  esac
done

cd "$(git rev-parse --show-toplevel)"
if [ -z "${PROJECT_ID:-}" ]; then
  PROJECT_ID=$(gcloud config get-value project 2>/dev/null || true)
fi
REGION=${REGION:-us-central1}
[ -n "$PROJECT_ID" ] || { echo "set PROJECT_ID or an active gcloud project" >&2; exit 2; }
SERVICE=hotato-cloud
INSTANCE=hotato-cloud
DB_NAME=hotato
DB_USER=hotato
CONN="${PROJECT_ID}:${REGION}:${INSTANCE}"

step() {
  printf '+ %s\n' "$*"
  if [ "$GO" = 1 ]; then "$@"; fi
}

has_version() {  # a failed listing stops the script: it never reads as "no version"
  local out
  out=$(gcloud secrets versions list "$1" --project "$PROJECT_ID" --filter 'state=ENABLED' \
    --limit 1 --format 'value(name)') || { echo "could not list the versions of $1: stopped, nothing changed" >&2; exit 1; }
  [ -n "$out" ]
}

random_value() {
  python3 -c 'import secrets; print(secrets.token_urlsafe(48), end="")'
}

add_version() {  # the value arrives on stdin, never on a command line
  gcloud secrets versions add "$1" --project "$PROJECT_ID" --data-file=- >/dev/null
}

if [ "$MODE" = secrets ]; then
  if [ "$GO" = 0 ]; then
    cat <<EOF
+ gcloud sql users set-password ${DB_USER} --instance ${INSTANCE} --project ${PROJECT_ID} --flags-file <0600 temp file with a new random password>
+ gcloud secrets versions add hosted-database-url --data-file=-    postgresql://${DB_USER}:<that password>@/${DB_NAME}?host=/cloudsql/${CONN}
+ gcloud secrets versions add hosted-session-secret --data-file=-  <new random value>
+ gcloud secrets versions add hosted-admin-token --data-file=-     <new random value>
Each secret that already has an enabled version is left as it is; so is the database password.
(printed only; run with "secrets --go" to apply)
EOF
    exit 0
  fi
  umask 077
  if has_version hosted-database-url; then
    echo "hosted-database-url has a version: the database password and URL are left as they are"
  else
    PW=$(random_value)
    FLAGS=$(mktemp)
    trap 'rm -f "$FLAGS"' EXIT
    printf -- '--password: "%s"\n' "$PW" > "$FLAGS"
    gcloud sql users set-password "$DB_USER" --instance "$INSTANCE" --project "$PROJECT_ID" \
      --flags-file "$FLAGS"
    rm -f "$FLAGS"
    printf 'postgresql://%s:%s@/%s?host=/cloudsql/%s' "$DB_USER" "$PW" "$DB_NAME" "$CONN" \
      | add_version hosted-database-url
    unset PW
    echo "hosted-database-url: first version added"
  fi
  for name in hosted-session-secret hosted-admin-token; do
    if has_version "$name"; then
      echo "$name has a version: left as it is"
    else
      random_value | add_version "$name"
      echo "$name: first version added"
    fi
  done
  echo "next: hosted_secrets_ready = true in infra/hotato.tfvars, re-run bootstrap.sh, then $0 --go"
  exit 0
fi

TAG=$(git rev-parse --short=12 HEAD)
IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/hotato/cloud:${TAG}"

if [ "$GO" = 1 ]; then
  if [ -n "$(git status --porcelain -- src pyproject.toml Dockerfile.cloud README.pypi.md MANIFEST.in autopilot/build)" ]; then
    echo "uncommitted changes under src/, pyproject.toml, Dockerfile.cloud or autopilot/build/: commit first, the image is tagged ${TAG}" >&2
    exit 3
  fi
  if ! gcloud run services describe "$SERVICE" --project "$PROJECT_ID" --region "$REGION" \
      --format 'value(spec.template.spec.containers[0].env)' | grep -q HOTATO_CLOUD_SECRET; then
    echo "${SERVICE} has no secrets wired yet: run '$0 secrets --go', set hosted_secrets_ready = true and re-run bootstrap.sh first" >&2
    exit 3
  fi
fi

step gcloud builds submit --project "$PROJECT_ID" --config autopilot/build/cloudbuild-hosted.yaml \
  --substitutions "_REGION=${REGION},_TAG=${TAG}" .
step gcloud run deploy "$SERVICE" --project "$PROJECT_ID" --region "$REGION" --image "$IMAGE"
# the daily retention purge and the worker run the same image (infra/hosted.tf creates them
# once the secrets are wired; a dry run prints the updates either way)
for JOB in hotato-cloud-retention hotato-cloud-worker; do
  if [ "$GO" = 0 ] || gcloud run jobs describe "$JOB" --project "$PROJECT_ID" --region "$REGION" \
      --format 'value(metadata.name)' >/dev/null 2>&1; then
    step gcloud run jobs update "$JOB" --project "$PROJECT_ID" --region "$REGION" --image "$IMAGE"
  fi
done
step gcloud run services describe "$SERVICE" --project "$PROJECT_ID" --region "$REGION" \
  --format 'value(status.url)'

if [ "$GO" = 0 ]; then
  echo "+ curl -fsS <service URL>/healthz"
  echo "(printed only; run with --go to build and deploy ${IMAGE})"
  exit 0
fi

URL=$(gcloud run services describe "$SERVICE" --project "$PROJECT_ID" --region "$REGION" \
  --format 'value(status.url)')
for attempt in 1 2 3 4 5 6; do
  if curl -fsS --max-time 10 "${URL}/healthz" >/dev/null; then
    echo "healthy: ${URL}"
    exit 0
  fi
  echo "health check ${attempt}/6 failed; retrying in 10 s" >&2
  sleep 10
done
echo "${URL}/healthz did not answer 200. Roll back: gcloud run services update-traffic ${SERVICE} --region ${REGION} --to-revisions <previous revision>=100" >&2
exit 1
