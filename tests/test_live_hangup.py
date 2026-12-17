"""A target that hangs up after its last reply, and rule packs on an incomplete call."""
import pytest

from hotato.caller_session import CallerSessionError
from hotato.cloud import simcases
from hotato.websocket_transport import WebSocketError, WebSocketProtocolError


class Session:
    def __init__(self, steps):
        self.steps = list(steps)

    def send_text(self, text, metadata):
        pass

    def receive(self, timeout_ms):
        step = self.steps.pop(0) if self.steps else None
        if isinstance(step, Exception):
            raise step
        return step and {"kind": "transcript", "role": "agent", "text": step}


def call(*steps):
    agent = simcases.CallerSessionAgent("ws://x", private_ok=True)
    agent._session, agent.replies_incomplete = Session(steps), False
    reply = agent.send("Hello")
    out = {"tool_calls": [], "turns": [{"reply": reply.text}],
           "segments": [{"role": "caller", "text": "Hello"}, {"role": "agent", "text": reply.text}]}
    agent.finish_replies(out)
    return agent, out


CLOSED = CallerSessionError("caller sidecar closed before completing the operation")


@pytest.mark.parametrize("steps", [("Goodbye.", CLOSED), ("Goodbye.", None, CLOSED)])
def test_a_proper_hangup_after_the_last_reply_is_a_complete_call(steps):
    # The session is closed: a second read would raise again.
    agent, out = call(*steps, WebSocketError("WebSocket connection is closed"))
    assert out["turns"][0]["reply"] == "Goodbye." and not agent.replies_incomplete


def test_a_dropped_line_after_a_reply_is_incomplete():
    agent, out = call("One moment.", WebSocketError("WebSocket peer closed without a close frame"))
    assert out["turns"][0]["reply"] == "One moment." and agent.replies_incomplete


@pytest.mark.parametrize("error", [CLOSED, WebSocketError("dropped")])
def test_a_hangup_before_any_reply_is_still_an_error(error):
    with pytest.raises(type(error)):
        call(error)


def test_a_malformed_message_is_never_taken_for_a_hangup():
    with pytest.raises(WebSocketProtocolError):
        call("Hello.", WebSocketProtocolError("caller sidecar sent invalid JSON"))


def test_a_rule_pack_cannot_pass_an_absence_on_an_incomplete_call(monkeypatch):
    from hotato import assert_packs
    rules = [{"id": "no-promise", "kind": "phrase", "regex": "guaranteed refund", "role": "agent", "absent": True},
             {"id": "greets", "kind": "phrase", "regex": "hello", "role": "agent"}]
    monkeypatch.setattr(assert_packs, "pack_assertions", lambda name: rules)

    def verdicts(text, incomplete):
        rows = simcases.assertion_verdicts("p", [{"role": "agent", "text": text, "start": 0, "end": 1}], incomplete)
        return [r["verdict"] for r in rows]

    assert verdicts("Hello.", False) == ["pass", "pass"]
    assert verdicts("Hello.", True) == ["unknown", "pass"]
    assert verdicts("Hello. A guaranteed refund.", True) == ["fail", "pass"]
