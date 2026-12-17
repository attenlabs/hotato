"""Multi-dialect OpenTelemetry mapping: any LLM or voice agent's existing spans
read into one normalized view, with no new instrumentation.

Agents and frameworks put the same facts under different attribute names. The
model is ``gen_ai.request.model`` in the OpenTelemetry GenAI semantic
conventions, ``llm.model_name`` in OpenInference, ``ai.model.id`` in the Vercel
AI SDK; input tokens are ``gen_ai.usage.input_tokens``,
``gen_ai.usage.prompt_tokens`` (deprecated GenAI, Traceloop/OpenLLMetry),
``llm.token_count.prompt`` or ``ai.usage.promptTokens``. This module holds the
mapping as DATA, three tables read top to bottom:

* :data:`DIALECT_SIGNATURES` -- which convention a span follows (first match);
* :data:`STEP_RULES` -- what kind of step the span is (``llm``, ``tool``,
  ``stt``, ``turn`` ...), from explicit kind attributes first, then span names;
* :data:`FIELD_TABLE` -- for each normalized field (input, output, model,
  token usage, timing, interruption), the attribute keys that carry it, in
  precedence order, with the unit each is read in. The first key a span
  carries wins; values are never summed across aliases.

:func:`normalize_span` applies the tables to one span: it removes conversation
content unless asked to keep it (see :func:`is_content_key`), and fills the
normalized keys of :data:`NORMALIZED_KEYS` -- the current OpenTelemetry GenAI
names where one exists, else the ``hotato.*`` names documented in
``docs/OTEL-VOICE-CONVENTIONS.md`` -- only where the span does not already
carry them. A source attribute is never overwritten.

Clean-room: built from the public convention documents of each project, no
code copied. Stdlib-only, deterministic, no network.
"""

from __future__ import annotations

import json
import math
import re
from typing import Any, Dict, List, Optional, Tuple

__all__ = [
    "CONTENT_KEYS",
    "CONTENT_PREFIXES",
    "DIALECTS",
    "DIALECT_SIGNATURES",
    "FIELD_TABLE",
    "NORMALIZED_KEYS",
    "STEP_RULES",
    "STEP_TYPES",
    "detect_dialect",
    "is_content_key",
    "map_fields",
    "normalize_span",
    "step_type",
]

# --- dialects -------------------------------------------------------------------

# (id, what it is). "unknown" is the result for a span no signature matches.
DIALECTS: Tuple[Tuple[str, str], ...] = (
    ("livekit", "LiveKit Agents tracing: lk.* attributes; agent_session, user_turn, "
                "agent_turn, eou_detection, llm_node, tts_node, function_tool spans"),
    ("pipecat", "Pipecat tracing: conversation, turn, stt, llm, tts spans; "
                "metrics.ttfb, conversation.id, turn.* attributes"),
    ("pydantic_ai", "pydantic-ai instrumentation and Logfire: agent run, chat {model}, "
                    "running tool spans; logfire.* attributes"),
    ("vercel_ai", "Vercel AI SDK telemetry: ai.generateText, ai.streamText, "
                  "ai.toolCall spans; ai.* attributes"),
    ("openinference", "OpenInference: openinference.span.kind, input.value, "
                      "output.value, llm.* attributes"),
    ("traceloop", "Traceloop OpenLLMetry: traceloop.* attributes, llm.request.type, "
                  "gen_ai.prompt.N.* and gen_ai.completion.N.*"),
    ("otel_genai_legacy", "OpenTelemetry GenAI, deprecated names: gen_ai.prompt.N.*, "
                          "gen_ai.completion.N.*, gen_ai.usage.prompt_tokens"),
    ("otel_genai", "OpenTelemetry GenAI semantic conventions: gen_ai.* attributes, "
                   "'{operation} {model}' span names"),
    ("hotato", "hotato's own voice span types and hotato.* attributes"),
)

# hotato's own span types (hotato.voice_trace.v1) and their dotted aliases.
_HOTATO_NATIVE = frozenset((
    "caller_audio_active", "agent_audio_active", "tts_cancel_requested",
    "tts.cancel_requested", "tts_audio_stopped", "tts.audio_stopped",
    "asr_partial", "asr.partial", "tool_call", "tool_timeout", "tool.timeout",
    "tool_retry", "tool.retry", "llm_first_token", "llm.first_token", "handoff",
    "http_exchange", "voice.conversation", "voice.turn",
))

