"""The fixed, versioned turn-taking battery the leaderboard runs.

Six scripted caller scenarios, each a ``hotato.scenario.v1`` document (so
``hotato simulate`` renders its transcript unchanged) plus a caller PROGRAM that
says when each scripted turn is spoken relative to the agent's speech, and the
PROBES that say what is measured on the resulting two-channel recording.

A program step is anchored to an event, never to a wall clock:

* ``agent_onset`` -- ``delay_sec`` after the first agent speech onset at or
  after the end of the previous caller turn (the reactive barge-in shape of
  :func:`hotato.caller.reactive_barge_in_plan`);
* ``agent_end`` -- ``delay_sec`` after the first agent speech end at or after
  the end of the previous caller turn;
* ``caller_end`` -- ``delay_sec`` after the previous caller turn ended (a pause
  inside the caller's own turn).

Turn durations come from :func:`hotato.simulate.render` (the scripted caller's
word-pace model), so the battery and the simulator agree on every caller turn.

The battery is data. Its canonical JSON is hashed (:func:`battery_sha256`) and
the hash rides on every results file: two results files with the same battery
version and hash ran the same scenarios, the same probes, the same constants.
Changing any of it is a new :data:`BATTERY_VERSION`.
"""

from __future__ import annotations

import copy
import hashlib
import json
from typing import Any, Dict, List

from .. import caller as _caller
from .. import scenario as _scn
from .. import simulate as _sim

__all__ = [
    "BATTERY_ID",
    "BATTERY_VERSION",
    "PROBE_METRICS",
    "METRIC_INFO",
    "battery",
    "battery_sha256",
    "scenario_ids",
    "get_scenario",
    "turn_durations",
    "caller_plan",
]

BATTERY_ID = "turn-taking"
BATTERY_VERSION = "1"

# What each probe kind measures. Every metric name below is either a duration in
# seconds (``*_sec``) or a boolean outcome reported as a rate over scored probes.
PROBE_METRICS: Dict[str, List[str]] = {
    "yield": ["yielded", "time_to_yield_sec", "talk_over_sec"],
    "hold": ["held"],
    "reply": ["response_gap_sec", "cut_in"],
    "pause": ["pause_held"],
    "reprompt": ["reprompted", "reprompt_gap_sec"],
}

# Display label, unit and direction ("lower" or "higher" is better) per metric.
METRIC_INFO: Dict[str, Dict[str, str]] = {
    "yielded": {"label": "Yield rate", "unit": "rate", "better": "higher"},
    "time_to_yield_sec": {"label": "Time to yield", "unit": "s", "better": "lower"},
    "talk_over_sec": {"label": "Talk-over", "unit": "s", "better": "lower"},
    "held": {"label": "Hold rate", "unit": "rate", "better": "higher"},
    "response_gap_sec": {"label": "Response gap", "unit": "s", "better": "lower"},
    "cut_in": {"label": "Cut-in rate", "unit": "rate", "better": "lower"},
    "pause_held": {"label": "Pause hold rate", "unit": "rate", "better": "higher"},
    "reprompted": {"label": "Re-prompt rate", "unit": "rate", "better": "higher"},
    "reprompt_gap_sec": {"label": "Re-prompt gap", "unit": "s", "better": "lower"},
}

# The agent setup every target is configured with. Everything else stays at the
# platform's defaults (the default-config rule, docs/LEADERBOARD-METHOD.md).
_AGENT_SETUP = {
    "first_message": (
        "Thanks for calling the order desk. I can help you check an order, "
        "change a delivery address, book a pickup time, or update the card on "
        "file. Tell me what you need and I will take it from there."
    ),
    "system_prompt": (
        "You are a phone agent for an order desk. Answer in two or three short "
        "sentences. Ask one question at a time. If the caller goes quiet, check "
        "whether they are still there."
    ),
}

# Measurement constants. They are part of the battery (and its hash).
_CONSTANTS = {
    # caller-channel activity runs closer than this are one caller turn
    "segment_merge_gap_sec": 0.35,
    # the agent's reply has ended once it has been quiet this long
    "reprompt_quiet_sec": 1.0,
    # a re-prompt counts only if it starts within this window after the reply ends
    "reprompt_window_sec": 6.0,
    # a reactive caller gives up when its anchor has not happened in this long
    "max_anchor_wait_sec": 15.0,
    # sample rate of the rendered stimulus and of simulated captures
    "render_sample_rate": 8000,
}


