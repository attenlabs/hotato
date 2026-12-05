#!/usr/bin/env bash
# hotato-email-route.sh: receive-only mail for hotato.dev through Cloudflare Email Routing.
# Forwards contact@hotato.dev to one inbox. No mailbox is bought, nothing is sent from hotato.dev.
#
#   hotato-email-route.sh --check   read only: zone, routing state, MX/SPF records, rules, destination
#   hotato-email-route.sh --go      enable routing (Cloudflare adds its MX + SPF records), add the
#                                   destination (Cloudflare mails it a verification link), add the rule
#   hotato-email-route.sh --undo    delete the contact@ rule and disable routing (removes its records)
#
# Token: CF_API_TOKEN from the environment, else a hidden prompt. Needs Zone:Read, Zone DNS:Edit,
# Email Routing Rules:Edit, and Account Email Routing Addresses:Edit on hotato.dev.
set -euo pipefail
ZONE_NAME=hotato.dev
FROM="contact@hotato.dev"
TO="${HOTATO_ROUTE_TO:-david@attentionlabs.ai}"
API=https://api.cloudflare.com/client/v4
MODE="${1:---check}"

if [ -z "${CF_API_TOKEN:-}" ] && command -v op >/dev/null; then
  CF_API_TOKEN=$(op item get email-dns-zone --fields credential --reveal 2>/dev/null \
    || op item get email-dns-zone --fields password --reveal 2>/dev/null || true)
  [ -n "$CF_API_TOKEN" ] && echo "token: 1Password item email-dns-zone"
fi
if [ -z "${CF_API_TOKEN:-}" ]; then
  read -r -s -p "Cloudflare API token (hidden): " CF_API_TOKEN; echo
fi
cf() { # method path [json]
  local m=$1 p=$2 d=${3:-}
  if [ -n "$d" ]; then
    curl -sS -X "$m" "$API$p" -H "Authorization: Bearer $CF_API_TOKEN" -H "Content-Type: application/json" --data "$d"
  else
    curl -sS -X "$m" "$API$p" -H "Authorization: Bearer $CF_API_TOKEN"
  fi
}
ok() { python3 -c 'import json,sys; r=json.load(sys.stdin); sys.exit(0 if r.get("success") else (print(json.dumps(r.get("errors")),file=sys.stderr) or 1))'; }
jq_() { python3 -c "import json,sys; r=json.load(sys.stdin); print($1)"; }

Z=$(cf GET "/zones?name=$ZONE_NAME")
ZONE=$(echo "$Z" | jq_ 'r["result"][0]["id"]')
ACCT=$(echo "$Z" | jq_ 'r["result"][0]["account"]["id"]')
echo "zone $ZONE_NAME: $ZONE"

state() {
  echo "routing: $(cf GET /zones/$ZONE/email/routing | jq_ 'r["result"].get("status"), r["result"].get("enabled")')"
  echo "MX/TXT records now:"
  cf GET "/zones/$ZONE/dns_records?per_page=100" | jq_ '"\n".join("  %s %s %s"%(x["type"],x["name"],x["content"][:70]) for x in r["result"] if x["type"] in ("MX","TXT"))'
  echo "rules:"
  cf GET /zones/$ZONE/email/routing/rules | jq_ '"\n".join("  %s -> %s (%s)"%([m.get("value") for m in x["matchers"]],[a.get("value") for a in x["actions"]],"on" if x["enabled"] else "off") for x in r["result"])'
  echo "destinations:"
  cf GET /accounts/$ACCT/email/routing/addresses | jq_ '"\n".join("  %s verified=%s"%(x["email"],bool(x.get("verified"))) for x in r["result"])'
}

case "$MODE" in
  --check) state ;;
  --go)
    cf GET /zones/$ZONE/email/routing | jq_ 'r["result"].get("enabled")' | grep -q True \
      || { cf POST /zones/$ZONE/email/routing/dns '{}' | ok; echo "routing enabled"; }
    cf GET /accounts/$ACCT/email/routing/addresses | grep -q "\"$TO\"" \
      || { cf POST /accounts/$ACCT/email/routing/addresses "{\"email\":\"$TO\"}" | ok; echo "destination added: open the verification mail sent to $TO and click the link"; }
    cf GET /zones/$ZONE/email/routing/rules | grep -q "\"$FROM\"" \
      || { cf POST /zones/$ZONE/email/routing/rules "{\"name\":\"contact\",\"enabled\":true,\"matchers\":[{\"type\":\"literal\",\"field\":\"to\",\"value\":\"$FROM\"}],\"actions\":[{\"type\":\"forward\",\"value\":[\"$TO\"]}]}" | ok; echo "rule added: $FROM -> $TO"; }
    state ;;
  --undo)
    RID=$(cf GET /zones/$ZONE/email/routing/rules | jq_ 'next((x["id"] for x in r["result"] if any(m.get("value")=="'"$FROM"'" for m in x["matchers"])),"")')
    [ -n "$RID" ] && cf DELETE /zones/$ZONE/email/routing/rules/$RID | ok && echo "rule deleted"
    cf DELETE /zones/$ZONE/email/routing/dns | ok && echo "routing disabled"
    state ;;
  *) echo "usage: $0 --check|--go|--undo" >&2; exit 2 ;;
esac
