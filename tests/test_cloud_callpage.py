"""hotato cloud, the call list and the call page: free-text search and filters,
the two-channel waveform with incident markers, the provider transcript, the
comment thread, tags, and "Add to test set" (a pinned contract made on the
server, re-measured by a test set run that shows under Tests). Skips cleanly
without the cloud extra; no network."""

from __future__ import annotations

import datetime as dt
import io
import os
import re
import shutil
import zipfile
from importlib import resources

import pytest

for _mod in ("fastapi", "sqlalchemy", "jinja2", "argon2", "cryptography", "httpx", "multipart"):
    pytest.importorskip(_mod)

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import select  # noqa: E402

from hotato.cloud import callview, comments, jobs, simcases, testset  # noqa: E402
from hotato.cloud import db as m  # noqa: E402
from hotato.cloud.app import create_app  # noqa: E402
from hotato.cloud.config import Settings  # noqa: E402

SECRET = "test-secret-test-secret-test-secret"
PW = "correct horse battery"
CSRF_RE = re.compile(r'name="csrf_token" value="([0-9a-f]+)"')
FAILING = str(resources.files("hotato").joinpath(
    "data", "demo", "failing", "audio", "fd-01-missed-interruption.example.wav"))


class Browser:
    def __init__(self, app):
        self.app = app
        self.c = TestClient(app, follow_redirects=False)

    def csrf(self, path):
        return CSRF_RE.search(self.c.get(path).text).group(1)

    def post(self, path, data=None, form_page=None):
        data = dict(data or {})
        data.setdefault("csrf_token", self.csrf(form_page or path))
        return self.c.post(path, data=data)

    def page(self, path):
        return self.c.get(path)


def now_iso(delta_h=0.0):
    return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=delta_h)).isoformat()


def event(call_id, **kw):
    ev = {"schema": "hotato.monitorevent.v1", "call_id": call_id, "stack": "vapi",
          "agent_id": "agent-a", "started_at": now_iso(1), "duration_s": 12.0, "score": 100.0,
          "incidents": [], "alerts_fired": [], "report_path": None, "scored_at": now_iso(0)}
    ev.update(kw)
    return ev


BARGE = {"type": "barge-in", "severity": "critical", "at_s": 1.99,
         "detail": "overlap=2.51s  agent did not go silent within 3.0s"}
SPIKE = {"type": "latency-spike", "severity": "warning", "at_s": 20.0, "detail": "gap=2.60s"}
GAP = {"type": "latency-spike", "severity": "warning", "at_s": 4.0, "detail": "2.4 s gap"}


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
    assert r.status_code == 303
    b.pid = re.search(r"/p/([0-9a-f]+)/", r.headers["location"]).group(1)
    r = b.post(f"/p/{b.pid}/settings/tokens", {"name": "ci"}, form_page=f"/p/{b.pid}/settings")
    b.token = re.search(r"hto_[A-Za-z0-9_\-]+", r.text).group(0)
    return b


def push(b, *events):
    r = b.c.post(f"/api/v1/projects/{b.pid}/events", json=list(events),
                 headers={"Authorization": f"Bearer {b.token}"})
    assert r.status_code == 201, r.text


def put_transcript(b, call_id, lines, source="vapi"):
    return b.c.put(f"/api/v1/projects/{b.pid}/calls/{call_id}/transcript",
                   json={"transcript": lines, "source": source},
                   headers={"Authorization": f"Bearer {b.token}"})


def call_pk(app, call_id):
    with app.state.sessions() as db:
        return db.scalar(select(m.Call.id).where(m.Call.call_id == call_id))


def keep_recording(app, call_id):
    """Store the failing sample as the call's recording with its two-track
    timeline, the way the demo seed keeps both."""
    root = os.path.realpath(app.state.settings.artifact_dir)

    def phone_call(_job, out):
        shutil.copy(FAILING, out)
        return out
    job = simcases.CaseJob(kind="persona", ref="barge-in-missed", scenario={}, seed=0,
                           target={"kind": "phone"}, secret=None, max_duration_s=60,
                           artifact_dir=os.path.join(root, "calls", call_id))
    out = simcases.EngineCaseRunner(phone_call=phone_call)(job)
    with app.state.sessions() as db:
        c = db.scalar(select(m.Call).where(m.Call.call_id == call_id))
        c.audio_path = os.path.relpath(os.path.realpath(out.audio_path), root)
        c.timeline = out.timeline
        db.commit()
    return out


def member(app, owner, role="member", email="carol@example.com"):
    p = f"/p/{owner.pid}"
    r = owner.post(f"{p}/settings/invites", {"role": role}, form_page=f"{p}/settings")
    link = re.search(r"http://testserver(/invite/[A-Za-z0-9_\-]+)", r.text).group(1)
    b = Browser(app)
    assert b.post(link, {"email": email, "password": PW}, form_page=link).status_code == 303
    b.pid = owner.pid
    return b


# ------------------------------------------------------------- search, filters