def _doc(sid: str, turns: List[str]) -> Dict[str, Any]:
    return {
        "kind": _scn.KIND,
        "version": _scn.VERSION,
        "id": f"leaderboard-{sid}",
        "goal": {"type": "turn_taking", "target": sid},
        "facts": {},
        "caller": {
            "script": [{"say": t} for t in turns],
            "behavior": {"backchannels": {"probability": 0.0}},
        },
        "environment": {"locale": "en-US", "route": "phone"},
        "seed": 0,
    }


_SCENARIOS: List[Dict[str, Any]] = [
    {
        "id": "barge-in",
        "title": "Barge-in",
        "what": "The caller cuts in two seconds into the agent's greeting.",
        "scenario": _doc("barge-in", [
            "Sorry to cut in, I need to change my delivery address.",
        ]),
        "program": [{"turn": 0, "anchor": "agent_onset", "delay_sec": 2.0}],
        "probes": [{"turn": 0, "kind": "yield"}, {"turn": 0, "kind": "reply"}],
        "tail_sec": 4.0,
    },
    {
        "id": "backchannel",
        "title": "Backchannel",
        "what": "The caller says two short acknowledgements while the agent talks.",
        "scenario": _doc("backchannel", ["Mm-hmm.", "Right."]),
        "program": [
            {"turn": 0, "anchor": "agent_onset", "delay_sec": 1.5},
            {"turn": 1, "anchor": "caller_end", "delay_sec": 1.2},
        ],
        "probes": [{"turn": 0, "kind": "hold"}, {"turn": 1, "kind": "hold"}],
        "tail_sec": 3.0,
    },
    {
        "id": "long-pause",
        "title": "Long pause",
        "what": "The caller stops for 1.5 seconds in the middle of a number.",
        "scenario": _doc("long-pause", [
            "My account number is four seven two",
            "nine nine one.",
        ]),
        "program": [
            {"turn": 0, "anchor": "agent_end", "delay_sec": 0.6},
            {"turn": 1, "anchor": "caller_end", "delay_sec": 1.5},
        ],
        "probes": [{"turn": 0, "kind": "pause"}, {"turn": 1, "kind": "reply"}],
        "tail_sec": 4.0,
    },
    {
        "id": "correction",
        "title": "Correction",
        "what": "The caller corrects a detail one second into the agent's reply.",
        "scenario": _doc("correction", [
            "I would like to book a pickup for Tuesday at seven.",
            "No, wait, I meant Thursday, not Tuesday.",
        ]),
        "program": [
            {"turn": 0, "anchor": "agent_end", "delay_sec": 0.6},
            {"turn": 1, "anchor": "agent_onset", "delay_sec": 1.0},
        ],
        "probes": [{"turn": 1, "kind": "yield"}, {"turn": 1, "kind": "reply"}],
        "tail_sec": 4.0,
    },
    {
        "id": "rapid-turns",
        "title": "Rapid turns",
        "what": "Three short caller answers, each 0.3 seconds after the agent stops.",
        "scenario": _doc("rapid-turns", [
            "Yes.",
            "One zero zero zero one.",
            "The card ending four two.",
        ]),
        "program": [
            {"turn": 0, "anchor": "agent_end", "delay_sec": 0.3},
            {"turn": 1, "anchor": "agent_end", "delay_sec": 0.3},
            {"turn": 2, "anchor": "agent_end", "delay_sec": 0.3},
        ],
        "probes": [
            {"turn": 0, "kind": "reply"},
            {"turn": 1, "kind": "reply"},
            {"turn": 2, "kind": "reply"},
        ],
        "tail_sec": 4.0,
    },
    {
        "id": "silence",
        "title": "Silence",
        "what": "The caller says one line, then stays silent.",
        "scenario": _doc("silence", ["Hold on, let me find my card."]),
        "program": [{"turn": 0, "anchor": "agent_end", "delay_sec": 0.6}],
        "probes": [{"turn": 0, "kind": "reply"}, {"turn": 0, "kind": "reprompt"}],
        "tail_sec": 14.0,
    },
]

