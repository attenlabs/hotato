#!/usr/bin/env bash
# One-time setup of the merge-to-main deploy pipeline (.github/workflows/deploy.yml, docs/DEPLOY.md).
# Operator-run, idempotent: every item checks its own state first and is skipped when done.
#
#   autopilot/operator/install-deploy-pipeline.sh              set up every item not yet done
#   autopilot/operator/install-deploy-pipeline.sh --check      read-only: one line per item,
#                                                              exit 0 only when all are done
#   autopilot/operator/install-deploy-pipeline.sh --dry-run    print what it would change, change nothing
#   autopilot/operator/install-deploy-pipeline.sh --undo       switch the pipeline off (reversible:
#                                                              disables, removes grants, deletes nothing)
#   autopilot/operator/install-deploy-pipeline.sh --undo --dry-run
#
# What it sets up, in project hotato-autopilot:
#   1. the APIs Workload Identity Federation needs (iam, iamcredentials, sts)
#   2. pool hotato-deploy + OIDC provider github-main. A GitHub token is accepted only when it
#      comes from repository attenlabs/hotato (by id, so a rename cannot hijack it), branch main,
#      the workflow file .github/workflows/deploy.yml, in the GitHub environment `production`
#   3. service account hotato-gha-deploy (builds images, rolls out Cloud Run, reads for the gates):
#      Cloud Build editor (may run builds only as hotato-build), Cloud Run developer, act-as on
#      hotato-build and on each Cloud Run runtime account it deploys, read on the image repository,
#      the source upload bucket, read on the state bucket and write on its deploy/ prefix only,
#      and the read-only roles the existing --check scripts need
#   4. service account hotato-gha-terraform (terraform plan/apply of autopilot/infra): the admin
#      roles for the resource types that Terraform manages, and a custom role for Secret Manager
#      that manages secrets and their IAM but cannot read a secret value
#   5. the GitHub environment `production` (deployments from main only; existing protection rules kept)
#   6. repository variables GCP_PROJECT_ID, GCP_REGION, GCP_WORKLOAD_IDENTITY_PROVIDER,
#      GCP_DEPLOY_SA, GCP_TERRAFORM_SA, GCP_TFSTATE_BUCKET (names, never secrets)
# No key is created or downloaded; nothing secret is printed.
#
# --undo deletes the repository variables (their values are saved first under
# ${HOTATO_DEPLOY_STATE_DIR:-~/.local/state/hotato-deploy-pipeline}), so the workflow skips; disables
# the provider and both service accounts; removes every grant this script made. The pool, provider,
# accounts, custom role and environment stay (re-running this script turns it all back on); the
# commands that delete them for good are printed, not run.
#
# Needs: gcloud with the fleet configuration (GCLOUD_CONFIG, default fleet; it must hold the
# project's owner role), and gh signed in with admin rights on the repository.
# Re-run it after Terraform adds a new Cloud Run job or service: the deploy account then gets
# act-as on that runtime account too (--check shows it RED until then).
set -euo pipefail

MODE=install
DRY=0
for a in "$@"; do
  case "$a" in
    --check) MODE=check ;;
    --undo) MODE=undo ;;
    --dry-run) DRY=1 ;;
    -h|--help) sed -n 2,40p "$0"; exit 0 ;;
    *) echo "usage: $0 [--check | --undo] [--dry-run]" >&2; exit 2 ;;
  esac
done

REPO=${REPO:-attenlabs/hotato}
PROJECT_ID=${PROJECT_ID:-hotato-autopilot}
REGION=${REGION:-us-central1}
GCLOUD_CONFIG=${GCLOUD_CONFIG:-fleet}
POOL=hotato-deploy
PROVIDER=github-main
ENV_NAME=production
WORKFLOW=.github/workflows/deploy.yml
DEPLOY_SA="hotato-gha-deploy@$PROJECT_ID.iam.gserviceaccount.com"
TF_SA="hotato-gha-terraform@$PROJECT_ID.iam.gserviceaccount.com"
BUILD_SA="hotato-build@$PROJECT_ID.iam.gserviceaccount.com"
SECRETS_ROLE_ID=hotatoTerraformSecrets
SECRETS_ROLE="projects/$PROJECT_ID/roles/$SECRETS_ROLE_ID"
STATE_BUCKET="$PROJECT_ID-state"
SOURCE_BUCKET="${PROJECT_ID}_cloudbuild"
TFSTATE_BUCKET="$PROJECT_ID-tfstate"
STATE_DIR=${HOTATO_DEPLOY_STATE_DIR:-$HOME/.local/state/hotato-deploy-pipeline}
LEDGER_TITLE=hotato-deploy-ledger
LEDGER_EXPR="resource.name.startsWith(\"projects/_/buckets/$STATE_BUCKET/objects/deploy/\")"