def test_search_matches_call_id_agent_and_transcript_text(alice):
    push(alice, event("vapi-001", agent_id="support-a"), event("vapi-002", agent_id="sales-b"),
         event("other-003", agent_id="support-a"))
    assert put_transcript(alice, "vapi-002", [
        {"role": "caller", "text": "I want a REFUND for my order", "t": 0.4, "end": 2.0},
        {"role": "agent", "text": "Let me check that.", "t": 2.5}]).json()["lines"] == 2
    p = f"/p/{alice.pid}/calls"

    def ids(q):
        body = alice.page(f"{p}?{q}").text
        return sorted(set(re.findall(r'<div class="muted mono small">([^<]+)</div>', body)))

    assert ids("q=vapi") == ["vapi-001", "vapi-002"]
    assert ids("q=SUPPORT") == ["other-003", "vapi-001"]
    assert ids("q=refund") == ["vapi-002"]          # transcript text, any case
    assert ids("q=refund+for+my") == ["vapi-002"]
    assert ids("q=100%25") == []                     # a literal %, not a wildcard
    # a project with calls and no match says so, and offers every call
    nomatch = alice.page(f"{p}?q=nothing-like-this").text
    assert "No calls match" in nomatch and "3 calls in this project" in nomatch
    assert 'value="refund"' in alice.page(f"{p}?q=refund").text


def test_filters_verdict_metric_tag_and_dates(app, alice):
    old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=20)).isoformat()
    push(alice, event("bad-1", score=0.0, incidents=[BARGE]),
         event("warn-2", incidents=[GAP]), event("clean-3"),
         event("unscored-4", score=None), event("old-5", started_at=old, incidents=[BARGE],
                                                score=0.0))
    p = f"/p/{alice.pid}/calls"

    def ids(q):
        body = alice.page(f"{p}?{q}").text
        return sorted(set(re.findall(r'<div class="muted mono small">([^<]+)</div>', body)))

    assert ids("") == ["bad-1", "clean-3", "unscored-4", "warn-2"]
    assert ids("verdict=fail") == ["bad-1"]
    assert ids("verdict=pass") == ["clean-3", "warn-2"]      # a warning does not fail
    assert ids("verdict=fail&since=all") == ["bad-1", "old-5"]
    assert ids("incident_type=latency-spike") == ["warn-2"]
    assert ids("incident_type=barge-in&since=30d") == ["bad-1", "old-5"]
    # a from/to date replaces the period
    day = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=20)).date().isoformat()
    assert ids(f"date_from={day}&date_to={day}") == ["old-5"]
    assert ids("date_from=not-a-date&since=24h") == ["bad-1", "clean-3", "unscored-4", "warn-2"]
    # tags
    pk = call_pk(app, "warn-2")
    page = f"/p/{alice.pid}/calls/{pk}"
    assert alice.post(f"{page}/tags", {"tag": "  Needs  Review "}, form_page=page).status_code == 303
    assert ids("tag=needs+review") == ["warn-2"]
    listing = alice.page(p).text
    assert '<option value="needs review"' in listing and 'class="chip tag"' in listing
    # verdict and metric chips render; the bulk form posts to the test set route
    assert 'class="chip fail">fail<' in listing and 'class="chip unscored">not scored<' in listing
    # the four fault names, never the old ones (latency spike is a slow reply)
    assert "Slow reply" in listing and f'action="/p/{alice.pid}/calls/testset"' in listing
    assert "Latency spike" not in listing and "Stability score" not in listing


def test_search_query_unit(app, alice):
    push(alice, event("u-1", incidents=[BARGE], score=0.0), event("u-2"))
    with app.state.sessions() as db:
        rows, total = callview.search_calls(db, alice.pid, verdict="fail")
        assert total == 1 and rows[0].call_id == "u-1"
        rows, total = callview.search_calls(db, alice.pid, q="u-", per_page=1, page=2)
        assert total == 2 and len(rows) == 1
        assert callview.metric_options(db, alice.pid) == ["barge-in"]


# ------------------------------------------------------------------ call page

def test_call_page_layout_waveform_transcript_and_verdicts(app, alice):
    push(alice, event("wave-1", score=0.0, incidents=[BARGE]))
    keep_recording(app, "wave-1")
    assert put_transcript(alice, "wave-1", [
        {"role": "agent", "text": "Thanks for calling, how can I help?", "t": 0.2},
        {"role": "caller", "text": "Wait, stop, I need to cancel", "t": 1.99}]).status_code == 200
    pk = call_pk(app, "wave-1")
    body = alice.page(f"/p/{alice.pid}/calls/{pk}").text
    # header: verdict, agent, duration
    assert 'class="chip fail">fail<' in body and "agent-a" in body
    # the waveform heads the page, with one seekable marker per incident and a playhead
    assert body.index('class="wave"') < body.index('class="tl-svg"')
    assert 'data-seek="1.99"' in body and "#1 Missed interruption" in body and 'class="ph"' in body
    assert 'data-fault="missed-interruption"' in body and 'data-seek="2.00"' in body
    assert 'id="call-audio"' in body and 'data-callview' in body and "data-playhead" in body
    # transcript lines carry their time for seeking and highlighting
    assert body.count('class="tline') == 2 and 'data-t="1.99"' in body
    assert "Wait, stop, I need to cancel" in body and "Source: vapi." in body
    # one row per fault (timing.fact_rows), the rule and one source on the row; the
    # retired stability score and the contradicting talk-over total are gone
    assert "Stability score" not in body and "Talk-over, total" not in body
    assert re.search(r'>Missed interruption</span>\s*<span class="chip fail">fail</span>\s*'
                     r'<button type="button" class="link mono" data-seek="2.00">1, 2.48 s in all', body)
    assert re.search(r'>Talk-over</span>\s*<span class="chip pass">pass</span>', body)
    assert re.search(r'>Dead air</span>\s*<span class="chip pass">pass</span>', body)
    # the page measured the kept recording once (timing.ensure): the rows name it
    assert body.count("Source: the recording") == 4 and "Source: the monitor" not in body
    assert "no caller turn on this call got a reply to measure" in body
    # the definitions every number on the page uses (timing.glossary)
    assert "The median reply time: half the replies were this fast or faster." in body
    # stored on the call: a backfill finds nothing left to measure
    from hotato.cloud import timing
    with app.state.sessions() as db:
        assert timing.backfill(db, app.state.settings.artifact_dir)["measured"] == 0
    # one-click "make this a regression test", with the CLI command kept as the secondary path
    assert f'action="/p/{alice.pid}/calls/{pk}/testset"' in body
    assert "Make this a regression test" in body and 'id="regression"' in body
    assert 'data-copy="pin-cmd"' in body and re.search(r"hotato pin apx-[0-9a-f]{12}#1", body)
    assert ' style="' not in body and "<script>" not in body


