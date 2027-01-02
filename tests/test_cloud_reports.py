"""Scheduled reports (cloud/reports.py): the schedule maths, the report content,
sending exactly once, retries, who receives it, and who may see or change it.
No real mail or Slack message is sent: mail goes to a local outbox directory and
Slack to a stub server on 127.0.0.1. Skips cleanly without the cloud extra."""

from __future__ import annotations

import datetime as dt
import glob
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

for _mod in ("fastapi", "sqlalchemy", "jinja2", "argon2", "cryptography", "httpx", "multipart"):
    pytest.importorskip(_mod)

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import select, text  # noqa: E402

from hotato.cloud import db as m  # noqa: E402
from hotato.cloud import reports, worker  # noqa: E402
from hotato.cloud.app import create_app  # noqa: E402
from hotato.cloud.config import Settings  # noqa: E402

SECRET = "test-secret-test-secret-test-secret"
PW = "correct horse battery"
CSRF_RE = re.compile(r'name="csrf_token" value="([0-9a-f]+)"')
NOW = dt.datetime(2026, 12, 16, 15, 0)      # a Wednesday, 15:00 UTC
SLACK_PATH = "/services/T0/B0/secretpart"


def make_app(tmp_path, **kw):
    kw.setdefault("mail_outbox", str(tmp_path / "mail"))
    kw.setdefault("verify_email", False)
    return create_app(Settings.from_env(secret=SECRET, database_url="sqlite://",
                                        allow_signup=True, artifact_dir=str(tmp_path / "art"),
                                        **kw))


class Browser:
    def __init__(self, app):
        self.app = app
        self.c = TestClient(app, base_url="http://testserver", follow_redirects=False)

    def csrf(self, path="/login"):
        return CSRF_RE.search(self.c.get(path).text).group(1)

    def post(self, path, data=None, form_page=None, **kw):
        data = dict(data or {})
        data.setdefault("csrf_token", self.csrf(form_page or path.split("?")[0]))
        return self.c.post(path, data=data, **kw)

    def signup(self, email, org="Acme"):
        r = self.post("/signup", {"email": email, "password": PW, "org_name": org})
        assert r.status_code == 303, r.text
        return re.search(r"/p/([0-9a-f]+)/", r.headers["location"]).group(1)

    def get(self, path):
        return self.c.get(path)


def owner(app, email="alice@acme.test"):
    b = Browser(app)
    b.pid = b.signup(email, "Acme")
    return b


def join(app, b, email, role="member"):
    link = re.search(r"(/invite/[A-Za-z0-9_\-]+)", b.post(
        f"/p/{b.pid}/settings/invites", {"role": role, "email": email},
        form_page=f"/p/{b.pid}/settings").text).group(1)
    other = Browser(app)
    r = other.post(link, {"email": email, "password": PW}, form_page=link)
    assert r.status_code == 303, r.text
    other.pid = b.pid
    return other


def uid(app, email):
    with app.state.sessions() as db:
        return db.scalar(select(m.User.id).where(m.User.email == email))


def add_call(app, pid, name, ts, *, score=0.9, faults=(), agent="agent-a"):
    incs = [{"type": f, "severity": "high", "at_s": 3.0, "detail": "x"} for f in faults]
    with app.state.sessions() as db:
        c = m.Call(project_id=pid, call_id=name, stack="vapi", agent_id=agent, ts=ts,
                   scored_at=ts, score=score, incidents=incs, alerts_fired=[],
                   n_incidents=len(incs), incident_types="," + ",".join(faults) + ",")
        db.add(c)
        db.commit()
        return c.id


def add_report(app, pid, **kw):
    f = dict(project_id=pid, name="Morning", cadence="daily", hour=9, tz="UTC", email_on=True,
             agent_ids=[], recipients=[], last_period_end=dt.datetime(2026, 12, 15, 9))
    f.update(kw)
    with app.state.sessions() as db:
        r = reports.Report(**f)
        db.add(r)
        db.commit()
        return r.id


def outbox(tmp_path):
    out = []
    for p in sorted(glob.glob(str(tmp_path / "mail" / "*.eml"))):
        raw = open(p, encoding="utf-8").read()
        to = re.search(r"^To: (.+)$", raw, re.M).group(1)
        out.append((to, raw))
    return out


