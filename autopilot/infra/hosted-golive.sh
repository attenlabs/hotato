#!/usr/bin/env bash
# Hotato Cloud self-serve go-live: the owner's one script. It takes the hosted app from "set up
# by email" to anyone opening a Free workspace at https://app.hotato.dev/signup, upgrading to Pro
# or Team through the Stripe Payment Links. RUNBOOK: "Hotato Cloud go-live" holds the why.
#
#   autopilot/infra/hosted-golive.sh            print every step and its state, change nothing
#   autopilot/infra/hosted-golive.sh --check    the same, read-only; exit 0 only when all are done
#   autopilot/infra/hosted-golive.sh --go       run each open step, in order; stops at the
#                                               first step that needs a person (Stripe dashboard,
#                                               domain verification, site deploy) and says what
#   autopilot/infra/hosted-golive.sh --undo     close self-serve sign-up again (hosted_allow_signup
#                                               = false, re-apply). Deletes nothing: database,
#                                               secrets, accounts and DNS stay; the takedown
#                                               commands are printed, not run
#
# Safe to re-run: every step checks its own state first and skips when done. tfvars edits keep a
# timestamped backup next to the file. No secret value is ever printed or put on a command line.
#
# Settings (environment, or a file named by GOLIVE_ENV holding KEY=value lines; no secrets in it):
#   PROJECT_ID         Google Cloud project (default hotato-autopilot)
#   REGION             default us-central1
#   BOOTSTRAP          path to the private repo's operator/bootstrap.sh (runs terraform apply)
#   TFVARS             default <repo>/autopilot/infra/hotato.tfvars (what bootstrap.sh reads)
#   DOMAIN             default app.hotato.dev
#   STRIPE_MODE        test (default) or live. test refuses live Payment Links, live refuses test
#   PLAN_PRICE_IDS     "pro=price_...;team=price_..."  (monthly prices; RUNBOOK go-live step 5)
#   OVERAGE_PRICE_IDS  "price_calls,price_minutes"     (the two metered prices)
#   CHECKOUT_PRO / CHECKOUT_TEAM   the two Payment Links
#   PORTAL_URL         the Stripe customer portal login link
#   SMTP_HOST SMTP_PORT SMTP_USER SMTP_FROM   the relay that sends sign-up links (STARTTLS)
#   SMTP_PASSWORD_CMD  a command printing the relay password on stdout (for example
#                      "op read op://<vault>/<item>/password"); piped straight into Secret Manager
#   CF_ZONE_ID + CF_TOKEN_CMD   optional: create the DNS record at Cloudflare (token from the
#                      command, sent as a header from a pipe). Without them the record is printed.
set -euo pipefail

MODE=plan
case "${1:-}" in
  "") ;;
  --check) MODE=check ;;
  --go) MODE=go ;;
  --undo) MODE=undo ;;
  *) echo "usage: $0 [--check|--go|--undo]" >&2; exit 2 ;;
esac

REPO=$(cd "$(dirname "$0")/../.." && pwd)
if [ -n "${GOLIVE_ENV:-}" ]; then
  # KEY=value lines only; anything else is refused rather than executed
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in ''|\#*) continue ;; esac
    [[ "$line" =~ ^[A-Z_][A-Z0-9_]*= ]] || { echo "GOLIVE_ENV: not KEY=value: ${line%%=*}" >&2; exit 2; }
    export "${line?}"
  done < "$GOLIVE_ENV"
fi
PROJECT_ID=${PROJECT_ID:-hotato-autopilot}
REGION=${REGION:-us-central1}
export PROJECT_ID REGION  # build/deploy-hosted.sh reads both
cd "$REPO"                # and runs from inside the repository
DOMAIN=${DOMAIN:-app.hotato.dev}
TFVARS=${TFVARS:-$REPO/autopilot/infra/hotato.tfvars}
STRIPE_MODE=${STRIPE_MODE:-test}
SERVICE=hotato-cloud
APP_URL="https://$DOMAIN"
PENDING=0

say()  { printf '%s\n' "$*"; }
ok()   { printf '  [done] %s\n' "$*"; }
todo() { printf '  [todo] %s\n' "$*"; PENDING=$((PENDING + 1)); }
person() {  # a step only a person can do: in --go, stop here
  printf '  [you]  %s\n' "$*"; PENDING=$((PENDING + 1))
  if [ "$MODE" = go ]; then say "Stopped: do the step above, then run --go again."; exit 3; fi
}
need() { command -v "$1" >/dev/null || { echo "missing tool: $1" >&2; exit 2; }; }
gc() { gcloud --project "$PROJECT_ID" "$@"; }

