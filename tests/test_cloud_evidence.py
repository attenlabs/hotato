"""hotato cloud: a call pulled or webhooked from Vapi, Retell or Twilio keeps its
evidence (the recording, the speech timeline, the vendor transcript) under the
workspace's retention settings, the call page shows it, and a failure on it
pins into the test set like a demo call. Also the alert log rows and the
cooldown across a resolve.

Fully offline: payloads are recorded-shape vendor documents, recordings are the
bundled example WAVs copied by a fake fetcher, no request leaves the process."""

from __future__ import annotations

import datetime as dt
import os
import re

import pytest

for _mod in ("fastapi", "sqlalchemy", "jinja2", "argon2", "cryptography", "httpx", "multipart"):
    pytest.importorskip(_mod)

from sqlalchemy import select  # noqa: E402

from hotato import monitor as mon  # noqa: E402
from hotato.cloud import db as m  # noqa: E402
from hotato.cloud import (  # noqa: E402
    evidence,
    monitoring,
    retention,
    samples,
    schemas,
    simrun,
    storage,
)
from tests.monitor_fixtures import BARGE, DEAD, FakeVendor, Receiver, _clean_path  # noqa: E402
from tests.test_cloud_firstrun import make_app, make_token, owner, save_key  # noqa: E402
from tests.test_cloud_monitor import Recording  # noqa: E402

# A Vapi end-of-call-report server message (docs.vapi.ai, server events), cut to
# the fields hotato reads plus the neighbours a real one carries.
VAPI_REPORT = {"message": {
    "type": "end-of-call-report", "endedReason": "customer-ended-call",
    "timestamp": 1796040071000,
    "call": {"id": "vc-ev-1", "orgId": "org-1", "assistantId": "asst-1",
             "type": "webSocketCall", "createdAt": "2026-11-30T12:00:00.000Z",
             "status": "ended"},
    "artifact": {
        "transcript": "AI: Thanks for calling, how can I help?\nUser: I need to move my booking",
        "messages": [
            {"role": "system", "message": "You are the front desk.", "time": 1796040000000,
             "secondsFromStart": 0},
            {"role": "bot", "message": "Thanks for calling, how can I help?",
             "time": 1796040000900, "endTime": 1796040002950, "secondsFromStart": 0.9,
             "duration": 2050, "source": ""},
            {"role": "user", "message": "I need to move my booking",
             "time": 1796040003400, "endTime": 1796040005100, "secondsFromStart": 3.4,
             "duration": 1700},
            {"role": "tool_calls", "toolCalls": [{"id": "t1", "type": "function"}],
             "time": 1796040005200, "secondsFromStart": 5.2},
            {"role": "bot", "message": "Sure, which day works?", "time": 1796040005900,
             "endTime": 1796040007200, "secondsFromStart": 5.9, "duration": 1300}],
        "recording": {"stereoUrl": "https://storage.vapi.ai/vc-ev-1-stereo.wav",
                      "mono": {"combinedUrl": "https://storage.vapi.ai/vc-ev-1-mono.wav"}}},
    "assistant": {"id": "asst-1", "name": "Front desk"}}}

# A Retell call object as GET /v2/get-call/{id} and the call_ended webhook send
# it (docs.retellai.com), cut to the transcript fields and their neighbours.
RETELL_CALL = {
    "call_type": "phone_call", "call_id": "rc-pull-1", "agent_id": "agent_r",
    "call_status": "ended", "start_timestamp": 1796040000000, "end_timestamp": 1796040060000,
    "transcript": "Agent: Hi, this is Ava.\nUser: Hi, I am calling about my order.\n",
    "transcript_object": [
        {"role": "agent", "content": "Hi, this is Ava.",
         "words": [{"word": "Hi,", "start": 0.62, "end": 0.9},
                   {"word": "Ava.", "start": 1.4, "end": 1.81}]},
        {"role": "user", "content": "Hi, I am calling about my order.",
         "words": [{"word": "Hi,", "start": 2.5, "end": 2.7},
                   {"word": "order.", "start": 4.0, "end": 4.42}]},
        {"role": "agent", "content": "Let me look that up."}],
    "recording_multi_channel_url": "https://dxc03zgurdly9.cloudfront.net/rc-pull-1/mc.wav"}


def call_row(app, pid, call_id):
    with app.state.sessions() as db:
        c = db.scalar(select(m.Call).where(m.Call.project_id == pid, m.Call.call_id == call_id))
        tr = db.get(m.CallTranscript, c.id)
        db.expunge_all()
        return c, tr


def audio_on_disk(app, rel):
    return simrun.audio_file(app.state.settings, rel)


# ------------------------------------------------------------- transcripts

def test_vapi_transcript_from_an_end_of_call_report():
    lines = evidence.vapi_transcript(VAPI_REPORT["message"])
    assert lines == [
        {"role": "agent", "text": "Thanks for calling, how can I help?", "t": 0.9, "end": 2.95},
        {"role": "caller", "text": "I need to move my booking", "t": 3.4, "end": 5.1},
        {"role": "agent", "text": "Sure, which day works?", "t": 5.9, "end": 7.2}]
    # the GET /call/{id} shape carries the same artifact; older calls top-level messages
    assert evidence.vapi_transcript({"messages": VAPI_REPORT["message"]["artifact"]["messages"]}) == lines
    assert evidence.vapi_transcript({"artifact": {"messages": "x"}}) == []
    assert evidence.vapi_transcript(None) == []


def test_retell_transcript_from_a_call_object():
    lines = evidence.retell_transcript(RETELL_CALL)
    assert lines == [
        {"role": "agent", "text": "Hi, this is Ava.", "t": 0.62, "end": 1.81},
        {"role": "caller", "text": "Hi, I am calling about my order.", "t": 2.5, "end": 4.42},
        {"role": "agent", "text": "Let me look that up.", "t": 2.5}]   # no word times: kept in order
    assert evidence.retell_transcript({"transcript_object": None}) == []


