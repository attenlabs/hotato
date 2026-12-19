"""Request budgets, without sockets, clocks or a live worker."""
import datetime as dt
from dataclasses import replace
from types import SimpleNamespace as NS

import pytest

pytest.importorskip('fastapi')
pytest.importorskip('sqlalchemy')
from fastapi import HTTPException, Request
from sqlalchemy import event

from hotato.cloud import api, bounds, callview, dashboards, jobs, web
from hotato.cloud import db as m
from hotato.cloud.config import ConfigError, Settings


def settings(**kw):
    return Settings.from_env(secret='a' * 32, database_url='sqlite://', **kw)


@pytest.fixture
def data():
    st = settings(max_active_runs=1, max_active_webhooks=1, max_scenarios=2,
                  max_issues_per_hour=1, max_scan_rows=2, max_export_rows=2)
    engine = m.engine_for(st)
    m.ensure_schema(engine)
    with m.make_session_factory(engine)() as db:
        org = m.Org(name='org')
        db.add(org)
        db.flush()
        p = m.Project(org_id=org.id, name='Project')
        db.add(p)
        db.commit()
        yield db, NS(project=p, org=org), NS(app=NS(state=NS(settings=st)))
    engine.dispose()


def test_settings(monkeypatch):
    monkeypatch.setenv('HOTATO_CLOUD_MAX_SCAN_ROWS', '23')
    assert settings().max_scan_rows == 23
    monkeypatch.setenv('HOTATO_CLOUD_MAX_SCAN_ROWS', '0')
    with pytest.raises(ConfigError):
        settings()


def sync(coro):
    # The fake ASGI transport has no suspension points, not even a socketpair.
    with pytest.raises(StopIteration) as stop:
        coro.send(None)
    return stop.value.value


@pytest.mark.parametrize('size', [4, 5])
def test_body_bytes(size):
    chunks = iter([b'ab', b'x' * (size-2), b'never'])
    async def receive():
        chunk = next(chunks)
        return dict(type='http.request', body=chunk, more_body=chunk == b'ab')
    scope = dict(type='http', method='POST', path='/p/p/ingest/vapi', headers=[],
                 app=NS(state=NS(settings=settings(max_body_bytes=4))))
    if size == 4:
        assert sync(api.read_limited(Request(scope, receive))) == b'abxx'
    else:
        r = sync(web.ingest_webhook('p', 'vapi', Request(scope, receive), None))
        assert r.status_code == 413 and b'4 bytes' in r.body
    assert next(chunks) == b'never'


def test_form_and_query_guard():
    scope = dict(type='http', method='POST', path='/signup', headers=[],
                 app=NS(state=NS(settings=settings(max_body_bytes=3, max_query_bytes=2))))
    seen = []
    async def consume(scope, receive, send):
        for _ in range(2):
            seen.append((await receive())['body'])
    async def receive():
        return {'body': b'xx'}
    async def send(msg):
        seen.append(msg.get('status'))
    app = bounds.RequestLimits(consume)
    with pytest.raises(HTTPException) as err:
        sync(app(dict(scope, query_string=b'aa'), receive, send))
    assert err.value.status_code == 413 and seen == [b'xx']
    sync(app(dict(scope, query_string=b'aaa'), receive, send))
    assert seen[1] == 414


def add_calls(db, ctx, n):
    now = m.utcnow()
    for i in range(n):
        db.add(m.Call(project_id=ctx.project.id, call_id=m.new_id(), stack='upload',
                      ts=now, scored_at=now, incidents=[], alerts_fired=[]))
    db.commit()