# (dialect, test, value), first match wins. Tests: "scope" (instrumentation
# scope name contains value, case-insensitive), "key" (attribute present),
# "key_prefix" (an attribute key starts with value), "name" (span name equals
# value), "name_prefix" (span name starts with value).
DIALECT_SIGNATURES: Tuple[Tuple[str, str, str], ...] = (
    ("livekit", "scope", "livekit"),
    ("livekit", "key_prefix", "lk."),
    ("pipecat", "scope", "pipecat"),
    ("pipecat", "key", "metrics.ttfb"),
    ("pipecat", "key", "conversation.id"),
    ("pipecat", "key", "turn.number"),
    ("pipecat", "key", "turn.was_interrupted"),
    ("pydantic_ai", "scope", "pydantic"),
    ("pydantic_ai", "scope", "logfire"),
    ("pydantic_ai", "key_prefix", "logfire."),
    ("pydantic_ai", "key", "pydantic_ai.all_messages"),
    ("pydantic_ai", "key", "all_messages_events"),
    ("pydantic_ai", "name", "agent run"),
    ("vercel_ai", "key_prefix", "ai."),
    ("vercel_ai", "name_prefix", "ai."),
    ("openinference", "key", "openinference.span.kind"),
    ("openinference", "key", "input.value"),
    ("openinference", "key", "output.value"),
    ("openinference", "key", "llm.model_name"),
    ("openinference", "key_prefix", "llm.token_count."),
    ("openinference", "key_prefix", "llm.input_messages."),
    ("openinference", "key_prefix", "llm.output_messages."),
    ("traceloop", "scope", "traceloop"),
    ("traceloop", "key_prefix", "traceloop."),
    ("traceloop", "key", "llm.request.type"),
    ("traceloop", "key", "llm.usage.total_tokens"),
    ("otel_genai_legacy", "key_prefix", "gen_ai.prompt."),
    ("otel_genai_legacy", "key_prefix", "gen_ai.completion."),
    ("otel_genai_legacy", "key", "gen_ai.prompt"),
    ("otel_genai_legacy", "key", "gen_ai.completion"),
    ("otel_genai_legacy", "key", "gen_ai.usage.prompt_tokens"),
    ("otel_genai_legacy", "key", "gen_ai.usage.completion_tokens"),
    ("otel_genai", "key_prefix", "gen_ai."),
    ("otel_genai", "name_prefix", "chat "),
    ("otel_genai", "name_prefix", "execute_tool "),
    ("otel_genai", "name_prefix", "invoke_agent "),
    ("otel_genai", "name_prefix", "embeddings "),
    ("otel_genai", "name_prefix", "realtime_inference"),
    ("hotato", "key_prefix", "hotato."),
)

# --- step types -----------------------------------------------------------------

STEP_TYPES: Tuple[str, ...] = (
    "session", "turn", "speech", "stt", "end_of_turn", "llm", "tts", "tool",
    "agent", "chain", "embedding", "retriever", "reranker", "guardrail", "evaluator",
)

