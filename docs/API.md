# Python API reference

Every function the CLI, pytest plugin, and MCP server use is a plain
Python function. The core is stdlib-only, offline, deterministic: same
audio and config, same envelope, every time. Import and score:

```python
from hotato.core import run_single, run_suite

env = run_single(stereo="call.wav", expect="yield")
env = run_suite()  # bundled 8-scenario battery
```

The top-level package re-exports the essentials (`from hotato import
run_single, run_suite, LIMITS, SUITE_ID, __version__`); every scoring
function takes keyword arguments only.

## The envelope

`run_single` and `run_suite` return the same machine-readable dict.
Select the shipped JSON Schema by the **string** `schema_version`:

- `"1"`: `src/hotato/schema/envelope.v1.json` (frozen, unchanged). This
  includes all fully scored runs and refusals with raw engine readings.
- `"2"`: `src/hotato/schema/envelope.v2.json` when at least one event
  could not be measured at all. Validate the **whole** run with v2, even
  when other events were measured. Those events keep the v1 shape.

`hotato describe --format json` lists the IDs under `schemas.envelope`
and `schemas.envelope_v2`. A validator pinned to v1 must dispatch on the
version or reject v2. No previously valid v1 run needs to migrate. Older
releases emitted the same placeholders tagged `"1"`; those archived runs
still fail strict v1 validation. For such an archive, validate a **copy**
with the version set to `"2"`; do not coerce nulls or bypass validation.

```python
{
  "tool": "hotato",
  "schema_version": "1" | "2",
  "mode": "single" | "suite",
  "stack": "generic",            # normalized stack label
  "offline": True,
  "engine": {"name", "version", "upstream"},
  "limits": {...},               # scope and ceiling, hotato.core.LIMITS
  "summary": {"events", "passed", "failed", "regression"},
                                 # plus additive "not_scorable" (count) when
                                 # at least one event could not be judged
  "events": [...],               # one dict per scored event, below
  "fix_map": [...],              # one entry per failing event with a fix
  "funnel": {...} | None,        # systemic pointer, fires only when both axes fail
  "exit_code": 0 | 1,            # 2.7 score bit, NOT the process status
                                 # (see Exit codes and errors below)
  "process_exit_code": 0 | 1 | 2,  # printed JSON and envelope.json only:
                                 # 0 pass, 1 fail, 2 not judged; the same
                                 # with --no-fail, and for --demo, which
                                 # itself exits 0
  "suite": "barge-in",           # run_suite only
}
```

Each measured event:

```python
{
  "event_id": str,               # file basename or scenario id
  "scenario_id": str | None,
  "title": str | None,
  "category": str | None,        # e.g. "should_yield"
  "expected_yield": bool,
  "verdict": {
    "passed": bool,
    "did_yield": bool,
    "seconds_to_yield": float | None,
    "talk_over_sec": float,
    "reasons": [str],            # failure reasons, empty on pass
  },
  "measurements": {
    "caller_onset_sec": float,
    "agent_talking_at_onset": bool,
    "hop_sec": float,
    "notes": str,
  },
  "signals": {                   # namespaced signal bus, additive
    "barge_in": {"did_yield", "time_to_yield_sec", "talk_over_sec"},
    "latency": {"response_gap_sec", "premature_start_sec"},
    "echo": {                    # every event; cross-channel coherence,
                                 # deterministic, computed in hotato's own
                                 # layer (hotato/echo.py), never _engine
      "coherence", "lag_sec", "echo_suspected",
    },
    "resume": {                  # only on events where the agent yielded
      "resumed", "resume_gap_sec", "restart_suspected",
    },
    "pause": {                   # only when the agent paused and went on:
      "paused_and_went_on",      # [{"start_sec", "length_sec"}], not yields
      "max_pause_sec",           # 0.7
      "counted_as_yield",        # the reading if each counted as a yield
    },
  },
  "fix": None | {                # set on failing events
    "fix_class": "config" | "engagement-control",
    "title": str, "detail": str,
    "knob": dict | None, "pointer": str | None,
  },
}
```

