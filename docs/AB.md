# `hotato ab`: two agent versions, one suite

Question: is version B of my voice agent better than version A on the calls
I pinned? `hotato ab` replays the same pinned calls against both
versions and reports the pass-rate difference with a confidence interval.

```bash
hotato ab --contracts contracts \
  --agent-a 'cmd:python agent.py --config v1.json' \
  --agent-b 'cmd:python agent.py --config v2.json' \
  --variants 10
```

The suite is the pinned contracts under `--contracts` (see `hotato pin`).
Each is replayed once as pinned and, with `--variants N`, as N caller-timing
variants (earlier or later start, a shorter or longer turn, a pause, line
noise). With `--noise babble,tv,wind,speakerphone_echo` each variant also gets a named
acoustic scene (see [REPLAY.md](REPLAY.md)). Both agents hear the same caller audio, so every trial is a pair
(under `speakerphone_echo` each agent hears its own echo on top).
Agent targets are the same as `--replay-agent` (`cmd:`, `ws://`, `livekit:`,
`pipecat:`, `vapi:`, `elevenlabs:`; see [REPLAY.md](REPLAY.md)). The two agents
may be on different hosted vendors; the run states one total for every call on
both and `--replay-max-calls` caps that total.

## What it reports

- The pass rate of A and of B over the trials that could be scored on both.
- The label of each agent: its program and the words in which the two commands differ. Words that look like a
  key are masked, but hotato cannot know every key: pass keys in environment variables, not in the command.
- The difference B - A with an interval (Newcombe's hybrid score interval,
  95% by default, `--confidence` changes it).
- The pairs where only A held and only B held, with the exact McNemar p-value.
- A verdict: `b_better` or `b_worse` only when the interval excludes zero,
  else `no_difference_detected`. That is not proof the agents are equal: a
  small suite rarely excludes zero, so pin more calls.
- With `--variants`, take the interval and the p-value as too sure. They count
  every variant as a call of its own, but the variants of one call tend to pass
  or fail together. In a simulation of two equal agents, with 5 calls of 20
  variants each that mostly agreed, a winner was named in about 7 of 10
  comparisons instead of 1 in 20.
  Variants show where an agent is fragile; many different calls show which
  version is better.
- `not_judged` when any trial is missing, unless one agent would still win with
  every missing trial counted against it; `no_trials` when none could be scored
  on both.

When the caller audio, the saved expectation or the pin changed between the two
runs, the pair is left out of **both** rates. For variants the checksum is taken before each
agent's own echo is added. A variant that could not be built is not a failure.
The terminal, `ab.md` and `ab.json` give the reasons.

Trials one agent could not complete (a recording that cannot be scored, or a
call to a hosted `vapi:` or `elevenlabs:` agent that failed) are left out and
listed. A local agent that dies on a variant counts as failed there. `ab.json` and `ab.md` are written to `--out`
(default `.hotato/ab/`).

## Send the result to someone

```bash
hotato ab --contracts contracts \
  --agent-a 'cmd:python agent.py --config v1.json' \
  --agent-b 'cmd:python agent.py --config v2.json' \
  --handoff before-after.html
```

The page shows each pinned call before (A) and after (B): pass or fail, how
long the agent took to first stop, and how long both were talking up to that
stop (or during the first 3 seconds, if it does not stop). If the agent stops and then
talks over the caller again, the page does not show it. It holds no audio,
transcript, agent command, call id, file name or path.

- NOT SCORABLE, never FIXED: a call without a usable result on both versions.
  The page says why: the replay failed, the call could not be scored, the score
  was refused, the pin was altered, or a check saved with it could not be
  decided.
- Other checks saved with the call are shown as PASS, FAIL or NOT DECIDED. A
  failed one makes the call FAIL. One that could not be decided counts the way
  the pin's `inconclusive_policy` says: `report` (the default) leaves the
  result to the timing, `fail` makes the call FAIL, and `refuse` makes it NOT
  SCORABLE.
- The page is stricter than the pass rate above. The pass rate looks at timing
  only, so it can count as held a call the page marks FAIL or NOT SCORABLE. The
  terminal and `ab.md` say so when that happens. Variants are in the pass rate
  and not on the page.

## Exit codes

- `0` the comparison ran (without `--fail-on-worse` a worse B is not an error).
- `1` with `--fail-on-worse`: B is worse and the interval excludes zero.
- `2` unusable input (no contracts, a bad target, a bad `--confidence`), or no
  verdict because recordings could not be judged, pairs changed or variants
  could not be built. With `--fail-on-worse` also
  when agents did not complete enough trials for a verdict.

No model is called and nothing leaves your machine except the replay itself.
