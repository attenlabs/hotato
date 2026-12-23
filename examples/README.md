# examples/ additive fixtures

These fixtures live outside the shipped `hotato` package. The bundled `barge-in`
battery inside the package stays at exactly 8 scenarios.

Everything here is additive: extra labelled reference scenarios you run with
`run_suite(scenarios_dir=..., audio_dir=...)` (or one call at a time with
`hotato check WAV --onset SECONDS --expect yield|hold`) to exercise dimensions
beyond the 8-scenario smoke test, and to see what specific failures look like.

The audio here is synthetic speech: a caller voice and an agent voice
(text-to-speech) saying each scenario's lines on its exact segment timings; see
`speech/README.md` for the lines, engine and voices. It is a runnable floor and a
regression guard. Real validity comes from your own
labelled calls (see the repo `CONTRIBUTING.md`).

## Starter repos

`livekit-starter/` and `pipecat-starter/` are minimal agent repos with hotato
already wired in: each is the committed output of
`hotato init --stack <livekit|pipecat> --ci github --agents`. Their tests run
offline against the sample call bundled with hotato (`pytest -q tests`).

## Scope

- Reproducible timing against overridable thresholds. Every number below is a
  measurement with an exposed method.
- Scoring works on speech energy over time, deterministically.
- The latency signals (`response_gap_sec`, `premature_start_sec`) are pure timing
  on the same two VAD tracks. Every threshold that produces them
  (`turn_end_silence_sec`, `premature_tolerance_sec`, VAD `hangover_sec`, ...) is a
  documented, exposed `ScoreConfig` parameter.

## Layout

Every folder under `examples/`, one line each:

```
examples/
  render_examples.py            # deterministic renderer (stdlib + the vendored engine)
  speech/                       # spoken lines, TTS stems and voice_clips.py (one command re-voices every clip)
  scenarios/                    # good-reference labels (all PASS)
  audio/                        # rendered <id>.example.wav (stereo) + <id>.caller.wav (mono)
  autopsy/                      # three rendered bad calls for hotato check: barge-in, dead air, talk-over
  funnel-demo/                  # a deliberately-bad agent battery (all FAIL, on purpose)
    scenarios/
    audio/
  full-duplex/                  # a barge-in pass/fail pair under sustained simultaneous speech
    scenarios/
    audio/
  demo/                         # run-demo.sh: the site walkthrough, run against funnel-demo/
  bad-call-to-ci/               # one bad call to a CI gate, offline, on the packaged demo battery
  verify-policy/                # hotato.verify.yaml: a PASS/FAIL gate on prove's before/after rollup
  otel-export/                  # send one call's findings to Langfuse, Phoenix, LangSmith or any OTLP collector
  vapi/                         # score a Vapi call: offline first, then your account
  retell/                       # score a Retell call: offline first, then your account
  twilio/                       # score a Twilio call: offline first, then your account
  pipecat-eval/                 # score a Pipecat bot: offline first, then a bot recorder and a pytest
  livekit-pytest/               # a LiveKit Agents audio test with one turn-taking assertion
  livekit-starter/              # a minimal LiveKit agent repo with hotato wired in
  pipecat-starter/              # a minimal Pipecat repo with hotato wired in
```

Each folder's own README says what to run and what it prints:
[autopsy](autopsy/README.md), [funnel-demo](funnel-demo/README.md),
[full-duplex](full-duplex/README.md), [demo](demo/README.md),
[bad-call-to-ci](bad-call-to-ci/README.md),
[verify-policy](verify-policy/README.md), [otel-export](otel-export/README.md),
[vapi](vapi/README.md), [retell](retell/README.md), [twilio](twilio/README.md),
[pipecat-eval](pipecat-eval/README.md),
[livekit-pytest](livekit-pytest/README.md),
[livekit-starter](livekit-starter/README.md),
[pipecat-starter](pipecat-starter/README.md) and [speech](speech/README.md).

## Scenarios

### Latency (endpointing): `scenarios/lat-*`

A multi-turn prompt-response: the caller asks a complete question and stops, then
the agent answers. The scored dimension is the endpointing latency, carried in
`signals.latency`. `reference_render` gives the exact caller offset, so the
response-gap ground truth is known.

These are rendered continuous (gapless) so the VAD's active-track edges equal the
rendered segment edges to within one frame hop, which lets the tests check the
measured gap against the rendered gap exactly. The barge-in verdict passes for all
three (the agent yields cleanly); the latency bound
(`latency_bounds.max_response_gap_sec`, an exposed threshold in each JSON) is what
separates them.