An event without enough input to judge (a silent caller channel with no
onset label, or a should-yield expectation with the agent silent at onset)
carries `"scorable": False` and a plain `"not_scorable_reason"` instead. It
sits outside `passed`/`failed`, the fix router, and the funnel -- an input
problem, not a verdict -- so envelopes for valid recordings stay
byte-identical.

Check `event.get("scorable", True)` **before** reading the verdict.
`scorable: false` always means unjudged. Its `passed: false` prevents
a pass; it does **not** mean a measured failure.

- A missing suite WAV or a refusal by the mono diarization separation
  gate produces a v2 placeholder. `did_yield`, `seconds_to_yield` and
  `talk_over_sec` are required and all `null`. The corresponding
  `signals.barge_in` readings are also null. Neither a hold nor zero
  seconds of overlap was measured.
- If scoring ran but the input was refused (for example, too little
  caller speech, an invalid suite onset on the gated path, echo, leakage
  or low SNR), raw readings can remain for diagnostics. Don't pool them.
- On a judged event the marker is absent. `did_yield` is a boolean and
  `talk_over_sec` a number. `seconds_to_yield` alone can be null, e.g.
  when the agent held the floor.

An unreadable WAV, mono supplied as stereo, or a missing single file is
an input error, not a completed score. See [Exit codes and errors](#exit-codes-and-errors).

## hotato.core

### run_single

```python
run_single(
    *,
    stereo: str | None = None,        # two-channel WAV path
    caller: str | None = None,        # mono WAV path (with agent=)
    agent: str | None = None,         # mono WAV path (with caller=)
    caller_channel: int = 0,
    agent_channel: int = 1,
    onset_sec: float | None = None,   # caller onset hint, seconds from start
    expect: str = "yield",            # "yield" or "hold" (backchannel)
    stack: str | None = None,         # livekit | pipecat | vapi | generic
    max_talk_over_sec: float | None = None,
    max_time_to_yield_sec: float | None = None,
    echo_gate: bool = False,          # hold an echo-suspected yield out of
                                      # the verdict (scorable: false) instead
                                      # of counting it as a clean pass
    cfg: ScoreConfig | None = None,
) -> dict
```

Scores one recording and returns the envelope: provide `stereo`, or both
`caller` and `agent`. `expect="hold"` means the caller's speech is a
backchannel (a short acknowledgement like "mhm") that a correct agent
talks through. Both `max_*` thresholds tighten the pass criteria;
`echo_gate` is opt-in and off by default, though `signals.echo` always
computes. A malformed or truncated WAV raises a clean `ValueError` naming
the ffmpeg fix.

### run_suite

```python
run_suite(
    *,
    suite: str = "barge-in",          # the only suite id (SUITE_ID)
    stack: str | None = None,
    scenarios_dir: str | None = None, # your scenario JSON labels
    audio_dir: str | None = None,     # your recordings, <scenario-id><suffix>
    suffix: str = ".example.wav",
    caller_channel: int = 0,
    agent_channel: int = 1,
    echo_gate: bool = False,          # see run_single
    cfg: ScoreConfig | None = None,
) -> dict
```

Runs a labelled battery and returns the envelope with a `suite` key. The
bundled 8-scenario battery ships inside the package, zero external files;
point `scenarios_dir`/`audio_dir` at your own labelled set instead (e.g.
`corpus/suites/gold/scenarios` and `.../audio`). Suite audio must be
two-channel.

### dump_frames_for_input

```python
dump_frames_for_input(
    *,
    stereo: str | None = None,
    caller: str | None = None,
    agent: str | None = None,
    caller_channel: int = 0,
    agent_channel: int = 1,
    onset_sec: float | None = None,
    cfg: ScoreConfig | None = None,
) -> dict
```

The per-frame evidence behind every reported number: each channel's dBFS, VAD
activity, threshold, and noise floor, plus a self-describing `config` block.
Every signal it reports is re-derivable by hand from this dump.

### LIMITS and SUITE_ID

`hotato.core.LIMITS` is the scope dict embedded in every envelope: method,
ceiling, best input, and boundaries. `SUITE_ID` is `"barge-in"`.

### ScoreConfig

Every threshold is an exposed parameter:

```python
from hotato._engine.score import ScoreConfig
from hotato._engine.vad import VADParams

cfg = ScoreConfig(
    frame_ms=20.0, hop_ms=10.0,
    yield_hangover_sec=0.20,       # agent quiet this long = yielded
    max_search_sec=3.0,            # yield search window after onset
    caller_proximity_sec=0.5,
    turn_end_silence_sec=0.20,
    premature_tolerance_sec=0.05,
    onset_min_run_sec=0.05,
    agent_onset_lookback_sec=0.10,
    caller_vad=VADParams(),        # rel_db=15.0, abs_gate_db=-60.0,
    agent_vad=VADParams(),         # hangover_sec=0.15, noise_percentile=0.10,
)                                  # dyn_margin_db=22.0, backend="energy"
```

One threshold sits outside it: `hotato.pause.PAUSE_MAX_SEC` (0.70 s). An agent
silence shorter than that is not a yield when the agent talks on after it and the
caller's turn is already over, or is within `PAUSE_TAIL_SEC` (0.20 s) of its end.
`run_single(short_pauses_yield=True)` turns that
off and gives the reading of release 2.10 and earlier. A talk-over of more than
0.815 s after the stop fails a yield test either way.

`VADParams.backend` is `"energy"` (the deterministic reference behind every
published number) or `"neural"` (an optional Silero VAD cross-check via
`pip install 'hotato[neural]'`; without the extra, a clean
`BackendUnavailable` names the missing dependency).

## hotato.report

Self-contained visual reports scored from the same measurements. All three
take the full scoring parameter set from `run_single`/`run_suite` above, as
keyword arguments.

```python
build_report_html(*, base: dict | None = None,
                  base_label: str | None = None, **kwargs) -> (str, dict)
build_report_md(*, base: dict | None = None,
                base_label: str | None = None, **kwargs) -> (str, dict)
write_report(path: str, fmt: str = "html", **kwargs) -> dict
```

`build_report_html` scores the input and returns `(html, envelope)`: one
self-contained file with inline CSS and SVG, per-event timelines, analytics,
a frame inspector, and print CSS for PDF. `build_report_md` mirrors it as
Markdown tables. `write_report` builds in `fmt` (`"html"` or `"md"`), writes
to `path`, and returns the envelope. Pass `base` (a prior envelope, e.g.
loaded from `hotato check call.wav --onset 3 --format json`) to render per-scenario regression
deltas; `base_label` names it on the page.

```python
from hotato.report import write_report

env = write_report("report.html", suite="barge-in", stack="livekit")
```

## hotato.aggregate

Team mode: many run envelopes, one trend view.

```python
load_run_dir(dirpath: str, order: str = "mtime") -> dict
    # {"runs": [{"file", "path", "mtime", "env"}], "skipped": [...], "order"}
    # order: "mtime" (oldest first) or "name" (numeric prefix = explicit index)

aggregate_runs(runs: list, order: str = "mtime",
               skipped: list | None = None) -> dict
    # team envelope: kind "team-aggregate", runs, events_total,
    # talk_over_sec / seconds_to_yield distribution summaries (mean/median/p90),
    # pass_rate {latest, first, mean, direction}, pass_rate_over_time,
    # failure_classes, most_common_failure_class, skipped, exit_code 0.
    # Raises ValueError with fewer than 2 runs; each trend point corresponds
    # to one input run.

build_team_section_html(agg: dict) -> str   # embeddable section
build_team_page_html(agg: dict) -> str      # full self-contained page
```

```python
from hotato.aggregate import load_run_dir, aggregate_runs, build_team_page_html

loaded = load_run_dir("runs/")
agg = aggregate_runs(loaded["runs"], order=loaded["order"],
                     skipped=loaded["skipped"])
html = build_team_page_html(agg)
```

## hotato.export

Research-grade flat files from the same scorer.

```python
run_export(
    *,
    out_dir: str,
    # plus the full scoring parameter set: stereo, caller, agent,
    # caller_channel, agent_channel, onset_sec, expect, stack, suite,
    # scenarios_dir, audio_dir, suffix, max_talk_over_sec,
    # max_time_to_yield_sec, cfg
) -> dict   # {"env", "events_rows", "frames_rows", "paths"}
```

Writes `events.csv` (one row per event, columns in
`hotato.export.EVENT_COLUMNS`), `frames.csv` (one row per VAD frame, columns
in `FRAME_COLUMNS`), and `envelope.json` into `out_dir` (created if
missing); `#` comment lines at the top of each CSV document the columns.
An empty cell means no value for that input; every filled cell is a direct
measurement. If any event is unjudged, a final `scorable` column is
appended. On `scorable=false` rows ignore the fail-closed `passed=false`:
verdict and latency readings are empty and `reasons` gives the input problem. Only judged events enter pooled timing
statistics. With no judged events the latency SLA has `passed=None`.

## hotato.stackbench

Identical scenarios, your stack, comparable result files: every number is a
measurement of the recordings you provide.

### run_stackbench

```python
run_stackbench(
    *,
    stack: str,                       # one of BENCH_STACKS:
                                      # vapi | twilio | livekit | pipecat | generic
    recordings_dir: str,              # <scenario-id><suffix> WAVs
    scenarios_dir: str | None = None, # default: bundled battery
    suffix: str | None = None,        # default: auto-detected
                                      # (.wav, .stereo.wav, .example.wav)
    caller_channel: int = 0,
    agent_channel: int = 1,
    cfg: ScoreConfig | None = None,
) -> dict
```

Returns a result dict (`kind: "stack-benchmark"`) with the envelope fields
plus `config`, `scenarios {total, captured, not_captured}`, and `provenance`.
Scoring is unchanged `run_suite`; a scenario with no matching recording
lands under `not_captured`, out of the scoring and failure counts. The
timestamp derives from input file mtimes, so the same inputs always
reproduce the same file.

### load_result, compare_results, render_comparison_md

```python
load_result(path: str) -> dict
    # loads and validates one result JSON; anything else is a clean ValueError

compare_results(inputs: Sequence[tuple[str, dict]]) -> dict
    # inputs: (path, loaded_result) pairs, at least two.
    # Compares the intersection of scenarios scored in EVERY input;
    # the rest is listed under "skipped". Deltas are signed differences
    # against the FIRST input. Returns kind "stack-benchmark-comparison"
    # with inputs, compared, skipped, per_scenario, medians.

render_comparison_md(cmp_env: dict) -> str
    # the comparison as Markdown tables
```

```python
from hotato.stackbench import load_result, compare_results, render_comparison_md

cmp = compare_results([(p, load_result(p)) for p in ("a.json", "b.json")])
print(render_comparison_md(cmp))
```

## Pytest fixture

Installs automatically via the `pytest11` entry point (or load it explicitly
with `-p hotato.pytest_plugin`). Sits inert until your test calls it.

```python
def test_call_yields(hotato_score):
    env = hotato_score(stereo="call.wav", expect="yield")
    assert env["summary"]["regression"] is False
    assert env["events"][0]["verdict"]["seconds_to_yield"] < 1.0
```

`hotato_score(**kwargs)` takes the same keyword arguments as `run_single`;
pass `suite="barge-in"` (plus `run_suite` keywords) to score a battery
instead. It returns the envelope -- write your own assertions against it.

Session gate flags: `pytest --hotato-suite` runs the battery after your tests
and fails the session (exit 1) on a regression; `--hotato-suite-scenarios DIR`
and `--hotato-suite-audio DIR` point it at your own labelled set. Detail:
`docs/PYTEST.md`.

## `hotato.counterexample`

The counterexample API reduces one failing deterministic scripted scenario,
then emits a content-addressed replay capsule and a replayable deletion proof.
It never loads a provider adapter, model, network client, or subprocess.

```python
from hotato.counterexample import (
    compile_counterexample,
    verify_counterexample,
    reproduce_counterexample,
    inspect_counterexample,
    export_counterexample,
    predicate_counterexample,
)

compiled = compile_counterexample(
    "refund.scenario.json",
    "refund.test.json",
    target="refund-posted",
    out_dir="refund-posted.hotato-repro",
    workspace=".",
    budget=512,
)
assert compiled["exit_code"] in (0, 1)
```

`compile_counterexample` returns exit `0` only after the final
unit-deletion pass earns `one_minimal`. Exit `1` means the failure was
preserved and a runnable capsule written, but the evaluation budget ran
out before the proof completed. A refusal raises `CounterexampleRefusal`,
leaving no destination directory. Input parsing raises `ValueError` for
malformed or schema-invalid JSON/YAML-subset, `OSError` for I/O
failures -- both mapped by the CLI to its handled-error, exit-code
contract.

```python
verify_counterexample("refund-posted.hotato-repro")
reproduce_counterexample("refund-posted.hotato-repro")
inspect_counterexample("refund-posted.hotato-repro")
export_counterexample(
    "refund-posted.hotato-repro",
    out_dir="refund-posted.share",
)
predicate_counterexample("refund-posted.hotato-repro")
```

- `verify_counterexample` requires the recorded package version and evaluator
  source digest, then independently replays the source, the accepted
  delete-only chain, the final case, derived artifacts, and any completed
  one-minimal claim. The digest identifies shipped evaluator source, not
  interpreter or platform identity; replay hashes catch behavior changes.
- `reproduce_counterexample` permits evaluator drift and checks the reduced
  case twice for the source-selected structured failure branch. It targets
  Hotato evaluator/scenario regressions; it does not execute a deployed
  voice agent.
- `inspect_counterexample` verifies the closed member inventory, bound source,
  oracle and artifacts, and canonical human files without executing the scenario.
- `export_counterexample` first verifies the private capsule, then writes a
  non-runnable projection with content-bearing inputs omitted. Hashes remain
  correlators and may still be sensitive.
- `predicate_counterexample` returns `1` when the failure remains, `0` when it
  is absent, and `125` when the result cannot be used by `git bisect run`.

The v1 source is the base scripted scenario at the selected seed. A
`variation_matrix` is recorded as unapplied and may be removed during
reduction; compile a concrete scenario when a specific expanded run matters.
Full scope, artifacts, commands, and claim ceiling:
[`COUNTEREXAMPLES.md`](retired/COUNTEREXAMPLES.md).

## MCP server

`hotato-mcp` (or `python -m hotato.mcp_server`) speaks MCP over stdio and
serves one tool per job: `check`, `scan`, `pin`, `prove`, `init` (the core loop),
then `simulate`, `scenario`, `judge`, `redteam`, `load`, `improve`, `monitor` and `ui`. A
tool is listed only when its command is installed; a tool that spans several
commands takes an `action` (or `mode`). Remote targets
(`HOTATO_MCP_ALLOW_REMOTE_TARGET=1`), paid phone calls (`HOTATO_MCP_ALLOW_TELEPHONY=1`)
and alerts (`send_alerts=true`) stay off until the operator turns them on, and long
runs stop after `timeout_sec`.
Install: `uvx hotato-mcp` (or `uvx --from hotato hotato-mcp`).

Each tool takes the command's main flags as JSON properties. `extra_args`
accepts only the additional flags listed in the tool schema, not arbitrary CLI
words. Short commands run in-process, long commands as children. The server
returns `{ok, exit_code, command, result, stderr}` with known secrets masked.
`result` is the command's JSON output (keys in
`src/hotato/schema/output.v1.json`). The outer `exit_code` is the command's
process status. `ok` is false only on exit 2. For bad input `result` can be
an error (`src/hotato/schema/error.v1.json`). For a completed but unjudged
moment it can be a score with its own `result.exit_code`, described below.