DEPLOY_ROLES=(
  roles/cloudbuild.builds.editor           # start builds (they run as hotato-build: act-as below)
  roles/run.developer                      # roll out services and jobs, shift traffic
  roles/serviceusage.serviceUsageConsumer  # make API calls billed to the project
  roles/serviceusage.serviceUsageViewer    # bench-go-live.sh --check lists enabled APIs
  roles/cloudscheduler.viewer              # bench-go-live.sh --check reads its schedule
  roles/secretmanager.viewer               # hosted-golive.sh --check: secret versions exist (no values)
  roles/iam.securityReviewer               # bench-go-live.sh --check reads the project IAM policy
  roles/cloudsql.viewer                    # a hotato-cloud revision names its Cloud SQL instance
)
TF_ROLES=(
  roles/artifactregistry.admin roles/cloudbuild.builds.editor roles/cloudfunctions.admin
  roles/cloudscheduler.admin roles/cloudsql.admin roles/eventarc.admin roles/iam.serviceAccountAdmin
  roles/iam.serviceAccountUser roles/iam.workloadIdentityPoolAdmin roles/logging.configWriter
  roles/monitoring.editor roles/pubsub.admin roles/resourcemanager.projectIamAdmin roles/run.admin
  roles/serviceusage.serviceUsageAdmin roles/storage.admin roles/workflows.admin roles/browser
  "$SECRETS_ROLE"
)
SECRETS_PERMS=secretmanager.secrets.create,secretmanager.secrets.delete,secretmanager.secrets.get,secretmanager.secrets.getIamPolicy,secretmanager.secrets.list,secretmanager.secrets.setIamPolicy,secretmanager.secrets.update,secretmanager.versions.list,secretmanager.locations.get,secretmanager.locations.list
APIS=(iam.googleapis.com iamcredentials.googleapis.com sts.googleapis.com)

g() { gcloud --configuration "$GCLOUD_CONFIG" --project "$PROJECT_ID" --quiet "$@"; }
gs() { gcloud --configuration "$GCLOUD_CONFIG" --quiet "$@"; }
PENDING=0
FAILED=0
line() { printf '  %-5s %s\n' "$1" "$2"; }
# ensure <label> <check command...> -- <action command...>
# check mode: GREEN or RED. install: skip when GREEN, else run the action (or print it with --dry-run).
ensure() {
  local label=$1; shift
  local chk=()
  while [ "$1" != -- ]; do chk+=("$1"); shift; done; shift
  if "${chk[@]}"; then line GREEN "$label"; return 0; fi
  if [ "$MODE" = check ]; then line RED "$label"; PENDING=$((PENDING + 1)); return 0; fi
  if [ "$DRY" = 1 ]; then line TODO "$label"; printf '        + %s\n' "$*"; return 0; fi
  if "$@" >/dev/null; then line DONE "$label"; else line FAIL "$label"; FAILED=1; fi
}
# undo_step <label> <check: still on?> -- <action...>
undo_step() {
  local label=$1; shift
  local chk=()
  while [ "$1" != -- ]; do chk+=("$1"); shift; done; shift
  if ! "${chk[@]}"; then line OFF "$label"; return 0; fi
  if [ "$DRY" = 1 ]; then line TODO "$label"; printf '        + %s\n' "$*"; return 0; fi
  if "$@" >/dev/null; then line OFF "$label (now)"; else line FAIL "$label"; FAILED=1; fi
}

