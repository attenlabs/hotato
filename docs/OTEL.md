# OTel ingest: the console receiver and two file shapes

This page covers reading OTel traces INTO hotato: live, over OTLP/HTTP, into
the console (next section), or offline from a file with `hotato trace ingest`
(sections 1 and 2). To send hotato's findings OUT to Langfuse, Arize Phoenix
or LangSmith over OTLP, see [`docs/OTEL-EXPORT.md`](OTEL-EXPORT.md).

## The console's OTLP/HTTP receiver (`POST /v1/traces`)

The hosted and self-hosted console accepts OpenTelemetry traces at
`/v1/traces`, the path every OTLP/HTTP exporter posts to. Point your voice
agent's exporter at the console with a project API token (Settings > API
tokens):

```bash
export OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=https://console.example.com/v1/traces
export OTEL_EXPORTER_OTLP_HEADERS="Authorization=Bearer hto_..."
```

The token alone scopes the request: spans land in the token's project, and
ids are matched only against that project's calls.

**Encodings.** `application/x-protobuf` (the default of the Python, Go and
Java OTLP/HTTP exporters, which LiveKit Agents and Pipecat use) and
`application/json` (the OTLP/JSON mapping), each optionally sent with
`Content-Encoding: gzip` (one or more members) or `deflate` (zlib-wrapped or
raw). The protobuf body is decoded by
hotato's own stdlib reader of the OTLP trace message, so the console needs no
protobuf package. The response is an OTLP `ExportTraceServiceResponse` in the
request's own encoding: empty on success, `partialSuccess` with
`rejectedSpans` and an `errorMessage` when spans were dropped (a span with no
trace id or span id, a call past its 5000-span limit, or spans past the first
500 calls of one request). Two headers count the outcome:
`X-Hotato-Calls-Created` and `X-Hotato-Calls-Attached`.

Limits per request: 50000 spans and 500000 attribute values and events,
nested values included (more of either is a 400); per span, resource or
event, the first 128 attributes; per span, the first 128 events; per array
or key-value list value, the first 128 entries. A time that is not a
positive 64-bit nanosecond count skips its span; a NaN or infinite number,
or a value nested more than 16 levels deep, is stored as null.

| Status | When |
| --- | --- |
| 200 | accepted (check `partialSuccess`) |
| 400 | the body is not valid JSON, protobuf, gzip or deflate, is truncated, or is over a per-request limit above |
| 401 | no token, or an invalid or revoked one |
| 402 | the plan's call allowance would be passed (the request is refused whole) |
| 413 | the body, or its decompressed size, is over the console's body limit |
| 415 | a content type or content encoding other than the ones above |
| 503 | concurrent requests kept filing the same call first; retry (`Retry-After: 1`) |

**Calls.** All spans of one trace belong to one call, and traces that name
the same conversation are one call. A call's id candidates come from these
attributes, in order (span attributes first, then the resource):

1. `hotato.call_id` -- set it to your platform's call id (a Vapi, Retell or
   Twilio call id) to join the trace to a call hotato already scored;
