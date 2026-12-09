"""hotato cloud, the OTLP/HTTP trace receiver (POST /v1/traces): JSON and
protobuf bodies, gzip, the project token as the only scope, attaching to a
call that already exists or creating one, batches of one trace joining one
call, the latency-by-stage card on the call page and the trace page. Skips
cleanly without the cloud extra; no network."""

from __future__ import annotations

import copy
import gzip
import json
import os
import re
import zlib

import pytest

for _mod in ("fastapi", "sqlalchemy", "jinja2", "argon2", "cryptography", "httpx", "multipart"):
    pytest.importorskip(_mod)

from sqlalchemy import select  # noqa: E402

from hotato.cloud import db as m  # noqa: E402
from hotato.cloud import otlp  # noqa: E402
from hotato.cloud.app import create_app  # noqa: E402
from hotato.cloud.config import Settings  # noqa: E402
from tests import _otlp_proto as pb  # noqa: E402
from tests.test_cloud_callpage import Browser, event, push  # noqa: E402

SECRET = "test-secret-test-secret-test-secret"
PW = "correct horse battery"
HERE = os.path.join(os.path.dirname(__file__), "data", "otel")


def load(name):
    with open(os.path.join(HERE, name)) as f:
        return json.load(f)


@pytest.fixture()
def app(tmp_path):
    return create_app(Settings.from_env(secret=SECRET, database_url="sqlite://",
                                        allow_signup=True, artifact_dir=str(tmp_path / "art")))


def signup(app, email, org):
    b = Browser(app)
    r = b.post("/signup", {"email": email, "password": PW, "org_name": org}, form_page="/signup")
    assert r.status_code == 303
    b.pid = re.search(r"/p/([0-9a-f]+)/", r.headers["location"]).group(1)
    r = b.post(f"/p/{b.pid}/settings/tokens", {"name": "otel"}, form_page=f"/p/{b.pid}/settings")
    b.token = re.search(r"hto_[A-Za-z0-9_\-]+", r.text).group(0)
    return b


@pytest.fixture()
def alice(app):
    return signup(app, "alice@example.com", "Acme")


def send(b, doc, *, token=None, ct="application/json", raw=None, headers=None):
    body = raw if raw is not None else json.dumps(doc).encode()
    h = {"Authorization": f"Bearer {token or b.token}", "Content-Type": ct}
    h.update(headers or {})
    return b.c.post("/v1/traces", content=body, headers=h)


def calls(app, pid):
    with app.state.sessions() as db:
        return db.scalars(select(m.Call).where(m.Call.project_id == pid)).all()


def trace_row(app, call_pk):
    with app.state.sessions() as db:
        return db.get(m.CallTrace, call_pk)


def stage(row, key):
    s = next(x for x in row.latency["stages"] if x["stage"] == key)
    return s["status"], s["p50_ms"], s["p95_ms"], s["n"]


# --- create, attach -----------------------------------------------------------

def test_genai_trace_creates_a_call_with_latency_by_stage(app, alice):
    r = send(alice, load("otlp-genai-realtime.json"))
    assert r.status_code == 200, r.text
    assert r.json() == {}
    assert r.headers["x-hotato-calls-created"] == "1"
    (c,) = calls(app, alice.pid)
    assert c.call_id == "conv_realtime_01" and c.agent_id == "voice-concierge"
    assert c.stack == "otel" and c.duration_s == 50.0 and c.incidents == []
    row = trace_row(app, c.id)
    assert row.origin == "otlp" and row.n_spans == 11
    assert stage(row, "e2e") == ("measured", 470.0, 610.0, 5)
    assert all("gen_ai.input.messages" not in s["attributes"] for s in row.spans)

    page = alice.page(f"/p/{alice.pid}/calls/{c.id}")
    assert page.status_code == 200
    assert "Latency by stage" in page.text and "470 ms" in page.text
    assert "created from an OpenTelemetry trace" in page.text
    assert f"/p/{alice.pid}/calls/{c.id}/trace" in page.text

    tp = alice.page(f"/p/{alice.pid}/calls/{c.id}/trace")
    assert tp.status_code == 200
    for text in ("Turn detection", "End-to-end response", "610 ms", "realtime_inference",
                 "one turn per LLM call", '<svg class="tl-svg"'):
        assert text in tp.text, text


