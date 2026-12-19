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