# ---- policy helpers (read-only) ----------------------------------------------------------------
# has_binding <role> <member> [condition title] ; policy JSON on stdin
has_binding() {
  python3 -c '
import json, sys
role, member = sys.argv[1], sys.argv[2]
title = sys.argv[3] if len(sys.argv) > 3 else None
try: p = json.load(sys.stdin)
except Exception: sys.exit(1)
for b in p.get("bindings", []):
    c = (b.get("condition") or {}).get("title")
    if b.get("role") == role and member in b.get("members", []) and c == title:
        sys.exit(0)
sys.exit(1)' "$@"
}
project_has() { g projects get-iam-policy "$PROJECT_ID" --format=json 2>/dev/null | has_binding "$1" "$2"; }
sa_has() { g iam service-accounts get-iam-policy "$1" --format=json 2>/dev/null | has_binding "$2" "$3"; }
bucket_has() { gs storage buckets get-iam-policy "gs://$1" --format=json 2>/dev/null | has_binding "$2" "$3" "${4:-}"; }
bucket_has_plain() { gs storage buckets get-iam-policy "gs://$1" --format=json 2>/dev/null | has_binding "$2" "$3"; }
repo_has() { g artifacts repositories get-iam-policy hotato --location "$REGION" --format=json 2>/dev/null | has_binding "$1" "$2"; }
field() { python3 -c "import json,sys
try: d=json.load(sys.stdin)
except Exception: sys.exit(1)
print(eval(sys.argv[1]))" "$1"; }

api_on() { grep -qx "$1" <<<"$ENABLED_APIS"; }
pool_state() { g iam workload-identity-pools describe "$POOL" --location global --format=json 2>/dev/null \
  | field '("DISABLED" if d.get("disabled") else d.get("state",""))' || echo MISSING; }
pool_ok() { [ "$(pool_state)" = ACTIVE ]; }
pool_make() {
  case "$(pool_state)" in
    MISSING) g iam workload-identity-pools create "$POOL" --location global --display-name "hotato deploy (GitHub)" \
      --description "deploy.yml on main of $REPO, environment $ENV_NAME" ;;
    DELETED) g iam workload-identity-pools undelete "$POOL" --location global ;;
    *) g iam workload-identity-pools update "$POOL" --location global --no-disabled ;;
  esac
}
provider_json() { g iam workload-identity-pools providers describe "$PROVIDER" --location global \
  --workload-identity-pool "$POOL" --format=json 2>/dev/null || true; }
provider_ok() {
  provider_json | python3 -c '
import json, sys
try: d = json.load(sys.stdin)
except Exception: sys.exit(1)
want_map = dict(kv.split("=", 1) for kv in sys.argv[1].split(","))
ok = (d.get("state") == "ACTIVE" and not d.get("disabled") and d.get("attributeCondition") == sys.argv[2]
      and d.get("attributeMapping") == want_map
      and d.get("oidc", {}).get("issuerUri") == "https://token.actions.githubusercontent.com")
sys.exit(0 if ok else 1)' "$MAPPING" "$CONDITION"
}
provider_make() {
  local state
  state=$(provider_json | field 'd.get("state","")' 2>/dev/null || echo "")
  if [ -z "$state" ]; then
    g iam workload-identity-pools providers create-oidc "$PROVIDER" --location global --workload-identity-pool "$POOL" \
      --display-name "GitHub $REPO main" --issuer-uri https://token.actions.githubusercontent.com \
      --attribute-mapping "$MAPPING" --attribute-condition "$CONDITION"
  else
    [ "$state" = DELETED ] && g iam workload-identity-pools providers undelete "$PROVIDER" --location global --workload-identity-pool "$POOL"
    g iam workload-identity-pools providers update-oidc "$PROVIDER" --location global --workload-identity-pool "$POOL" \
      --issuer-uri https://token.actions.githubusercontent.com --attribute-mapping "$MAPPING" \
      --attribute-condition "$CONDITION" --no-disabled
  fi
}
provider_on() { provider_json | field 'd.get("state")=="ACTIVE" and not d.get("disabled")' 2>/dev/null | grep -qx True; }
sa_state() { g iam service-accounts describe "$1" --format=json 2>/dev/null | field '"DISABLED" if d.get("disabled") else "ACTIVE"' || echo MISSING; }
sa_ok() { [ "$(sa_state "$1")" = ACTIVE ]; }
sa_make() {  # <email> <display name>
  case "$(sa_state "$1")" in
    MISSING) g iam service-accounts create "${1%%@*}" --display-name "$2" ;;
    *) g iam service-accounts enable "$1" ;;
  esac
  # a new account takes a few seconds to be visible to IAM bindings
  local _n; for _n in 1 2 3 4 5 6 7 8 9 10 11 12; do sa_ok "$1" && return 0; sleep 5; done
  return 1
}
retry() {  # a grant made right after its account was created can fail until IAM catches up
  local _n; for _n in 1 2 3 4 5 6; do "$@" && return 0; sleep 5; done; return 1
}
role_ok() {
  g iam roles describe "$SECRETS_ROLE_ID" --project "$PROJECT_ID" --format=json 2>/dev/null | python3 -c '
import json, sys
try: d = json.load(sys.stdin)
except Exception: sys.exit(1)
sys.exit(0 if not d.get("deleted") and set(sys.argv[1].split(",")) <= set(d.get("includedPermissions", [])) else 1)' "$SECRETS_PERMS"
}
role_make() {
  local st
  st=$(g iam roles describe "$SECRETS_ROLE_ID" --project "$PROJECT_ID" --format='value(deleted)' 2>/dev/null) || st=MISSING
  case "$st" in
    MISSING) g iam roles create "$SECRETS_ROLE_ID" --project "$PROJECT_ID" --title "hotato Terraform: Secret Manager without values" \
      --description "Manage secrets and their IAM; cannot read a secret value" --permissions "$SECRETS_PERMS" --stage GA ;;
    True) g iam roles undelete "$SECRETS_ROLE_ID" --project "$PROJECT_ID"
          g iam roles update "$SECRETS_ROLE_ID" --project "$PROJECT_ID" --permissions "$SECRETS_PERMS" ;;
    *) g iam roles update "$SECRETS_ROLE_ID" --project "$PROJECT_ID" --permissions "$SECRETS_PERMS" ;;
  esac
}

