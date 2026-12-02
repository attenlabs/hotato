# Replay: the pull request stays red until the call passes

A pinned contract is a bad call frozen as a test. `hotato contract verify`
on its own re-scores that frozen recording, so it stays red forever: the
recording can never change, whatever you fix. Replay is the lane that turns
green when the agent is fixed.

```bash
hotato contract verify contracts/ --replay --agent 'cmd:python agent.py --replay'
```

For every two-channel contract, replay:

1. reads the caller side of the incident: channel 0 of the bundle's
   `audio/event.wav`, with the onset, label and policy from `contract.json`;
2. streams that caller audio, one fixed-size frame at a time, into the
   agent under test (`--agent`);
3. collects the audio the agent produces for each frame and writes a new
   two-channel recording: the pinned caller channel, byte for byte, and the
   agent's new channel (`hotato-replay/<id>.wav`, or `--replay-out DIR`);
4. scores that new recording with the same scorer, onset, label and
   policy `contract verify` uses.

An agent that still talks over the caller stays red. Fix the agent, and the
same command goes green. Exit codes are unchanged: `0` every replayed call
passed, `1` a replayed call failed, was not scorable, or could not be
completed, `2` a usage error (a bad `--agent`, a flag without `--replay`).

Without `--replay`, nothing changes: the frozen recording is re-scored,
exactly as before.

## Agent targets

| `--agent` | What it is |
|---|---|
| `cmd:<command line>` | A local agent process. Hotato writes caller frames to its stdin and reads one frame of agent audio back from its stdout per caller frame. No shell: the command line is split with `shlex`. |
| `ws://127.0.0.1:PORT/PATH` | A bridge speaking `hotato.replay.v1` over WebSocket: the seam for a LiveKit room, a Pipecat pipeline, a SIP leg or a hosted agent. Loopback only by default. |
| `wss://host/PATH` + `--replay-allow-remote` | A remote bridge. The pinned caller audio leaves the machine, so it needs the explicit flag, and plaintext `ws://` is refused off loopback. |

Anything else (`sip:`, `https:`, a phone number) is refused with exit 2:
reach those agents through a bridge.

## The protocol: `hotato.replay.v1`

Audio is 16-bit little-endian mono PCM at the contract's sample rate, in
frames of `--replay-frame-ms` (default 20 ms). For every caller frame the
agent receives, it returns exactly one frame of the same size: the agent
audio heard during that frame, silence if none. The agent only ever hears
caller audio up to the current frame, so it cannot react to what comes
later.

**Local process (`cmd:`).** Parameters arrive in the environment:

| Variable | Meaning |
|---|---|
| `HOTATO_REPLAY_SCHEMA` | `hotato.replay.v1` |
| `HOTATO_REPLAY_SAMPLE_RATE` | samples per second |
| `HOTATO_REPLAY_FRAME_MS` / `HOTATO_REPLAY_FRAME_BYTES` | frame length |
| `HOTATO_REPLAY_FRAMES` | frames in the call |
| `HOTATO_REPLAY_SEED` | seed for anything random in the agent |
| `HOTATO_REPLAY_ONSET_SEC` | when the caller took the floor in the pinned call |
| `HOTATO_REPLAY_CONTRACT_ID` / `HOTATO_REPLAY_EXPECT` | which contract, and its label |

Read `FRAME_BYTES` from stdin, write `FRAME_BYTES` to stdout and flush,
until stdin closes. Anything on stderr is kept and shown if the call fails.

A minimal agent loop:

```python
import os, sys
n = int(os.environ["HOTATO_REPLAY_FRAME_BYTES"])
while frame := sys.stdin.buffer.read(n):
    sys.stdout.buffer.write(my_agent.step(frame))  # exactly n bytes back
    sys.stdout.buffer.flush()
```

**WebSocket bridge (`ws://`, subprotocol `hotato.replay.v1`).** Hotato sends a
JSON hello carrying the same parameters:

```json
{"schema": "hotato.replay.v1", "type": "hello", "encoding": "pcm16le",
 "channels": 1, "sample_rate": 16000, "frame_ms": 20, "frame_bytes": 640,
 "frames": 400, "seed": 1234, "onset_sec": 2.0,
 "contract_id": "refund-cutoff-001", "expect": "yield"}
```

The bridge answers `{"schema": "hotato.replay.v1", "type": "ready"}`. Then
each caller frame is one binary message, answered by exactly one binary
message of the same size. Hotato ends with `{"schema": "hotato.replay.v1",
"type": "end"}` and closes. The bridge can send `{"type": "error",
"message": "..."}` at any point to stop the call.

## Determinism

- The caller side is fixed: the pinned caller channel, in fixed frames, on a
  fixed timeline.
- `--replay-pace lockstep` (default) exchanges frames as fast as the agent
  answers, so wall-clock jitter never reaches the recording.
  `--replay-pace realtime` sends frame N no earlier than N x frame length
  after the start, for an agent that runs on a wall clock.
- The seed defaults to a value derived from the contract id, the same on
  every run; `--replay-seed N` overrides it. It is recorded in the result.
- A deterministic agent produces a byte-identical recording on every run.

Each replayed result carries a `replay` block: target, pace, frame length,
seed, the new recording's path, the sha256 of the caller and agent channels,
and whether the agent channel differs from the pinned one.

## In CI

The root Action takes a `replay-agent` input on a contracts run:

```yaml
      - uses: attenlabs/hotato@<full-commit-sha>
        with:
          contracts: contracts
          replay-agent: "cmd:python agent.py --replay"
```

The step starts your agent as built from the pull request, replays every
pinned caller against it, and gates on the result. An installed hotato
without `--replay` refuses the input (exit 2) rather than silently falling
back to the frozen re-score.

`hotato prove --contracts DIR --replay-agent TARGET` runs the contracts lane
the same way; its claim scope is then `test_suite` (a test executed against
the agent), not `captured_evidence`.

## What replay proves, and what it does not

- **It proves** that the agent you pointed `--agent` at, given this
  incident's caller audio on this timeline, now meets the contract's label
  and policy, measured on a recording made in this run.
- **The agent must start in the incident's state.** The bundle holds the
  clipped window around the moment (a few seconds before the onset, and
  after). An agent that needs earlier conversation to reach that state
  (mid-answer when the caller barges in) has to be set up for it, for
  example by starting its reply on the first frame. The hello and the
  environment carry the onset to help.
- **Replay feeds audio, not a network.** A bridge decides how faithfully it
  reproduces the carrier, codec and latency of the real call. A
  `cmd:` agent runs without them.
- **One replay is one data point** for a non-deterministic agent. Run it more
  than once, or fold it into `hotato verify --before --after` for a rate.
- **Diarized-mono contracts cannot be replayed**: there is no separate caller
  channel. They report not scorable under `--replay`.
- **The stimulus is still media-bound.** If the bundle's audio was replaced
  after the contract was created, the contract is reported tampered and
  fails, whatever the agent does.

## Read more

- [`docs/CONTRACTS.md`](CONTRACTS.md#two-lanes-same-command-two-different-proofs): the frozen lane and the fresh lanes
- [`docs/RECAPTURE.md`](RECAPTURE.md): a fresh recording by hand, or with `hotato drive`, for stacks replay does not reach
- [`docs/CI.md`](CI.md): the root Action
