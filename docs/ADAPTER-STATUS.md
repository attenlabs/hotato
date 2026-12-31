# Adapter status

Which stack Hotato pulls recordings from, which endpoint it calls, and how
it separates caller/agent channels for each one -- each entry read off that
vendor's own API documentation on the date shown.

Terms:

- **auto-pull**: Hotato fetches the recording itself with your API key
  (`hotato scan --from`).
- **capture-in-your-infra**: there is no vendor recording API; Hotato prints
  the recording config (`hotato connect --setup STACK`) and scores the file your deployment
  writes.
- **mono / mixed**: a single combined channel. Attributing overlap to
  caller or agent needs separated tracks, so Hotato scores a combined
  channel as indicative only. `scan --from` implies `--allow-mono` for
  the five mixed stacks below; `monitor run` needs explicit opt-in. Separated turn-taking analysis needs a
  dual-channel file.

Each adapter ships only the endpoints its vendor's spec confirms. Where a
list-calls endpoint or channel layout reads **unconfirmed / none**, Hotato
takes explicit call ids instead, and this page names which and why.

## Dual-channel: auto-pull, separated scoring

One entry per stack, verified 2026-07-28 against each vendor's current public API documentation unless noted otherwise. Each
auto-pulls a recording with per-party channels, so Hotato scores full
separated turn-taking without `--allow-mono`.

- **Vapi**
  - List recent calls: `GET https://api.vapi.ai/call` (params `limit`, `createdAtGt/Lt`) → JSON array of Call objects (`id`, `createdAt`)
  - Fetch recording: `GET /call/{id}` → the separate customer and assistant recordings (`artifact.recording.mono.customerUrl` and `assistantUrl`, else `artifact.presignedCustomerUrl` and `presignedAssistantUrl`) merged with the customer on channel 0; else `artifact.recording.stereoUrl` (then `artifact.presignedStereoUrl`); deprecated fallbacks `artifact.stereoRecordingUrl`, `call.stereoRecordingUrl`
  - Channel basis: Vapi documents the stereo file as customer and assistant on separate channels and does not name the order. The merged file has a known order; the stereo fallback is checked by the report's swap warning
- **Twilio**
  - List recent calls: `GET .../Accounts/{Sid}/Recordings.json` (params `PageSize`, `DateCreated>`/`DateCreated<`, `CallSid`) → `recordings[].sid`
  - Fetch recording: `GET .../Recordings/{RE...}.wav?RequestedChannels=2` (HTTP Basic)
  - Channel basis: two-party recordings are stored dual-channel by default, so `RequestedChannels=2` returns per-leg audio (each call leg on its own channel; Twilio's recording page, twilio.com/docs/voice/api/recording, gives the channel order only for conferences, so caller = ch0, agent = ch1 is Hotato's assumption for two-party calls, remapped with `--caller-channel` / `--agent-channel`); the download format with the parameter omitted follows what was requested at creation. On HTTP 400 `scan --from twilio` skips the recording; the Python fetcher can opt into a mono retry. Accounts on Encryption with Public Key or External Storage receive mono regardless. Conference recordings are NOT per-party: ch0 is the first participant that joined with recording enabled and ch1 mixes everyone else, so a conference pull carries two channels without carrying two parties
- **Retell**
  - List recent calls: Retell documents `POST https://api.retellai.com/v3/list-calls` (Bearer, body `limit`/`pagination_key`/`filter_criteria`, items carry `call_id`); hotato lists through it with cursor paging (`pagination_key`/`has_more`); `get-call` stays on v2
  - Fetch recording: `GET https://api.retellai.com/v2/get-call/{id}` (Bearer) → `scrubbed_recording_multi_channel_url` preferred, then `recording_multi_channel_url`; `scan --from retell` rejects a plain mono `recording_url`
  - Channel basis: per-party channels on the `*_multi_channel_url` fields