# (test, key or pattern, value, step), first match wins. "attr" compares an
# attribute's value case-insensitively ("*" takes the value itself when it is
# a known step type); "name", "name_prefix" and "name_suffix" match the span
# name case-insensitively. Explicit kind attributes come before span names.
STEP_RULES: Tuple[Tuple[str, str, str, str], ...] = (
    ("attr", "hotato.step.type", "*", ""),
    ("attr", "openinference.span.kind", "llm", "llm"),
    ("attr", "openinference.span.kind", "chain", "chain"),
    ("attr", "openinference.span.kind", "tool", "tool"),
    ("attr", "openinference.span.kind", "agent", "agent"),
    ("attr", "openinference.span.kind", "retriever", "retriever"),
    ("attr", "openinference.span.kind", "embedding", "embedding"),
    ("attr", "openinference.span.kind", "reranker", "reranker"),
    ("attr", "openinference.span.kind", "guardrail", "guardrail"),
    ("attr", "openinference.span.kind", "evaluator", "evaluator"),
    ("attr", "traceloop.span.kind", "workflow", "chain"),
    ("attr", "traceloop.span.kind", "task", "chain"),
    ("attr", "traceloop.span.kind", "agent", "agent"),
    ("attr", "traceloop.span.kind", "tool", "tool"),
    ("attr", "gen_ai.operation.name", "chat", "llm"),
    ("attr", "gen_ai.operation.name", "text_completion", "llm"),
    ("attr", "gen_ai.operation.name", "generate_content", "llm"),
    ("attr", "gen_ai.operation.name", "realtime_inference", "llm"),
    ("attr", "gen_ai.operation.name", "embeddings", "embedding"),
    ("attr", "gen_ai.operation.name", "execute_tool", "tool"),
    ("attr", "gen_ai.operation.name", "invoke_agent", "agent"),
    ("attr", "gen_ai.operation.name", "create_agent", "agent"),
    ("attr", "gen_ai.operation.name", "user_speech", "speech"),
    ("attr", "llm.request.type", "chat", "llm"),
    ("attr", "llm.request.type", "completion", "llm"),
    ("attr", "llm.request.type", "embedding", "embedding"),
    ("attr", "llm.request.type", "rerank", "reranker"),
    ("attr", "ai.operationId", "ai.generateText.doGenerate", "llm"),
    ("attr", "ai.operationId", "ai.streamText.doStream", "llm"),
    ("attr", "ai.operationId", "ai.generateObject.doGenerate", "llm"),
    ("attr", "ai.operationId", "ai.streamObject.doStream", "llm"),
    ("attr", "ai.operationId", "ai.generateText", "chain"),
    ("attr", "ai.operationId", "ai.streamText", "chain"),
    ("attr", "ai.operationId", "ai.generateObject", "chain"),
    ("attr", "ai.operationId", "ai.streamObject", "chain"),
    ("attr", "ai.operationId", "ai.toolCall", "tool"),
    ("attr", "ai.operationId", "ai.embed", "embedding"),
    ("attr", "ai.operationId", "ai.embedMany", "embedding"),
    ("attr", "ai.operationId", "ai.embed.doEmbed", "embedding"),
    ("attr", "ai.operationId", "ai.embedMany.doEmbed", "embedding"),
    # LiveKit Agents, Pipecat and hotato span names
    ("name", "agent_session", "", "session"),
    ("name", "conversation", "", "session"),
    ("name", "voice.conversation", "", "session"),
    ("name", "turn", "", "turn"),
    ("name", "agent_turn", "", "turn"),
    ("name", "user_turn", "", "turn"),
    ("name", "voice.turn", "", "turn"),
    ("name", "user_speaking", "", "speech"),
    ("name", "agent_speaking", "", "speech"),
    ("name", "user_speech", "", "speech"),
    ("name", "caller_audio_active", "", "speech"),
    ("name", "agent_audio_active", "", "speech"),
    ("name", "stt", "", "stt"),
    ("name", "stt_request", "", "stt"),
    ("name", "stt_node", "", "stt"),
    ("name", "asr_partial", "", "stt"),
    ("name", "eou_detection", "", "end_of_turn"),
    ("name", "turn_detection", "", "end_of_turn"),
    ("name", "llm", "", "llm"),
    ("name", "llm_request", "", "llm"),
    ("name", "llm_node", "", "llm"),
    ("name", "llm_response", "", "llm"),
    ("name", "llm_first_token", "", "llm"),
    ("name", "tts", "", "tts"),
    ("name", "tts_request", "", "tts"),
    ("name", "tts_node", "", "tts"),
    ("name", "tts_cancel_requested", "", "tts"),
    ("name", "tts_audio_stopped", "", "tts"),
    ("name", "function_tool", "", "tool"),
    ("name", "tool_call", "", "tool"),
    ("name", "tool_timeout", "", "tool"),
    ("name", "tool_retry", "", "tool"),
    ("name", "handoff", "", "agent"),
    # pydantic-ai, OpenTelemetry GenAI and Vercel AI SDK span names
    ("name", "agent run", "", "agent"),
    ("name", "running tool", "", "tool"),
    ("name", "running tools", "", "chain"),
    ("name_prefix", "running tool:", "", "tool"),
    ("name_prefix", "chat ", "", "llm"),
    ("name_prefix", "text_completion ", "", "llm"),
    ("name_prefix", "generate_content ", "", "llm"),
    ("name_prefix", "realtime_inference", "", "llm"),
    ("name_prefix", "execute_tool ", "", "tool"),
    ("name_prefix", "invoke_agent ", "", "agent"),
    ("name_prefix", "embeddings ", "", "embedding"),
    ("name_prefix", "ai.toolcall", "", "tool"),
    # Traceloop: {entity}.workflow / .task / .agent / .tool, {vendor}.chat
    ("name_suffix", ".workflow", "", "chain"),
    ("name_suffix", ".task", "", "chain"),
    ("name_suffix", ".agent", "", "agent"),
    ("name_suffix", ".tool", "", "tool"),
    ("name_suffix", ".chat", "", "llm"),
    ("name_suffix", ".completion", "", "llm"),
    ("name_suffix", ".embeddings", "", "embedding"),
)

