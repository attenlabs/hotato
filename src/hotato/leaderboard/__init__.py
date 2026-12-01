"""``hotato.leaderboard``: the turn-taking leaderboard harness.

A fixed, versioned battery of scripted caller scenarios
(:mod:`~hotato.leaderboard.battery`) runs against a list of targets (platform +
agent config, :mod:`~hotato.leaderboard.targets`), N calls each. Every call's
two-channel recording is measured with hotato's timing scorer
(:mod:`~hotato.leaderboard.measure`), aggregated to medians and spread per
target (:mod:`~hotato.leaderboard.harness`), and written as a JSON results file
plus a static HTML fragment (:mod:`~hotato.leaderboard.page`).

Run it:

    python -m hotato.leaderboard example-targets > targets.json
    python -m hotato.leaderboard run --targets targets.json --out leaderboard/

Method: docs/LEADERBOARD-METHOD.md. The battery document itself is
:func:`hotato.leaderboard.battery.battery` (the submodule keeps its name here).
"""

from .battery import BATTERY_ID, BATTERY_VERSION, battery_sha256
from .harness import DEFAULT_REPEATS, RESULTS_SCHEMA, run, write_battery
from .page import render_fragment
from .targets import TARGETS_SCHEMA, example_targets, load_targets, validate_targets

__all__ = [
    "BATTERY_ID",
    "BATTERY_VERSION",
    "DEFAULT_REPEATS",
    "RESULTS_SCHEMA",
    "TARGETS_SCHEMA",
    "battery_sha256",
    "example_targets",
    "load_targets",
    "render_fragment",
    "run",
    "validate_targets",
    "write_battery",
]