def test_csv_and_scan(data, monkeypatch):
    db, ctx, req = data
    pid = ctx.project.id
    add_calls(db, ctx, 2)
    monkeypatch.setattr(web, '_agent_names', lambda *a: ({}, []))
    assert web.calls_csv(req, web.call_filters(), ctx, db).headers['x-rows'] == '2'
    now = m.utcnow()
    span = (now-dt.timedelta(days=1), now+dt.timedelta(days=1))
    assert dashboards.Scan(db, pid, *span, limit=2).n_read == 2
    add_calls(db, ctx, 12)
    loaded = []
    event.listen(db, 'loaded_as_persistent', lambda _, x: loaded.append(x.id))
    with pytest.raises(HTTPException, match='narrow'):
        web.calls_csv(req, web.call_filters(), ctx, db)
    assert not loaded
    with pytest.raises(HTTPException, match='CSV'):
        list(callview.csv_batches(db, pid, {}, None, 2, batch=1))
    assert len(loaded) == 3
    with pytest.raises(HTTPException, match='dashboard'):
        dashboards.Scan(db, pid, *span, limit=2)


def test_job_and_scenario_room(data):
    db, ctx, req = data
    st = req.app.state.settings
    bounds.scenario_room(req, db, ctx, 2)
    with pytest.raises(HTTPException, match='scenarios'):
        bounds.scenario_room(req, db, ctx, 3)
    bounds.active_room(st, db, ctx.org.id, webhook=True)
    job = jobs.enqueue_webhook(db, ctx.project.id, 'vapi', {'id': 'a'})
    with pytest.raises(HTTPException, match='webhooks'):
        bounds.active_room(st, db, ctx.org.id, webhook=True)
    assert len(db.query(m.Job).all()) == 1
    job.status = 'done'
    db.commit()
    bounds.active_room(st, db, ctx.org.id, webhook=True)
    bounds.active_room(st, db, ctx.org.id)
    now = m.utcnow()
    tr = m.TestRun(project_id=ctx.project.id, run_id='test', started_at=now, finished_at=now,
                   agent_stack='', agent_id='', judge_provider='', judge_model='', n_cases=0,
                   pass_rate=0, n_pass_all=0)
    db.add(tr)
    db.flush()
    db.add(m.SimRun(test_run_pk=tr.id, project_id=ctx.project.id, target={}, config={}, created_by='u'))
    db.commit()
    with pytest.raises(HTTPException, match='test runs'):
        bounds.active_room(st, db, ctx.org.id)


@pytest.mark.parametrize('invite', [True, False])
def test_issue_room(data, invite):
    db, ctx, req = data
    bounds.issue_room(req, db, ctx, invite=invite)
    if invite:
        db.add(m.Invite(org_id=ctx.org.id, token_hash='a', role='member', created_by='u',
                        expires_at=m.utcnow()))
    else:
        web._new_token(req, db, ctx, 'token', ['read'], None, 'u')
    db.commit()
    with pytest.raises(HTTPException) as exc:
        bounds.issue_room(req, db, ctx, invite=invite)
    assert exc.value.status_code == 429
    bounds.issue_room(req, db, ctx, invite=not invite)


def test_workspace_zip(data):
    import zipfile

    from hotato.cloud import export
    db, ctx, req = data
    st = req.app.state.settings
    add_calls(db, ctx, 2)
    for fmt in ('csv', 'jsonl'):
        fh, counts = export.build(db, st, ctx.org, fmt=fmt)
        with fh, zipfile.ZipFile(fh) as z:
            assert counts[ctx.project.id]['calls'] == 2
            size = sum(x.file_size for x in z.infolist())
        with pytest.raises(HTTPException, match='byte'):
            export.build(db, replace(st, max_export_bytes=size-1), ctx.org, fmt=fmt)
    add_calls(db, ctx, 10)
    loaded = []
    event.listen(db, 'loaded_as_persistent', lambda _, x: loaded.append(x.id) if isinstance(x, m.Call) else None)
    with pytest.raises(HTTPException, match='row'):
        export.build(db, st, ctx.org)
    assert len(loaded) == 3


def test_bundle_budget(tmp_path, monkeypatch):
    from hotato.cloud import testset
    monkeypatch.setattr(testset, 'bundle_dir', lambda *_: str(tmp_path))
    (tmp_path / 'one').write_bytes(b'abc')
    st = settings(max_export_bytes=3)
    assert testset.bundle_zip(st, None).startswith(b'PK')
    (tmp_path / 'two').write_bytes(b'x')
    with pytest.raises(HTTPException, match='byte'):
        testset.bundle_zip(st, None)