def test_trace_attaches_to_the_call_whose_id_it_carries(app, alice):
    barge = {"type": "barge-in", "severity": "critical", "at_s": 1.99, "detail": "overlap"}
    push(alice, event("conv_realtime_01", incidents=[barge], score=60.0))
    r = send(alice, load("otlp-genai-realtime.json"))
    assert r.status_code == 200
    assert (r.headers["x-hotato-calls-created"], r.headers["x-hotato-calls-attached"]) == ("0", "1")
    (c,) = calls(app, alice.pid)
    assert c.score == 60.0 and c.stack == "vapi" and len(c.incidents) == 1
    assert c.duration_s == 12.0  # the scored call keeps its own fields
    row = trace_row(app, c.id)
    assert row.origin == "attached"
    page = alice.page(f"/p/{alice.pid}/calls/{c.id}").text
    assert "Latency by stage" in page and "not scored" not in page
    assert "trace attached to this call" in alice.page(f"/p/{alice.pid}/calls/{c.id}/trace").text


def test_hotato_call_id_attribute_joins_a_platform_call(app, alice):
    push(alice, event("vapi-call-123"))
    doc = load("otlp-livekit-agents.json")
    root = doc["resourceSpans"][0]["scopeSpans"][0]["spans"][0]
    root["attributes"].append({"key": "hotato.call_id", "value": {"stringValue": "vapi-call-123"}})
    r = send(alice, doc)
    assert r.headers["x-hotato-calls-attached"] == "1"
    (c,) = calls(app, alice.pid)
    assert stage(trace_row(app, c.id), "turn_detection") == ("measured", 450.0, 610.0, 5)


def test_a_later_id_candidate_still_attaches(app, alice):
    push(alice, event("sess_5j66UpCpwteGg4YSxUnt7lPY"))
    r = send(alice, load("otlp-genai-realtime.json"))
    assert r.headers["x-hotato-calls-attached"] == "1"
    assert [c.call_id for c in calls(app, alice.pid)] == ["sess_5j66UpCpwteGg4YSxUnt7lPY"]


# --- encodings ------------------------------------------------------------------

def test_protobuf_body_gets_a_protobuf_response(app, alice):
    raw = pb.export_request(load("otlp-livekit-agents.json"))
    r = send(alice, None, raw=raw, ct="application/x-protobuf")
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("application/x-protobuf")
    assert r.content == b""
    (c,) = calls(app, alice.pid)
    assert c.call_id == "call-7f3a" and c.stack == "livekit" and c.agent_id == "concierge"
    row = trace_row(app, c.id)
    assert stage(row, "turn_detection") == ("measured", 450.0, 610.0, 5)
    assert stage(row, "e2e") == ("measured", 1340.0, 1420.0, 5)


def test_gzip_bodies_are_read(app, alice):
    raw = gzip.compress(json.dumps(load("otlp-pipecat.json")).encode())
    r = send(alice, None, raw=raw, headers={"Content-Encoding": "gzip"})
    assert r.status_code == 200, r.text
    (c,) = calls(app, alice.pid)
    assert c.call_id == "pc-conv-42" and c.stack == "pipecat"


@pytest.mark.parametrize("wbits", [15, -15], ids=["zlib", "raw"])
def test_deflate_bodies_are_read(app, alice, wbits):
    c = zlib.compressobj(wbits=wbits)
    raw = c.compress(json.dumps(load("otlp-pipecat.json")).encode()) + c.flush()
    r = send(alice, None, raw=raw, headers={"Content-Encoding": "deflate"})
    assert r.status_code == 200, r.text
    assert [c.call_id for c in calls(app, alice.pid)] == ["pc-conv-42"]