# --- fields -------------------------------------------------------------------------

# (field, attribute key, read as, dialect), in precedence order per field: the
# first key a span carries wins. "{n}" in a key matches any message index.
# Read as: "content" (conversation text: presence only, unless content is
# kept), "str", "int", "bool", "s" (seconds), "ms" (milliseconds, read as
# seconds), "json_s:<field>" (seconds inside a JSON object). A row whose
# dialect names a step list ("dialect@step,step") applies only to those steps.
FIELD_TABLE: Tuple[Tuple[str, str, str, str], ...] = (
    # input: what the step was given
    ("input", "gen_ai.input.messages", "content", "otel_genai"),
    ("input", "gen_ai.tool.call.arguments", "content", "otel_genai"),
    ("input", "gen_ai.prompt.{n}.content", "content", "otel_genai_legacy"),
    ("input", "gen_ai.prompt", "content", "otel_genai_legacy"),
    ("input", "llm.input_messages.{n}.message.content", "content", "openinference"),
    ("input", "input.value", "content", "openinference"),
    ("input", "traceloop.entity.input", "content", "traceloop"),
    ("input", "ai.prompt.messages", "content", "vercel_ai"),
    ("input", "ai.prompt", "content", "vercel_ai"),
    ("input", "ai.toolCall.args", "content", "vercel_ai"),
    ("input", "pydantic_ai.all_messages", "content", "pydantic_ai"),
    ("input", "all_messages_events", "content", "pydantic_ai"),
    ("input", "tool_arguments", "content", "pydantic_ai"),
    ("input", "lk.user_input", "content", "livekit"),
    ("input", "lk.chat_ctx", "content", "livekit"),
    ("input", "lk.input_text", "content", "livekit"),
    ("input", "messages", "content", "pipecat"),
    ("input", "text", "content", "pipecat@tts"),
    # output: what the step produced
    ("output", "gen_ai.output.messages", "content", "otel_genai"),
    ("output", "gen_ai.tool.call.result", "content", "otel_genai"),
    ("output", "gen_ai.completion.{n}.content", "content", "otel_genai_legacy"),
    ("output", "gen_ai.completion", "content", "otel_genai_legacy"),
    ("output", "llm.output_messages.{n}.message.content", "content", "openinference"),
    ("output", "output.value", "content", "openinference"),
    ("output", "traceloop.entity.output", "content", "traceloop"),
    ("output", "ai.response.text", "content", "vercel_ai"),
    ("output", "ai.response.object", "content", "vercel_ai"),
    ("output", "ai.response.toolCalls", "content", "vercel_ai"),
    ("output", "ai.toolCall.result", "content", "vercel_ai"),
    ("output", "final_result", "content", "pydantic_ai"),
    ("output", "tool_response", "content", "pydantic_ai"),
    ("output", "lk.response.text", "content", "livekit"),
    ("output", "lk.user_transcript", "content", "livekit"),
    ("output", "transcript", "content", "pipecat"),
    ("output", "output", "content", "pipecat"),
    # model and provider
    ("response_model", "gen_ai.response.model", "str", "otel_genai"),
    ("response_model", "ai.response.model", "str", "vercel_ai"),
    ("request_model", "gen_ai.request.model", "str", "otel_genai"),
    ("request_model", "ai.model.id", "str", "vercel_ai"),
    ("request_model", "llm.model_name", "str", "openinference"),
    ("request_model", "model_name", "str", "pydantic_ai"),
    ("provider", "gen_ai.provider.name", "str", "otel_genai"),
    ("provider", "gen_ai.system", "str", "otel_genai_legacy"),
    ("provider", "ai.model.provider", "str", "vercel_ai"),
    ("provider", "llm.provider", "str", "openinference"),
    ("provider", "llm.system", "str", "openinference"),
    # token usage
    ("input_tokens", "gen_ai.usage.input_tokens", "int", "otel_genai"),
    ("input_tokens", "gen_ai.usage.prompt_tokens", "int", "otel_genai_legacy"),
    ("input_tokens", "llm.token_count.prompt", "int", "openinference"),
    ("input_tokens", "ai.usage.inputTokens", "int", "vercel_ai"),
    ("input_tokens", "ai.usage.promptTokens", "int", "vercel_ai"),
    ("output_tokens", "gen_ai.usage.output_tokens", "int", "otel_genai"),
    ("output_tokens", "gen_ai.usage.completion_tokens", "int", "otel_genai_legacy"),
    ("output_tokens", "llm.token_count.completion", "int", "openinference"),
    ("output_tokens", "ai.usage.outputTokens", "int", "vercel_ai"),
    ("output_tokens", "ai.usage.completionTokens", "int", "vercel_ai"),
    ("cache_read_tokens", "gen_ai.usage.cache_read.input_tokens", "int", "otel_genai"),
    ("cache_read_tokens", "gen_ai.usage.cache_read_input_tokens", "int", "otel_genai_legacy"),
    ("cache_read_tokens", "llm.token_count.prompt_details.cache_read", "int", "openinference"),
    ("cache_read_tokens", "ai.usage.cachedInputTokens", "int", "vercel_ai"),
    ("reasoning_tokens", "hotato.usage.reasoning_tokens", "int", "hotato"),
    ("reasoning_tokens", "gen_ai.usage.reasoning_tokens", "int", "otel_genai_legacy"),
    ("reasoning_tokens", "llm.token_count.completion_details.reasoning", "int",
     "openinference"),
    ("reasoning_tokens", "ai.usage.reasoningTokens", "int", "vercel_ai"),
    # tool and agent names
    ("tool_name", "gen_ai.tool.name", "str", "otel_genai"),
    ("tool_name", "tool.name", "str", "openinference"),
    ("tool_name", "ai.toolCall.name", "str", "vercel_ai"),
    ("tool_name", "lk.function_tool.name", "str", "livekit"),
    ("tool_name", "traceloop.entity.name", "str", "traceloop@tool"),
    ("agent_name", "gen_ai.agent.name", "str", "otel_genai"),
    ("agent_name", "agent_name", "str", "pydantic_ai"),
    ("agent_name", "lk.agent_name", "str", "livekit"),
    # voice timing, seconds
    ("stt", "hotato.voice.latency.stt", "s", "hotato"),
    ("stt", "lk.transcription_delay", "s", "livekit"),
    ("stt", "metrics.ttfb", "s", "pipecat@stt"),
    ("end_of_turn", "hotato.voice.latency.end_of_turn", "s", "hotato"),
    ("end_of_turn", "lk.end_of_turn_delay", "s", "livekit"),
    ("llm_ttft", "hotato.voice.latency.llm_ttft", "s", "hotato"),
    ("llm_ttft", "gen_ai.response.time_to_first_chunk", "s", "otel_genai"),
    ("llm_ttft", "lk.response.ttft", "s", "livekit"),
    ("llm_ttft", "lk.llm_metrics", "json_s:ttft", "livekit"),
    ("llm_ttft", "ai.response.msToFirstChunk", "ms", "vercel_ai"),
    ("llm_ttft", "ai.stream.msToFirstChunk", "ms", "vercel_ai"),
    ("llm_ttft", "metrics.ttfb", "s", "pipecat@llm"),
    ("llm_total", "hotato.voice.latency.llm", "s", "hotato"),
    ("llm_total", "lk.llm_metrics", "json_s:duration", "livekit"),
    ("llm_total", "ai.response.msToFinish", "ms", "vercel_ai"),
    ("tts_ttfb", "hotato.voice.latency.tts_ttfb", "s", "hotato"),
    ("tts_ttfb", "lk.response.ttfb", "s", "livekit"),
    ("tts_ttfb", "lk.tts_metrics", "json_s:ttfb", "livekit"),
    ("tts_ttfb", "metrics.ttfb", "s", "pipecat@tts"),
    ("time_to_first_audio", "hotato.voice.latency.time_to_first_audio", "s", "hotato"),
    ("time_to_first_audio", "lk.e2e_latency", "s", "livekit"),
    # interruption
    ("interrupted", "hotato.voice.interrupted", "bool", "hotato"),
    ("interrupted", "lk.interrupted", "bool", "livekit"),
    ("interrupted", "turn.was_interrupted", "bool", "pipecat"),
)

