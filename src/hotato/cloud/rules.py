"""Alert rules in plain words: the one sentence a rule means, shown as a preview
while the rule is built and in the table of saved rules, and the lists the rule
form offers (each checked against what the monitor accepts)."""

from __future__ import annotations

from typing import Callable, Dict, Optional

from .. import monitor as _mon
from . import schemas

STAT_LABELS = {"mean": "average", "p50": "median", "p90": "90th percentile",
               "p95": "95th percentile", "p99": "99th percentile", "max": "highest value"}
OP_WORDS = {">": "is above", "<": "is below", ">=": "is at least", "<=": "is at most"}
FAULTS = {"any": "any fault", "barge-in": "missed interruption", "talk-over": "talk-over",
          "dead-air": "dead air", "latency-spike": "slow reply",
          "echo-suspected": "echo suspected"}


def form_metrics() -> tuple:
    """The metrics the rule form offers: every one the monitor accepts except
    the retired stability score (an existing rule on it keeps working)."""
    return tuple(x for x in _mon.METRICS if x not in schemas.RETIRED_METRICS)


def form_ops() -> tuple:
    return tuple(o for o in _mon.OPS)


def agent_label(entry: str, names: Dict[str, str]) -> str:
    """An agent-scope entry in words: the agent's name, else its id, with the
    platform when the entry names one (``"vapi:asst-1"``)."""
    if entry in names:
        return names[entry]
    stack, _, ident = entry.partition(":")
    if ident:
        return (names.get(ident) or ident) + f" on {stack}"
    return entry


def _num(v) -> str:
    return f"{float(v):g}"


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" + ("" if n == 1 else "s")


def sentence(rule: dict, label: Callable[[str], str], names: Optional[Dict[str, str]] = None,
             when_only: bool = False) -> str:
    """One plain sentence for a rule in the saved-rules shape. ``label`` names a
    metric; ``names`` maps agent ids to agent names. ``when_only`` leaves out the
    scope, channel and resolve sentences."""
    names = names or {}
    plain = label
    label = lambda k: plain(k).replace(" (s)", "")  # noqa: E731
    unit = lambda k: " s" if plain(k).endswith("(s)") else ""  # noqa: E731
    when, win = rule.get("when") or {}, rule.get("window") or {}
    if "drift" in when:
        d = when["drift"]
        pct = "delta_pct" in d
        amount = d["delta_pct"] if pct else d["delta"]
        main = (f"Alert when the average {label(d['metric'])} over the last "
                f"{_plural(d['recent_calls'], 'call')} {'rises' if amount > 0 else 'falls'} "
                f"by {_num(abs(amount))}{'%' if pct else unit(d['metric'])} or more compared with the "
                f"{_plural(d['baseline_calls'], 'call')} before them")
    elif "metric" in when:
        op = OP_WORDS.get(when.get("op"), str(when.get("op")))
        val = _num(when.get("value", 0)) + unit(when["metric"])
        if when.get("stat"):
            main = (f"Alert when the {STAT_LABELS.get(when['stat'], when['stat'])} of "
                    f"{label(when['metric'])} over the last "
                    f"{_plural(win.get('calls', 0), 'call')} {op} {val}")
            main += f" (judged once {wait_calls(win)} calls are in)"
        else:
            main = f"Alert when {label(when['metric'])} {op} {val}"
            main += _window_words(win, "on a call")
    elif "incident_type" in when:
        fault = FAULTS.get(when["incident_type"], when["incident_type"])
        main = f"Alert when {fault} is found at {when.get('severity_at_least', 'warning')} or worse"
        main += _window_words(win, "on a call")
    else:
        main = "Alert on a rule this page cannot describe"
    parts = [main + "."]
    if when_only:
        return parts[0]
    agents = rule.get("agents") or []
    parts.append("Only for " + ", ".join(agent_label(a, names) for a in agents) + "."
                 if agents else "For every agent.")
    chans = rule.get("channels") or []
    if chans:
        parts.append("Sent to " + ", ".join(c.capitalize() for c in chans) + ".")
    cd = rule.get("cooldown_min")
    if rule.get("resolve") is False:
        parts.append("It is not marked resolved when the problem stops.")
    elif cd is not None:
        parts.append(f"It is marked resolved after {_num(cd)} minutes without a new match.")
    return " ".join(parts)


def wait_calls(win: dict) -> int:
    """How many calls the monitor waits for before judging a statistic or rate
    window: the rule's own ``min_calls``, else the engine's default (never more
    than the window)."""
    return int(win.get("min_calls") or min(win.get("calls", 0), _mon.DEFAULT_MIN_CALLS))


def _window_words(win: dict, none: str) -> str:
    if win.get("min_rate"):
        return (f" on at least {_num(win['min_rate'] * 100)}% of the last "
                f"{_plural(win.get('calls', 0), 'call')} (judged once {wait_calls(win)} "
                "calls are in)")
    if win.get("min_hits"):
        return (f" on at least {win['min_hits']} of the last "
                f"{_plural(win.get('calls', 0), 'call')}")
    if win.get("min_rate"):
        return (f" on at least {_num(win['min_rate'] * 100)}% of the last "
                f"{_plural(win.get('calls', 0), 'call')}")
    return " " + none
