"""OpenTelemetry export: hotato findings as spans over OTLP.

Sends one trace per analyzed call to any OTLP endpoint, so the findings show
up next to your agent's own traces in Langfuse, Arize Phoenix, LangSmith or a
plain OpenTelemetry collector. Needs the optional extra ``hotato[otel]``
(``opentelemetry-sdk`` + ``opentelemetry-exporter-otlp-proto-http``, both
Apache-2.0); nothing here is imported by ``import hotato``.

What is sent: the timing findings (incident kinds, timestamps, measured
seconds, severities, check results) and the recording's file name. Never the
audio, never a transcript.

Shape of one exported call
--------------------------
root span ``hotato.turn_taking`` (a turn-check report) or ``hotato.autopsy``
(an autopsy result), spanning the call's duration:

* attributes ``hotato.*`` (source, duration, passed, every metric), the
  call id as ``session.id`` and ``gen_ai.conversation.id`` (so Langfuse and
  LangSmith group the call), ``openinference.span.kind = EVALUATOR``
  (Phoenix), ``langfuse.observation.type = evaluator``, and a JSON summary as
  ``input.value`` / ``output.value``;
* one ``gen_ai.evaluation.result`` event per check, with
  ``gen_ai.evaluation.name``, ``gen_ai.evaluation.score.value``,
  ``gen_ai.evaluation.score.label`` (``pass`` / ``fail``) and
  ``gen_ai.evaluation.explanation`` -- the OpenTelemetry GenAI semantic
  convention for evaluation results (status: Development);
* status ERROR with the failure message when a check failed or the call has
  a CRITICAL incident.

children: ``hotato.incident.<kind>`` per incident (placed at its offset into
the call, lasting its measured overlap or gap) and ``hotato.response_gap``
per measured turn (caller turn end to agent onset).

Endpoint and headers come from the standard OpenTelemetry environment
(``OTEL_EXPORTER_OTLP_ENDPOINT`` / ``OTEL_EXPORTER_OTLP_TRACES_ENDPOINT``,
``OTEL_EXPORTER_OTLP_HEADERS``, ``OTEL_RESOURCE_ATTRIBUTES``,
``OTEL_SERVICE_NAME``) unless passed in. ``OTEL_EXPORTER_OTLP_PROTOCOL=grpc``
uses the gRPC exporter when ``opentelemetry-exporter-otlp-proto-grpc`` is
installed; otherwise OTLP over HTTP (protobuf) is used.
"""

from __future__ import annotations

import json
import os
import time
from typing import Any, Dict, List, Mapping, Optional

__all__ = [
    "EXPORT_ENV",
    "export_enabled",
    "export_many",
    "export_report",
    "normalize",
]

# Opt-in switch for the CLI (`hotato check --otel` is the flag form). An
# OTLP endpoint in the environment alone never makes hotato send anything:
# hotato observe capture sets one for child processes, and hotato's default
# is that nothing leaves the machine.
EXPORT_ENV = "HOTATO_OTEL_EXPORT"

_INSTALL_HINT = (
    "OpenTelemetry export needs the optional extra:  pip install 'hotato[otel]'"
)
_MAX_TURN_SPANS = 500


def export_enabled(flag: bool = False, env: Optional[Mapping[str, str]] = None) -> bool:
    """True when the export flag is set or ``HOTATO_OTEL_EXPORT`` is truthy."""
    if flag:
        return True
    env = os.environ if env is None else env
    return str(env.get(EXPORT_ENV, "")).strip().lower() in ("1", "true", "yes", "on")


# --- input normalization -----------------------------------------------------

