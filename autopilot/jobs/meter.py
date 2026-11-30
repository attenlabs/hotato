"""Usage metering for Hotato Cloud: once an hour, per hosted tenant, send the usage above its
plan's allowance in the current billing period to Stripe, one meter per kind (billing.plans):
scored calls as event hotato_scored_call, simulation minutes (rounded up to whole minutes) as
event hotato_sim_minute. Each kind goes as ONE event carrying the delta.

Plans and allowances come from the one table in billing/plans.py. Free tenants (hard limit in
the app) and enterprise tenants (contract terms) are never metered; a row without a known plan
is skipped and listed, never billed.

Idempotent: the ledger billing/meter/<sub>/<period_start>.json holds what was sent per kind
("sent" for scored calls, "sim_minutes_sent" for minutes); the event identifier is
<sub>-<period_start>-<cumulative billable> for calls and <sub>-<period_start>-sim-<cumulative
billable> for minutes, so a crash between the send and the ledger write re-sends the same
identifier, which Stripe de-duplicates.

Each Stripe meter price is a flat per-unit price with no free tier in Stripe (the allowance is
subtracted here): billing.plans.OVERAGE_USD.
DRY_RUN=1: computes and records the plan, sends nothing. Kill switch: flags/billing-kill.
Secrets: stripe-restricted-key (meter events write only), hosted-admin-token.
"""
import math
import os
import time
import urllib.error
import urllib.parse

import common
from billing import plans as plans_mod

EVENT = plans_mod.METERS["scored_calls"]["event"]
SIM_EVENT = plans_mod.METERS["sim_minutes"]["event"]
STRIPE_URL = "https://api.stripe.com/v1/billing/meter_events"


def _epoch(v):
    import datetime as dt
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return int(v)
    t = dt.datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    return int((t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)).timestamp())


def usage_of(t):
    """{kind: whole units used this period}; a kind the row does not report is absent.
    Simulation minutes round up; rows from before the usage field carry calls_in_period."""
    u = t.get("usage") if isinstance(t.get("usage"), dict) else {}
    out = {}
    calls = u.get("scored_calls", t.get("calls_in_period"))
    if calls is not None:
        out["scored_calls"] = int(calls)
    if u.get("sim_minutes") is not None:
        out["sim_minutes"] = int(math.ceil(float(u["sim_minutes"])))
    return out


def ledger_key(external_id, start):
    return f"billing/meter/{external_id}/{start}.json"


def plan(tenants, store, table=None):
    """The meter events due now, at most one per tenant and kind. -> (events, skipped)."""
    table = table or plans_mod.PLANS
    out, skipped = [], []
    for t in tenants:
        start, cus, ext = _epoch(t.get("period_start")), t.get("customer_id"), t.get("external_id")
        name = t.get("plan")
        spec = table.get(name)
        if spec is None:
            skipped.append({"external_id": ext, "reason": f"unknown plan {name!r}"})
            continue
        if not spec["metered"]:
            continue  # free: hard limit in the app; enterprise: contract terms
        if start is None or not cus or not ext:
            continue
        ledger = store.get_json(ledger_key(ext, start)) or {}
        for kind, used in usage_of(t).items():
            meter = plans_mod.METERS[kind]
            billable = max(0, used - int(spec["allowance"][kind]))
            delta = billable - int(ledger.get(meter["ledger"], 0))
            if delta > 0:
                out.append({"external_id": ext, "customer_id": cus, "period_start": start,
                            "period_end": _epoch(t.get("period_end")), "plan": name,
                            "kind": kind, "event": meter["event"], "billable": billable,
                            "value": delta,
                            "identifier": f"{ext}-{start}-{meter['id_tag']}{billable}"})
    return out, skipped


def send(ev, key, post=None):
    """POST one meter event. -> 'sent' or 'duplicate'. Raises on any other failure."""
    ts = int(time.time())
    if ev.get("period_end"):
        ts = min(ts, ev["period_end"] - 1)
    body = urllib.parse.urlencode({
        "event_name": ev.get("event", EVENT), "identifier": ev["identifier"], "timestamp": ts,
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


def record(store, ev):
    """Merge one sent event into its period ledger (the other kind's count is kept)."""
    field = plans_mod.METERS[ev["kind"]]["ledger"]

    def upd(o):
        return {**o, field: ev["billable"], "last_identifier_" + ev["kind"]: ev["identifier"],
                "at": common.now().isoformat()}
    store.update_json(ledger_key(ev["external_id"], ev["period_start"]), upd, default={})


def run(store, rec, hosted=None, post=None):
    if store.exists("flags/billing-kill"):
        return {"skipped": "billing kill switch"}
    if hosted is None:
        url, tok = os.environ.get("HOSTED_APP_URL"), common.read_secret("hosted-admin-token")
        if not (url and tok):
            return {"skipped": "hosted app not configured"}
        from billing.hosted import HostedAdmin
        hosted = HostedAdmin(url, tok)
    todo, skipped = plan(hosted.tenants(), store)
    if skipped:
        common.alert("meter_unknown_plan", "WARNING",
                     f"meter: {len(skipped)} tenant(s) carry no known plan and were not metered")
    extra = {"not_metered": skipped} if skipped else {}
    if common.dry_run():
        return {"dry_run": True, "would_send": todo, **extra}
    key = common.read_secret("stripe-restricted-key")
    if not key:
        common.alert("stripe_key_missing", "ERROR", "meter: stripe-restricted-key has no value")
        return {"skipped": "no Stripe key", "pending": len(todo), **extra}
    done = []
    for ev in todo:
        outcome = send(ev, key, post)
        record(store, ev)
        done.append({**ev, "outcome": outcome})
    return {"sent": done, **extra}


if __name__ == "__main__":
    common.main_guard("meter", run)
