---
name: turn-taking-debug
description: Use when a voice agent talks over callers, ignores interruptions, stops for a backchannel ("mhm"), goes silent or answers late, and you need the platform setting to change. Reads a hotato report, maps each incident to the stack's turn-taking setting from hotato's fix map and fix plan, and states the trade-off. Read-only; never changes a live agent.
license: MIT
---

# Turn-taking debug

hotato measures timing between the two voices; it never infers intent. Every
mapping below comes from hotato's own fix data (`fix_map` in the scoring
envelope, `hotato.fixplan.v1` from `plan`). Read those fields; don't invent a
setting name.

## 1. Find the incidents

```bash
hotato check call.wav --format json > check.json
```

For each `incidents[]` entry, read `kind`, `t_sec`, `measurements` and
`plain_english`. If the file might not have separate caller and agent
channels, check it first:

```bash
hotato lab trust --stereo call.wav --format json
```

## 2. Score the moment against the expected behaviour

Use the incident's `t_sec` as the onset. The expected behaviour is the
person's call: `yield` means the agent should have stopped, `hold` means it
should have kept talking through a backchannel. `--stack` takes `vapi`,
`retell`, `twilio`, `livekit`, `pipecat` or `generic`.

```bash
hotato lab run --stereo call.wav --onset 1.99 --expect yield --stack vapi --format json > result.json
```

Exit 1 means the event failed. Read `fix_map[]`:

- `fix_class: "config"`: `knob.parameter` is the setting, `knob.direction`
  says which way to move it, and `knob.trade_off` is what you give up.
- `fix_class: "engagement-control"`: one sensitivity dial can't separate a
  real interruption from a backchannel here. Say so; don't tune a knob.

## 3. Build the fix plan

```bash
hotato lab diagnose result.json --format json
hotato lab plan result.json --stack vapi --format json > fixplan.json
```

Read `decision`, `changes[]`, `required_verification[]`,
`required_fixture_family` and `risks[]`. `platform_mutation.performed` is
always false: the plan proposes, the person applies. With the platform
connected, the plan can read the current value first and give a concrete
from-to change:

```bash
hotato lab inspect --stack vapi --assistant-id ASSISTANT_ID --format json
hotato lab plan result.json --stack vapi --assistant-id ASSISTANT_ID --format json
```

Print one table (incident, setting, direction, trade-off, plan decision):

```bash
python3 scripts/map_fixes.py check.json result.json fixplan.json
```

## 4. What each incident kind points at

| Incident | What the timing shows | What `fix_map` names |
|---|---|---|
| BARGE-IN | the caller took the floor and the agent kept talking | interruption sensitivity (react sooner) |
| TALK-OVER | both talked at once before the agent stopped | how fast the agent stops once interrupted |
| backchannel yielded (run with `--expect hold` fails) | the agent stopped for a short "mhm" | the minimum words or duration before a turn counts |
| ECHO SUSPECTED | the caller channel may carry the agent's own audio | echo cancellation and track routing, not a turn policy |
| DEAD AIR, LATENCY SPIKE | a long gap after the caller finished | no entry: there is no yield/hold decision to score. The measured gap in `measurements` is the evidence |

Raising a threshold to stop backchannel cut-offs also delays real one-word
interruptions ("stop", "no"). Pin both moments (`hotato pin`, one `yield` and
one `hold`) so the fix has to pass both.

## 5. Confirm the fix

After the person changes the setting and recaptures the same moment:

```bash
hotato prove --contracts contracts --format json
```

MCP: `check`, `list_incidents` and `prove` are tools of `hotato-mcp`;
`voice_eval_run` returns the same scoring envelope as `run`, `fix_map` included.
