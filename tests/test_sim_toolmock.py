"""The tool-mock server: routing, conditional responses, failures, the call log."""

import json
import threading
import urllib.error
import urllib.request

import pytest

from hotato import cli
from hotato.sim import toolmock as T

from ._hang import local_response


def _call(url, body=None, method="POST"):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with local_response(req) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


@pytest.fixture
def server(tmp_path):
    spec = T.example_spec()
    spec["tools"][0]["delay_ms"] = 0
    spec["tools"].append({"name": "flaky", "method": "GET", "path": "/flaky", "failure_rate": 1.0,
                          "responses": [{"body": {"ok": True}}]})
    log = tmp_path / "calls.jsonl"
    mock = T.ToolMock(spec, str(log))
    srv = T.make_server(mock)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}", log
    srv.shutdown()
    srv.server_close()
    mock.close()


def test_conditional_default_failure_and_unknown_route(server):
    base, log = server
    assert _call(base + "/orders/lookup", {"order_id": "A-1001"}) == (200, {"order_id": "A-1001", "status": "shipped"})
    assert _call(base + "/orders/lookup", {"order_id": "zzz"})[0] == 404
    assert _call(base + "/flaky", method="GET")[0] == 503
    assert _call(base + "/nope", {})[0] == 404
    rows = [json.loads(line) for line in log.read_text().splitlines()]
    assert [r["tool"] for r in rows] == ["lookup_order", "lookup_order", "flaky", None]
    summary = T.summarize(str(log))
    assert summary["tools"]["lookup_order"]["status"] == {"200": 1, "404": 1}


@pytest.mark.parametrize("bad", [
    {}, {"kind": T.KIND, "tools": []},
    {"kind": T.KIND, "tools": [{"name": "a", "path": "x", "responses": [{}]}]},
    {"kind": T.KIND, "tools": [{"name": "a", "path": "/x", "failure_rate": 2, "responses": [{}]}]},
    {"kind": T.KIND, "tools": [{"name": "a", "path": "/x", "responses": [{"status": 99}]}]},
])
def test_bad_spec_refused(bad):
    with pytest.raises(ValueError):
        T.validate_spec(bad)


def test_failure_draws_are_seeded():
    spec = {"kind": T.KIND, "seed": 4, "tools": [{"name": "t", "path": "/t", "failure_rate": 0.5,
                                                   "responses": [{}]}]}
    runs = []
    for _ in range(2):
        m = T.ToolMock(spec)
        runs.append([m.handle("POST", "/t", b"")[0] for _ in range(20)])
    assert runs[0] == runs[1] and 503 in runs[0] and 200 in runs[0]