# ---- tfvars ---------------------------------------------------------------------------------
tf_get() {  # the raw right-hand side of `key = value` in TFVARS, or empty
  [ -f "$TFVARS" ] || return 0
  sed -n "s/^[[:space:]]*$1[[:space:]]*=[[:space:]]*//p" "$TFVARS" | tail -n 1
}
BACKED_UP=0
tf_set() {  # tf_set key 'hcl value' : replace or append one line; backup once per run
  local key=$1 val=$2
  [ "$(tf_get "$key")" = "$val" ] && return 0
  [ -f "$TFVARS" ] || { echo "no $TFVARS: run bootstrap.sh once first (it writes it)" >&2; exit 2; }
  if [ "$BACKED_UP" = 0 ]; then
    cp -p "$TFVARS" "$TFVARS.bak.$(date -u +%Y%m%dT%H%M%SZ)"; BACKED_UP=1
  fi
  if grep -q "^[[:space:]]*$key[[:space:]]*=" "$TFVARS"; then
    local tmp; tmp=$(mktemp)
    awk -v k="$key" -v v="$val" '
      $0 ~ "^[[:space:]]*" k "[[:space:]]*=" { print k " = " v; next } { print }' "$TFVARS" > "$tmp"
    cat "$tmp" > "$TFVARS"; rm -f "$tmp"
  else
    printf '%s = %s\n' "$key" "$val" >> "$TFVARS"
  fi
  say "    tfvars: $key set"
}
q() { printf '"%s"' "$1"; }  # an HCL string (values here never hold quotes; checked below)
APPLY_NEEDED=0
apply() {
  [ "$APPLY_NEEDED" = 1 ] || return 0
  [ -x "${BOOTSTRAP:-}" ] || { echo "set BOOTSTRAP to the private repo's operator/bootstrap.sh" >&2; exit 2; }
  say "    applying: $BOOTSTRAP (terraform apply)"
  HOTATO_CHECKOUT="$REPO" "$BOOTSTRAP"
  APPLY_NEEDED=0
}
want() {  # want key 'hcl value': in --go set it and mark an apply; else report
  if [ "$(tf_get "$1")" = "$2" ]; then return 0; fi
  if [ "$MODE" = go ] || [ "$MODE" = undo ]; then tf_set "$1" "$2"; APPLY_NEEDED=1; return 0; fi
  return 1
}

# ---- live state (read-only) -----------------------------------------------------------------
svc_json() { gc run services describe "$SERVICE" --region "$REGION" --format json 2>/dev/null || true; }
svc_env() {  # NAME -> value, or "secret:<id>" for a Secret Manager reference
  python3 -c '
import json, sys
try:
    d = json.load(sys.stdin)
except ValueError:
    sys.exit(0)
for c in d.get("spec", {}).get("template", {}).get("spec", {}).get("containers", []):
    for e in c.get("env", []):
        ref = (e.get("valueFrom") or {}).get("secretKeyRef")
        if e.get("name") == sys.argv[1]:
            print("secret:" + ref["name"] if ref else e.get("value", ""))' "$1"
}
has_version() {
  [ -n "$(gc secrets versions list "$1" --filter state=ENABLED --limit 1 --format 'value(name)' 2>/dev/null)" ]
}
http_code() { curl -s -o /dev/null -w '%{http_code}' --max-time 15 "$1" || true; }

need gcloud; need curl; need python3
say "Hotato Cloud self-serve go-live ($MODE) - project $PROJECT_ID, $APP_URL, Stripe $STRIPE_MODE mode"

# ---- undo -----------------------------------------------------------------------------------
if [ "$MODE" = undo ]; then
  want hosted_allow_signup false
  apply
  ok "self-serve sign-up closed (existing accounts, workspaces and plans keep working)"
  say "Not run (each is a separate decision):"
  say "  take the app off the internet: gcloud run services remove-iam-policy-binding $SERVICE --region $REGION --member allUsers --role roles/run.invoker --project $PROJECT_ID"
  say "  remove the DNS record: delete the CNAME for $DOMAIN at the DNS host"
  say "  the site: point hotato.dev/signup back at the email contact"
  exit 0
