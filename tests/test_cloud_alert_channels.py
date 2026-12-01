"""hotato cloud: the email and Microsoft Teams channels in rule validation, and
the alert destinations a project saves. Pure validation: no web stack needed."""

from __future__ import annotations

import pytest

from hotato import monitor as mon
from hotato.cloud import schemas


def rule(channels):
    return {"id": "r", "when": {"metric": "score", "op": "<", "value": 50}, "window": None,
            "channels": channels, "cooldown_min": 0}


def test_rules_accept_email_and_teams_channels():
    out = schemas.validate_rules([rule(["slack", "pagerduty", "webhook", "teams", "email"])])
    assert out[0]["channels"] == ["slack", "pagerduty", "webhook", "teams", "email"]
    assert set(schemas.CHANNELS) == set(mon.CHANNELS)  # the cloud and the CLI agree
    with pytest.raises(schemas.SchemaError, match="teams, email"):
        schemas.validate_rules([rule(["sms"])])


def test_destinations_are_validated():
    d = schemas.validate_destinations({
        "slack_url": " https://hooks.slack.example/T/B/x ",
        "teams_url": "https://example.webhook.office.com/webhookb2/abc",
        "webhook_url": "", "pagerduty_key": "R0UT1NG",
        "email_to": "ops@example.com; oncall@example.com"})
    assert d == {"slack_url": "https://hooks.slack.example/T/B/x",
                 "teams_url": "https://example.webhook.office.com/webhookb2/abc",
                 "pagerduty_key": "R0UT1NG",
                 "email_to": ["ops@example.com", "oncall@example.com"]}
    assert schemas.validate_destinations({}) == {}
    assert schemas.validate_destinations({"email_to": " "}) == {}


@pytest.mark.parametrize("body, where", [
    ({"slack_url": "file:///etc/passwd"}, "$.slack_url"),
    ({"teams_url": "https://"}, "$.teams_url"),
    ({"webhook_url": "ftp://example.com/x"}, "$.webhook_url"),
    ({"webhook_url": 5}, "$.webhook_url"),
    ({"pagerduty_key": "two words"}, "$.pagerduty_key"),
    ({"email_to": "ops@example.com, not-an-address"}, "$.email_to"),
    ({"email_to": ",".join(f"u{i}@example.com" for i in range(21))}, "$.email_to"),
    ([], "$"),
])
def test_bad_destinations_are_refused(body, where):
    with pytest.raises(schemas.SchemaError) as exc:
        schemas.validate_destinations(body)
    assert str(exc.value).startswith(where + ":")


def test_schedules():
    assert schemas.MONITOR_SCHEDULES == ("off", "hourly", "6h", "daily")
    assert set(schemas.SCHEDULE_LABELS) == set(schemas.MONITOR_SCHEDULES)
    assert schemas.SCHEDULE_SECONDS == {"hourly": 3600, "6h": 21600, "daily": 86400}
