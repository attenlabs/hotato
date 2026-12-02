#!/usr/bin/env bash
# Go-live for the daily turn-taking benchmark (Cloud Run job hotato-bench). Operator-run, idempotent.
#
#   autopilot/operator/bench-go-live.sh --check     report every step, change nothing (exit 0 = all done)
#   autopilot/operator/bench-go-live.sh             do every step that is not done yet
#   autopilot/operator/bench-go-live.sh --undo      pause the schedule and set the bench kill switch
#
# Before: `terraform apply` in autopilot/infra has created the job (main.tf: bench), its service
# account and its schedule (schedule.tf: bench, created PAUSED), and Cloud Build has pushed the jobs image.
# Steps:
#   1. enable the Speech-to-Text and Text-to-Speech APIs (Vertex AI is already on for the Atlas jobs)
#   2. grant the job's service account roles/speech.client (Speech-to-Text v2 recognizers)
#   3. clear flags/kill-bench in the state bucket, if set
#   4. resume the hotato-bench schedule (daily 07:20 UTC)
# The job starts in shadow (results in gs://<project>-state/bench/shadow/). Publishing to the
# bench-data branch is a separate owner decision: add "bench" to auto_promote_jobs in the tfvars
# (7 clean shadow days, then live), as for every other job (RUNBOOK step 12).
# Needs: gcloud signed in as the owner, with the project's owner or editor role.
set -euo pipefail

PROJECT="${PROJECT:-hotato-autopilot}"
REGION="${REGION:-us-central1}"
JOB="hotato-bench"
SCHED="hotato-bench"
SA="hotato-job-bench@${PROJECT}.iam.gserviceaccount.com"
BUCKET="gs://${PROJECT}-state"
APIS=(speech.googleapis.com texttospeech.googleapis.com aiplatform.googleapis.com)

mode="apply"
case "${1:-}" in
  --check) mode="check" ;;
  --undo) mode="undo" ;;
  "") ;;
  -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
  *) echo "usage: $0 [--check|--undo]" >&2; exit 64 ;;
esac

g() { gcloud --project "$PROJECT" --quiet "$@"; }
pending=0
step() { printf '%-44s %s\n' "$1" "$2"; }

if [ "$mode" = "undo" ]; then
  g scheduler jobs pause "$SCHED" --location "$REGION" >/dev/null && step "schedule $SCHED" "paused"
  echo "set by bench-go-live.sh --undo" | gcloud storage cp - "$BUCKET/flags/kill-bench" >/dev/null \
    && step "kill switch flags/kill-bench" "set"
  exit 0
fi

# 0. prerequisites made by terraform
if ! g run jobs describe "$JOB" --region "$REGION" --format='value(name)' >/dev/null 2>&1; then
  step "job $JOB" "MISSING: run terraform apply in autopilot/infra first"; exit 2
fi
step "job $JOB" "present"
if ! g scheduler jobs describe "$SCHED" --location "$REGION" --format='value(name)' >/dev/null 2>&1; then
  step "schedule $SCHED" "MISSING: run terraform apply in autopilot/infra first"; exit 2
fi

# 1. APIs
enabled=$(g services list --enabled --format='value(config.name)')
for api in "${APIS[@]}"; do
  if grep -qx "$api" <<<"$enabled"; then
    step "api $api" "enabled"
  elif [ "$mode" = "check" ]; then
    step "api $api" "TODO"; pending=1
  else
    g services enable "$api" && step "api $api" "enabled now"
  fi
done

# 2. IAM
has_role=$(g projects get-iam-policy "$PROJECT" --flatten='bindings[].members' \
  --filter="bindings.role=roles/speech.client AND bindings.members=serviceAccount:$SA" \
  --format='value(bindings.role)')
if [ -n "$has_role" ]; then
  step "iam roles/speech.client -> bench job" "granted"
elif [ "$mode" = "check" ]; then
  step "iam roles/speech.client -> bench job" "TODO"; pending=1
else
  g projects add-iam-policy-binding "$PROJECT" --member "serviceAccount:$SA" \
    --role roles/speech.client --condition=None >/dev/null && step "iam roles/speech.client -> bench job" "granted now"
fi

# 3. kill switch
if gcloud storage ls "$BUCKET/flags/kill-bench" >/dev/null 2>&1; then
  if [ "$mode" = "check" ]; then
    step "kill switch flags/kill-bench" "SET (TODO: clear)"; pending=1
  else
    gcloud storage rm "$BUCKET/flags/kill-bench" >/dev/null && step "kill switch flags/kill-bench" "cleared now"
  fi
else
  step "kill switch flags/kill-bench" "clear"
fi

# 4. schedule
state=$(g scheduler jobs describe "$SCHED" --location "$REGION" --format='value(state)')
if [ "$state" = "ENABLED" ]; then
  step "schedule $SCHED" "enabled"
elif [ "$mode" = "check" ]; then
  step "schedule $SCHED" "$state (TODO: resume)"; pending=1
else
  g scheduler jobs resume "$SCHED" --location "$REGION" >/dev/null && step "schedule $SCHED" "resumed now"
fi

# Report: the last run and the job's write mode
dry=$(g run jobs describe "$JOB" --region "$REGION" \
  --format='value(spec.template.spec.template.spec.containers[0].env)' 2>/dev/null | tr ';' '\n' | grep -o "DRY_RUN.*" | head -1 || true)
step "write mode" "${dry:-unknown} (1 = shadow, auto = promotion decides, 0 = live)"
if hb=$(gcloud storage cat "$BUCKET/heartbeats/bench.json" 2>/dev/null); then
  step "last heartbeat" "$(python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("time"), d.get("outcome"), d.get("mode"))' <<<"$hb")"
else
  step "last heartbeat" "none yet"
fi

if [ "$mode" = "check" ] && [ "$pending" -ne 0 ]; then
  echo "not live yet: run $0 without --check"; exit 1
fi
exit 0
