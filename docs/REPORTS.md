# Reports: check and CSV export

Two surfaces, one scorer: reproducible timing measurements read from the
envelope a scoring run emits, with the method exposed at every layer.

## `hotato check`: the 5-minute path

One command: pass a recording and it scores that; pass `--demo` and it
scores the call bundled in the install. Either way it writes a
self-contained HTML report and opens it in your browser -- on a headless
box, it prints the path instead.

```bash
uvx hotato check call.wav     # score your call, open the report
uvx hotato check --demo       # the bundled call, same flow
```

Runs offline end to end. With `--onset` and `--expect`, exit codes follow the
verdict: `0` all pass, `1` a regression (`--no-fail` forces `0`), `2`
usage/IO error or a not-scorable recording -- meaning it lacks a moment to
measure (the caller channel is silent, or the agent wasn't talking when
the caller started), reported plainly instead of a verdict.

**Your own recording gets its audio embedded in the report by default.**
Scoring a call writes the scored audio into the HTML file as a base64
data URI, so hearing the moment next to its timeline works offline (the
bundled demo call stays unembedded). Sharing, mailing, or posting the resulting `report.html`
shares the raw recording -- treat it with the same care.

## The visual report

One self-contained file -- inline CSS, inline SVG, zero external requests
-- that opens by double-click and survives being mailed around.

```bash
uvx hotato check call.wav --out report.html
uvx hotato check call.wav --format md --out report.md
uvx hotato check call.wav --embed-audio --out report.html  # opt-in: embed the audio too
```

`--embed-audio` embeds the exact scored audio (base64, under a size cap)
so the report is a fully self-contained, hearable artifact. Same caution:
a report built with `--embed-audio` (or `hotato check` on your own
recording, which sets it by default) carries the call audio inside the
HTML -- give it the same care as the raw recording before posting it
publicly or attaching it to a public issue/PR.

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

Pass `--trace voice_trace.jsonl` (written by `hotato trace ingest`;
format: [`TRACE.md`](TRACE.md)) to attach a voice trace as **context**
next to the timing:

```bash
hotato trace ingest --otel spans.otel.jsonl --out voice_trace.jsonl
hotato check call.wav --trace voice_trace.jsonl --out report.html
```

The report gains one collapsed "Trace (context, not a score)" section:
the trace's discrete voice-pipeline events -- TTS cancel/stop, ASR
partials, tool calls -- as a mono span table. It stays scoped to context:
`did_yield`, `talk_over_sec`, `seconds_to_yield`, and the PASS/FAIL
verdict come from the scorer alone; the trace folds into the envelope as
an additive `trace_context` key. The trace changes nothing else: leave
`--trace` off and the report renders byte-identical. Redaction carries
through: a span ingested without `--include-text` shows `[redacted]`
instead of its text, so a shared report carries only what the trace
already chose to keep. Same `trace=` parameter on `build_report_html` /
`build_report_md`.

### Reliability in the scorecard (pass@1 / pass@k / pass^k)

When a report carries an `assert.v1` envelope with dimension-tagged
results, the "Deterministic" shelf renders as a per-dimension
**scorecard** (outcome / policy / conversation / speech / reliability).
**Reliability** is pass^k's home (definitions: [`SIMULATE.md`](retired/SIMULATE.md)),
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

`hotato test run --repetitions N` (`N > 1`) computes this aggregate over
the N deterministic runs and threads it into `report.{html,md}`
automatically. From a single run the dimension prints "not measured: no
repeated runs in this report", and the page stays byte-identical to one
built without the parameter.

### Regression deltas with `--base`

Save an envelope, then compare a later run against it:

```bash
hotato check call.wav --onset 3 --expect yield --format json > base.json
hotato check call.wav --onset 3 --expect yield --base base.json --out report.html
```

The report renders per-scenario talk-over and time-to-yield deltas, worse
and better marks clearly flagged. The same `--base` flag drives
`scripts/pr_comment.py`'s CI comment (`docs/CI.md`).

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

`hotato check --format csv` scores a recording exactly like a plain check,
and writes three files into a directory:

```bash
uvx hotato check call.wav --format csv --out research/
```

| File | Contents |
|---|---|
| `events.csv` | One row per scored event, every measured signal plus verdict |
| `frames.csv` | One row per VAD frame, the evidence behind every number |
| `envelope.json` | The standard machine envelope, unchanged |

Column meanings live in comment lines at the top of each CSV, so the
files are self-describing in a notebook or stats package months later. An
empty cell means "not derivable", distinct from a zero. Stdlib only,
offline.

The export also prints mean/median/p90/p95 response gap pooled across the
exported events, and accepts `--max-response-gap SECONDS` as a
latency SLA gate (exit `1` when pooled p95 exceeds the bound).
A plain export with no `--max-response-gap` writes a byte-identical
`envelope.json` -- pooled numbers and the gate live only in the printed
summary and returned manifest, never in the CSVs or envelope file.
