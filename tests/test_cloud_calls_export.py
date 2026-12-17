"""hotato cloud, the calls list: a CSV of exactly the filtered calls (cells that could run
as a spreadsheet formula are quoted), bulk tag and send to review, and a filter by the
value of a timing metric. Offline."""

from __future__ import annotations

import csv
import io
import re

import pytest

for _mod in ("fastapi", "sqlalchemy", "jinja2", "argon2", "cryptography", "httpx", "multipart"):
    pytest.importorskip(_mod)

from sqlalchemy import select  # noqa: E402

from hotato.cloud import (
    callview,  # noqa: E402
    jobs,  # noqa: E402
)
from hotato.cloud import db as m  # noqa: E402
from hotato.cloud.app import create_app  # noqa: E402
from hotato.cloud.config import Settings  # noqa: E402
from tests.test_cloud_callpage import (  # noqa: E402
    BARGE,
    PW,
    SECRET,
    SPIKE,
    Browser,
    call_pk,
    event,
    member,
    push,
)


@pytest.fixture()
def app(tmp_path):
    return create_app(Settings.from_env(secret=SECRET, database_url="sqlite://",
                                        allow_signup=True, artifact_dir=str(tmp_path / "art")),
                      job_runner=jobs.InlineJobRunner())


@pytest.fixture()
def alice(app):
    b = Browser(app)
    r = b.post("/signup", {"email": "alice@example.com", "password": PW, "org_name": "Acme"},
               form_page="/signup")
    b.pid = re.search(r"/p/([0-9a-f]+)/", r.headers["location"]).group(1)
    r = b.post(f"/p/{b.pid}/settings/tokens", {"name": "ci"}, form_page=f"/p/{b.pid}/settings")
    b.token = re.search(r"hto_[A-Za-z0-9_\-]+", r.text).group(0)
    return b


@pytest.fixture()
def seeded(app, alice):
    push(alice,
         event("c-clean", agent_id="agent-a"),
         event("c-barge", agent_id="agent-a", incidents=[BARGE], score=0.0),
         event("c-spike", agent_id="agent-b", incidents=[SPIKE]),
         event("=cmd|' /C calc'!A0", agent_id="@evil", incidents=[]),
         event("c-old", agent_id="agent-a", started_at="2020-01-01T00:00:00+00:00"))
    return alice


def second_project(app, email="bob@example.com"):
    b = Browser(app)
    r = b.post("/signup", {"email": email, "password": PW, "org_name": "Other"},
               form_page="/signup")
    b.pid = re.search(r"/p/([0-9a-f]+)/", r.headers["location"]).group(1)
    return b


def rows_of(resp):
    return list(csv.reader(io.StringIO(resp.text)))


def test_the_csv_holds_exactly_the_filtered_calls(seeded):
    p = f"/p/{seeded.pid}/calls"
    r = seeded.c.get(f"{p}/export.csv", params={"agent": "agent-a", "since": "7d"})
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/csv")
    assert "attachment" in r.headers["content-disposition"]
    rows = rows_of(r)
    assert tuple(rows[0]) == callview.CSV_HEAD
    assert {x[1] for x in rows[1:]} == {"c-clean", "c-barge"}       # not c-old (outside 7d)
    page = seeded.c.get(p, params={"agent": "agent-a", "since": "7d"}).text
    assert "2 calls match" in page and "export.csv?agent=agent-a&amp;since=7d" in page
    every = rows_of(seeded.c.get(f"{p}/export.csv", params={"since": "all"}))
    assert len(every) - 1 == 5
    fails = rows_of(seeded.c.get(f"{p}/export.csv", params={"verdict": "fail"}))
    assert [x[1] for x in fails[1:]] == ["c-barge"]


def test_formula_cells_are_quoted_as_text(seeded):
    rows = rows_of(seeded.c.get(f"/p/{seeded.pid}/calls/export.csv", params={"since": "all"}))
    evil = next(x for x in rows if "cmd" in x[1])
    assert evil[1].startswith("'=") and evil[2] == "'@evil"
    assert all(not c.startswith(callview.CSV_FORMULA_START) for x in rows[1:] for c in x if c)
    for bad in ("=1+1", "+1", "-1", "@x", "\tx", "\rx"):
        assert callview.csv_text(bad) == "'" + bad
    assert callview.csv_text("ok") == "ok" and callview.csv_text(None) == ""


def test_an_unmeasured_figure_is_said_so(seeded):
    rows = rows_of(seeded.c.get(f"/p/{seeded.pid}/calls/export.csv", params={"since": "all"}))
    head = rows[0]
    assert {x[head.index("Reply P50")] for x in rows[1:]} == {"not measured"}


