# Per-stage latency: STT, turn detection, LLM, TTS, and end to end

`hotato check call.wav --score-yield --otel FILE --out report.html` reads the OpenTelemetry trace of the same
call and breaks every turn's response latency into its pipeline stages: speech
to text (STT), the end-of-turn decision (turn detection), the LLM's time to
first token and total time, the TTS time to first byte, and the end-to-end
response latency (caller stops speaking to first agent audio). Per stage, it
reports P50 and P95 over the turns, with n shown. It reads the span names and
attributes Pipecat and LiveKit Agents emit when their OpenTelemetry tracing is
on, and the OpenTelemetry GenAI realtime spans. It works offline and only reads
the file.

```bash
hotato check call.wav --score-yield --otel trace.json --out report.html  # raw OTel file
hotato check call.wav --score-yield --trace voice_trace.jsonl --out report.html  # a hotato.voice_trace.v1 file
```

## Input

- a standard OTel JSON export (one document with a top-level `resourceSpans`);
- a newline-delimited file of such documents (what an OTel Collector file
  exporter writes; the lines are merged);
- hotato's bridge JSONL (one `{"type": ..., "start_sec": ...}` span per line).

Use the scored report form shown above for local trace input. On a plain
whole-call check, `hotato check call.wav --otel` instead
[exports spans](OTEL-EXPORT.md). Adding a file to that command without
`--out` is a usage error (exit 2). Don't combine `--otel FILE` with
`--trace`, `--fail-on`, or platform advice flags such as `--platform`.
The report reads the trace in memory with redaction on. It scores a single
moment (default expectation `yield`), so a failed score exits 1.

## Output

The HTML report adds a "Per-stage latency" table (stage, P50, P95, n) to its
forensic analysis section, and the in-memory report envelope carries the same table under
`forensic.latency_stages`. The table is context next to the timing verdict:
talk-over, time to yield, and PASS/FAIL do not change with it. A trace without
recognized stage spans gets no table. Pipecat emits no turn-detection span, so
that row reads `not captured` on a Pipecat trace; on a LiveKit trace it reads
from `lk.end_of_turn_delay`.

## Percentiles and INCONCLUSIVE

Per stage, over the turns that measured that stage: the values sorted ascending,
n of them, rank = ceil(q x n), and the percentile is the value at that rank
(nearest-rank). Every
percentile is one of the measured values, never an interpolation.

- A stage measured on fewer than 5 turns reads `INCONCLUSIVE` with its n
  instead of percentiles.
- A stage no turn captured reads `not captured`.
- A turn that did not capture a stage is excluded from that stage (the
  `excluded` count), never counted as 0.

## How turns are found

1. One turn per turn span: Pipecat `turn`, LiveKit `agent_turn`.
2. Without turn spans, one turn per LLM call. Overlapping LLM spans (a LiveKit
   `llm_node` around its `llm_request`) count as one call.
3. Without turn or LLM spans, one turn per TTS call.

A turn's STT is the latest STT span that starts after the previous turn and
ends by this turn's LLM start, so a LiveKit `user_turn` that precedes its
`agent_turn` is matched to it.

## What each stage reads

The first source present wins; every value records which one it came from.
Attribute values are seconds; the output is milliseconds.

| Stage | Read from |
| --- | --- |
| STT | `metrics.ttfb` on an `stt` span (Pipecat); `lk.transcription_delay` on any span (LiveKit, e.g. `user_turn`); else the `stt` span's duration |
| Turn detection | `lk.end_of_turn_delay` on the latest span between the previous turn and this turn's LLM call (LiveKit `user_turn`); else the duration of the latest `eou_detection` / `turn_detection` span there |
| LLM time to first token | `metrics.ttfb` (Pipecat `llm`); `lk.response.ttft`, `lk.llm_metrics.ttft` (LiveKit `llm_request`); `gen_ai.response.time_to_first_chunk`; else an `llm_first_token` marker minus the LLM span start |
| LLM total | the LLM span's duration (a GenAI `realtime_inference` span counts as the LLM call); else `lk.llm_metrics.duration` |
| TTS time to first byte | `metrics.ttfb` (Pipecat `tts`); `lk.response.ttfb`, `lk.tts_metrics.ttfb` (LiveKit `tts_request`); else the first agent audio onset minus the TTS span start |
| End-to-end response | `lk.e2e_latency` (LiveKit); else first agent audio minus the end of the caller's speech |

For the end-to-end fallback, both points come from span timestamps:

- **first agent audio**: the first `agent_audio_active` / `agent_speaking`
  span start in the turn, else the TTS span start plus its time to first
  byte; in a speech-to-speech turn with neither, the `realtime_inference`
  span start (the generation's start, which the basis names);
- **caller speech end**: the latest `caller_audio_active` / `user_speaking` /
  `user_speech` span end before the LLM call, else the `stt` span end minus
  its `metrics.ttfb`.

When either point is missing, the turn's end-to-end value reads not captured
and the `basis` says which point was missing.

Recognized span names: turn spans `turn`, `agent_turn`; STT `stt`,
`stt_request`, `stt_node`, or any span carrying `lk.transcription_delay`; turn
detection `eou_detection`, `turn_detection`, or any span carrying
`lk.end_of_turn_delay`; LLM `llm`, `llm_request`, `llm_node`, `llm_response`
(Pipecat realtime), a span named `chat <model>` or `realtime_inference
<model>`, or a span with `gen_ai.operation.name` set to `chat`,
`text_completion`, `generate_content` or `realtime_inference`; caller speech
`caller_audio_active`, `user_speaking`, `user_speech` (or
`gen_ai.operation.name` = `user_speech`); TTS `tts`, `tts_request`, `tts_node`.

The GenAI names follow the OpenTelemetry GenAI semantic conventions v0.1.0
(semantic-conventions-genai), whose status is still Development.

Related: [`docs/latency-waterfall.md`](latency-waterfall.md) (per-hop waterfall
for one scored call), [`docs/integrations-pipecat-livekit.md`](integrations-pipecat-livekit.md).
