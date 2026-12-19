"""Deletion with real SQLite cascades and storage, no HTTP server or sample WAVs."""
import datetime as dt
from pathlib import Path
from types import SimpleNamespace

import pytest

for mod in ('sqlalchemy', 'fastapi', 'cryptography', 'multipart', 'jinja2'):
    pytest.importorskip(mod)

from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from hotato.cloud import access, audit, export, issues, reports, retention, samples, simrun, storage
from hotato.cloud import db as m
from hotato.cloud.config import Settings

NOW = dt.datetime(2026, 12, 1)
OLD = NOW - dt.timedelta(days=9)


@pytest.fixture
def state(tmp_path):
    st = Settings.from_env(secret='x' * 32, database_url='sqlite://', artifact_dir=str(tmp_path),
                           artifact_bucket='deletion-tests')
    engine = m.engine_for(st)
    m.ensure_schema(engine)
    sessions = m.make_session_factory(engine)
    store = storage.MemoryStore()
    storage.install(st.artifact_bucket, store)
    with sessions() as db:
        for oid in ('a', 'b'):
            db.add(m.Org(id=oid, name='Shared'))
            db.flush()
            db.add(m.Project(id='p'+oid, org_id=oid, name='Shared'))
        db.commit()
    yield SimpleNamespace(settings=st, sessions=sessions, store=store, vault=None)
    storage.install(st.artifact_bucket, None)
    engine.dispose()


def call(db, pid, cid, rel=None):
    c = m.Call(project_id=pid, call_id=cid, stack='test', ts=OLD, scored_at=OLD,
               incidents=[], alerts_fired=[], audio_path=rel)
    db.add(c)
    db.flush()
    return c


def put(state, rel):
    path = Path(state.settings.artifact_dir) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'private')
    assert storage.publish(state.settings, rel) == 1
    return path


def test_calls_and_file_retries_are_bounded(state, monkeypatch):
    monkeypatch.setattr(retention, 'CHUNK', 2)
    with state.sessions() as db:
        for i in range(5):
            path = f'pa/calls/{i}.wav'
            put(state, path)
            call(db, 'pa', str(i), path)
        retention.policy(db, 'a', True).calls_days = 1
        db.commit()
        for n in [2, 2, 1]:
            result = retention.purge_org(state.settings, db, 'a', now=NOW)
            assert result['calls'] == result['files'] == n
        for i in range(4):
            db.add(m.PendingRecordingDelete(org_id='a', path=f'{i}.wav'))
        db.commit()
        retention.purge_org(state.settings, db, 'a', now=NOW)
        assert db.query(m.PendingRecordingDelete).count() == 2


@pytest.mark.parametrize('action', ['project', 'retention', 'sample'])
def test_aliases_never_remove_another_projects_audio(state, tmp_path, action):
    other = put(state, 'pb/calls/shared.wav')
    link = tmp_path/'samples/pa/link'
    link.parent.mkdir(parents=True)
    link.symlink_to(other.parent)
    with state.sessions() as db:
        call(db, 'pb', 'sample-one', 'pb/calls/shared.wav')
        call(db, 'pa', 'sample-one', 'samples/pa/link/shared.wav')
        call(db, 'pa', 'sample-two', 'samples/pa/../../pb/calls/shared.wav')
        retention.policy(db, 'a', True).calls_days = 1
        db.commit()
        if action == 'project':
            access._purge_projects(state.settings, db, 'a', ['pa'])
        elif action == 'sample':
            assert samples.remove(state.settings, db, 'pa') == 2
        else:
            retention.purge_org(state.settings, db, 'a', now=NOW)
        assert other.is_file() and 'pb/calls/shared.wav' in state.store.objects
        assert db.query(m.Call).one().project_id == 'pb'


def test_retention_takes_review_files_and_webhook_copies(state):
    fixture = put(state, 'pa/fixtures/audio/review-call-123.example.wav')
    label = put(state, 'pa/fixtures/labels/review-call-123.label.json')
    with state.sessions() as db:
        c = call(db, 'pa', 'secret')
        db.add(m.ReviewItem(project_id='pa', source='call', ref_pk=c.id, fixture_id='review-call-123'))
        for pid in ('pa', 'pb'):
            db.add(m.Job(project_id=pid, kind='webhook', status='done',
                         payload={'item': {'id': 'secret', 'transcript': ['text']}}))
        retention.policy(db, 'a', True).calls_days = 1
        db.commit()
        retention.purge_org(state.settings, db, 'a', now=NOW)
        assert not fixture.exists() and not label.exists() and not state.store.objects
        assert db.query(m.Job).one().project_id == 'pb'
        assert not db.query(m.ReviewItem).count()


