"""``hotato monitor``: the share rules on a small number of calls, and calls too unclear to judge."""
import json
from pathlib import Path

import pytest

from hotato import monitor as mon


class Calls:
    """A monitor with the default rules that is handed finished results one by one."""

    def __init__(self, root):
        self.store, self.now, self.sent, self.up = mon.Store(str(root)), 1700000000, [], True
        dest = mon.Destinations(webhook_url="https://example.invalid", use_env=False)
        dest.post = self.post
        self.rules = mon.default_rules(dest)
        self.monitor = mon.Monitor("vapi", self.store, self.rules, dest, lister=lambda *a, **k: [],
                                   fetcher=str, clock=lambda: self.now)

    def post(self, url, payload, **kw):
        if self.up:
            self.sent.append(payload)
        return self.up

    def call(self, fault=False, judged=True):
        self.now += 60
        incident = {"kind_key": "dead-air", "severity": "CRITICAL", "t_sec": 1}
        result = {"duration_sec": 10, "mode": "stereo", "incidents": [incident] if fault else [],
                  "signal_check": {"judged": judged, "message": "too unclear"}}
        envelope = Path(self.store.autopsy_dir) / f"{self.now}.json"
        envelope.write_text(json.dumps(result), encoding="utf-8")
        state = self.store.load_state()
        event = self.monitor._finish({"id": str(self.now), "created": self.now, "agent_id": "a"}, state,
                                     result, str(envelope.with_suffix(".html")), None)
        self.store.save_state(state)
        return event["alerts_fired"]

    def seen(self, rule):
        return self.store.load_state()["rules"][f"{rule}|a"]["observed"]


@pytest.fixture
def calls(tmp_path):
    return Calls(tmp_path)


def test_a_clean_tenth_call_completes_the_window_and_alerts(calls):
    assert [calls.call(fault=i == 0) for i in range(9)] == [[]] * 9
    assert calls.call() == ["dead-air"]
    assert "now 1 of 10" in calls.sent[0]["text"] and calls.sent[0]["incidents"] == []
    assert calls.call() == [] and len(calls.sent) == 1          # one alert, not one per clean call


def test_an_alert_that_could_not_be_sent_is_tried_again_on_a_clean_call(calls):
    calls.up = False
    assert [calls.call(fault=i < 2) for i in range(10)] == [[]] * 10 and calls.sent == []
    calls.up = True
    assert calls.call() == ["dead-air"] and "now 2 of 11" in calls.sent[0]["text"]
    assert calls.call() == [] and len(calls.sent) == 1


def test_a_clean_call_does_not_open_a_resolved_alert_again(calls):
    for i in range(10):
        calls.call(fault=i == 0)
    calls.now += 7200
    for _ in range(30):
        calls.now += 3600
        assert calls.call() == []
    assert len([p for p in calls.sent if "now 1 of 10" in p["text"]]) == 1


def test_a_call_too_unclear_to_judge_is_not_counted_as_a_clean_one(calls):
    for _ in range(7):
        calls.call()
    for _ in range(3):
        calls.call(judged=False)
    calls.call(fault=True), calls.call(fault=True)
    assert "failed-call-rate" in calls.call(fault=True, judged=False)      # a critical fault counts all the same
    assert calls.seen("failed-call-rate") == calls.seen("dead-air") == {"hits": 3, "calls": 10}
    shown = mon.preview_rules(calls.rules, calls.store.root)["transitions"]
    assert [row["rule_id"] for row in shown] == ["dead-air", "failed-call-rate"]
