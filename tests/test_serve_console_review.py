"""``hotato console`` -- per-day trends, the latency distribution panel, and
the human review queue.

Runs the real threaded server over evidence ingested through production.py's
own API and a sidecar built by the deterministic rebuild (the same fixtures
as ``test_serve_calls``), then proves:

* ``/trends`` tiles carry calls scored and incidents by type per UTC day,
  and a day without data reads "no data" (null in JSON), never 0 (W2.5a);
* the ``/calls`` latency panel reports P5/P25/P50/P75/P95 nearest-rank with
  n, and under 5 scored calls reads INCONCLUSIVE with no percentile (W2.5b);
* ``/review`` lists flagged calls, a POST records a pass/fail label with the
  reviewer's name as one JSON file, labels survive a restart, and no view,
  worker, or refused POST writes one (W2.6a);
* ``rubric calibrate --review-labels`` reads what the queue wrote (W2.6b).
"""
from __future__ import annotations

import http.client
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request

import pytest

from hotato import cli
from hotato.console_store import ConsoleStore
from hotato.console_worker import default_console_path, rebuild_sidecar
from hotato.production import ProductionStore
from hotato.review_labels import LABELS_DIRNAME, load_labels
from tests.test_serve_calls import (
    _event,
    _ingest_call,
    _req,
    _rows,
    _seed_evidence,
    _start_server,
    _stereo_fixture,
)

_DAY = 86400


@pytest.fixture()
def live(tmp_path, monkeypatch):
    production_db = _seed_evidence(tmp_path, monkeypatch)
    server = _start_server(str(tmp_path / "fleet"), production_db)
    try:
        yield server
    finally:
        server.stop()


def _labels_dir(live) -> str:
    return os.path.join(live.home, "serve", "default", LABELS_DIRNAME)


def _ingest_timed(store, subject, model_ms):
    """One call like ``_ingest_call`` but with a chosen model-hop latency."""
    events = [
        _event(f"{subject}-start", "session.started", subject=subject,
               time_value="2026-07-17T12:00:00Z"),
        _event(f"{subject}-audio", "media.asset.available", subject=subject,
               time_value="2026-07-17T12:00:00.500Z",
               data={"availability": "available", "channels": 2,
                     "path": _stereo_fixture()},
               authority="measured"),
        _event(f"{subject}-turn-a", "turn.started", subject=subject,
               time_value="2026-07-17T12:00:01Z"),
        _event(f"{subject}-model", "model.operation", subject=subject,
               time_value="2026-07-17T12:00:02Z",
               data={"latency_ms": float(model_ms),
                     "availability": "available"}),
        _event(f"{subject}-turn-b", "turn.ended", subject=subject,
               time_value="2026-07-17T12:00:03.500Z"),
        _event(f"{subject}-end", "session.ended", subject=subject,
               time_value="2026-07-17T12:00:06Z"),
    ]
    for event in events:
        store.ingest(event, redact_payloads=False)


def _rebuild(db_path):
    store = ConsoleStore(default_console_path(db_path))
    try:
        return rebuild_sidecar(db_path, store)
    finally:
        store.close()


