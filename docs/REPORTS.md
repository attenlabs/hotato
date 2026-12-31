# Reports: check and CSV export

Two surfaces, one scorer: reproducible timing measurements read from the
envelope a scoring run emits, with the method exposed at every layer.

## Whole-call `check --out PATH`

For a recording or folder, PATH is a file (an existing report is replaced).
Use an existing directory or end a new directory with `/` to get a generated
`autopsy-*.html` or `scan-*.html` inside it. Missing parents are created.
Do not use an input file or recording as the destination.

`--format json` changes stdout, **not** the report. HTML is the default;
`--format html` explicitly requests it with `--out`. A folder produces a
scan dashboard only. The local dashboard in `hotato-output` links to the
individual pages; copies elsewhere omit those links. The dashboard names measured calls
by id and recordings it could not read by file name: check those names before
you share it. For one recording,
`--format md` or a `.md`/`.markdown` file writes Markdown instead.
`--format csv` is a separate scored export into a directory, not a dashboard.

## `hotato check`: the 5-minute path

One command: pass a recording and it scores that; pass `--demo` and it
scores the call bundled in the install. Either way it writes a
self-contained HTML report and prints its path. Open the file in a browser.

```bash
uvx hotato check call.wav     # score your call, print the report path
uvx hotato check --demo       # the bundled call, same flow
```

Runs offline end to end. With `--onset` and `--expect`, exit codes follow the
verdict: `0` all pass, `1` a regression, `2`
usage/IO error or a not-scorable recording -- meaning it lacks a moment to
measure (the caller channel is silent, or the agent wasn't talking when
the caller started), reported plainly instead of a verdict.

**To send a call to engineering: `hotato check call.wav --handoff` (no audio).
To listen yourself: `hotato check call.wav`.** The local view
(`hotato-output/local/listen-<id>.html`) carries a short clip of the scored audio (2 MB
in all at most) as a base64 data URI, so hearing the moment next to its
timeline works offline. `--no-audio` leaves the clips out. Sharing, mailing,
or posting the report shares parts of the raw recording -- treat it with the
same care.

**Do not zip `hotato-output/`.** Send only the scanned handoff HTML and
JSON. `local/` holds pin locators and listening reports. The folder can
also contain older exports, downloads and explicit audio reports. A
handoff still contains fingerprints and possibly a call id (`--no-call-id`
removes that id); it is not anonymous.

## The visual report

One self-contained file -- inline CSS, inline SVG, zero external requests
-- that opens by double-click and survives being mailed around.

```bash
uvx hotato check call.wav --out report.html
uvx hotato check call.wav --format md --out report.md
```

A report written with `--out` carries the timelines and numbers, not the
audio, unless you request `--include-audio` (the file name then says
`contains-audio`). The exit code comes from `--fail-on` only. The older
scored-moment report is `--score-yield` (default `yield`; a failed score exits 1).

Per event it draws a to-scale caller/agent activity timeline from the
frame data -- overlap shaded, caller-onset and yield markers, measured
talk-over seconds, expected vs. measured, and a PASS or FAIL chip.

Three or more event cards add an analytics rollup, computed from the same
measurements:

| Chart | Shows |
|---|---|
| Time-to-yield distribution | One dot per measured yield, with mean, median, and p90 (definitions in `METHODOLOGY.md`) |
| Talk-over histogram | Per-event seconds, bucketed on a fixed grid |
| Failure clustering by fix class | Failures grouped by the setting each one points at, so five failures read as one config change |

Every timeline carries a collapsible **frame inspector**: the full frame
dump behind that event as a table (`t_sec`, per-channel dBFS, active
flags, thresholds) -- any pixel on the page can be re-derived by hand.
Every threshold the run used sits in one collapsed "Thresholds used" panel
at the end, so the numbers stay reproducible without a parameter table
above every render.

### Voice-trace context with `--trace`

Pass `--trace voice_trace.jsonl` (a `hotato.voice_trace.v1` file) to attach
a voice trace as **context** next to the timing. A raw OTel export becomes
one with `hotato.trace.ingest_otel` (see
[latency-waterfall.md](latency-waterfall.md)):

```bash
hotato check call.wav --trace voice_trace.jsonl
```

