"""hotato.integrations.otel: findings as OpenTelemetry spans, checked with
the SDK's in-memory exporter (skipped when hotato[otel] is not installed)."""

import json
import os

import pytest

from hotato import turn_checks as tc
from hotato.integrations import otel as hotel
from tests._turn_audio import SR, bad_call, clean_call


@pytest.fixture(autouse=True)
def _clean_otel_env(monkeypatch):
    # The SDK honours these from the caller's shell: OTEL_SDK_DISABLED=true makes every
    # TracerProvider a no-op, so no span is recorded and the span assertions fail.
    for name in ("OTEL_SDK_DISABLED", "OTEL_TRACES_EXPORTER", "OTEL_SERVICE_NAME",
                 "OTEL_RESOURCE_ATTRIBUTES", "OTEL_EXPORTER_OTLP_ENDPOINT",
                 "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "OTEL_EXPORTER_OTLP_HEADERS",
                 "OTEL_EXPORTER_OTLP_PROTOCOL", "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL",
                 "HOTATO_OTEL_EXPORT"):
        monkeypatch.delenv(name, raising=False)


def test_export_enabled_is_opt_in_and_ignores_a_bare_endpoint():
    assert hotel.export_enabled(True, env={})
    assert hotel.export_enabled(False, env={"HOTATO_OTEL_EXPORT": "1"})
    # an OTLP endpoint in the environment alone never turns export on
    assert not hotel.export_enabled(False, env={
        "OTEL_EXPORTER_OTLP_ENDPOINT": "http://collector:4318"})


def test_normalize_rejects_other_shapes():
    with pytest.raises(ValueError):
        hotel.normalize({"kind": "something-else"})


def test_traces_url_and_headers_parsing():
    assert hotel._traces_url("https://x/api/public/otel") == "https://x/api/public/otel/v1/traces"
    assert hotel._traces_url("http://h:4318/v1/traces/") == "http://h:4318/v1/traces"
    assert hotel._parse_headers("Authorization=Basic abc==,x-langfuse-ingestion-version=4") == {
        "Authorization": "Basic abc==", "x-langfuse-ingestion-version": "4"}


@pytest.fixture
def memory():
    pytest.importorskip("opentelemetry.sdk.trace")
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    return provider, exporter


def _spans_by_name(exporter):
    out = {}
    for s in exporter.get_finished_spans():
        out.setdefault(s.name, []).append(s)
    return out


def test_failed_turn_check_exports_root_events_incidents_and_turns(memory):
    from opentelemetry.trace import StatusCode

    provider, exporter = memory
    rep = tc.check_tracks(*bad_call(), SR, label="call-42")
    t0 = 1_700_000_000_000_000_000
    trace_id = rep.to_otel(tracer_provider=provider, start_time_unix_nano=t0)
    spans = _spans_by_name(exporter)
    (root,) = spans["hotato.turn_taking"]
    assert format(root.context.trace_id, "032x") == trace_id
    a = root.attributes
    assert a["hotato.passed"] is False
    assert a["session.id"] == "call-42" and a["gen_ai.conversation.id"] == "call-42"
    assert a["openinference.span.kind"] == "EVALUATOR"
    assert a["langfuse.observation.type"] == "evaluator"
    assert a["hotato.metric.dead_air_max_sec"] > 5.0
    assert json.loads(a["output.value"])["passed"] is False
    assert root.status.status_code == StatusCode.ERROR
    assert "dead_air" in root.status.description
    assert root.start_time == t0
    assert root.end_time == t0 + int(round(rep.duration_sec * 1e9))

    evals = {e.attributes["gen_ai.evaluation.name"]: e for e in root.events
             if e.name == "gen_ai.evaluation.result"}
    assert set(evals) == {"hotato.talk_over", "hotato.barge_in", "hotato.dead_air"}
    assert evals["hotato.dead_air"].attributes["gen_ai.evaluation.score.label"] == "fail"
    assert evals["hotato.barge_in"].attributes["gen_ai.evaluation.score.label"] == "pass"
    assert evals["hotato.dead_air"].attributes["gen_ai.evaluation.score.value"] == \
        rep.check("dead_air").measured_sec

    inc_spans = [s for name, ss in spans.items() if name.startswith("hotato.incident.")
                 for s in ss]
    assert len(inc_spans) == len(rep.incidents)
    for s in inc_spans:
        assert s.parent.span_id == root.context.span_id
        assert t0 <= s.start_time <= s.end_time <= root.end_time
    talk = spans["hotato.incident.talk-over"][0]
    assert talk.attributes["hotato.incident.severity"] == "CRITICAL"
    assert talk.status.status_code == StatusCode.ERROR
    gaps = spans.get("hotato.response_gap", [])
    assert len(gaps) == rep.metrics["turns"]