def test_webhook_items_carry_the_transcript_the_event_holds():
    it = monitoring.webhook_item("vapi", VAPI_REPORT)
    assert it["id"] == "vc-ev-1" and [x["role"] for x in it["transcript"]] == ["agent", "caller", "agent"]
    it = monitoring.webhook_item("retell", {"event": "call_ended", "call": RETELL_CALL})
    assert it["id"] == "rc-pull-1" and it["transcript"][0]["text"] == "Hi, this is Ava."
    bare = monitoring.webhook_item("retell", {"event": "call_ended",
                                              "call": {"call_id": "x", "start_timestamp": 1}})
    assert "transcript" not in bare


# ------------------------------------------------------- webhook, end to end

def test_webhooked_vapi_call_keeps_recording_timeline_and_transcript(tmp_path):
    v = Recording(tmp_path)
    app = make_app(vendor=v, artifact_dir=str(tmp_path / "art"))
    b = owner(app)
    save_key(b, "vapi")  # saving a key pulls recent calls: the call ends after it
    v.add("vc-ev-1", 1796040000.0, "asst-1", BARGE)
    tok = make_token(b)
    r = b.c.post(f"/p/{b.pid}/ingest/vapi", headers={"Authorization": f"Bearer {tok}"},
                 json=VAPI_REPORT)
    assert r.status_code == 202, r.text
    c, tr = call_row(app, b.pid, "vc-ev-1")
    # the recording, under the project's own folder, byte for byte what was scored
    assert c.audio_path == os.path.join(b.pid, "calls", f"{c.id}.wav")
    path = audio_on_disk(app, c.audio_path)
    with open(path, "rb") as fh, open(BARGE, "rb") as src:
        assert fh.read() == src.read()
    # the timeline the call page draws and pins from
    tl = c.timeline
    assert tl["source"] == "recording, both channels" and tl["caller_spans"] and tl["agent_spans"]
    assert tl["incidents"] and tl["duration"] == pytest.approx(c.duration_s, abs=0.1)
    # the transcript from the event itself: nothing fetched beyond the recording
    assert tr.source == "vapi transcript" and len(tr.lines) == 3
    assert "move my booking" in tr.search
    assert v.fetches == ["vc-ev-1"]
    # the call page plays it, draws it and shows the transcript
    page = b.c.get(f"/p/{b.pid}/calls/{c.id}")
    assert page.status_code == 200
    assert f'src="/p/{b.pid}/calls/{c.id}/audio"' in page.text
    assert "I need to move my booking" in page.text
    assert "the recording it scored is not kept" not in page.text
    audio = b.c.get(f"/p/{b.pid}/calls/{c.id}/audio")
    assert audio.status_code == 200 and audio.content[:4] == b"RIFF"
    # the list search finds a word of the transcript
    assert "vc-ev-1" in b.c.get(f"/p/{b.pid}/calls?q=booking&since=all").text
    # and the failure pins into the test set, from the customer's own recording
    form = b.c.get(f"/p/{b.pid}/calls/{c.id}").text
    csrf = re.search(r'name="csrf_token" value="([0-9a-f]+)"', form).group(1)
    r = b.c.post(f"/p/{b.pid}/calls/{c.id}/testset", data={"expect": "yield", "csrf_token": csrf})
    assert r.status_code == 303 and "/testset?added=1" in r.headers["location"], r.text
    with app.state.sessions() as db:
        item = db.scalar(select(m.TestSetItem).where(m.TestSetItem.project_id == b.pid))
        assert item.source_pk == c.id and item.incident_type in ("barge-in", "talk-over")
        assert os.path.isdir(os.path.join(simrun.artifact_root(app.state.settings), item.bundle_path))


# ------------------------------------------------------------- pulls

def _seed_project(app, provider, key="k-1", org_policy=None):
    with app.state.sessions() as db:
        org = m.Org(name="Acme")
        db.add(org)
        db.flush()
        proj = m.Project(org_id=org.id, name="Default")
        db.add(proj)
        db.flush()
        db.add(m.Connection(project_id=proj.id, provider=provider,
                            secret_enc=app.state.vault.encrypt(key)))
        if org_policy:
            db.add(m.OrgDataPolicy(org_id=org.id, last_purge_result={}, **org_policy))
        db.commit()
        return org.id, proj.id


class Details:
    """Stands in for evidence.vendor_call: the provider's call record by id."""

    def __init__(self, docs=None, error=None):
        self.docs, self.error, self.asked = docs or {}, error, []

    def __call__(self, provider, call_id, creds):
        self.asked.append((provider, call_id, dict(creds)))
        if self.error:
            raise self.error
        return self.docs.get(call_id)


NOW = dt.datetime(2026, 11, 30, 12, 5)


def test_pulled_retell_call_keeps_its_evidence_and_transcript(tmp_path):
    app = make_app(artifact_dir=str(tmp_path / "art"))
    _, pid = _seed_project(app, "retell", "rk-1")
    v = FakeVendor(tmp_path)
    v.add("rc-pull-1", 1796040000.0, "agent_r", DEAD)
    det = Details({"rc-pull-1": RETELL_CALL})
    with app.state.sessions() as db:
        res = monitoring.run_now(app.state, db, pid, "retell", NOW, lister=v.lister,
                                 fetcher=v.fetcher, details=det)
    assert res["status"] == "ok" and res["calls"] == 1, res
    assert det.asked == [("retell", "rc-pull-1", {"api_key": "rk-1"})]
    c, tr = call_row(app, pid, "rc-pull-1")
    assert audio_on_disk(app, c.audio_path) and c.timeline["agent_spans"]
    assert [x["role"] for x in tr.lines] == ["agent", "caller", "agent"]
    assert tr.source == "retell transcript"


def test_twilio_pull_keeps_the_recording_and_asks_for_no_transcript(tmp_path):
    app = make_app(artifact_dir=str(tmp_path / "art"))
    _, pid = _seed_project(app, "twilio", "AC" + "0" * 32 + ":tok")
    v = FakeVendor(tmp_path)
    v.add("RE1", 1796040000.0, None, DEAD)
    det = Details()
    with app.state.sessions() as db:
        monitoring.run_now(app.state, db, pid, "twilio", NOW, lister=v.lister,
                           fetcher=v.fetcher, details=det)
    c, tr = call_row(app, pid, "RE1")
    assert audio_on_disk(app, c.audio_path) and c.timeline and tr is None
    assert det.asked == []