def _num(value: Any) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def normalize(report: Mapping[str, Any]) -> Dict[str, Any]:
    """Map a turn-check report (``TurnTakingReport.to_dict()``) or an autopsy
    result / envelope (``hotato check --format json``) to one shape."""
    kind = report.get("kind")
    if kind not in ("turn-taking-check", "autopsy"):
        raise ValueError(
            "expected a hotato turn-taking-check report or an autopsy result "
            f"(kind {kind!r})")
    incidents = []
    for inc in report.get("incidents") or []:
        m = inc.get("measurements") or {}
        magnitude = next((v for v in (_num(m.get(k)) for k in (
            "overlap_sec", "gap_sec", "trailing_silence_sec", "silence_sec"))
            if v is not None), None)
        incidents.append({
            "kind": inc.get("kind_key") or str(inc.get("kind", "incident")).lower(),
            "severity": str(inc.get("severity", "WARNING")).upper(),
            "t_sec": float(inc.get("t_sec") or 0.0),
            "magnitude_sec": magnitude,
            "detail": str(inc.get("detail") or ""),
            "id": inc.get("id"),
            "measurements": {k: v for k, v in m.items()
                             if isinstance(v, (int, float, bool, str))},
        })
    if kind == "turn-taking-check":
        checks = [dict(c) for c in report.get("checks") or []]
        metrics = dict(report.get("metrics") or {})
        call_id = report.get("label") or os.path.basename(str(report.get("source", "")))
        passed = bool(report.get("passed"))
        not_judged = report.get("not_judged")
        turns = list(report.get("response_latencies") or [])
        name = "hotato.turn_taking"
    else:
        summary = report.get("summary") or {}
        critical = int(summary.get("critical") or 0)
        checks = [{
            "name": "critical_incidents", "limit_sec": None,
            "measured_sec": None, "passed": critical == 0, "at_sec": None,
            "detail": f"{critical} critical, {int(summary.get('warning') or 0)} warning",
            "score": float(critical),
        }]
        metrics = {"incident_count": int(report.get("total_incidents") or len(incidents)),
                   "critical_count": critical,
                   "warning_count": int(summary.get("warning") or 0)}
        call_id = report.get("id") or os.path.basename(str(report.get("source", "")))
        signal = report.get("signal_check") or {}
        not_judged = None if signal.get("judged", True) else signal.get("message")
        passed = critical == 0 and not not_judged
        turns = []
        name = "hotato.autopsy"
    return {
        "span_name": name,
        "kind": kind,
        "source": os.path.basename(str(report.get("source", ""))),
        "call_id": str(call_id),
        "duration_sec": float(report.get("duration_sec") or 0.0),
        "passed": passed,
        "not_judged": not_judged,
        "checks": checks,
        "metrics": metrics,
        "incidents": incidents,
        "turns": turns,
    }


# --- exporter wiring -----------------------------------------------------------

def _require_sdk():
    try:
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
    except ImportError as exc:
        raise ImportError(_INSTALL_HINT) from exc
    return Resource, TracerProvider


def _traces_url(endpoint: str) -> str:
    e = endpoint.rstrip("/")
    return e if e.endswith("/v1/traces") else e + "/v1/traces"


def _parse_headers(headers: Optional[Any]) -> Optional[Dict[str, str]]:
    if headers is None or isinstance(headers, Mapping):
        return dict(headers) if headers is not None else None
    out: Dict[str, str] = {}
    for part in str(headers).split(","):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def _make_exporter(endpoint: Optional[str], headers: Optional[Dict[str, str]],
                   env: Mapping[str, str]):
    protocol = (env.get("OTEL_EXPORTER_OTLP_TRACES_PROTOCOL")
                or env.get("OTEL_EXPORTER_OTLP_PROTOCOL") or "").strip().lower()
    if protocol == "grpc":
        try:
            from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import (
                OTLPSpanExporter as GrpcExporter,
            )
        except ImportError as exc:
            raise ImportError(
                "OTEL_EXPORTER_OTLP_PROTOCOL=grpc needs "
                "opentelemetry-exporter-otlp-proto-grpc; or use http/protobuf "
                "(the hotato[otel] default)") from exc
        return GrpcExporter(endpoint=endpoint, headers=headers)
    try:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    except ImportError as exc:
        raise ImportError(_INSTALL_HINT) from exc
    return OTLPSpanExporter(endpoint=_traces_url(endpoint) if endpoint else None,
                            headers=headers)


