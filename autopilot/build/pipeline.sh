#!/usr/bin/env bash
# Deploy pipeline driver: the mechanics behind .github/workflows/deploy.yml (docs/DEPLOY.md).
# The workflow only authenticates and calls this script, so every step can also be run by hand
# from a checkout with gcloud signed in (CLOUDSDK_ACTIVE_CONFIG_NAME=fleet).
#
#   autopilot/build/pipeline.sh changed                 components to deploy, from what changed
#                                                       since each one was last deployed
#   autopilot/build/pipeline.sh infra plan              terraform init + plan (refuses deletes
#                                                       unless ALLOW_DESTROY=1)
#   autopilot/build/pipeline.sh infra apply             apply the saved plan, then re-plan: the
#                                                       gate is "nothing left to change"
#   autopilot/build/pipeline.sh ship <component>        build, deploy, gate; on a failed deploy or
#                                                       gate, roll back to the previous revision
#   autopilot/build/pipeline.sh rollback <component>    roll back to the snapshot ship took
#   autopilot/build/pipeline.sh record <component>      mark HEAD as deployed for a component
#                                                       (the ledger "changed" reads)
#   autopilot/build/pipeline.sh summary                 markdown table of this run's results
#
# Add --dry-run before the command (or set DRY_RUN=1) to print every change and make none.
# Components: infra (autopilot/infra), jobs (every hotato-* Cloud Run job on the jobs image, and
# the hotato-monitor service), billing (hotato-billing, hotato-sprint-fulfil, hotato-meter),
# hosted (hotato-cloud and its hotato-cloud-retention and hotato-cloud-worker jobs). billing and
# hosted are skipped while Terraform has not created them.
#
# Env: PROJECT_ID (default hotato-autopilot), REGION (us-central1), TFSTATE_BUCKET
# (<project>-tfstate), STATE_BUCKET (<project>-state), LEDGER (gs://<state bucket>/deploy, or a
# local directory), WORK (scratch, default ${RUNNER_TEMP:-/tmp}/hotato-deploy), TF (terraform),
# FORCE (comma list of components, or "all", deployed even when unchanged), ALLOW_DESTROY=1.
# Public logs: the script prints resource names and states, never tfvars, secrets or plan values.
set -euo pipefail

DRY=0
[ "${DRY_RUN:-0}" = 1 ] && DRY=1
if [ "${1:-}" = "--dry-run" ]; then DRY=1; shift; fi
CMD=${1:-}
[ -n "$CMD" ] || { sed -n 2,30p "$0"; exit 2; }
shift

cd "$(git rev-parse --show-toplevel)"
PROJECT_ID=${PROJECT_ID:-hotato-autopilot}
REGION=${REGION:-us-central1}
export PROJECT_ID REGION   # the --check scripts read both
TFSTATE_BUCKET=${TFSTATE_BUCKET:-$PROJECT_ID-tfstate}
STATE_BUCKET=${STATE_BUCKET:-$PROJECT_ID-state}
LEDGER=${LEDGER:-gs://$STATE_BUCKET/deploy}
WORK=${WORK:-${RUNNER_TEMP:-/tmp}/hotato-deploy}
TF=${TF:-terraform}
AR="$REGION-docker.pkg.dev/$PROJECT_ID/hotato"
BUILD_SA="projects/$PROJECT_ID/serviceAccounts/hotato-build@$PROJECT_ID.iam.gserviceaccount.com"
HEAD=$(git rev-parse HEAD)
TAG=${HEAD:0:12}
mkdir -p "$WORK"

COMPONENTS="infra jobs billing hosted"
paths() {  # what each component's image or plan runs: code only (R944, 4 Dec 2026). Tests, docs and
  # licence text are checked on GitHub before the merge and change nothing a deployed service does.
  case "$1" in
    infra) echo "autopilot/infra" ;;
    jobs) echo "autopilot/jobs autopilot/scan autopilot/gates autopilot/tests autopilot/requirements.txt \
      autopilot/requirements-dev.txt autopilot/build/Dockerfile.jobs autopilot/build/Dockerfile.monitor \
      autopilot/build/cloudbuild.yaml autopilot/build/benchmark-baseline.json autopilot/build/benchmark_check.py \
      autopilot/build/copycheck.py src pyproject.toml bench atlas" ;;
    billing) echo "autopilot/billing autopilot/jobs autopilot/gates autopilot/build/Dockerfile.billing \
      autopilot/build/cloudbuild-billing.yaml src pyproject.toml" ;;
    hosted) echo "src pyproject.toml deploy/cloud-start.py \
      deploy/seed-demo.py Dockerfile.cloud autopilot/build/cloudbuild-hosted.yaml" ;;
    *) die "unknown component: $1 (one of: $COMPONENTS)" ;;
  esac
}

