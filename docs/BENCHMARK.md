# Benchmark methodology

`hotato` ships a reproducible measurement-error harness,
`src/hotato/benchmark.py`. Given labelled dual-channel recordings, it
reports how far the scorer's measured event times land from the rendered
or hand-labelled ground truth, and how its yield/hold decisions line up
with the human labels. That is the whole output.

```bash
PYTHONPATH=src python3 -m hotato.benchmark
```

This runs on every synthetic fixture in the checkout (the bundled battery,
the `examples/` reference set, and the deliberately-bad `funnel-demo` set),
prints a markdown table, and writes `benchmark-report/measurement-error.json`
and `benchmark-report/measurement-error.md`.

A command on this page that starts with `PYTHONPATH=src` runs the code in the
checkout. To measure a release
instead, clone its tag and let `uvx` run the package from PyPI:

```bash
git clone --depth 1 --branch v2.12.1 https://github.com/attenlabs/hotato && cd hotato
uvx --from hotato==2.12.1 python -m hotato.benchmark
```

The harness is a standalone measurement tool you run against fixtures; the
`hotato` CLI scores a single call or the battery.

**Scope.** This benchmark measures the timing signals: per-signal
measurement error against rendered or hand-labelled ground truth, and the
yield/hold decision. Say-do verification is scored on its own deterministic
lane, evaluated against recorded trace spans; its methodology is the
"Say-do verification methodology" section of
[`METHODOLOGY.md`](../METHODOLOGY.md), with
`examples/reference-agent` as the runnable
worked example.

---

## Publish and check a portable timing run

From the source root, with Python 3 and no network or optional packages.
Use a fresh output directory each time. These modes generate their own
**synthetic** probes, independent of the frozen default battery. These are
actual outputs here (Hotato 2.12.1, Python 3.12.3, Linux x86_64).

```console
$ PYTHONPATH=src python3 -m hotato.benchmark --publish --out ../round33-clean
synthetic hotato
step median_ms(onset/yield/gap) missing no_ref refused CY/MY/FY/CH
clean 0/10/0 0/0/0 0/1/1 0 1/0/0/1
$ PYTHONPATH=src python3 -m hotato.benchmark --sweep --out ../round33-sweep
synthetic hotato
step median_ms(onset/yield/gap) missing no_ref refused CY/MY/FY/CH
clean 0/10/0 0/0/0 0/1/1 0 1/0/0/1
snr_db_30 20/30/20 0/0/0 0/1/1 0 1/0/0/1
snr_db_20 15/20/20 0/0/0 0/1/1 0 1/0/0/1
snr_db_15 500/-/- 0/1/1 0/1/1 0 0/1/0/1
snr_db_10 500/-/- 0/1/1 0/1/1 0 0/1/0/1
snr_db_0 500/-/- 0/1/1 0/1/1 0 0/1/0/1
leak_db_-60 0/10/0 0/0/0 0/1/1 0 1/0/0/1
leak_db_-35 400/420/- 0/0/1 0/1/1 0 1/0/0/1
leak_db_-15 410/-/- 0/1/1 0/1/1 0 0/1/0/1
caller_db_-20 30/10/0 0/0/0 0/1/1 0 1/0/0/1
caller_db_-35 90/10/1050 0/0/0 0/1/1 0 1/0/0/1
caller_db_-50 -/-/- 2/1/1 0/1/1 0 0/1/0/1
phone_hz_8000 10/20/0 0/0/0 0/1/1 0 1/0/0/1
pause_ms_100 0/10/0 0/0/0 0/1/1 0 1/0/0/1
pause_ms_250 0/10/0 0/0/0 0/1/1 0 1/0/0/1
pause_ms_400 0/10/750 0/0/0 0/1/1 0 1/0/0/1
$ PYTHONPATH=src python3 -m hotato.benchmark --verify ../round33-sweep/result.json --quiet
1139 same, 0 different
```

**Read each line:** median absolute errors in ms, then counts in the same
onset/yield/gap order. `missing` means a reference without a measurement
(including refusals); `no_ref` means no reference, as for yield and gap on
the hold. `-` means no comparable pair, never zero error. Refused recordings
stay in the rows but not in CY/MY/FY/CH (correct yield, missed yield, false
yield, correct hold). The benchmark uses the ungated energy scorer, not
`check --snr-gate-db`; a missing onset is not itself a refusal. See
`result.json` for every row, n, mean, minimum and maximum as well as medians.

