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

Two runs at the same time write the same file names. Each scores its own
recording, but the folder keeps the one of the run that finishes last: give each
run a folder of its own (`--replay-out`) to keep both. A run that is killed can
leave a hidden `.hotato-replay-*.wav`; the recording beside it is then still the
one of an earlier run.

If the caller's voice can leak onto the agent's channel, use `hotato prove
--contracts contracts --replay-agent 'cmd:python agent.py --replay'`. `contract verify
--replay` does not look for such a leak, and a `hold` test can pass an agent that stopped.

Without `--replay`, nothing changes: the frozen recording is re-scored,
exactly as before.

## Try it with the bundled stand-in agent

`hotato.demo_agent` ships in the package: a tiny agent that speaks
`hotato.replay.v1` (the source is `src/hotato/demo_agent.py`, about 60 lines,
a working example to copy). It "talks" from 0.3 s to 5.5 s of the call.

```bash
hotato check --demo
hotato pin apx-6b6440627a76
hotato prove --contracts contracts --replay-agent 'cmd:python -m hotato.demo_agent --fixed'
```

`--fixed` stops talking once it has heard 60 ms of the caller, so the contract
passes (exit 0). `--buggy` keeps talking whatever the caller does, so the same
contract stays red (exit 1). It is a stand-in, not your agent: to test your own,
put the command that runs it in place of `python -m hotato.demo_agent --fixed`.
If `python` is not found, use `python3`, or the interpreter you installed hotato
with.

`--replay-agent demo` is the short form: it runs the same stand-in (`--fixed`)
with the interpreter running hotato, so no `python` path is needed.
`demo:buggy` runs the version that keeps talking.

With one pin, `prove --replay-agent` shows when the agent yielded and how
long it talked over the caller up to that stop. A yield test also fails if
the agent then talks over the same caller turn for more than 0.815 s, the
critical talk-over limit in `check`. A pause of up to 0.25 s does not end that
talk-over and is not counted in it. One short “okay” stays under the limit, and
a reply after the caller finishes does not count.
`did not yield` is not a zero-second yield.
The fixed demo goes silent **on** the third consecutive speech frame. With
20 ms frames that can mean 40 ms of overlap, not 60 ms.
The contracts lane in `proof.json` carries the scorer's `measurement`.
If the replay failed or was not scorable, look for `replay_issue` instead.
For a yield test, the agent must already be speaking when the caller starts.

## Agent targets