def test_the_metric_filter_keeps_calls_over_the_value_and_drops_unmeasured(seeded):
    p = f"/p/{seeded.pid}/calls"
    got = rows_of(seeded.c.get(f"{p}/export.csv", params={
        "since": "all", "metric": "slow_reply_count", "metric_op": ">=", "metric_value": "1"}))
    assert [x[1] for x in got[1:]] == ["c-spike"]
    none = rows_of(seeded.c.get(f"{p}/export.csv", params={
        "since": "all", "metric": "reply_p50_s", "metric_op": ">", "metric_value": "0"}))
    assert len(none) == 1                    # no reply time was measured on any call
    page = seeded.c.get(p, params={"since": "all", "metric": "slow_reply_count",
                                   "metric_op": ">=", "metric_value": "1"}).text
    assert "1 call match" in page and "c-spike" in page and "c-clean" not in page
    assert 'name="metric_value"' in page
    # a filter that is not usable is ignored, never guessed
    page = seeded.c.get(p, params={"since": "all", "metric": "bogus", "metric_value": "x"}).text
    assert "5 calls match" in page
    assert callview.metric_filter("slow_reply_count", "~", "1") is None
    assert callview.metric_filter("slow_reply_count", ">", "nan") is None


def test_bulk_tag_and_send_to_review(app, seeded):
    p = f"/p/{seeded.pid}"
    ids = [call_pk(app, c) for c in ("c-barge", "c-spike")]
    r = seeded.post(f"{p}/calls/tags", {"call": ids, "tag": "Billing  Bug", "back_qs": "since=all"},
                    form_page=f"{p}/calls")
    assert r.status_code == 303 and "Tagged+2+calls" in r.headers["location"]
    assert "since=all" in r.headers["location"]
    with app.state.sessions() as db:
        tags = list(db.execute(select(m.CallTag.call_pk, m.CallTag.tag)))
    assert sorted(tags) == sorted((i, "billing bug") for i in ids)
    r = seeded.post(f"{p}/calls/review", {"call": ids}, form_page=f"{p}/calls")
    assert r.status_code == 303 and "Sent+2+calls+to+review+%282+new%29" in r.headers["location"]
    with app.state.sessions() as db:
        items = list(db.scalars(select(m.ReviewItem)))
    assert {i.ref_pk for i in items} == set(ids) and {i.source for i in items} == {"call"}
    seeded.post(f"{p}/calls/review", {"call": ids}, form_page=f"{p}/calls")
    with app.state.sessions() as db:
        assert len(list(db.scalars(select(m.ReviewItem)))) == 2     # no second copy
    r = seeded.post(f"{p}/calls/tags", {"call": ids, "tag": "!!"}, form_page=f"{p}/calls")
    assert r.status_code == 303 and "tag+is+1+to+40" in r.headers["location"]
    r = seeded.post(f"{p}/calls/tags", {"tag": "x"}, form_page=f"{p}/calls")
    assert "Select+one+or+more" in r.headers["location"]
    page = seeded.c.get(f"{p}/calls", params={"since": "all", "tag": "billing bug"}).text
    assert "2 calls match" in page and 'formaction="' + p + '/calls/review"' in page


def test_the_new_routes_are_closed_to_other_projects_and_viewers(app, seeded):
    p = f"/p/{seeded.pid}"
    other = second_project(app)
    pk = call_pk(app, "c-barge")
    assert other.c.get(f"{p}/calls/export.csv").status_code == 404
    form = f"/p/{other.pid}/calls"
    for path, data in ((f"{p}/calls/tags", {"call": [pk], "tag": "x"}),
                       (f"{p}/calls/review", {"call": [pk]})):
        assert other.post(path, data, form_page=form).status_code == 404
    viewer = member(app, seeded, role="viewer", email="v@example.com")
    assert viewer.c.get(f"{p}/calls/export.csv").status_code == 200       # a viewer may read
    for path, data in ((f"{p}/calls/tags", {"call": [pk], "tag": "x"}),
                       (f"{p}/calls/review", {"call": [pk]})):
        assert viewer.post(path, data, form_page=f"{p}/calls").status_code == 403
    assert seeded.c.post(f"{p}/calls/tags", data={"call": [pk], "tag": "x"}).status_code == 403
    with app.state.sessions() as db:
        assert list(db.scalars(select(m.CallTag))) == [] and \
            list(db.scalars(select(m.ReviewItem))) == []


def test_a_call_of_another_project_in_the_selection_is_ignored(app, seeded):
    p = f"/p/{seeded.pid}"
    r2 = second_project(app)
    pid2 = r2.pid
    tok = r2.post(f"/p/{pid2}/settings/tokens", {"name": "ci"}, form_page=f"/p/{pid2}/settings")
    token = re.search(r"hto_[A-Za-z0-9_\-]+", tok.text).group(0)
    assert r2.c.post(f"/api/v1/projects/{pid2}/events", json=[event("theirs")],
                     headers={"Authorization": f"Bearer {token}"}).status_code == 201
    with app.state.sessions() as db:
        theirs = db.scalar(select(m.Call.id).where(m.Call.call_id == "theirs"))
    r = seeded.post(f"{p}/calls/tags", {"call": [theirs], "tag": "x"}, form_page=f"{p}/calls")
    assert "Select+one+or+more" in r.headers["location"]
    with app.state.sessions() as db:
        assert list(db.scalars(select(m.CallTag))) == []
