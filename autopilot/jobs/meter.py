"""Usage metering for the hosted team plan: once an hour, per hosted tenant, send the scored
calls above the free allowance in its current billing period to the Stripe meter
hotato_scored_calls (event hotato_scored_call) as ONE event carrying the delta.

Idempotent: the ledger billing/meter/<sub>/<period_start>.json holds what was sent; the
event identifier is <sub>-<period_start>-<cumulative billable>, so a crash between the send
and the ledger write re-sends the same identifier, which Stripe de-duplicates.

Free allowance: METER_FREE_CALLS (default 1000) is subtracted here, so the Stripe price must
be a flat USD 0.05 per unit (no free tier in Stripe as well).
DRY_RUN=1: computes and records the plan, sends nothing. Kill switch: flags/billing-kill.
Secrets: stripe-restricted-key (meter events write only), hosted-admin-token.
"""
import os
import time
import urllib.error
import urllib.parse

import common

EVENT = "hotato_scored_call"
STRIPE_URL = "https://api.stripe.com/v1/billing/meter_events"


def _epoch(v):
    import datetime as dt
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return int(v)
    t = dt.datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    return int((t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)).timestamp())


def plan(tenants, store, free):
    out = []
    for t in tenants:
        start, n, cus = _epoch(t.get("period_start")), t.get("calls_in_period"), t.get("customer_id")
        if start is None or n is None or not cus:
            continue
        billable = max(0, int(n) - free)
        ledger = store.get_json(f"billing/meter/{t['external_id']}/{start}.json") or {}
        delta = billable - int(ledger.get("sent", 0))
        if delta > 0:
            out.append({"external_id": t["external_id"], "customer_id": cus, "period_start": start,
                        "period_end": _epoch(t.get("period_end")), "billable": billable,
                        "value": delta,
                        "identifier": f"{t['external_id']}-{start}-{billable}"})
    return out


def send(ev, key, post=None):
    """POST one meter event. -> 'sent' or 'duplicate'. Raises on any other failure."""
    ts = int(time.time())
    if ev.get("period_end"):
        ts = min(ts, ev["period_end"] - 1)
    body = urllib.parse.urlencode({
        "event_name": EVENT, "identifier": ev["identifier"], "timestamp": ts,
        "payload[stripe_customer_id]": ev["customer_id"],
        "payload[value]": str(ev["value"])}).encode()
    try:
        (post or common.http)(STRIPE_URL, method="POST", data=body, headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/x-www-form-urlencoded"})
        return "sent"
    except urllib.error.HTTPError as e:
        text = e.read().decode("utf-8", "replace").lower() if e.fp else ""
        if e.code == 400 and "identifier" in text and ("already" in text or "duplicate" in text):
            return "duplicate"
        raise


def run(store, rec, hosted=None, post=None):
    if store.exists("flags/billing-kill"):
        return {"skipped": "billing kill switch"}
    if hosted is None:
        url, tok = os.environ.get("HOSTED_APP_URL"), common.read_secret("hosted-admin-token")
        if not (url and tok):
            return {"skipped": "hosted app not configured"}
        from billing.hosted import HostedAdmin
        hosted = HostedAdmin(url, tok)
    free = int(os.environ.get("METER_FREE_CALLS", "1000"))
    todo = plan(hosted.tenants(), store, free)
    if common.dry_run():
        return {"dry_run": True, "would_send": todo}
    key = common.read_secret("stripe-restricted-key")
    if not key:
        common.alert("stripe_key_missing", "ERROR", "meter: stripe-restricted-key has no value")
        return {"skipped": "no Stripe key", "pending": len(todo)}
    done = []
    for ev in todo:
        outcome = send(ev, key, post)
        store.put_json(f"billing/meter/{ev['external_id']}/{ev['period_start']}.json",
                       {"sent": ev["billable"], "last_identifier": ev["identifier"],
                        "at": common.now().isoformat()})
        done.append({**ev, "outcome": outcome})
    return {"sent": done}


if __name__ == "__main__":
    common.main_guard("meter", run)
