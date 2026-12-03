#!/usr/bin/env bash
# Restore drill for the hosted team app's database (Cloud SQL instance hotato-cloud,
# infra/hosted.tf): restore a point in time into a NEW scratch instance, check it, time it,
# delete it. The production instance is only read (describe, list backups); nothing is written
# to it and nothing is restored over it.
#
#   autopilot/ops/restore-drill.sh                 print every command, run nothing (default)
#   autopilot/ops/restore-drill.sh --go            run the drill
#   autopilot/ops/restore-drill.sh --go --keep     leave the scratch instance up afterwards
#   autopilot/ops/restore-drill.sh --go --minutes-ago 30   restore the state of 30 minutes ago
#
# Steps: (1) read the instance and its newest backups; (2) clone it at the chosen point in time
# into hotato-cloud-drill-<UTC stamp> (point-in-time recovery from the retained write-ahead log);
# (3) wait until that instance is RUNNABLE and has the hotato database; (4) with
# DRILL_PSQL=1, cloud-sql-proxy and psql on PATH and PGPASSWORD set by the operator, count the
# rows of the main tables and print the newest call time; (5) delete the scratch instance unless
# --keep. It prints one summary line (restore point, minutes to RUNNABLE) and appends it to
# DRILL_LOG when that is set. Run it each quarter and keep the line.
#
# Env: PROJECT_ID (default: the active gcloud project), REGION (default us-central1).
# A scratch instance costs what the production tier costs while it runs (usually under an hour).
set -euo pipefail

GO=0
KEEP=0
MINUTES_AGO=10
while [ $# -gt 0 ]; do
  case "$1" in
    --go) GO=1 ;;
    --keep) KEEP=1 ;;
    --minutes-ago) shift; MINUTES_AGO=${1:?--minutes-ago needs a number} ;;
    *) echo "usage: $0 [--go] [--keep] [--minutes-ago N]" >&2; exit 2 ;;
  esac
  shift
done
case "$MINUTES_AGO" in ''|*[!0-9]*) echo "--minutes-ago is a whole number of minutes" >&2; exit 2 ;; esac

if [ -z "${PROJECT_ID:-}" ]; then
  PROJECT_ID=$(gcloud config get-value project 2>/dev/null || true)
fi
REGION=${REGION:-us-central1}
[ -n "$PROJECT_ID" ] || { echo "set PROJECT_ID or an active gcloud project" >&2; exit 2; }
SOURCE=hotato-cloud
DB_NAME=hotato
STAMP=$(date -u +%Y%m%d-%H%M)
DRILL="hotato-cloud-drill-${STAMP}"
POINT=$(date -u -d "-${MINUTES_AGO} minutes" +%Y-%m-%dT%H:%M:%SZ 2>/dev/null \
  || date -u -v-"${MINUTES_AGO}"M +%Y-%m-%dT%H:%M:%SZ)

step() {
  printf '+ %s\n' "$*"
  if [ "$GO" = 1 ]; then "$@"; fi
}

echo "restore drill: ${SOURCE} at ${POINT} -> ${DRILL} (project ${PROJECT_ID})"
# (1) read only
step gcloud sql instances describe "$SOURCE" --project "$PROJECT_ID" \
  --format 'value(settings.tier,settings.availabilityType,settings.backupConfiguration.pointInTimeRecoveryEnabled,settings.backupConfiguration.location)'
step gcloud sql backups list --instance "$SOURCE" --project "$PROJECT_ID" --limit 3 \
  --format 'table(id,windowStartTime,status,location)'

# Cleanup is armed before the clone, so a clone that fails half way or an interrupt still
# removes the scratch instance. It deletes only the drill's own name, and only once a
# describe shows that instance exists.
cleanup() {
  if [ "$GO" = 1 ] && [ "$KEEP" = 0 ]; then
    case "$DRILL" in hotato-cloud-drill-*) ;; *) echo "refusing to delete ${DRILL}" >&2; return ;; esac
    if gcloud sql instances describe "$DRILL" --project "$PROJECT_ID" --format 'value(name)' >/dev/null 2>&1; then
      gcloud sql instances patch "$DRILL" --project "$PROJECT_ID" --no-deletion-protection --quiet >/dev/null 2>&1 || true
      gcloud sql instances delete "$DRILL" --project "$PROJECT_ID" --quiet || \
        echo "could not delete ${DRILL}: delete it by hand (it costs while it runs)" >&2
    fi
  fi
}
trap cleanup EXIT
if [ "$GO" = 0 ]; then
  echo "+ gcloud sql instances patch ${DRILL} --no-deletion-protection; gcloud sql instances delete ${DRILL}   (unless --keep)"
fi

# (2) clone at the point in time into a new instance
T0=$(date +%s)
step gcloud sql instances clone "$SOURCE" "$DRILL" --project "$PROJECT_ID" --point-in-time "$POINT"

# (3) wait for it to serve
if [ "$GO" = 1 ]; then
  state=""
  for _ in $(seq 1 120); do
    state=$(gcloud sql instances describe "$DRILL" --project "$PROJECT_ID" --format 'value(state)' 2>/dev/null || true)
    [ "$state" = RUNNABLE ] && break
    sleep 15
  done
  [ "$state" = RUNNABLE ] || { echo "drill FAILED: ${DRILL} is not RUNNABLE after 30 minutes (state: ${state:-unknown})" >&2; exit 1; }
  gcloud sql databases list --instance "$DRILL" --project "$PROJECT_ID" --format 'value(name)' \
    | grep -qx "$DB_NAME" || { echo "drill FAILED: no ${DB_NAME} database in ${DRILL}" >&2; exit 1; }
else
  echo "+ wait until ${DRILL} is RUNNABLE and lists the ${DB_NAME} database"
fi
T1=$(date +%s)

# (4) optional content check through the Cloud SQL proxy
if [ "${DRILL_PSQL:-0}" = 1 ]; then
  SQL="select (select count(*) from orgs) as orgs, (select count(*) from users) as users, (select count(*) from calls) as calls, (select max(ts) from calls) as newest_call;"
  if [ "$GO" = 1 ]; then
    command -v cloud-sql-proxy >/dev/null && command -v psql >/dev/null \
      || { echo "DRILL_PSQL=1 needs cloud-sql-proxy and psql on PATH" >&2; exit 2; }
    cloud-sql-proxy --port 55432 "${PROJECT_ID}:${REGION}:${DRILL}" >/dev/null 2>&1 &
    PROXY=$!
    sleep 5
    psql "host=127.0.0.1 port=55432 user=hotato dbname=${DB_NAME} sslmode=disable" -c "$SQL" \
      || { kill "$PROXY"; echo "drill FAILED: the content query did not run" >&2; exit 1; }
    kill "$PROXY"
  else
    echo "+ psql (through cloud-sql-proxy) -c \"${SQL}\""
  fi
fi

# (5) summary (cleanup runs on exit)
if [ "$GO" = 1 ]; then
  LINE="$(date -u +%Y-%m-%dT%H:%M:%SZ) restore-drill ok: ${SOURCE} at ${POINT} restored into ${DRILL} in $(( (T1 - T0 + 59) / 60 )) min"
  echo "$LINE"
  if [ -n "${DRILL_LOG:-}" ]; then echo "$LINE" >> "$DRILL_LOG"; fi
else
  echo "(printed only; run with --go to restore into a scratch instance and delete it afterwards)"
fi