def test_call_page_without_transcript_or_recording(app, alice):
    push(alice, event("bare-1", score=0.0, incidents=[BARGE]))
    pk = call_pk(app, "bare-1")
    body = alice.page(f"/p/{alice.pid}/calls/{pk}").text
    assert ">Transcript<" not in body                   # no placeholder panel
    main = body.split("<main", 1)[1]                    # the sidebar links the Test set page
    assert 'id="call-audio"' not in main and "/testset\"" not in main
    # the fault markers still draw on the call's duration, from the stored incidents
    assert 'class="wave"' in body and 'data-seek="1.99"' in body and "#1 Missed interruption" in body
    assert "Reply time is measured on the recording" in body
    # "make this a regression test" stays visible and says why it is not one click here
    assert "Make this a regression test" in body and 'href="#regression"' in body


def test_transcript_api_validates_and_replaces(app, alice):
    push(alice, event("t-1"))
    h = {"Authorization": f"Bearer {alice.token}"}
    url = f"/api/v1/projects/{alice.pid}/calls/t-1/transcript"
    for bad in ({"transcript": []}, {"transcript": [{"role": "robot", "text": "x", "t": 0}]},
                {"transcript": [{"role": "agent", "text": "", "t": 0}]},
                {"transcript": [{"role": "agent", "text": "x", "t": -1}]},
                {"transcript": [{"role": "agent", "text": "x", "t": 3, "end": 1}]}, ["x"]):
        r = alice.c.put(url, json=bad, headers=h)
        assert r.status_code == 422 and r.json()["error"] == "invalid_artifact", bad
    assert alice.c.put(f"/api/v1/projects/{alice.pid}/calls/nope/transcript",
                       json={"transcript": [{"role": "agent", "text": "x", "t": 0}]},
                       headers=h).status_code == 404
    assert alice.c.put(url, json={"transcript": [{"role": "agent", "text": "x", "t": 0}]}
                       ).status_code == 401
    put_transcript(alice, "t-1", [{"role": "agent", "text": "second b", "t": 2},
                                  {"role": "caller", "text": "first a", "t": 1}])
    put_transcript(alice, "t-1", [{"role": "caller", "text": "replaced", "t": 1}])
    with app.state.sessions() as db:
        row = db.get(m.CallTranscript, call_pk(app, "t-1"))
        assert row.lines == [{"role": "caller", "text": "replaced", "t": 1.0}]
        assert row.search == "replaced"
    assert comments.validate_transcript([{"role": "agent", "text": "b", "t": 2},
                                         {"role": "caller", "text": "a", "t": 1}])[0]["t"] == 1.0


# ------------------------------------------------------------------ comments

def test_comments_crud_and_permissions(app, alice):
    push(alice, event("c-1", duration_s=30.0))
    pk = call_pk(app, "c-1")
    page = f"/p/{alice.pid}/calls/{pk}"
    r = alice.post(f"{page}/comments", {"body": "Agent talked over the refund ask",
                                        "at_s": "12.5"}, form_page=page)
    assert r.status_code == 303 and r.headers["location"].endswith("#comments")
    body = alice.page(page).text
    assert "Agent talked over the refund ask" in body and "alice@example.com" in body
    assert 'data-seek="12.50"' in body and "at 12.50s" in body
    # validation: empty body, a moment past the end, a moment that is not a number
    for data, msg in (({"body": "   "}, "Write a comment first."),
                      ({"body": "x", "at_s": "99"}, "The call is 30.0 s long."),
                      ({"body": "x", "at_s": "soon"}, "number of seconds")):
        r = alice.post(f"{page}/comments", data, form_page=page)
        assert r.status_code == 400 and msg in r.text
    with app.state.sessions() as db:
        (cm,) = db.scalars(select(m.CallComment)).all()
        assert cm.at_s == 12.5 and cm.author_email == "alice@example.com"
    # edit by the author
    r = alice.post(f"{page}/comments/{cm.id}/edit", {"body": "Edited note", "at_s": ""},
                   form_page=page)
    assert r.status_code == 303
    body = alice.page(page).text
    assert "Edited note" in body and ", edited" in body and "at 12.50s" not in body
    # a member comments; cannot edit or delete the owner's comment; the owner deletes theirs
    carol = member(app, alice)
    assert carol.post(f"{page}/comments", {"body": "Seen it"}, form_page=page).status_code == 303
    assert carol.post(f"{page}/comments/{cm.id}/edit", {"body": "hijack"},
                      form_page=page).status_code == 403
    assert carol.post(f"{page}/comments/{cm.id}/delete", form_page=page).status_code == 403
    with app.state.sessions() as db:
        theirs = db.scalar(select(m.CallComment).where(m.CallComment.body == "Seen it"))
    assert alice.post(f"{page}/comments/{theirs.id}/delete", form_page=page).status_code == 303
    assert alice.post(f"{page}/comments/{cm.id}/delete", form_page=page).status_code == 303
    with app.state.sessions() as db:
        assert db.scalars(select(m.CallComment)).all() == []
    assert alice.post(f"{page}/comments/{cm.id}/delete", form_page=page).status_code == 404
    # a viewer reads and cannot write
    vic = member(app, alice, role="viewer", email="vic@example.com")
    body = vic.page(page).text
    assert body.count("Add a comment") == 0
    assert vic.post(f"{page}/comments", {"body": "x"}, form_page=page).status_code == 403
    assert vic.post(f"{page}/tags", {"tag": "x"}, form_page=page).status_code == 403


