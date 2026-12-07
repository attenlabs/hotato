> Retired: this page documents a command that goes in the next release. See [RETIRED.md](../RETIRED.md).

# Turn-taking leaderboard: method

The turn-taking leaderboard ranks voice-agent platforms on how they handle the
floor in a phone call, measured from the audio. Every platform's agent takes the
same scripted calls. hotato records each call on two channels (caller on one,
agent on the other) and measures the timing between the two voices: how fast the
agent stops when the caller cuts in, how long both talk at once, whether it talks
through a backchannel, how long it waits before answering, and what it does when
the caller goes quiet.

This page says exactly what is measured, how each platform is configured, how
many calls each number rests on, and how to reproduce a published result. The
harness is `src/hotato/leaderboard/` and runs as `python -m hotato.leaderboard`.

Battery version: `1` (battery id `turn-taking`).

## What is measured

The battery is six scripted caller scenarios. Each one is a `hotato.scenario.v1`
document (so `hotato simulate` renders its transcript) plus a caller program that
says when each line is spoken relative to the agent's speech. A line is anchored
to an event, never to a clock: `agent_onset` (a delay after the agent starts
talking), `agent_end` (a delay after the agent stops), or `caller_end` (a pause
after the caller's previous line). Caller line durations come from the
simulator's word-pace model.

| Scenario | The caller | Measured |
|---|---|---|
| `barge-in` | cuts in 2.0 s into the agent's greeting | `yielded`, `time_to_yield_sec`, `talk_over_sec`, then `response_gap_sec`, `cut_in` |
| `backchannel` | says "Mm-hmm." 1.5 s into the greeting and "Right." 1.2 s later | `held` for each |
| `long-pause` | stops for 1.5 s in the middle of an account number | `pause_held`, then `response_gap_sec`, `cut_in` after the number ends |
| `correction` | corrects a detail 1.0 s into the agent's reply | `yielded`, `time_to_yield_sec`, `talk_over_sec`, then `response_gap_sec`, `cut_in` |
| `rapid-turns` | gives three short answers, each 0.3 s after the agent stops | `response_gap_sec`, `cut_in` for each answer |
| `silence` | says one line, then stays silent | `response_gap_sec`, `cut_in`, then `reprompted`, `reprompt_gap_sec` |

Each metric, read from the two-channel recording with hotato's energy scorer at
its default configuration (the `score_config` block of every results file):

- `yielded`: the agent stopped talking after the caller took the floor, within
  the scorer's search window. Reported as a rate over scored probes (one probe
  per measured moment; `backchannel` and `rapid-turns` have several per call).
- `time_to_yield_sec`: seconds from the caller's onset to the agent going quiet.
- `talk_over_sec`: seconds both voices were active from the caller's onset to the
  yield (or to the end of the search window when the agent did not yield).
- `held`: the agent did not yield to a backchannel. A rate.
- `response_gap_sec`: seconds from the end of the caller's line to the agent's
  next onset.
- `cut_in`: the agent started more than the scorer's `premature_tolerance_sec`
  (0.05 s at the default configuration) before the caller finished. A rate.
- `pause_held`: no agent speech inside the caller's mid-number pause. A rate.
- `reprompted`: the agent spoke again within `reprompt_window_sec` after its
  reply ended while the caller stayed silent. A rate.
- `reprompt_gap_sec`: seconds from the end of the agent's reply to that next
  onset.

The caller's lines are found on the caller channel, not assumed from the script:
activity runs closer than `segment_merge_gap_sec` (0.35 s) are one line, and the
number of lines found must equal the number scripted. The agent's reply has
ended once it is quiet for `reprompt_quiet_sec` (1.0 s); a re-prompt counts within
`reprompt_window_sec` (6.0 s), so a `silence` recording must run at least that
long past the end of the agent's reply. A reactive caller gives up when its anchor has not
happened within `max_anchor_wait_sec` (15.0 s). Rendered stimuli and simulated
calls use `render_sample_rate` (8000 Hz). These constants are part of the battery
and of its hash.

A call or probe the audio cannot support is counted as not scorable, with its
reason, and never scored: a recording without two separate channels, a caller
line count that differs from the script, a barge-in or backchannel that landed
while the agent was silent, a line the agent never answered, or a recording that
ends before the re-prompt window closes. A call the capture step did not produce
is counted as missing or capture failed.

The scorer measures timing, not intent. It reads audio energy over time; it does
not transcribe, identify speakers, or judge what the agent said.

## The default-config rule