fi

# ---- 1. prerequisites -----------------------------------------------------------------------
say "1. Prerequisites"
active=$(gcloud config get-value account 2>/dev/null || true)
[ -n "$active" ] && ok "gcloud identity set" || todo "gcloud has no active identity (use the fleet configuration)"
if [ -f "$TFVARS" ]; then ok "tfvars present"; else todo "no $TFVARS yet: run bootstrap.sh once"; fi
if gc run services describe hotato-billing --region "$REGION" --format 'value(status.url)' >/dev/null 2>&1; then
  ok "billing service hotato-billing deployed"
else
  person "billing service not deployed: RUNBOOK 'Billing' steps 1-3 (deploy-billing.sh --go, Stripe webhook endpoint and its secret)"
fi

# ---- 2. Stripe objects (dashboard, person) --------------------------------------------------
say "2. Stripe products, prices, meters, Payment Links and portal ($STRIPE_MODE mode)"
missing=""
for v in PLAN_PRICE_IDS OVERAGE_PRICE_IDS CHECKOUT_PRO CHECKOUT_TEAM PORTAL_URL; do
  [ -n "${!v:-}" ] || missing="$missing $v"
  case "${!v:-}" in *'"'*|*'\'*) echo "$v holds a quote or backslash: refused" >&2; exit 2 ;; esac
done
for link in "${CHECKOUT_PRO:-}" "${CHECKOUT_TEAM:-}"; do
  [ -n "$link" ] || continue
  case "$STRIPE_MODE:$link" in
    test:https://buy.stripe.com/test_*|live:https://buy.stripe.com/*) ;;
    *) echo "Payment Link does not match STRIPE_MODE=$STRIPE_MODE (test links start https://buy.stripe.com/test_): refused" >&2; exit 2 ;;
  esac
  if [ "$STRIPE_MODE" = live ]; then case "$link" in https://buy.stripe.com/test_*)
    echo "STRIPE_MODE=live with a test Payment Link: refused" >&2; exit 2 ;; esac; fi
done
if [ -n "$missing" ]; then
  person "create them in the Stripe dashboard (RUNBOOK go-live steps 1-4: meters hotato_scored_calls and hotato_sim_minutes, Pro USD 99 and Team USD 499 monthly, metered USD 0.02 a scored call and USD 0.20 a simulation minute, one Payment Link per plan with metadata price_id and redirect $APP_URL/billing, the customer portal), then set:$missing"
else
  ok "Stripe values given"
fi

# ---- 3. SMTP relay settings -----------------------------------------------------------------
say "3. Email relay for sign-up links"
for v in SMTP_HOST SMTP_FROM SMTP_USER SMTP_PORT DOMAIN; do
  case "${!v:-}" in *'"'*|*'\'*) echo "$v holds a quote or backslash: refused" >&2; exit 2 ;; esac
done
if [ -z "${SMTP_HOST:-}" ] || [ -z "${SMTP_FROM:-}" ]; then
  person "choose the relay and set SMTP_HOST, SMTP_FROM (for example hotato <no-reply@hotato.dev>), SMTP_USER, SMTP_PORT, SMTP_PASSWORD_CMD; the sending domain needs its SPF/DKIM records at the relay"
else
  ok "relay named: $SMTP_HOST"
fi

# ---- 4. Terraform: service, database and secrets (sign-up still closed) ---------------------
say "4. Hosted app infrastructure (Cloud Run hotato-cloud, Cloud SQL, Secret Manager), sign-up closed"
stage_a=0
want hosted_enabled true || stage_a=1
want plan_price_ids "$(q "${PLAN_PRICE_IDS:-}")" || stage_a=1
want overage_price_ids "$(q "${OVERAGE_PRICE_IDS:-}")" || stage_a=1
want hosted_checkout_pro "$(q "${CHECKOUT_PRO:-}")" || stage_a=1
want hosted_checkout_team "$(q "${CHECKOUT_TEAM:-}")" || stage_a=1
want hosted_billing_portal_url "$(q "${PORTAL_URL:-}")" || stage_a=1
want hosted_smtp_host "$(q "${SMTP_HOST:-}")" || stage_a=1
want hosted_smtp_port "${SMTP_PORT:-587}" || stage_a=1
want hosted_smtp_user "$(q "${SMTP_USER:-}")" || stage_a=1
want hosted_smtp_from "$(q "${SMTP_FROM:-}")" || stage_a=1
[ -n "$(tf_get hosted_allow_signup)" ] || want hosted_allow_signup false || stage_a=1
apply
if [ "$stage_a" = 1 ]; then todo "tfvars: hosted settings not all set (--go writes them and applies)"; fi
SVC=$(svc_json)
if [ -n "$SVC" ]; then ok "service $SERVICE exists"; else todo "service $SERVICE does not exist yet (apply)"; fi