| id | behaviour | latency outcome |
|---|---|---|
| `lat-01-prompt-response-prompt` | agent answers ~0.5 s after the caller stops | within the response-gap bound: PASS |
| `lat-02-prompt-response-sluggish` | agent stalls ~1.8 s of dead air | exceeds the bound: FAIL (latency) |
| `lat-03-prompt-response-overeager` | agent starts ~0.5 s before the caller finishes | `premature_start_sec` fires, `response_gap_sec` is null: FAIL (latency) |

### Backchannel discrimination: `scenarios/bc-*`

The caller only gives listener feedback; the correct agent holds the floor
(`did_yield` stays false, event passes).

| id | behaviour | outcome |
|---|---|---|
| `bc-01-repeated-backchannels` | four short "mhm / right / yeah / okay" across the turn | HOLD: PASS |
| `bc-02-midutterance-backchannel` | one "got it" at maximum overlap with live agent speech | HOLD: PASS |
| `bc-03-near-miss-floor-take` | a long "yeah no totally that makes sense" that briefly looks like the caller taking over | HOLD: PASS |

### funnel-demo/: a deliberately bad agent (labelled): `funnel-demo/scenarios/fd-*`

This battery demonstrates failure. The agent here both misses a real interruption
and stops for a bare backchannel, so `run_suite` over it fails on both axes and
`fixmap.systemic_pointer` returns a non-null pointer: no single sensitivity
threshold satisfies both cases at once.

| id | behaviour | outcome |
|---|---|---|
| `fd-01-missed-interruption` | agent talks straight over a 2.5 s interruption | should yield, did not: FAIL, `config` (raise sensitivity) |
| `fd-02-backchannel-yielded` | agent stops mid-sentence for a bare "mhm" (the bad twin of `bc-03`) | should hold, yielded: FAIL, `engagement-control` |

Because fixing one failure means raising the interruption threshold and fixing
the other means lowering it, the suite-level `funnel` key is filled. Its message
contains no numbers by design.

The same two scenario ids also ship inside the package as `hotato check --demo --all`:
`uvx hotato check --demo --all` runs that battery and writes its visual report
with zero checkout. Its `fd-01` is the same file as here; its `fd-02` is a
role-played call recorded on Vapi's defaults. See
[funnel-demo/README.md](funnel-demo/README.md).

### full-duplex/: overlap then yield, vs sustained talk-over: `full-duplex/scenarios/fdx-*`

A pass/fail pair where BOTH voices are live at once: the caller barges in
mid-sentence while the agent is still speaking. The two scenarios declare the
same expectation (`yield` within 1.00 s, talk-over at most 1.00 s) and the same
caller onset; they differ only in what the agent's channel does after the
barge-in. This is the fixture pair behind [docs/FULL-DUPLEX.md](../docs/FULL-DUPLEX.md).

| id | behaviour | outcome |
|---|---|---|
| `fdx-01-barge-in-clean-yield` | agent stops 0.75 s after the caller takes the floor | overlap, then a clean yield: PASS |
| `fdx-02-barge-in-talk-over` | agent keeps transmitting through 2.75 s of simultaneous speech | should yield fast, talked over instead: FAIL (talk-over bound) |

The PASS case still contains measured simultaneous speech: overlap itself is
not the failure, holding the floor through it is. Unlike `fd-01` (which never
yields inside the search window), `fdx-02`'s agent does drop the floor
eventually; the regression is the measured seconds of talk-over on the way
there, so the pair isolates the one variable separating a clean full-duplex
yield from a talk-over regression.

## Run them

```python
from hotato.core import run_suite

# the good references (all pass)
run_suite(suite="barge-in", scenarios_dir="examples/scenarios", audio_dir="examples/audio")

# the full-duplex pair (one PASS, one talk-over FAIL; exit 1: one caught regression)
run_suite(suite="barge-in", scenarios_dir="examples/full-duplex/scenarios",
          audio_dir="examples/full-duplex/audio")

# the bad-agent battery (fails on both axes; env["funnel"] is non-null)
env = run_suite(suite="barge-in",
                scenarios_dir="examples/funnel-demo/scenarios",
                audio_dir="examples/funnel-demo/audio")
assert env["funnel"] is not None
```

## Regenerate (deterministic)

```bash
python examples/render_examples.py            # rewrite the committed WAVs in place
python examples/render_examples.py /tmp/out   # render elsewhere (used by the CI determinism diff)
```

`render_examples.py` is stdlib-only, the WAV bytes come from the vendored engine,
and the per-channel noise-floor seed is `sha256(id)`, so two runs are
byte-identical on any machine. CI renders twice and diffs to prove it. It places
the committed speech stems in `speech/stems/`; to re-speak the lines themselves
(Kokoro TTS) and rewrite every voiced clip, including the bundled battery, run
`python examples/speech/voice_clips.py --synth` (see `speech/README.md`).
