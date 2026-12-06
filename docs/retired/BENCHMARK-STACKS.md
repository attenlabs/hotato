> Retired: this page documents a command that goes in the next release. See [RETIRED.md](../RETIRED.md).

# Benchmarking voice stacks with hotato

`hotato benchmark` runs one fixed scenario battery through your configured
voice stack, scoring every stack against the same scenarios, labels, and
thresholds -- so result files line up directly, stack against stack.

Every number comes from the recordings you capture, scored the same way
for every stack -- a benchmark result describes your setup, on the day you
captured it.

## 1. Pick the scenario set

The bundled 8-scenario barge-in battery is the default. Any scenarios
directory works the same way, including the larger tiered suites:

```
corpus/suites/gold/scenarios
corpus/suites/silver/scenarios
```

Each scenario JSON carries the caller transcript, the caller onset timing,
and the pass thresholds; the corpus suites also ship each scenario's
caller stimulus as `audio/<id>.caller.wav`.

## 2. Capture the battery through your stack

For every scenario, drive the caller side through your stack and record
the call dual-channel (caller on channel 0, agent on channel 1):

- Corpus suites: play the shipped `<id>.caller.wav` stimulus into your
  stack. For the bundled battery, reproduce the caller side from each
  scenario's transcript and `caller_onset_sec`.
- `hotato setup --stack livekit` or `--stack pipecat` prints the exact
  dual-channel recording scaffold for your infra.
- `hotato scan --from vapi --call-id <id>` or
  `hotato scan --from twilio --recording-sid RE...` pulls the finished
  dual-channel recording for you.

Name each recording by its scenario id, one directory per stack:

```
captures/livekit/01-hard-interruption.wav
captures/livekit/02-backchannel-mhm.wav
...
captures/vapi/01-hard-interruption.wav
```

## 3. Run the benchmark

```bash
hotato benchmark --stack livekit --recordings captures/livekit --out livekit.json
hotato benchmark --stack vapi    --recordings captures/vapi    --out vapi.json
```

Each result JSON records the stack, the scenario set, every measured
signal (the same events `hotato run` produces), the exact scoring
thresholds, and a provenance block: who ran it, on which files, with each
file's mtime. The timestamp comes from the input files, not the wall
clock, so the same inputs reproduce the same result.

Scenarios without a matching recording land under `not_captured`, kept out
of both the scoring and the failure count. Exit code is 0 when the run
completes; add `--fail-on-regression` to exit 1 when a scored event fails
its thresholds.

## 4. Compare stacks

```bash
hotato benchmark compare livekit.json vapi.json
```

Side by side, per scenario: yielded, talk-over seconds, and time-to-yield
seconds for each input, with signed deltas against the first file, plus
summary medians. When the files cover different scenario sets, only the
intersection is compared; the rest is listed as skipped, with the files
each was missing from.

## What the numbers are

Reproducible timing measurements of the recordings you provided, scored by
the same engine as `hotato run`, with every threshold exposed in the
result. They show how your configuration of a stack handled the battery
you captured.