# ---- GitHub ------------------------------------------------------------------------------------
env_ok() {
  gh api "repos/$REPO/environments/$ENV_NAME" 2>/dev/null | field 'd["deployment_branch_policy"]["custom_branch_policies"]' 2>/dev/null | grep -qx True \
    && gh api "repos/$REPO/environments/$ENV_NAME/deployment-branch-policies" --jq '.branch_policies[] | select(.type=="branch") | .name' 2>/dev/null | grep -qx main
}
env_make() {
  # keep the environment's existing protection rules (reviewers, wait timer): a PUT without them clears them
  local body
  local cur
  cur=$(gh api "repos/$REPO/environments/$ENV_NAME" 2>/dev/null) || cur='{}'   # 404 on the first run
  body=$(printf '%s' "$cur" | python3 -c '
import json, sys
try: d = json.load(sys.stdin)
except Exception: d = {}
if "protection_rules" not in d: d = {}
out = {"deployment_branch_policy": {"protected_branches": False, "custom_branch_policies": True}}
for r in d.get("protection_rules", []):
    if r.get("type") == "wait_timer": out["wait_timer"] = r.get("wait_timer", 0)
    if r.get("type") == "required_reviewers":
        out["reviewers"] = [{"type": x["type"], "id": x["reviewer"]["id"]} for x in r.get("reviewers", [])]
        out["prevent_self_review"] = r.get("prevent_self_review", False)
print(json.dumps(out))')
  printf '%s' "$body" | gh api -X PUT "repos/$REPO/environments/$ENV_NAME" --input - >/dev/null
  gh api "repos/$REPO/environments/$ENV_NAME/deployment-branch-policies" --jq '.branch_policies[] | select(.type=="branch") | .name' \
    | grep -qx main || gh api -X POST "repos/$REPO/environments/$ENV_NAME/deployment-branch-policies" -f name=main -f type=branch >/dev/null
}
var_value() { gh variable list -R "$REPO" --json name,value 2>/dev/null | field "next((v['value'] for v in d if v['name']=='$1'), '')"; }
var_ok() { [ "$(var_value "$1")" = "$2" ]; }
var_set() { gh variable set "$1" --body "$2" -R "$REPO"; }

# ---- preflight (read-only) ---------------------------------------------------------------------
command -v gcloud >/dev/null || { echo "missing: gcloud" >&2; exit 2; }
command -v gh >/dev/null || { echo "missing: gh" >&2; exit 2; }
command -v python3 >/dev/null || { echo "missing: python3" >&2; exit 2; }
echo "== install-deploy-pipeline ${MODE}$([ "$DRY" = 1 ] && echo ' (dry run)') $(date -u +%FT%TZ) project=$PROJECT_ID repo=$REPO"
PROJECT_NUMBER=$(g projects describe "$PROJECT_ID" --format='value(projectNumber)') \
  || { echo "gcloud configuration '$GCLOUD_CONFIG' cannot read project $PROJECT_ID" >&2; exit 2; }
REPO_ID=$(gh api "repos/$REPO" --jq .id) || { echo "gh cannot read $REPO (gh auth status)" >&2; exit 2; }
PROVIDER_NAME="projects/$PROJECT_NUMBER/locations/global/workloadIdentityPools/$POOL/providers/$PROVIDER"
PRINCIPAL="principalSet://iam.googleapis.com/projects/$PROJECT_NUMBER/locations/global/workloadIdentityPools/$POOL/attribute.repository_id/$REPO_ID"
MAPPING="google.subject=assertion.sub,attribute.repository=assertion.repository,attribute.repository_id=assertion.repository_id,attribute.ref=assertion.ref,attribute.environment=assertion.environment,attribute.job_workflow_ref=assertion.job_workflow_ref"
CONDITION="assertion.repository_id == \"$REPO_ID\" && assertion.repository == \"$REPO\" && assertion.ref == \"refs/heads/main\" && assertion.event_name in [\"push\", \"workflow_dispatch\"] && assertion.environment == \"$ENV_NAME\" && assertion.job_workflow_ref == \"$REPO/$WORKFLOW@refs/heads/main\""

# Cloud Run runtime accounts the pipeline deploys as (it needs act-as on each): the hotato-* jobs,
# and the services hotato-monitor, hotato-billing, hotato-cloud.
RUNTIME_SAS=$( { g run jobs list --region "$REGION" --format='value(metadata.name,spec.template.spec.template.spec.serviceAccountName)' 2>/dev/null \
                   | awk '$1 ~ /^hotato-/ {print $2}'
                 g run services list --region "$REGION" --format='value(metadata.name,spec.template.spec.serviceAccountName)' 2>/dev/null \
                   | awk '$1 ~ /^hotato-(monitor|billing|cloud)$/ {print $2}'; } | grep -v '^$' | sort -u || true)

declare -A VARS=(
  [GCP_PROJECT_ID]=$PROJECT_ID [GCP_REGION]=$REGION [GCP_WORKLOAD_IDENTITY_PROVIDER]=$PROVIDER_NAME
  [GCP_DEPLOY_SA]=$DEPLOY_SA [GCP_TERRAFORM_SA]=$TF_SA [GCP_TFSTATE_BUCKET]=$TFSTATE_BUCKET
)

# ---- undo --------------------------------------------------------------------------------------
if [ "$MODE" = undo ]; then
  mkdir -p "$STATE_DIR"
  saved="$STATE_DIR/repo-variables-$(date -u +%Y%m%dT%H%M%SZ).env"
  if [ "$DRY" = 0 ]; then
    for v in "${!VARS[@]}"; do printf '%s=%s\n' "$v" "$(var_value "$v")"; done > "$saved"
    echo "  saved the repository variables to $saved"
  fi
  echo "GitHub"
  for v in "${!VARS[@]}"; do
    undo_step "variable $v" test -n "$(var_value "$v")" -- gh variable delete "$v" -R "$REPO"
  done
  echo "Google Cloud"
  undo_step "provider $PROVIDER" provider_on -- g iam workload-identity-pools providers update-oidc "$PROVIDER" \
    --location global --workload-identity-pool "$POOL" --disabled
  for sa in "$DEPLOY_SA" "$TF_SA"; do
    undo_step "federation -> ${sa%%@*}" sa_has "$sa" roles/iam.workloadIdentityUser "$PRINCIPAL" -- \
      g iam service-accounts remove-iam-policy-binding "$sa" --role roles/iam.workloadIdentityUser --member "$PRINCIPAL"
  done
  for r in "${DEPLOY_ROLES[@]}"; do
    undo_step "deploy: $r" project_has "$r" "serviceAccount:$DEPLOY_SA" -- \
      g projects remove-iam-policy-binding "$PROJECT_ID" --member "serviceAccount:$DEPLOY_SA" --role "$r" --condition=None
  done
  for r in "${TF_ROLES[@]}"; do
    undo_step "terraform: $r" project_has "$r" "serviceAccount:$TF_SA" -- \
      g projects remove-iam-policy-binding "$PROJECT_ID" --member "serviceAccount:$TF_SA" --role "$r" --condition=None
  done
  for sa in $BUILD_SA $RUNTIME_SAS; do
    undo_step "deploy acts as ${sa%%@*}" sa_has "$sa" roles/iam.serviceAccountUser "serviceAccount:$DEPLOY_SA" -- \
      g iam service-accounts remove-iam-policy-binding "$sa" --role roles/iam.serviceAccountUser --member "serviceAccount:$DEPLOY_SA"
  done
  undo_step "deploy reads image repository hotato" repo_has roles/artifactregistry.reader "serviceAccount:$DEPLOY_SA" -- \
    g artifacts repositories remove-iam-policy-binding hotato --location "$REGION" --role roles/artifactregistry.reader --member "serviceAccount:$DEPLOY_SA"
  for r in roles/storage.objectUser roles/storage.legacyBucketReader; do
    undo_step "deploy: $r on $SOURCE_BUCKET" bucket_has_plain "$SOURCE_BUCKET" "$r" "serviceAccount:$DEPLOY_SA" -- \
      gs storage buckets remove-iam-policy-binding "gs://$SOURCE_BUCKET" --member "serviceAccount:$DEPLOY_SA" --role "$r" --condition=None
  done
  undo_step "deploy reads $STATE_BUCKET" bucket_has_plain "$STATE_BUCKET" roles/storage.objectViewer "serviceAccount:$DEPLOY_SA" -- \
    gs storage buckets remove-iam-policy-binding "gs://$STATE_BUCKET" --member "serviceAccount:$DEPLOY_SA" --role roles/storage.objectViewer --condition=None
  undo_step "deploy writes $STATE_BUCKET/deploy/" bucket_has "$STATE_BUCKET" roles/storage.objectUser "serviceAccount:$DEPLOY_SA" "$LEDGER_TITLE" -- \
    gs storage buckets remove-iam-policy-binding "gs://$STATE_BUCKET" --member "serviceAccount:$DEPLOY_SA" --role roles/storage.objectUser \
    --condition "expression=$LEDGER_EXPR,title=$LEDGER_TITLE"
  for sa in "$DEPLOY_SA" "$TF_SA"; do
    undo_step "account ${sa%%@*}" sa_ok "$sa" -- g iam service-accounts disable "$sa"
  done
  echo "Left in place (re-running the install turns them back on). To delete them for good:"
  echo "  gcloud --configuration $GCLOUD_CONFIG --project $PROJECT_ID iam workload-identity-pools delete $POOL --location global"
  echo "  gcloud --configuration $GCLOUD_CONFIG --project $PROJECT_ID iam service-accounts delete $DEPLOY_SA"
  echo "  gcloud --configuration $GCLOUD_CONFIG --project $PROJECT_ID iam service-accounts delete $TF_SA"
  echo "  gcloud --configuration $GCLOUD_CONFIG --project $PROJECT_ID iam roles delete $SECRETS_ROLE_ID"
  echo "  gh api -X DELETE repos/$REPO/environments/$ENV_NAME"
  [ "$FAILED" = 0 ] || { echo "some steps failed (FAIL above); re-run --undo"; exit 1; }
  exit 0
fi

# ---- install / check ---------------------------------------------------------------------------
ENABLED_APIS=$(g services list --enabled --format='value(config.name)')
echo "1. APIs"
for api in "${APIS[@]}"; do ensure "api $api" api_on "$api" -- g services enable "$api"; done
# enabling refreshes the list for the checks below
[ "$MODE" = install ] && [ "$DRY" = 0 ] && ENABLED_APIS=$(g services list --enabled --format='value(config.name)')

echo "2. Workload Identity Federation (GitHub $REPO, main, deploy.yml, environment $ENV_NAME)"
ensure "pool $POOL" pool_ok -- pool_make
ensure "provider $PROVIDER (condition and mapping current)" provider_ok -- provider_make

echo "3. deploy account ${DEPLOY_SA%%@*}"
ensure "account exists and is enabled" sa_ok "$DEPLOY_SA" -- sa_make "$DEPLOY_SA" "GitHub deploy.yml: builds images, rolls out Cloud Run"
ensure "federation may act as it" sa_has "$DEPLOY_SA" roles/iam.workloadIdentityUser "$PRINCIPAL" -- \
  retry g iam service-accounts add-iam-policy-binding "$DEPLOY_SA" --role roles/iam.workloadIdentityUser --member "$PRINCIPAL"
for r in "${DEPLOY_ROLES[@]}"; do
  ensure "$r" project_has "$r" "serviceAccount:$DEPLOY_SA" -- \
    retry g projects add-iam-policy-binding "$PROJECT_ID" --member "serviceAccount:$DEPLOY_SA" --role "$r" --condition=None
done
for sa in $BUILD_SA $RUNTIME_SAS; do
  ensure "acts as ${sa%%@*}" sa_has "$sa" roles/iam.serviceAccountUser "serviceAccount:$DEPLOY_SA" -- \
    g iam service-accounts add-iam-policy-binding "$sa" --role roles/iam.serviceAccountUser --member "serviceAccount:$DEPLOY_SA"
done
ensure "reads image repository hotato" repo_has roles/artifactregistry.reader "serviceAccount:$DEPLOY_SA" -- \
  g artifacts repositories add-iam-policy-binding hotato --location "$REGION" --role roles/artifactregistry.reader --member "serviceAccount:$DEPLOY_SA"
for r in roles/storage.objectUser roles/storage.legacyBucketReader; do
  ensure "$r on $SOURCE_BUCKET (build source upload)" bucket_has_plain "$SOURCE_BUCKET" "$r" "serviceAccount:$DEPLOY_SA" -- \
    gs storage buckets add-iam-policy-binding "gs://$SOURCE_BUCKET" --member "serviceAccount:$DEPLOY_SA" --role "$r" --condition=None
done
ensure "reads $STATE_BUCKET (gates)" bucket_has_plain "$STATE_BUCKET" roles/storage.objectViewer "serviceAccount:$DEPLOY_SA" -- \
  gs storage buckets add-iam-policy-binding "gs://$STATE_BUCKET" --member "serviceAccount:$DEPLOY_SA" --role roles/storage.objectViewer --condition=None
ensure "writes $STATE_BUCKET/deploy/ only (deploy ledger)" bucket_has "$STATE_BUCKET" roles/storage.objectUser "serviceAccount:$DEPLOY_SA" "$LEDGER_TITLE" -- \
  gs storage buckets add-iam-policy-binding "gs://$STATE_BUCKET" --member "serviceAccount:$DEPLOY_SA" --role roles/storage.objectUser \
  --condition "expression=$LEDGER_EXPR,title=$LEDGER_TITLE"

echo "4. terraform account ${TF_SA%%@*}"
ensure "custom role $SECRETS_ROLE_ID (secrets without values)" role_ok -- role_make
ensure "account exists and is enabled" sa_ok "$TF_SA" -- sa_make "$TF_SA" "GitHub deploy.yml: terraform plan and apply of autopilot/infra"
ensure "federation may act as it" sa_has "$TF_SA" roles/iam.workloadIdentityUser "$PRINCIPAL" -- \
  retry g iam service-accounts add-iam-policy-binding "$TF_SA" --role roles/iam.workloadIdentityUser --member "$PRINCIPAL"
for r in "${TF_ROLES[@]}"; do
  ensure "$r" project_has "$r" "serviceAccount:$TF_SA" -- \
    retry g projects add-iam-policy-binding "$PROJECT_ID" --member "serviceAccount:$TF_SA" --role "$r" --condition=None
done

echo "5. GitHub environment $ENV_NAME (deploys from main only)"
ensure "environment $ENV_NAME, branch policy main" env_ok -- env_make

echo "6. repository variables"
for v in GCP_PROJECT_ID GCP_REGION GCP_WORKLOAD_IDENTITY_PROVIDER GCP_DEPLOY_SA GCP_TERRAFORM_SA GCP_TFSTATE_BUCKET; do
  ensure "$v = ${VARS[$v]}" var_ok "$v" "${VARS[$v]}" -- var_set "$v" "${VARS[$v]}"
done

if [ "$MODE" = check ]; then
  if [ "$PENDING" = 0 ]; then echo "all done: merges to main deploy themselves"; exit 0; fi
  echo "$PENDING item(s) not done: run $0"; exit 1
fi
[ "$FAILED" = 0 ] || { echo "some items failed (FAIL above): fix and re-run $0"; exit 1; }
if [ "$DRY" = 1 ]; then echo "dry run: nothing changed"; else
  echo "done. Check: $0 --check. Optional: add required reviewers to the $ENV_NAME environment in the repository settings."
fi