def test_workspace_cascades_and_ends_sessions(state):
    with state.sessions() as db:
        db.add(m.User(id='u', email='user@example.org', pw_hash='!'))
        db.flush()
        for org in ['a', 'b']:
            db.add(m.Membership(org_id=org, user_id='u', role='owner'))
            db.add(m.Session(user_id='u', id_hash=org, sso_org_id=org, expires_at=NOW))
            db.add(m.Invite(org_id=org, created_by='u', token_hash=org, role='member', expires_at=NOW))
            pid = 'p' + org
            db.add(m.ApiToken(project_id=pid, name='token', hint='t', token_hash=org))
            db.add(issues.IssueState(project_id=pid, issue_key='same'))
            db.add(reports.Report(project_id=pid, name='weekly'))
            db.add(m.Job(project_id=pid, kind='webhook'))
            call(db, pid, 'same')
        db.add(m.Session(user_id='u', id_hash='password', expires_at=NOW))
        db.get(m.Org, 'a').delete_after = OLD
        db.commit()
        audit.append(db, 'a', 'original', actor_kind='user', actor_id='u', actor_label='user@example.org')
    access.purge_deletions(state.settings, state.sessions, NOW)
    with state.sessions() as db:
        assert db.query(m.Session).one().sso_org_id == 'b'
        for model in [m.Membership, m.Invite, m.Project]:
            assert db.query(model).one().org_id == 'b'
        for model in [issues.IssueState, reports.Report, m.Job, m.ApiToken, m.Call]:
            assert db.query(model).one().project_id == 'pb'
        assert audit.verify(db, 'a')[0]
        assert 'user@example.org' not in str(audit.views(db, audit.entries(db, 'a')))


def test_closed_project_not_in_export(state):
    with state.sessions() as db:
        call(db, 'pa', 'private')
        db.get(m.Project, 'pa').delete_after = NOW
        db.commit()
        fh, counts = export.build(db, state.settings, db.get(m.Org, 'a'))
        fh.close()
        assert counts == {}


def test_simulation_finishes_after_project_is_gone(state, tmp_path):
    def runner(job):
        with state.sessions() as db:
            access._purge_projects(state.settings, db, 'a', ['pa'])
        path = Path(job.artifact_dir)/'call.wav'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'late')
        return simrun.CaseOutcome(audio_path=str(path))

    state.case_runner = runner
    with state.sessions() as db:
        tr = simrun.create_run(db, db.get(m.Project, 'pa'), m.User(id='u'), {
            'target': {'kind': 'websocket', 'label': 'test'}, 'count': 1, 'max_duration_s': 5,
            'personas': [simrun.personas()[0]['id']], 'probes': []})
        db.commit()
    simrun.execute_run(state, tr.id)
    with state.sessions() as db:
        assert db.get(m.Project, 'pa') is None
    assert not list(tmp_path.rglob('*.wav')) and not state.store.objects


def test_run_recording_and_job_summary_expire_together(state):
    def runner(job):
        path = Path(job.artifact_dir)/'call.wav'
        path.write_bytes(b'voice')
        return simrun.CaseOutcome(audio_path=str(path))

    state.case_runner = runner
    with state.sessions() as db:
        tr = simrun.create_run(db, db.get(m.Project, 'pa'), m.User(id='u'), {
            'target': {'kind': 'websocket', 'label': 'test'}, 'count': 1, 'max_duration_s': 5,
            'personas': [simrun.personas()[0]['id']], 'probes': []})
        tr.received_at = OLD
        db.add(m.Job(project_id='pa', kind='testset', status='done', result={'run_pk': tr.id}))
        retention.policy(db, 'a', True).runs_days = 1
        db.commit()
        assert retention.purge_org(state.settings, db, 'a', now=NOW)['runs'] == 0
    assert simrun.execute_run(state, tr.id) == 'done'
    with state.sessions() as db:
        wav = Path(simrun.audio_file(state.settings, db.query(m.SimCase).one().audio_path))
        assert wav.read_bytes() == b'voice'
        assert retention.purge_org(state.settings, db, 'a', now=NOW)['runs'] == 1
        assert not state.store.objects and not wav.exists()
        for model in [m.SimCase, m.SimRun, m.TestRun, m.TestCaseRow, m.Job]:
            assert db.query(model).count() == 0


