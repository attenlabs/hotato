"""Dashboards, review fixes: a scored call with no timing block reads as the calls
list reads it, a limit of 0 is kept, a count is worded as calls, the calls list's
own 20,000-call cap is matched, a broken saved widget says so, two editors do not
overwrite each other, and figures are not rounded twice."""

from __future__ import annotations

import datetime as dt
import re

import pytest

for _mod in ("fastapi", "sqlalchemy", "jinja2", "argon2", "cryptography", "httpx", "multipart"):
    pytest.importorskip(_mod)

from hotato.cloud import callview, dashboards  # noqa: E402
from hotato.cloud import db as m  # noqa: E402
from tests import test_cloud_dashboards as base  # noqa: E402

app, alice = base.app, base.alice          # the fixtures
add, add_widget, call, day = base.add, base.add_widget, base.call, base.day
invited, links_of, make, total_of = base.invited, base.links_of, base.make, base.total_of
widgets, WIDGET = base.widgets, base.WIDGET


def scored_no_block(pid, cid, ts):
    return m.Call(project_id=pid, call_id=cid, stack="vapi", agent_id="sales", ts=ts, started_at=ts,
                  scored_at=ts, duration_s=60.0, incidents=[], score=0.8, alerts_fired=[],
                  n_incidents=0, incident_types="", timeline={})


def page(b, did):
    return b.get(f"/p/{b.pid}/dashboards/{did}").text


def test_a_scored_call_with_no_timing_block_is_read_as_the_list_reads_it(app, alice):
    add(app, *[call(alice.pid, f"c{i}", day(1), reply=1.0, talk=0.8) for i in range(12)],
        *[scored_no_block(alice.pid, f"s{i}", day(1)) for i in range(5)])
    did = make(alice)
    add_widget(alice, did, kind="single", figure="talk_over_s", stat="median", compare="")
    text = page(alice, did)
    link = links_of(text)[0]
    n = int(re.search(r"Open the (\d+) calls", text).group(1))
    assert n == total_of(alice, link) == 17


def test_a_limit_of_zero_is_kept(app, alice):
    add(app, *[call(alice.pid, f"c{i}", day(1), reply=0.5 + i * 0.3) for i in range(12)])
    did = make(alice)
    add_widget(alice, did, kind="single", stat="count", limit="0", compare="")
    text = page(alice, did)
    assert "above 0 s" in text and "above 2 s" not in text
    assert links_of(text)[0].split("metric_value=")[1].split("&")[0] == "0"
    wid = widgets(app, did)[0][0]
    edit = alice.get(f"/p/{alice.pid}/dashboards/{did}/widgets/{wid}/edit").text
    assert re.search(r'id="limit"[^>]*value="0"', edit)


def test_a_count_of_calls_is_not_worded_in_seconds(app, alice):
    add(app, *[call(alice.pid, f"n{i}", day(1), reply=3.0) for i in range(12)],
        *[call(alice.pid, f"o{i}", day(9), reply=3.0) for i in range(4)] +
        [call(alice.pid, f"p{i}", day(9), reply=1.0) for i in range(8)])
    did = make(alice)
    add_widget(alice, did, kind="single", stat="count", period="7")
    text = page(alice, did)
    assert "Up 8 calls" in text
    assert "Up 8.00 s" not in text and "Up 8 s" not in text


def test_the_list_cap_is_matched_and_said(app, alice, monkeypatch):
    monkeypatch.setattr(callview, "SORT_LIMIT", 20)
    add(app, *[call(alice.pid, f"c{i}", day(1) - dt.timedelta(minutes=i),
                    reply=1.0 + i * 0.1) for i in range(30)])
    did = make(alice)
    add_widget(alice, did, kind="single", stat="median", compare="")
    text = page(alice, did)
    n = int(re.search(r"Open the (\d+) calls", text).group(1))
    assert n == total_of(alice, links_of(text)[0]) == 20
    assert "newest 20 of 30" in text


def test_a_broken_saved_widget_says_so(app, alice):
    add(app, *[call(alice.pid, f"c{i}", day(1), reply=3.0) for i in range(6)])
    did = make(alice)
    with app.state.sessions() as db:
        db.add(dashboards.DashboardWidget(dashboard_id=did, position=0, width=2, config={
            "kind": "hologram", "figure": "gone_figure", "stat": "geomean", "period": "abc",
            "fault": "vanished", "title": "My old figure"}))
        db.commit()
    text = page(alice, did)
    assert "My old figure" in text and "settings can no longer be read" in text
    assert "3.00 s" not in text and "Reply P50, median" not in text
    wid = widgets(app, did)[0][0]
    assert alice.get(f"/p/{alice.pid}/dashboards/{did}/widgets/{wid}/edit").status_code == 200


def test_two_editors_do_not_overwrite_each_other(app, alice):
    did = make(alice)
    add_widget(alice, did, title="start")
    wid = widgets(app, did)[0][0]
    form = f"/p/{alice.pid}/dashboards/{did}/widgets/{wid}/edit"
    # a second editor of the same project
    bob = invited(app, alice, "member", "bob2@example.com")
    t1, t2 = alice.get(form).text, bob.get(form).text
    base1 = re.search(r'name="base" value="([^"]*)"', t1).group(1)
    base2 = re.search(r'name="base" value="([^"]*)"', t2).group(1)
    path = f"/p/{alice.pid}/dashboards/{did}/widgets/{wid}"
    r1 = alice.post(path, {**WIDGET, "title": "edit-by-1", "base": base1}, form_page=form)
    r2 = bob.post(path, {**WIDGET, "title": "edit-by-2", "period": "14", "base": base2}, form_page=form)
    assert r1.status_code == 303
    assert r2.status_code == 409 and "changed by someone else" in r2.text
    assert widgets(app, did)[0][2]["title"] == "edit-by-1"


def test_a_rename_after_someone_else_renamed_is_not_silent(app, alice):
    did = make(alice, "One")
    p = f"/p/{alice.pid}/dashboards/{did}/rename"
    r = alice.post(p, {"name": "Two", "base": "One"}, form_page=f"/p/{alice.pid}/dashboards/{did}")
    assert r.status_code == 303
    r = alice.post(p, {"name": "Three", "base": "One"}, form_page=f"/p/{alice.pid}/dashboards/{did}")
    assert "notice=changed" in r.headers["location"]
    with app.state.sessions() as db:
        assert db.get(dashboards.Dashboard, did).name == "Two"


def test_a_figure_is_not_rounded_twice():
    cfg = {"kind": "single", "figure": "reply_p50_s", "stat": "p99"}
    assert dashboards.fmt(4.375, cfg) == "4.375 s"
    assert dashboards.fmt(1.5, cfg) == "1.50 s"


def test_weeks_are_said_to_be_blocks_of_seven_days(app, alice):
    add(app, *[call(alice.pid, f"c{i}", day(1), reply=1.0) for i in range(12)])
    did = make(alice)
    add_widget(alice, did, kind="series", group="week", period="14", compare="")
    assert "block of 7 days counted from" in page(alice, did)