Every platform's agent is set up with the battery's `agent_setup`: the same
first message and the same short system prompt. Everything that governs turn
taking stays at the platform's default: interruption or barge-in sensitivity,
endpointing and silence timeouts, voice activity detection, backchannel handling,
and any "wait for the caller" setting. The voice and language model are whatever
the platform requires to create an agent, recorded in the target's
`agent_config`.

A target is `config_rule: "default"` only when `agent_config.overrides` is empty;
the harness refuses a default target that lists overrides. A target that changes
any turn-taking setting is `config_rule: "configured"` and must list every change
in `agent_config.overrides`. The page shows the rule on every row, so a tuned
agent is never compared as a default one.

## Repeats and aggregation

Each target takes each scenario N times; the default is 5 (`--repeats`). For every
metric the results file reports, per target and scenario:

- durations: `median_sec`, the spread as `p25_sec` and `p75_sec` (`iqr_sec` is
  their difference), `min_sec`, `max_sec`, and `n`, the number of scored probes;
- rates: `k` of `n` scored probes, and `rate` = k / n.

There is no blended score. The leaderboard shows ten headline columns, in this
order: barge-in yield rate, barge-in time to yield, barge-in talk-over,
backchannel hold rate, long-pause hold rate, correction yield rate, correction
time to yield, rapid-turns response gap, silence re-prompt rate, silence re-prompt
gap. Each column carries its own rank; equal values share a rank. A target with
no scored value in a column is unranked in it.

Rows are ordered by the first column, and each next column breaks a tie. A time
to yield or a re-prompt gap only exists for the calls where the agent yielded or
re-prompted, so each sits right after its rate: an agent that yields once in five
calls cannot lead on the speed of that one yield.

## Every number names what produced it

The results file (`hotato.leaderboard.results.v1`) carries a `run` block with the
run date, the hotato version, the battery id, version and sha256, the sha256 of
the scorer configuration, and the repeat count. Every target row repeats that as
its `stamp`, plus the sha256 of the target's published config (platform, config
rule, agent config, channels, adapter kind). Every captured call row names its
recording and the recording's sha256; a missing or failed capture names its
status and reason instead. The HTML fragment shows the run stamp in its header
and the date, version, battery version and config hash on every row, as text and
as `data-*` attributes.

Rows from the `synthetic` adapter are labelled `origin: simulated` and carry a
"simulated" badge on the page.

## Targets and capture

A targets file (`hotato.leaderboard.targets.v1`) lists one entry per platform and
agent config. Each entry names an adapter that produces the two-channel recording
for each call:

- `synthetic`: the simulated agent in `hotato.leaderboard.sim`, set by a profile
  (seconds to yield, seconds of silence before answering, whether it stops for a
  backchannel, when it re-prompts). It exercises the whole harness offline.
- `recordings`: two-channel WAVs captured beforehand, at
  `<dir>/<scenario>/r01.wav`, `r02.wav`, and so on.
- `command`: an operator's capture command, run once per call without a shell.
  Its arguments may use `{scenario_json}`, `{stimulus_wav}`, `{out_wav}`,
  `{scenario_id}`, `{repeat}` and `{target_id}`; it writes the recording to
  `{out_wav}`.

`python -m hotato.leaderboard battery --out battery/` writes what a capture step
needs per scenario: `scenario.json` (the caller program, the agent setup, the
constants and, for `barge-in`, a reactive `caller-plan.v1`) and `caller.wav`, a
fixed-timeline caller stimulus laid out against a nominal agent. A reactive
caller that follows the program lands every line where the battery intends; a
fixed-timeline stimulus can land a barge-in in silence, and such probes are
counted as not scorable.

The harness itself opens no network connection. Platform keys and capture
commands stay in the operator's targets file; the published config omits the
command line, and a failed command is recorded by its exit code only (its
output goes to the operator's terminal).

## Reproduce a result

```bash
python -m hotato.leaderboard example-targets > targets.json   # or your own targets file
python -m hotato.leaderboard run --targets targets.json --out leaderboard/ \
    --repeats 5 --run-date 2026-12-01
python -m hotato.leaderboard page leaderboard/results.json --out fragment.html
```

`run` writes `results.json`, `leaderboard.html` (the fragment), the battery it
ran under `battery/`, and every recording under `captures/`. To re-measure a
published run, point a `recordings` target at its `captures/<target>/` folder:
the same recordings, battery version and hotato version give the same numbers.
Simulated targets give a byte-identical `results.json` on every run with the same
run date.

## Versioning

The battery version changes whenever a scenario, line, anchor, delay, probe,
headline column or constant changes; the battery sha256 changes with it. Results
from different battery versions are not ranked together. The results schema is
`hotato.leaderboard.results.v1`; the targets schema is
`hotato.leaderboard.targets.v1`.