def test_comments_and_tags_are_tenant_scoped(app, alice):
    push(alice, event("s-1"))
    pk = call_pk(app, "s-1")
    bob = Browser(app)
    r = bob.post("/signup", {"email": "bob@example.com", "password": PW, "org_name": "Bob"},
                 form_page="/signup")
    bob_pid = re.search(r"/p/([0-9a-f]+)/", r.headers["location"]).group(1)
    # bob cannot reach alice's call through his own project
    assert bob.post(f"/p/{bob_pid}/calls/{pk}/comments", {"body": "x"},
                    form_page=f"/p/{bob_pid}/calls").status_code == 404
    assert bob.post(f"/p/{bob_pid}/calls/{pk}/tags", {"tag": "x"},
                    form_page=f"/p/{bob_pid}/calls").status_code == 404


def test_tags_add_remove_and_validate(app, alice):
    push(alice, event("g-1"))
    pk = call_pk(app, "g-1")
    page = f"/p/{alice.pid}/calls/{pk}"
    for tag in ("escalation", "Escalation", "vip"):
        assert alice.post(f"{page}/tags", {"tag": tag}, form_page=page).status_code == 303
    with app.state.sessions() as db:
        assert comments.call_tags(db, alice.pid, [pk])[pk] == ["escalation", "vip"]
    r = alice.post(f"{page}/tags", {"tag": "<b>"}, form_page=page)
    assert r.status_code == 400 and "A tag is 1 to 40 characters" in r.text
    assert alice.post(f"{page}/tags/delete", {"tag": "VIP"}, form_page=page).status_code == 303
    with app.state.sessions() as db:
        assert comments.call_tags(db, alice.pid, [pk])[pk] == ["escalation"]


# -------------------------------------------------------------- the test set

def test_add_to_test_set_pins_a_contract_that_runs_under_tests(app, alice):
    push(alice, event("pin-1", score=0.0, incidents=[BARGE]))
    keep_recording(app, "pin-1")
    pk = call_pk(app, "pin-1")
    page = f"/p/{alice.pid}/calls/{pk}"
    r = alice.post(f"{page}/testset", {"expect": "yield", "at_s": "1.99"}, form_page=page)
    assert r.status_code == 303, r.text
    loc = r.headers["location"]
    assert loc.startswith(f"/p/{alice.pid}/testset?") and "added=1" in loc
    with app.state.sessions() as db:
        (item,) = db.scalars(select(m.TestSetItem)).all()
        run = db.scalar(select(m.TestRun).where(m.TestRun.agent_stack == testset.RUN_STACK))
        (case,) = db.scalars(select(m.TestCaseRow).where(m.TestCaseRow.test_run_pk == run.id))
    assert item.contract_id == "call-pin-1-2000ms" and item.expect == "yield"
    assert item.incident_type == "barge-in" and item.source_pk == pk
    bundle = os.path.join(os.path.realpath(app.state.settings.artifact_dir), item.bundle_path)
    assert os.path.isfile(os.path.join(bundle, "contract.json"))
    # the pinned failure re-measures as the failure it is
    assert case.case_id == item.contract_id and case.pass_all is False
    assert case.runs[0]["verdicts"][0]["explanation"] == "did not yield, 2.50 s talk-over"
    # the test set page and the run under Tests
    ts = alice.page(loc).text
    assert "Added 1 contract to the test set." in ts and run.run_id in ts
    assert item.contract_id in ts and "/bundle.zip" in ts and "Run test set" in ts
    tests = alice.page(f"/p/{alice.pid}/tests").text
    assert run.run_id in tests
    cp = alice.page(f"/p/{alice.pid}/tests/{run.id}/cases/{case.id}").text
    assert "Pinned contract" in cp and item.contract_id in cp
    assert "did not yield, 2.50 s talk-over" in cp and "The transcript is empty" not in cp
    assert f"hotato contract verify tests/hotato/contracts/{item.contract_id}.hotato" in cp
    # the call page knows the moment is pinned
    body = alice.page(page).text
    assert "In the test set (1)" in body and ">in test set<" in body
    # pinning the same moment again adds nothing and runs nothing
    r = alice.post(f"{page}/testset", {"expect": "yield", "at_s": "1.99"}, form_page=page)
    assert "added=0" in r.headers["location"] and "already+in+the+test+set" in r.headers["location"]
    # a later run re-measures the set: a second TestRun, same verdict
    r = alice.post(f"/p/{alice.pid}/testset/run", form_page=f"/p/{alice.pid}/testset")
    assert r.status_code == 303 and r.headers["location"].startswith(f"/p/{alice.pid}/testset?job=")
    with app.state.sessions() as db:
        runs = db.scalars(select(m.TestRun).where(m.TestRun.agent_stack == testset.RUN_STACK)
                          ).all()
        assert len(runs) == 2 and all(r_.n_cases == 1 and r_.n_pass_all == 0 for r_ in runs)
    # the bundle downloads as a zip ready for tests/hotato/contracts/
    z = alice.page(f"/p/{alice.pid}/testset/{item.id}/bundle.zip")
    assert z.status_code == 200 and z.headers["content-type"] == "application/zip"
    names = zipfile.ZipFile(io.BytesIO(z.content)).namelist()
    assert f"{item.contract_id}.hotato/contract.json" in names
    # remove from the set: the bundle goes, recorded runs stay
    r = alice.post(f"/p/{alice.pid}/testset/{item.id}/delete", form_page=f"/p/{alice.pid}/testset")
    assert r.status_code == 303 and not os.path.exists(bundle)
    assert "No contracts in the test set" in alice.page(f"/p/{alice.pid}/testset").text
    assert alice.page(f"/p/{alice.pid}/tests/{run.id}").status_code == 200