def test_multi_member_gzip_is_read_whole(app, alice):
    a, b = load("otlp-pipecat.json"), load("otlp-livekit-agents.json")
    a["resourceSpans"] += b["resourceSpans"]
    text = json.dumps(a).encode()
    half = len(text) // 2
    raw = gzip.compress(text[:half]) + gzip.compress(text[half:])
    r = send(alice, None, raw=raw, headers={"Content-Encoding": "gzip"})
    assert r.status_code == 200, r.text
    assert len(calls(app, alice.pid)) == 2


def test_trailing_bytes_after_deflate_are_refused(app, alice):
    raw = zlib.compress(json.dumps(load("otlp-pipecat.json")).encode()) + b"junk"
    r = send(alice, None, raw=raw, headers={"Content-Encoding": "deflate"})
    assert r.status_code == 400
    assert calls(app, alice.pid) == []


def test_batches_of_one_trace_join_one_call(app, alice):
    whole = load("otlp-pipecat.json")
    spans = whole["resourceSpans"][0]["scopeSpans"][0]["spans"]
    ids = {s["spanId"] for s in spans if s["name"] in ("conversation", "turn")}

    def part(keep):
        d = copy.deepcopy(whole)
        d["resourceSpans"][0]["scopeSpans"][0]["spans"] = [s for s in spans if keep(s)]
        return d

    # the service spans first: no span in this batch names the conversation
    r1 = send(alice, part(lambda s: s["spanId"] not in ids))
    assert r1.headers["x-hotato-calls-created"] == "1"
    (c1,) = calls(app, alice.pid)
    assert c1.call_id == "4bf92f3577b34da6a3ce929d0e0e4736"  # keyed by its trace id
    r2 = send(alice, part(lambda s: s["spanId"] in ids))
    assert r2.headers["x-hotato-calls-created"] == "0"
    (c2,) = calls(app, alice.pid)
    assert c2.id == c1.id
    row = trace_row(app, c2.id)
    assert row.n_spans == len(spans)
    assert stage(row, "e2e") == ("measured", 1150.0, 1300.0, 5)
    assert stage(row, "llm_ttft") == ("measured", 450.0, 620.0, 5)
    send(alice, whole)  # a re-sent batch adds no span twice
    assert trace_row(app, c2.id).n_spans == len(spans)


def test_spans_over_the_call_limit_are_reported(app, alice, monkeypatch):
    monkeypatch.setattr(otlp, "MAX_SPANS_PER_CALL", 10)
    r = send(alice, load("otlp-pipecat.json"))
    assert r.status_code == 200
    ps = r.json()["partialSuccess"]
    assert ps["rejectedSpans"] == "11" and "10-span limit" in ps["errorMessage"]
    raw = pb.export_request(load("otlp-livekit-agents.json"))
    r = send(alice, None, raw=raw, ct="application/x-protobuf")
    assert r.content.startswith(b"\x0a") and b"span limit" in r.content


# --- scope and errors -------------------------------------------------------------

def test_the_token_is_the_only_scope(app, alice):
    bob = signup(app, "bob@example.com", "Other")
    push(alice, event("pc-conv-42"))
    r = send(bob, load("otlp-pipecat.json"))
    assert r.headers["x-hotato-calls-created"] == "1"
    (a,) = calls(app, alice.pid)
    assert trace_row(app, a.id) is None
    (b,) = calls(app, bob.pid)
    assert b.call_id == "pc-conv-42" and trace_row(app, b.id) is not None
    assert alice.page(f"/p/{bob.pid}/calls/{b.id}/trace").status_code in (403, 404)


@pytest.mark.parametrize("headers,code", [
    ({}, 401),
    ({"Authorization": "Bearer hto_nope"}, 401),
])
def test_requests_without_a_valid_token_are_refused(app, alice, headers, code):
    h = {"Content-Type": "application/json", **headers}
    r = alice.c.post("/v1/traces", content=b"{}", headers=h)
    assert r.status_code == code
    assert r.json()["code"] == code
    assert calls(app, alice.pid) == []


def test_revoked_token_is_refused(app, alice):
    with app.state.sessions() as db:
        tok = db.scalars(select(m.ApiToken)).one()
        tok.revoked_at = m.utcnow()
        db.commit()
    assert send(alice, load("otlp-pipecat.json")).status_code == 401


