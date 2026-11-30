"""Hotato Cloud plans: the one table the webhook and the meter both read.

Allowances are per tenant per billing period. Usage above a metered plan's allowance is
sent to Stripe by jobs/meter.py; free has a hard limit in the app and is never billed;
enterprise is billed on its own contract terms, outside the meter.

PLAN_PRICE_IDS maps Stripe price ids to plans: "pro=price_a,price_b;team=price_c".
"""
import os

PLANS = {
    "free": {"metered": False, "monthly_usd": 0,
             "allowance": {"scored_calls": 500, "sim_minutes": 60}},
    "pro": {"metered": True, "monthly_usd": 99,
            "allowance": {"scored_calls": 5000, "sim_minutes": 500}},
    "team": {"metered": True, "monthly_usd": 499,
             "allowance": {"scored_calls": 25000, "sim_minutes": 2500}},
    "enterprise": {"metered": False, "monthly_usd": None, "allowance": None},
}

# Overage, USD per unit, set as the unit price on each Stripe meter's price (RUNBOOK).
OVERAGE_USD = {"scored_calls": 0.02, "sim_minutes": 0.20}

# One Stripe meter per usage kind: the event name it counts and the ledger field holding
# what was already sent this period. The scored-call fields predate sim minutes; existing
# ledgers and identifiers stay valid.
METERS = {
    "scored_calls": {"event": "hotato_scored_call", "ledger": "sent", "id_tag": ""},
    "sim_minutes": {"event": "hotato_sim_minute", "ledger": "sim_minutes_sent", "id_tag": "sim-"},
}

FREE = "free"


def parse_price_ids(raw=None):
    """'pro=price_a,price_b;team=price_c' -> {price id: plan}. Unknown plans, the free plan
    (never sold) and empty or malformed parts are dropped."""
    raw = os.environ.get("PLAN_PRICE_IDS", "") if raw is None else raw
    out = {}
    for part in raw.split(";"):
        name, sep, ids = part.partition("=")
        name = name.strip().lower()
        if not sep or name not in PLANS or name == FREE:
            continue
        for pid in ids.split(","):
            if pid.strip():
                out[pid.strip()] = name
    return out


def plan_for_prices(prices, mapping=None):
    """The plan of a set of Stripe price ids; None when none is mapped. Several mapped plans
    (an odd subscription) resolve to the largest allowance, so access is never cut short."""
    mapping = parse_price_ids() if mapping is None else mapping
    found = {mapping[p] for p in prices if p in mapping}
    for name in ("enterprise", "team", "pro"):
        if name in found:
            return name
    return None