def deliveries(app, rid=None):
    with app.state.sessions() as db:
        q = select(reports.ReportDelivery).order_by(reports.ReportDelivery.created_at)
        if rid:
            q = q.where(reports.ReportDelivery.report_id == rid)
        return db.scalars(q).all()


class Receiver:
    """A stub Slack endpoint on 127.0.0.1 that keeps what it was sent."""

    def __init__(self, status=200):
        outer = self
        self.got, self.status = [], status

        class H(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                body = self.rfile.read(int(self.headers.get("content-length") or 0))
                outer.got.append((self.path, json.loads(body)))
                self.send_response(outer.status)
                self.end_headers()
                self.wfile.write(b"ok")

            def log_message(self, *a):
                pass

        self.srv = HTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_port}{SLACK_PATH}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


@pytest.fixture()
def app(tmp_path):
    return make_app(tmp_path)


@pytest.fixture()
def recv():
    r = Receiver()
    yield r
    r.close()


# ------------------------------------------------------------------ schedule

def _rep(**kw):
    f = dict(cadence="daily", hour=9, weekday=0, tz="UTC")
    f.update(kw)
    return reports.Report(**f)


def test_latest_end_daily_and_weekly():
    r = _rep()
    assert reports.latest_end(r, NOW)[1] == dt.datetime(2026, 12, 16, 9)
    assert reports.latest_end(r, dt.datetime(2026, 12, 16, 8, 59))[1] == dt.datetime(2026, 12, 15, 9)
    w = _rep(cadence="weekly", weekday=0)           # Mondays
    assert reports.latest_end(w, NOW)[1] == dt.datetime(2026, 12, 14, 9)
    assert reports.period_of(w, NOW)[1:] == (dt.datetime(2026, 12, 7, 9),
                                             dt.datetime(2026, 12, 14, 9))


def test_daylight_saving_keeps_the_local_hour_and_tiles_without_gaps():
    r = _rep(tz="America/New_York", hour=9)
    # US clocks went forward on 8 March 2026: 09:00 is 14:00 UTC before, 13:00 UTC after.
    assert reports.occurrence(r, dt.date(2026, 3, 7)) == dt.datetime(2026, 3, 7, 14)
    assert reports.occurrence(r, dt.date(2026, 3, 9)) == dt.datetime(2026, 3, 9, 13)
    prev, start, end = reports.period_of(r, dt.datetime(2026, 3, 8, 20))
    assert (start, end) == (dt.datetime(2026, 3, 7, 14), dt.datetime(2026, 3, 8, 13))
    assert end - start == dt.timedelta(hours=23)
    nxt = reports.period_of(r, dt.datetime(2026, 3, 9, 20))
    assert nxt[1] == end                              # the next period starts where this ended


def test_a_skipped_and_a_repeated_local_hour_send_once_a_day():
    r = _rep(tz="America/New_York", hour=2)           # 02:00 does not exist on 8 March 2026
    day = dt.date(2026, 3, 8)
    assert reports.occurrence(r, day) == dt.datetime(2026, 3, 8, 7)       # runs at the jump
    ends = {reports.latest_end(r, dt.datetime(2026, 3, 8, 7) + dt.timedelta(minutes=k))[1]
            for k in range(0, 600, 30)}
    assert ends == {dt.datetime(2026, 3, 8, 7)}
    r = _rep(tz="America/New_York", hour=1)           # 01:00 happens twice on 1 November 2026
    ends = {reports.latest_end(r, dt.datetime(2026, 11, 1, 5) + dt.timedelta(minutes=k))[1]
            for k in range(0, 600, 30)}
    assert ends == {dt.datetime(2026, 11, 1, 5)}      # the first 01:00 only


def test_bad_time_zone_is_refused():
    with pytest.raises(ValueError):
        reports.zone("Mars/Olympus")


# ------------------------------------------------------------------- content