def test_download_audit_does_not_freeze_search_terms(state):
    scope = {'type': 'http', 'path': '/orgs/a/export', 'method': 'GET',
             'path_params': {'org_id': 'a'}, 'query_string': b'q=private-text',
             'endpoint': export.build}
    audit.AuditMiddleware(None, None)._write(state, scope, None, ('user', 'u', 'user'),
                                             {'status': 200}, '')
    with state.sessions() as db:
        assert audit.entries(db, 'a')[0].target == {'org_id': 'a'}


def test_scheduled_report_cannot_send_closed_project(state):
    with state.sessions() as db:
        db.get(m.Project, 'pa').delete_after = NOW
        db.add(reports.Report(project_id='pa', id='r', name='daily'))
        db.flush()
        db.add(reports.ReportDelivery(id='d', report_id='r', project_id='pa', period_start=OLD,
                                      period_end=NOW))
        db.commit()
    assert reports.deliver(state, 'd', NOW) == 'skipped'


def test_local_delete_failure_retried_even_without_policy(state, monkeypatch):
    path = put(state, 'pa/run/extra.wav')
    with state.sessions() as db, monkeypatch.context() as mp:
        def refuse(*a, **kw):
            raise PermissionError('busy')
        mp.setattr(access.shutil, 'rmtree', refuse)
        mp.setattr(access.os, 'remove', refuse)
        access._purge_projects(state.settings, db, 'a', ['pa'])
        assert path.exists()
    retention.purge(state.settings, state.sessions)
    assert not path.exists()


@pytest.mark.parametrize('refuses', ['database', 'bucket'])
def test_a_refused_project_deletion_keeps_rows_and_files(state, monkeypatch, refuses):
    """The database is asked before the bucket, whose objects cannot come back."""
    path = put(state, 'pa/run/call.wav')
    table = m.Project.__tablename__
    with state.sessions() as db:
        call(db, 'pa', 'one', 'pa/run/call.wav')
        db.get(m.Project, 'pa').delete_after = OLD
        if refuses == 'database':
            db.execute(text(f"CREATE TRIGGER keep BEFORE DELETE ON {table} "
                            "BEGIN SELECT RAISE(ABORT, 'refused'); END"))
        db.commit()
    with monkeypatch.context() as mp:
        if refuses == 'bucket':
            def refuse(*a, **kw):
                raise storage.StoreError('unreachable')
            mp.setattr(state.store, 'delete', refuse)
            assert 'error' in access.purge_deletions(state.settings, state.sessions)['project:pa']
        else:
            with pytest.raises(IntegrityError, match='refused'):
                access.purge_deletions(state.settings, state.sessions)
    with state.sessions() as db:
        assert db.get(m.Project, 'pa') is not None
        assert db.scalar(select(m.Call.call_id).where(m.Call.project_id == 'pa')) == 'one'
        assert db.scalar(select(m.PendingRecordingDelete.id).limit(1)) is None
        db.execute(text('DROP TRIGGER IF EXISTS keep'))
        db.commit()
    assert path.exists() and 'pa/run/call.wav' in state.store.objects
    access.purge_deletions(state.settings, state.sessions)
    with state.sessions() as db:
        assert db.get(m.Project, 'pa') is None
    assert not path.exists() and not state.store.objects


def test_shared_file_does_not_save_its_private_neighbour(state):
    other = put(state, 'pa/run/shared.wav')
    private = put(state, 'pa/run/private.json')
    with state.sessions() as db:
        call(db, 'pb', 'same', 'pa/run/shared.wav')
        call(db, 'pa', 'same', 'pa/run/shared.wav')
        access._purge_projects(state.settings, db, 'a', ['pa'])
    assert not private.exists() and other.exists()
    assert list(state.store.objects) == ['pa/run/shared.wav']


def test_retention_removes_cached_audio_and_export_source(state):
    from fastapi import HTTPException

    from hotato.cloud import web
    path = put(state, 'pa/calls/private.wav')
    with state.sessions() as db:
        project = db.get(m.Project, 'pa')
        c = call(db, 'pa', 'private', 'pa/calls/private.wav')
        c.report_path = 'pb/keep.json'
        keep = put(state, c.report_path)
        retention.policy(db, 'a', True).calls_days = 1
        db.commit()
        retention.purge_org(state.settings, db, 'a', now=NOW)
        with pytest.raises(HTTPException) as exc:
            web._call(db, SimpleNamespace(project=project), c.id)
        assert exc.value.status_code == 404
        assert keep.exists() and not path.exists()
        assert simrun.audio_file(state.settings, 'pa/calls/private.wav') is None
        fh, counts = export.build(db, state.settings, db.get(m.Org, 'a'), audio=True)
        fh.close()
        assert counts['pa']['calls'] == counts['pa']['recordings'] == 0
