# OpenTelemetry voice semantic conventions (`hotato.voice`, version 0.1.0)

**What this is.** A set of OpenTelemetry span names and attributes for voice
agents: turn boundaries, barge-in and interruption, talk-over, and the latency
of each stage between the caller finishing a sentence and hearing the agent
answer (speech to text, end-of-turn detection, LLM, text to speech, time to
first audio). hotato emits them on export and reads them on ingest. Any other
tool can adopt them: this page is the whole spec.

**Why.** The OpenTelemetry GenAI semantic conventions describe LLM calls
(model, tokens, chat and tool spans). They say nothing about what makes a
voice agent different: who was speaking when, whether the agent talked over
the caller, and how long the caller waited in silence. Each voice framework
records some of this under its own names (`lk.*` in LiveKit Agents,
`metrics.ttfb` in Pipecat). These conventions give the voice layer one set of
names. Everything GenAI already names keeps its `gen_ai.*` name.

**Background you need.** An OpenTelemetry *span* is one timed operation with
a name, a start, an end, a parent and key/value *attributes*. A *turn* here is
one agent response. A *barge-in* is the caller starting to speak while the
agent's audio is still playing.

**Status.** Proposed, version 0.1.0. Changes are additive: a new attribute or
enum value may appear, an existing name keeps its meaning. The version is the
instrumentation scope version (`scope.name` = `hotato.voice`).

Section 5 covers the other half: how hotato reads the traces agents already
emit (OpenTelemetry GenAI, OpenInference, Traceloop/OpenLLMetry, Vercel AI
SDK, pydantic-ai/Logfire, LiveKit Agents, Pipecat) into the same view, with no
new instrumentation.

## 1. Spans

| Span name | Parent | Starts | Ends |
| --- | --- | --- | --- |
| `voice.conversation` | none (root) | first span of the call | last span of the call |
| `voice.turn` | `voice.conversation` | the agent's turn: the source's turn span (`turn`, `agent_turn`), else its LLM call, else its TTS call | the source turn span's end, else the next turn's start, else the end of the call |

Point events of a call (a TTS cancel request, an ASR partial, a first token)
are span events on `voice.conversation`. A stage span (STT, LLM, TTS, tool)
keeps its own name and is parented to the `voice.turn` it starts in.

## 2. Attributes

All durations are seconds, as doubles, per the OpenTelemetry unit guidance.
An attribute whose value the trace does not carry is left out. It is never
written as 0.

