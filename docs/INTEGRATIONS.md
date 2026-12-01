# Provider integrations: ElevenLabs, Deepgram, Telnyx

This page covers three providers and how each one gets calls into hotato:
which environment variables to set and the first command to run. ElevenLabs
Agents calls are pulled from its API. Deepgram Voice Agent sessions are
imported from files the agent writes itself. Telnyx calls are pulled from
its recordings API, or placed outbound next to Twilio. Every path ends in the
same offline scoring. The endpoint details for every stack are in
[ADAPTER-STATUS.md](ADAPTER-STATUS.md).

All three can write a **call record**: a `hotato.call-record.v1` JSON file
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
hotato pull --stack elevenlabs --since 7d --allow-mono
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
hotato ingest --stack deepgram --event events.jsonl --stereo call.wav --keep calls/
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
hotato pull --stack telnyx --since 1d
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
