# Voice platform coverage

This page answers one question: for every voice platform that five other
voice-agent testing tools (Coval, Cekura, Hamming, Roark, Bluejay) list as an
integration, how does a call on that platform get into hotato? It covers
agent platforms, telephony and contact-centre (CCaaS) systems, and realtime
speech APIs. Each row says how calls arrive and whether the two voices come on
separate channels. hotato's timing scores need separate channels; one mixed
channel still scores behind `--allow-mono`, but its timing is only
indicative.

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
  records it there (`hotato setup --stack <name>`, the
  [LiveKit reporter](livekit-reporter.md), the
  [Pipecat observer](pipecat-observer.md)).
- **phone number**: the platform has no public recording API. Call the
  agent's phone number from a dual-channel Twilio or Telnyx call
  (`hotato drive --stack twilio|telnyx`), or record it on a SIP trunk you
  own, then pull that recording. Exported recordings can also be scored
  directly (`hotato check call.wav`, `hotato monitor run --webhook`).

## Coverage table

Incumbent columns: Y where a public page names the platform. The source lists
were read on 2026-12-01: the llms.txt indexes of docs.coval.ai, docs.cekura.ai,
docs.roark.ai and docs.getbluejay.ai, plus hamming.ai/integrations (Hamming's
docs need a login).

Channels: **dual** means separate caller and agent channels in a documented
order. **mixed** means one channel, or two channels in an undocumented order,
scored behind `--allow-mono`.

| Platform | Coval | Cekura | Hamming | Roark | Bluejay | hotato | Channels |
|---|---|---|---|---|---|---|---|
| Vapi | | Y | Y | Y | Y | pull `vapi` | dual |
| Retell | | Y | Y | Y | Y | pull `retell` | dual |
| ElevenLabs Agents | | Y | Y | Y | Y | pull `elevenlabs` | mixed |
| LiveKit | Y | Y | Y | Y | Y | in your infra | dual |
| Pipecat | Y | Y | Y | Y | Y | in your infra; Pipecat Cloud by pull `daily` | dual / mixed |
| Bland | | | Y | Y | Y | pull `bland` | mixed |
| Synthflow | | | Y | | | pull `synthflow` | mixed |
| Twilio | Y | Y | | | | pull `twilio`, `drive` | dual |
| Plivo | | Y | | | | pull `plivo` | mixed (stereo, order undocumented) |
| Daily | | Y | | | | pull `daily` | mixed |
| OpenAI Realtime (and SIP) | Y | | Y | | Y | live hook `openai-realtime`; SIP calls by phone number | dual |
| Deepgram Voice Agent | Y | | | | | live hook `deepgram`; file import `ingest --stack deepgram` | dual |
| Gemini Live | Y | | | | | live hook `gemini-live` | dual |
| Grok Voice (xAI) | Y | | | | | live hook `xai-realtime` | dual |
| Genesys Cloud | | | Y | | Y | pull `genesys` | mixed |
| Amazon Connect | | | Y | | | pull `amazon-connect` | dual |
| Dialogflow CX | | | | | Y | pull `dialogflow-cx` | mixed |
| Google CES / Gemini Enterprise for CX | | | Y | Y | Y | pull `dialogflow-cx` for Conversational Agents (Dialogflow CX) agents; otherwise phone number | mixed |
| Kore.ai | | | | Y | Y | pull `kore` | mixed |
| Five9 | | | Y | | | phone number | dual |
| NICE CXone | | | Y | | | phone number | dual |
| Cisco Webex | | | Y | | | phone number | dual |
| Sierra | | | Y | | Y | phone number | dual |
| Decagon | | | Y | | | phone number | dual |
| Salesforce Agentforce | | | Y | | | phone number | dual |
| IBM watsonx | | | Y | | | phone number | dual |
| Amelia | | | | | Y | phone number | dual |
| Leaping | | | | Y | | phone number | dual |

hotato also pulls platforms that none of the five list: Telnyx (dual), and
Ultravox, Vocode, Millis and Cartesia (mixed).

Ingestion standards: OpenTelemetry traces ([OTEL.md](OTEL.md),
[TRACE.md](TRACE.md)) feed the say-do assertions without audio. Any
two-channel WAV, from SIP or any other source, scores with `hotato check`.

Notes on the incumbent marks:

- Hamming's no-connection group (Sierra, Decagon, Genesys, Amazon Connect,
  Gemini Enterprise for CX, Agentforce, NICE CXone, Five9, Webex, IBM watsonx,
  OpenAI) means a user can test an agent on that platform. It does not
  necessarily mean a built integration.
- Cekura lists Twilio and Plivo as phone-number providers, and names Daily
  only inside its Pipecat guide.
- Coval's Twilio page is a ConversationRelay plus OpenTelemetry guide.
- The marks rest on page titles and index entries, not on every page's
  contents.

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