| Attribute | Type | Unit | Example | Set on | Meaning |
| --- | --- | --- | --- | --- | --- |
| `hotato.voice.turn.index` | int | - | `3` | voice.turn | 1-based position of the turn in the call. |
| `hotato.voice.turn.count` | int | - | `12` | voice.conversation | Number of voice.turn spans in the call. |
| `hotato.voice.turn.end_reason` | string | - | `interrupted` | voice.turn | How the agent's response ended: `completed` or `interrupted`. Absent when the trace does not say. |
| `hotato.voice.speaker` | string | - | `caller` | speech spans | Whose audio the span covers: `caller` or `agent`. |
| `hotato.voice.interrupted` | boolean | - | `true` | voice.turn; turn and TTS spans | The caller cut the agent's response off before it finished (a source flag such as `lk.interrupted` or `turn.was_interrupted`, or a TTS cancel in the turn). |
| `hotato.voice.barge_in.count` | int | - | `1` | voice.turn; voice.conversation | Caller speech onsets that began while agent audio was playing. |
| `hotato.voice.barge_in.stop_latency` | double | `s` | `0.84` | voice.turn | From the first barge-in's caller onset to the end of the agent audio it overlapped: how long the agent kept talking after the caller started. |
| `hotato.voice.interruption.cancel_latency` | double | `s` | `1.2` | voice.turn | From the TTS cancel request to the moment agent audio stopped. |
| `hotato.voice.talk_over.duration` | double | `s` | `0.6` | voice.turn; voice.conversation | Total time caller audio and agent audio were both active. |
| `hotato.voice.agent_audio.max_gap` | double | `s` | `0.35` | voice.turn | Longest silence between two consecutive agent audio segments in one turn: a stall in the middle of a response. Needs at least two segments. |
| `hotato.voice.latency.stt` | double | `s` | `0.18` | voice.turn; STT spans | Speech to text: the STT service's own latency (time to the final transcript), else the STT span's duration. |
| `hotato.voice.latency.end_of_turn` | double | `s` | `0.42` | voice.turn; turn-detection spans | End-of-turn decision delay: from the end of the caller's speech to the decision that the caller finished. |
| `hotato.voice.latency.llm_ttft` | double | `s` | `0.31` | voice.turn; LLM spans | LLM time to first token: from the LLM request to the first streamed token. |
| `hotato.voice.latency.llm` | double | `s` | `0.95` | voice.turn; LLM spans | LLM total: the LLM call's duration. |
| `hotato.voice.latency.tts_ttfb` | double | `s` | `0.12` | voice.turn; TTS spans | TTS time to first byte: from the TTS request to its first audio byte. |
| `hotato.voice.latency.time_to_first_audio` | double | `s` | `0.88` | voice.turn | Voice to voice: from the end of the caller's speech to the agent's first audio. The latency the caller hears. |
| `hotato.step.type` | string | - | `llm` | any span | The kind of step: `session`, `turn`, `speech`, `stt`, `end_of_turn`, `llm`, `tts`, `tool`, `agent`, `chain`, `embedding`, `retriever`, `reranker`, `guardrail` or `evaluator`. |
| `hotato.source.dialect` | string | - | `livekit` | any span | The tracing convention the source span followed: `livekit`, `pipecat`, `pydantic_ai`, `vercel_ai`, `openinference`, `traceloop`, `otel_genai_legacy`, `otel_genai` or `hotato`. Absent when none matched. |
| `hotato.content.redacted` | boolean | - | `true` | any span | Conversation content (prompts, completions, transcripts, tool arguments) was removed from the span on ingest. |
| `hotato.usage.reasoning_tokens` | int | `{token}` | `512` | LLM spans | Reasoning tokens the model used, where the source reports them (OpenInference, Vercel AI SDK). Input, output and cache-read tokens use the OpenTelemetry GenAI `gen_ai.usage.*` names. |

## 3. How each value is measured

| Attribute | Rule |
| --- | --- |
| `hotato.voice.latency.*` on a stage span | The source's own latency attribute for that stage (section 5, timing rows), converted to seconds. |
| `hotato.voice.latency.*` on `voice.turn` | Per turn, by the stage rules in [`LATENCY-STAGES.md`](LATENCY-STAGES.md): the stage span's own attribute first, else a difference of span timestamps. |
| `hotato.voice.latency.time_to_first_audio` | `lk.e2e_latency` when the trace has it, else first agent audio onset minus the end of the caller's speech. A negative difference is not reported. |
| `hotato.voice.barge_in.count` | Caller speech onsets inside the turn that fall strictly inside an agent audio segment. Present only when the trace has both caller and agent audio. |
| `hotato.voice.barge_in.stop_latency` | For the turn's first barge-in: the end of the overlapped agent audio segment minus the caller onset. |
| `hotato.voice.talk_over.duration` | Sum of the overlap between caller audio and agent audio, clipped to the turn (or the whole call on `voice.conversation`). |
| `hotato.voice.interruption.cancel_latency` | First `tts_audio_stopped` at or after the turn's first `tts_cancel_requested`, minus that request. |
| `hotato.voice.agent_audio.max_gap` | Longest gap between consecutive agent audio segments inside the turn. |
| `hotato.voice.interrupted` | A source flag on a span in the turn (`lk.interrupted`, `turn.was_interrupted`, or this attribute); else `true` when the turn has a TTS cancel; else absent. |
| `hotato.voice.turn.end_reason` | `interrupted` when `hotato.voice.interrupted` is true, `completed` when it is false, absent when it is absent. |

