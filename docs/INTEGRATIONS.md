# Provider integrations

This page shows how calls from each voice provider get into hotato: which
environment variables to set and the first command to run.

- ElevenLabs Agents calls are pulled from its API.
- Deepgram Voice Agent sessions are imported from files the agent writes
  itself.
- Telnyx calls are pulled from its recordings API, or placed outbound next to
  Twilio.
- Ultravox, Vocode, Daily (and Pipecat Cloud), Plivo, Genesys Cloud, Amazon
  Connect, Dialogflow CX and Kore.ai calls are pulled from their APIs.
- Sessions on OpenAI Realtime, xAI's Grok Voice, Gemini Live and Deepgram are
  recorded live, from the messages your own client already handles.

Every path ends in the same offline scoring. The endpoint details for every
stack are in [ADAPTER-STATUS.md](ADAPTER-STATUS.md). Which platforms other
testing tools list, and how each one reaches hotato, is in
[INTEGRATIONS-COVERAGE.md](INTEGRATIONS-COVERAGE.md).

Each of these providers can write a **call record**: a `hotato.call-record.v1` JSON file
beside the audio, named `<audio>.call.json`. It holds the call id, agent id,
status, start time and duration, the transcript under `transcript.segments`
(`role` `caller`/`agent`, `text`, `start` in seconds), tool or function
calls, and the provider's own fields. `authority` says where it came from:
`provider_reported` (the provider's API) or `client_event_log` (your agent's
log). A turn's `end` stays `null` when the provider reports only its start.
The record is a transcript file, so `hotato assert run --transcript
<audio>.call.json` reads it directly.

## ElevenLabs Agents

| Variable | Needed for |
| --- | --- |
| `ELEVENLABS_API_KEY` | every call (header `xi-api-key`) |
| `ELEVENLABS_AGENT_ID` | optional: list one agent's conversations only |

```bash
hotato connect elevenlabs --api-key "$ELEVENLABS_API_KEY" --agent-id AGENT_ID
hotato scan --from elevenlabs --since 7d --allow-mono
```

`pull` lists conversations (following `next_cursor` across pages), downloads
each one's audio, and writes the transcript and metadata as the call record.
If the record fetch fails, the audio is still kept and the pull entry
carries `record_error`.

ElevenLabs serves one combined MP3 per conversation, with no separate caller
and agent channels. That is why `--allow-mono` is required, and timing on it
is indicative only. The file is saved as `.mp3`, and hotato reads it
through ffmpeg.

## Deepgram Voice Agent

Deepgram has no call history API: the Voice Agent is a live WebSocket, and
nothing about a session is stored on Deepgram's side to list or download. So
hotato does not pull Deepgram calls. It imports a session from what the
agent process itself recorded:

1. **The audio**, on the agent's own clock: the caller's microphone stream
   and the agent's playback stream. Pass one two-channel WAV (caller on
   channel 0, agent on channel 1) with `--stereo`, or two mono WAVs at the
   same sample rate with `--caller` and `--agent`.
2. **The event log**: the server messages the agent received (`Welcome`,
   `ConversationText`, `UserStartedSpeaking`, `AgentStartedSpeaking`,
   `AgentAudioDone`, `FunctionCallRequest`, `Error`, `Warning`), one JSON
   object per line. Deepgram's messages carry no timestamp, so add one per
   line: `t_sec` (seconds from the start of the recording), or `timestamp`
   (epoch seconds, epoch milliseconds, or ISO 8601). The message can sit at
   the top level of the line or under `message`.

No variables are needed.

```bash
hotato monitor run --webhook --stack deepgram --event events.jsonl --stereo call.wav --keep calls/
```

This writes `calls/deepgram__<request_id>.wav` and its call record, which
includes the `AgentStartedSpeaking` latencies. It then scans the WAV for
candidate moments. Nothing touches the network. More detail is in
[INGEST.md](INGEST.md).

## Telnyx

| Variable | Needed for |
| --- | --- |
| `TELNYX_API_KEY` | every call (Bearer) |
| `TELNYX_CONNECTION_ID` | `drive` only: the TeXML Application id the call is placed through |
| `HOTATO_DRIVE_TO_NUMBER`, `HOTATO_DRIVE_FROM_NUMBER` | `drive` only, or `--to` / `--from` |