# ---- 5. secret values -----------------------------------------------------------------------
say "5. Secret values (never printed)"
s_missing=""
for s in hosted-database-url hosted-session-secret hosted-admin-token; do
  has_version "$s" || s_missing="$s_missing $s"
done
if [ -n "$s_missing" ]; then
  if [ "$MODE" = go ]; then "$REPO/autopilot/build/deploy-hosted.sh" secrets --go; ok "app secrets added"
  else todo "no version yet:$s_missing (deploy-hosted.sh secrets --go)"; fi
else
  ok "app secrets have versions"
fi
if [ -n "${SMTP_USER:-}" ]; then
  if has_version hosted-smtp-password; then
    ok "hosted-smtp-password has a version"
  elif [ "$MODE" = go ]; then
    [ -n "${SMTP_PASSWORD_CMD:-}" ] || { person "set SMTP_PASSWORD_CMD (a command printing the relay password)"; }
    bash -c "$SMTP_PASSWORD_CMD" | tr -d '\n' | gc secrets versions add hosted-smtp-password --data-file=- >/dev/null
    ok "hosted-smtp-password version added"
  else
    todo "hosted-smtp-password has no version (--go pipes SMTP_PASSWORD_CMD into it)"
  fi
fi

# ---- 6. wire secrets in ---------------------------------------------------------------------
say "6. Wire the secrets into the service"
wired=0
want hosted_secrets_ready true || wired=1
if [ -n "${SMTP_USER:-}" ]; then want hosted_smtp_ready true || wired=1; fi
apply
[ "$wired" = 0 ] && ok "secrets wired (tfvars)" || todo "hosted_secrets_ready / hosted_smtp_ready not set"

# ---- 7. deploy the app image ----------------------------------------------------------------
say "7. Deploy the app image"
SVC=$(svc_json)
img=$(printf '%s' "$SVC" | python3 -c 'import json,sys
try: d=json.load(sys.stdin)
except ValueError: sys.exit(0)
print(d["spec"]["template"]["spec"]["containers"][0]["image"])' 2>/dev/null || true)
run_url=$(printf '%s' "$SVC" | python3 -c 'import json,sys
try: print(json.load(sys.stdin)["status"]["url"])
except Exception: pass' 2>/dev/null || true)
case "$img" in
  */hotato/cloud:*) ok "app image deployed" ;;
  *) if [ "$MODE" = go ]; then "$REPO/autopilot/build/deploy-hosted.sh" --go
     else todo "app image not deployed (deploy-hosted.sh --go)"; fi ;;
esac
if [ -n "$run_url" ] && [ "$(http_code "$run_url/healthz")" = 200 ]; then ok "run.app /healthz answers"; fi
if [ "$(svc_env HOTATO_CLOUD_PLANS <<<"$SVC")" = true ]; then ok "plans on (Free hard limits apply)"
else todo "service env lacks HOTATO_CLOUD_PLANS=true (apply this branch's hosted.tf)"; fi