def seed_two_periods(app, pid, *, now_n=12, before_n=12):
    """Calls for the period 15 Dec 09:00 to 16 Dec 09:00 and the one before it."""
    ids = {}
    for i in range(now_n):
        faults = ["dead-air"] if i < 6 else ["talk-over"] if i < 8 else []
        ids[f"n{i}"] = add_call(app, pid, f"n{i}", dt.datetime(2026, 12, 15, 10) + dt.timedelta(minutes=i),
                                faults=faults)
    for i in range(before_n):
        faults = ["dead-air"] if i < 2 else []
        add_call(app, pid, f"b{i}", dt.datetime(2026, 12, 14, 10) + dt.timedelta(minutes=i),
                 faults=faults)
    ids["u0"] = add_call(app, pid, "u0", dt.datetime(2026, 12, 15, 12), score=None)
    return ids


def test_report_counts_faults_out_of_calls_scored_with_links(app):
    a = owner(app)
    ids = seed_two_periods(app, a.pid)
    rid = add_report(app, a.pid)
    with app.state.sessions() as db:
        rep, project = db.get(reports.Report, rid), db.get(m.Project, a.pid)
        d = reports.build(db, rep, project, NOW, "https://h.test")
    assert (d["unreadable"], d["total"]) == (0, 13)
    top = d["faults"][0]
    assert (top["fault"], top["calls"], top["of"], top["pct"]) == ("dead air", 6, 13, "46%")
    assert top["name"] == "Long silence on the call"
    assert top["change"] == "up" and top["change_points"] == 29     # 46% against 17%
    assert ("n5", f"https://h.test/p/{a.pid}/calls/{ids['n5']}") in top["links"]
    assert len(top["links"]) == reports.LINKS_PER_FAULT
    # only the call with no known channel count misses anything: a slow reply needs no reply times
    assert d["unmeasured_links"] == [("u0", f"https://h.test/p/{a.pid}/calls/{ids['u0']}")]
    text_ = reports.render_text(d)
    assert "Calls: 13" in text_
    assert ("Long silence on the call: 6 of 13 calls where this can be measured (46%), "
            "up 29 points from 17%") in text_
    assert "The agent talked over the caller: could not be measured on 1 call" in text_
    assert "Silence of 2 to 5 s on the call" not in text_          # measured on all 13, found on none
    assert f"https://h.test/p/{a.pid}/calls/{ids['n5']}" in text_


def test_too_few_calls_to_compare_is_said_plainly(app):
    a = owner(app)
    seed_two_periods(app, a.pid, now_n=12, before_n=3)
    rid = add_report(app, a.pid)
    with app.state.sessions() as db:
        d = reports.build(db, db.get(reports.Report, rid), db.get(m.Project, a.pid), NOW)
    assert not d["can_compare"] and all(r["change"] is None for r in d["faults"])
    t = reports.render_text(d)
    assert "Too few calls to compare with the period before: 13 now, 3 then." in t
    assert "up " not in t.replace("up 0", "")      # no change claimed


def test_agent_filter_and_empty_period(app):
    a = owner(app)
    add_call(app, a.pid, "x", dt.datetime(2026, 12, 15, 10), faults=["dead-air"], agent="agent-b")
    rid = add_report(app, a.pid, agent_ids=["agent-a"])
    with app.state.sessions() as db:
        d = reports.build(db, db.get(reports.Report, rid), db.get(m.Project, a.pid), NOW)
    assert d["total"] == 0 and "No calls came in during this period." in reports.render_text(d)


# ------------------------------------------------------------------- sending

def test_a_due_report_goes_out_once_even_if_run_twice_or_by_two_workers(app, tmp_path, recv):
    a = owner(app)
    seed_two_periods(app, a.pid)
    with app.state.sessions() as db:
        app.state.vault  # noqa: B018
    rid = add_report(app, a.pid, slack_enc=app.state.vault.encrypt(recv.url))
    r1 = reports.run_due(app.state, NOW)
    r2 = reports.run_due(app.state, NOW)
    r3 = reports.run_due(app.state, NOW + dt.timedelta(minutes=30))
    assert (r1["queued"], r1["sent"]) == (1, 1) and r2["queued"] == 0 and r3["queued"] == 0
    assert len(outbox(tmp_path)) == 1 and len(recv.got) == 1
    assert recv.got[0][0] == SLACK_PATH and "Calls: 13" in recv.got[0][1]["text"]
    # a second worker that reads the same state before the first has marked it done
    with app.state.sessions() as db:
        db.execute(text("UPDATE scheduled_reports SET last_period_end = '2026-12-15 09:00:00'"))
        db.commit()
        assert reports.queue_due(db, NOW) == 0     # the unique row refuses the duplicate
    assert len(deliveries(app, rid)) == 1


