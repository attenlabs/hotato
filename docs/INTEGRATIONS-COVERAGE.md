# Voice platform coverage

This page lists the voice platforms hotato covers and how a call on each one
gets into hotato. It covers agent platforms, telephony and contact-centre
(CCaaS) systems, and realtime speech APIs. Each row says how calls arrive and
whether the two voices come on separate channels. hotato's timing scores need
separate channels; one mixed channel can still be analyzed, but
its timing is only indicative.

Commands and environment variables for each platform are in
[INTEGRATIONS.md](INTEGRATIONS.md) and [ADAPTER-STATUS.md](ADAPTER-STATUS.md).

## How a call gets in

- **pull**: `hotato connect <stack>`, then `hotato scan --from <stack>`.
  hotato lists recent calls through the platform's API and downloads each
  recording (plus a call record where the platform returns a transcript).
- **live hook**: realtime speech APIs keep no recording. Your client passes
  each WebSocket message to `hotato.realtime_hooks.RealtimeRecorder`, which
  builds a two-channel recording on one timeline and scores it at the end.
- **in your infra**: the agent framework runs on your servers, so hotato
  records it there (`hotato connect --setup <name>`, the
  [LiveKit reporter](livekit-reporter.md), the
  [Pipecat observer](pipecat-observer.md)).
- **phone number**: the platform has no public recording API. Call the
  agent's phone number from a dual-channel Twilio or Telnyx call, or record
  it on a SIP trunk you own, then pull that recording. Exported recordings can
  also be scored
  directly (`hotato check call.wav`).

## Coverage table

Channels: **dual** means separate caller and agent channels in a documented
order. **mixed** means one channel, or two channels in an undocumented order.
Treat timing as indicative until the channel order is known.
Mixed stacks require `--allow-mono` for `monitor run`.
For `scan --from`, Bland, ElevenLabs, Synthflow, Millis and Cartesia imply it;
the other mixed stacks require it explicitly.

| Platform | hotato | Channels |
|---|---|---|
| Vapi | pull `vapi` | dual |
| Retell | pull `retell` | dual |
| ElevenLabs Agents | pull `elevenlabs` | mixed |
| LiveKit | in your infra | dual |
| Pipecat | in your infra; Pipecat Cloud by pull `daily` | dual / mixed |
| Bland | pull `bland` | mixed |
| Synthflow | pull `synthflow` | mixed |
| Twilio | pull `twilio`, Python `hotato.drive` | dual |
| Plivo | pull `plivo` | mixed (stereo, order undocumented) |
| Daily | pull `daily` | mixed |
| OpenAI Realtime (and SIP) | live hook `openai-realtime`; SIP calls by phone number | dual |
| Deepgram Voice Agent | live hook `deepgram`; file import `ingest --stack deepgram` | dual |
| Gemini Live | live hook `gemini-live` | dual |
| Grok Voice (xAI) | live hook `xai-realtime` | dual |
| Genesys Cloud | pull `genesys` | mixed |
| Amazon Connect | pull `amazon-connect` | dual |
| Dialogflow CX | pull `dialogflow-cx` | mixed |
| Google CES / Gemini Enterprise for CX | pull `dialogflow-cx` for Conversational Agents (Dialogflow CX) agents; otherwise phone number | mixed |
| Kore.ai | pull `kore` | mixed |
| Five9 | phone number | dual |
| NICE CXone | phone number | dual |
| Cisco Webex | phone number | dual |
| Sierra | phone number | dual |
| Decagon | phone number | dual |
| Salesforce Agentforce | phone number | dual |
| IBM watsonx | phone number | dual |
| Amelia | phone number | dual |
| Leaping | phone number | dual |

hotato also pulls Telnyx (dual), Ultravox, Vocode, Millis and Cartesia
(mixed).

Ingestion standards: OpenTelemetry traces ([OTEL-VOICE-CONVENTIONS.md](OTEL-VOICE-CONVENTIONS.md)) feed the say-do assertions without audio. Any
two-channel WAV, from SIP or any other source, scores with `hotato check`.

## Unconfirmed fields

These fields are read the way the provider's reference describes, but no live
response has been checked. A pull that hits a different shape stops with a
clear error instead of guessing.

- **Amazon Connect**:
  - `TimeRange.Type` is sent as `INITIATION_TIMESTAMP`.
  - Contacts are kept when `Channel` is `VOICE`.
  - The values of `Recordings[].Status`, `MediaStreamType` and
    `StorageType`.
  - The `Location` format (`bucket/key` or `s3://bucket/key` are both
    accepted).
  - Contact Lens transcripts are not pulled: realtime segments are kept for
    only 24 hours.
- **Genesys Cloud**:
  - The keys of the `mediaUris` map.
  - Which regional API hosts exist (the allowlist accepts `api.` hosts under
    Genesys Cloud's domains).
  - The transcript JSON shape, so no Genesys call record is written.
- **Ultravox**:
  - The recording's channel layout and whether it redirects.
- **Dialogflow CX**:
  - Cloud Storage object fields other than `name`.
  - The audio export path when its pattern does not start with the
    conversation id (set `DIALOGFLOW_AUDIO_PREFIX`).
- **Gemini Live**:
  - The `inlineData` and `functionCalls` field names in live server
    messages.
- **Plivo**:
  - The transcript shape, so no Plivo call record is written.
  - Which party is on which stereo channel.
- **Kore.ai**:
  - The recording file's media format and channel count.
- **Daily**:
  - The transcript access link field (`link` or `download_link`; both are
    read).
