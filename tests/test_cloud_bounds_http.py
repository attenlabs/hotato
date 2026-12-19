# ruff: noqa: F811  (fixtures imported from test_cloud_calls_export are used by name)
"""HTTP integration checks for hosts where TestClient can run an event loop."""
from dataclasses import replace

import pytest

pytest.importorskip('fastapi')
pytest.importorskip('sqlalchemy')
pytest.importorskip('httpx')
from fastapi.testclient import TestClient

from tests.test_cloud_calls_export import alice, app, seeded  # noqa: F401


def test_wire_limits(app):
    c = TestClient(app)
    app.state.settings = replace(app.state.settings, max_query_bytes=3, max_body_bytes=8)
    assert c.get('/login?x=y').status_code == 200
    assert c.get('/login?x=yy').status_code == 414
    assert c.post('/signup', data={'email': 'long@example.com'}).status_code == 413
    r = c.post('/p/123/ingest/vapi', content=iter([b'1234', b'56789']))
    assert r.status_code == 413 and '8 bytes' in r.text
    assert c.post('/p/123/scenarios/import', files={'cases_file': ('a.yaml', b'a' * 20)}).status_code == 413


@pytest.fixture()
def limited_app(tmp_path):
    from hotato.cloud import jobs
    from hotato.cloud.app import create_app
    from hotato.cloud.config import Settings
    from tests.test_cloud_calls_export import SECRET
    app = create_app(Settings.from_env(secret=SECRET, database_url="sqlite://", allow_signup=True,
                                       artifact_dir=str(tmp_path / "art"), rate_limit_per_min=240),
                     job_runner=jobs.InlineJobRunner())
    yield app
    app.state.engine.dispose()


def test_default_does_not_throttle_users_behind_one_proxy(app):
    # Off by default, as before: an operator behind a reverse proxy who has not
    # set TRUST_PROXY or PROXY_SECRET must not put every user in one bucket.
    c = TestClient(app)
    codes = {c.get('/login', headers={'X-Forwarded-For': f'198.51.100.{n % 250}'}).status_code
             for n in range(300)}
    assert 429 not in codes


def test_chunked_form_is_limited_and_charged(limited_app):
    app = limited_app
    # No Content-Length: the form parser encounters the limit while reading.
    app.state.settings = replace(app.state.settings, max_body_bytes=8)
    app.state.rate_limit.burst = 1
    app.state.rate_limit.clock = lambda: 0
    c = TestClient(app)
    r = c.post('/signup', content=iter([b'email=', b'abc']),
               headers={'Content-Type': 'application/x-www-form-urlencoded'})
    assert r.status_code == 413 and '8 bytes' in r.text
    r = c.get('/login', headers={'Accept': 'application/json'})
    assert r.status_code == 429 and r.json()['error'] == 'rate_limited'
    assert int(r.headers['retry-after']) >= 1
    assert r.headers['x-request-id'] and r.headers['x-frame-options'] == 'DENY'


def test_project_limits(app, seeded):
    p = f'/p/{seeded.pid}'
    app.state.settings = replace(app.state.settings, max_export_rows=2, max_issues_per_hour=1)
    csv = p + '/calls/export.csv'
    r = seeded.c.get(csv, params={'agent': 'agent-a'})
    assert r.status_code == 200 and r.headers['x-rows'] == '2'
    assert seeded.c.get(csv).status_code == 413
    app.state.settings = replace(app.state.settings, max_scan_rows=2)
    assert seeded.c.get(p + '/calls?q=clean').status_code == 413
    form = p + '/settings'
    assert seeded.post(form + '/tokens', {'name': 'again'}, form_page=form).status_code == 429
    for code in (200, 429):
        r = seeded.post(form + '/invites', {'email': 'guest@example.com'}, form_page=form)
        assert r.status_code == code


def test_zip_and_account_limits(app, seeded):
    import io
    import zipfile

    from hotato.cloud import db as m
    with app.state.sessions() as db:
        org = db.get(m.Project, seeded.pid).org_id
    url = f'/orgs/{org}/export'
    r = seeded.c.get(url)
    assert r.status_code == 200 and 'manifest.json' in zipfile.ZipFile(io.BytesIO(r.content)).namelist()
    assert seeded.c.get('/account/export.json').status_code == 200
    app.state.settings = replace(app.state.settings, max_export_bytes=10)
    for path in (url, '/account/export.json', f'/orgs/{org}/audit.csv'):
        response = seeded.c.get(path)
        assert response.status_code == 413 and 'limit' in response.text


def test_pushed_repeat_limit(app, alice):
    from tests.test_cloud_app import make_testrun
    url = f'/api/v1/projects/{alice.pid}/testruns'
    headers = {'Authorization': 'Bearer ' + alice.token}
    app.state.settings = replace(app.state.settings, max_case_repeats=2)
    doc = make_testrun()
    assert alice.c.post(url, json=doc, headers=headers).status_code == 201
    doc['cases'][0]['repeats'] = 3
    r = alice.c.post(url, json=doc, headers=headers)
    assert r.status_code == 413 and 'repeats per case' in r.json()['error']