The local view shows trace timings and may show tool names. Handoff and
`--out` copies without audio omit trace context and free-form live config
values: those can contain private text. Library callers supplying `trace=`
to the scored report builders must review their own output before sharing.

### Reliability in the scorecard (pass@1 / pass@k / pass^k)

When a report carries an `assert.v1` envelope with dimension-tagged
results, the "Deterministic" shelf renders as a per-dimension
**scorecard** (outcome / policy / conversation / speech / reliability).
**Reliability** is pass^k's home (definitions: [`SIMULATE.md`](SIMULATE.md)),
rendering the repetition data you thread in:

```python
from hotato import report, simulate

summary = simulate.run_matrix(scenario, conversation_test=ct)   # a matrix aggregate
html, _ = report.build_report_html(stereo="call.wav",
                                   assertions=env, reliability=summary)
```

`reliability=` accepts a `simulate.run_matrix` summary, a bare
`simulate.reliability()` dict, or a `{"aggregate": <reliability dict>, "origin":
...}` wrapper. The dimension shows each number labeled, tabular mono:
**pass@1**, **pass@k**, **pass^k**, `n`, `k`, `passes`, a **Wilson 95% CI**
on pass@1, a **per-variation-cell** breakdown when the summary carries
one, and a **SIMULATOR_INVALID** bucket for broken fixtures, excluded
from `n`. pass^k keeps its own number in its own lane: the schema carries no
`overall_score` field to blend it into. Runs from simulation are labeled
**origin=simulated**, scoped apart from production reliability.

From a single run the dimension prints "not measured: no
repeated runs in this report", and the page stays byte-identical to one
built without the parameter.

### Regression deltas against a saved run

Save an envelope, then compare a later run against it:

```bash
hotato check call.wav --onset 3 --expect yield --format json > base.json
hotato check call.wav --onset 3 --expect yield --format json > head.json
hotato prove --tolerances tolerances.yaml --before base.json --after head.json
```

`prove --tolerances` prints the talk-over and time-to-yield change per
dimension and exits `1` when one grew past its tolerance (the tolerance file
is in [CI.md](CI.md)). `scripts/pr_comment.py --base base.json head.json`
renders the same comparison as the CI comment.

### PDF

The page ships print CSS: print it from any browser and the interactive
parts collapse into a clean paper layout -- print-to-PDF is the PDF
export.

### The footer line

Every HTML report hotato writes (check, scan, prove, pin and the rest) ends with one small line, "made with
hotato", linking to hotato.dev. It is a plain link: no image, no script, and
opening the report still makes no request. Leave it off with
`HOTATO_NO_ATTRIBUTION=1` in the environment, or
`hotato --no-attribution <command>` for one run. Terminal output never
carries it. The Failure Record keeps its own footer, which has no link.

## CSV export: research-grade CSVs

`hotato check call.wav --format csv --out research/` scores one moment
(default `yield`), not the whole-call incident list,
and writes three files into a directory:

```bash
uvx hotato check call.wav --format csv --out research/
```

| File | Contents |
|---|---|
| `events.csv` | One row per scored event, every measured signal plus verdict |
| `frames.csv` | One row per VAD frame, the evidence behind every number |
| `envelope.json` | The standard machine envelope, unchanged |

With `--fail-on critical` or `--fail-on warning` the exit code comes from the
whole call, except that it is 2 when the one moment in the CSV cannot be judged,
for example because the agent was silent then. Without `--format csv` that moment
does not count. `events.csv` gives the number of incidents in the whole call in
a comment line. `envelope.json` holds the findings under `whole_call`, and its
`process_exit_code` is the exit code of the command.

Column meanings live in comment lines at the top of each CSV, so the
files are self-describing in a notebook or stats package months later. An
empty cell means "not derivable", distinct from a zero. Incomplete runs append
a `scorable` column. When false, ignore `passed`; `reasons` says why.
See [the envelope versions](API.md#the-envelope). Stdlib only,
offline.

The export also prints mean/median/p90/p95 response gap pooled across the
exported events, and accepts `--max-response-gap SECONDS` as a
latency SLA gate (exit `1` when pooled p95 exceeds the bound).
A plain export with no `--max-response-gap` writes a byte-identical
`envelope.json` -- pooled numbers and the gate live only in the printed
summary and returned manifest, never in the CSVs or envelope file.