Caller audio is a span named `caller_audio_active`, `user_speaking` or
`user_speech` (or with `gen_ai.operation.name` = `user_speech`); agent audio
is `agent_audio_active` or `agent_speaking`. A span may instead carry
`hotato.voice.speaker`.

## 4. Example

One interrupted turn, as OTLP/JSON (abridged):

```json
{"name": "voice.turn", "parentSpanId": "<voice.conversation>",
 "startTimeUnixNano": "1764000006200000000", "endTimeUnixNano": "1764000009000000000",
 "attributes": [
  {"key": "hotato.step.type", "value": {"stringValue": "turn"}},
  {"key": "hotato.voice.turn.index", "value": {"intValue": "2"}},
  {"key": "hotato.voice.interrupted", "value": {"boolValue": true}},
  {"key": "hotato.voice.turn.end_reason", "value": {"stringValue": "interrupted"}},
  {"key": "hotato.voice.barge_in.count", "value": {"intValue": "1"}},
  {"key": "hotato.voice.barge_in.stop_latency", "value": {"doubleValue": 0.7}},
  {"key": "hotato.voice.talk_over.duration", "value": {"doubleValue": 0.7}},
  {"key": "hotato.voice.latency.stt", "value": {"doubleValue": 0.19}},
  {"key": "hotato.voice.latency.end_of_turn", "value": {"doubleValue": 0.4}},
  {"key": "hotato.voice.latency.llm_ttft", "value": {"doubleValue": 0.29}},
  {"key": "hotato.voice.latency.tts_ttfb", "value": {"doubleValue": 0.12}},
  {"key": "hotato.voice.latency.time_to_first_audio", "value": {"doubleValue": 0.9}}]}
```

## 5. Reading existing traces: the dialect mapping

`hotato check call.wav --otel trace.json --out report.html` reads a standard OTLP/JSON export from any of the
conventions below. Each span goes through three tables, kept as data in
[`src/hotato/otel_dialects.py`](../src/hotato/otel_dialects.py), read top to
bottom, first match wins:

1. **Dialect**: which convention the span follows. Recorded as
   `hotato.source.dialect`. A span no row matches is kept unchanged and
   counted in an ingest warning.
2. **Step type**: explicit kind attributes first (`openinference.span.kind`,
   `traceloop.span.kind`, `gen_ai.operation.name`, `llm.request.type`,
   `ai.operationId`), then span names (`llm_node`, `stt`, `chat {model}`,
   `execute_tool {name}`, `agent run`, `{entity}.tool`, ...). Recorded as
   `hotato.step.type`. A tool step of a known dialect becomes a hotato
   `tool_call` span with its tool name and duration; its source name is kept
   as `hotato.source.span_name`.
3. **Fields**: for each field, the attribute keys that carry it, in
   precedence order. The value is written under its normalized name only when
   the span does not already carry that name: a source attribute is never
   overwritten. `{n}` matches any message index.

Dialects, in detection order:

| Order | Dialect | Recognized by |
| --- | --- | --- |
| 1 | `livekit` | scope name contains `livekit`, `lk.*` |
| 2 | `pipecat` | scope name contains `pipecat`, `metrics.ttfb`, `conversation.id`, `turn.number`, `turn.was_interrupted` |
| 3 | `pydantic_ai` | scope name contains `pydantic`, scope name contains `logfire`, `logfire.*`, `pydantic_ai.all_messages`, `all_messages_events`, span `agent run` |
| 4 | `vercel_ai` | `ai.*`, span `ai.*` |
| 5 | `openinference` | `openinference.span.kind`, `input.value`, `output.value`, `llm.model_name`, `llm.token_count.*`, `llm.input_messages.*`, `llm.output_messages.*` |
| 6 | `traceloop` | scope name contains `traceloop`, `traceloop.*`, `llm.request.type`, `llm.usage.total_tokens` |
| 7 | `otel_genai_legacy` | `gen_ai.prompt.*`, `gen_ai.completion.*`, `gen_ai.prompt`, `gen_ai.completion`, `gen_ai.usage.prompt_tokens`, `gen_ai.usage.completion_tokens` |
| 8 | `otel_genai` | `gen_ai.*`, span `chat *`, span `execute_tool *`, span `invoke_agent *`, span `embeddings *`, span `realtime_inference*` |
| 9 | `hotato` | `hotato.*`, hotato span types |

