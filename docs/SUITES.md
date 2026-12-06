# Corpus suites: tiered, deterministic, explicit about what they prove

`corpus/suites/` ships four labelled scenario suites (112 scenarios), each
synthetic shaped noise rendered deterministically from its own labelled
timings (seed `sha256(scenario_id)`), the ground truth. Synthetic audio is
the floor: these suites prove the scorer runs end to end and catch
regressions; validity on your system comes from your own labelled calls
([`docs/SUBMITTING.md`](SUBMITTING.md)).

## The four suites

| Suite | Scenarios | Conditions | Expected verdict |
| --- | --- | --- | --- |
| `silver` | 40 | clean, 16 kHz, default noise floor | pass |
| `silver-defects` | 16 | clean conditions, deliberate defect renders | fail |
| `gold` | 40 | hard conditions: noise floors, 8 kHz, gain extremes, echo, edge timings, endurance | pass |
| `gold-defects` | 16 | hard-condition defect renders, plus two labelled capture-defect cases | fail |

Scenario families: hard interruptions (onset, speed, duration, resume),
backchannels, short acknowledgements like "mhm" the agent should talk
through (position, density, repeats, length), double-talk, one-word
interruptions, stutter onsets, multi-turn exchanges, resume-then-reinterrupt,
and latency prompts.
`corpus/suites/manifest.json` is the machine-readable inventory: per suite,
family and category breakdown, sample rates, and expected verdict.

## Defect suites fail by design

Every `silver-defects` / `gold-defects` scenario is rendered to fail on its
labelled axis: an agent that keeps talking through a true interruption,
stops for a backchannel, or misses its latency budget. A defect suite that
fails is the scorer catching what it claims to; one that passes
would be a bug: the negative control the positive suites need to mean
anything.

## Run a suite

From a source checkout, `hotato bench run` scores one suite end to end and
writes the result (pass counts, per-signal ms-error distributions,
confusion cells); it measures and exits `0`:

```bash
hotato bench run --suite gold --out bench-gold.json
```

The same directories plug into `pytest --hotato-suite
--hotato-suite-scenarios ... --hotato-suite-audio ...` for the session gate
([`docs/PYTEST.md`](PYTEST.md)).

## Deterministic builder

The suites are generator-built end to end, and the generator is the proof:

```bash
python3 corpus/suites/build_suites.py           # rebuild in place
python3 corpus/suites/build_suites.py --check   # regenerate to a temp dir, byte-compare
```

`--check` regenerating byte-identical output is the reproducibility
guarantee: the audio on disk exactly matches its labelled timings,
deterministic for a fixed hotato version (byte-identical re-runs verified
in CI on Linux x86_64, Python 3.10, 3.11, 3.12; see
`.github/workflows/tests.yml`, job `pytest`) -- usable as a CI drift
gate.

## Additive scenario classes

`corpus/classes/` ships four deterministic classes on top of the suites
above, built the same way (synthetic shaped noise, seed
`sha256(scenario_id)`, `--check` byte-compares a rebuild):

- `mid-utterance-pause`: a multi-second thinking gap mid-turn, distinct
  from a true turn end.
- `backchannel-multilingual`: short non-English acknowledgement tokens;
  Hotato's energy-based VAD treats them like English ones.
- `noise-hold`: sustained background presence, distinct from a brief
  backchannel, the agent should hold through.
- `telephony-degraded`: an existing gold scenario re-rendered through
  G.711 mu-law plus a fixed packet-loss schedule, proving the verdict
  stable across codec degradation.

Kept separate because `mid-utterance-pause` needs a non-default
`turn_end_silence_sec` beyond the generic suite tests. Full per-class
detail: `corpus/classes/README.md`.

## Against a live stack

Running scenario audio through a live voice stack and scoring what comes
back: [`docs/BENCHMARK-STACKS.md`](retired/BENCHMARK-STACKS.md). Measurement-error
methodology for the scorer itself: [`docs/BENCHMARK.md`](BENCHMARK.md).

## Contribute scenarios

New synthetic families are welcome through the normal PR path
(`CONTRIBUTING.md`). The highest-value contribution stays a consented,
labelled call from your own traffic: walkthrough at
[`docs/SUBMITTING.md`](SUBMITTING.md); intake via the
[corpus-submission issue form](https://github.com/attenlabs/hotato/issues/new?template=corpus_submission.yml).