def test_add_to_test_set_hold_label_and_refusals(app, alice):
    push(alice, event("hold-1", score=0.0, incidents=[BARGE]),
         event("gone-2", score=0.0, incidents=[BARGE]), event("quiet-3", incidents=[GAP]))
    keep_recording(app, "hold-1")
    pk = call_pk(app, "hold-1")
    page = f"/p/{alice.pid}/calls/{pk}"
    assert alice.post(f"{page}/testset", {"expect": "hold"}, form_page=page).status_code == 303
    with app.state.sessions() as db:
        (item,) = db.scalars(select(m.TestSetItem)).all()
        assert item.expect == "hold"
    r = alice.post(f"{page}/testset", {"expect": "maybe"}, form_page=page)
    assert r.status_code == 400 and "Pick yield or hold" in r.text
    # no recording kept: refused with the reason, the CLI command stays on the page
    gone = f"/p/{alice.pid}/calls/{call_pk(app, 'gone-2')}"
    r = alice.post(f"{gone}/testset", {"expect": "yield"}, form_page=gone)
    assert r.status_code == 400 and "not kept on the server" in r.text
    # failed for a slow reply, no barge-in or talk-over to pin: says so, pins nothing
    quiet = f"/p/{alice.pid}/calls/{call_pk(app, 'quiet-3')}"
    r = alice.post(f"{quiet}/testset", {"expect": "yield"}, form_page=quiet)
    assert r.status_code == 400 and "failed for slow reply" in r.text
    # a viewer cannot pin
    vic = member(app, alice, role="viewer", email="vic@example.com")
    assert vic.post(f"{page}/testset", {"expect": "yield"}, form_page=page).status_code == 403
    assert "Add to test set" not in vic.page(page).text


def test_bulk_add_from_the_call_list(app, alice):
    push(alice, event("bulk-1", score=0.0, incidents=[BARGE]),
         event("bulk-2", score=0.0, incidents=[BARGE]))
    keep_recording(app, "bulk-1")
    p = f"/p/{alice.pid}/calls"
    csrf = alice.csrf(p)
    r = alice.c.post(f"{p}/testset", data={"csrf_token": csrf, "call": [
        call_pk(app, "bulk-1"), call_pk(app, "bulk-2")]})
    assert r.status_code == 303
    loc = r.headers["location"]
    assert "added=1" in loc and "skipped=1" in loc and "bulk-2" in loc
    with app.state.sessions() as db:
        assert [i.source_label for i in db.scalars(select(m.TestSetItem))] == ["bulk-1"]
    page = alice.page(loc).text
    assert "Added 1 contract" in page and "bulk-2: The recording of this call is not kept" in page
    # nothing selected
    r = alice.c.post(f"{p}/testset", data={"csrf_token": csrf})
    assert r.status_code == 303 and "Select+one+or+more+calls" in r.headers["location"]