def test_decode(tmp_path, monkeypatch):
    from pathlib import Path

    from hotato.cloud import upload
    decoder = upload.Decoder(settings(max_decode_seconds=5, max_decoded_bytes=6))
    src = tmp_path / 'recording.wav'
    src.write_bytes(b'ID3')
    def run(args, timeout, **kw):
        assert args[-3:-1] == ['-fs', '6'] and 0 < timeout <= 5
        if not output:
            raise upload.subprocess.TimeoutExpired(args, timeout)
        Path(args[-1]).write_bytes(output)
        return NS(returncode=0)
    monkeypatch.setattr(upload.subprocess, 'run', run)
    output = b'12345'
    assert Path(decoder.wav(str(src))).read_bytes() == output
    output = b'123456'
    with pytest.raises(HTTPException, match='6 bytes'):
        decoder.wav(str(src))
    output = b''
    with pytest.raises(HTTPException, match='time limit'):
        decoder.wav(str(src))


def test_login_cleanup_and_threshold(data):
    from hotato.cloud import deps
    db, ctx, req = data
    db.add_all([m.LoginAttempt(key='old', at=m.utcnow()-dt.timedelta(days=3)) for _ in range(110)])
    db.commit()
    deps.note_attempt(db, 'ip')
    assert db.query(m.LoginAttempt).filter_by(key='old').count() == 10
    assert not deps.throttled(db, 'ip', 2, 15)
    deps.note_attempt(db, 'ip')
    assert deps.throttled(db, 'ip', 2, 15)


def test_middleware_installed():
    from hotato.cloud.app import create_app
    app = create_app(settings())
    assert app.build_middleware_stack()
    assert getattr(app.state, 'rate_limit', None) is None  # off by default
    app.state.engine.dispose()
    app = create_app(settings(rate_limit_per_min=240))
    assert app.build_middleware_stack()
    assert app.state.rate_limit.burst == 240
    app.state.engine.dispose()


def test_scenario_export(data):
    db, ctx, req = data
    for n in range(3):
        db.add(m.Scenario(project_id=ctx.project.id, name=str(n), persona='a', goal='b'))
        db.commit()
        if n < 2:
            assert web.scenarios_export(req, '', ctx, db).body.startswith(b'PK')
    loaded = []
    event.listen(db, 'loaded_as_persistent', lambda _, x: loaded.append(x))
    with pytest.raises(HTTPException, match='scenarios'):
        web.scenarios_export(req, '', ctx, db)
    assert not loaded


def test_zip_files_share_actual_byte_budget(data, tmp_path, monkeypatch):
    import io
    import zipfile

    from hotato.cloud import export, testset
    db, ctx, req = data
    st = req.app.state.settings = replace(req.app.state.settings, artifact_dir=str(tmp_path))
    path = tmp_path / 'pin.hotato'
    path.mkdir()
    (path / 'contract.json').write_bytes(b'{}')
    (path / 'audio.wav').write_bytes(b'a' * 65537)
    item = m.TestSetItem(project_id=ctx.project.id, contract_id='pin', name='pin', source_kind='call',
                         source_pk='call', source_label='sample', incident_type='barge-in', onset_s=2,
                         expect='yield', bundle_path=path.name, created_by='u')
    db.add(item)
    db.flush()
    db.add(testset.TestSetKind(item_id=item.id, project_id=ctx.project.id, contract_id='pin',
                               kind=testset.EXPECTED_PASS))
    db.commit()
    with zipfile.ZipFile(io.BytesIO(testset.ci_zip(db, st, ctx.project))) as ci:
        assert ci.read('contracts/pin.hotato/contract.json') == b'{}'
        n = sum(x.file_size for x in ci.infolist())
    with pytest.raises(HTTPException, match='byte'):
        testset.ci_zip(db, replace(st, max_export_bytes=n-1), ctx.project)
    with pytest.raises(HTTPException, match='file limit'):
        testset.bundle_zip(replace(st, max_export_rows=1), item)
    fh, counts = export.build(db, st, ctx.org)
    with fh, zipfile.ZipFile(fh) as outer:
        assert counts[ctx.project.id]['contracts'] == 1
        inner = next(x for x in outer.namelist() if x.endswith('pin.hotato.zip'))
        with zipfile.ZipFile(io.BytesIO(outer.read(inner))) as zf:
            assert zf.read('pin.hotato/audio.wav') == b'a' * 65537
    with pytest.raises(HTTPException, match='byte'):
        export.build(db, replace(st, max_export_bytes=65539), ctx.org)
    monkeypatch.setattr(export, 'SPOOL_BYTES', 32)
    response = web.testset_bundle(item.id, req, ctx, db)
    assert response.file._rolled
    chunks = list(export.stream(response.file))
    assert response.file.closed and max(map(len, chunks)) <= export.READ_CHUNK
    assert zipfile.ZipFile(io.BytesIO(b''.join(chunks))).read('pin.hotato/contract.json') == b'{}'


