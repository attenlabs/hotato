"""End to end, through the real CLI and real local sockets: a chat agent and a phone
dial-in, each driven by a simulated caller and the result used."""

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from hotato import cli, drive
from hotato._engine.audio import read_wav
from tests import _drive_fakes as fakes

SCENARIO = {
    "kind": "hotato.scenario", "version": 1, "id": "e2e",
    "goal": {"type": "get_refund", "target": "order A-1001"},
    "caller": {"script": [{"say": "Hi, I need a refund for order A-1001."},
                          {"say": "Please send it to my card."}],
                "behavior": {"backchannels": {"probability": 0.0}}},
    "environment": {"locale": "en-US", "route": "chat"}, "seed": 1,
}


@pytest.fixture
def chat_agent():
    seen = []

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append(body)
            out = json.dumps({"text": f"Agent reply {body['turn_index']}"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}/chat", seen
    srv.shutdown()


def test_chat_agent_end_to_end(tmp_path, capsys, monkeypatch, chat_agent):
    url, seen = chat_agent
    monkeypatch.chdir(tmp_path)
    (tmp_path / "s.json").write_text(json.dumps(SCENARIO))
    rc = cli.main(["simulate", "s.json", "--chat", url, "--out", "out", "--format", "json"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert [b["text"] for b in seen] == [t["say"] for t in SCENARIO["caller"]["script"]]
    transcript = json.loads((tmp_path / "out" / "chat-transcript.json").read_text())
    assert transcript["origin"]["kind"] == "simulated"
    texts = json.dumps(transcript)
    assert "Agent reply 0" in texts and "Agent reply 1" in texts
    assert payload["scenario_id"] == "e2e"


def test_chat_refuses_a_non_local_agent_without_opt_in(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "s.json").write_text(json.dumps(SCENARIO))
    assert cli.main(["simulate", "s.json", "--chat", "http://203.0.113.9/chat"]) == 2


def test_phone_dial_in_end_to_end(tmp_path, monkeypatch):
    """A scripted caller dials the agent's number (a local stand-in for the provider),
    the dual-channel recording comes back as a file `hotato check` reads."""
    monkeypatch.setenv("HOTATO_ALLOW_PRIVATE_URLS", "1")
    rec = fakes.Recorder()
    server, base = fakes.start(fakes.twilio_handler(rec, fakes.stereo_wav_bytes(tmp_path)))
    try:
        result = drive.place_call_twilio(
            SCENARIO, to_number="+15005550001", from_number="+15005550002", sid="AC1",
            token="tok", base_url=base, poll_interval=0, max_wait=5,
            out_path=str(tmp_path / "call.wav"))
    finally:
        server.shutdown()
    assert result["origin"]["caller"] == "scripted-twiml" and result["status"] == "completed"
    assert read_wav(result["recording"]).num_channels == 2
    assert "Hi, I need a refund" in rec.by("POST", "/Calls.json")[0]["body"]["Twiml"]
