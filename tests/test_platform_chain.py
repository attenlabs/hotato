"""One run through the whole platform, with no network and no real model.

generate -> simulate (persona plus tool mock) -> judge -> results store ->
monitor alert -> pin -> prove. Every step is the real CLI command. The only
servers are on 127.0.0.1: a fake chat agent that calls the tool mock, a fake
OpenAI-compatible model server for the judge, and a receiver that stands in
for the alert webhook.
"""
from __future__ import annotations

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from urllib.request import Request

import pytest

from hotato import cli, llm, store
from hotato import commands as _commands
from hotato.sim import toolmock

from ._hang import local_response
from .test_judge_command import _Fake
from .test_monitor import BARGE, Receiver
from .test_monitor_sessions import _session


def _serve(handler):
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOTATO_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HOTATO_STORE", str(tmp_path / "hotato.db"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    for k in (llm.URL_ENV, llm.MODEL_ENV, llm.TIMEOUT_ENV, llm.KEY_ENV,
              llm.ALLOW_REMOTE_ENV, "HOTATO_JUDGE", "HOTATO_SLACK_WEBHOOK_URL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _run(argv, capsys):
    rc = cli.main(argv)
    out = capsys.readouterr().out
    return rc, out


PROMPT = ("You are a booking agent for a dental clinic. You can look up and move "
          "appointments. Never share other patients data.\n")


