# OTel export: hotato findings in Langfuse, Phoenix, LangSmith and Braintrust

This page shows how to send hotato's findings for a call to an
OpenTelemetry endpoint, so they sit next to your agent's own traces in
Langfuse, Arize Phoenix, LangSmith, Braintrust or any OTLP collector. Export is opt-in
per run. It sends timing findings and the recording's file name. Audio and
transcripts stay on your machine.

For export, `--otel` takes **no file**. To read a trace instead, use
`hotato check call.wav --otel trace.json --out report.html`.
That [local report](LATENCY-STAGES.md) does not send spans or need the
exporter extra.

```bash
pip install 'hotato[otel]'        # opentelemetry-sdk + OTLP/HTTP exporter (Apache-2.0)
```

## Turn it on

| Where | How |
| --- | --- |
| CLI | `hotato check call.wav --otel` (or `HOTATO_OTEL_EXPORT=1`), optional `--otel-endpoint URL` |
| Python | `report.to_otel()` on a turn-taking report, or `hotato.integrations.otel.export_report(result)` |
| Pytest | `check_recording(path).to_otel()` before `.assert_ok()` |

The endpoint and headers come from the standard OpenTelemetry environment
variables. An `OTEL_EXPORTER_OTLP_ENDPOINT` on its own does not make hotato
send anything; the flag, `HOTATO_OTEL_EXPORT=1`, or a call to `to_otel()`
does. `--otel-endpoint` and `endpoint=` take the base URL, like
`OTEL_EXPORTER_OTLP_ENDPOINT`; `/v1/traces` is appended. The exporter is
OTLP over HTTP (protobuf). Set `OTEL_EXPORTER_OTLP_PROTOCOL=grpc` and install
`opentelemetry-exporter-otlp-proto-grpc` for gRPC.

## Environment per tool

Langfuse ([docs](https://langfuse.com/docs/opentelemetry/get-started)):

```bash
export AUTH_STRING=$(echo -n "pk-lf-...:sk-lf-..." | base64 -w 0)
export OTEL_EXPORTER_OTLP_ENDPOINT="https://cloud.langfuse.com/api/public/otel"   # EU
# US: https://us.cloud.langfuse.com/api/public/otel   self-hosted: http://localhost:3000/api/public/otel
export OTEL_EXPORTER_OTLP_HEADERS="Authorization=Basic ${AUTH_STRING},x-langfuse-ingestion-version=4"
```

Langfuse accepts OTLP over HTTP only (no gRPC).

Arize Phoenix ([docs](https://arize.com/docs/phoenix/sdk-api-reference/python/arize-phoenix-otel)):

```bash
# local Phoenix (the default port)
export OTEL_EXPORTER_OTLP_ENDPOINT="http://localhost:6006"
export OTEL_RESOURCE_ATTRIBUTES="openinference.project.name=hotato"
# Phoenix Cloud: your space's URL, and your API key as a bearer token
export OTEL_EXPORTER_OTLP_ENDPOINT="https://app.phoenix.arize.com/s/<your-space>"
export OTEL_EXPORTER_OTLP_HEADERS="Authorization=Bearer <PHOENIX_API_KEY>"
```

LangSmith ([docs](https://docs.langchain.com/langsmith/trace-with-opentelemetry)):

```bash
export OTEL_EXPORTER_OTLP_ENDPOINT="https://api.smith.langchain.com/otel"   # EU: https://eu.api.smith.langchain.com/otel
export OTEL_EXPORTER_OTLP_HEADERS="x-api-key=<LANGSMITH_API_KEY>,Langsmith-Project=<project>"
```

Braintrust ([docs](https://docs.braintrust.dev/integrations/sdk-integrations/opentelemetry/send-traces-and-logs)):

```bash
export OTEL_EXPORTER_OTLP_ENDPOINT="https://api.braintrust.dev/otel"   # EU: https://api-eu.braintrust.dev/otel
export OTEL_EXPORTER_OTLP_HEADERS="Authorization=Bearer <BRAINTRUST_API_KEY>,x-bt-parent=project_id:<project id>"
```

Braintrust shows only traces with a root span; each hotato trace has one (the root call span below).

`OTEL_SERVICE_NAME` sets the service name (default `hotato`).

## What one call looks like

One trace per call:

| Span | Time | Carries |
| --- | --- | --- |
| `hotato.turn_taking` (a turn-taking report) or `hotato.autopsy` | the whole call | `hotato.*` attributes and every metric, `session.id` = call id, one `gen_ai.evaluation.result` event per check, status ERROR when a check failed |
| `hotato.incident.<kind>` | from the incident's offset, lasting its measured overlap or gap | kind, severity, measured seconds, the scanner's detail line |
| `hotato.response_gap` | caller turn end to agent onset | that turn's latency |

Each check is an OpenTelemetry GenAI evaluation event (`gen_ai.evaluation.result`,
a Development-status semantic convention):

| Attribute | Value |
| --- | --- |
| `gen_ai.evaluation.name` | `hotato.talk_over`, `hotato.barge_in`, `hotato.dead_air`, `hotato.response_latency`; `hotato.critical_incidents` for an autopsy |
| `gen_ai.evaluation.score.value` | the measured seconds (the critical count for an autopsy) |
| `gen_ai.evaluation.score.label` | `pass` or `fail` |
| `gen_ai.evaluation.explanation` | measured value against the limit, and where |

So each tool groups and labels the call in its own view, the root span also
carries `session.id` and `gen_ai.conversation.id` (the call id),
`langfuse.observation.type = evaluator`, `openinference.span.kind = EVALUATOR`
(Phoenix), `langsmith.span.kind = chain`, and a JSON summary as
`input.value` / `output.value`. A CRITICAL incident span has status ERROR
and `langfuse.observation.level = ERROR`.

The spans are placed in time so the call ends at the moment of export.
`export_report(..., start_time_unix_nano=...)` places offset 0 at the
call's real start instead, so the spans line up with the agent's own trace.

## Delivery

`hotato check call.wav --otel` prints the trace id and the endpoint it handed the
spans to. The OpenTelemetry SDK logs a delivery error (a wrong key, an
unreachable host) rather than raising it, so check the tool's UI or the
logged warning when a trace does not appear. `docs/EGRESS.md` lists this
path with every other one that reaches the network.
