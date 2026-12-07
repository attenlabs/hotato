"""Hosted plans: the one source of truth for allowances, seats and display prices.

A plan applies only when the operator turns plans on (``HOTATO_CLOUD_PLANS``) and
the organisation has a billing row. Self-hosted installs have neither, so nothing
here limits them.

Free has hard limits: a call or test run that would take the month past its
allowance answers HTTP 402, and so does an invite past its seats. Pro and Team
have soft limits: use past the allowance
is allowed and reported as overage (billed outside the app at the rates below).
Enterprise has no limits and is priced by contract. Prices are USD, for display.
"""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Mapping, Optional, Tuple

METRICS = ("scored_calls", "sim_minutes")
METRIC_LABELS = MappingProxyType({"scored_calls": "scored calls",
                                  "sim_minutes": "simulation minutes", "seats": "seats"})
OVERAGE_USD = MappingProxyType({"scored_calls": 0.02, "sim_minutes": 0.20})
DEFAULT_PLAN = "free"
# Rows that existed before the plan column get this plan when the column is added,
# so a tenant provisioned before plans keeps unlimited use until the operator sets one.
LEGACY_PLAN = "enterprise"
UPGRADES = ("pro", "team")


@dataclass(frozen=True)
class Plan:
    key: str
    name: str
    scored_calls: Optional[int]   # monthly allowance; None = no limit
    sim_minutes: Optional[int]
    seats: Optional[int]
    price_usd: Optional[int]      # per month; None = priced by contract
    hard_limits: bool             # True = at the allowance, usage is refused (402)
    features: Tuple[str, ...] = ()

    def limit(self, metric: str) -> Optional[int]:
        if metric not in METRICS:
            raise KeyError(metric)
        return getattr(self, metric)

    @property
    def overage(self) -> bool:
        """Use past the allowance is allowed and billed per unit."""
        return not self.hard_limits and self.scored_calls is not None


PLANS: Mapping[str, Plan] = MappingProxyType({
    "free": Plan("free", "Free", 500, 60, 3, 0, True),
    "pro": Plan("pro", "Pro", 5_000, 500, 5, 99, False),
    "team": Plan("team", "Team", 25_000, 2_500, 10, 499, False,
                 ("Review queue", "Alert rules")),
    "enterprise": Plan("enterprise", "Enterprise", None, None, None, None, False),
})


def is_plan(key) -> bool:
    return isinstance(key, str) and key in PLANS


def get(key: Optional[str]) -> Plan:
    """The named plan; an unknown or empty key reads as the default."""
    return PLANS.get(key or DEFAULT_PLAN, PLANS[DEFAULT_PLAN])


def checkout_env(key: str) -> str:
    """The setting that holds the checkout link of an upgrade target, e.g.
    ``HOTATO_CLOUD_CHECKOUT_PRO``."""
    if key not in UPGRADES:
        raise KeyError(key)
    return "HOTATO_CLOUD_CHECKOUT_" + key.upper()


def checkout_link(settings, key: str) -> str:
    """The configured checkout link of an upgrade target, "" when none is set or it is not an
    http(s) address. Uses the same check as the billing page (deps.safe_href), so the log and
    the page agree."""
    from .deps import safe_href
    link = {"pro": getattr(settings, "checkout_pro", ""),
            "team": getattr(settings, "checkout_team", "")}.get(key, "") or ""
    return safe_href(link) or ""


def contact_configured(settings) -> bool:
    """Whether an Upgrade or Contact us link can fall back to a billing address."""
    from .deps import safe_href
    return bool(safe_href(getattr(settings, "billing_url", ""))
                or "@" in (getattr(settings, "billing_email", "") or ""))


def log_missing_checkout(settings) -> list:
    """Log, once at start-up, each upgrade target whose checkout link is unset while plans are
    on, naming the setting the operator fills in; a second line when the contact fallback
    (HOTATO_CLOUD_BILLING_URL / HOTATO_CLOUD_BILLING_EMAIL) is unset too, because the plan
    then shows no upgrade line at all. Customers never see setting names. Returns the names
    logged."""
    import logging
    log = logging.getLogger(__name__)
    if not getattr(settings, "plans", False):
        return []
    missing = [checkout_env(k) for k in UPGRADES if not checkout_link(settings, k)]
    contact = contact_configured(settings)
    for name in missing:
        log.warning("billing: %s is unset; the Upgrade button for that plan %s", name,
                    "falls back to the billing contact" if contact else "is not shown")
    if missing and not contact:
        log.warning("billing: HOTATO_CLOUD_BILLING_URL and HOTATO_CLOUD_BILLING_EMAIL are unset; "
                    "with no checkout link and no billing contact, no plan can be changed from "
                    "the billing page")
    return missing