def test_a_failed_transcript_request_still_stores_the_call(tmp_path):
    app = make_app(artifact_dir=str(tmp_path / "art"))
    _, pid = _seed_project(app, "vapi")
    v = FakeVendor(tmp_path)
    v.add("vc-2", 1796040000.0, "a", DEAD)
    with app.state.sessions() as db:
        res = monitoring.run_now(app.state, db, pid, "vapi", NOW, lister=v.lister,
                                 fetcher=v.fetcher, details=Details(error=ValueError("HTTP 500")))
    assert res["status"] == "ok"
    c, tr = call_row(app, pid, "vc-2")
    assert c.audio_path and tr is None


def test_an_unfetchable_call_is_stored_unscored_without_evidence(tmp_path):
    app = make_app(artifact_dir=str(tmp_path / "art"))
    _, pid = _seed_project(app, "vapi")
    v = FakeVendor(tmp_path)
    v.add("vc-3", 1796040000.0, "a", ValueError("no stereo recording on this call"))
    with app.state.sessions() as db:
        monitoring.run_now(app.state, db, pid, "vapi", NOW, lister=v.lister, fetcher=v.fetcher,
                           items=[{"id": "vc-3", "created": 1796040000.0}], attempts=99,
                           details=Details({"vc-3": {"artifact": VAPI_REPORT["message"]["artifact"]}}))
    c, tr = call_row(app, pid, "vc-3")
    assert c.score is None and c.audio_path is None and c.timeline is None
    assert tr is not None and len(tr.lines) == 3      # the transcript still helps the reviewer


def test_without_a_stand_in_fetcher_the_provider_api_is_the_transcript_source():
    assert monitoring._details_for(None, None) is evidence.vendor_call
    assert monitoring._details_for(lambda *a: None, None) is None   # tests inject both, or none
    d = Details()
    assert monitoring._details_for(lambda *a: None, d) is d


# ------------------------------------------------------------ retention

def test_retention_removes_recordings_and_transcripts_on_their_schedules(tmp_path):
    app = make_app(artifact_dir=str(tmp_path / "art"))
    org_id, pid = _seed_project(app, "retell", org_policy={"recordings_days": 3,
                                                           "transcripts_days": 5})
    v = FakeVendor(tmp_path)
    v.add("rc-pull-1", monitoring._epoch(NOW) - 60, "agent_r", DEAD)
    with app.state.sessions() as db:
        monitoring.run_now(app.state, db, pid, "retell", NOW, lister=v.lister,
                           fetcher=v.fetcher, details=Details({"rc-pull-1": RETELL_CALL}))
    c, tr = call_row(app, pid, "rc-pull-1")
    path = audio_on_disk(app, c.audio_path)
    assert path and tr is not None
    with app.state.sessions() as db:
        out = retention.purge_org(app.state.settings, db, org_id, now=NOW + dt.timedelta(days=4))
    assert out["recordings"] == 1 and out["files"] == 1 and not os.path.exists(path)
    c, tr = call_row(app, pid, "rc-pull-1")
    assert c.audio_path is None and c.timeline and tr is not None   # numbers and transcript stay
    with app.state.sessions() as db:
        out = retention.purge_org(app.state.settings, db, org_id, now=NOW + dt.timedelta(days=6))
    assert out["transcripts"] == 1 and call_row(app, pid, "rc-pull-1")[1] is None


def test_a_backfilled_call_past_a_retention_window_keeps_only_what_the_window_allows(tmp_path):
    app = make_app(artifact_dir=str(tmp_path / "art"))
    _, pid = _seed_project(app, "retell", org_policy={"recordings_days": 1})
    v = FakeVendor(tmp_path)
    v.add("rc-pull-1", monitoring._epoch(NOW) - 2 * 86400, "agent_r", DEAD)   # two days old
    with app.state.sessions() as db:
        monitoring.run_now(app.state, db, pid, "retell", NOW, lister=v.lister,
                           fetcher=v.fetcher, details=Details({"rc-pull-1": RETELL_CALL}))
    c, tr = call_row(app, pid, "rc-pull-1")
    assert c.audio_path is None and c.timeline and tr is not None
    assert not os.path.isdir(os.path.join(str(tmp_path / "art"), pid, "calls"))