def test_passing_check_is_status_ok_and_carries_no_audio(memory):
    from opentelemetry.trace import StatusCode

    provider, exporter = memory
    tc.check_tracks(*clean_call(), SR).to_otel(tracer_provider=provider)
    spans = exporter.get_finished_spans()
    root = next(s for s in spans if s.name == "hotato.turn_taking")
    assert root.status.status_code == StatusCode.OK
    for s in spans:
        for v in (s.attributes or {}).values():
            assert not isinstance(v, bytes)
            assert len(str(v)) < 20_000


def test_autopsy_result_exports(memory, tmp_path):
    from hotato.autopsy import run_autopsy

    provider, exporter = memory
    p = tc.write_stereo_wav(tmp_path / "bad.wav", *bad_call(), SR)
    result, _ = run_autopsy(p)
    hotel.export_report(result, tracer_provider=provider)
    spans = _spans_by_name(exporter)
    (root,) = spans["hotato.autopsy"]
    assert root.attributes["session.id"] == result["id"]
    (ev,) = [e for e in root.events if e.name == "gen_ai.evaluation.result"]
    assert ev.attributes["gen_ai.evaluation.name"] == "hotato.critical_incidents"
    assert ev.attributes["gen_ai.evaluation.score.value"] == float(result["summary"]["critical"])
    ids = {s.attributes.get("hotato.incident.id") for n, ss in spans.items()
           if n.startswith("hotato.incident.") for s in ss}
    assert ids == {i["id"] for i in result["incidents"]}


def test_own_provider_uses_the_standard_env_endpoint(monkeypatch):
    pytest.importorskip("opentelemetry.exporter.otlp.proto.http.trace_exporter")
    import opentelemetry.exporter.otlp.proto.http.trace_exporter as mod

    calls = {}

    class Recording(mod.OTLPSpanExporter):
        def __init__(self, endpoint=None, headers=None, **kw):
            calls["endpoint"], calls["headers"] = endpoint, headers
            super().__init__(endpoint=endpoint or "http://127.0.0.1:9/v1/traces",
                             headers=headers)

        def export(self, spans):
            calls.setdefault("spans", []).extend(spans)
            from opentelemetry.sdk.trace.export import SpanExportResult
            return SpanExportResult.SUCCESS

    monkeypatch.setattr(mod, "OTLPSpanExporter", Recording)
    rep = tc.check_tracks(*clean_call(), SR)
    hotel.export_report(rep, endpoint="https://cloud.langfuse.com/api/public/otel",
                        headers="Authorization=Basic eA==", env={})
    assert calls["endpoint"] == "https://cloud.langfuse.com/api/public/otel/v1/traces"
    assert calls["headers"] == {"Authorization": "Basic eA=="}
    names = {s.name for s in calls["spans"]}
    assert "hotato.turn_taking" in names
    root = next(s for s in calls["spans"] if s.name == "hotato.turn_taking")
    assert root.resource.attributes["service.name"] == "hotato"
    # no endpoint given: the exporter is left to read OTEL_EXPORTER_OTLP_* itself
    calls.clear()
    hotel.export_report(rep, env={})
    assert calls["endpoint"] is None