def test_a_period_missed_while_down_is_sent_once(app, tmp_path):
    a = owner(app)
    add_report(app, a.pid, last_period_end=dt.datetime(2026, 12, 10, 9))
    reports.run_due(app.state, NOW)                  # five periods behind
    reports.run_due(app.state, NOW + dt.timedelta(hours=1))
    assert len(outbox(tmp_path)) == 1
    (dv,) = deliveries(app)
    assert dv.period_end == dt.datetime(2026, 12, 16, 9)


def test_a_new_report_does_not_send_the_period_before_it_existed(app, tmp_path):
    a = owner(app)
    r = a.post(f"/p/{a.pid}/reports", {"name": "New", "cadence": "daily", "hour": "9",
                                      "weekday": "0", "tz": "UTC", "email_on": "1"},
               form_page=f"/p/{a.pid}/reports")
    assert r.status_code == 303
    with app.state.sessions() as db:
        rep = db.scalar(select(reports.Report))
        assert rep.last_period_end is not None
    reports.run_due(app.state, m.utcnow())
    assert outbox(tmp_path) == []


def test_failed_send_is_retried_a_bounded_number_of_times_and_shown(app, tmp_path):
    a = owner(app)
    rid = add_report(app, a.pid, slack_enc=app.state.vault.encrypt("http://127.0.0.1:9/x"),
                     email_on=False)
    bad = lambda url, payload: False  # noqa: E731
    t = NOW
    seen = []
    for _ in range(8):
        reports.run_due(app.state, t, poster=bad)
        (dv,) = deliveries(app, rid)
        seen.append((dv.status, dv.attempts))
        t += dt.timedelta(minutes=50)
    assert seen[0] == ("pending", 1)
    assert seen[-1] == ("failed", reports.MAX_ATTEMPTS)
    assert max(n for _, n in seen) == reports.MAX_ATTEMPTS        # never a fifth try
    (dv,) = deliveries(app, rid)
    assert "Slack did not accept" in dv.last_error
    page = a.get(f"/p/{a.pid}/reports").text
    assert "Slack did not accept the message" in page and "failed" in page


def test_a_retry_sends_only_to_those_not_reached(app, tmp_path, recv):
    a = owner(app)
    rid = add_report(app, a.pid, slack_enc=app.state.vault.encrypt(recv.url))
    recv.status = 500
    reports.run_due(app.state, NOW)
    assert len(outbox(tmp_path)) == 1 and recv.got and deliveries(app)[0].status == "pending"
    recv.status = 200
    reports.run_due(app.state, NOW + dt.timedelta(minutes=6))
    assert len(outbox(tmp_path)) == 1                 # the email was not sent again
    assert len(recv.got) == 2 and deliveries(app, rid)[0].status == "sent"


def test_a_person_removed_from_the_team_stops_receiving_it(app, tmp_path):
    a = owner(app)
    join(app, a, "bob@acme.test")
    add_report(app, a.pid)
    reports.run_due(app.state, NOW)
    assert {t for t, _ in outbox(tmp_path)} == {"alice@acme.test", "bob@acme.test"}
    with app.state.sessions() as db:
        db.execute(text("DELETE FROM memberships WHERE user_id = :u"),
                   {"u": uid(app, "bob@acme.test")})
        db.commit()
    reports.run_due(app.state, NOW + dt.timedelta(days=1))
    later = [t for t, _ in outbox(tmp_path)][2:]
    assert later == ["alice@acme.test"]


def test_chosen_recipients_and_lost_project_access(app, tmp_path):
    a = owner(app)
    join(app, a, "bob@acme.test")
    bob = uid(app, "bob@acme.test")
    add_report(app, a.pid, recipients=[bob])
    with app.state.sessions() as db:       # a per-project "none" role removes access
        db.add(m.ProjectRole(project_id=a.pid, user_id=bob, role="none"))
        db.commit()
        rep = db.scalar(select(reports.Report))
        assert reports.recipient_emails(db, rep, db.get(m.Project, a.pid)) == []
        db.query(m.ProjectRole).delete()
        db.commit()
        assert reports.recipient_emails(db, rep, db.get(m.Project, a.pid)) == ["bob@acme.test"]