say() { printf '%s\n' "$*" >&2; }
die() { say "pipeline: $*"; exit 1; }
gc() { gcloud --project "$PROJECT_ID" --quiet "$@"; }
run() {  # a change: printed always, made unless --dry-run
  printf '+ %s\n' "$*" >&2
  [ "$DRY" = 1 ] || "$@"
}
result() { printf '%s\t%s\n' "$1" "$2" > "$WORK/$1.result"; say "== $1: $2"; }
json() {  # <python using d> ; describe JSON on stdin, unreadable input fails quietly
  python3 -c "import json,sys
try: d=json.load(sys.stdin)
except Exception: sys.exit('  could not read the describe output')
$1"
}

# ---- ledger: what each component last deployed -----------------------------------------------
ledger_cat() {  # <name> : the object's text, or nothing when it does not exist; any other error stops
  case "$LEDGER" in
    gs://*)
      local out
      if out=$(gcloud storage cat "$LEDGER/$1" 2>&1); then printf '%s' "$out"
      elif [[ "$out" == *"matched no objects"* || "$out" == *"No URLs matched"* || "$out" == *"404"* ]]; then :
      else die "cannot read the deploy ledger $LEDGER/$1 (a read error is never taken as 'not deployed')"; fi ;;
    *) cat "$LEDGER/$1" 2>/dev/null || true ;;
  esac
}
ledger_put() {  # <name> ; content on stdin
  local tmp; tmp=$(mktemp "$WORK/ledger.XXXXXX"); cat > "$tmp"
  printf '+ ledger %s/%s\n' "$LEDGER" "$1" >&2
  [ "$DRY" = 1 ] && return 0
  case "$LEDGER" in
    gs://*) gcloud storage cp --quiet "$tmp" "$LEDGER/$1" >/dev/null ;;
    *) mkdir -p "$LEDGER/$(dirname "$1")"; cp "$tmp" "$LEDGER/$1" ;;
  esac
}
last_commit() { ledger_cat "$1.json" | python3 -c "import json,sys
try: print(json.load(sys.stdin).get('commit',''))
except Exception: pass"; }

# ---- changed ----------------------------------------------------------------------------------
forced() {  # <component> : listed in FORCE
  local f=${FORCE:-}
  [[ "$f" =~ ^[a-z,\ ]*$ ]] || die "FORCE may hold only component names and commas"
  [ "$f" = all ] && return 0
  [[ ",${f// /}," == *",$1,"* ]]
}
# shellcheck disable=SC2046  # $(paths) splits into one argument per path on purpose
cmd_changed() {
  local out="" c last
  for c in $COMPONENTS; do
    if forced "$c"; then say "$c: forced"; out="$out $c"; continue; fi
    last=$(last_commit "$c")
    if [ -z "$last" ]; then
      say "$c: no deploy recorded yet"; out="$out $c"
    elif ! git cat-file -e "$last^{commit}" 2>/dev/null; then
      say "$c: last deployed commit ${last:0:12} is not in this history"; out="$out $c"
    elif [ "$last" = "$HEAD" ]; then
      say "$c: already at ${TAG}"
    elif git diff --quiet "$last" "$HEAD" -- $(paths "$c"); then
      say "$c: unchanged since ${last:0:12}"
    else
      say "$c: changed since ${last:0:12}"; out="$out $c"
    fi
  done
  # comma-framed so the workflow can test contains(components, ',jobs,')
  out=$(echo "$out" | xargs | tr ' ' ',')
  echo "components=,${out},"
}

# ---- infra ------------------------------------------------------------------------------------
tf_init() {
  gcloud storage cp --quiet "gs://$TFSTATE_BUCKET/config/hotato.tfvars" "$WORK/hotato.tfvars" >/dev/null \
    || die "could not read gs://$TFSTATE_BUCKET/config/hotato.tfvars (bootstrap.sh uploads it)"
  (cd autopilot/infra && "$TF" init -input=false -no-color -reconfigure \
    -backend-config="bucket=$TFSTATE_BUCKET" >/dev/null) || die "terraform init failed"
}
tf_plan() {  # <plan file> <lock true|false> ; returns terraform's -detailed-exitcode
  local rc=0
  (cd autopilot/infra && "$TF" plan -input=false -no-color -lock="$2" -detailed-exitcode \
    -var-file="$WORK/hotato.tfvars" -out="$1" > "$WORK/plan.log" 2>&1) || rc=$?
  if [ "$rc" = 1 ]; then  # error headings only: the details may quote values and the log is public
    grep -E '^(│ )?Error: ' "$WORK/plan.log" >&2 || say "terraform plan failed (details withheld from the public log)"
  fi
  return "$rc"
}
plan_actions() {  # <plan file> : "action address" per changed resource, no attribute values
  (cd autopilot/infra && "$TF" show -json "$1") | python3 -c '
import json, sys
for r in json.load(sys.stdin).get("resource_changes", []):
    a = r["change"]["actions"]
    if a in (["no-op"], ["read"]): continue
    act = "replace" if "delete" in a and "create" in a else a[0]
    print(act, r["address"])'
}
cmd_infra() {
  local sub=${1:-} rc=0
  case "$sub" in
    plan)
      tf_init
      tf_plan "$WORK/tfplan" true || rc=$?
      case "$rc" in
        0) : > "$WORK/infra.actions"; result infra "plan: no changes" ;;
        2) plan_actions "$WORK/tfplan" | tee "$WORK/infra.actions" >&2
           result infra "plan: $(wc -l < "$WORK/infra.actions") resource changes (applied only when autopilot/infra changed)" ;;
        *) result infra "plan failed"; exit 1 ;;
      esac
      echo "$rc" > "$WORK/infra.plan.rc" ;;
    apply)
      [ -f "$WORK/infra.plan.rc" ] || die "run 'infra plan' first"
      if [ "$(cat "$WORK/infra.plan.rc")" = 0 ]; then
        result infra "no changes"; return 0
      fi
      # the Cloud Build trigger hotato-infra-apply (maintenance.tf, self_maintain = true) applies the
      # same pushes: two appliers would race for the state lock, so the trigger keeps the job then
      if grep -qE '^[[:space:]]*self_maintain[[:space:]]*=[[:space:]]*true' "$WORK/hotato.tfvars"; then
        result infra "not applied: self_maintain = true, the hotato-infra-apply trigger applies infra"; return 0
      fi
      # Replacing a content-addressed upload (the kill-switch source zip, named by its source hash)
      # loses nothing: it is the one replacement the deploy makes without allow_destroy.
      if grep -E '^(delete|replace) ' "$WORK/infra.actions" | grep -vqE '^replace google_storage_bucket_object\.killswitch_src$' \
         && [ "${ALLOW_DESTROY:-0}" != 1 ]; then
        result infra "refused: the plan deletes or replaces resources (dispatch with allow_destroy)"
        exit 3
      fi
      printf '+ terraform apply (%s changes)\n' "$(wc -l < "$WORK/infra.actions")" >&2
      if [ "$DRY" = 1 ]; then result infra "dry run: apply not made"; return 0; fi
      (cd autopilot/infra && "$TF" apply -input=false -no-color "$WORK/tfplan" > "$WORK/apply.log" 2>&1) || rc=$?
      grep -E '^(│ )?Error: |^Apply complete' "$WORK/apply.log" >&2 || true
      [ "$rc" = 0 ] || { result infra "apply failed (no automatic rollback: revert the commit)"; exit 1; }
      rc=0; tf_plan "$WORK/tfplan.after" false || rc=$?
      if [ "$rc" = 0 ]; then result infra "applied; re-plan clean"
      else result infra "applied, but the re-plan still shows changes (exit $rc)"; exit 1; fi ;;
    *) die "usage: infra plan|apply" ;;
  esac
}

