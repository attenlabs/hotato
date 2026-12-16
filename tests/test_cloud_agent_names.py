"""Issues and reports show an agent by name, falling back to its id."""
from __future__ import annotations

import datetime as dt

import pytest

for _mod in ("fastapi", "sqlalchemy", "jinja2", "argon2", "cryptography", "httpx", "multipart"):
    pytest.importorskip(_mod)

from hotato.cloud import web  # noqa: E402

from .test_cloud_issues import (  # noqa: E402, F401  (fixtures)
    add,
    ago,
    alice,
    app,
    call,
    issue_id,
)
from .test_cloud_reports import add_report  # noqa: E402


def _names(monkeypatch):
    monkeypatch.setattr(web, "_agent_names", lambda request, db, ctx: ({"sales": "Sales line"}, []))


def test_issues_show_the_agent_name_and_fall_back_to_the_id(app, alice, monkeypatch):  # noqa: F811
    _names(monkeypatch)
    add(app, call(alice.pid, "c1", ago(days=1), faults=[("talk-over", 1.0)]),
        call(alice.pid, "c2", ago(days=1), agent="unlisted-7", faults=[("talk-over", 1.0)]))
    page = alice.c.get(f"/p/{alice.pid}/issues").text
    assert "Sales line" in page and "unlisted-7" in page
    detail = alice.c.get(f"/p/{alice.pid}/issues/{issue_id(app, alice.pid, 'talk-over')}").text
    assert "Sales line" in detail or "unlisted-7" in detail
    assert "Agent sales (" not in page and "Agent sales (" not in detail


def test_reports_show_the_agent_name(app, alice, monkeypatch):  # noqa: F811
    _names(monkeypatch)
    add(app, call(alice.pid, "c1", dt.datetime(2026, 12, 15, 10), faults=[("talk-over", 1.0)]))
    add_report(app, alice.pid, agent_ids=["sales", "unlisted-7"])
    page = alice.c.get(f"/p/{alice.pid}/reports").text
    assert "Sales line, unlisted-7" in page
    assert "<span>Sales line</span>" in page