# Normalized field -> the attribute :func:`normalize_span` fills when absent.
# Current OpenTelemetry GenAI names where one exists, else hotato.* names.
NORMALIZED_KEYS: Dict[str, str] = {
    "request_model": "gen_ai.request.model",
    "response_model": "gen_ai.response.model",
    "provider": "gen_ai.provider.name",
    "input_tokens": "gen_ai.usage.input_tokens",
    "output_tokens": "gen_ai.usage.output_tokens",
    "cache_read_tokens": "gen_ai.usage.cache_read.input_tokens",
    "reasoning_tokens": "hotato.usage.reasoning_tokens",
    "tool_name": "gen_ai.tool.name",
    "agent_name": "gen_ai.agent.name",
    "stt": "hotato.voice.latency.stt",
    "end_of_turn": "hotato.voice.latency.end_of_turn",
    "llm_ttft": "hotato.voice.latency.llm_ttft",
    "llm_total": "hotato.voice.latency.llm",
    "tts_ttfb": "hotato.voice.latency.tts_ttfb",
    "time_to_first_audio": "hotato.voice.latency.time_to_first_audio",
    "interrupted": "hotato.voice.interrupted",
}

# Model and token usage are filled only on the model call itself: a wrapper span
# (a Vercel AI SDK ai.generateText, an agent run) reports the total of the calls
# under it, so filling it too would count the same tokens twice.
_MODEL_CALL_FIELDS = frozenset(("input_tokens", "output_tokens", "cache_read_tokens",
                                "reasoning_tokens", "request_model", "response_model",
                                "provider"))