MCP `check` on one recording writes the scanned handoff pair by default.
`out` sets its destination. Only `include_audio: true` opts into a labelled
listening report. `no_call_id: true` omits the optional provider id; a
recording fingerprint remains. A folder check returns a path-free summary,
not a handoff pair; use `scan` for the full local diagnostics.

The `output.v1` required fields stay put: `tool`, `kind`, `schema_version`,
`id`, `incidents` (including `t_sec` and any `fix`) and `report_path`.
MCP sets `report_path` to `""` (location withheld), omits `json_path` and
returns `command: "hotato check"`, not the arguments, raw stderr or file
links. Handoffs add `schema: "hotato.handoff.v1"` and `audio_included: false`.
Their `not_counted` holds the moments that were heard and not counted as
incidents (times and lengths, and the sentences to show): listen to them. With
`--words`, a moment that the transcript settled is in `words.notes` instead.
CLI `--handoff --format json` also gives the two output locations; send the
files, not captured terminal output.

For MCP, use a dedicated working directory. Named paths must stay under
it; `..`, home expansion, symlinks and special files are refused. Absolute
paths inside it work. Preflight checks at most 4096 entries, 512 MiB total,
8 MiB per ordinary file or 256 MiB for recognized media and ONNX files.
This includes existing output trees. Use the CLI for larger jobs. This is
not a sandbox: use trusted workspace contents, local services, configured
stores and commands. Don't let other users change the tree during a run.
`cmd:` agent and proposer values must match an entry in the operator's
`HOTATO_MCP_COMMANDS` JSON array of complete `cmd:` strings. A `metrics`
plugin runs Python, so list it there too, as `metrics:PATH` with the path
exactly as the call gives it, inside the working directory. Python files in
a `hotato_metrics/` folder of the working directory, and installed metric
packages, load without being listed when a check uses a custom metric. Selecting
environment variables for load-test headers requires the CLI.