2. `gen_ai.conversation.id` (OpenTelemetry GenAI semantic conventions);
3. `conversation.id` (Pipecat's conversation and turn spans);
4. `session.id`;
5. `gen_ai.realtime_session.id` (GenAI realtime spans);
6. `lk.room_name`, then `lk.job_id` (LiveKit Agents).

When any candidate matches a call already in the project, the trace attaches
to that call and leaves its scored fields (score, incidents, duration)
alone. When an earlier batch of the same trace was filed under a call, the
batch joins it: exporters send a long trace in several requests, and a batch
that carries only service spans still lands on the right call. Otherwise a
call is created, with the first candidate as its id (the trace id when the
trace names none), the stack read from the spans (`livekit`, `pipecat`, else
`otel`), the agent from `gen_ai.agent.name` / `lk.agent_name` / the
resource's `service.name`, and its start and duration from the span times.
A created call counts toward the plan's calls the way a pushed event does.

**What is kept.** Each span's name, ids, times, status and attributes, with
conversation content dropped. These keys are dropped wherever they appear,
inside a key-value list value too:

- GenAI: `gen_ai.input.messages`, `gen_ai.output.messages`,
  `gen_ai.system_instructions`, `gen_ai.tool.definitions`, `gen_ai.prompt`,
  `gen_ai.completion` (and every `gen_ai.prompt.*` / `gen_ai.completion.*`
  key), `gen_ai.tool.call.arguments`, `gen_ai.tool.call.result`;
- OpenInference-style: `input.value`, `output.value`;
- LiveKit Agents: `lk.chat_ctx`, `lk.instructions`, `lk.user_input`,
  `lk.user_transcript`, `lk.response.text`, `lk.response.function_calls`,
  `lk.function_tools`, `lk.function_tool.arguments`,
  `lk.function_tool.output`, `lk.input_text`;
- Pipecat and generic: `transcript`, `text`, `input`, `output`, `messages`,
  `system`, `tools`.

Any other string attribute is cut to 1000 characters; a list or key-value
list attribute longer than 1000 characters as JSON is dropped. A re-sent
span (same trace and span id) is kept once.

**What it shows.** The per-stage latency of [`docs/LATENCY-STAGES.md`](LATENCY-STAGES.md),
recomputed over every span the call has received: STT, turn detection, LLM
time to first token and total, TTS time to first byte, and end-to-end
response, each with P50, P95 and n. The call page shows a "Latency by stage"
card; its Trace page (`/p/<project>/calls/<call>/trace`) adds every turn's
stage values (hover a value for the span and attribute it was read from) and
the span waterfall. On a call that also has a two-channel recording, the
waveform timeline and its measured incidents stay the call's verdict; the
trace adds where the time went.

**Recognized spans.**

- OpenTelemetry GenAI semantic conventions (semantic-conventions-genai
  v0.1.0; status Development, so names can still change):
  `realtime_inference {model}` (one speech-to-speech generation) counts as
  the turn's LLM call, and `user_speech` is caller speech; the end-to-end
  value of a realtime turn is the `realtime_inference` start minus the
  `user_speech` end, and its basis says so. `chat {model}` spans count as
  LLM calls.
- LiveKit Agents: `user_turn`, `agent_turn`, `eou_detection`,
  `llm_node` / `llm_request`, `tts_node` / `tts_request`, `user_speaking` /
  `agent_speaking`, and the `lk.*` latency attributes.
- Pipecat: `turn`, `stt`, `llm`, `tts` with `metrics.ttfb`.

```bash
# send a fixture trace to a console running on localhost
curl -sS http://localhost:8080/v1/traces \
  -H "Authorization: Bearer $HOTATO_TOKEN" -H "Content-Type: application/json" \
  --data-binary @tests/data/otel/otlp-livekit-agents.json -D - -o /dev/null
```

The same three fixture traces (`tests/data/otel/otlp-genai-realtime.json`,
`otlp-livekit-agents.json`, `otlp-pipecat.json`) also read offline:
`hotato trace latency --otel tests/data/otel/otlp-livekit-agents.json`.

`hotato trace ingest --otel FILE` turns an OTel trace into hotato's own
`hotato.voice_trace.v1` spans -- reading a file you already have (an
exported trace, or a script's own event log) offline, once, and
translating `name`, `startTimeUnixNano`/`endTimeUnixNano`, `attributes`,
and span `events` into hotato's span shape. It recognizes two input
shapes; `source.format` records which one it used (`"otel-json"` or
`"otel-jsonl-bridge"`).

## 1. Standard OTel JSON export (`otel-json`)

A single JSON document with a top-level `resourceSpans` array (the shape a
standard OTel exporter/collector writes):

```json
{
  "resourceSpans": [{
    "resource": {"attributes": [
      {"key": "service.name", "value": {"stringValue": "vapi"}},
      {"key": "git_sha", "value": {"stringValue": "cafebabe"}}
    ]},
    "scopeSpans": [{"spans": [
      {
        "name": "agent_audio_active",
        "startTimeUnixNano": "1000000000",
        "endTimeUnixNano": "4400000000"
      },
      {
        "name": "tts.cancel_requested",
        "startTimeUnixNano": "2600000000",
        "events": []
      }
    ]}]
  }]
}
```

- Resource attributes flatten into a plain dict: `service.name` (or a custom
  `stack` attribute) becomes `deployment.stack`; `git_sha` / `config_hash`,
  when present, fill the matching deployment fields. Only the FIRST
  `resourceSpans` entry supplies deployment metadata -- every entry's spans
  are still walked.
- Timestamps convert to seconds relative to the EARLIEST timestamp in the
  file, matching the audio-relative-seconds convention every other hotato
  timestamp uses.
- A span's own `name` maps to a hotato span `type` via a small documented
  table (`caller_audio_active`, `agent_audio_active`,
  `tts.cancel_requested` -> `tts_cancel_requested`,
  `tts.audio_stopped` -> `tts_audio_stopped`, `asr.partial` -> `asr_partial`,
  `llm.first_token` -> `llm_first_token`); an unmapped name passes through
  unchanged.
- Span `events` -- OTel's point-in-time markers nested inside a span, e.g.
  a `tts.cancel_requested` marker inside a broader `tts_playback` span --
  flatten into their own point events the same way top-level spans do.
- A `tool_call`-mapped span takes its `name` field from the `tool.name` /
  `gen_ai.tool.name` attribute; a `latency_ms` attribute is used when
  present, otherwise computed from the span's own start/end.
- An `asr_partial`-mapped span's `text` / `asr.transcript.partial` attribute
  is captured and redacted by default (`text_redacted: true`); pass
  `--include-text` to keep it in the output.

## 2. Hotato's OTel bridge JSONL (`otel-jsonl-bridge`)

The shape for a script or test fixture that skips a full OTel exporter: one
JSON object per line (or one bare JSON array of them). Each line is a span
or a meta/resource line. A span line uses `type` directly; `name` is
reserved for `tool_call`'s own tool name, distinct from the span kind:

```
{"type": "caller_audio_active", "start_sec": 2.40, "end_sec": 4.10}
{"type": "agent_audio_active", "start_sec": 0.00, "end_sec": 2.90}
{"type": "tts_cancel_requested", "time_sec": 2.60}
{"type": "tts_audio_stopped", "time_sec": 2.90}
{"type": "asr_partial", "start_sec": 2.40, "end_sec": 2.95, "text": "wait, I need a refund"}
{"type": "tool_call", "start_sec": 1.10, "end_sec": 1.42, "name": "lookup_order", "latency_ms": 320}
```

An optional meta/resource line (no `type` key) attaches deployment
metadata and a call id:

```
{"call_id": "demo-call-001", "deployment": {"stack": "vapi", "agent_id": "agent-demo-1", "git_sha": "deadbeefcafe", "config_hash": "sha256:0f1e2d3c"}}
```

`--call-id` / `--stack` / `--agent-id` / `--git-sha` / `--config-hash` on
`trace ingest` override whatever a meta line (or a standard export's
resource) provided. `hotato trace export` writes exactly this bridge
shape, so `ingest -> attach -> export -> ingest` round-trips the same
spans; the shipped test fixture (`tests/data/otel/demo-trace.otel.jsonl`)
uses it.

## Which one to use

Already running an OTel collector or SDK? Point `--otel` at that trace
export directly -- the standard-export path reads it, best-effort. Wiring a
quick script (a webhook handler, a log-line scraper) outside a full OTel
pipeline? Write the bridge JSONL directly instead -- same information,
already flat.