def test_add_to_test_set_from_a_console_test_case(app, alice):
    root = os.path.realpath(app.state.settings.artifact_dir)

    def phone_call(_job, out):
        shutil.copy(FAILING, out)
        return out
    job = simcases.CaseJob(kind="persona", ref="barge-in-missed", scenario={}, seed=0,
                           target={"kind": "phone"}, secret=None, max_duration_s=60,
                           artifact_dir=os.path.join(root, "runs", "c1"))
    out = simcases.EngineCaseRunner(phone_call=phone_call)(job)
    now = m.utcnow()
    with app.state.sessions() as db:
        tr = m.TestRun(project_id=alice.pid, run_id="console-1", started_at=now, finished_at=now,
                       agent_stack="phone", agent_id="+15550100", judge_provider="x",
                       judge_model="y", n_cases=1, pass_rate=0.0, n_pass_all=0)
        db.add(tr)
        db.flush()
        tc = m.TestCaseRow(project_id=alice.pid, test_run_pk=tr.id, case_id="barge#1",
                           name="Missed barge-in (call 1)", persona="Persona: barge-in-missed",
                           goal="yield", repeats=1, passed=0, pass_rate=0.0, pass_all=False,
                           criteria=[], runs=[{"run_index": 0, "transcript": [],
                                               "verdicts": out.verdicts, "error": None}])
        db.add(tc)
        db.flush()
        db.add(m.SimRun(test_run_pk=tr.id, project_id=alice.pid, status="done",
                        target={"kind": "phone", "label": "+15550100"}, config={},
                        created_by="x"))
        db.add(m.SimCase(test_case_pk=tc.id, test_run_pk=tr.id, project_id=alice.pid, seq=0,
                         kind="persona", ref="barge-in-missed", status="failed",
                         seconds=out.seconds, metrics=out.metrics, timeline=out.timeline,
                         audio_path=os.path.relpath(os.path.realpath(out.audio_path), root)))
        db.commit()
        run_pk, case_pk = tr.id, tc.id
    page = f"/p/{alice.pid}/tests/{run_pk}/cases/{case_pk}"
    body = alice.page(page).text
    assert f'action="{page}/testset"' in body and 'data-copy="pin-cmd"' in body
    r = alice.post(f"{page}/testset", form_page=page)
    assert r.status_code == 303 and "added=1" in r.headers["location"]
    with app.state.sessions() as db:
        (item,) = db.scalars(select(m.TestSetItem)).all()
        assert item.source_kind == "case" and item.source_run_pk == run_pk
        assert item.expect == "yield" and testset.source_href(item) == page
        run = db.scalar(select(m.TestRun).where(m.TestRun.agent_stack == testset.RUN_STACK))
        assert run.n_cases == 1
    assert "Missed barge-in (call 1)" in alice.page(f"/p/{alice.pid}/testset").text


def test_calls_whose_ids_slug_alike_pin_separately(app, alice):
    push(alice, event("cust_a-1", score=0.0, incidents=[BARGE]),
         event("cust-a_1", score=0.0, incidents=[BARGE]))
    for cid in ("cust_a-1", "cust-a_1"):
        keep_recording(app, cid)
        page = f"/p/{alice.pid}/calls/{call_pk(app, cid)}"
        r = alice.post(f"{page}/testset", {"expect": "yield"}, form_page=page)
        assert "added=1" in r.headers["location"], cid
    with app.state.sessions() as db:
        ids = sorted(i.contract_id for i in db.scalars(select(m.TestSetItem)))
    assert ids[0] == "call-cust-a-1-2000ms" and re.fullmatch(r"call-cust-a-1-2000ms-[0-9a-f]{8}",
                                                              ids[1])


def test_nan_moment_and_corrupt_recording_are_refused(app, alice):
    push(alice, event("nan-1", score=0.0, incidents=[BARGE]))
    out = keep_recording(app, "nan-1")
    page = f"/p/{alice.pid}/calls/{call_pk(app, 'nan-1')}"
    r = alice.post(f"{page}/testset", {"expect": "yield", "at_s": "nan"}, form_page=page)
    assert r.status_code == 303      # nan is no moment: the first critical incident is pinned
    with app.state.sessions() as db:
        (item,) = db.scalars(select(m.TestSetItem)).all()
        assert item.onset_s == 2.0
    assert testset.pick_incident([BARGE], float("nan")) is None
    # a stored recording that is not a WAV: the reason, not a server error
    with open(out.audio_path, "wb") as fh:
        fh.write(b"RIFF\x00\x00\x00\x00WAVEjunk")
    push(alice, event("nan-2", score=0.0, incidents=[BARGE]))
    with app.state.sessions() as db:
        c = db.scalar(select(m.Call).where(m.Call.call_id == "nan-2"))
        c.audio_path = db.scalar(select(m.Call.audio_path).where(m.Call.call_id == "nan-1"))
        db.commit()
    page2 = f"/p/{alice.pid}/calls/{call_pk(app, 'nan-2')}"
    r = alice.post(f"{page2}/testset", {"expect": "yield"}, form_page=page2)
    assert r.status_code == 400 and "The contract was refused" in r.text


def test_pick_incident_and_contract_ids():
    incs = [{"type": "latency-spike", "severity": "warning", "at_s": 0.5},
            {"type": "talk_over", "severity": "warning", "at_s": 3.0},
            {"type": "barge-in", "severity": "critical", "at_s": 1.99}]
    assert testset.pick_incident(incs)["at_s"] == 1.99
    assert testset.pick_incident(incs, 3.0)["type"] == "talk-over"
    assert testset.pick_incident(incs, 0.5) is None
    assert testset.contract_id("call", "Vapi Call #12/ab", 1.99) == "call-vapi-call-12-ab-1990ms"
    assert testset.contract_id("case", "???", 0.0) == "case-call-0ms"


def test_pages_have_no_inline_style_or_script(app, alice):
    push(alice, event("csp-1", score=0.0, incidents=[BARGE]))
    keep_recording(app, "csp-1")
    pk = call_pk(app, "csp-1")
    page = f"/p/{alice.pid}/calls/{pk}"
    alice.post(f"{page}/testset", {"expect": "yield"}, form_page=page)
    alice.post(f"{page}/comments", {"body": "<script>alert(1)</script>"}, form_page=page)
    for path in (f"/p/{alice.pid}/calls", page, f"/p/{alice.pid}/testset"):
        body = alice.page(path).text
        assert ' style="' not in body and " onclick=" not in body, path
        assert not re.search(r"<script(?![^>]*src=)", body), path
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in alice.page(page).text