def test_zip_stops_at_first_oversized_recording(data, tmp_path, monkeypatch):
    from hotato.cloud import export
    db, ctx, req = data
    add_calls(db, ctx, 2)
    db.query(m.Call).update({'audio_path': 'rec.wav'})
    db.commit()
    opened, reads, spools = [], [], []
    rec = tmp_path / 'rec.wav'
    rec.write_bytes(b'x' * 200000)
    def fetch(settings, rel):
        opened.append(rel)
        return str(rec)
    def counted(path, mode):
        fh = open(path, mode)
        read = fh.read
        def count(n):
            reads.append(n)
            return read(n)
        fh.read = count
        return fh
    create = export.tempfile.SpooledTemporaryFile
    def capture(**kw):
        spools.append(create(**kw))
        return spools[-1]
    monkeypatch.setattr(export.simrun, 'audio_file', fetch)
    monkeypatch.setattr(bounds, 'open', counted, raising=False)
    monkeypatch.setattr(export.tempfile, 'SpooledTemporaryFile', capture)
    with pytest.raises(HTTPException, match='byte') as exc:
        export.build(db, replace(req.app.state.settings, max_export_bytes=70000), ctx.org, audio=True)
    assert exc.value.status_code == 413
    assert opened == ['rec.wav'] and sum(reads) <= 70001 and max(reads) <= 65536
    assert spools[0].closed


def test_real_ffmpeg_roundtrip_and_truncation(tmp_path):
    import subprocess
    import wave
    from pathlib import Path

    from hotato.cloud import upload

    try:
        probe = subprocess.run(['ffmpeg', '-version'], capture_output=True, text=True,
                               errors='replace', timeout=10)
    except (OSError, subprocess.TimeoutExpired) as exc:
        pytest.skip(f'Cannot run ffmpeg -version: {exc}')
    if probe.returncode:
        reason = (probe.stderr or probe.stdout).strip()[:300]
        pytest.skip(f'ffmpeg -version exited with {probe.returncode}: {reason}')

    src = Path(__file__).resolve().parents[1] / 'src/hotato/data/audio/01-hard-interruption.example.wav'
    encoded = tmp_path / 'test.flac'
    subprocess.run(['ffmpeg', '-nostdin', '-loglevel', 'error', '-filter_threads', '1', '-i',
                    str(src), '-threads', '1', str(encoded)], check=True, timeout=10)
    decoded = upload.Decoder(settings()).prepare(str(encoded))
    with wave.open(str(src), 'rb') as a, wave.open(decoded, 'rb') as b:
        assert a.getparams() == b.getparams()
        assert a.readframes(a.getnframes()) == b.readframes(b.getnframes())
    with pytest.raises(HTTPException) as exc:
        upload.Decoder(settings(max_decoded_bytes=8192)).prepare(str(encoded))
    assert exc.value.status_code == 413
    assert Path(decoded).stat().st_size < src.stat().st_size


