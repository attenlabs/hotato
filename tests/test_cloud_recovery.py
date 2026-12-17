"""Storage and scheduler recovery after temporary failures."""
import datetime as dt
import errno
from pathlib import Path
from unittest.mock import patch

import pytest

for _mod in ("fastapi", "sqlalchemy", "jinja2", "argon2", "cryptography", "httpx", "multipart"):
    pytest.importorskip(_mod)

from sqlalchemy import event, inspect  # noqa: E402

import hotato  # noqa: E402
from hotato import contract  # noqa: E402
from hotato.cloud import db as m  # noqa: E402
from hotato.cloud import reports, retention, storage, testset
from hotato.cloud.app import create_app  # noqa: E402
from hotato.cloud.config import Settings  # noqa: E402
from tests.test_cloud_reports import (  # noqa: E402
    NOW,
    SECRET,
    add_call,
    add_report,
    deliveries,
    make_app,
    outbox,
    owner,
)


def test_retention_retry(tmp_path, request, capsys):
    store = storage.MemoryStore()
    storage.install('offline', store)
    request.addfinalizer(lambda: storage.install('offline', None))
    app = make_app(tmp_path, artifact_bucket='offline')
    pid = owner(app).pid
    pk = add_call(app, pid, 'c', NOW - dt.timedelta(days=10))
    st = app.state.settings
    store.objects['old.wav'] = b'audio'
    with app.state.sessions() as db:
        oid = db.get(m.Project, pid).org_id
        db.get(m.Call, pk).audio_path = 'old.wav'
        retention.policy(db, oid, create=True).recordings_days = 1
        db.commit()
        with patch.object(store, 'delete', side_effect=OSError('offline')) as delete:
            assert retention.purge_org(st, db, oid, now=NOW)['files_pending'] == 1
            assert delete.called
        assert db.query(m.PendingRecordingDelete).count() == 1
    with patch('hotato.cloud.monitoring.monitor_state', return_value=app.state), \
            patch.object(store, 'delete', side_effect=OSError('still offline')):
        assert retention.main([]) == 3
        assert 'files_pending=1' in capsys.readouterr().out
    with app.state.sessions() as db:
        assert retention.purge_org(st, db, oid, now=NOW + dt.timedelta(days=1))['files'] == 1
        assert db.query(m.PendingRecordingDelete).count() == 0
        assert not store.objects


@pytest.mark.parametrize("legacy", [False, True])
def test_first_measurement(tmp_path, legacy):
    app = make_app(tmp_path)
    user = owner(app)
    pid = user.pid
    st = app.state.settings
    wav = Path(hotato.__file__).parent / 'data/audio/01-hard-interruption.example.wav'
    with app.state.sessions() as db:
        project = db.get(m.Project, pid)
        item = m.TestSetItem(
            project_id=pid, contract_id='working', name='test', source_kind='call',
            source_pk='1', source_label='source', incident_type='barge-in',
            onset_s=2.4, expect='yield', bundle_path='working.hotato', created_by='1',
        )
        db.add(item)
        db.commit()
        testset.manifest(db, st, project)
        testset.run(st, db, project)
        db.commit()
        assert testset.first_results(db, pid) == {}
        contract.create_contract(stereo=str(wav), onset_sec=2.4, expect='yield',
                                 contract_id='working', out_dir=st.artifact_dir)
        path = Path(st.artifact_dir) / item.bundle_path
        assert contract.verify_contracts(str(path))['results'][0]['passed']
        recovered = testset.manifest(db, st, project)['contracts'][0]
        assert recovered['has_bundle']
        assert recovered['set'] == 'expected-pass'
        if legacy:
            # An old database has only the run history, not a stored kind.
            db.delete(db.get(testset.TestSetKind, item.id))
            db.commit()
            attempts = [{'scorable': True, 'passed': passed} for passed in (False, True)]
            with patch.object(contract, 'verify_contracts',
                              side_effect=[{'results': [a]} for a in attempts]):
                testset.run(st, db, project, repeats=2)
            db.query(testset.TestSetKind).delete()
        else:
            db.get(testset.TestSetKind, item.id).kind = 'known-failing'
        db.commit()
        page = f'/p/{pid}/testset'
        url = f'{page}/{item.id}/recheck'
    assert url in user.get(page).text
    with patch.object(contract, 'verify_contracts', return_value={'results': [
            {'scorable': True, 'passed': True, 'verdict_eligible': False}]}):
        assert user.post(url, form_page=page).status_code == 303
    with app.state.sessions() as db:
        assert list(testset.first_results(db, pid).values()) == [False]
    assert user.post(url, form_page=page).status_code == 303
    with app.state.sessions() as db:
        assert list(testset.first_results(db, pid).values()) == [True]


