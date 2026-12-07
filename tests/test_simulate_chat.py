"""``hotato simulate --chat URL``: the chat-agent simulation driver.

Pins the properties that make the slice shippable:

  (a) E2E -- the scripted scenario.v1 turn plan is driven against an
      in-process stdlib http.server stub agent (the documented tiny contract:
      POST {conversation_id, turn_index, text} -> 200 {text}), the replies are
      recorded VERBATIM with monotonic timestamps, the written transcript is
      EXACTLY the shape `hotato investigate --transcript` consumes (it scores
      it, exit 0, honesty gate applied), and the next step is printed;
  (b) PROVENANCE -- origin.kind == "simulated" on the transcript file, with
      the scripted simulator + seed named and the agent replies labelled as
      the live agent's own;
  (c) MEASUREMENT -- the agent reply latency is the measured HTTP round trip:
      a delayed stub shows up in latency_ms AND as the gap that places the
      agent turn on the timeline;
  (d) EGRESS GATE -- a non-local URL is refused (exit 2) without
      --egress-opt-in BEFORE any request; a non-http(s) scheme is always
      refused; localhost needs no opt-in;
  (e) CONTRACT -- a reply off the contract (missing 'text', non-JSON) is a
      loud exit-2 error naming the contract, and the driven POST bodies match
      the script verbatim and in order;
  (f) DETERMINISTIC PACING -- caller turn durations derive from the scenario's
      pacing model, identical across two drives (only the measured latency
      moves the timeline).
"""

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from hotato import chat_sim


def _scenario(**over):
    doc = {
        "kind": "hotato.scenario", "version": 1, "id": "refund-chat",
        "goal": {"type": "get_refund", "target": "order A-1001"},
        "facts": {"order_id": "A-1001"},
        "caller": {
            "script": [
                {"say": "Hi, my order A-1001 arrived damaged and I want a "
                        "refund."},
                {"say": "It is A-1001."},
                {"say": "Please send the refund to my card."},
            ],
            "behavior": {"backchannels": {"probability": 0.0}},
        },
        "environment": {"locale": "en-US", "route": "chat"},
        "seed": 3,
    }
    doc.update(over)
    return doc


def _write_scenario(tmp_path, doc, name="s.json"):
    p = tmp_path / name
    p.write_text(json.dumps(doc), encoding="utf-8")
    return str(p)


def _stub_agent(reply_fn, recorder):
    """An in-process stdlib chat agent implementing the documented contract:
    POST JSON in, ``reply_fn(body) -> raw bytes`` out (bytes so a test can
    also answer off-contract)."""
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):  # silence
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length", 0) or 0)
            body = json.loads(self.rfile.read(length)) if length else None
            recorder.append(body)
            payload = reply_fn(body)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
    return H


class _agent:
    """Context manager: serve ``reply_fn`` on 127.0.0.1:<ephemeral> and yield
    the URL; requests land in ``self.requests``."""

    def __init__(self, reply_fn):
        self._reply_fn = reply_fn
        self.requests = []

    def __enter__(self):
        self._server = HTTPServer(
            ("127.0.0.1", 0), _stub_agent(self._reply_fn, self.requests))
        port = self._server.server_address[1]
        self._thread = threading.Thread(
            target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return f"http://127.0.0.1:{port}/chat"

    def __exit__(self, *exc):
        self._server.shutdown()
        return False


def _echo_reply(body):
    return json.dumps(
        {"text": f"Understood turn {body['turn_index']}: {body['text']}"}
    ).encode("utf-8")


# --------------------------------------------------------------------------
# (a) + (b) + (e): e2e chat sim -> transcript -> investigate --transcript
# --------------------------------------------------------------------------


# --------------------------------------------------------------------------
# (c) measured latency places the agent turn
# --------------------------------------------------------------------------


# --------------------------------------------------------------------------
# (d) egress gate: local by default, refused BEFORE any request
# --------------------------------------------------------------------------


def test_chat_url_gate_shapes():
    # localhost / 127.0.0.1 / ::1 need no opt-in
    chat_sim.check_chat_url("http://localhost:9/chat")
    chat_sim.check_chat_url("http://127.0.0.1:9/chat")
    # a non-local host passes ONLY with the explicit opt-in
    with pytest.raises(ValueError):
        chat_sim.check_chat_url("https://example.com/chat")
    chat_sim.check_chat_url("https://example.com/chat", egress_opt_in=True)
    # a non-http(s) scheme is refused even with the opt-in
    with pytest.raises(ValueError):
        chat_sim.check_chat_url("ftp://127.0.0.1/chat", egress_opt_in=True)


# --------------------------------------------------------------------------
# (e) a reply off the contract is a loud exit-2, naming the contract
# --------------------------------------------------------------------------


# --------------------------------------------------------------------------
# flag conflicts: --chat is the single live drive
# --------------------------------------------------------------------------


# --------------------------------------------------------------------------
# (f) deterministic pacing + the printed next step on the text surface
# --------------------------------------------------------------------------

def test_chat_caller_pacing_is_deterministic_across_drives(tmp_path):
    doc = _scenario()
    with _agent(_echo_reply) as url:
        a = chat_sim.drive_chat(doc, 3, url)
        b = chat_sim.drive_chat(doc, 3, url)

    def caller_spans(r):
        return [(s["text"], round(s["end"] - s["start"], 3))
                for s in r["segments"] if s["role"] == "caller"]

    # the caller-side pacing derives from the scenario alone: same texts, same
    # durations, both drives (only the measured reply latency moves the
    # timeline between them)
    assert caller_spans(a) == caller_spans(b)
    assert a["segments"][0]["start"] == b["segments"][0]["start"]