def test_upload_audio_budget_and_cleanup(data, monkeypatch):
    import io
    import os
    import wave

    from hotato.cloud import upload
    db, ctx, req = data
    req.app.state.settings = replace(req.app.state.settings, max_upload_audio_seconds=1)
    def recording(value):
        buf = io.BytesIO()
        with wave.open(buf, 'wb') as f:
            f.setparams((1, 2, 8000, 0, 'NONE', 'not compressed'))
            f.writeframes(bytes([value]) * 16000)
        buf.seek(0)
        return NS(file=buf, filename='test.wav')
    paths = []
    def score(state, db, project, path, *args):
        paths.append(path)
        assert os.path.getsize(path) == 16044
        return {'status': 'scored'}
    monkeypatch.setattr(upload, '_score', score)
    req.app.state.sessions = m.make_session_factory(db.get_bind())
    with pytest.raises(HTTPException, match='duration') as exc:
        web.upload_recordings(req, [recording(1), recording(2)], ctx, None, db)
    assert exc.value.status_code == 413 and len(paths) == 1
    assert not os.path.exists(os.path.dirname(paths[0]))
    from hotato.cloud import monitoring
    with monitoring.project_run_lock(req.app.state, ctx.project.id):
        with pytest.raises(HTTPException, match='another recording') as err:
            web.upload_recordings(req, [recording(1)], ctx, None, db)
        assert err.value.status_code == 409
    assert len(paths) == 1


@pytest.mark.parametrize('method,path', [('POST', '/p/p/upload'), ('GET', '/p/p/calls/export.csv'),
                                         ('GET', '/orgs/o/export'), ('GET', '/p/p/scenarios/export.zip')])
def test_upload_slots_before_body(method, path):
    scope = dict(type='http', method=method, path=path, headers=[],
                 app=NS(state=NS(settings=settings())))
    statuses = []
    async def send(msg):
        if 'status' in msg:
            statuses.append(msg['status'])
    async def consume(scope, receive, send):
        statuses.append(200)
        await app(scope, receive, send)
    app = bounds.RequestLimits(consume, max_uploads=1, max_exports=1)
    for _ in range(2):
        sync(app(scope, None, send))
    assert statuses == [200, 429, 200, 429]


def test_personal_and_audit_exports(data, monkeypatch):
    import json

    from hotato.cloud import access, account, audit, export
    db, ctx, req = data
    u = m.User(email='member@example.org', pw_hash='!')
    db.add(u)
    db.flush()
    db.add(m.Membership(org_id=ctx.org.id, user_id=u.id, role='owner'))
    db.commit()
    audit.append(db, ctx.org.id, 'first', actor_id=u.id)
    response = account.account_export(req, u, db)
    body = json.loads(b''.join(export.stream(response.file)))
    assert body['memberships'][0]['org_name'] == 'org'
    assert body['audit_entries'][0]['action'] == 'first'
    assert 'sessions' in body and 'pw_hash' not in body['account']
    audit.append(db, ctx.org.id, 'second', actor_id=u.id)
    assert audit.verify(db, ctx.org.id, limit=2) == (True, 2, '')
    with pytest.raises(HTTPException, match='row'):
        account.account_export(req, u, db)
    monkeypatch.setattr(access, 'audit_reader', lambda *a: None)
    response = access.audit_api_ndjson(ctx.org.id, req, db=db)
    assert len(b''.join(export.stream(response.file)).splitlines()) == 2
    audit.append(db, ctx.org.id, 'third', actor_id=u.id)
    with pytest.raises(HTTPException, match='row'):
        access.audit_api_ndjson(ctx.org.id, req, db=db)
    with pytest.raises(HTTPException, match='scan'):
        audit.verify(db, ctx.org.id, limit=2)
    response = access.audit_api_ndjson(ctx.org.id, req, action='third', db=db)
    assert json.loads(b''.join(export.stream(response.file)))['action'] == 'third'
    req.app.state.settings = replace(req.app.state.settings, max_export_bytes=8, max_export_rows=4)
    with pytest.raises(HTTPException, match='byte'):
        account.account_export(req, u, db)
    with pytest.raises(HTTPException, match='byte'):
        access.audit_api_ndjson(ctx.org.id, req, db=db)
    req.app.state.settings = settings()
    org = m.Org(name='Other')
    db.add(org)
    db.flush()
    db.add(m.Membership(org_id=org.id, user_id=u.id, role='member'))
    db.commit()
    audit.append(db, org.id, 'outside', actor_id=u.id)
    response = access.member_export(ctx.org.id, u.id, req, u, db)
    doc = json.loads(b''.join(export.stream(response.file)))
    assert len(doc['memberships']) == 1 and 'sessions' not in doc
    assert [e['action'] for e in doc['audit_entries']] == ['first', 'second', 'third']


