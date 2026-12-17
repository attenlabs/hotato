"""Exercise the stored row and HTML with the in-process scenario runner."""
import pytest

for name in ("fastapi", "sqlalchemy", "argon2", "cryptography", "jinja2", "httpx", "multipart"):
    pytest.importorskip(name)

from sqlalchemy import select

from hotato.cloud import db as m
from hotato.cloud import simcases as sc

from .test_cloud_scenarios_web import Browser, make_app
from .test_console_checks import documents
from .test_console_checks_web import upload


def test_two_replies_reach_the_saved_case_and_are_escaped(tmp_path, monkeypatch):
    monkeypatch.delenv("HOTATO_CLOUD_SCENARIO_JUDGE", raising=False)
    b = Browser(make_app(tmp_path)).signup("local@example.com")
    b.app.state.case_runner = lambda job: sc.CaseOutcome(transcript=[
        {"role": "caller", "text": "Cost?", "t": 0},
        {"role": "agent", "text": "<sale> That is ten", "t": 1.25},
        {"role": "agent", "text": "dollars in all.", "t": 2.75}])
    script, test, suite = documents()
    test["assertions"]["deterministic"] = []
    test["assertions"]["rubric"][0]["criterion"] = "says: dollars"
    assert upload(b, suite, test, script).status_code == 303
    with b.app.state.sessions() as db:
        row = db.scalar(select(m.Scenario))
        row.forbidden = ["says: ten dollars"]
        db.commit()
        sid = row.id
    base = f"/p/{b.pid}/scenarios"
    r = b.post(base + "/run", {"target_kind": "websocket", "ws_url": "ws://127.0.0.1:8040",
                               "scenario": [sid], "max_duration_s": "60"}, form_page=base)
    assert r.status_code == 303
    with b.app.state.sessions() as db:
        tr = db.scalar(select(m.TestRun))
        assert tr.n_pass_all == 0 and tr.n_cases == 2
        case = db.scalar(select(m.TestCaseRow))
        page = b.c.get(r.headers["location"] + "/cases/" + case.id).text
        assert "<sale>" not in page
        assert "<q>&lt;sale&gt; That is ten</q>" in page
        assert "<q>dollars in all.</q>" in page
        assert "row 2 · 1.25 s" in page and "row 3 · 2.75 s" in page
