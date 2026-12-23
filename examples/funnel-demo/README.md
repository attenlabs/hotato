# A deliberately bad agent

Two labelled calls from an agent that gets turn-taking wrong in both
directions. It talks straight over a real interruption, and it stops
mid-sentence for a bare "mhm". Fixing the first means making the agent quicker
to yield; fixing the second means making it slower. No single sensitivity
setting passes both, which is what this battery is built to show.

| Scenario | Label | What the agent does | Verdict |
|---|---|---|---|
| `fd-01-missed-interruption` | should yield | talks over a 2.5 s interruption | FAIL, `config` fix (raise sensitivity) |
| `fd-02-backchannel-yielded` | should hold | stops for a bare "mhm" | FAIL |

`scenarios/` holds the labels (`caller_onset_sec`, the expected behaviour and
its limits); `audio/` holds each call as a stereo `.example.wav` (caller on
channel 0, agent on channel 1) and the caller channel alone as `.caller.wav`.
The audio is synthetic speech rendered by `examples/render_examples.py`.

## Try it offline

From an empty working directory, with nothing but hotato installed:

```bash
hotato check --demo --all
```

This runs the battery packaged with hotato. Its `fd-01` is the same file as
`audio/fd-01-missed-interruption.example.wav`; its `fd-02` is a role-played
call recorded on Vapi's defaults, in place of the synthetic one here. It prints
both failures, writes `hotato-output/local/hotato-demo-report.html` (it contains
the call audio), and exits 0:

```
hotato demo: bundled calls an agent fails
hotato [suite] stack=generic offline=True
  0/2 events pass  (failed=2)
  [FAIL] fd-01-missed-interruption: did_yield=False seconds_to_yield=n/a talk_over=2.50s
         fix[config]: Missed interruption: the agent kept talking over the caller
            knob: interruption sensitivity (voice detection (VAD) minimum silence, minimum interruption duration, minimum words before an interruption counts)
            move: lower the minimum silence and minimum duration thresholds so a real interruption registers sooner
  [FAIL] fd-02-backchannel-yielded: did_yield=True seconds_to_yield=0.19s talk_over=0.17s
         fix[engagement-control]: False barge-in: a backchannel was treated as a bid for the floor
            -> one setting cannot fix both calls; where your platform has it, require a minimum number of words before an interruption counts, then re-run both calls
  note: one sensitivity setting cannot fix both failing calls; docs/FIX.md lists what to try per platform.
  exit_code=1
these are two bundled calls -- a synthesized talk-over and a recorded provider-default call -- both failing; run it to see what Hotato catches.
report: hotato-output/local/hotato-demo-report.html  (contains the audio of the bundled demo calls)
```

The files in this folder, one call at a time, with the labels from
`scenarios/` on the command line. This needs a checkout of this repository
(the WAVs are committed); `EX` points at this folder:

```bash
EX=/path/to/hotato/examples/funnel-demo
hotato check "$EX/audio/fd-01-missed-interruption.example.wav" \
    --onset 2.0 --expect yield --max-time-to-yield 0.7 --max-talk-over 0.8   # exit 1
hotato check "$EX/audio/fd-02-backchannel-yielded.example.wav" \
    --onset 2.2 --expect hold                                                # exit 1
```

```
hotato [single] stack=generic offline=True
  0/1 events pass  (failed=1)
  [FAIL] fd-01-missed-interruption.example.wav: did_yield=False seconds_to_yield=n/a talk_over=2.50s
         fix[config]: Missed interruption: the agent kept talking over the caller
            knob: interruption sensitivity (voice detection (VAD) minimum silence, minimum interruption duration, minimum words before an interruption counts)
            move: lower the minimum silence and minimum duration thresholds so a real interruption registers sooner
  exit_code=1
```

```
hotato [single] stack=generic offline=True
  0/1 events pass  (failed=1)
  [FAIL] fd-02-backchannel-yielded.example.wav: did_yield=True seconds_to_yield=0.10s talk_over=0.10s
         fix[config]: False barge-in on a backchannel: raise the words-to-interrupt threshold
            knob: minimum words before an interruption counts / backchannel filter (ignores 'mhm' and 'okay')
            move: raise the words-to-interrupt threshold so short acknowledgements do not take the floor
  exit_code=1
```

Scored one at a time, `fd-02` gets a `config` fix of its own. Only the
battery run, which sees both calls together, says that no single threshold
satisfies them and points at `engagement-control`. In Python:

```python
from hotato.core import run_suite

env = run_suite(suite="barge-in",
                scenarios_dir="examples/funnel-demo/scenarios",
                audio_dir="examples/funnel-demo/audio")
assert env["funnel"] is not None
```

[`../demo/`](../demo/) replays this battery for the walkthrough on the hotato
site.