Each step pairs one interruption (caller 0.50 to 1.70 s; agent stops at 0.75 s
and resumes at 2.00 s) and one hold (caller 0.50 to 0.75 s; agent continues).
`simulate_voices.speech_shaped` supplies wordless harmonics at 16 kHz,
seeds 33/34. Each change starts from clean: add independent white noise
(seeds 133/134, active RMS to noise RMS per channel before PCM conversion),
mix the other original channel into each at the stated dB gain, attenuate
only the caller, or band-limit both to 300-3400 Hz, resample to 8 kHz and
round-trip G.711 μ-law. Pause steps silence the caller from 0.95 s for the
stated duration **inside** the same turn, retaining the last offset; the
short hold is an unchanged control.

**Limits:** at 15 dB and below here the yield disappears. At −35 dB leakage
the decision alone hides 420 ms yield error. At −35 dB caller gain the gap
error reaches 1050 ms; a 400 ms internal pause gives 750 ms gap error.
These sparse, paired synthetic probes show failure examples, not precise
thresholds, independent samples, interactions, speech understanding, real
call performance or a product comparison.

**Share the whole directory.** `result.json` contains a manifest with SHA-256
of every file under adjacent `inputs/` (including raw WAVs and JSON labels),
versions, platform, seeds and scoring settings. Verification checks those
bytes first, then re-scores them without rendering. Omit `--quiet` to see
`same` or `different` for each value. Exit 0 means all match, 1 means values
changed (including environment metadata), 2 means malformed data or missing,
extra or changed inputs. Hashes check consistency, not publisher identity.
The same version and environment should give identical bytes; do not expect
identical renders across all math libraries. To publish your own labels and
recordings, add `--publish` to the `--scenarios` command below. **This copies
raw data** under `<id>.json` and `<id>.wav`; share only with permission.
All labelled inputs must exist. Use unique simple IDs and `expected.yield`.

### Importing measurements

Run the outside detector on the `inputs/*.wav` files. Pass `--events FILE`
with the same `--publish` or `--sweep` command and a new `--out`. Check the
WAV and label hashes against the first bundle. Example for the clean pair:

```bash
PYTHONPATH=src python3 -m hotato.benchmark --publish --out ../round33-example \
  --events examples/benchmark-events.example.json
```

[This file](../examples/benchmark-events.example.json) is **made up**, not
a product result. JSON has exactly `source` (nonempty description) and
`events` (object keyed by every recording ID exactly once). A value is
`null` for refusal, or an object with exactly these four fields:

- `onset_sec`: detected caller start from recording start, without a hint.
- `time_to_yield_sec`: elapsed time from **labelled** onset to agent stop.
- `response_gap_sec`: elapsed time from caller end to agent restart.
- `did_yield`: JSON boolean; a hold requires a null yield time.

Times are finite nonnegative seconds no longer than the clip, or `null` if missing. Invalid data
exits 2. The same reference, error and confusion code scores these values.
Verification hashes the copied `events.external` JSON and replays the
comparison, not the outside detector. It cannot attest how events were obtained.

---

## What it measures

For every `(recording, label)` pair it reports two things.

### 1. Per-signal measurement error, in milliseconds

For each timing signal it computes `|measured - rendered|` in ms, where
`rendered` is either the exact value the fixture was rendered from (its
`reference_render` block) or a contributor's hand label:

- **caller onset**
  - Measured: onset the VAD detects (the scorer is given no onset label).
  - Rendered: start of the first caller segment.
- **time to yield**
  - Measured: seconds from caller onset to the agent going quiet.
  - Rendered: the agent's in-progress turn end minus the caller onset.
- **response gap**
  - Measured: endpointing dead-air from the caller's turn end to the
    agent's next onset.
  - Rendered: the fixture's rendered response gap.

Errors are reported as a distribution: median, mean, worst case, best case,
and n. A signal scores only where a reference exists and the scorer
produced a value; missing either yields a `-`. (The echo-of-agent fixture
has no independent caller speech, so its onset/yield error is a gap by
construction.)

Onset is measured in **detect mode** (the scorer gets no onset hint), so it
tests the onset detector directly. Yield, talk-over, response gap, and
`did_yield` are measured in **label mode** (the scorer is given the human
`caller_onset_sec`, as the shipped battery runs) -- those are the numbers a
user sees.

### 2. A `did_yield` confusion matrix

Against the `should_yield` / `should_not_yield` label (each scenario's
`expected.yield`), it reports the four cells:

|  | measured **did_yield** | measured **held floor** |
|---|---|---|
| **should_yield** | correct yield | **missed yield** |
| **should_not_yield** | **false yield** | correct hold |

The two off-diagonal cells -- missed yields and false yields -- are the
failures an operator feels, so the report surfaces them directly.