def test_scim_token_rate(data, monkeypatch):
    from hotato.cloud import access, enterprise
    db, ctx, req = data
    monkeypatch.setattr(enterprise, 'owner_change', lambda *a: ctx.org)
    monkeypatch.setattr(enterprise, '_page', lambda *a, **kw: kw)
    user = NS(id='owner')
    assert access.scim_token_create(ctx.org.id, req, user, db)['new_scim_token']
    with pytest.raises(HTTPException) as exc:
        access.scim_token_create(ctx.org.id, req, user, db)
    assert exc.value.status_code == 429 and db.query(m.ScimToken).count() == 1


def test_repeat_admission_and_comparison(data, monkeypatch):
    from hotato.cloud import repeats
    db, ctx, req = data
    st = req.app.state.settings = replace(req.app.state.settings, max_case_repeats=2)
    now = m.utcnow()
    runs = []
    for name in ('first', 'next'):
        run = m.TestRun(project_id=ctx.project.id, run_id=name, started_at=now, finished_at=now,
                        agent_stack='vapi', agent_id='', judge_provider='', judge_model='', n_cases=1,
                        pass_rate=0, n_pass_all=0)
        db.add(run)
        db.flush()
        runs.append(run.id)
        db.add(m.TestCaseRow(project_id=ctx.project.id, test_run_pk=run.id, case_id='case',
                             name='case', persona='', goal='', repeats=2, passed=1, pass_rate=0.5,
                             pass_all=False, criteria=['ok'], runs=[]))
    db.commit()
    monkeypatch.setattr(repeats, '_base', lambda *a, **kw: kw)
    monkeypatch.setattr(repeats, 'render', lambda *a, **kw: kw)
    assert repeats.compare_page(req, *runs, ctx, None, db)['result']
    for counts in [[(3, 0, 1)], [(1, 3, 0)], [(1, 0, 3)], [(1, 1, 0), (2, 1, 0)]]:
        with pytest.raises(HTTPException) as exc:
            bounds.check_repeats(st, counts)
        assert exc.value.status_code == 413
    req.app.state.settings = replace(st, max_scan_rows=1)
    loaded = []
    event.listen(db, 'loaded_as_persistent', lambda _, x: loaded.append(x) if isinstance(x, m.TestCaseRow) else None)
    with pytest.raises(HTTPException, match='cases to compare'):
        repeats.compare_page(req, *runs, ctx, None, db)
    assert loaded == []
    db.query(m.TestCaseRow).update({'repeats': 3})
    db.commit()
    with pytest.raises(HTTPException, match='per case'):
        repeats.tests_of_run(db, run, settings=st)


def test_missing_pass_count_does_not_bypass_repeat_limits():
    from unittest.mock import Mock

    from hotato.cloud import repeats

    st = settings(max_case_repeats=2)
    case = NS(id='c', case_id='t', name='case', repeats=2, runs=[])
    run = NS(id='r', agent_stack='testset')
    db = Mock()
    db.scalars.side_effect = [[case], []]
    result, = repeats.tests_of_run(db, run, settings=st)
    assert result.tally.unscored == 2
    for case.repeats, case.runs in [(3, []), (1, [{}, {}, {}])]:
        db.scalars.side_effect = [[case]]  # refused before the simulation query
        with pytest.raises(HTTPException, match='per case') as err:
            repeats.tests_of_run(db, run, settings=st)
        assert err.value.status_code == 413