The tool schemas give count and timeout limits. `since` covers at most
366 days. Each UTF-8 JSON line is limited to 1 MiB, 48 levels and 16
batch members. Use unique integer or string request IDs (strings up to
256 characters), and reconnect after 65536 requests. Budget 128 KiB for
serialized arguments and 1 MiB for serialized tool output. A refusal for
excess output does not roll back files or other effects.

## Exit codes and errors

The score envelope's `exit_code` (also `hotato.sdk.SuiteResult.exit_code`)
is the **2.7 compatibility field**. It is 1 if a check fails now, or if that
scoring path would have counted any failure under 2.7.0, otherwise 0. It is
not a coverage check.
For example, a labelled yield with a silent caller can keep a 1 even though
it is now unjudged. Missing suite audio keeps a 0 if nothing else failed.
A hold where the agent paused for under 0.70 s and went on after the caller had finished keeps a 1: 2.7
counted that pause as a yield and failed the hold. It now passes. A yield
expectation on the same call now fails and gives a 1.
The old bit depends on the scoring path **and the expectation**. For
example, `check WAV --onset … --format json` already refused duplicate
channels in 2.7.0, contributing 0. The SDK, reports, CSV export
(`--format csv --out DIR`), `hotato_score` fixture and labelled sets
previously evaluated the timing limits on those channels. They retain 1
if that evaluation failed and 0 if it passed. All now report the refusal.
Use `summary.failed` for measured failures and `summary.not_scorable`
(absent when zero) for coverage. A refusal never gets a fix or a regression.

For a verdict use the CLI without `--no-fail`, `process_exit_code` in its
JSON, the SDK's `result.passed`, or `hotato.core.process_exit_code(env)` on a completed verdict envelope:
1 for a measured failure, otherwise 2 for incomplete or empty coverage,
otherwise 0. `--no-fail` returns 0 for completed scores without changing the
field. The package-level `hotato.run_single` and `hotato.run_suite` are raw
measurement functions; they do not apply the SDK's additional gates by
default. See [CI](CI.md#point-it-at-your-own-recordings) for a JSON gate.

Malformed input (bad WAV, out-of-range channel, negative onset,
unknown suite or stack) raises `ValueError`, surfaced as exit code 2: only
a file the scorer can fully read gets scored.