_AGGREGATE_STEPS = frozenset(("chain", "agent", "session", "turn"))

# Step type -> the gen_ai.operation.name filled when a non-hotato span has none.
_OPERATION_FOR_STEP = {"llm": "chat", "tool": "execute_tool", "agent": "invoke_agent",
                       "embedding": "embeddings"}

# Speech spans -> whose audio they are.
_SPEAKER_BY_NAME = {
    "caller_audio_active": "caller", "user_speaking": "caller", "user_speech": "caller",
    "agent_audio_active": "agent", "agent_speaking": "agent",
}

# --- content ---------------------------------------------------------------------------

# Attributes that hold conversation content, in any dialect. Never kept unless
# the caller asks for content (``hotato trace ingest --include-text``).
CONTENT_KEYS = frozenset(
    [key for _f, key, how, _d in FIELD_TABLE if how == "content" and "{n}" not in key]
    + [
        "gen_ai.system_instructions", "gen_ai.tool.definitions",
        "lk.instructions", "lk.response.function_calls", "lk.function_tools",
        "lk.function_tool.arguments", "lk.function_tool.output",
        "ai.prompt.tools", "ai.prompt.toolChoice", "ai.response.reasoning",
        "ai.result.text", "ai.result.object", "ai.result.toolCalls",
        "tool.parameters", "events", "prompt", "user_prompt", "asr.transcript.partial",
        "input", "system", "tools", "text", "exception.message", "exception.stacktrace",
        "error_message", "status.message", "arguments", "result",
    ]
)
CONTENT_PREFIXES: Tuple[str, ...] = (
    "gen_ai.prompt.", "gen_ai.completion.", "llm.input_messages.",
    "llm.output_messages.", "llm.prompts.", "llm.tools.", "ai.prompt.",
    "ai.response.text", "ai.result.", "traceloop.entity.input",
    "traceloop.entity.output",
)