def test_call_page_evaluator_panel_defines_each_timing_number(app, alice):
    """Every turn-timing row of the evaluator panel carries its definition (a
    tooltip and a "?" link), and the link's glossary section exists."""
    from markupsafe import escape

    from hotato.cloud import timing

    push(alice, event("vapi-gl", incidents=[BARGE, GAP]))
    page = alice.page(f"/p/{alice.pid}/calls/{call_pk(app, 'vapi-gl')}").text
    for key in ("talk_over_rate", "slow_reply"):
        d = str(escape(timing.GLOSSARY[key]["definition"]))
        assert f'title="{d}"' in page, key
        assert f'href="/p/{alice.pid}/evaluators#g-{key}"' in page, key
    gl = alice.page(f"/p/{alice.pid}/evaluators").text
    for key in ("reply_time", "reply_p50", "reply_max", "talk_over_rate", "slow_reply"):
        assert f'id="g-{key}"' in gl, key
    assert str(escape(timing.GLOSSARY["reply_time"]["definition"])) in gl
    # reply time and talk-over rate rows on a call that has reply times
    with app.state.sessions() as db:
        c = db.scalar(select(m.Call).where(m.Call.call_id == "vapi-gl"))
        timing.store(c, timing.measure(str(resources.files("hotato").joinpath(
            "data", "audio", "08-rapid-turn-taking.example.wav"))))
        db.commit()
    page = alice.page(f"/p/{alice.pid}/calls/{call_pk(app, 'vapi-gl')}").text
    for key in ("reply_p50", "reply_p95", "reply_max", "talk_over_rate"):
        assert f'title="{str(escape(timing.GLOSSARY[key]["definition"]))}"' in page, key


# ------------------------------------------------- timing columns, sort, states

def _measured(call_id, replies, incidents=(), duration=30.0, **kw):
    """An unsaved Call carrying a measured timing block (timing.build)."""
    from hotato.cloud import timing
    block = timing.build(incidents=list(incidents), duration_s=duration, replies=[
        {"end_s": float(i), "onset_s": float(i) + r, "reply_s": r} for i, r in enumerate(replies)])
    return m.Call(id=call_id, call_id=call_id, project_id="p", stack="vapi", agent_id="a",
                  duration_s=duration, score=100.0, incidents=list(incidents),
                  timeline={"timing": block}, **kw)


def test_list_columns_cells_and_fault_chips():
    from hotato.cloud import queries, timing
    cols = callview.list_columns()
    assert [c["key"] for c in cols] == [k for k, _l, _g in queries.TIMING_COLUMNS]
    assert cols[1]["definition"] == timing.GLOSSARY["reply_p95"]["definition"]
    # a slow reply is the scanner's latency-spike incident (the timing layer's definition)
    c = _measured("c1", [0.4, 0.6, 2.6], incidents=[BARGE, SPIKE])
    cells = {x["key"]: x for x in callview.timing_cells(timing.call_timing(c))}
    assert cells["reply_p95_s"]["text"] == "2.40" and cells["reply_p95_s"]["hot"]
    assert cells["reply_p50_s"]["text"] == "0.60" and not cells["reply_p50_s"]["hot"]
    assert cells["missed_interruption_count"]["text"] == "1" and cells["slow_reply_count"]["text"] == "1"
    assert cells["talk_over_s"]["text"] == "0" and not cells["talk_over_s"]["hot"]
    chips = callview.metric_chips(c)
    assert [(x["label"], x["critical"]) for x in chips] == [("Missed interruption", True),
                                                             ("Slow reply", False)]
    # a call with only stored incidents has no reply time, and the cell says why
    bare = m.Call(id="b", call_id="b", project_id="p", incidents=[GAP], duration_s=10.0, score=100.0)
    cell = callview.timing_cells(timing.call_timing(bare))[0]
    assert cell["text"] == "-" and "measured on the recording" in cell["title"]


def test_old_names_map_onto_the_four_faults():
    assert callview.metric_label("barge-in") == "Missed interruption"
    assert callview.metric_label("latency_spike") == "Slow reply"
    assert callview.metric_label("dead-air") == "Dead air"
    assert callview.metric_label("talk_over") == "Talk-over"
    assert [label for _k, label, _r in callview.METRICS] == [
        "Talk-over", "Missed interruption", "Dead air", "Slow reply"]


def test_call_page_facts_read_the_measured_block():
    c = _measured("f1", [0.5, 1.0, 3.0], incidents=[SPIKE])
    facts = callview.evaluators(c, c.timeline)
    assert [r["label"] for r in facts] == ["Talk-over", "Missed interruption", "Dead air",
                                           "Slow reply"]
    assert all(r["source"].startswith("the recording") for r in facts)
    assert [r["text"] for r in facts.reply] == ["1.00 s", "2.80 s", "3.00 s"]
    assert facts.reply[1]["hot"] and "95 in 100 replies" in facts.reply[1]["definition"]
    slow = facts[3]
    assert slow["state"] == "warn" and slow["value"].startswith("1 response gap of 2 to 5 s, longest 2.60 s")
    assert [e["label"] for e in facts.events] == ["Slow reply"] and facts.events[0]["n"] == 1


