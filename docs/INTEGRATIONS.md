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
The record is a plain JSON transcript file you can read next to the score.

## Hosted Vapi and Retell: proving a fix

Without replay, `hotato prove --contracts contracts/` re-scores the recording a contract was pinned from.

On Vapi, add `--replay-agent vapi:<assistantId> --replay-allow-remote` with your
key in `VAPI_API_KEY`: it replays the pinned caller against your assistant and
scores the new call. Each replay is a paid Vapi call, and the caller audio is
sent to Vapi. It was tested on a local stand-in, not a live account
([REPLAY.md](REPLAY.md#vapi-hosted)).

On Retell, make the change, place the call again, pull the new recording
(`hotato scan --from retell --call-id NEW_CALL_ID`), and pin it as a new contract
with the same limits ([RECAPTURE.md](RECAPTURE.md)).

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
and agent channels. On this stack `scan --from` implies `--allow-mono`, and timing on it
is indicative only. The ElevenLabs API reference for `GET /v1/convai/conversations/{id}/audio` lists the conversation id as its only parameter and describes no per-party channels or stereo option (checked 8 Dec 2026); if that changes, the pull can write a two-channel file. The file is saved as `.mp3`, and hotato reads it
through ffmpeg.

## Deepgram Voice Agent

Deepgram has no call history API: the Voice Agent is a live WebSocket, and
nothing about a session is stored on Deepgram's side to list or download. So
hotato does not pull Deepgram calls. Record the session in the agent process
instead: the caller's microphone stream and the agent's playback stream, on
the agent's own clock, as one two-channel WAV (caller on channel 0, agent on
channel 1). Then score it:

```bash
hotato check call.wav
```

Nothing touches the network.

## Telnyx

| Variable | Needed for |
| --- | --- |
| `TELNYX_API_KEY` | every call (Bearer) |
| `TELNYX_CONNECTION_ID` | load tests that place calls through Telnyx: the TeXML Application id |
| `connection_id` argument | the same id for Python `hotato.drive.place_call_telnyx`, which does not read the variable |
| `to_number`, `from_number` arguments | Python `hotato.drive` only, not CLI options and not environment variables |
| `HOTATO_DRIVE_OPT_IN=1` | the one environment variable `hotato.drive` reads: it refuses to place a billable call without it |

Pull recordings you already have:

```bash
hotato connect telnyx --api-key "$TELNYX_API_KEY"
hotato scan --from telnyx --since 1d
```

Record calls with `RecordingChannels=dual` (TeXML) or `record_channels=dual`
(Call Control). hotato downloads the WAV and checks that it has 2 channels.
A single-channel Telnyx recording is refused even with `--allow-mono`. If the
parties come out swapped, use `hotato check call.wav --caller-channel right`.

## More platforms pulled from their APIs

Every platform below works the same way. Set the variables (or pass the
flags where the CLI has them), then run `hotato connect <stack>`, which checks
the credentials and saves them in `~/.hotato/connections.json` (mode 0600).
Then run `hotato scan --from <stack>`. To fetch one call by its id, add
`--call-id ID`.

All eight except Amazon Connect need `--allow-mono` because the channel
order is undocumented. The flag permits the download; it does not downmix
the file. The folder report scores the channels it finds. Treat timing as
indicative until you confirm who is on each channel. Amazon Connect
documents its stereo layout and its recordings are checked for two channels.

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
  score them with `hotato check` once you have joined the two tracks into one two-channel WAV.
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
  right: use `hotato check call.wav --caller-channel right`.
- **Dialogflow CX**: the access token comes from
  `gcloud auth print-access-token` and lasts about an hour. Audio is read from
  the agent's audio export bucket. A `.mulaw` export is decoded to a 16-bit
  WAV. An OGG export cannot be scored.
- **Kore.ai**: downloads the session's `mixed` recording file. Its media
  link carries its own token, so the API key is not sent with it.

A platform that needs several values takes them in one field, joined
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