| `--agent` | What it is |
|---|---|
| `demo`, `demo:buggy` | The bundled stand-in agent above, run with hotato's own interpreter. For trying the loop, not for testing your agent. |
| `cmd:<command line>` | A local agent process. Hotato writes caller frames to its stdin and reads one frame of agent audio back from its stdout per caller frame. No shell: the command line is split with `shlex`. |
| `livekit:ws://127.0.0.1:7880` | A LiveKit Agents worker. Hotato joins a room as the caller, plays the caller audio into it and records the agent's audio track. Needs `pip install 'hotato[livekit]'`. See [LiveKit Agents](#livekit-agents). |
| `pipecat:ws://127.0.0.1:8765` | A Pipecat bot on a WebSocket transport with `ProtobufFrameSerializer`. Needs `pip install 'hotato[pipecat]'`. See [Pipecat](#pipecat). |
| `vapi:<assistantId>` + `--replay-allow-remote` | An assistant hosted on Vapi, called over Vapi's WebSocket transport. One paid call per contract. Needs `VAPI_API_KEY`. No extra to install. See [Vapi (hosted)](#vapi-hosted). |
| `elevenlabs:<agentId>` + `--replay-allow-remote` | An agent hosted on ElevenLabs Agents, called over its WebSocket. One billed conversation per contract. Needs `ELEVENLABS_API_KEY`. No extra to install. See [ElevenLabs Agents (hosted)](#elevenlabs-agents-hosted). |
| `ws://127.0.0.1:PORT/PATH` | A bridge speaking `hotato.replay.v1` over WebSocket: the seam for a SIP leg, a hosted agent or any other stack. Loopback only by default. |
| `wss://host/PATH` + `--replay-allow-remote` | A remote bridge, LiveKit server or Pipecat bot. The pinned caller audio leaves the machine, so it needs the explicit flag, and plaintext `ws://` is refused off loopback. |

Anything else (`sip:`, `https:`, a phone number) is refused with exit 2:
reach those agents through a bridge. A `livekit:` or `pipecat:` target whose
extra is not installed is also exit 2, before any contract is read.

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
until stdin closes. Then exit zero. Answer each frame once. Hotato stops the
call at a second answer that it has read before it sends the next frame; one that
comes later looks like the answer to that frame. Extra stdout bytes, a nonzero exit or
a shutdown timeout fail the replay even after the last frame. Log to stderr.
For local debugging, `hotato contract verify contracts --replay --agent TARGET`
runs the agent again and can show the tail of stderr on a process failure.
Keep that text output private. `hotato prove`, its files, and the JSON, HTML,
JUnit and Markdown output of `hotato contract verify` leave stderr out. They
say in a fixed sentence that the call broke off; the same holds for error text
from a bridge or a voice platform. The CI examples below use `--format json`
for that reason: others may be able to read the log.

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
message of the same size. Hotato stops the call at a second answer that it has
read before it sends the next frame, or that is there right after the last answer.
One that comes later looks like the answer to the next frame; after the last answer
it is not seen. So send each answer in one piece, as soon as it is ready. After its
last answer a bridge may send text, such as a goodbye. Hotato ends with
`{"schema": "hotato.replay.v1", "type": "end"}` and closes. The bridge can send
`{"type": "error", "message": "..."}` at any point to stop the call.

## LiveKit Agents

```bash
pip install 'hotato[livekit]'
export LIVEKIT_API_KEY=devkey LIVEKIT_API_SECRET=secret   # the keys your agent uses
hotato contract verify contracts/ --replay --agent livekit:ws://127.0.0.1:7880
```

For each contract, hotato:

1. creates a fresh room, `hotato-replay-<contract id>-<random>`, and joins it
   as the participant `hotato-caller`, with a 15-minute token it signs from
   `LIVEKIT_API_KEY` and `LIVEKIT_API_SECRET` (the same variables a LiveKit
   agent reads; the secret never appears in the result);
2. waits for the agent to join and to subscribe to the caller's audio. A
   worker with automatic dispatch gets a job for every new room and joins as
   `agent-<job id>`, which the default `agent=agent-*` matches, so the agent
   code needs no change;
3. publishes the pinned caller channel as a microphone track, in real time,
   in `--replay-frame-ms` frames;
4. records the agent's audio track at the contract's sample rate, placed on
   the caller's timeline by when it arrived, and scores that.

Options go in the query:

| Option | Meaning |
|---|---|
| `room=NAME` | Use this room instead of a fresh one per contract. |
| `agent=IDENTITY` | The agent's participant identity. A trailing `*` matches a prefix. Default `agent-*`. |
| `agent_name=NAME` | For a worker registered with an `agent_name` (explicit dispatch): the token asks LiveKit to dispatch that agent into the room. |

`livekit:` with no URL uses `LIVEKIT_URL`. LiveKit Cloud is a remote target:
`--agent livekit:wss://<project>.livekit.cloud --replay-allow-remote`.

`--replay-timeout` (default 10 s, and 60 s for the first answer of a `cmd:` agent, which includes starting up) bounds the connection, the agent joining
and its subscription. A worker that starts cold can need 30 s. If any of those
does not happen, the agent leaves before the caller audio ends, or the agent
sends no sound at all, the contract is reported not scorable (exit 1), with
the reason.

In CI, run LiveKit's dev server and your worker next to the check:

```yaml
jobs:
  replay:
    runs-on: ubuntu-latest
    env:
      LIVEKIT_URL: ws://127.0.0.1:7880
      LIVEKIT_API_KEY: devkey
      LIVEKIT_API_SECRET: secret
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
      - run: pip install 'hotato[livekit]' -r requirements.txt
      - run: docker run -d --network host livekit/livekit-server --dev
      - run: python agent.py start &
      - run: hotato contract verify contracts/ --replay --agent livekit:ws://127.0.0.1:7880 --replay-timeout 30 --format json
```

`livekit-server --dev` accepts the key `devkey` with the secret `secret`.
Your agent's own keys (for the speech and model services it calls) go in the
job's secrets as usual.

## Pipecat

```bash
pip install 'hotato[pipecat]'
hotato contract verify contracts/ --replay --agent pipecat:ws://127.0.0.1:8765
```

Hotato connects to the bot's WebSocket transport as the client, sends the
pinned caller channel in real time as Pipecat audio frames, and records the
audio frames the bot sends back, placed on the caller's timeline by when they
arrived.

The bot needs a WebSocket transport with Pipecat's protobuf serializer. If it
already uses `WebsocketServerTransport` or `FastAPIWebsocketTransport` with
`ProtobufFrameSerializer` (the serializer Pipecat's own web client uses),
point hotato at it as it is. Otherwise, swap the transport for the test run
and keep the rest of the pipeline:

```python
from pipecat.serializers.protobuf import ProtobufFrameSerializer
from pipecat.transports.websocket.server import (
    WebsocketServerParams,
    WebsocketServerTransport,
)

transport = WebsocketServerTransport(
    host="127.0.0.1",
    port=8765,
    params=WebsocketServerParams(
        serializer=ProtobufFrameSerializer(),
        audio_in_enabled=True,
        audio_out_enabled=True,
    ),
)
```

Why this path: it is Pipecat's own transport and wire format, so the bot runs
the same pipeline it runs in production (speech-to-text, model,
text-to-speech, voice activity detection, interruptions, output pacing), and
the change is at most one transport. Two other paths were considered. A shim
that runs the pipeline inside hotato's process would need hotato to import
the bot's code and Pipecat, and would still replace the transport. A
telephony serializer (Twilio and the like) carries 8 kHz mu-law audio and
expects a provider's call session. The protobuf serializer carries plain
16-bit audio at the pipeline's rate.

Options go in the query:

| Option | Meaning |
|---|---|
| `rate=HZ` | The sample rate the bot's pipeline expects. Caller audio is resampled to it, and the bot's audio back to the contract's rate. Default: the contract's rate. |

Other query parameters stay on the URL the bot receives.

If the bot cannot be reached, closes the connection before the caller audio
ends, sends something that is not a Pipecat frame, or sends no sound at all,
the contract is reported not scorable (exit 1), with the reason.

In CI, start the bot next to the check:

```yaml
jobs:
  replay:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
      - run: pip install 'hotato[pipecat]' -r requirements.txt
      - run: python bot.py &
      - run: for i in $(seq 30); do nc -z 127.0.0.1 8765 && break; sleep 1; done
      - run: hotato contract verify contracts/ --replay --agent pipecat:ws://127.0.0.1:8765 --format json
```

## Vapi (hosted)

```bash
export VAPI_API_KEY=...   # or run `hotato connect vapi` once
hotato contract verify contracts/ --replay --agent vapi:<assistantId> --replay-allow-remote
```

For each contract hotato places one call on your Vapi assistant over Vapi's
WebSocket transport (`POST https://api.vapi.ai/call` with
`transport.provider = "vapi.websocket"`, raw `pcm_s16le` at 16 kHz), plays
the pinned caller channel into it in real time, records what the assistant
says back, and scores the new two-channel recording with the same onset,
label and policy as every other target. The pass or fail is the assistant's
current behaviour, so a prompt or setting fix turns a red contract green.

- **The key** comes from `VAPI_API_KEY`, else from the credentials stored by
  `hotato connect vapi`. It is sent only to `api.vapi.ai` as a bearer token,
  and is never printed or written to a result. Without a key the command
  exits 2 with one line, before any request; so does a key containing a space,
  a control character or a non-ASCII character.
- **`--replay-allow-remote` is required**, because the pinned caller audio
  leaves the machine. Without it the command exits 2 before any request.
- **Cost.** Every contract, and every variant under `--variants N`, is one
  paid Vapi call, billed by Vapi to your account. The run prints how many
  calls it will place before the first one: pinned calls and variants
  together, and for `hotato ab` both agents. `--replay-max-calls N` (default
  20) refuses, with exit 2 and no call placed, a run that would place more.
- **Timing.** The caller side is the pinned recording, byte for byte (under
  `--variants`, the variant built from it). Vapi's
  audio is placed on the same clock the way a client would play it: queued
  when it arrives, played at real-time speed, and dropped when Vapi sends a
  `user-interrupted` message. Agent frame N is what a listener would hear
  while caller frame N plays; the clock starts at the first caller frame.
  Network latency is therefore in the recording, as it is on a real call.
- **What the receipt records.** Each result's `replay` block names the
  provider (`vapi`), the transport (`vapi.websocket`), the Vapi call id and
  assistant id, that the caller side is the pinned recording, the audio
  format, how many agent chunks and interruptions arrived, and the control
  messages Vapi sent (type and time only).
- **Failures.** A refused create (HTTP 4xx or 5xx), a socket that drops
  before the caller audio ends, a socket URL that is not `wss://` on
  `api.vapi.ai`, and an assistant that sends no sound at all are each a
  not-scorable contract (exit 1) with a one-line reason. So is a call in which
  hotato's own playback falls more than 250 ms behind real time; the reason
  says by how much. A scored call's receipt carries `max_late_ms`, so a smaller
  lag is on record too. A delay in receiving the assistant's audio cannot be
  told apart from network latency and is not flagged. After a failed call
  hotato reads the call once (`GET /call/<id>`) and adds Vapi's own
  `endedReason` to it. Only the text report of `contract verify` shows that reason; JSON, files and `hotato prove` hold a fixed
  sentence. Every step has a timeout (`--replay-timeout`,
  default 10 s); nothing waits forever. Redirects and proxies are never
  followed.

In GitHub Actions, put the key in a repository secret:

```yaml
jobs:
  replay:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
      - run: pip install hotato
      - run: hotato contract verify contracts/ --replay --agent vapi:${{ vars.VAPI_ASSISTANT_ID }} --replay-allow-remote --format json
        env:
          VAPI_API_KEY: ${{ secrets.VAPI_API_KEY }}
```

Limits:

- This target is built from Vapi's published WebSocket documentation and tested
  against a local stand-in server. It has not been run against a live Vapi
  account, so start with one contract and `--replay-max-calls 1`.
- A live assistant is not deterministic. The same pinned call can pass on one
  run and fail on the next; one replay is one data point. Run it more than
  once for a rate.
- The pinned recording is the caller's side of one incident, not a
  conversation: the assistant starts the call fresh, so its greeting and the
  state of the dialogue at the barge-in moment may differ from the incident.
  The recording starts with the first caller frame; audio Vapi sends before
  that is not in it.
- Vapi's documentation does not list the control messages it sends on the
  socket. Hotato acts on one, `user-interrupted`, and keeps the others in the
  event log. If your assistant does not send it, audio Vapi has queued ahead
  of real time is not dropped on interruption.
- If the pinned recording is not 16 kHz it is resampled to 16 kHz for Vapi
  and the answer back to the contract's rate, with the repository's simple
  nearest-sample resampler.
- The assistant's own Vapi recording is not fetched; what is scored is what
  hotato heard on the socket.
- Retell offers no raw-audio transport (only browser WebRTC, phone or SIP),
  so a Retell agent is reached through a `ws://` bridge as before.

## ElevenLabs Agents (hosted)

```bash
export ELEVENLABS_API_KEY=...   # or run `hotato connect elevenlabs` once
hotato contract verify contracts/ --replay --agent elevenlabs:<agentId> --replay-allow-remote
```

For each contract hotato places one conversation on your ElevenLabs agent over
the Agents WebSocket, plays the pinned caller channel into it in real time,
records what the agent says back, and scores the new two-channel recording with
the same onset, label and policy as every other target. The pass or fail is the
agent's current behaviour, so a prompt or setting fix turns a red contract
green.

This target is built from ElevenLabs' published documentation, plus two rules
the documentation does not give that follow ElevenLabs' published JavaScript
client (`@elevenlabs/client` 1.42.1; see Timing and Limits), and tested on a
local stand-in server. It has not been run against a live ElevenLabs account.
Each replay is billed by ElevenLabs to your account. The pinned caller audio
leaves your machine.

- **The key** comes from `ELEVENLABS_API_KEY`, else from the credentials stored
  by `hotato connect elevenlabs`. It is sent only to the ElevenLabs API host in
  an `xi-api-key` header, and is never printed or written to a result. Without
  a key the command exits 2 with one line, before any request. So does a
  malformed agent id, and so does a key containing a space, a control character
  or a non-ASCII character (the message does not show the key).
- **`--replay-allow-remote` is required**, because the pinned caller audio
  leaves the machine. Without it the command exits 2 before any request.
- **How it connects.** Hotato asks for a signed URL with the key
  (`GET /v1/convai/conversation/get-signed-url?agent_id=...`) and dials it. A
  signed URL works for a private agent and for a public one, so hotato always
  uses it. The signed URL must be `wss://` on the API host, port 443, path
  `/v1/convai/conversation`; any other URL is refused and the contract is not
  scorable. It is never printed or stored. The default host is `api.elevenlabs.io`. For a regional
  account set `HOTATO_ELEVENLABS_REGION` to `us`, `eu`, `in` or `sg` (the hosts
  ElevenLabs documents: `api.us.elevenlabs.io`, `api.eu.residency.elevenlabs.io`,
  `api.in.residency.elevenlabs.io`, `api.sg.residency.elevenlabs.io`).
  `HOTATO_ELEVENLABS_API_BASE` points the target at a local stand-in and is
  accepted for loopback hosts only. Redirects and proxies are never followed.
- **Cost.** Every contract, and every variant under `--variants N`, is one
  billed conversation. The run prints how many it will place before the first
  one: pinned calls and variants together, and for `hotato ab` both agents.
  When `ab` compares a `vapi:` and an `elevenlabs:` agent, one total counts
  the calls on both. `--replay-max-calls N` (default 20) refuses, with exit 2
  and no call placed, a run that would place more.
- **Timing.** The caller side is the pinned recording (under `--variants`, the
  variant built from it). The agent's audio is queued when it arrives, played
  at real-time speed, and cleared on an `interruption` message; an `audio`
  message whose event id is below the interruption's id is dropped even if it
  arrives later, and one with the same id is played. ElevenLabs' documentation
  gives no rule relating the two ids: this one follows ElevenLabs' published
  JavaScript client, `@elevenlabs/client` 1.42.1, not the documentation. Hotato
  sends `{"type": "conversation_initiation_client_data"}` when the socket opens,
  as that client does. The clock starts as soon as the agent's
  `conversation_initiation_metadata` arrives, and the pin is resampled one frame
  at a time as it is sent. Agent audio that arrives between the metadata and the
  first caller frame is queued and played from the start of the recording (the
  receipt's `audio_before_first_frame` counts it). Answering the agent's `ping`
  with a `pong` carrying the same event id is done at once.
- **Audio formats.** The caller audio is sent in the format the agent's
  metadata names for its input, and the agent's audio is read in the format it
  names for its output: `pcm_8000`, `pcm_16000`, `pcm_22050`, `pcm_24000`,
  `pcm_44100`, `pcm_48000` or `ulaw_8000`. Any other format ends the call as
  not scorable, naming the format. A pin at another rate is resampled with the
  repository's simple nearest-sample resampler.
- **Echo.** With `--noise speakerphone_echo` the agent's own played audio is
  added to each caller frame before it is sent, and the receipt's `echo` block
  appears only for a run that did this.
- **What the receipt records.** Each result's `replay` block names the
  provider (`elevenlabs`), the transport (`elevenlabs.websocket`), the
  conversation id and agent id, that the caller side is the pinned recording,
  the agent's output format and the caller input format, how many chunks and
  interruptions arrived, how many audio messages were dropped by event id, how
  many arrived before the first caller frame, how many pings were answered, and the messages ElevenLabs sent (type and time only).
- **Failures.** A refused signed-URL request (HTTP 4xx or 5xx), no metadata
  within `--replay-timeout` (the reason names a `queue_status` message if
  ElevenLabs sent one), a socket that drops before the caller audio ends,
  a socket URL off the API host or with a malformed port, an unknown audio
  format, an agent that sends
  no sound at all, and a `client_error` message are each a not-scorable
  contract (exit 1) with a one-line reason. So is a call in which the machine
  running hotato falls more than 250 ms behind real time; the receipt's
  `max_late_ms` says how far behind it got. After a failed call hotato reads
  the conversation once (`GET /v1/convai/conversations/<id>`) and adds
  ElevenLabs' own status and termination reason to it. Only the text report of
  `contract verify` shows that reason; JSON, files and `hotato
  prove` hold a fixed sentence. Nothing waits forever. The conversation is always ended by closing the socket.

In GitHub Actions, put the key in a repository secret:

```yaml
      - run: hotato contract verify contracts/ --replay --agent elevenlabs:${{ vars.ELEVENLABS_AGENT_ID }} --replay-allow-remote --format json
        env:
          ELEVENLABS_API_KEY: ${{ secrets.ELEVENLABS_API_KEY }}
```

Limits:

- A live agent is not deterministic. The same pinned call can pass on one run
  and fail on the next; one replay is one data point.
- The pinned recording is the caller's side of one incident, not a
  conversation: the agent starts fresh, so its first message and the state of
  the dialogue at the barge-in moment may differ from the incident. Audio the
  agent sends before the metadata names its format is not in the recording.
- The documentation defines no end-of-conversation message, so hotato ends a
  call by closing the socket. Whether ElevenLabs stops billing at that moment
  is not confirmed by a live call.
- The message shapes, the signed-URL request and the header name are taken from
  the documentation, and the `interruption` event-id rule and the first message
  from ElevenLabs' published client; none has been checked against a live
  account. Start with one contract and
  `--replay-max-calls 1`.
- The agent's own ElevenLabs recording is not fetched; what is scored is what
  hotato heard on the socket.
- The conversation-initiation message is sent empty: no override (a different
  first message, a dynamic variable) is sent. The agent runs with its dashboard
  configuration.

## From Python

`hotato.sdk.replay` runs the same replay in-process and returns the scored
result:

```python
from hotato.sdk import replay

result = replay("contracts/", "livekit:ws://127.0.0.1:7880", timeout=30)
print(result.passed)
for c in result.results:
    print(c.id, c.passed, c.not_scorable_reason, (c.replay or {}).get("recording"))
```

Its arguments are the CLI's: `agent` is `--agent`, and `out_dir`, `seed`,
`pace`, `frame_ms`, `timeout`, `allow_remote` and `max_calls` are the
`--replay-*` flags.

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
- LiveKit, Pipecat, Vapi and ElevenLabs targets run in real time: the agent runs on a wall
  clock, so `--replay-pace` does not apply to them. Their recordings carry
  the transport's real timing and are not byte-identical from run to run.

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

The Action's default install carries no optional extras. For a `livekit:` or
`pipecat:` target, use the job steps under [LiveKit Agents](#livekit-agents)
or [Pipecat](#pipecat), which install the extra.

`hotato prove --contracts DIR --replay-agent TARGET` runs the contracts lane
the same way; its claim scope is then `test_suite` (a test executed against
the agent), not `captured_evidence`.

This is how a setting change from `hotato check --platform` is proven: pin
the incident, change the setting [FIX.md](FIX.md) names, and run
`prove --replay-agent` against the changed agent. It stays red until the
change works.

## Variants: does the fix hold beyond one call

One replay shows the fix works on one exact recording. `--variants N` builds
N simulated callers from the pinned real call and runs the agent against each:

```bash
hotato prove --contracts contracts/ --replay-agent 'cmd:python agent.py --replay' --variants 8
```

Each variant changes only the caller's timing, and the label and limits stay
the pinned ones:

| kind | what changes |
|---|---|
| `onset_shift` | the caller starts 100-400 ms earlier or later |
| `turn_shorter` | the caller's turn is cut short (a shorter "mm-hm") |
| `turn_longer` | the caller talks on for 0.5-1.5 s more, over the agent |
| `mid_pause` | a 150-500 ms pause inside the caller's turn |
| `line_noise` | white or pink noise at 10-25 dB SNR |

The kinds cycle in that order. The same contract and `--variants-seed` give
the same variants and a byte-identical proof.json. Variant audio is synthetic
stimulus built from the real caller channel (no new voice engine), never
evidence about a caller.

Worked example, the bundled demo call pinned and replayed against a fixed agent:

```
  lane       verdict  counts
  contracts  pass     contracts=1 passed=1 failed=0 tampered=0 refused=0 assertions_failed=0
  variants   pass     variants=8 scored=7 held=7 failed=0 not_scorable=1
variants: held on 7 of 7 scored variants (1 not scorable: v05 line_noise, agent not talking at caller onset)
```

A variant the scorer cannot judge is `not_scorable`, listed in the headline
and never counted as a failure. The lane fails (exit 1) only on a scored
variant that did not hold; each is listed with its reason (for example
`agent talked over the caller for 2.49 s, limit 1.5 s`). A run where no
variant could be scored is inconclusive (exit 2). `--variants` needs
`--contracts` and `--replay-agent`. The lane sits in proof.json as
`lanes[].lane == "variants"` with `counts` (`variants`, `scored`, `held`,
`failed`, `not_scorable`), `mode: "replay"`, and a `variants` array of rows
(`contract`, `id`, `kind`, `params`, `onset_sec`, `caller_sha256`, `held`,
`scored`, `why`, `measurement`).

### Acoustic scenes: `--noise`

`--noise babble,tv,wind,speakerphone_echo` layers one named acoustic scene on
each variant, taking the names in turn (variant 1 gets the first, variant 2 the
second, and so on). It needs `--variants N`, and works on `hotato prove`,
`hotato ab` and `hotato improve` (MCP: the `noise` argument). Every scene is
synthesized from the seed in code, with no recordings and no downloads, so
the same contract and seed give the same audio. The caller's onset stays where
the variant puts it.

```bash
hotato prove --contracts contracts/ --replay-agent 'cmd:python agent.py --replay' \
  --variants 8 --noise babble,tv,wind,speakerphone_echo
```

| scene | what is added to the caller channel | drawn per variant |
|---|---|---|
| `babble` | cafe chatter: 5-8 streams of noise shaped to 300-3400 Hz, each switched on and off and modulated at 3-6 Hz | SNR 6-18 dB |
| `tv` | a TV or radio: speech-band modulated noise plus a quiet tonal bed, 14 dB under the talk | SNR 8-20 dB |
| `wind` | low-passed noise with slow gusts at 0.2-1 Hz | SNR 5-18 dB |
| `speakerphone_echo` | the agent's own audio, fed back into the caller channel late and quiet | delay 40-150 ms, level -12 to -25 dB |

SNR is the caller's active-speech level against the scene's level (the same
measure `line_noise` uses). A scene is scaled down together with the caller if
the sum would pass full scale, so nothing clips.

`speakerphone_echo` is applied inside the replay, frame by frame, because it
needs what the agent said a moment ago: each caller frame is sent with the
agent's earlier output added, and the recorded caller channel holds that mix
(for `vapi:` and `elevenlabs:`, remixed at the contract's own sample rate).
That makes it the test for false barge-in from the agent hearing itself. It
needs a `cmd:`, `ws://`, `vapi:` or `elevenlabs:` target (a LiveKit or Pipecat target takes the
whole call at once, and the run is refused with exit 2). A delay shorter than one
replay frame is raised to one frame, and the delay used is the one recorded.

Each row in the `variants` array then carries `scene` and, in `params`,
`noise_scene` with the scene name and its `snr_db` (or `delay_ms` and
`atten_db`). A name that is not a scene is a usage error (exit 2) that lists
the valid names. Without `--noise` nothing changes.

## What replay proves, and what it does not

- **It proves** that the agent you pointed `--agent` at, given this
  incident's caller audio on this timeline, now meets the contract's label
  and policy, measured on a recording made in this run.
- **The agent must start in the incident's state.** The bundle holds the
  clipped window around the moment (a few seconds before the onset, and
  after). An agent that needs earlier conversation to reach that state
  (mid-answer when the caller barges in) has to be set up for it, for
  example by starting its reply on the first frame. The hello and the
  environment carry the onset to help. On a `livekit:` or `pipecat:` target
  the recording starts with the first caller frame: anything the agent says
  before it (a greeting as it joins) is not in the recording.
- **An agent that starts late misses the moment.** The caller speaks at the
  saved time and does not wait. If the agent has not started by then, a `yield`
  test is not scorable and a `hold` test fails: neither says how the agent takes an
  interruption. A longer `--replay-timeout` does not move the caller. Let the
  agent begin sooner, or save the moment again from the full recording with
  more of the call before it: with `--pre 4`, `hotato contract create` keeps 4
  seconds instead of 2, if the recording has them.
- **Replay feeds audio, not a network.** A bridge decides how faithfully it
  reproduces the carrier, codec and latency of the real call. A
  `cmd:` agent runs without them. A `livekit:` or `pipecat:` target goes
  through the stack's own transport, so that transport's latency is in the
  recording; the telephone carrier is not.
- **One replay is one data point** for a non-deterministic agent. Run it more
  than once, or fold it into `hotato prove --before --after` for a rate.
- **Diarized-mono contracts cannot be replayed**: there is no separate caller
  channel. They report not scorable under `--replay`.
- **The stimulus is still media-bound.** If the bundle's audio was replaced
  after the contract was created, the contract is reported tampered and
  fails, whatever the agent does.

## Read more

- [`docs/CONTRACTS.md`](CONTRACTS.md#two-lanes-same-command-two-different-proofs): the frozen lane and the fresh lanes
- [`docs/RECAPTURE.md`](RECAPTURE.md): a fresh recording by hand, for stacks replay does not reach
- [`docs/CI.md`](CI.md): the root Action
