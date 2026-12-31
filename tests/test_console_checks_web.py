"""Real forms and storage, with a local scripted reply."""
from __future__ import annotations

import json
import os
import shlex
from pathlib import Path

import pytest

for module in ("fastapi", "sqlalchemy", "argon2", "cryptography", "jinja2", "httpx", "multipart"):
    pytest.importorskip(module)

from sqlalchemy import select

from hotato import cli
from hotato.cloud import db as m
from hotato.cloud import evaluators
from hotato.cloud import simcases as sc

from .test_cloud_scenarios_web import Browser, make_app
from .test_console_checks import LOCAL, documents, local_model  # noqa: F401


def test_enabled_evaluator_commands_run_with_local_inputs(tmp_path, monkeypatch, local_model, capsys):  # noqa: F811
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOTATO_JUDGE", os.environ[LOCAL])
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    Path("call.json").write_text(json.dumps([{"role": "agent", "text": "You are booked for Friday."}]))
    Path("assertions.yaml").write_text(json.dumps({"version": 1, "assertions": [
        {"id": "reply", "kind": "phrase", "regex": "Friday"}]}))
    commands = {e["cli"] for e in evaluators.catalogue() if e.get("cli")}
    assert commands and all(c.startswith(("hotato judge assert ", "hotato judge run ")) for c in commands)
    for command in sorted(commands):
        rc = cli.main(shlex.split(command)[1:])
        out = capsys.readouterr()
        assert rc in (0, 1), (command, out)


def test_unknown_line_blocks_green_summary():
    result, = evaluators.evaluate([evaluators.by_key()["check:judged"]], "case", {}, [
        {"criterion": "expected outcome: says: Done", "verdict": "pass"},
        {"criterion": "must not: make promises", "verdict": "unknown"}])
    assert result["verdict"] == "unknown" and "1 not judged" in result["detail"]


@pytest.fixture
def browser(tmp_path, monkeypatch):
    monkeypatch.delenv(LOCAL, raising=False)
    return Browser(make_app(tmp_path)).signup("one@example.com")


def upload(b, *docs):
    base = f"/p/{b.pid}/scenarios"
    files = [("cases_file", (f"case-{i}.json", json.dumps(d), "application/json"))
             for i, d in enumerate(docs)]
    return b.c.post(base + "/import", files=files, data={"csrf_token": b.csrf(base + "?tab=import")})


def test_form_to_run_to_evidence_and_export(browser):
    b = browser
    s, t, suite = documents()
    t["assertions"]["deterministic"] = []
    t["assertions"]["rubric"][0]["criterion"] = "says: balance is ten dollars"
    response = upload(b, suite, t, s)
    assert response.status_code == 303 and "imported-1" in response.headers["location"]
    base = f"/p/{b.pid}/scenarios"
    with b.app.state.sessions() as db:
        row, = db.scalars(select(m.Scenario)).all()
        sid = row.id
        assert row.goal == "Hi {{who}}" and row.repeat == 2 and row.forbidden == ["says: no refunds"]
    r = b.post(base + "/run", {"target_kind": "websocket", "ws_url": "ws://127.0.0.1:8040",
                               "scenario": [sid], "max_duration_s": "60"}, form_page=base)
    assert r.status_code == 303
    with b.app.state.sessions() as db:
        tr, = db.scalars(select(m.TestRun)).all()
        assert tr.n_pass_all == tr.n_cases == 2
        case = db.scalar(select(m.TestCaseRow))
        assert case.runs[0]["transcript"][0]["text"] == "Hi Jane"
        page = b.c.get(r.headers["location"] + "/cases/" + case.id).text
        assert "<q>balance is ten dollars</q>" in page and "Agent turn" in page
    assert sc.parse_cases_text(b.c.get(f"{base}/{sid}/export.yaml").text)[0]["repeat"] == 2


def test_import_checks_whole_request_before_writing(browser):
    b = browser
    s, t, suite = documents()
    for docs, word in [([suite, s], "001-refund.test.json"), ([s, t, s], "Duplicate"),
                       ([s, dict(t, caller={"persona": "x" * sc.MAX_IMPORT_BYTES})], "500 KB")]:
        response = upload(b, *docs)
        assert response.status_code == 400 and word in response.text
        with b.app.state.sessions() as db:
            assert not db.scalar(select(m.Scenario))


def test_draft_is_visible_and_cannot_queue_a_call(browser):
    b = browser
    s, t, suite = documents()
    s["caller"]["script"][0]["say"] = ""
    assert upload(b, s, suite, t).status_code == 303
    base = f"/p/{b.pid}/scenarios"
    assert "Draft" in b.c.get(base).text
    with b.app.state.sessions() as db:
        sid = db.scalar(select(m.Scenario)).id
    r = b.post(base + "/run", {"target_kind": "websocket", "ws_url": "ws://127.0.0.1:8040",
                               "scenario": [sid], "max_duration_s": "60"}, form_page=base)
    assert r.status_code == 400 and "caller line 1" in r.text
    with b.app.state.sessions() as db:
        assert db.scalar(select(m.TestRun)) is None
