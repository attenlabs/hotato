"""The registered ``hotato monitor`` and ``hotato ingest`` commands: parser wiring,
the alert targets staying off until configured, Slack and email reached only when named."""
import json

import pytest

from hotato import cli
from hotato import ingest as ing
from hotato import monitor as mon
from hotato.commands import monitor as mc


def test_stack_lists_match_the_engines():
    assert tuple(mc.MONITOR_STACKS) == tuple(mon.STACKS)
    assert tuple(mc.INGEST_STACKS) == tuple(ing.STACKS)


def test_commands_are_registered_and_listed(capsys):
    with pytest.raises(SystemExit):
        cli.main(["--help-all"])
    out = capsys.readouterr().out
    assert "monitor" in out and "ingest" in out


@pytest.mark.parametrize("sub", ["run", "test-alert", "pin", "promote", "trends", "alerts"])
def test_each_subcommand_has_help(sub, capsys):
    with pytest.raises(SystemExit) as e:
        cli.main(["monitor", sub, "--help"])
    assert e.value.code == 0
    assert "--store" in capsys.readouterr().out or sub == "test-alert"


def test_alert_targets_are_documented_as_off_by_default(capsys):
    with pytest.raises(SystemExit):
        cli.main(["monitor", "run", "--help"])
    out = capsys.readouterr().out
    assert "--slack-webhook-url" in out and "--email-to" in out
    assert "off unless you set one" in out


def test_rule_naming_slack_without_a_destination_is_refused(tmp_path, monkeypatch, capsys):
    for k in ("HOTATO_SLACK_WEBHOOK_URL", "HOTATO_ALERT_EMAIL_TO"):
        monkeypatch.delenv(k, raising=False)
    rules = tmp_path / "rules.json"
    rules.write_text(json.dumps([{"id": "r", "when": {"metric": "score", "op": "<", "value": 1},
                                  "channels": ["slack", "email"]}]))
    assert cli.main(["monitor", "test-alert", "--rules", str(rules)]) == 2


def test_missing_store_is_a_usage_error(tmp_path):
    assert cli.main(["monitor", "trends", "--store", str(tmp_path / "none")]) == 2
    assert cli.main(["monitor", "alerts", "--store", str(tmp_path / "none")]) == 2


def test_ingest_requires_a_stack(capsys):
    with pytest.raises(SystemExit) as e:
        cli.main(["ingest"])
    assert e.value.code == 2


@pytest.mark.parametrize("argv", [["monitor"], ["ingest"], ["monitor", "run"],
                                  ["monitor", "test-alert"], ["monitor", "pin"],
                                  ["monitor", "promote"], ["monitor", "trends"],
                                  ["monitor", "alerts"]])
def test_every_help_has_an_exit_codes_line(argv, capsys):
    with pytest.raises(SystemExit):
        cli.main(argv + ["--help"])
    assert "Exit codes:" in capsys.readouterr().out