def is_content_key(key: str) -> bool:
    """True for an attribute that carries conversation content in any dialect."""
    return isinstance(key, str) and (key in CONTENT_KEYS or key.startswith(CONTENT_PREFIXES))


# --- matching ---------------------------------------------------------------------------

def _pattern(key: str) -> Optional["re.Pattern[str]"]:
    if "{n}" not in key:
        return None
    return re.compile("^" + re.escape(key).replace(r"\{n\}", r"\d+") + "$")


# Precompiled: field -> [(key, regex or None, how, dialect, steps or None)].
_FIELDS: Dict[str, List[Tuple[str, Any, str, str, Optional[Tuple[str, ...]]]]] = {}
for _field, _key, _how, _dialect in FIELD_TABLE:
    _d, _, _steps = _dialect.partition("@")
    _FIELDS.setdefault(_field, []).append(
        (_key, _pattern(_key), _how, _d, tuple(_steps.split(",")) if _steps else None))


def detect_dialect(name: str, attrs: dict, scope: str = "") -> str:
    """The convention a span follows: the first :data:`DIALECT_SIGNATURES`
    row that matches, ``hotato`` for one of hotato's own span types, else
    ``unknown``."""
    name = name if isinstance(name, str) else ""
    scope_l = (scope or "").lower()
    keys = [k for k in (attrs or {}) if isinstance(k, str)]
    for dialect, test, value in DIALECT_SIGNATURES:
        if test == "scope":
            hit = bool(scope_l) and value in scope_l
        elif test == "key":
            hit = value in (attrs or {})
        elif test == "key_prefix":
            hit = any(k.startswith(value) for k in keys)
        elif test == "name":
            hit = name == value
        else:  # name_prefix
            hit = name.startswith(value)
        if hit:
            return dialect
    if name in _HOTATO_NATIVE:
        return "hotato"
    return "unknown"


def step_type(name: str, attrs: dict) -> Optional[str]:
    """The kind of step a span is (one of :data:`STEP_TYPES`), from the first
    :data:`STEP_RULES` row that matches, else None."""
    name_l = name.strip().lower() if isinstance(name, str) else ""
    attrs = attrs or {}
    for test, key, value, step in STEP_RULES:
        if test == "attr":
            v = attrs.get(key)
            if not isinstance(v, str):
                continue
            v = v.strip().lower()
            if value == "*":
                if v in STEP_TYPES:
                    return v
            elif v == value.lower():
                return step
        elif test == "name":
            if name_l == key:
                return step
        elif test == "name_prefix":
            if name_l.startswith(key):
                return step
        elif name_l.endswith(key):  # name_suffix
            return step
    return None


def _read(v: Any, how: str) -> Any:
    """``v`` read as ``how``; None when it does not read as that kind."""
    if how == "content":
        return v if v not in (None, "", [], {}) else None
    if how == "str":
        return (v.strip()[:200] or None) if isinstance(v, str) else None
    if how == "bool":
        if isinstance(v, bool):
            return v
        if isinstance(v, str) and v.strip().lower() in ("true", "false"):
            return v.strip().lower() == "true"
        return None
    if how.startswith("json_s:"):
        if isinstance(v, str):
            try:
                v = json.loads(v)
            except (ValueError, RecursionError):
                return None
        return _read(v.get(how[7:]), "s") if isinstance(v, dict) else None
    if isinstance(v, bool):
        return None
    if isinstance(v, str):
        try:
            v = float(v.strip())
        except ValueError:
            return None
    if not isinstance(v, (int, float)):
        return None
    try:
        f = float(v)
    except OverflowError:
        return None
    if not math.isfinite(f) or f < 0:
        return None
    if how == "int":
        return int(f) if f == int(f) else None
    if how == "ms":
        return round(f / 1000.0, 9)
    return f  # "s"


