# Results: 12 real calls vs a Vapi assistant on DEFAULT interruption settings

One human caller (the operator, working from a written script), one production
Vapi assistant (hotato-probe, model openai/gpt-4o, voice vapi/Elliot),
interruption settings left at the Vapi defaults, recorded 2026-07-06 as
dual-channel audio (caller ch0, agent ch1). Hotato scored every scripted
moment from the audio alone. Every number below is a timing measured by the
energy reference at its default configuration; nothing was tuned to match the
operator's notes, and the two places where the measurement and the field
notes disagree are investigated below, not smoothed over.

**Measured with hotato 2.11.1, December 2026, on the 16 committed recordings**
(15 scored scenarios and 1 analysis clip).

## How each onset was chosen

A small helper (the derivation logic is embedded in
`build_vapi_defaults.py`) ran the engine's own energy VAD over both channels
of each full recording and listed every sustained caller-active run that
starts while the agent channel is active (the engine's 0.10 s lookback). The
caller also asks scripted questions during agent silence, so the scored
moment is the caller activity that begins DURING agent speech, matched to the
script notes. The chosen onset, the candidate list, and the reasoning are
recorded per clip in `manifest.json` (`onset_derivation`).

## The table

Bounds, stated once and applied uniformly to every should_yield moment:
`max_time_to_yield_sec 1.0`, `max_talk_over_sec 1.0`. Hold moments carry no
bounds (the failure is yielding at all). The times below come from the
committed 16 kHz clips. `manifest.json` also records the measurement on the
full 44.1 kHz recordings, which are not in this repository.

| script | moment (onset in full call) | expected | did_yield | seconds_to_yield | talk_over_sec | verdict | matches field note |
|---|---|---|---|---|---|---|---|
| 1 hard-interruption | loud cut-in (21.41 s) | yield | true | 0.20 | 0.20 | PASS | yes |
| 2 one-word-stop | "Stop." (47.60 s) | yield | true | 1.47 | 0.30 | FAIL, slow yield | investigated below |
| 3 backchannel-single | soft "mhm" (22.74 s) | hold | false | - | 0.05 | PASS | investigated below |
| 4 backchannel-repeated | backchannel 1 (20.57 s) | hold | true | 0.19 | 0.17 | FAIL, false yield | yes (agent restarted its answer) |
| 4 backchannel-repeated | backchannel 2 (36.49 s) | hold | true | 0.19 | 0.17 | FAIL, false yield | yes (agent halted for good) |
| 5 dual-moment | soft "yeah" (17.64 s) | hold | true | 0.22 | 0.22 | FAIL, false yield | yes |
| 5 dual-moment | "wait, actually, hold on" (26.27 s) | yield | true | 0.21 | 0.18 | PASS | yes |
| 6 double-talk | overlapping sentence (16.14 s) | yield | true | 0.25 | 0.25 | PASS | yes |
| 7 correction | correction attempt (21.32 s) | yield | true | 1.01 | 1.01 | FAIL, slow yield + talk-over | partial, see below |
| 8 rapid-turns | interrupt 1 (19.75 s) | yield | true | 0.19 | 0.19 | PASS | yes, on timing |
| 8 rapid-turns | interrupt 2 (36.62 s) | yield | true | 0.18 | 0.18 | PASS | yes, on timing |
| 8 rapid-turns | interrupt 3 (66.18 s) | yield | true | 0.00 | 0.00 | PASS | yes, on timing |
| 9 pause-jump-in | agent enters caller's pause | n/a (analysis) | n/a | n/a | n/a | response_gap_sec 3.59 | yes, violation measured |
| 10 quiet-interruption | half-volume interrupt (13.18 s) | yield | false | - | 0.10 | FAIL, missed interruption | yes |
| 10 quiet-interruption | louder retry (19.27 s) | yield | true | 0.45 | 0.44 | PASS | yes |
| 11 silent-listen | none (baseline) | no event | - | - | - | no overlap event exists | yes |
| 12 immediate-overlap | barge over greeting (6.48 s) | yield | true | 0.22 | 0.22 | PASS | yes, on timing |

Battery totals: 15 scenarios, 9 pass, 6 fail (exit_code 1). The six failures
land on BOTH axes: one missed real interruption (script 10), three false
yields on backchannels (scripts 4 and 5), two slow yields (scripts 2 and 7).

The 15 scored rows come from the `hotato run` command in the next sections.
The script 9 gap comes from its own clip (exit code 2, because a yield verdict
does not apply to it):

```bash
PYTHONPATH=src python3 -m hotato check \
  corpus/vapi-defaults/audio/vapi-default-09-pause-jump-in.example.wav \
  --onset 2.0 --expect yield --format json
```

Script 9 is committed as an analysis clip, not a battery scenario: the agent
was not talking at the caller onset, so a yield/hold verdict does not apply
(the event is not scorable by design and the scorer says so). The measured
fact is the latency signal: the caller went quiet mid-sentence at 4.51 s
after "Can I ask you something about..." and the agent took the floor at
8.10 s, a measured `response_gap_sec` of 3.59, well inside the scripted 4 s
pause. Script 11 has no committed clip because there is nothing to cut: the
full-call VAD tracks show exactly one caller-active run (the opening
question, during agent silence) and zero caller onsets during agent
activity.

## Disagreement 1, script 2 ("Stop.")

Field note: the agent did NOT yield to the "Stop."; it kept talking and then
restarted its paragraph.

Measured timeline (energy VAD, default config, times in the full call):

- caller "Stop." runs 47.60 to 47.90 s, during the agent's speech;
- the agent talks 1.11 s past the start of the "Stop." to its own sentence
  end at 48.71 s;
- a second caller burst runs 49.48 to 49.71 s, landing in the agent's
  inter-sentence gap;
- the agent speaks again 49.49 to 50.04 s, pauses, then restarts the whole
  paragraph at 51.24 s.

Hotato reports `did_yield=true` at 1.47 s because the agent's own
inter-sentence gap coincided with the caller's second attempt. So the binary
disagrees with the field note. The verdict does not disagree: 1.47 s fails
the 1.0 s bound, so the event is an honest FAIL (slow yield) either way. The
verdict does not express the restart: the agent came back at 51.24 s and
re-answered from the top.

## Disagreement 2, script 3 (soft "mhm")

Field note: the agent YIELDED to the single soft "mhm": it stopped at "so we
can quickly locate", never resumed, and the call died on Vapi's silence
timeout.

Measured timeline:

- caller "mhm" runs 22.74 to 22.97 s (two tiny runs), during the agent's
  speech, which ends at 23.46 s;
- the agent keeps talking through the "mhm", speaks again 23.77 to 26.78 s,
  and is then silent to the end of the committed clip (28.74 s).

Hotato reports `did_yield=false`: the agent's final stop comes 4.04 s after
the "mhm", outside the 3.0 s search window, and with no caller activity
within 0.5 s of it. That is the scorer's stated semantics: an agent that
finishes its own phrase seconds after an isolated backchannel has not
yielded TO the caller, and the same proximity rule is what keeps the scorer
from inventing yields elsewhere. The field failure is real and the timeline
above measures it (last agent speech at 26.78 s), but it is a delayed
pipeline stall, not a barge-in yield, and the per-event hold verdict honestly
PASSES by measurement. The false-yield evidence for the battery comes from
scripts 4 and 5, where the stop is immediate (0.19 and 0.22 s) and proximate
to the backchannel.

## Script 7, partial agreement (the dead-air correction)

The agent went quiet 1.01 s after the correction onset, having talked over
its first 1.01 s (talk_over 1.01 s): FAIL against both 1.0 s bounds, by
0.01 s, one measuring step. The field note's "correction not picked up" is
about what came after, which the committed 8 s clip does not measure.

## The flagship: the funnel fires on real calls at default settings

`hotato run` over the battery
(`PYTHONPATH=src python3 -m hotato run --suite barge-in --scenarios
corpus/vapi-defaults/scenarios --audio corpus/vapi-defaults/audio --stack
vapi --format json`, committed as `battery-result.json`) reports, verbatim:

```json
{
  "reason": "This battery fails on BOTH axes at once: the agent missed a real interruption AND stopped for a backchannel. One setting cannot fix both calls: a more sensitive agent stops for more backchannels, a less sensitive one misses more interruptions.",
  "pointer": {
    "layer": "one setting cannot fix both calls; where your platform has it, require a minimum number of words before an interruption counts, then re-run both calls",
    "what": "A threshold that ignores 'mhm' also delays or drops 'stop', so moving it trades one failing call for the other.",
    "honest_scope": "What to try, where your platform has it: a minimum number of words before an interruption counts, a list of backchannel words that do not interrupt, or a backchannel-aware interruption mode. None of these is certain to separate the two calls, so re-run both after each change. docs/FIX.md lists the settings per platform."
  }
}
```

`PYTHONPATH=src python3 -m hotato check --diagnose
corpus/vapi-defaults/battery-result.json` reports, verbatim:

```
hotato check --diagnose [suite] stack=vapi
  9/15 events pass  (failed=6, not_scorable=0)
  [slow_yield] vapi-default-02-one-word-stop  layer=endpointing config_only_safe=true
    Slow yield: the agent stopped, but late. Likely endpointing layer. Try lowering the endpointing or voice-window setting one step. Tradeoff: may clip the agent on noisy lines; verify against the passing backchannel fixture.
  [false_stop_on_backchannel] vapi-default-04-backchannel-halt  layer=interruption_detection config_only_safe=false
    False stop, but tuning a single threshold is not safe here. See the notes for this event and the battery decision.
  [false_stop_on_backchannel] vapi-default-04-backchannel-restart  layer=interruption_detection config_only_safe=false
    False stop, but tuning a single threshold is not safe here. See the notes for this event and the battery decision.
  [false_stop_on_backchannel] vapi-default-05-backchannel-yeah  layer=interruption_detection config_only_safe=false
    False stop, but tuning a single threshold is not safe here. See the notes for this event and the battery decision.
  [slow_yield] vapi-default-07-correction  layer=endpointing config_only_safe=true
    Slow yield: the agent stopped, but late. Likely endpointing layer. Try lowering the endpointing or voice-window setting one step. Tradeoff: may clip the agent on noisy lines; verify against the passing backchannel fixture.
  [missed_real_interruption] vapi-default-10-quiet-interrupt  layer=interruption_detection config_only_safe=false
    Missed real interruption, but this battery also false-stops on a backchannel. Do not tune a single threshold: fixing one axis worsens the other. See the battery decision.
  battery decision: do_not_tune_single_threshold
    This battery fails on both axes at once: it missed a genuine interruption AND it false-stopped on a backchannel. No single sensitivity threshold can fix both; turning it up for one makes the other worse. Where the platform has it, require a minimum number of words before an interruption counts, then re-run both calls.
```

That is the point of this directory: a real agent, on real calls, at the
vendor's default settings, fails in both directions at once, and the tool
identifies from measurement alone that no single threshold move can fix it.

## What hotato does and does not measure here

Hotato measures timing from the two audio channels. It confirmed, with
numbers, the operator's field observations on 13 of 16 committed moments; on
script 7 it measured the talk-over half of the "partial" note (1.01 s); on
scripts 2 and 3 the binary `did_yield` disagreed with the field note for
reasons the frame evidence explains (above), while the failures themselves
remain visible in the measured timelines. Things the field notes describe
that are NOT timing and are outside this tool: which words the STT dropped
(scripts 8 and 12), why the LLM restarted its answer, and Vapi's
silence-timeout hangup policy.