def test_slack_refuses_an_internal_address_when_private_targets_are_off(tmp_path, recv):
    app = make_app(tmp_path, private_targets=False)
    a = owner(app)
    r = a.post(f"/p/{a.pid}/reports", {"name": "S", "cadence": "daily", "hour": "9", "tz": "UTC",
                                      "slack_url": recv.url}, form_page=f"/p/{a.pid}/reports")
    assert r.status_code == 400 and "loopback or private-network" in r.text
    # a report saved earlier is refused again at send time, before any request
    rid = add_report(app, a.pid, email_on=False, slack_enc=app.state.vault.encrypt(recv.url))
    reports.run_due(app.state, NOW)
    assert recv.got == []
    assert "private-network" in deliveries(app, rid)[0].last_error


def test_pause_stops_sends_and_resume_does_not_replay_missed_periods(app, tmp_path):
    a = owner(app)
    rid = add_report(app, a.pid)
    a.post(f"/p/{a.pid}/reports/{rid}/pause", {}, form_page=f"/p/{a.pid}/reports")
    reports.run_due(app.state, NOW)
    assert outbox(tmp_path) == []
    a.post(f"/p/{a.pid}/reports/{rid}/pause", {}, form_page=f"/p/{a.pid}/reports")
    reports.run_due(app.state, m.utcnow())
    assert outbox(tmp_path) == []


def test_send_now_sends_and_leaves_the_scheduled_period_alone(app, tmp_path):
    a = owner(app)
    seed_two_periods(app, a.pid)
    rid = add_report(app, a.pid)
    r = a.post(f"/p/{a.pid}/reports/{rid}/send", {}, form_page=f"/p/{a.pid}/reports")
    assert r.status_code == 303 and r.headers["location"].endswith("notice=sent")
    assert len(outbox(tmp_path)) == 1
    reports.run_due(app.state, NOW + dt.timedelta(days=30))   # the scheduled one still goes
    assert len(outbox(tmp_path)) == 2


def test_mail_not_configured_is_said_on_the_page_and_stops_an_email_report(tmp_path):
    app = make_app(tmp_path, mail_outbox="")
    a = owner(app)
    page = a.get(f"/p/{a.pid}/reports").text
    assert "HOTATO_SMTP_HOST" in page and "HOTATO_SMTP_FROM" in page
    r = a.post(f"/p/{a.pid}/reports", {"name": "E", "cadence": "daily", "hour": "9",
                                      "tz": "UTC", "email_on": "1"},
               form_page=f"/p/{a.pid}/reports")
    assert r.status_code == 400 and "HOTATO_SMTP_HOST" in r.text


# ------------------------------------------------------------- access control

def test_another_projects_member_can_neither_see_nor_change_a_report(app):
    a = owner(app)
    rid = add_report(app, a.pid, name="Secret plan")
    e = Browser(app)
    e.pid = e.signup("eve@other.test", "Other")
    base = f"/p/{a.pid}/reports"
    assert e.get(base).status_code == 404
    assert e.get(f"{base}/{rid}/preview").status_code == 404
    for act in ("send", "pause", "delete"):
        assert e.post(f"{base}/{rid}/{act}", {}, form_page=f"/p/{e.pid}/reports").status_code == 404
    assert e.post(base, {"name": "x", "cadence": "daily", "hour": "9", "tz": "UTC",
                         "email_on": "1"}, form_page=f"/p/{e.pid}/reports").status_code == 404
    # and a report id from one project does not open under the other's own path
    assert e.get(f"/p/{e.pid}/reports/{rid}/preview").status_code == 404
    assert "Secret plan" not in e.get(f"/p/{e.pid}/reports").text
    with app.state.sessions() as db:
        assert db.get(reports.Report, rid) is not None and not db.get(reports.Report, rid).paused
    assert not deliveries(app)


