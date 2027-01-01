# From a bad call to a CI gate

Turn one bad call into a permanent, offline regression test. Four steps,
audio included, all local.

## Start from your own provider call

Have a call id instead of a WAV? Pull and rank the moments, then label the
one that is wrong:

```bash
hotato check --rank --stack vapi --call-id <id>
hotato pin --promote .hotato/investigate-state.json#<n> --expect yield --reviewer you --out contracts
```

`check --rank --all --top 0` lists every candidate. An eligible barge-in
or talk-over row carries the exact label command; a dead-air or slow-reply
row says `not pinnable` (a yield/hold test measures what the agent does when
the caller cuts in, so it would test a different moment), so pick the
number of a barge-in or talk-over row. `pin` writes a contract bundle (signed only with a key and human review) to
`contracts/<contract-id>.hotato/`. **The contract contains call audio.**
Only commit it if approved for this repository. CI gates on
`hotato prove --contracts contracts/`, which exits non-zero when a contract
regresses.

## The label comes from you

Yield means the agent should stop for the caller. Hold means it should keep
talking through a backchannel, noise, or acknowledgement. Hotato measures
whether the timing matched your label.

`"mhm"` and `"stop"` can carry identical speech energy -- no timing
measurement tells them apart. So Hotato measures the one thing timing can
settle: did the agent do what your label says, and how fast.

The main scorer needs separated tracks: one two-channel WAV, or two aligned
mono WAVs, enough to attribute talk-over reliably.

## Step 1: turn the moment into a fixture

Say the agent talked over a caller at 42.18 seconds. Label it:

```bash
hotato pin --stereo bad-call.wav \
    --id refund-interruption-001 \
    --onset 42.18 --expect yield \
    --max-talk-over 0.6 --max-time-to-yield 1.0 \
    --out tests/hotato
```

Writes the contract bundle `tests/hotato/refund-interruption-001.hotato/`:
the labeled moment with provenance and a two-channel audio clip, scored on
creation. An unjudgeable input is refused with the reason, exit code 2.

Don't know the onset? List the candidates first:

```bash
hotato scan --stereo bad-call.wav
```

`scan` reports timing facts only -- overlap, an agent starting over caller
speech, long gaps, dead air, or suspected TTS echo. You pick the moment and
supply the label.

## Step 2: run it

```bash
hotato prove --contracts tests/hotato
```

The bad take fails, by design: that's the regression you're pinning. Exit
codes are the contract: 0 all pass, 1 a regression, 2 unusable input.

## Step 3: fix your agent, then compare

Change the setting, re-capture the same scenario, and score the new take at
the same moment with the same label:

```bash
hotato check new-take.wav --onset 42.18 --expect yield \
    --max-talk-over 0.6 --max-time-to-yield 1.0
```

```
  1/1 events pass  (failed=0)
  [PASS] new-take.wav: did_yield=True seconds_to_yield=0.42s talk_over=0.42s
  exit_code=0
```

The bad take failed at this moment in step 2; the new take passes. Moment
shifted between takes? Use the new take's own onset. `--out report.html`
writes a shareable HTML report. An unjudgeable take renders NOT SCORABLE and
exits 2.

## Step 4: gate CI on it

```yaml
# .github/workflows/turn-taking.yml
name: turn-taking
on: [pull_request]
jobs:
  hotato:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with: { python-version: "3.12" }
      - run: pip install hotato
      - run: hotato prove --contracts tests/hotato
```

`hotato prove` exits 1 on a regression, failing the job, and also when any
contract cannot be scored; it exits 2 on an empty `tests/hotato` directory.
Both read red -- a proof of nothing is refused. Already running pytest? See [PYTEST.md](PYTEST.md). The
richer PR check with a sticky results comment is in [CI.md](CI.md).

## Use Hotato when

- You have (or can capture) separated caller/agent audio.
- You can point at a moment and label it: yield or hold.
- You want a local, deterministic CI regression test on turn-taking timing.

## What Hotato measures

Turn-taking timing from separated audio tracks: talk-over, response gaps,
and yield/hold timing against your label. Not transcript wording, call
outcome, sentiment, compliance, or tool-call behavior. Not live, in-call
decisions either -- Hotato scores recordings after the fact. And `hotato
scan` surfaces candidates only; every verdict still needs your yield or
hold label.
