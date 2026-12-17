"""The issues page, the reports page and one report send, the calls metric filter
and the CSV download, on a real PostgreSQL. Runs only when HOTATO_TEST_POSTGRES_URL
is set (a SQLAlchemy URL of a server the test may create databases on); each test
gets its own database and drops it."""
from __future__ import annotations

import csv
import datetime as dt
import io
import os
import uuid

import pytest

for _mod in ("fastapi", "sqlalchemy", "jinja2", "argon2", "cryptography", "httpx", "multipart"):
    pytest.importorskip(_mod)

from sqlalchemy import create_engine, text  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402

from hotato.cloud import db as m  # noqa: E402
from hotato.cloud import reports, timing  # noqa: E402
from hotato.cloud.app import create_app  # noqa: E402
from hotato.cloud.config import Settings  # noqa: E402
from tests.test_cloud_issues import add, ago, call  # noqa: E402
from tests.test_cloud_reports import (  # noqa: E402
    NOW,
    SECRET,
    Receiver,
    add_report,
    owner,
    seed_two_periods,
)

PG_URL = os.environ.get("HOTATO_TEST_POSTGRES_URL", "")
pytestmark = pytest.mark.skipif(not PG_URL, reason="set HOTATO_TEST_POSTGRES_URL to run on Postgres")


def _url() -> "make_url":
    url = make_url(PG_URL)
    return url.set(drivername="postgresql+psycopg") if url.drivername == "postgresql" else url


@pytest.fixture()
def pg_app(tmp_path):
    name = "t_" + uuid.uuid4().hex[:12]
    admin = create_engine(_url(), isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    url = _url().set(database=name).render_as_string(hide_password=False)
    app = create_app(Settings.from_env(secret=SECRET, database_url=url, allow_signup=True,
                                       artifact_dir=str(tmp_path / "art"),
                                       mail_outbox=str(tmp_path / "mail"), verify_email=False,
                                       db_pool_size=2, db_max_overflow=1))
    try:
        yield app
    finally:
        app.state.engine.dispose()
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()


def test_issues_page_and_detail(pg_app):
    a = owner(pg_app)
    add(pg_app,
        call(a.pid, "c1", ago(days=2), faults=[("talk-over", 4.0)]),
        call(a.pid, "c2", ago(days=1), mono=True, faults=[("dead-air", 6.0)]),
        call(a.pid, "c3", ago(days=1), unscored=True))
    page = a.get(f"/p/{a.pid}/issues")
    assert page.status_code == 200
    assert "1 of 1 call where this can be measured" in page.text
    with pg_app.state.sessions() as db:
        from hotato.cloud import issues
        got = issues.compute(db, a.pid)["issues"]
    assert {i["fault"] for i in got} == {"talk-over", "dead-air"}
    assert a.get(f"/p/{a.pid}/issues/{got[0]['key']}").status_code == 200


def test_reports_page_and_one_send(pg_app):
    a = owner(pg_app)
    seed_two_periods(pg_app, a.pid)
    recv = Receiver()
    try:
        rid = add_report(pg_app, a.pid, slack_enc=pg_app.state.vault.encrypt(recv.url))
        assert a.get(f"/p/{a.pid}/reports").status_code == 200
        pv = a.get(f"/p/{a.pid}/reports/{rid}/preview")
        assert pv.status_code == 200
        sent = reports.run_due(pg_app.state, NOW)
        assert sent["sent"] == 1 and len(recv.got) == 1
        assert "Calls: 13" in recv.got[0][1]["text"]
        again = reports.run_due(pg_app.state, NOW)
        assert again["queued"] == 0 and len(recv.got) == 1
    finally:
        recv.close()


def _timed(pid, cid, ts, slow):
    incs = [{"type": "latency-spike", "severity": "warning", "at_s": 3.0, "detail": "gap=2.5s"}
            for _ in range(slow)]
    block = timing.build(incidents=incs, duration_s=60.0, replies=[], mode="stereo")
    return m.Call(project_id=pid, call_id=cid, stack="vapi", agent_id="a1", ts=ts, started_at=ts,
                  scored_at=ts, duration_s=60.0, score=0.9, incidents=incs, alerts_fired=[],
                  n_incidents=len(incs), incident_types="," + ",".join(["latency-spike"] * slow) + ",",
                  timeline={"timing": block})


def test_calls_metric_filter_and_csv_download(pg_app):
    a = owner(pg_app)
    now = m.utcnow()
    with pg_app.state.sessions() as db:
        db.add_all([_timed(a.pid, "slow1", now - dt.timedelta(hours=2), 2),
                    _timed(a.pid, "slow2", now - dt.timedelta(hours=3), 1),
                    _timed(a.pid, "quiet-one", now - dt.timedelta(hours=4), 0)])
        db.commit()
    params = {"since": "all", "metric": "slow_reply_count", "metric_op": ">=", "metric_value": "1"}
    page = a.c.get(f"/p/{a.pid}/calls", params=params)
    assert page.status_code == 200
    assert "slow1" in page.text and "slow2" in page.text and "quiet-one" not in page.text
    r = a.c.get(f"/p/{a.pid}/calls/export.csv", params=params)
    assert r.status_code == 200 and "csv" in r.headers["content-type"]
    rows = list(csv.reader(io.StringIO(r.text)))
    ids = {cell for row in rows[1:] for cell in row}
    assert {"slow1", "slow2"} <= ids and "quiet-one" not in ids and len(rows) == 3