def _provider(service_name: Optional[str], endpoint: Optional[str],
              headers: Optional[Any], env: Mapping[str, str]):
    Resource, TracerProvider = _require_sdk()
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    attrs = {}
    if service_name or not env.get("OTEL_SERVICE_NAME"):
        attrs["service.name"] = service_name or "hotato"
    provider = TracerProvider(resource=Resource.create(attrs))
    provider.add_span_processor(
        BatchSpanProcessor(_make_exporter(endpoint, _parse_headers(headers), env)))
    return provider


# --- the export ---------------------------------------------------------------

def _summary_json(n: Dict[str, Any]) -> str:
    return json.dumps({
        "passed": n["passed"],
        **({"not_judged": n["not_judged"]} if n["not_judged"] else {}),
        "checks": [{k: c.get(k) for k in ("name", "measured_sec", "limit_sec", "passed")}
                   for c in n["checks"]],
        "metrics": n["metrics"],
        "incidents": [{k: i[k] for k in ("kind", "severity", "t_sec", "magnitude_sec")}
                      for i in n["incidents"]],
    }, sort_keys=True)


def _failure_text(n: Dict[str, Any]) -> str:
    parts = []
    for c in n["checks"]:
        if not c.get("passed", True):
            m = c.get("measured_sec")
            lim = c.get("limit_sec")
            if m is not None and lim is not None:
                parts.append(f"{c['name']} {m:.3f}s over {lim:.3f}s")
            else:
                parts.append(f"{c['name']}: {c.get('detail') or 'failed'}")
    return "; ".join(parts) or n["not_judged"] or "turn-taking check failed"