def test_a_viewer_reads_but_cannot_change(app):
    a = owner(app)
    rid = add_report(app, a.pid, name="Visible")
    v = join(app, a, "vic@acme.test", role="viewer")
    base = f"/p/{a.pid}/reports"
    page = v.get(base).text
    assert "Visible" in page and "Create report" not in page
    assert v.get(f"{base}/{rid}/preview").status_code == 200
    for act in ("send", "pause", "delete"):
        assert v.post(f"{base}/{rid}/{act}", {}, form_page=base).status_code == 403
    assert v.post(base, {"name": "x", "cadence": "daily", "hour": "9", "tz": "UTC",
                         "email_on": "1"}, form_page=base).status_code == 403


def test_a_post_needs_the_csrf_token_and_a_signed_in_user(app):
    a = owner(app)
    rid = add_report(app, a.pid)
    r = a.c.post(f"/p/{a.pid}/reports/{rid}/delete", data={"csrf_token": "nope"})
    assert r.status_code == 403
    anon = Browser(app)
    r = anon.c.get(f"/p/{a.pid}/reports")
    assert r.status_code == 303 and "/login" in r.headers["location"]


def test_slack_address_is_kept_encrypted_and_shown_only_as_its_host(app, recv):
    a = owner(app)
    r = a.post(f"/p/{a.pid}/reports", {"name": "S", "cadence": "weekly", "weekday": "2",
                                      "hour": "7", "tz": "Europe/London", "slack_url": recv.url},
               form_page=f"/p/{a.pid}/reports")
    assert r.status_code == 303
    with app.state.sessions() as db:
        rep = db.scalar(select(reports.Report))
        assert SLACK_PATH not in rep.slack_enc and "127.0.0.1" not in rep.slack_enc
        assert app.state.vault.decrypt(rep.slack_enc) == recv.url
    page = a.get(f"/p/{a.pid}/reports").text
    assert "127.0.0.1" in page and "secretpart" not in page and SLACK_PATH not in page
    assert "secretpart" not in a.get(f"/p/{a.pid}/reports/{rep.id}/preview").text


def test_names_are_escaped_and_forms_are_validated(app):
    a = owner(app)
    base = f"/p/{a.pid}/reports"
    r = a.post(base, {"name": "<script>alert(1)</script>", "cadence": "daily", "hour": "9",
                      "tz": "UTC", "email_on": "1"}, form_page=base)
    assert r.status_code == 303
    page = a.get(base).text
    assert "<script>alert(1)</script>" not in page and "&lt;script&gt;" in page
    for bad in ({"cadence": "hourly"}, {"hour": "25"}, {"tz": "Mars/Base"},
                {"email_on": "", "slack_url": ""}, {"slack_url": "file:///etc/passwd"}):
        form = {"name": "n", "cadence": "daily", "hour": "9", "tz": "UTC", "email_on": "1"}
        form.update(bad)
        assert a.post(base, form, form_page=base).status_code == 400, bad


def test_preview_shows_the_exact_text_that_is_sent(app, tmp_path, monkeypatch):
    monkeypatch.setattr(reports.m, "utcnow", lambda: NOW)
    a = owner(app)
    seed_two_periods(app, a.pid)
    rid = add_report(app, a.pid)
    page = a.get(f"/p/{a.pid}/reports/{rid}/preview").text
    assert "Calls" in page and "Long silence on the call" in page and "12 of 12" not in page
    a.post(f"/p/{a.pid}/reports/{rid}/send", {}, form_page=f"/p/{a.pid}/reports")
    (_to, raw), = outbox(tmp_path)
    import email
    sent_text = email.message_from_string(raw).get_payload(decode=True).decode()
    with app.state.sessions() as db:
        d = reports.build(db, db.get(reports.Report, rid), db.get(m.Project, a.pid), m.utcnow())
    assert reports.render_text(d, links=False).strip() in sent_text.replace("\r\n", "\n")


# --------------------------------------------------------------- worker, schema

def test_the_worker_has_a_reports_phase(app, tmp_path):
    a = owner(app)
    add_report(app, a.pid)
    out = worker.run_once(app.state, phases=("reports",))
    assert out["phases"][0]["phase"] == "reports" and out["phases"][0]["status"] == "ok"
    assert "reports" in worker.PHASES and "reports" in worker.LEASE_S