def test_cli_init_calls_expect(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert cli.main(["mock", "init"]) == 0
    assert cli.main(["mock", "init"]) == 2
    (tmp_path / "c.jsonl").write_text(json.dumps({"tool": "lookup_order", "status": 200}) + "\n")
    capsys.readouterr()
    assert cli.main(["mock", "calls", "c.jsonl", "--expect-tool", "lookup_order"]) == 0
    assert cli.main(["mock", "calls", "c.jsonl", "--expect-tool", "book"]) == 1
    assert cli.main(["mock", "serve", "missing.json"]) == 2


def test_cli_serve_runs_and_stops(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    cli.main(["mock", "init"])
    assert cli.main(["mock", "serve", "toolmock.json", "--port", "0", "--duration", "0.2"]) == 0
    assert "serving 1 mocked tool" in capsys.readouterr().out


def test_cli_json_output(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert cli.main(["mock", "init", "--format", "json"]) == 0
    assert json.loads(capsys.readouterr().out)["kind"] == "mock-init"
    assert cli.main(["mock", "serve", "toolmock.json", "--port", "0", "--duration", "0.2",
                     "--format", "json"]) == 0
    lines = [json.loads(x) for x in capsys.readouterr().out.splitlines()]
    assert [x["state"] for x in lines] == ["listening", "stopped"]
    assert lines[0]["tools"] == ["lookup_order"]


def test_mock_backend_commits_only_successful_requests():
    spec = T.example_spec()
    spec['mock_backend'] = {'state': {'order': {'paid': True}}, 'on_call': {
        'lookup_order': {'order': {'id': {'$arg': 'order_id'}}}}}
    mock = T.ToolMock(spec)
    assert mock.handle('POST', '/orders/lookup', b'{"order_id":"A-1001"}')[0] == 200
    assert mock.handle('POST', '/orders/lookup', b'{"order_id":"wrong"}')[0] == 404
    assert mock.state == {'order': {'paid': True, 'id': 'A-1001'}}
    assert T.ToolMock(spec).state == {'order': {'paid': True}}


@pytest.mark.parametrize("seat,code", [("B-42", 0), ("B-43", 1)])
def test_mock_replay_checks_logged_requests_not_script(tmp_path, capsys, seat, code):
    backend = {"on_call": {"book": {"booking": {"seat": {"$arg": "seat"}}}}}
    doc = {"kind": "hotato.scenario", "version": 1, "id": "booking",
           "goal": {"type": "book", "target": "B-42"},
           "caller": {"script": [{"say": "Book B-42"}]},
           "agent_mock": {"tools": [{"name": "book", "arguments": {"seat": "B-42"}}]},
           "mock_backend": backend, "assertions": {"version": 1, "assertions": [
               {"id": "tries", "kind": "tool_call", "name": "book", "count": 2},
               {"id": "first", "kind": "tool_call", "name": "book",
                "args_equal": {"seat": "B-42"}},
               {"id": "saved", "kind": "state", "resource": "booking", "expect": {"seat": "B-42"}},
           ]}}
    scenario = tmp_path / "booking.json"
    scenario.write_text(json.dumps(doc))
    log = tmp_path / "calls.jsonl"
    mock = T.ToolMock({"kind": T.KIND, "mock_backend": backend, "tools": [
        {"name": "book", "path": "/book", "responses": [
            {"when": {"seat": "taken"}, "status": 409}, {"status": 201}]}]}, str(log))
    mock.handle("POST", "/book", json.dumps({"seat": seat}).encode())
    mock.handle("POST", "/book", b'{"seat":"taken"}')
    mock.close()
    args = ["mock", "calls", str(log), "--scenario", str(scenario)]
    assert cli.main(args + ["--format", "json"]) == code
    report = json.loads(capsys.readouterr().out)
    assert report["calls"] == 2
    tries, first, saved = report["assertions"]["results"]
    assert tries["status"] == "PASS" and tries["actual"]["count"] == 2
    assert saved["actual"] == mock.state["booking"] == {"seat": seat}
    assert first["status"] == saved["status"] == ("FAIL" if code else "PASS")
    assert cli.main(args) == code
    assert "measured" in capsys.readouterr().out
    assert cli.main(args + ["--expect-tool", "missing"]) == 1
    log.write_text('{"tool":"book","status":200}\n')
    assert cli.main(args) == 2
    assert "request" in capsys.readouterr().err


@pytest.mark.parametrize('fields,status', [
    ({'result': {'success': False}}, 'FAIL'),
    ({'result': {}, 'error': 'timeout'}, 'FAIL'),
    ({'result': {}, 'attributes': {'hotato.result.failed': True}}, 'FAIL'),
    ({'result': {}, 'attributes': {'hotato.content.redacted': True}}, 'INCONCLUSIVE'),
    ({'result': {'status': 'pending'}}, 'INCONCLUSIVE'),
    ({}, 'INCONCLUSIVE'),
    ({'result': {'ok': True}}, 'PASS'),
])
def test_mock_replay_uses_the_same_evidence_as_tool_result(fields, status):
    from hotato import assert_ as checks
    spans = [dict(type='tool_call', name='book', **fields)]
    backend = {'on_call': {'book': {'booking': {'saved': True}}}}
    ctx = checks.build_context(spans=spans, state_adapter=T.replay_backend(backend, spans))
    env = checks.run_assertions({'version': 1, 'assertions': [
        {'id': 'receipt', 'kind': 'tool_result', 'name': 'book'},
        {'id': 'wrote', 'kind': 'state', 'resource': 'booking', 'expect': {'saved': True}}]}, ctx)
    assert [r['status'] for r in env['results']] == [status, status]