def test_cli_autopsy_otel_flag(monkeypatch, tmp_path, capsys):
    pytest.importorskip("opentelemetry.exporter.otlp.proto.http.trace_exporter")
    from hotato import cli

    seen = {}

    def fake_export(result, endpoint=None, **kw):
        seen["kind"], seen["endpoint"] = result["kind"], endpoint
        return "0" * 32

    monkeypatch.setattr(hotel, "export_report", fake_export)
    monkeypatch.chdir(tmp_path)
    p = tc.write_stereo_wav(tmp_path / "bad.wav", *bad_call(), SR)
    assert cli._dispatch(["check", p, "--otel", "--otel-endpoint", "http://c:4318"]) == 0
    assert seen == {"kind": "autopsy", "endpoint": "http://c:4318"}
    assert "otel: trace" in capsys.readouterr().err
    # without the flag or HOTATO_OTEL_EXPORT nothing is exported
    seen.clear()
    monkeypatch.delenv("HOTATO_OTEL_EXPORT", raising=False)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://c:4318")
    assert cli._dispatch(["check", p]) == 0
    assert seen == {}
    monkeypatch.setenv("HOTATO_OTEL_EXPORT", "1")
    assert cli._dispatch(["check", p]) == 0
    assert seen["kind"] == "autopsy"


def test_cli_otel_without_the_extra_is_a_clean_exit_2(monkeypatch, tmp_path, capsys):
    import builtins

    from hotato import cli

    real_import = builtins.__import__

    def no_otel(name, *a, **kw):
        if name.startswith("opentelemetry"):
            raise ImportError("no otel")
        return real_import(name, *a, **kw)

    monkeypatch.setattr(builtins, "__import__", no_otel)
    monkeypatch.chdir(tmp_path)
    p = tc.write_stereo_wav(tmp_path / "c.wav", *clean_call(), SR)
    assert cli._dispatch(["check", p, "--otel"]) == 2
    assert "hotato[otel]" in capsys.readouterr().err
    assert not os.path.exists(tmp_path / "hotato-output")  # refused before analysis


def test_example_export_otel_main(memory, monkeypatch, tmp_path, capsys):
    import importlib.util
    import shutil
    import socket

    provider, exporter = memory
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    script = os.path.join(root, "examples", "otel-export", "export_otel.py")
    spec = importlib.util.spec_from_file_location("export_otel_example", script)
    example = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(example)

    def offline_export_many(reports, **kwargs):
        return hotel.export_many(reports, tracer_provider=provider, env={}, **kwargs)

    monkeypatch.setattr(example, "export_many", offline_export_many)

    def no_network(*args, **kwargs):
        raise AssertionError("offline example must not connect to a network")

    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket.socket, "connect_ex", no_network)

    good = os.path.join(root, "src", "hotato", "data", "audio", "01-hard-interruption.example.wav")
    bad = os.path.join(root, "src", "hotato", "data", "demo", "failing", "audio",
                       "fd-01-missed-interruption.example.wav")
    folder = tmp_path / "recordings"
    folder.mkdir()
    shutil.copy(good, folder / "01-hard-interruption.example.wav")
    shutil.copy(bad, folder / "fd-01-missed-interruption.example.wav")
    assert example.main(str(folder)) == 1
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 2
    assert lines[0].startswith("PASS 01-hard-interruption.example.wav  trace ")
    assert lines[1].startswith("FAIL fd-01-missed-interruption.example.wav  trace ")
    assert len(lines[0].rsplit(" ", 1)[1]) == 32
    assert len(lines[1].rsplit(" ", 1)[1]) == 32
    assert exporter.get_finished_spans()

    empty = tmp_path / "empty"
    empty.mkdir()
    assert example.main(str(empty)) == 0
    assert capsys.readouterr().out == ""

    one_channel = os.path.join(root, "examples", "funnel-demo", "audio",
                               "fd-01-missed-interruption.caller.wav")
    single = tmp_path / "single"
    single.mkdir()
    shutil.copy(one_channel, single / "caller.wav")
    exporter.clear()
    with pytest.raises(ValueError, match="1 channel"):
        example.main(str(single))
    assert not exporter.get_finished_spans()