# ---- components: targets, build, deploy, gate, rollback ---------------------------------------
svc_exists() { gc run services describe "$1" --region "$REGION" --format='value(metadata.name)' >/dev/null 2>&1; }
job_exists() { gc run jobs describe "$1" --region "$REGION" --format='value(metadata.name)' >/dev/null 2>&1; }

# Prints "service <name> <image key>" and "job <name> <image key>" lines; image key = file in $WORK.
targets() {
  case "$1" in
    jobs)
      echo "service hotato-monitor monitor"
      # every hotato-* job except the two that run the billing image (deploy-billing.sh) and
      # the two that run the hosted app's image (component hosted)
      gc run jobs list --region "$REGION" --format='value(metadata.name)' \
        | { grep -E '^hotato-' || true; } \
        | { grep -vE '^hotato-(meter|sprint-fulfil|cloud-retention|cloud-worker)$' || true; } \
        | sed 's/^/job /; s/$/ jobs/' ;;
    billing)
      echo "service hotato-billing billing"
      local j; for j in hotato-sprint-fulfil hotato-meter; do
        if job_exists "$j"; then echo "job $j billing"; fi
      done ;;
    hosted)
      echo "service hotato-cloud cloud"
      local h; for h in hotato-cloud-retention hotato-cloud-worker; do
        if job_exists "$h"; then echo "job $h cloud"; fi
      done ;;
  esac
}
provisioned() {  # <component> : Terraform has made what it deploys to
  case "$1" in
    jobs) svc_exists hotato-monitor ;;
    billing) svc_exists hotato-billing ;;
    hosted)  # deploy-hosted.sh refuses until the secrets are wired; so does the pipeline
      svc_exists hotato-cloud && gc run services describe hotato-cloud --region "$REGION" \
        --format='value(spec.template.spec.containers[0].env)' | grep -q HOTATO_CLOUD_SECRET ;;
  esac
}
check_script() {  # the component's existing read-only --check, if it has one
  case "$1" in
    jobs) echo autopilot/operator/bench-go-live.sh ;;
    hosted) echo autopilot/infra/hosted-golive.sh ;;
    *) echo "" ;;
  esac
}
health_path() {
  # hotato-monitor: /robots.txt is the one path its token does not gate (Dockerfile.monitor)
  # Cloud Run reserves /healthz on run.app (its own 404, never the container), so /health
  case "$1" in hotato-cloud|hotato-billing) echo /health ;; hotato-monitor) echo /robots.txt ;; esac
}