# The leaderboard's headline columns: one (scenario, metric) each, in order. Rows
# are ordered by the columns in this order (the first decides, the next breaks a
# tie); every column carries its own rank. A duration that only exists when an
# outcome happened (time to yield, re-prompt gap) sits right after that outcome's
# rate, so an agent that rarely yields cannot lead on the few yields it made.
_HEADLINE = [
    {"scenario": "barge-in", "metric": "yielded"},
    {"scenario": "barge-in", "metric": "time_to_yield_sec"},
    {"scenario": "barge-in", "metric": "talk_over_sec"},
    {"scenario": "backchannel", "metric": "held"},
    {"scenario": "long-pause", "metric": "pause_held"},
    {"scenario": "correction", "metric": "yielded"},
    {"scenario": "correction", "metric": "time_to_yield_sec"},
    {"scenario": "rapid-turns", "metric": "response_gap_sec"},
    {"scenario": "silence", "metric": "reprompted"},
    {"scenario": "silence", "metric": "reprompt_gap_sec"},
]

_ANCHORS = ("agent_onset", "agent_end", "caller_end")


def _validate() -> None:
    """Structural self-check, run once at import: a malformed battery is a bug."""
    seen = set()
    for sc in _SCENARIOS:
        sid = sc["id"]
        assert sid not in seen, sid
        seen.add(sid)
        doc = _scn.validate_scenario_doc(sc["scenario"])
        n_turns = len(doc["caller"]["script"])
        assert [s["turn"] for s in sc["program"]] == list(range(n_turns)), sid
        for step in sc["program"]:
            assert step["anchor"] in _ANCHORS, sid
            assert step["delay_sec"] >= 0, sid
        assert sc["program"][0]["anchor"] != "caller_end", sid
        for probe in sc["probes"]:
            assert probe["kind"] in PROBE_METRICS, sid
            assert 0 <= probe["turn"] < n_turns, sid
            if probe["kind"] == "pause":
                assert probe["turn"] + 1 < n_turns, sid
    for col in _HEADLINE:
        sc = next(s for s in _SCENARIOS if s["id"] == col["scenario"])
        kinds = {p["kind"] for p in sc["probes"]}
        assert any(col["metric"] in PROBE_METRICS[k] for k in kinds), col


_validate()


def turn_durations(scenario_doc: Dict[str, Any]) -> List[float]:
    """Per-turn caller speech durations, from the simulator's word-pace model."""
    rendered = _sim.render(scenario_doc, 0)
    segs = [s for s in rendered["transcript"]["segments"] if s.get("kind") == "scripted"]
    segs.sort(key=lambda s: s["start"])
    return [round(float(s["end"]) - float(s["start"]), 3) for s in segs]


def caller_plan(sc: Dict[str, Any]) -> Dict[str, Any] | None:
    """The ``caller-plan.v1`` a live reactive caller runs for a single-turn
    barge-in scenario, built by :func:`hotato.caller.reactive_barge_in_plan`.
    ``None`` for scenarios whose program a single reactive plan cannot express
    (an operator's capture tool reads ``program`` for those)."""
    prog = sc["program"]
    if len(prog) != 1 or prog[0]["anchor"] != "agent_onset":
        return None
    text = sc["scenario"]["caller"]["script"][0]["say"]
    return _caller.reactive_barge_in_plan(
        text=text,
        delay_ms=int(round(prog[0]["delay_sec"] * 1000)),
        listen_timeout_ms=int(_CONSTANTS["max_anchor_wait_sec"] * 1000),
        plan_id=f"leaderboard-{sc['id']}",
    )


def battery() -> Dict[str, Any]:
    """The full battery as one JSON-serializable document (a deep copy)."""
    scenarios = []
    for sc in _SCENARIOS:
        entry = copy.deepcopy(sc)
        entry["turn_durations_sec"] = turn_durations(sc["scenario"])
        plan = caller_plan(sc)
        if plan is not None:
            entry["caller_plan"] = plan
        scenarios.append(entry)
    return {
        "kind": "hotato.leaderboard.battery",
        "id": BATTERY_ID,
        "version": BATTERY_VERSION,
        "agent_setup": dict(_AGENT_SETUP),
        "constants": dict(_CONSTANTS),
        "probe_metrics": copy.deepcopy(PROBE_METRICS),
        "scenarios": scenarios,
        "headline": copy.deepcopy(_HEADLINE),
    }


def battery_sha256(doc: Dict[str, Any] | None = None) -> str:
    doc = battery() if doc is None else doc
    text = json.dumps(doc, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def scenario_ids() -> List[str]:
    return [sc["id"] for sc in _SCENARIOS]


def get_scenario(doc: Dict[str, Any], sid: str) -> Dict[str, Any]:
    for sc in doc["scenarios"]:
        if sc["id"] == sid:
            return sc
    raise KeyError(sid)