def map_fields(attrs: dict, *, step: Optional[str] = None,
               include_content: bool = False) -> Tuple[Dict[str, Any], Dict[str, str]]:
    """``(values, sources)``: each :data:`FIELD_TABLE` field the span carries,
    read in its unit, and the attribute key it came from. A content field's
    value is ``True`` (present) unless ``include_content``."""
    attrs = attrs or {}
    values: Dict[str, Any] = {}
    sources: Dict[str, str] = {}
    for field, rows in _FIELDS.items():
        for key, rx, how, _dialect, steps in rows:
            if steps is not None and step not in steps:
                continue
            if rx is None:
                hits = [key] if key in attrs else []
            else:
                hits = sorted(k for k in attrs if isinstance(k, str) and rx.match(k))
            for k in hits:
                v = _read(attrs[k], how)
                if v is None:
                    continue
                if how == "content" and not include_content:
                    v = True
                values[field] = v
                sources[field] = k
                break
            if field in values:
                break
    return values, sources


def _tool_error_text(attrs, out, include_content):
    """Keep evidence of a failure and of withheld text, not the text itself."""
    from .tool_evidence import _error

    if _error(attrs.get("error_message")):
        out["failed"] = True
    if not include_content and ("error_message" in attrs or "status.message" in attrs):
        out["hotato.error.redacted"] = True


def _tool_payload(attrs, out, include_content):
    """Lift structured tool fields, not free-form text or a model's messages."""
    from .tool_evidence import PAYLOAD_KEYS, decode_payload, failed

    _tool_error_text(attrs, out, include_content)
    for field, keys in PAYLOAD_KEYS.items():
        for key in keys:
            value = decode_payload(attrs.get(key))
            if not isinstance(value, dict):
                continue
            # Keep just the failure signal when the receipt itself is private.
            if field == "result" and failed({"result": value}):
                out["failed"] = True
                if not include_content:
                    out["hotato.error.redacted"] = True
            if include_content:
                out.setdefault(field, value)


def normalize_span(name: str, attrs: dict, *, scope: str = "",
                   include_content: bool = False) -> dict:
    """One span through the tables. Returns ``{"dialect", "step", "fields",
    "sources", "attributes", "content_redacted"}``: ``attributes`` is the
    span's attributes with content removed (unless ``include_content``) and
    the normalized keys filled where absent, plus ``hotato.source.dialect``
    and ``hotato.step.type``."""
    attrs = dict(attrs or {})
    dialect = detect_dialect(name, attrs, scope)
    step = step_type(name, attrs)
    values, sources = map_fields(attrs, step=step, include_content=include_content)
    out = {}
    redacted = False
    for k, v in attrs.items():
        if not include_content and is_content_key(k):
            redacted = True
            continue
        out[k] = v
    if step == "tool":
        _tool_payload(attrs, out, include_content)
    for field, key in NORMALIZED_KEYS.items():
        if field in _MODEL_CALL_FIELDS and step in _AGGREGATE_STEPS:
            continue  # a wrapper totals its model calls: never counted twice
        if field in values and key not in out:
            out[key] = values[field]
    if dialect not in ("hotato", "unknown"):
        op = _OPERATION_FOR_STEP.get(step or "")
        if op and "gen_ai.operation.name" not in out:
            out["gen_ai.operation.name"] = op
    speaker = _SPEAKER_BY_NAME.get(name.strip().lower() if isinstance(name, str) else "")
    if speaker is None and step == "speech" and isinstance(attrs.get("gen_ai.operation.name"),
                                                           str):
        speaker = "caller" if attrs["gen_ai.operation.name"] == "user_speech" else None
    if speaker and "hotato.voice.speaker" not in out:
        out["hotato.voice.speaker"] = speaker
    if dialect != "unknown":
        out.setdefault("hotato.source.dialect", dialect)
    if step is not None:
        out.setdefault("hotato.step.type", step)
    if redacted:
        out["hotato.content.redacted"] = True
    return {"dialect": dialect, "step": step, "fields": values, "sources": sources,
            "attributes": out, "content_redacted": redacted}