def test_a_call_past_the_calls_window_alerts_nobody_and_opens_no_incident(tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr(monitoring.CloudMonitor, "_deliver",
                        lambda self, rule, ev: sent.append(ev["call_id"]) or True)
    app = make_app(artifact_dir=str(tmp_path / "art"))
    _, pid = _seed_project(app, "retell", org_policy={"calls_days": 1})
    with app.state.sessions() as db:
        db.add(m.ProjectRules(project_id=pid, rules=schemas.validate_rules(RULES)))
        db.commit()
    v = FakeVendor(tmp_path)
    v.add("old", monitoring._epoch(NOW) - 2 * 86400, "agent_r", DEAD)
    with app.state.sessions() as db:   # a pull, then the same call webhooked
        monitoring.run_now(app.state, db, pid, "retell", NOW, lister=v.lister,
                           fetcher=v.fetcher, details=Details({}))
        monitoring.run_now(app.state, db, pid, "retell", NOW, fetcher=v.fetcher,
                           items=[{"id": "old", "created": monitoring._epoch(NOW) - 2 * 86400,
                                   "agent_id": "agent_r"}], details=Details({}))
    with app.state.sessions() as db:
        assert list(db.scalars(select(m.Call))) == []
        assert monitoring.alert_log(db, pid) == []
        st = db.get(m.ProjectMonitor, pid).state or {}
    assert sent == [] and not (st.get("rules") or {})


def test_a_backfilled_call_past_the_calls_window_is_not_stored(tmp_path):
    app = make_app(artifact_dir=str(tmp_path / "art"))
    _, pid = _seed_project(app, "retell", org_policy={"calls_days": 1})
    with app.state.sessions() as db:
        db.add(m.ProjectRules(project_id=pid, rules=schemas.validate_rules(RULES)))
        db.commit()
    v = FakeVendor(tmp_path)
    v.add("old", monitoring._epoch(NOW) - 2 * 86400, "agent_r", DEAD)   # two days old
    v.add("new", monitoring._epoch(NOW) - 60, "agent_r", DEAD)
    with app.state.sessions() as db:
        monitoring.run_now(app.state, db, pid, "retell", NOW, lister=v.lister,
                           fetcher=v.fetcher, details=Details({"new": RETELL_CALL}))
    with app.state.sessions() as db:
        assert [c.call_id for c in db.scalars(select(m.Call))] == ["new"]
        assert {e.call_id for e in monitoring.alert_log(db, pid)} <= {"new"}
    assert os.listdir(os.path.join(str(tmp_path / "art"), pid, "calls")) == [
        os.path.basename(call_row(app, pid, "new")[0].audio_path)]


def test_a_failure_after_the_copy_leaves_no_recording_and_keeps_the_call(tmp_path, monkeypatch):
    from hotato.cloud import comments

    def boom(*a, **k):
        raise RuntimeError("database write failed")

    monkeypatch.setattr(comments, "store_transcript", boom)
    app = make_app(artifact_dir=str(tmp_path / "art"))
    _, pid = _seed_project(app, "retell")
    v = FakeVendor(tmp_path)
    v.add("rc-1", monitoring._epoch(NOW) - 60, "agent_r", DEAD)
    with app.state.sessions() as db:
        res = monitoring.run_now(app.state, db, pid, "retell", NOW, lister=v.lister,
                                 fetcher=v.fetcher, details=Details({"rc-1": RETELL_CALL}))
    assert res["status"] == "ok"
    c, _ = call_row(app, pid, "rc-1")
    assert c.score is not None and c.audio_path is None
    calls_dir = os.path.join(str(tmp_path / "art"), pid, "calls")
    assert not os.path.isdir(calls_dir) or os.listdir(calls_dir) == []


class FlakyStore(storage.MemoryStore):
    def __init__(self):
        super().__init__()
        self.down = True

    def upload(self, key, path):
        if self.down:
            raise OSError("bucket unreachable")
        super().upload(key, path)


def _bucket_app(tmp_path, store):
    storage.install("evidence-test", store)
    return make_app(artifact_dir=str(tmp_path / "art"), artifact_bucket="evidence-test")


def test_bucket_down_then_instance_wiped_then_bucket_up_uploads_the_recording(tmp_path):
    import shutil

    store = FlakyStore()
    try:
        app = _bucket_app(tmp_path, store)
        _, pid = _seed_project(app, "retell")
        v = FakeVendor(tmp_path)
        v.add("rc-1", monitoring._epoch(NOW) - 60, "agent_r", DEAD)
        with app.state.sessions() as db:
            monitoring.run_now(app.state, db, pid, "retell", NOW, lister=v.lister,
                               fetcher=v.fetcher, details=Details({"rc-1": RETELL_CALL}))
        c, _ = call_row(app, pid, "rc-1")
        assert c.audio_path and c.evidence_note is None and store.objects == {}
        with app.state.sessions() as db:
            (staged,) = db.scalars(select(m.PendingEvidence)).all()
            assert staged.name == c.audio_path and staged.call_pk == c.id
        shutil.rmtree(tmp_path / "art")                  # a new instance: empty local disk
        store.down = False
        with app.state.sessions() as db:                 # the next run, no new call
            monitoring.run_now(app.state, db, pid, "retell", NOW + dt.timedelta(minutes=5),
                               lister=v.lister, fetcher=v.fetcher, details=Details())
        (k,) = [k for k in store.objects if k.endswith(c.audio_path)]
        with open(DEAD, "rb") as fh:
            assert store.objects[k] == fh.read()
        with app.state.sessions() as db:
            assert db.scalars(select(m.PendingEvidence)).all() == []
    finally:
        storage.install("evidence-test", None)


def _rekeep(app, pid, wav):
    with app.state.sessions() as db:
        c = db.scalar(select(m.Call).where(m.Call.call_id == "rc-1"))
        kept = evidence.keep(app.state.settings, db, db.get(m.Project, pid), c, wav=wav,
                             transcript=None, now=NOW)
        db.commit()
        return kept, c.audio_path, c.evidence_note


def _one_call(app, pid, tmp_path):
    v = FakeVendor(tmp_path)
    v.add("rc-1", monitoring._epoch(NOW) - 60, "agent_r", DEAD)
    with app.state.sessions() as db:
        monitoring.run_now(app.state, db, pid, "retell", NOW, lister=v.lister,
                           fetcher=v.fetcher, details=Details({"rc-1": RETELL_CALL}))
    return v


def test_the_retry_reads_one_staged_recording_at_a_time(tmp_path):
    from sqlalchemy import event

    store = FlakyStore()
    try:
        app = _bucket_app(tmp_path, store)
        _, pid = _seed_project(app, "retell")
        v = FakeVendor(tmp_path)
        for i in range(3):
            v.add(f"rc-{i}", monitoring._epoch(NOW) - 60 + i, "agent_r", DEAD)
        with app.state.sessions() as db:
            monitoring.run_now(app.state, db, pid, "retell", NOW, lister=v.lister,
                               fetcher=v.fetcher, details=Details())
            engine = db.get_bind()
            assert len(db.scalars(select(m.PendingEvidence.id)).all()) == 3
        reads = []

        def seen(conn, cursor, statement, params, context, executemany):
            if "pending_evidence.data" in statement:
                reads.append(statement)

        event.listen(engine, "before_cursor_execute", seen)
        try:
            store.down = False
            with app.state.sessions() as db:
                assert evidence.retry_uploads(app.state.settings, db, pid) == 3
                db.commit()
        finally:
            event.remove(engine, "before_cursor_execute", seen)
        assert len(reads) == 3                                   # one read a row
        assert all("WHERE pending_evidence.id = " in r for r in reads)
        assert len(store.objects) == 3
    finally:
        storage.install("evidence-test", None)


def test_a_re_kept_upload_drops_the_older_staged_bytes(tmp_path):
    store = FlakyStore()
    try:
        app = _bucket_app(tmp_path, store)
        _, pid = _seed_project(app, "retell")
        v = _one_call(app, pid, tmp_path)                        # bucket down: staged
        store.down = False
        kept, rel, _ = _rekeep(app, pid, BARGE)                  # bucket up: fresh copy
        assert kept["recording"]
        with app.state.sessions() as db:
            assert db.scalars(select(m.PendingEvidence.id)).all() == []
            monitoring.run_now(app.state, db, pid, "retell", NOW + dt.timedelta(minutes=5),
                               lister=v.lister, fetcher=v.fetcher, details=Details())
        (k,) = [k for k in store.objects if k.endswith(rel)]
        with open(BARGE, "rb") as fh:
            assert store.objects[k] == fh.read()
    finally:
        storage.install("evidence-test", None)


def test_a_re_kept_call_refused_staging_removes_its_older_bucket_copy(tmp_path, monkeypatch):
    store = FlakyStore()
    store.down = False
    try:
        app = _bucket_app(tmp_path, store)
        _, pid = _seed_project(app, "retell")
        _one_call(app, pid, tmp_path)
        assert len(store.objects) == 1
        store.down = True
        monkeypatch.setattr(evidence, "STAGE_FILE_CAP", 1024)
        kept, rel, note = _rekeep(app, pid, BARGE)
        assert not kept["recording"] and rel is None and note == evidence.NOT_KEPT
        assert store.objects == {}
    finally:
        storage.install("evidence-test", None)


def test_a_recording_over_the_staging_cap_is_not_kept_and_the_row_says_so(tmp_path, monkeypatch):
    monkeypatch.setattr(evidence, "STAGE_FILE_CAP", 1024)
    store = FlakyStore()
    try:
        app = _bucket_app(tmp_path, store)
        _, pid = _seed_project(app, "retell")
        v = FakeVendor(tmp_path)
        v.add("rc-1", monitoring._epoch(NOW) - 60, "agent_r", DEAD)
        with app.state.sessions() as db:
            monitoring.run_now(app.state, db, pid, "retell", NOW, lister=v.lister,
                               fetcher=v.fetcher, details=Details({"rc-1": RETELL_CALL}))
        c, tr = call_row(app, pid, "rc-1")
        assert c.score is not None and c.audio_path is None and tr is not None
        assert c.evidence_note == evidence.NOT_KEPT
        calls_dir = os.path.join(str(tmp_path / "art"), pid, "calls")
        assert not os.path.isdir(calls_dir) or os.listdir(calls_dir) == []
        with app.state.sessions() as db:
            assert db.scalars(select(m.PendingEvidence)).all() == []
    finally:
        storage.install("evidence-test", None)


def test_a_re_kept_call_refreshes_its_bucket_copy(tmp_path):
    store = storage.MemoryStore()
    try:
        app = _bucket_app(tmp_path, store)
        _, pid = _seed_project(app, "retell")
        v = FakeVendor(tmp_path)
        v.add("rc-1", monitoring._epoch(NOW) - 60, "agent_r", DEAD)
        with app.state.sessions() as db:
            monitoring.run_now(app.state, db, pid, "retell", NOW, lister=v.lister,
                               fetcher=v.fetcher, details=Details({"rc-1": RETELL_CALL}))
        with app.state.sessions() as db:
            c = db.scalar(select(m.Call).where(m.Call.call_id == "rc-1"))
            proj = db.get(m.Project, pid)
            kept = evidence.keep(app.state.settings, db, proj, c, wav=BARGE, transcript=None,
                                 now=NOW)
            db.commit()
            rel = c.audio_path
        assert kept["recording"]
        (k,) = [k for k in store.objects if k.endswith(rel)]
        with open(BARGE, "rb") as fh:
            assert store.objects[k] == fh.read()
    finally:
        storage.install("evidence-test", None)


def test_deleting_the_project_deletes_its_kept_recordings(tmp_path):
    from hotato.cloud import access

    app = make_app(artifact_dir=str(tmp_path / "art"))
    org_id, pid = _seed_project(app, "vapi")
    v = FakeVendor(tmp_path)
    v.add("vc-4", 1796040000.0, "a", DEAD)
    with app.state.sessions() as db:
        monitoring.run_now(app.state, db, pid, "vapi", NOW, lister=v.lister, fetcher=v.fetcher,
                           details=Details())
    path = audio_on_disk(app, call_row(app, pid, "vc-4")[0].audio_path)
    assert path
    with app.state.sessions() as db:
        access._purge_projects(app.state.settings, db, org_id, [pid])
    assert not os.path.exists(path)


# ------------------------------------------------------- sample calls

def test_a_new_self_serve_project_gets_the_demos_failing_calls(tmp_path):
    """A customer call kept with its evidence is pinnable, so a demo workspace
    filled by the monitor feeds the sample calls of every new project."""
    art = str(tmp_path / "art")
    app = make_app(artifact_dir=art, demo_org="demo-org")
    with app.state.sessions() as db:
        db.add(m.Org(id="demo-org", name="Demo"))
        db.flush()
        db.add(m.Project(id="demoproj", org_id="demo-org", name="Demo"))
        db.flush()
        db.add(m.Connection(project_id="demoproj", provider="vapi",
                            secret_enc=app.state.vault.encrypt("k")))
        new = m.Org(name="New")
        db.add(new)
        db.flush()
        db.add(m.Project(id="newproj", org_id=new.id, name="Default"))
        db.commit()
    v = FakeVendor(tmp_path)
    v.add("vc-demo-1", 1796040000.0, "a", BARGE)
    with app.state.sessions() as db:
        monitoring.run_now(app.state, db, "demoproj", "vapi", NOW, lister=v.lister,
                           fetcher=v.fetcher, details=Details())
    with app.state.sessions() as db:
        assert samples.seed_new_project(app.state.settings, db, "newproj") == 1
        assert samples.seed_new_project(app.state.settings, db, "newproj") == 0   # once
        assert samples.count(db, "newproj") == 1
    with app.state.sessions() as db:
        assert samples.seed_new_project(app.state.settings, db, "missing") == 0
    no_demo = make_app(artifact_dir=art)
    with no_demo.state.sessions() as db:
        assert samples.seed_new_project(no_demo.state.settings, db, "newproj") == 0


def test_sample_calls_do_not_hide_the_setup_steps(tmp_path):
    """A new customer whose project holds only the sample calls still opens on
    the setup steps, and the Overview offers the next step; a call of their own
    then opens the Overview."""
    art = str(tmp_path / "art")
    app = make_app(artifact_dir=art, demo_org="demo-org")
    with app.state.sessions() as db:
        db.add(m.Org(id="demo-org", name="Demo"))
        db.flush()
        db.add(m.Project(id="demoproj", org_id="demo-org", name="Demo"))
        db.flush()
        db.add(m.Connection(project_id="demoproj", provider="vapi",
                            secret_enc=app.state.vault.encrypt("k")))
        db.commit()
    v = FakeVendor(tmp_path)
    v.add("vc-demo-1", 1796040000.0, "a", BARGE)
    with app.state.sessions() as db:
        monitoring.run_now(app.state, db, "demoproj", "vapi", NOW, lister=v.lister,
                           fetcher=v.fetcher, details=Details())
    b = owner(app)
    p = f"/p/{b.pid}"
    with app.state.sessions() as db:
        assert samples.seed_new_project(app.state.settings, db, b.pid) == 1
    page = b.c.get(f"{p}/").text
    assert "1. Pick your platform" in page and "2. Paste your platform key" in page
    overview = b.c.get(f"{p}/?setup=skip").text
    assert "Get your first calls" in overview and "Pull calls now" in overview
    assert 'id="samples"' in overview
    with app.state.sessions() as db:   # a call of the customer's own
        db.add(m.Call(project_id=b.pid, call_id="own-1", stack="vapi", incidents=[],
                      alerts_fired=[], ts=m.utcnow(), scored_at=m.utcnow()))
        db.commit()
    page = b.c.get(f"{p}/").text
    assert "1. Pick your platform" not in page and "Get your first calls" not in page
    assert 'id="samples"' in page


def test_email_link_sign_up_calls_the_sample_seed(tmp_path, monkeypatch):
    from tests.test_cloud_emailauth import first_owner, link_signup
    from tests.test_cloud_emailauth import make_app as email_app

    seen = []
    monkeypatch.setattr(samples, "seed_new_project",
                        lambda settings, db, pid: seen.append(pid) or 0)
    outbox = str(tmp_path / "outbox")
    app = email_app(outbox)
    first_owner(app)
    b, tok = link_signup(app, outbox)
    r = b.open_link(tok)
    pid = re.search(r"/p/([0-9a-f]+)/", r.headers["location"]).group(1)
    assert seen == [pid]


# ------------------------------------------------------------ alert log

RULES = [{"id": "low-score", "when": {"metric": "score", "op": "<", "value": 50},
          "window": None, "channels": ["webhook"], "cooldown_min": 0}]


def test_every_path_writes_the_alert_log_and_the_fired_count(tmp_path):
    rx = Receiver()
    try:
        app = make_app(artifact_dir=str(tmp_path / "art"))
        _, pid = _seed_project(app, "vapi")
        with app.state.sessions() as db:
            db.add(m.ProjectRules(project_id=pid, rules=schemas.validate_rules(RULES)))
            row = m.ProjectMonitor(project_id=pid, schedule="off", provider="vapi", state={})
            monitoring.save_destinations(app.state.vault, row, schemas.validate_destinations(
                {"webhook_url": rx.url + "/hook"}))
            db.add(row)
            db.commit()
        v = FakeVendor(tmp_path)
        v.add("w1", 1796040000.0, "a", DEAD)
        v.add("w2", 1796040001.0, "a", DEAD)
        with app.state.sessions() as db:   # a webhook call (scratch row)
            monitoring.run_now(app.state, db, pid, "vapi", NOW, fetcher=v.fetcher,
                               items=[{"id": "w1", "created": 1796040000.0, "agent_id": "a"}],
                               details=Details())
        with app.state.sessions() as db:   # and a pull (the monitor's own row)
            monitoring.run_now(app.state, db, pid, "vapi", NOW + dt.timedelta(minutes=1),
                               lister=v.lister, fetcher=v.fetcher, details=Details())
        assert len(rx.bodies("/hook")) == 2
        with app.state.sessions() as db:
            assert monitoring.alerts_fired(db, pid) == 2
            assert monitoring.alerts_fired(db, pid, since=NOW + dt.timedelta(seconds=30)) == 1
            log = monitoring.alert_log(db, pid)
            assert [(e.state, e.call_id, e.delivered) for e in log] == [
                ("FIRING", "w2", True), ("FIRING", "w1", True)]
            pks = {c.call_id: c.id for c in db.scalars(select(m.Call))}
            assert {e.call_pk for e in log} == {pks["w1"], pks["w2"]}
    finally:
        rx.close()


def test_a_flapping_rule_alerts_once_inside_its_cooldown(tmp_path):
    rx = Receiver()
    try:
        v = FakeVendor(tmp_path)
        now = [2_000_000_000.0]
        rules = [mon._validate_rule({"id": "r", "when": {"metric": "score", "op": "<", "value": 90},
                                     "channels": ["webhook"], "cooldown_min": 15}, 1, set())]
        store = mon.Store(str(tmp_path / "store"))
        mo = mon.Monitor("vapi", store, rules, mon.Destinations(webhook_url=rx.url + "/h"),
                         creds={"api_key": "k"}, lister=v.lister, fetcher=v.fetcher,
                         clock=lambda: now[0])
        clean = _clean_path(tmp_path)
        for i, wav in enumerate([DEAD, clean, DEAD, clean, DEAD]):   # hit, clean, hit ... in 5 min
            v.add(f"c{i}", 1_999_999_000.0 + i, "a", wav)
        mo.run_cycle()
        assert len(rx.bodies("/h")) == 1
        now[0] += 16 * 60                                           # past the cooldown
        v.add("c9", 1_999_999_009.0, "a", DEAD)
        mo.run_cycle()
        assert len(rx.bodies("/h")) == 2
    finally:
        rx.close()


def test_the_cloud_run_resolves_an_incident_without_a_later_call(tmp_path):
    app = make_app(artifact_dir=str(tmp_path / "art"))
    _, pid = _seed_project(app, "vapi")
    rules = [dict(RULES[0], cooldown_min=15)]
    rx = Receiver()
    try:
        with app.state.sessions() as db:
            db.add(m.ProjectRules(project_id=pid, rules=schemas.validate_rules(rules)))
            row = m.ProjectMonitor(project_id=pid, schedule="off", provider="vapi", state={})
            monitoring.save_destinations(app.state.vault, row, schemas.validate_destinations(
                {"webhook_url": rx.url + "/hook"}))
            db.add(row)
            db.commit()
        v = FakeVendor(tmp_path)
        v.add("bad", monitoring._epoch(NOW) - 60, "a", DEAD)
        v.add("ok", monitoring._epoch(NOW) - 30, "a", _clean_path(tmp_path))
        with app.state.sessions() as db:
            monitoring.run_now(app.state, db, pid, "vapi", NOW, lister=v.lister,
                               fetcher=v.fetcher, details=Details())
        with app.state.sessions() as db:
            monitoring.run_now(app.state, db, pid, "vapi", NOW + dt.timedelta(minutes=20),
                               lister=v.lister, fetcher=v.fetcher, details=Details())
        assert len(rx.bodies("/hook")) == 1
    finally:
        rx.close()
    with app.state.sessions() as db:
        log = monitoring.alert_log(db, pid)
        assert [(e.state, e.call_id) for e in log] == [("RESOLVED", "ok"), ("FIRING", "bad")]
        assert log[0].call_pk is not None
        assert db.get(m.ProjectMonitor, pid).state["rules"]["low-score|a"]["open"] is False


def test_a_resolve_after_the_purge_removed_its_call_commits_once(tmp_path, monkeypatch):
    resolves = []
    real = monitoring.CloudMonitor._resolve
    monkeypatch.setattr(monitoring.CloudMonitor, "_resolve",
                        lambda self, rule, agent: resolves.append(agent) or real(self, rule, agent))
    app = make_app(artifact_dir=str(tmp_path / "art"))
    org_id, pid = _seed_project(app, "vapi", org_policy={"calls_days": 1})
    rx = Receiver()
    try:
        with app.state.sessions() as db:
            db.add(m.ProjectRules(project_id=pid, rules=schemas.validate_rules(
                [dict(RULES[0], cooldown_min=15)])))
            row = m.ProjectMonitor(project_id=pid, schedule="off", provider="vapi", state={})
            monitoring.save_destinations(app.state.vault, row, schemas.validate_destinations(
                {"webhook_url": rx.url + "/hook"}))
            db.add(row)
            db.commit()
        v = FakeVendor(tmp_path)
        v.add("bad", monitoring._epoch(NOW) - 60, "a", DEAD)
        v.add("ok", monitoring._epoch(NOW) - 30, "a", _clean_path(tmp_path))
        with app.state.sessions() as db:   # open, inside the cooldown
            monitoring.run_now(app.state, db, pid, "vapi", NOW, lister=v.lister,
                               fetcher=v.fetcher, details=Details())
        with app.state.sessions() as db:
            assert db.get(m.ProjectMonitor, pid).state["rules"]["low-score|a"]["open"] is True
            out = retention.purge_org(app.state.settings, db, org_id,
                                      now=NOW + dt.timedelta(days=2))
        assert out["calls"] == 2
        later = NOW + dt.timedelta(days=3)
        for k in range(3):
            with app.state.sessions() as db:
                res = monitoring.run_now(app.state, db, pid, "vapi", later + dt.timedelta(minutes=k),
                                         lister=v.lister, fetcher=v.fetcher, details=Details())
            assert res["status"] == "ok", res
        assert resolves == ["a"]
        with app.state.sessions() as db:
            assert db.get(m.ProjectMonitor, pid).state["rules"]["low-score|a"]["open"] is False
            log = monitoring.alert_log(db, pid)
            assert [(e.state, e.call_id, e.call_pk) for e in log] == [("RESOLVED", "ok", None)]
    finally:
        rx.close()


# ------------------------------------------------- reply times survive keep

def _recent_vapi_report(call_id, started):
    msg = VAPI_REPORT["message"]
    iso = dt.datetime.fromtimestamp(started, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    return {"message": dict(msg, timestamp=int(started * 1000) + 60000,
                            call=dict(msg["call"], id=call_id, createdAt=iso))}


def _webhooked_dead_air_call(tmp_path, call_id="vc-rt-1"):
    import time

    v = Recording(tmp_path)
    app = make_app(vendor=v, artifact_dir=str(tmp_path / "art"))
    b = owner(app)
    save_key(b, "vapi")
    started = time.time() - 600   # inside the Overview's and Trends' 7 days
    v.add(call_id, started, "asst-1", DEAD)
    r = b.c.post(f"/p/{b.pid}/ingest/vapi", headers={"Authorization": f"Bearer {make_token(b)}"},
                 json=_recent_vapi_report(call_id, started))
    assert r.status_code == 202, r.text
    return app, b


def _reply_times_shown(b, c, p50):
    """Reply P50 reads ``p50`` on the calls list, the call page, the Overview
    and the Trends page."""
    want = f"{p50:.2f}"
    calls = b.c.get(f"/p/{b.pid}/calls?since=all").text
    assert f'data-v-reply_p50_s="{p50:g}">{want}</td>' in calls
    page = b.c.get(f"/p/{b.pid}/calls/{c.id}").text
    assert re.search(r"Reply time P50.*?<div class=\"v mono\">" + re.escape(want) + " s</div>",
                     page, re.S)
    assert "reply times need the recording" not in page
    ov = b.c.get(f"/p/{b.pid}/").text
    assert re.search(r'<div class="k">Reply P50</div><div class="v">' + re.escape(want) + " s</div>",
                     ov)
    tr = b.c.get(f"/p/{b.pid}/trends").text
    assert re.search(r'Reply P50</abbr></div><div class="v">' + re.escape(want) + " s</div>", tr)
    assert "No measured calls in this period" not in tr


def test_keeping_the_speech_timeline_keeps_the_reply_times():
    old = {"timing": {"schema": "x", "reply_p50_s": 0.5}, "timing_error": {"reason": "r"},
           "caller_spans": [[0, 1]]}
    new = evidence.merged_timeline(old, {"caller_spans": [[0, 2]], "agent_spans": []})
    assert new == {"caller_spans": [[0, 2]], "agent_spans": [],
                   "timing": old["timing"], "timing_error": old["timing_error"]}
    assert evidence.merged_timeline(None, {"a": 1}) == {"a": 1}


def test_a_webhooked_call_that_keeps_its_recording_shows_its_reply_times(tmp_path):
    from hotato.cloud import timing

    app, b = _webhooked_dead_air_call(tmp_path)
    c, _ = call_row(app, b.pid, "vc-rt-1")
    assert c.audio_path and c.timeline["agent_spans"]           # the speech timeline is kept
    t = timing.call_timing(c)
    assert t["source"] == "recording" and t["reply_count"] and t["reply_p50_s"] is not None
    _reply_times_shown(b, c, t["reply_p50_s"])


def test_a_pulled_call_that_keeps_its_recording_keeps_its_reply_times(tmp_path):
    from hotato.cloud import timing

    app = make_app(artifact_dir=str(tmp_path / "art"))
    _, pid = _seed_project(app, "retell", "rk-1")
    v = FakeVendor(tmp_path)
    v.add("rc-pull-1", 1796040000.0, "agent_r", DEAD)
    with app.state.sessions() as db:
        monitoring.run_now(app.state, db, pid, "retell", NOW, lister=v.lister,
                           fetcher=v.fetcher, details=Details({"rc-pull-1": RETELL_CALL}))
    c, _ = call_row(app, pid, "rc-pull-1")
    assert c.timeline["agent_spans"] and timing.current(c.timeline.get("timing"))
    assert timing.call_timing(c)["reply_count"] is not None


def _drop_timing(app, pid, call_id):
    """The row as 1.26.0 stored it: the speech timeline, no timing block."""
    with app.state.sessions() as db:
        c = db.scalar(select(m.Call).where(m.Call.project_id == pid, m.Call.call_id == call_id))
        c.timeline = {k: v for k, v in c.timeline.items() if k not in evidence.TIMING_KEYS}
        db.commit()


def test_the_worker_measures_calls_stored_without_their_reply_times(tmp_path):
    from hotato.cloud import timing, worker

    app, b = _webhooked_dead_air_call(tmp_path)
    p50 = timing.call_timing(call_row(app, b.pid, "vc-rt-1")[0])["reply_p50_s"]
    _drop_timing(app, b.pid, "vc-rt-1")
    c, _ = call_row(app, b.pid, "vc-rt-1")
    assert timing.call_timing(c)["reply_count"] is None
    out = worker.run_once(app.state, phases=("monitor",))
    assert out["phases"][0]["result"]["timing_backfill"] == {
        "measured": 1, "skipped": 0, "failed": 0}
    c, _ = call_row(app, b.pid, "vc-rt-1")
    assert c.timeline["agent_spans"] and timing.call_timing(c)["reply_p50_s"] == p50
    _reply_times_shown(b, c, p50)
    # measured once: the next pass reads no rows
    assert monitoring.backfill_timing(app.state) == {"measured": 0, "skipped": 0, "failed": 0}


def test_the_call_page_measures_a_call_stored_without_its_reply_times(tmp_path):
    from hotato.cloud import timing

    app, b = _webhooked_dead_air_call(tmp_path)
    p50 = timing.call_timing(call_row(app, b.pid, "vc-rt-1")[0])["reply_p50_s"]
    _drop_timing(app, b.pid, "vc-rt-1")
    c, _ = call_row(app, b.pid, "vc-rt-1")
    page = b.c.get(f"/p/{b.pid}/calls/{c.id}").text
    assert re.search(r"Reply time P50.*?" + re.escape(f"{p50:.2f} s"), page, re.S)
    c, _ = call_row(app, b.pid, "vc-rt-1")
    assert timing.current(c.timeline.get("timing")) and c.timeline["agent_spans"]


def test_webhooks_seconds_apart_alert_once_inside_the_cooldown(tmp_path, monkeypatch):
    """Three end-of-call webhooks for one agent, delivered at once on separate
    workers: each run waits for the one before it, so the rule fires once and
    the cooldown holds the other two (the walkthrough saw three alerts in three
    minutes)."""
    import threading

    from hotato.cloud import worker

    rx = Receiver()
    try:
        app = make_app(artifact_dir=str(tmp_path / "art"),
                       database_url=f"sqlite:///{tmp_path / 'cloud.db'}")
        _, pid = _seed_project(app, "vapi")
        rules = [dict(RULES[0], cooldown_min=15)]
        with app.state.sessions() as db:
            db.add(m.ProjectRules(project_id=pid, rules=schemas.validate_rules(rules)))
            row = m.ProjectMonitor(project_id=pid, schedule="off", provider="vapi", state={})
            monitoring.save_destinations(app.state.vault, row, schemas.validate_destinations(
                {"webhook_url": rx.url + "/hook"}))
            db.add(row)
            db.commit()
        v = FakeVendor(tmp_path)
        for i in range(3):
            v.add(f"h{i}", 1796040000.0 + i, "a", DEAD)

        # Hold the first fetch until both competitors reach the lease.
        # Signal before the SQL, which can itself wait on the first writer.
        acquire = worker.acquire
        contenders = set()
        condition = threading.Condition()

        def observed(sessions, name, holder, *args, **kwargs):
            if name.startswith("monitor-run:"):
                with condition:
                    contenders.add(holder)
                    condition.notify_all()
            return acquire(sessions, name, holder, *args, **kwargs)

        monkeypatch.setattr(worker, "acquire", observed)

        def slow_fetch(*a, **k):
            with condition:
                assert condition.wait_for(lambda: len(contenders) == 3, timeout=120), "hang guard: leases"
            return v.fetcher(*a, **k)

        errors = []

        def deliver(i):
            try:
                with app.state.sessions() as db:
                    monitoring.run_now(app.state, db, pid, "vapi", NOW + dt.timedelta(seconds=i),
                                       fetcher=slow_fetch, details=Details(), items=[
                                           {"id": f"h{i}", "created": 1796040000.0 + i,
                                            "agent_id": "a"}])
            except Exception as exc:  # noqa: BLE001 - reported below
                errors.append(exc)

        threads = [threading.Thread(target=deliver, args=(i,)) for i in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(120)
            assert not t.is_alive(), "hang guard: webhook delivery"
        assert not errors, errors
        with app.state.sessions() as db:
            assert len(list(db.scalars(select(m.Call).where(m.Call.project_id == pid)))) == 3
            assert monitoring.alerts_fired(db, pid) == 1
            assert db.get(m.WorkerLease, f"monitor-run:{pid}") is None   # every lock released
        assert len(rx.bodies("/hook")) == 1
    finally:
        rx.close()