@pytest.mark.parametrize("raw,ct,code", [
    (b"{}", "text/plain", 415),
    (b"not json", "application/json", 400),
    (b"\x0a\x05abc", "application/x-protobuf", 400),
])
def test_unreadable_bodies(app, alice, raw, ct, code):
    r = send(alice, None, raw=raw, ct=ct)
    assert r.status_code == code
    assert calls(app, alice.pid) == []


def test_unknown_content_encoding_is_refused(app, alice):
    r = send(alice, load("otlp-pipecat.json"), headers={"Content-Encoding": "br"})
    assert r.status_code == 415


def test_an_empty_export_is_accepted(app, alice):
    r = send(alice, {"resourceSpans": []})
    assert r.status_code == 200 and r.json() == {}
    assert calls(app, alice.pid) == []


def test_trace_page_404s_for_a_call_without_a_trace(app, alice):
    push(alice, event("plain"))
    (c,) = calls(app, alice.pid)
    assert alice.page(f"/p/{alice.pid}/calls/{c.id}/trace").status_code == 404
    assert "Latency by stage" not in alice.page(f"/p/{alice.pid}/calls/{c.id}").text


def test_truncated_gzip_is_refused(app, alice):
    raw = gzip.compress(json.dumps(load("otlp-pipecat.json")).encode())
    r = send(alice, None, raw=raw[:len(raw) // 2], headers={"Content-Encoding": "gzip"})
    assert r.status_code == 400
    assert calls(app, alice.pid) == []


def test_spans_without_a_span_id_are_rejected(app, alice):
    doc = load("otlp-pipecat.json")
    doc["resourceSpans"][0]["scopeSpans"][0]["spans"][1].pop("spanId")
    r = send(alice, doc)
    ps = r.json()["partialSuccess"]
    assert ps["rejectedSpans"] == "1" and "span id" in ps["errorMessage"]
    (c,) = calls(app, alice.pid)
    assert trace_row(app, c.id).n_spans == 20


def test_stored_spans_carry_no_resource(app, alice):
    send(alice, load("otlp-pipecat.json"))
    (c,) = calls(app, alice.pid)
    assert all("resource" not in s for s in trace_row(app, c.id).spans)


def test_calls_past_the_request_limit_are_reported(app, alice, monkeypatch):
    monkeypatch.setattr(otlp, "MAX_CALLS_PER_REQUEST", 1)
    a, b = load("otlp-pipecat.json"), load("otlp-livekit-agents.json")
    a["resourceSpans"] += b["resourceSpans"]
    r = send(alice, a)
    assert r.headers["x-hotato-calls-created"] == "1"
    assert "past the first 1 calls" in r.json()["partialSuccess"]["errorMessage"]
    assert len(calls(app, alice.pid)) == 1


def test_a_lost_race_starts_over_and_attaches(app, alice, monkeypatch):
    real = otlp.ingest
    state = {"n": 0}

    def racing(request, db, project, doc):
        state["n"] += 1
        if state["n"] == 1:  # another request files the same call first
            with app.state.sessions() as other:
                p = other.get(m.Project, project.id)
                real(request, other, p, copy.deepcopy(doc))
            raise otlp.IntegrityError("insert", {}, Exception("unique"))
        return real(request, db, project, doc)

    monkeypatch.setattr(otlp, "ingest", racing)
    r = send(alice, load("otlp-pipecat.json"))
    assert r.status_code == 200 and r.headers["x-hotato-calls-created"] == "0"
    (c,) = calls(app, alice.pid)
    assert trace_row(app, c.id).n_spans == 21


def test_losing_the_race_twice_is_a_retryable_503(app, alice, monkeypatch):
    def always_loses(request, db, project, doc):
        raise otlp.IntegrityError("insert", {}, Exception("unique"))

    monkeypatch.setattr(otlp, "ingest", always_loses)
    r = send(alice, load("otlp-pipecat.json"))
    assert r.status_code == 503 and r.headers["retry-after"] == "1"
    assert calls(app, alice.pid) == []
