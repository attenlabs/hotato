---
name: test-my-voice-agent
description: Use when someone wants to test a deployed voice agent (Vapi, Retell, Twilio, Bland, Synthflow, Millis, LiveKit, Pipecat) against its own recent calls. Connects the platform, pulls the calls, finds barge-in, talk-over, dead-air and latency incidents, and pins the failures as CI checks. Scoring runs offline on this machine.
license: MIT
---

# Test my voice agent

The loop: connect the platform, pull recent calls, check them, pin the
failures, then gate CI on the pins. Every command takes `--format json`.
Read that payload; don't parse the text output. Exit codes: 0 pass, 1 fail,
2 refused (bad input, mono file for a two-channel check). Never treat 2 as a pass.

## 0. Install and try it on the bundled call

```bash
pip install hotato
hotato check --demo --format json
```

## 1. Connect the platform (the person runs this, not you)

The API key stays on their machine (file mode 0600). Don't ask for the key in
chat. With the key in `VAPI_API_KEY` (or passed as `--api-key`), ask the
person to run:

```bash
hotato connect vapi
```

Other stacks: `retell`, `twilio`, `telnyx`, `bland`, `elevenlabs`, `synthflow`,
`millis`, `cartesia`. LiveKit and Pipecat record inside your own infrastructure.
For those, record two channels in your own infrastructure (docs/STARTER.md has
the per-stack setting), and check the files it writes.

## 2. Pull recent calls

```bash
hotato scan --from vapi --limit 20 --out calls --format json
```

This is the only network step: it downloads the recordings from the
platform's own API. Vapi, Twilio, Retell and Telnyx return a separate channel
for caller and agent. The other stacks return mono and need `--allow-mono`.
Mono calls give dead air and latency only.

One-step alternative that pulls and writes the health report:

```bash
hotato scan --from vapi --limit 20 --format json
```

## 3. Check the calls

```bash
hotato scan calls --format json
```

Read `health.share` (calls with no critical incident), `categories[]` and
`calls[]`. Each call has an `autopsy_id`. Drill into one call:

```bash
hotato check calls/CALL.wav --format json
```

Each `incidents[]` entry has `id` (the pin ref, `apx-<12hex>#<rank>`), `kind`,
`severity`, `t_sec`, `measurements` and `plain_english`. To list every stored
incident with the pin command for each pinnable one, run:

```bash
python3 scripts/pin_candidates.py hotato-output/autopsy-*.json
```

## 4. Pin the failures

Only BARGE-IN and TALK-OVER incidents on two-channel calls can be pinned. The
person decides the label: `yield` means the agent should have stopped, `hold`
means the caller sound was a backchannel and the agent was right to keep
talking. Ask when it is unclear; never infer intent.

```bash
hotato pin apx-0123456789ab#1 --format json
hotato pin apx-0123456789ab#2 --expect hold --format json
```

Each pin writes a contract bundle under `contracts/`.

## 5. Gate CI on the pins

```bash
hotato prove --contracts contracts --format json
```

A pinned failure stays red (exit 1) until the agent is fixed and the call is
recaptured. That red is expected; it isn't a broken test. To wire the gate
into CI, use the `add-voice-ci` skill. To find the platform setting behind an
incident, use `turn-taking-debug`.

MCP: the same steps are the `pull`, `health`, `scan`, `check`,
`list_incidents`, `pin` and `prove` tools of `hotato-mcp`.
