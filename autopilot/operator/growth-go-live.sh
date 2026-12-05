#!/usr/bin/env bash
# Go-live for the growth engine, phase 1 (Cloud Run jobs hotato-growth-sense-daily and
# hotato-growth-aeo-weekly). Operator-run, idempotent, safe to re-run.
#
#   autopilot/operator/growth-go-live.sh --check            report every step, change nothing (exit 0 = all done)
#   autopilot/operator/growth-go-live.sh                    do every step that is not done yet
#   autopilot/operator/growth-go-live.sh --add-secret NAME  add a version of one growth secret, read from a
#                                                           hidden prompt (bing-webmaster-api-key,
#                                                           cloudflare-analytics-token, perplexity-api-key)
#   autopilot/operator/growth-go-live.sh --run-now          also start one run of each job after the steps
#   autopilot/operator/growth-go-live.sh --undo             pause both schedules and set flags/kill-growth
#
# Before: `terraform apply` in autopilot/infra has created both jobs, their service accounts, the
# empty secret containers and both schedules (created PAUSED), and Cloud Build has pushed the jobs
# image (the deploy step updates hotato-growth-*). Steps:
#   1. enable the Search Console API (Vertex AI is already on for the Atlas jobs)
#   2. Search Console: the sense job's service account must be a user of the property. Google has
#      no API for this, so the script prints the address and the page; the last run's status says
#      whether it worked
#   3. the optional keys (Bing Webmaster, Cloudflare analytics): reported; add with --add-secret
#   4. GitHub traffic: needs a credential with Administration: read (reported from the last run)
#   5. clear flags/kill-growth and the per-job kill flags, if set
#   6. resume both schedules (daily 09:10 UTC, Tuesdays 15:30 UTC)
# A source that is not set up yet never fails a run; it is recorded as "not_granted" in
# gs://<project>-state/growth/metrics.json. Both jobs stay in shadow (DRY_RUN=1): they write only
# the state bucket. Listing them in auto_promote_jobs changes nothing they do in phase 1.
# Needs: gcloud signed in as the owner, with the project's owner or editor role.
set -euo pipefail

PROJECT="${PROJECT:-hotato-autopilot}"
REGION="${REGION:-us-central1}"
JOBS=(growth-sense-daily growth-aeo-weekly)
BUCKET="gs://${PROJECT}-state"
SENSE_SA="hotato-job-growth-sense-daily@${PROJECT}.iam.gserviceaccount.com"
GSC_PROPERTY="${GSC_PROPERTY:-sc-domain:hotato.dev}"
APIS=(searchconsole.googleapis.com aiplatform.googleapis.com)
KEYS=(bing-webmaster-api-key cloudflare-analytics-token perplexity-api-key)

mode="apply"; run_now=0; secret_name=""
while [ $# -gt 0 ]; do
  case "$1" in
    --check) mode="check" ;;
    --undo) mode="undo" ;;
    --run-now) run_now=1 ;;
    --add-secret) mode="secret"; secret_name="${2:-}"; [ -n "$secret_name" ] || { echo "usage: $0 --add-secret NAME" >&2; exit 64; }; shift ;;
    -h|--help) sed -n '2,29p' "$0"; exit 0 ;;
    *) echo "usage: $0 [--check|--undo|--run-now|--add-secret NAME]" >&2; exit 64 ;;
  esac
  shift
done

g() { gcloud --project "$PROJECT" --quiet "$@"; }
pending=0
step() { printf '%-48s %s\n' "$1" "$2"; }

if [ "$mode" = "secret" ]; then
  case " ${KEYS[*]} " in *" $secret_name "*) ;; *) echo "secret must be one of: ${KEYS[*]}" >&2; exit 64 ;; esac
  read -rsp "value for $secret_name (hidden): " value; echo
  [ -n "$value" ] || { echo "empty value, nothing added" >&2; exit 1; }
  printf '%s' "$value" | g secrets versions add "$secret_name" --data-file=- >/dev/null
  unset value
  step "secret $secret_name" "new version added (the next run reads it)"
  exit 0
fi

if [ "$mode" = "undo" ]; then
  for j in "${JOBS[@]}"; do
    g scheduler jobs pause "hotato-$j" --location "$REGION" >/dev/null && step "schedule hotato-$j" "paused"
  done
  echo "set by growth-go-live.sh --undo" | gcloud storage cp - "$BUCKET/flags/kill-growth" >/dev/null \
    && step "kill switch flags/kill-growth" "set"
  exit 0
fi