def test_outbox_full(tmp_path):
    app = make_app(tmp_path)
    add_report(app, owner(app).pid)
    with patch.object(reports.emailauth, 'open', create=True,
                      side_effect=OSError(errno.ENOSPC, 'disk full')):
        for n in range(4):
            reports.run_due(app.state, NOW + dt.timedelta(minutes=n * 60))
    assert reports.run_due(app.state, NOW + dt.timedelta(hours=4))['sent'] == 0
    dv, = deliveries(app)
    assert dv.attempts == 4
    assert dv.status == 'failed' and dv.last_error, (dv.status, dv.attempts, dv.last_error)


def test_exhausted_batch_does_not_block_new_mail(tmp_path):
    app = make_app(tmp_path)
    pid = owner(app).pid
    rid = add_report(app, pid)
    with app.state.sessions() as db:
        for days in range(1, 51):
            end = NOW - dt.timedelta(days=days)
            db.add(reports.ReportDelivery(
                report_id=rid, project_id=pid, period_end=end,
                period_start=end - dt.timedelta(days=1), next_attempt_at=end,
                status='pending', attempts=reports.MAX_ATTEMPTS,
            ))
        db.commit()
    result = reports.run_due(app.state, NOW)
    assert result['queued'] == 1
    assert result['sent'] == 1, result
    assert result['failed'] == 50
    assert all(d.status != 'pending' for d in deliveries(app))


def test_missing_zone_database(tmp_path, caplog):
    app = make_app(tmp_path)
    user = owner(app)
    pid = user.pid
    add_report(app, pid)
    rid = add_report(app, pid, tz="Europe/London")
    with patch.object(reports, 'ZoneInfo', side_effect=reports.ZoneInfoNotFoundError):
        assert reports.run_due(app.state, NOW)['sent'] == 1
        assert user.get(f'/p/{pid}/reports/{rid}/preview').status_code == 400
        assert 'Time zone unavailable' in user.get(f'/p/{pid}/reports').text
    assert 'Europe/London' in caplog.text


def test_existing_database_gets_retry_table(tmp_path):
    app = make_app(tmp_path)
    pid = owner(app).pid
    engine = app.state.engine
    table = m.PendingRecordingDelete.__table__
    table.drop(engine)
    m.ensure_schema(engine)
    assert inspect(engine).has_table(table.name)
    assert m.ensure_schema(engine) == []
    with app.state.sessions() as db:
        assert db.get(m.Project, pid) is not None


def test_report_history_survives_loss_of_zone_data(tmp_path):
    app = make_app(tmp_path)
    user = owner(app)
    rid = add_report(app, user.pid, tz='Europe/London')
    # Seed history without requiring a system time-zone database on the test host.
    with patch.object(reports, 'ZoneInfo', return_value=dt.timezone.utc):
        assert reports.run_due(app.state, NOW)['sent'] == 1
    page = f'/p/{user.pid}/reports'
    with patch.object(reports, 'ZoneInfo', side_effect=reports.ZoneInfoNotFoundError):
        response = user.get(page)
        assert response.status_code == 200
        assert 'Time zone unavailable: Europe/London' in response.text
        assert '09:00 UTC' in response.text
        window = 'start=2026-12-15T09:00:00&end=2026-12-16T09:00:00'
        assert user.get(f'{page}/{rid}/calls?{window}').status_code == 400
        assert user.post(f'{page}/{rid}/send', form_page=page).status_code == 400
        assert user.post(f'{page}/{rid}/pause', form_page=page).status_code == 303
        assert user.post(f'{page}/{rid}/pause', form_page=page).status_code == 400
    assert len(outbox(tmp_path)) == 1


def test_expired_final_claim_only(tmp_path):
    app = make_app(tmp_path)
    rid = add_report(app, owner(app).pid)
    with app.state.sessions() as db:
        assert reports.queue_due(db, NOW) == 1
        row = db.query(reports.ReportDelivery).one()
        row.attempts = reports.MAX_ATTEMPTS - 1
        db.commit()
        assert reports._claim(db, row.id, NOW)
    assert reports.run_due(app.state, NOW)['failed'] == 0
    assert deliveries(app, rid)[0].status == 'pending'
    late = NOW + dt.timedelta(minutes=reports.CLAIM_MINUTES)
    assert reports.run_due(app.state, late)['failed'] == 1
    assert reports.run_due(app.state, late)['failed'] == 0
    assert deliveries(app, rid)[0].status == 'failed'
    assert not outbox(tmp_path)