# ---- 8. domain ------------------------------------------------------------------------------
say "8. Custom domain $DOMAIN"
apex=${DOMAIN#*.}
if gcloud domains list-user-verified --format 'value(id)' 2>/dev/null | grep -qx "$apex"; then
  ok "$apex verified for this identity"
else
  person "verify $apex for the identity that applies Terraform: gcloud domains verify $apex (adds a TXT record at the DNS host)"
fi
want hosted_domain "$(q "$DOMAIN")" || todo "tfvars hosted_domain not set"
apply

# ---- 9. DNS ---------------------------------------------------------------------------------
say "9. DNS record for $DOMAIN"
target=$(gc beta run domain-mappings describe --domain "$DOMAIN" --region "$REGION" \
  --format 'value(status.resourceRecords[0].rrdata)' 2>/dev/null || true)
target=${target:-ghs.googlehosted.com.}
have=$(python3 -c 'import socket,sys
try: print(socket.gethostbyname_ex(sys.argv[1])[0])
except OSError: pass' "$DOMAIN" 2>/dev/null || true)
if [ "$(http_code "$APP_URL/healthz")" = 200 ]; then
  ok "$APP_URL/healthz answers"
elif [ "$MODE" = go ] && [ -n "${CF_ZONE_ID:-}" ] && [ -n "${CF_TOKEN_CMD:-}" ]; then
  name=${DOMAIN%%.*}
  tok=$(bash -c "$CF_TOKEN_CMD")
  api="https://api.cloudflare.com/client/v4/zones/$CF_ZONE_ID/dns_records"
  found=$(curl -s -H @<(printf 'Authorization: Bearer %s\n' "$tok") "$api?type=CNAME&name=$DOMAIN" \
    | python3 -c 'import json,sys; print(len(json.load(sys.stdin).get("result") or []))')
  if [ "$found" = 0 ]; then
    curl -s -X POST -H @<(printf 'Authorization: Bearer %s\nContent-Type: application/json\n' "$tok") \
      --data "{\"type\":\"CNAME\",\"name\":\"$name\",\"content\":\"${target%.}\",\"proxied\":false,\"ttl\":300}" \
      "$api" | python3 -c 'import json,sys; d=json.load(sys.stdin); sys.exit(0 if d.get("success") else 1)'
    ok "CNAME $DOMAIN -> ${target%.} created at Cloudflare (DNS only, not proxied)"
  else
    ok "a CNAME for $DOMAIN exists at Cloudflare"
  fi
  unset tok
  todo "wait for the certificate: gcloud beta run domain-mappings describe --domain $DOMAIN --region $REGION --project $PROJECT_ID"
else
  person "create CNAME $DOMAIN -> ${target%.} (DNS only, not proxied) at the DNS host${have:+ (resolves now to $have)}, or set CF_ZONE_ID and CF_TOKEN_CMD; then wait for the certificate"
fi
want hosted_app_url "$(q "$APP_URL")" || todo "tfvars hosted_app_url not set to $APP_URL"
apply

# ---- 10. open self-serve sign-up ------------------------------------------------------------
say "10. Open self-serve sign-up"
if [ "$(http_code "$APP_URL/healthz")" = 200 ]; then
  want hosted_allow_signup true || todo "hosted_allow_signup is not true"
  apply
  page=$(curl -s --max-time 15 "$APP_URL/signup" || true)
  if grep -q 'action="/signup/email"' <<<"$page"; then ok "$APP_URL/signup takes an email (Free, no card)"
  else todo "$APP_URL/signup does not show the email form yet (new revision rolling out, or relay unset)"; fi
else
  todo "waits for step 9 ($APP_URL must answer first)"
fi

# ---- 11. the public site --------------------------------------------------------------------
say "11. hotato.dev points at the app"
loc=$(curl -s -o /dev/null -w '%{redirect_url}' --max-time 15 https://hotato.dev/signup || true)
if [ "${loc%/}" = "$APP_URL/signup" ]; then ok "hotato.dev/signup redirects to $APP_URL/signup"
else person "site repository: add '/signup $APP_URL/signup 302' to _redirects, change the pricing page's hosted line from 'set up by email' to a Start free button at $APP_URL/signup (prices unchanged), deploy the site"; fi
pricing=$(curl -s --max-time 15 https://hotato.dev/pricing || true)
if [ -z "$pricing" ]; then todo "could not read https://hotato.dev/pricing"
elif grep -qi 'set up by email' <<<"$pricing"; then
  person "hotato.dev/pricing still says hosted workspaces are set up by email: deploy the site change above"
else ok "pricing page carries no 'set up by email' line"; fi

# ---- 12. smoke test (person, Stripe test mode first) ----------------------------------------
say "12. Smoke test"
say "  - sign up at $APP_URL/signup with a fresh mailbox; open the emailed link; the workspace is on Free"
say "  - /billing: pay the Pro link with test card 4242 4242 4242 4242: /billing shows Pro"
say "  - cancel in the customer portal: the workspace returns to Free, data kept"
say "  - then repeat with STRIPE_MODE=live and the live links, and re-run --go"

if [ "$PENDING" = 0 ]; then say "All steps done."; exit 0; fi
say "$PENDING step(s) open."
[ "$MODE" = check ] && exit 1
exit 0