class _Agent(BaseHTTPRequestHandler):
    """A chat agent that looks the order up in the tool mock, then answers."""

    tool_url = ""

    def log_message(self, *a):
        pass

    def do_POST(self):
        turn = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        req = Request(type(self).tool_url + "/orders/lookup", method="POST",
                      data=json.dumps({"order_id": "A-1001"}).encode(),
                      headers={"Content-Type": "application/json"})
        with local_response(req) as resp:
            status = json.loads(resp.read())["status"]
        out = json.dumps({"text": f"Your order is {status}. (turn {turn['turn_index']})"}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


def test_the_platform_chain_runs_offline(home, capsys, monkeypatch):
    # -- generate: scenarios and test cases from a system prompt, offline
    (home / "prompt.txt").write_text(PROMPT)
    rc, out = _run(["scenario", "generate", "--prompt", "prompt.txt", "--max", "1",
                    "--out", "scenarios", "--format", "json"], capsys)
    assert rc == 0
    (scenario,) = sorted((home / "scenarios").glob("*.scenario.json"))
    rc, out = _run(["generate", "--from-prompt", "prompt.txt", "--max", "2", "--out", "cases",
                    "--format", "json"], capsys)
    assert rc == 0 and json.loads(out)["scenarios"]

    # -- simulate with a persona and a tool mock behind the agent
    rc, out = _run(["persona", "build", "hurried", "--emotion", "impatient",
                    "--interruption", "occasional", "--out", "persona.json",
                    "--format", "json"], capsys)
    assert rc == 0
    rc, out = _run(["mock", "init", "tools.json", "--format", "json"], capsys)
    assert rc == 0
    mock = toolmock.ToolMock(json.loads((home / "tools.json").read_text()),
                             log_path=str(home / "tools.log"))
    tool_srv = toolmock.make_server(mock)
    threading.Thread(target=tool_srv.serve_forever, daemon=True).start()
    _Agent.tool_url = f"http://127.0.0.1:{tool_srv.server_address[1]}"
    agent_srv = _serve(_Agent)
    try:
        rc, out = _run(["simulate", str(scenario), "--persona", "persona.json",
                        "--chat", f"http://127.0.0.1:{agent_srv.server_address[1]}/chat",
                        "--out", "sim", "--record", "--format", "json"], capsys)
    finally:
        agent_srv.shutdown()
        tool_srv.shutdown()
        mock.close()
    assert rc == 0, out
    sim = json.loads(out)
    assert sim["store"]["run_id"]  # --record works with --chat
    assert sim["next"].startswith("hotato judge run")  # the next step names a live command
    assert [c["tool"] for c in mock.calls] and all(c["tool"] == "lookup_order" for c in mock.calls)
    transcript = json.loads((home / "sim" / "chat-transcript.json").read_text())
    assert transcript["origin"]["kind"] == "simulated"
    assert "Your order is shipped" in json.dumps(transcript)
    rc, out = _run(["mock", "calls", str(home / "tools.log"), "--expect-tool", "lookup_order",
                    "--format", "json"], capsys)
    assert rc == 0, out

    # -- the simulated run is in the results store, labelled simulated
    with store.open_store() as db:
        kinds = [r["kind"] for r in db.runs()]
    assert "simulate" in kinds

    # -- judge the simulated transcript with a fake local model, and save it
    model = HTTPServer(("127.0.0.1", 0), _Fake)
    threading.Thread(target=model.serve_forever, daemon=True).start()
    monkeypatch.setenv(llm.URL_ENV, f"http://127.0.0.1:{model.server_address[1]}/v1")
    try:
        rc, out = _run(["judge", "run", "--pack", "task-completion", "--transcript",
                        "sim/chat-transcript.json", "--save", "--format", "json"], capsys)
    finally:
        model.shutdown()
    assert rc == 0, out
    assert json.loads(out)["results"]
    with store.open_store() as db:
        assert any(j["model"] for j in db.judgments())
        platforms = {c["platform"] for c in db.calls()}
    assert "simulated" in platforms

    # -- monitor: a finished session trips a rule, and the alert reaches the receiver
    sessions = home / "hotato-output"
    _session(sessions, "livekit", "lk", BARGE)
    rules = home / "rules.json"
    rules.write_text(json.dumps([{"id": "low-score", "channels": ["webhook"],
                                  "when": {"metric": "score", "op": "<", "value": 101}}]))
    rx = Receiver()
    try:
        rc, out = _run(["monitor", "run", "--stack", "livekit", "--sessions", str(sessions),
                        "--once", "--rules", str(rules), "--store", "monitor",
                        "--webhook-url", rx.url + "/alert"], capsys)
    finally:
        rx.close()
    assert rc == 0, out
    assert len(rx.bodies("/alert")) == 1
    with store.open_store() as db:
        assert "monitor" in [r["kind"] for r in db.runs()]
        assert db.alerts()

    # -- pin the monitored call as a failure contract, then prove it
    events = sorted(os.listdir(home / "monitor" / "events"))
    call_id = json.loads((home / "monitor" / "events" / events[0]).read_text())["call_id"]
    rc, out = _run(["monitor", "pin", call_id, "--store", "monitor", "--out", "contracts"], capsys)
    assert rc == 0, out
    assert os.listdir(home / "contracts")
    rc, out = _run(["prove", "--contracts", "contracts", "--out", "proof"], capsys)
    assert (home / "proof" / "proof.json").exists()
    proof = json.loads((home / "proof" / "proof.json").read_text())
    # the pinned clip still shows the missed yield, so the frozen contract lane fails
    assert rc == 1 and proof["overall"] == "fail"
    assert [(lane["lane"], lane["verdict"]) for lane in proof["lanes"]] == [("contracts", "fail")]


def _registered():
    return _commands.registered_names()


@pytest.mark.skipif("ui" not in _registered(),
                    reason="needs the `hotato ui` command (not on main yet)")
def test_the_console_opens_on_the_chain_store(home, capsys):
    """Turns on when `hotato ui` is registered: it must answer --help."""
    with pytest.raises(SystemExit) as stop:
        cli.main(["ui", "--help"])
    assert stop.value.code == 0
    assert "usage:" in capsys.readouterr().out


def _prove_has_ab():
    parser = cli.build_parser()
    sub = next(a for a in parser._actions if hasattr(a, "choices") and a.choices and "prove" in a.choices)
    return "--ab" in sub.choices["prove"]._option_string_actions


@pytest.mark.skipif(not _prove_has_ab(),
                    reason="needs `hotato prove --ab` (not on main yet)")
def test_prove_ab_is_listed_in_its_help(capsys):
    """Turns on when `prove --ab` is registered: the help must describe it."""
    with pytest.raises(SystemExit):
        cli.main(["prove", "--help"])
    assert "--ab" in capsys.readouterr().out