Fields:

| Field | Written as | Read from, first match wins |
| --- | --- | --- |
| Input (content) | removed unless `include_text=True` | `gen_ai.input.messages`, `gen_ai.tool.call.arguments`, `gen_ai.prompt.{n}.content`, `gen_ai.prompt`, `llm.input_messages.{n}.message.content`, `input.value`, `traceloop.entity.input`, `ai.prompt.messages`, `ai.prompt`, `ai.toolCall.args`, `pydantic_ai.all_messages`, `all_messages_events`, `tool_arguments`, `lk.user_input`, `lk.chat_ctx`, `lk.input_text`, `messages`, `text` (tts spans only) |
| Output (content) | removed unless `include_text=True` | `gen_ai.output.messages`, `gen_ai.tool.call.result`, `gen_ai.completion.{n}.content`, `gen_ai.completion`, `llm.output_messages.{n}.message.content`, `output.value`, `traceloop.entity.output`, `ai.response.text`, `ai.response.object`, `ai.response.toolCalls`, `ai.toolCall.result`, `final_result`, `tool_response`, `lk.response.text`, `lk.user_transcript`, `transcript`, `output` |
| Response model | `gen_ai.response.model` | `gen_ai.response.model`, `ai.response.model` |
| Request model | `gen_ai.request.model` | `gen_ai.request.model`, `ai.model.id`, `llm.model_name`, `model_name` |
| Provider | `gen_ai.provider.name` | `gen_ai.provider.name`, `gen_ai.system`, `ai.model.provider`, `llm.provider`, `llm.system` |
| Input tokens | `gen_ai.usage.input_tokens` | `gen_ai.usage.input_tokens`, `gen_ai.usage.prompt_tokens`, `llm.token_count.prompt`, `ai.usage.inputTokens`, `ai.usage.promptTokens` |
| Output tokens | `gen_ai.usage.output_tokens` | `gen_ai.usage.output_tokens`, `gen_ai.usage.completion_tokens`, `llm.token_count.completion`, `ai.usage.outputTokens`, `ai.usage.completionTokens` |
| Cache-read input tokens | `gen_ai.usage.cache_read.input_tokens` | `gen_ai.usage.cache_read.input_tokens`, `gen_ai.usage.cache_read_input_tokens`, `llm.token_count.prompt_details.cache_read`, `ai.usage.cachedInputTokens` |
| Reasoning tokens | `hotato.usage.reasoning_tokens` | `hotato.usage.reasoning_tokens`, `gen_ai.usage.reasoning_tokens`, `llm.token_count.completion_details.reasoning`, `ai.usage.reasoningTokens` |
| Tool name | `gen_ai.tool.name` | `gen_ai.tool.name`, `tool.name`, `ai.toolCall.name`, `lk.function_tool.name`, `traceloop.entity.name` (tool spans only) |
| Agent name | `gen_ai.agent.name` | `gen_ai.agent.name`, `agent_name`, `lk.agent_name` |
| STT latency | `hotato.voice.latency.stt` | `hotato.voice.latency.stt`, `lk.transcription_delay`, `metrics.ttfb` (stt spans only) |
| End-of-turn delay | `hotato.voice.latency.end_of_turn` | `hotato.voice.latency.end_of_turn`, `lk.end_of_turn_delay` |
| LLM time to first token | `hotato.voice.latency.llm_ttft` | `hotato.voice.latency.llm_ttft`, `gen_ai.response.time_to_first_chunk`, `lk.response.ttft`, `lk.llm_metrics` (JSON field `ttft`), `ai.response.msToFirstChunk` (ms), `ai.stream.msToFirstChunk` (ms), `metrics.ttfb` (llm spans only) |
| LLM total | `hotato.voice.latency.llm` | `hotato.voice.latency.llm`, `lk.llm_metrics` (JSON field `duration`), `ai.response.msToFinish` (ms) |
| TTS time to first byte | `hotato.voice.latency.tts_ttfb` | `hotato.voice.latency.tts_ttfb`, `lk.response.ttfb`, `lk.tts_metrics` (JSON field `ttfb`), `metrics.ttfb` (tts spans only) |
| Time to first audio | `hotato.voice.latency.time_to_first_audio` | `hotato.voice.latency.time_to_first_audio`, `lk.e2e_latency` |
| Interrupted | `hotato.voice.interrupted` | `hotato.voice.interrupted`, `lk.interrupted`, `turn.was_interrupted` |