Pull recordings you already have:

```bash
hotato connect telnyx --api-key "$TELNYX_API_KEY"
hotato scan --from telnyx --since 1d
```

Record calls with `RecordingChannels=dual` (TeXML) or `record_channels=dual`
(Call Control). hotato downloads the WAV and checks that it has 2 channels.
A single-channel recording is refused unless you pass `--allow-mono`. If the
parties come out swapped, score with `--caller-channel 1 --agent-channel 0`.

Place an outbound test call, next to Twilio:

```bash
hotato drive caller.scenario.json --stack telnyx --to +15551230000 \
    --from +15559870000 --connection-id "$TELNYX_CONNECTION_ID" --yes
```

The scenario's caller script is sent as inline TeXML to
`POST /v2/texml/calls/{connection_id}`, recorded dual-channel. hotato then
waits for the call to end, pulls the recording and scores it. Each run bills
one phone call. `--yes` (or `HOTATO_DRIVE_OPT_IN=1`) is the required
opt-in. More detail is in [DRIVE-A-CALL.md](DRIVE-A-CALL.md).

## More platforms pulled from their APIs

Every platform below works the same way. Set the variables (or pass the
flags where the CLI has them), then run `hotato connect <stack>`, which checks
the credentials and saves them in `~/.hotato/connections.json` (mode 0600).
Then run `hotato scan --from <stack>`. To fetch one call by its id, add
`--call-id ID`.

Most of these platforms do not document which party is on which channel, so
their recordings score as one mixed channel. That needs `--allow-mono`, and
the timing is indicative. Amazon Connect is the exception: it documents a
stereo layout, so its recordings are checked for two channels and scored as
dual.

| Stack | Variables | Channels | Call record |
|---|---|---|---|
| `ultravox` | `ULTRAVOX_API_KEY` (header `X-API-Key`); optional `ULTRAVOX_AGENT_ID` | mixed | yes: messages with times, tool calls |
| `vocode` | `VOCODE_API_KEY` (Bearer) | mixed (MP3) | yes: transcript as one segment, no roles |
| `daily` | `DAILY_API_KEY` (Bearer) | mixed (MP4/M4A) | yes: WebVTT transcript cues, no roles |
| `plivo` | `PLIVO_AUTH_ID`, `PLIVO_AUTH_TOKEN` (Basic) | mixed (stereo, order undocumented) | no |
| `genesys` | `GENESYS_CLIENT_ID`, `GENESYS_CLIENT_SECRET`; optional `GENESYS_API_HOST` (for example `api.mypurecloud.ie`) | mixed | no |
| `amazon-connect` | `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_REGION`, `AMAZON_CONNECT_INSTANCE_ID`; optional `AWS_SESSION_TOKEN` | dual | yes: agent, timings, recording participant |
| `dialogflow-cx` | `GOOGLE_OAUTH_ACCESS_TOKEN`, `DIALOGFLOW_AGENT` (`projects/P/locations/L/agents/A`); for audio `DIALOGFLOW_AUDIO_BUCKET`, optional `DIALOGFLOW_AUDIO_PREFIX` | mixed | yes: request and response utterances |
| `kore` | `KORE_API_KEY` (header `x-api-key`), `KORE_PROJECT_ID`; optional `KORE_BASE_URL` | mixed | yes: transcript turns |

```bash
export ULTRAVOX_API_KEY=...
hotato connect ultravox
hotato scan --from ultravox --since 7d --allow-mono

export AWS_ACCESS_KEY_ID=... AWS_SECRET_ACCESS_KEY=... AWS_REGION=us-east-1
export AMAZON_CONNECT_INSTANCE_ID=...
hotato connect amazon-connect
hotato scan --from amazon-connect --since 1d
```

Platform notes:

- **Daily / Pipecat Cloud**: Pipecat Cloud bots record in Daily rooms, so
  their calls are pulled with the `daily` stack. A raw-tracks recording (one
  file per participant) is refused with the reason. Download its tracks and
  score them with `hotato capture --caller caller.wav --agent agent.wav`.