def export_report(
    report: Any,
    *,
    tracer_provider: Any = None,
    endpoint: Optional[str] = None,
    headers: Optional[Any] = None,
    service_name: Optional[str] = None,
    start_time_unix_nano: Optional[int] = None,
    env: Optional[Mapping[str, str]] = None,
) -> str:
    """Export one hotato result as a trace and return its trace id (32 hex).

    ``report`` is a ``TurnTakingReport``, its ``to_dict()``, or an autopsy
    result. With ``tracer_provider`` given (yours, or a test's in-memory one)
    the spans go there and nothing is shut down. Otherwise a private
    ``TracerProvider`` with an OTLP exporter is built (it never replaces your
    global provider), flushed and shut down before returning. ``endpoint`` is
    the base OTLP URL (``/v1/traces`` is appended, as for
    ``OTEL_EXPORTER_OTLP_ENDPOINT``); unset, the standard environment
    decides. ``start_time_unix_nano`` anchors offset 0 of the recording; by
    default the call is placed so it ends now."""
    try:
        from opentelemetry import trace as _trace
        from opentelemetry.trace import SpanKind, Status, StatusCode
    except ImportError as exc:
        raise ImportError(_INSTALL_HINT) from exc

    if hasattr(report, "to_dict"):
        report = report.to_dict()
    n = normalize(report)
    env = os.environ if env is None else env

    own_provider = tracer_provider is None
    provider = (_provider(service_name, endpoint, headers, env)
                if own_provider else tracer_provider)
    from .. import __version__

    tracer = provider.get_tracer("hotato", __version__)
    dur_ns = int(round(n["duration_sec"] * 1e9))
    t0 = (int(start_time_unix_nano) if start_time_unix_nano is not None
          else time.time_ns() - dur_ns)

    def at(sec: float) -> int:
        return t0 + int(round(max(0.0, sec) * 1e9))

    root_attrs: Dict[str, Any] = {
        "hotato.kind": n["kind"],
        "hotato.source": n["source"],
        "hotato.call_id": n["call_id"],
        "hotato.duration_sec": n["duration_sec"],
        "hotato.passed": n["passed"],
        "session.id": n["call_id"],
        "gen_ai.conversation.id": n["call_id"],
        "openinference.span.kind": "EVALUATOR",
        "langfuse.observation.type": "evaluator",
        "langfuse.trace.name": n["span_name"],
        "langsmith.trace.name": n["span_name"],
        "langsmith.span.kind": "chain",
        "input.value": n["source"],
        "output.value": _summary_json(n),
    }
    if n["not_judged"]:
        root_attrs["hotato.not_judged"] = n["not_judged"]
    for key, value in n["metrics"].items():
        if isinstance(value, (int, float, bool, str)):
            root_attrs[f"hotato.metric.{key}"] = value

    root = tracer.start_span(n["span_name"], kind=SpanKind.INTERNAL,
                             attributes=root_attrs, start_time=t0)
    try:
        ctx = _trace.set_span_in_context(root)
        for c in n["checks"]:
            measured = c.get("measured_sec")
            score = c.get("score", measured if measured is not None else 0.0)
            explanation = c.get("detail") or ""
            if c.get("limit_sec") is not None:
                shown = "none measured" if measured is None else f"{measured:.3f}s"
                explanation = (f"{shown} against a {c['limit_sec']:.3f}s limit"
                               + (f"; {explanation}" if explanation else ""))
            root.add_event("gen_ai.evaluation.result", attributes={
                "gen_ai.evaluation.name": f"hotato.{c['name']}",
                "gen_ai.evaluation.score.value": float(score),
                "gen_ai.evaluation.score.label": "pass" if c.get("passed", True) else "fail",
                "gen_ai.evaluation.explanation": explanation,
            }, timestamp=at(c.get("at_sec") or 0.0))

        for inc in n["incidents"]:
            start = inc["t_sec"]
            end = start + (inc["magnitude_sec"] or 0.0)
            attrs: Dict[str, Any] = {
                "hotato.incident.kind": inc["kind"],
                "hotato.incident.severity": inc["severity"],
                "hotato.incident.t_sec": inc["t_sec"],
                "hotato.incident.detail": inc["detail"],
                "langfuse.observation.level": "ERROR" if inc["severity"] == "CRITICAL" else "WARNING",
            }
            if inc["id"]:
                attrs["hotato.incident.id"] = str(inc["id"])
            if inc["magnitude_sec"] is not None:
                attrs["hotato.incident.magnitude_sec"] = inc["magnitude_sec"]
            for k, v in inc["measurements"].items():
                attrs[f"hotato.incident.{k}"] = v
            span = tracer.start_span(f"hotato.incident.{inc['kind']}", context=ctx,
                                     attributes=attrs, start_time=at(start))
            if inc["severity"] == "CRITICAL":
                span.set_status(Status(StatusCode.ERROR, inc["detail"] or inc["kind"]))
            span.end(end_time=at(end))

        for turn in n["turns"][:_MAX_TURN_SPANS]:
            span = tracer.start_span("hotato.response_gap", context=ctx, attributes={
                "hotato.turn.caller_turn_end_sec": turn["caller_turn_end_sec"],
                "hotato.turn.agent_onset_sec": turn["agent_onset_sec"],
                "hotato.turn.latency_sec": turn["latency_sec"],
            }, start_time=at(turn["caller_turn_end_sec"]))
            span.end(end_time=at(turn["agent_onset_sec"]))

        if not n["passed"]:
            root.set_status(Status(StatusCode.ERROR, _failure_text(n)))
        else:
            root.set_status(Status(StatusCode.OK))
        trace_id = format(root.get_span_context().trace_id, "032x")
    finally:
        root.end(end_time=at(n["duration_sec"]))
        if own_provider:
            provider.force_flush()
            provider.shutdown()
    return trace_id


def export_many(reports: List[Any], **kwargs: Any) -> List[str]:
    """Export several results through one provider (one flush at the end)."""
    env = kwargs.pop("env", None)
    env = os.environ if env is None else env
    provider = kwargs.pop("tracer_provider", None)
    own = provider is None
    if own:
        provider = _provider(kwargs.pop("service_name", None), kwargs.pop("endpoint", None),
                             kwargs.pop("headers", None), env)
    try:
        return [export_report(r, tracer_provider=provider, env=env, **kwargs) for r in reports]
    finally:
        if own:
            provider.force_flush()
            provider.shutdown()