def test_delivery_recovers_after_one_exception(tmp_path):
    app = make_app(tmp_path)
    rid = add_report(app, owner(app).pid)
    with patch.object(reports.emailauth, 'send', side_effect=OSError('temporarily unavailable')):
        reports.run_due(app.state, NOW)
    row, = deliveries(app, rid)
    assert row.next_attempt_at == NOW + dt.timedelta(minutes=5)
    assert row.status == 'pending' and row.last_error
    assert reports.run_due(app.state, row.next_attempt_at)['sent'] == 1
    row, = deliveries(app, rid)
    assert row.attempts == 2 and row.status == 'sent' and row.last_error is None
    assert len(outbox(tmp_path)) == 1


def test_local_delete_survives_restart_and_rechecks_references(tmp_path):
    st = Settings.from_env(secret=SECRET, database_url=f"sqlite:///{tmp_path / 'db'}",
                           allow_signup=True, verify_email=False, artifact_dir=str(tmp_path))
    app = create_app(st)
    pid = owner(app).pid
    old = NOW - dt.timedelta(days=10)
    paths = {add_call(app, pid, name, old): name for name in ('old.wav', 'shared.wav')}
    for name in paths.values():
        (tmp_path / name).write_bytes(b'audio')
    with app.state.sessions() as db:
        oid = db.get(m.Project, pid).org_id
        for pk, name in paths.items():
            db.get(m.Call, pk).audio_path = name
        retention.policy(db, oid, create=True).calls_days = 1
        db.commit()

        def abort_insert(*args):
            raise RuntimeError('queue insert failed')

        event.listen(m.PendingRecordingDelete, 'before_insert', abort_insert)
        try:
            with pytest.raises(RuntimeError, match='queue insert failed'):
                retention.purge_org(st, db, oid, now=NOW)
        finally:
            event.remove(m.PendingRecordingDelete, 'before_insert', abort_insert)
        db.rollback()
        assert all(db.get(m.Call, pk).audio_path == name for pk, name in paths.items())
        with patch.object(retention.os, 'remove', side_effect=PermissionError('busy')):
            assert retention.purge_org(st, db, oid, now=NOW)['files_pending'] == 2
        assert all(db.get(m.Call, pk) is None for pk in paths)
    app.state.engine.dispose()
    app = create_app(st)
    sessions = app.state.sessions
    new = add_call(app, pid, 'new', NOW)
    with sessions() as db:
        db.get(m.Call, new).audio_path = 'shared.wav'
        db.delete(retention.policy(db, oid))
        db.commit()
    retention.purge(st, sessions, now=NOW, dry=True)
    assert (tmp_path / 'old.wav').exists()
    assert retention.purge(st, sessions, now=NOW)[oid]['files'] == 1
    assert not (tmp_path / 'old.wav').exists()
    assert (tmp_path / 'shared.wav').exists()
    app.state.engine.dispose()


def test_legacy_interrupted_manual_delivery_without_retry_date(tmp_path):
    app = make_app(tmp_path)
    pid = owner(app).pid
    rid = add_report(app, pid)
    with app.state.sessions() as db:
        db.add(reports.ReportDelivery(
            report_id=rid, project_id=pid, kind='manual', period_end=NOW,
            period_start=NOW - dt.timedelta(days=1), next_attempt_at=None,
            created_at=NOW - dt.timedelta(days=1), status='pending', attempts=1,
        ))
        db.commit()
    result = reports.run_due(app.state, NOW)
    assert result['failed'] == 1
    assert result['sent'] == 1
    assert len(outbox(tmp_path)) == 1


def test_manual_send_exception_finishes_without_scheduling_a_retry(tmp_path):
    app = make_app(tmp_path)
    user = owner(app)
    rid = add_report(app, user.pid)
    page = f'/p/{user.pid}/reports'
    with patch.object(reports.emailauth, 'send', side_effect=OSError('mail offline')):
        response = user.post(f'{page}/{rid}/send', form_page=page)
    assert response.status_code == 303
    assert 'notice=failed' in response.headers['location']
    row, = deliveries(app, rid)
    assert row.status == 'failed' and row.last_error and row.attempts == 1
    assert row.next_attempt_at is None