def _post(base, path, fields, *, token=None, headers=None):
    body = urllib.parse.urlencode(fields).encode("utf-8")
    req = urllib.request.Request(base + path, data=body, method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    if token is not None:
        req.add_header("Authorization", "Bearer " + token)
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    try:
        resp = urllib.request.urlopen(req, timeout=10)
        return resp.getcode(), resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8")


def _queue_row(live, subject="call-scored"):
    m = _rows(live.base, "/review?format=json", live.token)
    return next(r for r in m["rows"] if r["subject"] == subject)


def _label_fields(row, **overrides):
    fields = {"rubric": row["flagged"][0]["rubric_id"], "label": "fail",
              "reviewer": "Ana Reviewer",
              "evidence_sha256": row["evidence_sha256"]}
    fields.update(overrides)
    return {k: v for k, v in fields.items() if v is not None}


# =========================================================================
# W2.5a -- /trends
# =========================================================================

def test_trends_routes_require_token(live):
    for path in ["/trends", "/trends?format=json", "/review",
                 "/review?format=json"]:
        code, _body, _h = _req(live.base, path)
        assert code == 401, path


def test_trends_tiles_per_day_calls_scored_and_incidents(live):
    # the fixture sessions all arrive on 1970-01-01 (epoch 1000..3000)
    m = _rows(live.base, "/trends?end=1970-01-03&days=5&format=json",
              live.token)
    assert m["view"] == "console_trends"
    assert m["window"] == {"days": 5, "start": "1969-12-30",
                           "end": "1970-01-03", "end_source": "query"}
    days = {t["day"]: t for t in m["days"]}
    assert list(days) == ["1969-12-30", "1969-12-31", "1970-01-01",
                          "1970-01-02", "1970-01-03"]
    hit = days["1970-01-01"]
    assert hit["has_data"] is True
    assert hit["calls"] == 3
    assert hit["calls_scored"] == 1
    assert hit["states"] == {"SCORED": 1, "NOT_SCORABLE": 1, "ERROR": 1}
    assert hit["incidents"]["overlap_while_agent_talking"] >= 1
    assert set(hit["incidents"]) == set(m["incident_kinds"])
    assert hit["incident_total"] == sum(hit["incidents"].values())
    assert m["days_with_data"] == 1
    assert m["latest_day_with_data"] == "1970-01-01"


def test_trends_day_without_data_reads_no_data_not_zero(live):
    m = _rows(live.base, "/trends?end=1970-01-03&days=5&format=json",
              live.token)
    for tile in m["days"]:
        if tile["day"] == "1970-01-01":
            continue
        assert tile["has_data"] is False
        # null, never a fabricated 0
        assert tile["calls"] is None
        assert tile["calls_scored"] is None
        assert tile["incidents"] is None
        assert tile["incident_total"] is None

    code, body, _h = _req(live.base, "/trends?end=1970-01-03&days=5",
                          token=live.token)
    assert code == 200
    empty = re.search(
        r'<div class="tile nodata"><div class="td">1969-12-31</div>(.*?)</div>'
        r'</div>', body, re.S)
    assert empty, "the empty day renders its own no-data tile"
    assert "no data" in empty.group(1)
    assert "0" not in re.sub(r"<[^>]+>", "", empty.group(1))
    # the day with data shows its measured count
    full = re.search(r'<div class="td">1970-01-01</div>(.*?)calls scored',
                     body, re.S)
    assert full and ">1<" in full.group(1)


def test_trends_day_with_no_scored_call_has_zero_scored_and_no_incident_data(
        tmp_path):
    db_path = str(tmp_path / "production.sqlite3")
    clock = [1000.0]
    evidence = ProductionStore(db_path, clock=lambda: clock[0])
    _ingest_call(evidence, "call-day0", audio_path=_stereo_fixture())
    clock[0] = 2 * _DAY + 100.0
    _ingest_call(evidence, "call-day2-noaudio", with_media_event=False)
    evidence.close()
    _rebuild(db_path)
    server = _start_server(str(tmp_path / "fleet"), db_path)
    try:
        m = _rows(server.base, "/trends?end=1970-01-03&days=3&format=json",
                  server.token)
        days = {t["day"]: t for t in m["days"]}
        assert days["1970-01-01"]["calls_scored"] == 1
        assert days["1970-01-02"]["has_data"] is False
        assert days["1970-01-02"]["calls_scored"] is None
        # sessions arrived, none scored: 0 is a measured count, incidents
        # were not measured
        assert days["1970-01-03"]["has_data"] is True
        assert days["1970-01-03"]["calls_scored"] == 0
        assert days["1970-01-03"]["states"]["NOT_SCORABLE"] == 1
        assert days["1970-01-03"]["incidents"] is None
    finally:
        server.stop()


def test_trends_default_window_ends_today_and_points_at_latest_data(live):
    m = _rows(live.base, "/trends?format=json", live.token)
    assert m["window"]["days"] == 14
    assert m["window"]["end_source"] == "server_clock_utc"
    # the 1970 fixture is outside the default window: every tile reads no data
    assert all(t["has_data"] is False for t in m["days"])
    assert m["latest_day_with_data"] == "1970-01-01"
    code, body, _h = _req(live.base, "/trends", token=live.token)
    assert code == 200
    assert "end=1970-01-01" in body


def test_trends_bad_params_are_400(live):
    for path in ["/trends?days=0", "/trends?days=91", "/trends?days=lots",
                 "/trends?end=yesterday", "/trends?end=2026-13-01",
                 "/trends?end=0001-01-01&days=90"]:
        code, _b, _h = _req(live.base, path, token=live.token)
        assert code == 400, path
        code, body, _h = _req(live.base, path + "&format=json",
                              token=live.token)
        assert code == 400, path
        assert json.loads(body)["error"] == "bad request"


def test_trends_states_absent_sources(tmp_path):
    server = _start_server(str(tmp_path / "fleet"), None)
    try:
        m = _rows(server.base, "/trends?format=json", server.token)
        assert m["configured"] is False
        assert m["days"] == []
        code, body, _h = _req(server.base, "/trends", token=server.token)
        assert code == 200
        assert "hotato ui --production-db" in body
    finally:
        server.stop()


# =========================================================================
# W2.5b -- latency distribution panel on /calls
# =========================================================================

def test_latency_panel_under_five_scored_calls_is_inconclusive(live):
    m = _rows(live.base, "/calls?format=json", live.token)
    dist = m["latency_distribution"]
    assert dist["status"] == "INCONCLUSIVE"
    assert dist["scored_calls"] == 1
    assert dist["min_scored_calls"] == 5
    for item in dist["kinds"].values():
        assert item["status"] == "INCONCLUSIVE"
        assert item["percentiles_ms"] is None
        assert item["n"] >= 1
    code, body, _h = _req(live.base, "/calls", token=live.token)
    assert code == 200
    panel = re.search(r'<section class="card" id="latency-distribution">'
                      r'(.*?)</section>', body, re.S).group(1)
    assert "INCONCLUSIVE" in panel
    assert "n = 1" in panel
    for name in ("P5", "P25", "P50", "P75", "P95"):
        assert ">%s<" % name not in panel
    assert " ms<" not in panel
    # the trends strip on the same page withholds its p50/p95 too
    strip = re.search(r'window trends(.*?)</section>', body, re.S).group(1)
    assert "INCONCLUSIVE" in strip
    assert re.search(r"p(50|95) (\d|-)", strip) is None
    for item in m["trends"]["hop_latency_ms"].values():
        assert item["p50_ms"] is None and item["p95_ms"] is None


def _five_scored(tmp_path):
    db_path = str(tmp_path / "production.sqlite3")
    clock = [1000.0]
    evidence = ProductionStore(db_path, clock=lambda: clock[0])
    for i, ms in enumerate((300, 100, 500, 200, 400)):
        clock[0] = 1000.0 * (i + 1)
        _ingest_timed(evidence, f"call-{i}", ms)
    evidence.close()
    summary = _rebuild(db_path)
    assert summary["scored"] == 5
    return db_path


def test_latency_panel_reports_nearest_rank_percentiles_with_n(tmp_path):
    db_path = _five_scored(tmp_path)
    server = _start_server(str(tmp_path / "fleet"), db_path)
    try:
        dist = _rows(server.base, "/calls?format=json",
                     server.token)["latency_distribution"]
        assert dist["status"] == "MEASURED"
        assert dist["scored_calls"] == 5
        assert dist["method"] == "nearest-rank"
        model = dist["kinds"]["model.operation"]
        assert model["status"] == "MEASURED"
        assert model["n"] == 5
        assert model["calls"] == 5
        # nearest-rank over 100..500: rank = ceil(q * 5)
        assert model["percentiles_ms"] == {"p5": 100.0, "p25": 200.0,
                                           "p50": 300.0, "p75": 400.0,
                                           "p95": 500.0}
        assert model["authorities"] == ["adapter_reported"]
        # the trends strip above the panel reports p50/p95 at the same floor
        strip = _rows(server.base, "/calls?format=json",
                      server.token)["trends"]["hop_latency_ms"]
        assert strip["model.operation"]["status"] == "MEASURED"
        assert strip["model.operation"]["p50_ms"] == 300.0
        assert strip["model.operation"]["p95_ms"] == 500.0
        code, body, _h = _req(server.base, "/calls", token=server.token)
        panel = re.search(r'id="latency-distribution">(.*?)</section>',
                          body, re.S).group(1)
        for name in ("P5", "P25", "P50", "P75", "P95"):
            assert ">%s<" % name in panel
        assert "300 ms" in panel and "n = 5" in panel

        # a window holding four of the five scored calls drops back under the
        # floor: INCONCLUSIVE, counts kept, percentiles withheld
        dist = _rows(server.base, "/calls?until=4500&format=json",
                     server.token)["latency_distribution"]
        assert dist["status"] == "INCONCLUSIVE"
        assert dist["scored_calls"] == 4
        assert dist["kinds"]["model.operation"]["n"] == 4
        assert dist["kinds"]["model.operation"]["percentiles_ms"] is None
    finally:
        server.stop()


# =========================================================================
# W2.6a -- the review queue
# =========================================================================

def test_review_queue_lists_only_flagged_calls(live):
    m = _rows(live.base, "/review?format=json", live.token)
    assert m["view"] == "review_queue"
    assert [r["subject"] for r in m["rows"]] == ["call-scored"]
    row = m["rows"][0]
    kinds = [f["rubric_id"] for f in row["flagged"]]
    assert "overlap_while_agent_talking" in kinds
    assert all(f["candidate_count"] > 0 for f in row["flagged"])
    assert row["labels"] == []
    assert m["labels"]["dir"] == _labels_dir(live)
    assert "--review-labels" in m["labels"]["calibrate"]


def test_review_form_preselects_neither_label_nor_reviewer(live):
    code, body, _h = _req(live.base, "/review", token=live.token)
    assert code == 200
    form = re.search(r'<form class="reviewform".*?</form>', body, re.S).group(0)
    assert 'action="/review/call-scored/label"' in form
    assert 'name="label" value="pass"' in form
    assert 'name="label" value="fail"' in form
    # each choice says what it means for the flag it reviews
    assert "the flag was wrong" in form and "the flag was right" in form
    assert "checked" not in form
    assert "selected" not in form
    assert re.search(r'<input name="reviewer"[^>]*required', form)
    assert 'value=""' in form  # the rubric select opens on "choose rubric"
    assert re.search(r'name="reviewer"[^>]*value=', form) is None


def test_no_label_is_written_by_views_or_the_worker(live):
    for path in ["/review", "/review?format=json", "/calls", "/trends",
                 "/calls/call-scored", "/"]:
        code, _b, _h = _req(live.base, path, token=live.token)
        assert code == 200, path
    _rebuild(live.production_db)
    assert not os.path.exists(_labels_dir(live))


def test_post_records_one_json_label_file(live):
    row = _queue_row(live)
    code, body = _post(live.base, "/review/call-scored/label?format=json",
                       _label_fields(row, note="talked over the caller"),
                       token=live.token)
    assert code == 200, body
    result = json.loads(body)
    label = result["label"]
    assert label["schema"] == "hotato.review-label.v1"
    assert label["subject"] == "call-scored"
    assert label["label"] == "fail"
    assert label["reviewer"] == "Ana Reviewer"
    assert label["automated_verdict"] == "fail"
    assert label["evidence_sha256"] == row["evidence_sha256"]
    files = sorted(os.listdir(_labels_dir(live)))
    assert files == [label["label_id"] + ".json"]
    on_disk = json.loads(open(os.path.join(_labels_dir(live), files[0]),
                              encoding="utf-8").read())
    assert on_disk == label
    # the queue now shows it
    row = _queue_row(live)
    assert [lab["label_id"] for lab in row["labels"]] == [label["label_id"]]
    code, body, _h = _req(live.base, "/review", token=live.token)
    assert "Ana Reviewer" in body


def test_labels_survive_a_restart(live, tmp_path):
    row = _queue_row(live)
    code, body = _post(live.base, "/review/call-scored/label?format=json",
                       _label_fields(row, label="pass", reviewer="Bo"),
                       token=live.token)
    assert code == 200, body
    label_id = json.loads(body)["label"]["label_id"]
    live.stop()
    restarted = _start_server(live.home, live.production_db)
    try:
        m = _rows(restarted.base, "/review?format=json", restarted.token)
        labels = m["rows"][0]["labels"]
        assert [lab["label_id"] for lab in labels] == [label_id]
        assert labels[0]["reviewer"] == "Bo"
        assert labels[0]["label"] == "pass"
        assert m["labels"]["count"] == 1
    finally:
        restarted.stop()


@pytest.mark.parametrize("overrides,status", [
    ({"label": None}, 400),
    ({"label": "maybe"}, 400),
    ({"reviewer": None}, 400),
    ({"reviewer": "   "}, 400),
    ({"rubric": "not_a_kind"}, 400),
    ({"rubric": None}, 400),
    ({"evidence_sha256": "0" * 64}, 409),
])
def test_refused_label_writes_nothing(live, overrides, status):
    row = _queue_row(live)
    code, body = _post(live.base, "/review/call-scored/label?format=json",
                       _label_fields(row, **overrides), token=live.token)
    assert code == status, body
    assert json.loads(body)["error"] == "label refused"
    assert not os.path.exists(_labels_dir(live))


def test_unflagged_or_unknown_call_is_refused(live):
    row = _queue_row(live)
    for subject, status in (("call-noaudio", 409), ("call-crash", 409),
                            ("nope", 404)):
        code, _body = _post(live.base, "/review/%s/label" % subject,
                            _label_fields(row), token=live.token)
        assert code == status, subject
    assert not os.path.exists(_labels_dir(live))


def test_cookie_post_without_same_origin_is_refused(live):
    host, port = live.base.rsplit("/", 1)[1].split(":")
    conn = http.client.HTTPConnection(host, int(port), timeout=5)
    conn.request("GET", "/review?token=" + live.token)
    resp = conn.getresponse()
    resp.read()
    cookie = resp.getheader("Set-Cookie").split(";", 1)[0]
    conn.close()
    row = _queue_row(live)
    code, body = _post(live.base, "/review/call-scored/label",
                       _label_fields(row), headers={"Cookie": cookie})
    assert code == 403
    assert "cross-origin" in body.lower()
    assert not os.path.exists(_labels_dir(live))
    # the same cookie with a same-origin Origin header is accepted
    code, body = _post(live.base, "/review/call-scored/label",
                       _label_fields(row), headers={"Cookie": cookie,
                                                    "Origin": live.base})
    assert code == 200, body
    assert "Label recorded" in body
    assert len(os.listdir(_labels_dir(live))) == 1


def test_calibrate_reads_the_labels_the_queue_wrote(live, capsys):
    row = _queue_row(live)
    for reviewer in ("Ana", "Bo", "Cy"):
        code, body = _post(live.base, "/review/call-scored/label",
                           _label_fields(row, reviewer=reviewer),
                           token=live.token)
        assert code == 200, body
    assert len(load_labels(_labels_dir(live))) == 3
    code = cli.main(["rubric", "calibrate", "--review-labels",
                     _labels_dir(live), "--format", "json"])
    assert code == 0
    report = json.loads(capsys.readouterr().out)
    (rubric,) = report["rubrics"]
    assert rubric["rubric_id"] == row["flagged"][0]["rubric_id"]
    assert rubric["n"] == 3
    assert rubric["status"] == "INCONCLUSIVE"
    assert rubric["agreement"] is None


def test_a_deeply_nested_label_file_is_listed_unreadable_not_raised(tmp_path):
    # 60,000 open brackets stay under the size cap but exceed Python's recursion limit
    from hotato import review_labels
    (tmp_path / ("rl-" + "a" * 24 + ".json")).write_text("[" * 60000, encoding="utf-8")
    got = review_labels.read_labels_tolerant(str(tmp_path))
    assert got["labels"] == [] and len(got["unreadable"]) == 1
