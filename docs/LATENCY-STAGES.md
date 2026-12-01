# Per-stage latency: STT, turn detection, LLM, TTS, and end to end

`hotato trace latency --otel FILE` reads the OpenTelemetry trace of one call
and breaks every turn's response latency into its pipeline stages: speech to
text (STT), the end-of-turn decision (turn detection), the LLM's time to first
token and total time, the TTS time to first byte, and the end-to-end response
latency (caller stops speaking to first agent audio). Then, per call and per
stage, it reports P50 and P95 over the turns with n shown. It reads the span
names and attributes Pipecat and LiveKit Agents emit when their OpenTelemetry
tracing is on, and the OpenTelemetry GenAI realtime spans, works offline, and
only reads the file. The console computes the same breakdown for traces sent
to its OTLP receiver ([`docs/OTEL.md`](OTEL.md)).

```bash
hotato trace latency --otel trace.json
hotato trace latency --otel trace.json --format json
```

## Input

The same shapes `hotato trace ingest` reads ([`docs/OTEL.md`](OTEL.md)):

- a standard OTel JSON export (one document with a top-level `resourceSpans`);
- a newline-delimited file of such documents (what an OTel Collector file
  exporter writes; the lines are merged);
- hotato's bridge JSONL (one `{"type": ..., "start_sec": ...}` span per line);
- a `voice_trace.jsonl` that `hotato trace ingest` already wrote.

## Output

On the Pipecat-shaped fixture that ships with the tests
(`tests/data/otel/pipecat-turns.otel.json`, six turns):

```console
$ hotato trace latency --otel tests/data/otel/pipecat-turns.otel.json
hotato trace latency: 6 turn(s) from tests/data/otel/pipecat-turns.otel.json (otel-json, 25 span(s))
  turns: one turn per turn span (turn, agent_turn)
  method: nearest-rank, n shown; under 5 measured turns a stage is INCONCLUSIVE
  stage                                 P50            P95    n
  STT (speech to text)               220 ms         300 ms    6
  Turn detection               not captured              -    0
  LLM time to first token            450 ms         900 ms    6
  LLM total                          950 ms        1600 ms    6
  TTS time to first byte             180 ms         300 ms    6
  End-to-end response               1150 ms        1320 ms    6
  per turn (ms):
  turn  start_s       stt  turn_det  llm_ttft llm_total  tts_ttfb       e2e
     1    0.000     200.0         -     400.0     900.0     150.0    1100.0
     2   10.000     250.0         -     550.0    1100.0     200.0    1200.0
     3   20.000     180.0         -     380.0     850.0     120.0    1050.0
     4   30.000     300.0         -     620.0    1200.0     250.0    1300.0
     5   40.000     220.0         -     450.0     950.0     180.0    1150.0
     6   50.000     270.0         -     900.0    1600.0     300.0    1320.0
```

`--format json` prints the same as a `trace-latency` object: a `stages` list
(`stage`, `label`, `n`, `excluded`, `status`, `p50_ms`, `p95_ms`) and a `turns`
list where each stage value carries a `basis` naming the span and attribute it
was read from. Pipecat emits no turn-detection span, so that row reads
`not captured` on this fixture; on the LiveKit-shaped fixture
(`tests/data/otel/otlp-livekit-agents.json`) it reads from
`lk.end_of_turn_delay`.

## Percentiles and INCONCLUSIVE

Per stage, over the turns that measured that stage: the values sorted ascending,
n of them, rank = ceil(q x n), and the percentile is the value at that rank
(nearest-rank, the same definition `hotato observe percentiles` uses). Every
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

## Other span shapes

A trace with none of the recognized names exits 2 with a message that lists the
span types the file does contain, so you can see what your pipeline emits:

```console
$ hotato trace latency --otel tests/data/otel/demo-trace.otel.jsonl
error: no recognized voice-pipeline latency spans in this trace (6 span(s): agent_audio_active (1), asr_partial (1), ...). Recognized: ... See docs/LATENCY-STAGES.md.
```

A file that is not valid OTel JSON or bridge JSONL is also exit 2 with an
`error:` line (`--format json` prints the `error.v1` object instead).

## In the HTML report

`hotato report` adds a "Per-stage latency" table (stage, P50, P95, n) to its
forensic analysis section when the attached trace carries recognized stage
spans. Attach the trace either way:

```bash
hotato report --stereo call.wav --otel trace.json            # raw OTel file
hotato report --stereo call.wav --trace voice_trace.jsonl    # ingested trace
```

`--otel` parses the file in memory with the same redaction defaults as
`hotato trace ingest`. `--format md` writes the same table in Markdown, and the
JSON envelope carries it under `forensic.latency_stages`. The table is context
next to the timing verdict: talk-over, time to yield, and PASS/FAIL do not
change with it. A trace without stage spans gets no table.

## Exit codes

- `0` the breakdown was printed (INCONCLUSIVE stages included)
- `2` usage error, an unreadable or malformed file, or no recognized stage or
  turn spans

Related: [`docs/latency-waterfall.md`](latency-waterfall.md) (per-hop waterfall
for one scored call), [`docs/OBSERVE.md`](OBSERVE.md) (percentiles across a
folder of traces), [`docs/integrations-pipecat-livekit.md`](integrations-pipecat-livekit.md).