image_exists() { gc artifacts docker images describe "$1" --format='value(image_summary.digest)' >/dev/null 2>&1; }
wait_build() {  # <build id> ; up to 80 min
  local id=$1 st i misses=0
  [ -n "$id" ] || { say "no build id: the submit failed"; return 1; }
  for i in $(seq 1 160); do
    if ! st=$(gc builds describe "$id" --region "$REGION" --format='value(status)'); then
      misses=$((misses + 1)); [ "$misses" -ge 5 ] && { say "build $id: cannot read its status"; return 1; }
      sleep 30; continue
    fi
    misses=0
    case "$st" in
      SUCCESS) say "build $id: SUCCESS"; return 0 ;;
      FAILURE|INTERNAL_ERROR|TIMEOUT|CANCELLED|EXPIRED)
        say "build $id: $st (logs: https://console.cloud.google.com/cloud-build/builds;region=$REGION/$id?project=$PROJECT_ID)"
        return 1 ;;
    esac
    [ $((i % 10)) = 0 ] && say "build $id: $st"
    sleep 30
  done
  say "build $id: still running after 80 min"; return 1
}
submit() {  # <config> [extra args...] ; prints the build id
  # the workflow keeps its credential files outside the checkout; never upload one by accident
  if compgen -G 'gha-creds-*.json' >/dev/null; then die "a credentials file is inside the checkout: refusing to upload it"; fi
  if [ "$DRY" = 1 ]; then printf '+ gcloud builds submit --config %s %s .\n' "$1" "${*:2}" >&2; echo dry-run; return 0; fi
  gc builds submit --region "$REGION" --async --config "$1" "${@:2}" \
    --gcs-source-staging-dir "gs://${PROJECT_ID}_cloudbuild/source" --format='value(id)' . | tail -n 1
}
cmd_build() {
  local c=$1 id
  case "$c" in
    jobs)
      # one build makes both images (gates and autopilot tests first; _TESTS=false skips the package suite GitHub ran); tagged with the build id, as the
      # Cloud Build deploy step and atlas-fresh-go.sh expect. A re-run reuses this commit's build.
      id=$(ledger_cat "builds/jobs-$HEAD.txt")
      if [ -n "$id" ] && image_exists "$AR/jobs:$id" && image_exists "$AR/monitor:$id"; then
        say "jobs: reusing build $id of ${TAG}"
      else
        id=$(submit autopilot/build/cloudbuild.yaml --substitutions "_REGION=$REGION,_DEPLOY=false,_RELEASE=false,_TESTS=false") || return 1
        [ "$DRY" = 1 ] || wait_build "$id" || return 1
        [ "$DRY" = 1 ] || printf '%s' "$id" | ledger_put "builds/jobs-$HEAD.txt"
      fi
      echo "$AR/jobs:$id" > "$WORK/img.jobs"; echo "$AR/monitor:$id" > "$WORK/img.monitor" ;;
    billing|hosted)
      local name=billing cfg=autopilot/build/cloudbuild-billing.yaml
      [ "$c" = hosted ] && { name=cloud; cfg=autopilot/build/cloudbuild-hosted.yaml; }
      if image_exists "$AR/$name:$TAG"; then
        say "$c: image $name:$TAG already built"
      else
        id=$(submit "$cfg" --substitutions "_REGION=$REGION,_TAG=$TAG" --service-account "$BUILD_SA") || return 1
        [ "$DRY" = 1 ] || wait_build "$id" || return 1
      fi
      echo "$AR/$name:$TAG" > "$WORK/img.$name" ;;
  esac
}