def test_waveform_labels_never_overlap():
    rows = callview._label_rows([100, 110, 120, 400], [150, 150, 150, 50])
    assert rows == [0, 1, 2, 0]
    c = _measured("w1", [0.5], incidents=[
        {"type": "barge-in", "severity": "critical", "at_s": 1.0,
         "detail": "overlap=2.51s  agent did not go silent within 3.0s"},
        {"type": "dead-air", "severity": "warning", "at_s": 1.2, "detail": "gap=5.10s"}])
    svg = str(callview.waveform_svg(30.0, None, c.timeline, []))
    ys = re.findall(r'<text x="[0-9.]+" y="([0-9]+)" fill="[^"]+" font-size="12" font-weight="700"', svg)
    assert len(ys) == 2 and len(set(ys)) == 2           # two close markers, two label rows
    assert 'data-fault="missed-interruption"' in svg and 'data-fault="dead-air"' in svg
    assert 'stroke-dasharray="4 3"' in svg               # the warning is dashed


def test_server_sort_orders_the_whole_match(app, alice):
    from hotato.cloud import timing
    push(alice, *(event(f"s-{i}") for i in range(4)))
    with app.state.sessions() as db:
        for i, cid in enumerate(("s-0", "s-1", "s-2", "s-3")):
            c = db.scalar(select(m.Call).where(m.Call.call_id == cid))
            if i != 3:      # s-3 keeps no reply times: it sorts last either way
                timing.store(c, timing.build(incidents=[], duration_s=12.0, replies=[
                    {"end_s": 1.0, "onset_s": 1.0 + r, "reply_s": r} for r in (0.5 + i, 1.0 + i)]))
        db.commit()
        rows, total = callview.search_calls(db, alice.pid, sort="-reply_p95_s", per_page=2)
        assert total == 4 and [c.call_id for c in rows] == ["s-2", "s-1"]
        assert rows.server_sort and rows.sort == ("reply_p95_s", True)
        rows, _ = callview.search_calls(db, alice.pid, sort="-reply_p95_s", per_page=2, page=2)
        assert [c.call_id for c in rows] == ["s-0", "s-3"]
        rows, _ = callview.search_calls(db, alice.pid, sort="reply_p95_s")
        assert [c.call_id for c in rows] == ["s-0", "s-1", "s-2", "s-3"]
        assert rows.sort_href("reply_p95_s") == "-reply_p95_s"
        rows, _ = callview.search_calls(db, alice.pid, sort="not-a-column")
        assert rows.sort == ("time", True)
        rows, _ = callview.search_calls(db, alice.pid)       # the route passes no sort
        assert not rows.server_sort and rows.sort is None and rows.project_total == 4
    assert callview.parse_sort("-duration") == ("duration", True)
    assert callview.parse_sort("verdict") == ("verdict", False) and callview.parse_sort("x") is None
    # without the route's sort the headers sort the page in the browser
    body = alice.page(f"/p/{alice.pid}/calls").text
    assert 'data-sort-key="reply_p95_s"' in body and 'aria-sort="none"' in body
    assert 'data-v-reply_p95_s="2.' in body and "Reply P95" in body
    assert "Stability score" not in body and "Score below" not in body


def test_empty_project_points_to_connect_and_has_a_loading_note(alice):
    body = alice.page(f"/p/{alice.pid}/calls").text
    assert "No calls yet" in body and f'href="/p/{alice.pid}/settings#con"' in body
    assert "Connect a platform" in body and "Send calls from the command line" in body
    assert 'aria-label="Search and filter calls"' not in body    # nothing to filter yet
    push(alice, event("l-1"))
    body = alice.page(f"/p/{alice.pid}/calls").text
    assert "data-loading-note hidden" in body and "data-loading-form" in body


YIELDED = {"type": "barge-in", "severity": "warning", "at_s": 2.0,
           "detail": "overlap=0.95s  agent went silent after 0.91s"}
DEADAIR = {"type": "dead-air", "severity": "critical", "at_s": 6.0, "detail": "gap=5.81s"}


def test_pick_incident_picks_only_a_failing_interruption():
    rows = [dict(i, fault=callview.timing.fault_of(i)) for i in (YIELDED, DEADAIR)]
    assert testset.pick_incident(rows) is None
    assert testset.pick_incident(rows + [dict(BARGE, fault="missed interruption")])["at_s"] == 1.99
    # a moment picked on the page is pinned as asked
    assert testset.pick_incident(rows, 2.0)["at_s"] == 2.0


def test_add_to_test_set_on_a_dead_air_failure_pins_nothing_and_says_why(app, alice):
    # the walkthrough's call: failed on 5.81 s of dead air, with an interruption
    # at 2.00 s the agent yielded to (a pass), which used to be pinned
    push(alice, event("dead-1", score=50.0, incidents=[YIELDED, DEADAIR]))
    keep_recording(app, "dead-1")
    with app.state.sessions() as db:
        c = db.scalar(select(m.Call).where(m.Call.call_id == "dead-1"))
        c.timeline = dict(c.timeline, incidents=[YIELDED, DEADAIR])
        db.commit()
    pk = call_pk(app, "dead-1")
    page = alice.page(f"/p/{alice.pid}/calls/{pk}").text
    assert f'action="/p/{alice.pid}/calls/{pk}/testset"' not in page
    r = alice.post(f"/p/{alice.pid}/calls/testset", {"call": pk}, form_page=f"/p/{alice.pid}/calls")
    loc = r.headers["location"]
    assert r.status_code == 303 and "added=0" in loc and "dead+air" in loc, loc
    r = alice.post(f"/p/{alice.pid}/calls/{pk}/testset", {"expect": "yield"},
                   form_page=f"/p/{alice.pid}/calls/{pk}")
    assert r.status_code == 400 and "This call failed for dead air, not a talk-over" in r.text
    with app.state.sessions() as db:
        assert testset.items(db, alice.pid) == []
