# Capture adapters: score your own call

The fastest path to real value: point Hotato at a real dual-channel call from
your stack. Each adapter gets a two-channel recording (caller on channel 0,
agent on channel 1) into Hotato: Vapi, Retell, and Twilio download it with your
API key; LiveKit and Pipecat record it inside your own infra. Every adapter
then runs the same scorer the bundled battery uses.

Two entry points, one shared implementation (single-sourced in `hotato.capture`):

```bash
# installed (recommended)
hotato capture --stack vapi --call-id <id>          # + VAPI_API_KEY
hotato setup   --stack livekit                       # scaffold the recording config

# or run the standalone adapter file from a checkout
PYTHONPATH=src python adapters/vapi_capture.py --call-id <id>
```

## One command per stack

| Stack | How Hotato gets the two channels | Command |
| --- | --- | --- |
| **Vapi** (flagship) | Downloads the call's stereo recording. API key only. | `hotato capture --stack vapi --call-id <id>` |
| **Retell** | Downloads the call's multi-channel recording. API key only. | `hotato capture --stack retell --call-id <id>` |
| **Twilio** | Downloads the dual-channel media (`.wav?RequestedChannels=2`). | `hotato capture --stack twilio --recording-sid RE...` |
| **LiveKit** | `HotatoReporter` in your agent writes the two-channel session WAV. | `hotato setup --stack livekit`, then `hotato check hotato-output/livekit-*/livekit-*.wav` |
| **Pipecat** | `HotatoObserver` on your pipeline task writes the two-channel session WAV. | `hotato setup --stack pipecat`, then `hotato check hotato-output/pipecat-*/session.wav` |

`--stack {vapi,twilio,livekit,pipecat,retell}`. Every stack also accepts an
already-captured file via `--stereo file.wav` (caller on ch0) or
`--caller a.wav --agent b.wav`, so you can score any recording you already have.

### Vapi: near-zero friction

```bash
export VAPI_API_KEY=<your private key>
hotato capture --stack vapi --call-id <call-id> --expect yield
```

Under the hood: `GET https://api.vapi.ai/call/<id>` returns the call's separate
customer and assistant recordings (`artifact.recording.mono`, else the presigned
fields); Hotato merges them with the customer on channel 0, so the order is known.
A call without them uses `artifact.recording.stereoUrl` (a 2-channel WAV; Vapi does
not document which party is on which channel, so the report states the mapping it
used and warns when the recording looks swapped), then `artifact.presignedStereoUrl`,
then the deprecated `artifact.stereoRecordingUrl` and `call.stereoRecordingUrl`.
The only network is the direct download from Vapi to your machine.

### Retell: near-zero friction

```bash
export RETELL_API_KEY=<your api key>
hotato capture --stack retell --call-id <call-id> --expect yield
```

Under the hood: `GET https://api.retellai.com/v2/get-call/<call-id>` (Bearer auth)
returns per-party recordings once the call ends. Hotato prefers
`scrubbed_recording_multi_channel_url` (PII scrubbed), falls back to
`recording_multi_channel_url`, and validates the downloaded WAV has exactly
2 channels. The plain mono `recording_url` is rejected by default because a mono
mix cannot attribute talk-over to caller vs agent; `--allow-mono` (adapter) or
`HOTATO_ALLOW_MONO=1` (CLI) opts into scoring it as clearly degraded.

### Twilio: turn on dual-channel first

```bash
# 1) record dual-channel:  record-from-answer-dual / RecordingChannels=dual
# 2) then:
export TWILIO_ACCOUNT_SID=AC...  TWILIO_AUTH_TOKEN=...
hotato capture --stack twilio --recording-sid RE... --expect yield
```

`GET .../Accounts/<sid>/Recordings/<RE...>.wav?RequestedChannels=2` (HTTP Basic
auth); appending `?RequestedChannels=2` is Twilio's documented way to request the
dual-channel media. If dual-channel is unavailable Twilio returns `400 Bad
Request` and Hotato stops with a clear message (mono cannot attribute talk-over)
unless you pass `--allow-mono`. Twilio documents the channel order only for
conferences (first participant to join on the first channel;
twilio.com/docs/voice/api/recording). For two-party calls Hotato assumes
caller=ch0, agent=ch1, which Twilio does not document; if caller and agent look
swapped, add `--caller-channel` / `--agent-channel`.

### LiveKit: capture two tracks, then score

`hotato setup --stack livekit` prints the one-line `HotatoReporter` integration.
Without session recording, RoomComposite mixes both parties into one channel, so
run two audio-only Track egresses (one per participant; recipe in
`docs/integrations-pipecat-livekit.md`), convert to WAV, and score:

```bash
hotato capture --stack livekit --caller caller.wav --agent agent.wav --onset <sec>
```

`adapters/livekit_capture.py` also carries an inline `AgentSession` live-capture
template with three `# ADJUST:` points for recording in-process.

### Pipecat: a 2-channel recorder you drop in

`hotato setup --stack pipecat` prints the one-line `HotatoObserver` integration,
which writes `[caller, agent]` as a two-channel `session.wav`. The in-process
template in `pipecat_capture.py` uses `AudioBufferProcessor(num_channels=2)`. Then:

```bash
hotato capture --stack pipecat --stereo captured.wav --expect yield
```

`adapters/pipecat_capture.py` has the same recorder wired into a live pipeline
template.

### Inside your existing tests

A Pipecat eval or a LiveKit Agents audio test can capture the session per
party and assert the turn-taking checks with one added line
(`hotato.integrations.pipecat.turn_taking`, `hotato.integrations.livekit.assert_turn_taking`):
[`docs/integrations-pipecat-livekit.md`](../docs/integrations-pipecat-livekit.md).

## One-command demo (offline)

Prove the capture-then-score loop before wiring anything. `--demo` copies a bundled
two-channel reference and runs it through the scorer:

```bash
hotato capture --stack vapi   --demo
hotato capture --stack twilio --demo
hotato capture --stack livekit --demo
hotato capture --stack pipecat --demo
hotato capture --stack retell --demo
# or the standalone file:  PYTHONPATH=src python adapters/vapi_capture.py --demo
```

Each prints the three timing signals and a verdict, and exits `0`.

## Separated channels are the required input

Separated caller/agent channels are the required input for attributable overlap
measurement. They preserve who spoke on which track. Speech activity is still
measured by Hotato's configured VAD thresholds and remains frame-inspectable
with `--dump-frames`.

- **channel 0 = caller**, **channel 1 = agent**.
- Turn on dual-channel / stereo / separate-track recording wherever you configure
  it. Most stacks and telephony providers support it.
- Keep the two parties split all the way to the WAV, and every overlap number
  stays attributable to the right party.

## Install the optional stack

The core scorer, plus Vapi, Retell and Twilio capture, are stdlib-only (HTTP via
`urllib` and your API key). The live LiveKit and Pipecat capture path needs your
framework, imported lazily and only on the live path:

```bash
pip install 'hotato[livekit]'   # livekit + livekit-agents
pip install 'hotato[pipecat]'   # pipecat-ai
# vapi, retell and twilio need no extra dependency:  uvx 'hotato[vapi]' resolves to core.
```

## Scope

Same as the rest of the tool: it measures the timing of turn-taking (`did_yield`,
`seconds_to_yield`, `talk_over_sec`) from speech energy over time. Each adapter's
exact API basis and last-verified date: [`docs/ADAPTER-STATUS.md`](../docs/ADAPTER-STATUS.md).
See the top-level `README.md` and `METHODOLOGY.md` for the method.