snapshot() {  # <component> : what runs now, for rollback
  local c=$1 kind name key
  : > "$WORK/$c.prev"
  while read -r kind name key; do
    if [ "$kind" = service ]; then
      gc run services describe "$name" --region "$REGION" --format=json | json "
s=d.get('status',{}); print('service', '$name', s.get('latestReadyRevisionName',''), d['spec']['template']['spec']['containers'][0]['image'])"
    else
      printf 'job %s - %s\n' "$name" "$(gc run jobs describe "$name" --region "$REGION" \
        --format='value(spec.template.spec.template.spec.containers[0].image)')"
    fi >> "$WORK/$c.prev"
  done < "$WORK/$c.targets"
}
baseline() {  # <component> <before|after> : run the existing --check, keep its exit code and output
  local s; s=$(check_script "$1"); [ -n "$s" ] || return 0
  local rc=0
  PROJECT=$PROJECT_ID REGION=$REGION timeout 600 "$s" --check \
    > "$WORK/$1.check.$2" 2>&1 < /dev/null || rc=$?
  echo "$rc" > "$WORK/$1.check.$2.rc"
  say "$1: $s --check ($2 deploy) exit $rc"
}
cmd_deploy() {
  local c=$1 kind name key img cur
  while read -r kind name key; do
    img=$(cat "$WORK/img.$key")
    if [ "$kind" = service ]; then
      cur=$(gc run services describe "$name" --region "$REGION" --format='value(spec.template.spec.containers[0].image)')
      if [ "$cur" = "$img" ]; then say "service $name already runs $img"
      else run gc run services update "$name" --region "$REGION" --image "$img" || return 1; fi
      # a rollback pins traffic to a revision; a deploy always serves the latest one again
      run gc run services update-traffic "$name" --region "$REGION" --to-latest >/dev/null || return 1
    else
      cur=$(gc run jobs describe "$name" --region "$REGION" --format='value(spec.template.spec.template.spec.containers[0].image)')
      if [ "$cur" = "$img" ]; then say "job $name already runs $img"
      else run gc run jobs update "$name" --region "$REGION" --image "$img" >/dev/null || return 1; fi
    fi
  done < "$WORK/$c.targets"
}
http_ok() {  # <url> <private 0|1> : 2xx; a private service may answer 401/403 from Cloud Run's front end
  local code i
  for i in 1 2 3 4 5 6; do
    code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 "$1" || true)
    case "$code" in 2??) return 0 ;; 401|403) [ "$2" = 1 ] && return 0 ;; esac
    say "  $1 answered $code (try $i/6)"; sleep 10
  done
  return 1
}
done_lines() {  # the steps a --check reports as done, one per line, sorted
  # hosted-golive.sh prints "  [done] <step>"; bench-go-live.sh prints "<step>  <state>"
  sed -nE 's/^[[:space:]]*\[done\][[:space:]]+(.*)$/\1/p; t; s/^(.*[^[:space:]])[[:space:]]+(present|enabled|granted|clear)$/\1/p' | sort -u
}
cmd_gate() {  # <component> [ready-only]
  local c=$1 mode=${2:-full} kind name key img bad=0 url
  [ "$DRY" = 1 ] && { say "$c: dry run, gate not evaluated"; return 0; }
  while read -r kind name key; do
    img=$(cat "$WORK/img.$key" 2>/dev/null || echo "")
    if [ "$kind" = service ]; then
      # Ready, the newest revision is the ready one, it serves all traffic and runs the new image
      if ! gc run services describe "$name" --region "$REGION" --format=json | json "
s=d.get('status',{}); ready=[x for x in s.get('conditions',[]) if x.get('type')=='Ready']
rev=s.get('latestReadyRevisionName')
served=sum(t.get('percent',0) for t in s.get('traffic',[]) if t.get('latestRevision') or t.get('revisionName')==rev)
img=d['spec']['template']['spec']['containers'][0]['image']
ok=ready and ready[0].get('status')=='True' and rev==s.get('latestCreatedRevisionName') and served==100 and ('$img'=='' or img=='$img')
print('  service $name: ready=%s revision=%s served=%s%% image ok=%s' % (ready and ready[0].get('status'), rev, served, '$img'=='' or img=='$img'), file=sys.stderr)
sys.exit(0 if ok else 1)"; then bad=1; continue; fi
      if [ "$mode" = full ]; then
        url=$(gc run services describe "$name" --region "$REGION" --format='value(status.url)')
        if http_ok "$url$(health_path "$name")" "$([ "$name" = hotato-monitor ] && echo 1 || echo 0)"; then
          say "  service $name: $(health_path "$name") answers"
        else say "  service $name: $(health_path "$name") failed"; bad=1; fi
      fi
    else
      if ! gc run jobs describe "$name" --region "$REGION" --format=json | json "
c=[x for x in d.get('status',{}).get('conditions',[]) if x.get('type')=='Ready']
img=d['spec']['template']['spec']['template']['spec']['containers'][0]['image']
ok=c and c[0].get('status')=='True' and ('$img'=='' or img=='$img')
print('  job $name: ready=%s image ok=%s' % (c and c[0].get('status'), '$img'=='' or img=='$img'), file=sys.stderr)
sys.exit(0 if ok else 1)"; then bad=1; fi
    fi
  done < "$WORK/$c.targets"
  if [ "$mode" = full ] && [ -n "$(check_script "$c")" ]; then
    baseline "$c" after
    # gate on regressions only: a --check that was not green before the deploy (a go-live step
    # still open) says nothing about this deploy
    local lost
    lost=$(comm -23 <(done_lines < "$WORK/$c.check.before") <(done_lines < "$WORK/$c.check.after"))
    if [ -n "$lost" ]; then
      say "  $(check_script "$c") --check: steps done before the deploy and not after:"
      printf '    %s\n' "$lost" >&2
      bad=1
    elif [ "$(cat "$WORK/$c.check.before.rc")" = 0 ] && [ "$(cat "$WORK/$c.check.after.rc")" != 0 ]; then
      say "  $(check_script "$c") --check was green before the deploy and is not now"
      bad=1
    fi
  fi
  return "$bad"
}
cmd_rollback() {
  local c=$1 kind name rev img
  [ -s "$WORK/$c.prev" ] || die "no snapshot for $c in $WORK: nothing to roll back to"
  while read -r kind name rev img; do
    if [ "$kind" = service ]; then
      # traffic back to the last good revision first (fast), then roll that image forward as a
      # new revision, so the service serves "latest" again and Terraform sees no drift
      [ -n "$rev" ] && run gc run services update-traffic "$name" --region "$REGION" --to-revisions "$rev=100" >/dev/null || true
      if ! { run gc run services update "$name" --region "$REGION" --image "$img" >/dev/null \
             && run gc run services update-traffic "$name" --region "$REGION" --to-latest >/dev/null; }; then
        say "  $name: left serving revision $rev (the roll-forward of its image failed)"
      fi
    else
      run gc run jobs update "$name" --region "$REGION" --image "$img" >/dev/null || say "  job $name: rollback failed"
    fi
  done < "$WORK/$c.prev"
  : > "$WORK/img.none"
  sed 's/ [^ ]*$/ none/' "$WORK/$c.targets" > "$WORK/$c.targets.rb"
  cp "$WORK/$c.targets.rb" "$WORK/$c.targets"
  if cmd_gate "$c" ready-only; then say "$c: rolled back, previous revisions ready"
  else say "$c: rolled back, but not every previous revision reports ready"; fi
}
cmd_record() {
  local c=$1 imgs=""
  [ "$DRY" = 1 ] && { say "$c: dry run, not recorded"; return 0; }
  local key
  while read -r key; do
    imgs="$imgs $(cat "$WORK/img.$key" 2>/dev/null || true)"
  done < <(awk '{print $3}' "$WORK/$c.targets" 2>/dev/null | sort -u)
  python3 - "$HEAD" "$imgs" "${GITHUB_SERVER_URL:-}/${GITHUB_REPOSITORY:-}/actions/runs/${GITHUB_RUN_ID:-local}" <<'PY' | ledger_put "$c.json"
import json, sys, datetime
print(json.dumps({"commit": sys.argv[1], "images": sys.argv[2].split(), "run": sys.argv[3],
                  "at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}))
PY
}
cmd_ship() {
  local c=$1
  case "$c" in jobs|billing|hosted) ;; *) die "ship takes jobs, billing or hosted" ;; esac
  if ! provisioned "$c"; then result "$c" "skipped: not provisioned by Terraform yet"; return 0; fi
  targets "$c" > "$WORK/$c.targets"
  cmd_build "$c" || { result "$c" "build failed: nothing deployed"; return 1; }
  snapshot "$c"
  baseline "$c" before
  if cmd_deploy "$c" && cmd_gate "$c"; then
    cmd_record "$c" || { result "$c" "deployed ${TAG}, gate passed; ledger write failed (the next run redeploys)"; return 1; }
    result "$c" "$([ "$DRY" = 1 ] && echo 'dry run: printed only' || echo "deployed ${TAG}, gate passed")"
    return 0
  fi
  say "$c: deploy or gate failed: rolling back"
  cmd_rollback "$c"
  result "$c" "gate failed: rolled back to the previous revision"
  return 1
}
cmd_summary() {
  echo "| component | result |"; echo "|---|---|"
  local c f
  for c in $COMPONENTS; do
    f="$WORK/$c.result"
    if [ -f "$f" ]; then printf '| %s | %s |\n' "$c" "$(cut -f2 "$f")"; else printf '| %s | unchanged, not run |\n' "$c"; fi
  done
  if [ -s "$WORK/infra.actions" ]; then
    echo; echo "Terraform plan: $(wc -l < "$WORK/infra.actions") resource changes"
    echo; echo '```'; cat "$WORK/infra.actions"; echo '```'
  fi
}

case "$CMD" in
  changed) cmd_changed ;;
  infra) cmd_infra "$@" ;;
  ship) cmd_ship "${1:?component}" ;;
  build|deploy|gate|rollback)
    c=${1:?component}; [ -f "$WORK/$c.targets" ] || targets "$c" > "$WORK/$c.targets"; "cmd_$CMD" "$c" ;;
  record) cmd_record "${1:?component}" ;;
  summary) cmd_summary ;;
  *) die "unknown command: $CMD" ;;
esac