def test_new_tables_are_added_to_a_database_made_by_the_old_schema():
    engine = m.make_engine("sqlite://")
    old = [t for n, t in m.Base.metadata.tables.items()
           if n not in ("scheduled_reports", "report_deliveries")]
    m.Base.metadata.create_all(engine, tables=old)
    with engine.begin() as c:
        c.execute(text("INSERT INTO orgs (id, name, created_at) VALUES ('o1', 'Old Org', "
                       "'2026-01-01 00:00:00')"))
    from sqlalchemy import inspect
    assert "scheduled_reports" not in inspect(engine).get_table_names()
    m.ensure_schema(engine)
    m.ensure_schema(engine)                           # and again: nothing changes
    names = inspect(engine).get_table_names()
    assert "scheduled_reports" in names and "report_deliveries" in names
    with engine.begin() as c:
        assert c.execute(text("SELECT name FROM orgs WHERE id='o1'")).scalar() == "Old Org"


# ------------------------------------------------------------- review fixes

def test_each_address_is_written_down_right_after_its_own_send(app, tmp_path, monkeypatch):
    a = owner(app)
    join(app, a, "bob@acme.test")
    rid = add_report(app, a.pid)
    real, calls = reports.emailauth.send, []

    def crashing(settings, to, subject, body):
        calls.append(to)
        if len(calls) == 2:
            raise RuntimeError("worker killed")
        return real(settings, to, subject, body)

    monkeypatch.setattr(reports.emailauth, "send", crashing)
    reports.run_due(app.state, NOW)                    # dies after the first address
    (dv,) = deliveries(app, rid)
    assert dv.status == "pending" and len(dv.emailed) == 1
    monkeypatch.setattr(reports.emailauth, "send", real)
    reports.run_due(app.state, NOW + dt.timedelta(minutes=11))
    assert sorted(t for t, _ in outbox(tmp_path)) == ["alice@acme.test", "bob@acme.test"]


def test_deleting_a_report_during_its_send_ends_quietly(app, tmp_path, monkeypatch, caplog):
    a = owner(app)
    join(app, a, "bob@acme.test")
    rid = add_report(app, a.pid)
    real = reports.emailauth.send

    def delete_then_send(settings, to, subject, body):
        with app.state.sessions() as db:
            db.delete(db.get(reports.Report, rid))
            db.commit()
        return real(settings, to, subject, body)

    monkeypatch.setattr(reports.emailauth, "send", delete_then_send)
    with caplog.at_level("WARNING"):
        out = reports.run_due(app.state, NOW)
    assert out["failed"] == 0 and not [r for r in caplog.records if r.exc_info]
    assert len(outbox(tmp_path)) == 1                  # nobody else was mailed
    assert deliveries(app) == []


def _path(link):
    return re.sub(r"^https?://[^/]+", "", link)


def test_all_of_them_opens_exactly_the_calls_the_report_counted(app):
    a = owner(app)
    seed_two_periods(app, a.pid)
    rid = add_report(app, a.pid)
    with app.state.sessions() as db:
        d = reports.build(db, db.get(reports.Report, rid), db.get(m.Project, a.pid), NOW)
    top = d["faults"][0]
    link = _path(top["list_link"])
    assert "start=2026-12-15T09:00:00" in link and "end=2026-12-16T09:00:00" in link
    shown = set(re.findall(r">(n\d+)</a>", a.get(link).text))
    assert len(shown) == top["calls"] == 6 and shown == {f"n{i}" for i in range(6)}
    # later, with new calls in that period and after it, the same calls open
    for i in range(5):
        add_call(app, a.pid, f"late{i}", dt.datetime(2026, 12, 15, 11) + dt.timedelta(minutes=i),
                 faults=["dead-air"])
    add_call(app, a.pid, "after", dt.datetime(2026, 12, 20, 11), faults=["dead-air"])
    again = set(re.findall(r">(n\d+|late\d+|after)</a>", a.get(link).text))
    assert "after" not in again and {f"late{i}" for i in range(5)} <= again
    assert ">u0</a>" in a.get(_path(d["unmeasured_list"])).text
    e = Browser(app)
    e.pid = e.signup("eve@other.test", "Other")
    assert e.get(link).status_code == 404
    assert a.get(link.replace("kind=dead-air", "kind=nonsense")).status_code == 404
    assert a.get(link.replace("end=2026-12-16", "end=2027-12-16")).status_code == 404