**Rules the table encodes.**

* Model and token fields are never written on a wrapper step (`chain`,
  `agent`, `session`, `turn`) such as a Vercel AI SDK `ai.streamText` or a
  pydantic-ai `agent run`. A wrapper totals the model calls under it, so
  writing it too would count the same tokens twice.
* `gen_ai.operation.name` is written (`chat`, `execute_tool`, `invoke_agent`,
  `embeddings`) on a span of a known dialect that has none.
* Values are never summed across aliases: the first key present wins.

**Content.** Input and output fields are conversation content. By default
every content attribute of every dialect is removed on ingest, and the span
gets `hotato.content.redacted` = `true`. `include_text=True` in the Python `hotato.trace.load_otel_trace` API keeps them; the CLI has no such option. The
console's OTLP receiver removes the same keys, always.

**Tool outcomes.** An unset span status says nothing about completion. An
`exception` event then counts against the invocation. Explicit OK means that
an exception event alone was handled. OK does not override `error.type` or
other independent failure evidence. ERROR always counts as a failed
invocation. The error status message is kept only with `include_text=True`.
An expected business refusal is different from an invocation error.

A missing or hidden result or required argument leaves `tool_result`
inconclusive if the call could still match. A recorded error or a known
mismatch rules that call out. `tool_call` counts attempts, including failed
ones. With an argument filter, hidden arguments leave the count inconclusive
unless the known calls and possible additional matches already decide it.

**Warnings, never a crash.** A span of no known dialect, a span with no
start time (placed at its end time), a span with no usable time (kept
untimed), a timestamp that is not unix nanoseconds, an end before the start
(end dropped), attributes that are not key/value objects, and entries that
are not JSON objects are each counted and listed as an ingest warning
(`source.warnings` in the voice trace; `warning:` lines in the text output).
Only a file with no timestamped span at all is refused.

## 6. Use it with hotato

```bash
hotato check call.wav --otel agent-export.json --out report.html   # any dialect above
```

The report draws the trace on the call's time scale, adds the per-hop
latency waterfall, and adds the per-stage latency table when the spans carry
recognized stages ([`LATENCY-STAGES.md`](LATENCY-STAGES.md)).

## 7. Adopting the conventions in another tool

* Emit `voice.turn` spans with the section 2 attributes, or put the
  `hotato.voice.latency.*` attributes on your own STT, LLM and TTS spans.
  `hotato check call.wav --otel trace.json --out report.html` reads them after every framework-specific name.
* Keep durations in seconds and leave out what you did not measure.
* Name the scope `hotato.voice` with the convention version you follow.
* These conventions are written to be proposed upstream as an OpenTelemetry
  GenAI voice extension. Until then they live in the `hotato.*` namespace, so
  they never collide with a name OpenTelemetry may define.

The mapping is clean-room: built from each project's public convention
documents. No code from another tracing tool is used.