- **Telnyx** (read 2026-11-30 from Telnyx's public API reference)
  - List recent calls: `GET https://api.telnyx.com/v2/recordings` (Bearer `TELNYX_API_KEY`; params `page[number]`, `page[size]`, `filter[created_at][gte]`) → `data[].id`, paged by `meta.total_pages`
  - Fetch recording: `GET /v2/recordings/{id}` → `data.download_urls.wav` (pre-signed; the API key is not sent to it); `scan --from telnyx` refuses `channels: "single"`
  - Channel basis: recordings made with `RecordingChannels=dual` (TeXML) or `record_channels=dual` (Call Control) are 2-channel; the downloaded WAV is checked for 2 channels. Which party lands on which channel is not documented for every call shape; swap on the downloaded file with `hotato check call.wav --caller-channel 1 --agent-channel 0` if needed
  - Recording setup: `hotato connect --setup telnyx` prints the dual-channel WAV options (`record_start` with `channels: dual`, `format: wav`; TeXML `<Record channels="dual" format="wav"/>`)
- **LiveKit**
  - List recent calls: **capture-in-your-infra** -- `ListEgress` is an RPC method name only; no REST list. `hotato connect --setup livekit` (prints the `HotatoReporter` one-liner)
  - Fetch recording: `HotatoReporter` writes the decoded two-channel session recording; or two audio-only Track egresses (one per party); recording location in `egress_info.file_results[].location`
  - Channel basis: separated by running one Track egress per participant
- **Pipecat**
  - List recent calls: **capture-in-your-infra** -- Pipecat Cloud session-list has no recording field; OSS has no list at all
  - Fetch recording: `HotatoObserver` writes `session.wav` (user left, bot right); or `AudioBufferProcessor(num_channels=2)` in-pipeline, where you write the WAV
  - Channel basis: 2-channel in-pipeline

## Mono / mixed: auto-pull, `--allow-mono`, indicative only

Each has a verified list + fetch, but the vendor produces a single combined
recording with **no documented per-party channel**. Hotato scores it
indicative-only, automatically on `scan --from`. One entry per stack, verified
2026-07-07.

- **Bland AI**
  - List recent calls: `GET https://api.bland.ai/v1/calls` → `calls[].call_id`
  - Fetch recording: `GET /v1/calls/{id}` → `recording_url`
  - Recording setup: `hotato connect --setup bland` prints the Send Call option (`POST /v1/calls` with `record: true`) and the `--allow-mono` pull
  - Mono basis (verbatim): no stereo/channel field in the recording or call-details schema
- **ElevenLabs Agents (Conversational AI)**
  - List recent calls: `GET https://api.elevenlabs.io/v1/convai/conversations` (params `agent_id`, `page_size`, `cursor`, `call_start_after_unix`) → `conversations[].conversation_id`, paged by `next_cursor` while `has_more`
  - Fetch recording: `GET /v1/convai/conversations/{id}/audio` → combined audio, saved as `.mp3` when the bytes are MP3
  - Transcript and metadata: `GET /v1/convai/conversations/{id}` → written beside the audio as `<audio>.call.json` (`hotato.call-record.v1`)
  - Mono basis (verbatim): docs state the audio "does not include separate caller/agent channels, only a combined full conversation MP3"
- **Synthflow**
  - List recent calls: `GET https://api.synthflow.ai/v2/calls?model_id=…` (params `limit`, `from_date` epoch-ms) → `response.response.calls[].call_id`
  - Fetch recording: `GET /v2/calls/{id}/recording?format=json` → `url`, a signed link; saved as `.mp3` when the bytes are MP3
  - Mono basis (verbatim): Synthflow documents no dual-channel option
- **Millis AI**
  - List recent calls: `GET {base}/call-logs` (US `api-west`, EU `api-eu-west`; param `limit`) → `histories[].session_id`
  - Fetch recording: `GET /call-logs/{session_id}` → `recording.recording_url`
  - Mono basis (verbatim): schema exposes only `recording_url`; `CallSettings` has only a boolean `enable_recording`
- **Cartesia (Line)**
  - List recent calls: `GET https://api.cartesia.ai/agents/calls?agent_id=…` (param `limit`; needs `Cartesia-Version` header) → `data[].id`
  - Fetch recording: `GET /agents/calls/{id}/audio` → `audio/wav`
  - Mono basis (verbatim): dual-vs-mono **unconfirmed** in the docs; treated as mono until a live channel-count check proves otherwise

`hotato connect synthflow` takes `--model-id` (its list endpoint requires `model_id`);
`hotato connect cartesia` takes `--agent-id`; `hotato connect millis` accepts `--base-url` for
the EU region. A single call by explicit id (`scan --from STACK --call-id ID`) needs none of these.

## One-command health

Every auto-pull stack above with a list endpoint works with `hotato scan --from`:

| Stack | `hotato scan --from STACK` | Needs |
| --- | --- | --- |
| Vapi | yes | API key |
| Retell | yes | API key |
| Twilio | yes | account SID and auth token |
| Telnyx | yes | API key |
| ElevenLabs | yes, mono block | API key (`--agent-id` optional) |
| Cartesia | yes, mono block | API key and `--agent-id` (or `--call-id`) |
| Bland | yes, mono block | API key |
| Synthflow | yes, mono block | API key and model id |
| Millis | yes, mono block | API key |

`scan --from` pulls the recent calls and writes the folder health report:
the Voice Stability Score over the dual-channel calls, and the best-effort mono
observations block, with its own counts, for one-channel calls.

## No vendor recording to pull

- **OpenAI Realtime** -- a live WebSocket with no stored recording. Hand each
  client and server message to `hotato.realtime_hooks.RealtimeRecorder(
  "openai-realtime")`; it records caller and agent audio from the messages
  your client already handles and scores the session. The xAI Grok Voice Agent
  API uses the same events (`xai-realtime`), and Gemini Live has its own
  (`gemini-live`). See [`INTEGRATIONS.md`](INTEGRATIONS.md).

- **Deepgram Voice Agent API** (2026-07-07, confirmed absent) -- real-time
  WebSocket (`wss://agent.deepgram.com/v1/agent/converse`), no REST
  list-calls, fetch-recording endpoint, or recording-ready webhook: the call
  is never stored vendor-side. Record it in the agent process instead as a
  two-channel WAV and score it with `hotato check call.wav` (see
  [`INTEGRATIONS.md`](INTEGRATIONS.md)).
- **PlayAI (formerly Play.ht)** (2026-07-07, dead endpoints verified) -- the
  conversational-agent product is retired: `play.ai` DNS does not resolve,
  `docs.play.ai` returns `DEPLOYMENT_NOT_FOUND`. The only live domain,
  `docs.play.ht`, is TTS-only, no calls/recordings API.

## Fallback routes and open checks

Where the public docs pin down no recording field-path or channel layout,
the stack ships as a fallback route -- explicit call ids, or the vendor's
own webhook URL. The last three are open checks on stacks shipped above.
All of it is listed here so the supported set stays exact.

- **Regal.ai**: no list-calls, no REST fetch-recording endpoint. The
  recording arrives only via the `call.recording.available` webhook's
  `properties.recording_link`, a literal Twilio Recordings URL -- feed it
  through Hotato's existing Twilio path, the one shipped route for
  Regal-sourced recordings.
- **Thoughtly**: OpenAPI types responses as an untyped `GenericResponse.data`
  blob; no recording-URL field path could be confirmed live.
- **Sindarin**: no Sindarin-hosted recording endpoint found; `record` is
  submitted with the caller's own Twilio creds, so the recording lands in
  the customer's own Twilio account (use the Twilio path).
- **xAI Grok Voice Agent Builder**: OpenAI-Realtime-compatible; no documented
  list-calls or fetch-recording endpoint (marketing mentions in-product
  recording, but no confirmable API contract).
- **Cartesia dual-channel**: the `/agents/calls/{id}/audio` WAV's channel count
  was not confirmable in docs; treated as mono here pending a live check.
- **Twilio dual-channel edge behaviour**: the exact 400-on-unavailable and
  conference channel-ordering guarantees stand on prior notes, carried forward
  rather than re-read from the spec this pass.
- **Regal Twilio-URL dual-channel trick**: because its `recording_url` is a
  Twilio URL, `?RequestedChannels=2` *might* yield stereo, but Regal does not
  document or guarantee it; unconfirmed until tested against a live account.
- **Synthflow recording endpoint**: written from Synthflow's documentation
  (December 2026), which names no audio format; not tested against a live account.

Also researched, login-gated or SPA-only docs or transcript-only APIs:
Hume EVI, Infobip, Parloa, Sierra, Decagon, PolyAI, Voiceflow, Cognigy,
NICE CXone. The integration spec carries the per-platform facts and gaps.

## What holds across every adapter

Every adapter validates that a dual-channel file has one party per channel
(2 channels) before producing separated talk-over numbers; mono stacks
score degraded. See [INTEGRATIONS.md](INTEGRATIONS.md) for the eight
additional pull adapters and their explicit `--allow-mono` requirements. Every live fetch/list path is
stdlib-only (`urllib`); stack SDKs import lazily, only inside your own
infra. Credentials from `hotato connect` sit locally at
`~/.hotato/connections.json` (mode 0600), going straight from your machine
to the vendor's API -- Hotato stays out of that exchange. Scoring runs
offline; authentication, listing and fetching calls use the network.