An agent that paused for under 0.70 s and went on once the caller was done counts
as having held the floor. Its row in `measurement-error.json` then has a `pause`
block with the times. See `METHODOLOGY.md`, Step 5b.

---

## Why milliseconds and a matrix

The report pairs a per-signal error distribution with a four-cell confusion
matrix and keeps the cells separate: a missed yield and a false yield are
different failures with different fixes, so averaging them into one number
would hide which one you have. `docs/CORPUS-GOVERNANCE.md` ("Validity
metrics") enforces the same rule for corpora; the benchmark applies it to
the tooling itself.

The reported error is what the default shipped config measures, so it is
the number you get. On the original synthetic fixtures the onset and gap error is
one frame hop, and since 1.20.0 the yield error is 0.000 ms: runs end at
their last frame of measured energy (`VADParams.trim_tail_to_raw`), so a
turn-end signal no longer carries the hangover it used to be offset by.
Before 1.20.0 the yield error equalled the exposed VAD hangover exactly.

Onset error still carries the hangover, which is a real effect and not a
rounding one: the hangover can bridge a blip before the caller's onset into
a run long enough to pass `onset_min_run_sec`, moving the detected onset
earlier. On the AMI corpus one fixture carries a 1.43 s onset error at the
default hangover and 0.03 s at zero for exactly that reason. Both the
hangover and the hop are documented `ScoreConfig` parameters.

The test suite asserts one-sided tolerances on these errors, so it bounds
them; it does not pin which knob drives them.

The scorer reads speech energy over time, so that is what the harness
reports: timing and decisions.

---

## Quantization: every reported time has a resolution floor

Every timing signal the scorer reports is quantized to the frame hop
(`ScoreConfig.hop_ms`, default `10.0` ms) plus, for yield/talk-over, the VAD
hangover (`caller_vad.hangover_sec` / `agent_vad.hangover_sec`, default
`0.15` s): the measured value can land up to one hop off the true event,
purely from where that event falls inside a 10 ms frame, before hangover is
even counted. This sub-frame-phase rounding is deterministic -- the same
one-hop collapse the section above already pins down (hangover zero ->
every signal within one hop of ground truth).

Against a label placed at the raw end of speech energy, the measured end of
an overlap or yield sits late by at most one hop, and the measured start
sits early by at most one frame (0.02 s at defaults). The bias is
deterministic and one sided. Before 1.20.0 the end bias was `hangover_sec`
plus one hop (0.16 s at defaults), because a run stayed marked active for
`hangover_sec` after its energy stopped; runs now end at their last frame
of measured energy, which removes that term at every hangover setting
rather than only at zero. Bridging between words is unchanged, so an
utterance still does not fragment at intra word dips.

Measured case, recorded before 1.20.0: a two channel recording of two human
speakers with a hand labeled 0.420 s overlap at the raw speech edges
measured `talk_over_sec = 0.590` at defaults and `0.420` at hangover zero,
the old bound holding exactly (end +0.155 s, start -0.005 s). That
recording is not bundled, so the figure stands as the historical record
rather than as something you can re-run here. The equivalent case rebuilt
synthetically -- agent 0.50-2.00 s, caller 1.58-3.00 s, 0.420 s of raw
overlap -- measures 0.570 at the old defaults and 0.420 both at hangover
zero and at the current defaults.

The consequence for a `--max-time-to-yield` (or any) policy bound: a
physically identical yield event, shifted by a few milliseconds of
sub-frame phase with nothing else changed, can cross an exact bound purely
from quantization. Reproduced case: a 250 ms yield event against a 400 ms
bound flips PASS/FAIL as the event's sub-frame phase sweeps through 3, 6,
12, and 16 ms offsets, the underlying event unchanged -- the measured value
moves by exactly one hop (10 ms) at each transition, no further. Phase
alone can flip a bound set within one hop of the true value either way, on
that recording.

**Read policy bounds accordingly: a margin under one hop (10 ms default)
from the true value sits inside the scorer's quantization noise.** `hotato`
surfaces that margin plainly (see [`docs/FIX-PLANS.md`](retired/FIX-PLANS.md)'s no-single-threshold
rule, extended here to quantization); set bounds at least one hop from any
value you need to hold.

---

## Noise floor and the verdict cliff

Below a measurable per-channel SNR the verdict flips rather than degrades.
The mechanism is one line of the energy VAD: the speech threshold is capped
at the channel's loudest frame minus `dyn_margin_db` (22 dB), so once the
noise floor climbs inside that margin every frame reads active, agent
activity never ends, and a correct yield scores as a false 3.0 s talk-over.

Measured on the reference fixture (`01-hard-interruption`, seeded noise
added to both channels): with uniform noise the yield verdict flips between
19 and 18 dB per-channel SNR; with babble-shaped noise, between 21 and
20 dB. The hardest shipped pass tier (the gold noise family) bottoms out at
a 23.8 dB noise floor, about 5 dB above the cliff.

The opt-in scorability gate covers the band below: `hotato check WAV --onset T
--snr-gate-db` (bare flag = 22.0, which equals `dyn_margin_db`, the
geometric constant of the cliff, not a tuned number) estimates each
channel's stationary SNR deterministically and refuses to score
(not-scorable, exit 2, reason `low-snr`) when either estimate falls below
the floor, instead of emitting the false talk-over. A gated run carries the
per-channel `snr_estimate` block on the event.

The estimate certifies a stationary noise floor. Strongly non-stationary
noise (babble) can flip a verdict while estimating above the floor: the
babble flip sits 2 dB above the uniform flip on the curve above. Read a
gated pass as "the stationary floor clears the margin", and treat heavy
competing speech as its own capture problem.

---

## Reproducing the original battery

This older command needs the full fixture checkout, including the example
renderer and audio. For a source tree without them use `--publish` above.

```bash
# render the synthetic fixtures deterministically (sha256-seeded; byte-identical
# for a fixed hotato version -- verified in CI on Linux x86_64, Python 3.10,
# 3.11, and 3.12 -- see .github/workflows/tests.yml), then run the harness over them
python3 examples/render_examples.py
PYTHONPATH=src python3 -m hotato.benchmark
```

The report carries no wall-clock timestamp, and the render is
deterministic, so two runs on the same code produce byte-identical
artifacts. The JSON carries a `config` snapshot of every threshold behind
the numbers, so a reader can re-derive any value. `tests/test_benchmark.py`
pins all of it: the harness runs, the confusion matrix matches known
rendered behaviour, and every ms-error sits within its known,
config-derived tolerance.

The synthetic fixtures are a floor: deterministic rendered audio with exact
known timings, showing the scorer behaves as specified and guarding
against regressions. See `examples/README.md` and `docs/CORPUS-GOVERNANCE.md`.

---

## Extending to your own recordings (bring your own labelled data)

The synthetic floor shows the scorer does what the spec says. A labelled
recording from a live phone line shows what it measures under production
conditions. The harness runs on your own labelled data with no code
change:

```bash
PYTHONPATH=src python3 -m hotato.benchmark \
  --scenarios path/to/your/scenarios \
  --audio     path/to/your/audio \
  --name      my-corpus \
  --out       my-benchmark-report
```

- `--scenarios` is a directory of scenario JSON labels, same shape as
  `src/hotato/data/scenarios/*.json`. Each needs an `id`, an `expected.yield`
  label, and whatever reference timings you can defend: a `reference_render`
  with segment timings (as the synthetic fixtures carry), or at minimum a
  hand-labelled `caller_onset_sec` plus the true event times to score error
  against. Supply a reference only where you have ground truth -- the
  harness reports error for those signals and leaves the rest blank.
- `--audio` is a directory of dual-channel `<id>.example.wav` recordings (caller on
  channel 0, agent on channel 1). Record two physically separated channels whenever
  you can: that is what makes overlap ground-truthable.

When `--scenarios` is given, only that set is scored -- a clean report for
your corpus alone.

The path to a number from your own recordings is manual and consented:
bring your own labelled audio, governed by `docs/CORPUS-GOVERNANCE.md`
(consent, PII, data-handling) and the pipeline in `corpus/` (a labelling
schema and a validator). Synthetic fixtures keep their synthetic label.

To go past the 13 hand-curated AMI clips in `corpus/real/`,
`corpus/expand/fetch_and_label.py` downloads more AMI meetings into a cache
outside git, mines floor-takes and backchannels from the word alignments with
the same rules, and writes labels this harness reads
(`--benchmark` runs it). Those labels are auto-mined and marked
`"review": "unreviewed"`, and they are reported as their own set, never pooled
into the curated figure. A first one-meeting build (IS1001a, 9 clips) gave
caller-onset errors of 0.12 to 3.0 s, not tens of milliseconds: on most clips
the floor holder's voice bleeds onto the quiet caller headset and the energy
detector fires at the start of the clip. The hand review that kept 13 of 17
candidates for `corpus/real/` screened that out; an unreviewed set needs the
same pass before its onset numbers mean anything. See `corpus/expand/README.md`.