- **Plivo**: searches the last 7 days by default. `--since` reaches back at
  most 30 days, the API's limit.
- **Genesys Cloud**: uses an OAuth client-credentials client. Only `api.`
  hosts under Genesys Cloud's own domains are accepted, so the secret never
  goes anywhere else. A recording that is still uploading is skipped with
  its state.
- **Amazon Connect**: requests are signed with AWS Signature Version 4. The
  IAM identity needs `connect:SearchContacts`, `connect:DescribeContact`,
  `s3:GetObject` on the recordings bucket and `kms:Decrypt` on its key. The
  customer is on the left channel and the agent on the right, which is
  hotato's default order. An IVR or bot recording puts the customer on the
  right: score it with `--caller-channel 1 --agent-channel 0`.
- **Dialogflow CX**: the access token comes from
  `gcloud auth print-access-token` and lasts about an hour. Audio is read from
  the agent's audio export bucket. A `.mulaw` export is decoded to a 16-bit
  WAV. An OGG export cannot be scored.
- **Kore.ai**: downloads the session's `mixed` recording file. Its media
  link carries its own token, so the API key is not sent with it.

The console (`hotato cloud`) saves keys for these platforms on its Settings
page. A platform that needs several values takes them in one field, joined
with colons in the order the field's hint shows: for example
`AUTH_ID:AUTH_TOKEN` for Plivo, or
`ACCESS_KEY_ID:SECRET_ACCESS_KEY:REGION:INSTANCE_ID` for Amazon Connect.

## Realtime speech APIs: live hooks

OpenAI Realtime, xAI's Grok Voice Agent API, Gemini Live and the Deepgram
Voice Agent API are live WebSockets. They keep no recording to pull. Your
client already sends the caller's audio and receives the agent's audio and
turn events, so hand each message to a recorder:

```python
from hotato.realtime_hooks import RealtimeRecorder

rec = RealtimeRecorder("openai-realtime", out_dir="hotato-output")
# protocols: openai-realtime, xai-realtime, gemini-live, deepgram

await ws.send(json.dumps(msg)); rec.client_event(msg)      # every message sent
msg = json.loads(await ws.recv()); rec.server_event(msg)   # every message received

report = rec.finish()   # writes session.wav, events.jsonl, session.call.json,
                        # turn-taking.json, summary.txt; returns the report
```

Deepgram sends audio as binary frames. Pass those with
`rec.caller_audio(pcm)` and `rec.agent_audio(pcm)`, and the JSON messages with
`client_event` / `server_event`.

How the recording is built:

- **Caller (channel 0)**: each chunk is placed at the time it was sent. A
  chunk sent within 0.2 s of the previous one's end is appended straight
  after it, so send jitter does not open gaps.
- **Agent (channel 1)**: each chunk is placed where a client that plays
  audio as it arrives would play it.
- **Interruptions**: when the server reports one (`speech_started`,
  `interrupted`, `UserStartedSpeaking`) or the client truncates the agent's
  item, audio still queued is dropped, the way a client flushes its playback
  buffer. On OpenAI and xAI, later audio for the interrupted item is ignored
  too.
- **Audio formats**: PCM16 at the rate in the session, and on OpenAI and xAI
  also G.711 u-law and A-law (`audio/pcmu`, `audio/pcma`, or the earlier
  `g711_ulaw`, `g711_alaw`), decoded to PCM16.
- **Exact playback**: if your client taps what the speaker actually played,
  pass `agent_audio(pcm, rate, t_sec=..., queued=False)` instead.
- **Content**: transcripts go into the call record (`include_content=False`
  leaves them out). Function arguments are never stored.

To score a session later, log each message as a JSONL line
`{"dir": "client"|"server", "t_sec": .., "event": {..}}`, then run
`hotato.realtime_hooks.replay("openai-realtime", open("session.jsonl"))`.
Binary audio can be logged as `{"dir": .., "t_sec": .., "audio_b64": ..,
"sample_rate": 16000}`.

A call into OpenAI's SIP interface arrives over the phone network. Record and
pull it on the telephony side (Twilio, Telnyx or Plivo, two channels), and use
the live hook on the sideband WebSocket for its events.