def test_send_now_pressed_twice_within_a_minute_sends_once(app, tmp_path, monkeypatch):
    a = owner(app)
    rid = add_report(app, a.pid)
    base = f"/p/{a.pid}/reports"
    r1 = a.post(f"{base}/{rid}/send", {}, form_page=base)
    r2 = a.post(f"{base}/{rid}/send", {}, form_page=base)
    assert r1.headers["location"].endswith("notice=sent")
    assert r2.headers["location"].endswith("notice=justsent")
    assert len(outbox(tmp_path)) == 1
    assert "just sent" in a.get(r2.headers["location"]).text
    real_now = m.utcnow
    monkeypatch.setattr(reports.m, "utcnow", lambda: real_now() + dt.timedelta(seconds=61))
    a.post(f"{base}/{rid}/send", {}, form_page=base)
    assert len(outbox(tmp_path)) == 2


def test_a_viewer_sees_how_many_get_the_email_not_who(app):
    a = owner(app)
    join(app, a, "bob@acme.test")
    v = join(app, a, "vic@acme.test", role="viewer")
    rid = add_report(app, a.pid)
    mine = a.get(f"/p/{a.pid}/reports/{rid}/preview").text
    seen = v.get(f"/p/{a.pid}/reports/{rid}/preview").text
    assert "bob@acme.test" in mine and "vic@acme.test" in mine
    assert "3 people" in seen and "bob@acme.test" not in seen and "alice@acme.test" not in seen


def test_the_page_and_message_use_the_apps_plain_fault_names(app):
    a = owner(app)
    seed_two_periods(app, a.pid)
    rid = add_report(app, a.pid)
    add_call(app, a.pid, "t1", dt.datetime(2026, 12, 15, 13), faults=["barge-in", "talk-over"])
    with app.state.sessions() as db:
        d = reports.build(db, db.get(reports.Report, rid), db.get(m.Project, a.pid), NOW)
    text_ = reports.render_text(d)
    for plain in ("The agent talked over the caller",
                  "The agent kept talking when the caller cut in", "Long silence on the call"):
        assert plain in text_
    for jargon in ("talk-over:", "dead air:", "missed interruption:", "slow reply:"):
        assert jargon not in text_


def test_without_a_public_address_the_message_has_no_links_but_the_page_keeps_the_note(
        app, tmp_path, monkeypatch):
    a = owner(app)
    monkeypatch.setattr(reports.m, "utcnow", lambda: NOW)
    seed_two_periods(app, a.pid)
    rid = add_report(app, a.pid)
    a.post(f"/p/{a.pid}/reports/{rid}/send", {}, form_page=f"/p/{a.pid}/reports")
    import email
    (_to, raw), = outbox(tmp_path)
    body = email.message_from_string(raw).get_payload(decode=True).decode()
    assert "/p/" not in body and "http" not in body
    page = a.get(f"/p/{a.pid}/reports/{rid}/preview").text
    assert "HOTATO_CLOUD_PUBLIC_URL is not set" in page and f"/p/{a.pid}/reports/{rid}/calls" in page


def test_with_a_public_address_the_message_carries_links(tmp_path, monkeypatch):
    app = make_app(tmp_path, public_url="https://hotato.test")
    a = owner(app)
    monkeypatch.setattr(reports.m, "utcnow", lambda: NOW)
    seed_two_periods(app, a.pid)
    rid = add_report(app, a.pid)
    a.post(f"/p/{a.pid}/reports/{rid}/send", {}, form_page=f"/p/{a.pid}/reports")
    import email
    (_to, raw), = outbox(tmp_path)
    body = email.message_from_string(raw).get_payload(decode=True).decode()
    assert f"https://hotato.test/p/{a.pid}/reports/{rid}/calls?kind=" in body


def test_boxes_use_the_app_card_border_and_no_inline_style(app):
    a = owner(app)
    page = a.get(f"/p/{a.pid}/reports").text
    assert page.count('<fieldset class="card">') == 2 and "style=" not in page
    rid = add_report(app, a.pid)
    assert "style=" not in a.get(f"/p/{a.pid}/reports/{rid}/preview").text