# 0. prerequisites made by terraform
for j in "${JOBS[@]}"; do
  if ! g run jobs describe "hotato-$j" --region "$REGION" --format='value(name)' >/dev/null 2>&1; then
    step "job hotato-$j" "MISSING: run terraform apply in autopilot/infra first"; exit 2
  fi
  if ! g scheduler jobs describe "hotato-$j" --location "$REGION" --format='value(name)' >/dev/null 2>&1; then
    step "schedule hotato-$j" "MISSING: run terraform apply in autopilot/infra first"; exit 2
  fi
  step "job hotato-$j" "present"
done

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

# Source status from the last sense run (growth/metrics.json), when there is one.
metrics=$(gcloud storage cat "$BUCKET/growth/metrics.json" 2>/dev/null || true)
src() {  # src <source> [part] -> status word, or "no run yet"
  [ -n "$metrics" ] || { echo "no run yet"; return; }
  python3 -c '
import json, sys
m = json.loads(sys.stdin.read()); s = m.get("sources", {}).get(sys.argv[1]) or {}
part = sys.argv[2] if len(sys.argv) > 2 else ""
print(((s.get("parts") or {}).get(part) if part else s.get("status")) or "no run yet")' "$@" <<<"$metrics"
}

# 2. Search Console (a person step: Google offers no API to add a property user)
gsc=$(src gsc)
if [ "$gsc" = "ok" ]; then
  step "search console access" "granted (last run ok)"
else
  step "search console access" "$gsc: in Search Console > Settings > Users and permissions for $GSC_PROPERTY,"
  step "" "add user $SENSE_SA with permission Restricted"
  pending=1
fi

# 3. optional keys
for s in "${KEYS[@]}"; do
  n=$(g secrets versions list "$s" --filter='state=ENABLED' --format='value(name)' 2>/dev/null | wc -l | tr -d ' ')
  if [ "${n:-0}" -gt 0 ]; then
    step "secret $s" "has a version"
  else
    step "secret $s" "empty (optional: $0 --add-secret $s)"
  fi
done
step "bing source (last run)" "$(src bing)"
step "cloudflare source (last run)" "$(src cloudflare)"

# 4. GitHub traffic
step "github traffic (last run)" "$(src github views) (needs Administration: read on the GitHub App or github-bot-token)"

# 5. kill switches
for f in kill-growth kill-growth-sense-daily kill-growth-aeo-weekly; do
  if gcloud storage ls "$BUCKET/flags/$f" >/dev/null 2>&1; then
    if [ "$mode" = "check" ]; then
      step "kill switch flags/$f" "SET (TODO: clear)"; pending=1
    else
      gcloud storage rm "$BUCKET/flags/$f" >/dev/null && step "kill switch flags/$f" "cleared now"
    fi
  else
    step "kill switch flags/$f" "clear"
  fi
done

# 6. schedules
for j in "${JOBS[@]}"; do
  state=$(g scheduler jobs describe "hotato-$j" --location "$REGION" --format='value(state)')
  if [ "$state" = "ENABLED" ]; then
    step "schedule hotato-$j" "enabled"
  elif [ "$mode" = "check" ]; then
    step "schedule hotato-$j" "$state (TODO: resume)"; pending=1
  else
    g scheduler jobs resume "hotato-$j" --location "$REGION" >/dev/null && step "schedule hotato-$j" "resumed now"
  fi
done

if [ "$run_now" -eq 1 ] && [ "$mode" = "apply" ]; then
  for j in "${JOBS[@]}"; do
    g run jobs execute "hotato-$j" --region "$REGION" --async >/dev/null && step "run hotato-$j" "started"
  done
fi

# Report: write mode and last heartbeat per job
for j in "${JOBS[@]}"; do
  dry=$(g run jobs describe "hotato-$j" --region "$REGION" \
    --format='value(spec.template.spec.template.spec.containers[0].env)' 2>/dev/null | tr ';' '\n' | grep -o "DRY_RUN.*" | head -1 || true)
  step "write mode hotato-$j" "${dry:-unknown} (1 = shadow, auto = promotion decides, 0 = live)"
  if hb=$(gcloud storage cat "$BUCKET/heartbeats/$j.json" 2>/dev/null); then
    step "last heartbeat $j" "$(python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get("time"), d.get("outcome"), d.get("mode"))' <<<"$hb")"
  else
    step "last heartbeat $j" "none yet"
  fi
done

if [ "$mode" = "check" ] && [ "$pending" -ne 0 ]; then
  echo "not live yet: run $0 without --check (Search Console access is a person step)"; exit 1
fi
exit 0
