"""Sign-in control contracts, including checks that need no network or sockets."""

import dataclasses
import logging
import time

import pytest

for _mod in ('fastapi', 'sqlalchemy', 'jinja2', 'argon2', 'cryptography', 'httpx', 'multipart'):
    pytest.importorskip(_mod)

from fastapi import HTTPException, Request, Response  # noqa: E402
from sqlalchemy import select  # noqa: E402

from hotato.cloud import api, deps, emailauth, saml, scim, security, trends, web  # noqa: E402
from hotato.cloud import db as m  # noqa: E402
from hotato.cloud.security import totp_at  # noqa: E402
from tests.test_cloud_app import PW, Browser, auth, make_app  # noqa: E402
from tests.test_cloud_demo import WRITE_METHODS, api_routes  # noqa: E402
from tests.test_cloud_identity import (  # noqa: E402
    enable_mfa,
    invite,
    join,
    login,
    make_token,
    owner,
    scim_setup,
    step,
)


@pytest.fixture
def app():
    return make_app()


def request_for(app, *, origin=None, session=None):
    headers = [(b'host', b'app.test')]
    if origin is not None:
        headers.append((b'origin', origin.encode()))
    if session:
        sealed = app.state.vault.encrypt(session)
        headers.append((b'cookie', f'{deps.SESSION_COOKIE}={sealed}'.encode()))
    return Request({'type': 'http', 'method': 'POST', 'app': app, 'headers': headers,
                    'path': '/', 'scheme': 'https', 'query_string': b''})


def test_cookie_flags_and_exact_expiry(app, monkeypatch):
    resp = Response()
    deps.set_cookie(request_for(app), resp, deps.SESSION_COOKIE, 'session', max_age=60)
    flags = resp.headers['set-cookie'].lower().split('; ')
    assert {'secure', 'httponly', 'samesite=lax', 'max-age=60'} <= set(flags)
    now = m.utcnow()
    monkeypatch.setattr(m, 'utcnow', lambda: now)
    with app.state.sessions() as db:
        user = m.User(email='test@example.org', pw_hash='!sso')
        db.add(user)
        db.flush()
        db.add(m.Session(user_id=user.id, id_hash=security.sha256_hex('session'), expires_at=now))
        db.commit()
        assert deps.session_row(request_for(app, session='session'), db) is None
        assert db.scalar(select(m.Session)) is None


def test_browser_writes_have_csrf_contract(app):
    # Non-cookie protocols have their own authentication checks.
    protocols = {api.ingest_testrun, api.ingest_events, api.put_transcript, api.post_testset_run,
                 web.ingest_webhook, web.otlp_traces, trends.api_add_deploy, trends.api_delete_deploy}
    checked = set()
    for route in api_routes(app.routes):
        if not route.methods & WRITE_METHODS:
            continue
        calls = {d.call for d in route.dependant.dependencies}
        if (route.endpoint in protocols or scim.scim_ctx in calls
                or route.path == '/sso/saml/{org_id}/acs'):
            assert not calls.intersection({deps.current_user, deps.require_user, deps.project_ctx})
            continue
        assert deps.csrf_guard in calls, route.path
        checked.add(route.path)
    assert {'/logout', '/account/password', '/p/{pid}/settings/tokens'} <= checked


def test_origin_and_token_are_both_checked(app):
    token = app.state.vault.csrf_token('session')
    for origin in ('https://app.test', None):
        deps.csrf_guard(request_for(app, origin=origin, session='session'), token)
    for origin, value in [('http://app.test', token), ('null', token), ('https://app.test', 'é')]:
        with pytest.raises(HTTPException) as exc:
            deps.csrf_guard(request_for(app, origin=origin, session='session'), value)
        assert exc.value.status_code == 403


@pytest.mark.parametrize('trust, proto, public, host, origin, allowed', [
    (True, 'https', '', 'app.test', 'https://app.test', True),
    (False, 'https', '', 'app.test', 'https://app.test', False),
    (True, None, '', 'app.test', 'https://app.test', False),
    (True, 'https', '', 'app.test', 'http://app.test', False),
    (False, None, 'https://app.test', 'upstream:8080', 'https://app.test', True),
    (False, None, '', 'app.test:8080', 'http://app.test:8080', True),
    (False, None, '', 'app.test:8080', 'http://app.test:9090', False),
    (False, None, '', 'app.test:8080', 'http://app.test', False),
])
def test_origin_behind_a_proxy_and_with_a_port(app, trust, proto, public, host, origin, allowed):
    """The proxy speaks plain http to the server, so only a trusted header or the
    public address may turn the expected scheme into https."""
    app.state.settings = dataclasses.replace(app.state.settings, trust_proxy=trust, public_url=public)
    headers = [(b'host', host.encode())]
    if proto:
        headers.append((b'x-forwarded-proto', proto.encode()))
    request = Request({'type': 'http', 'method': 'POST', 'app': app, 'headers': headers,
                       'path': '/', 'scheme': 'http', 'query_string': b''})
    assert deps.same_origin(request, origin) is allowed


def test_email_claim_rechecks_expiry_and_address(app, monkeypatch):
    with app.state.sessions() as db:
        raw = emailauth.issue(db, 'one@app.test', 'login')
        row = emailauth.valid(db, raw)
        assert row.token_hash == security.sha256_hex(raw) and row.email == 'one@app.test'
        monkeypatch.setattr(m, 'utcnow', lambda: row.expires_at)
        assert not emailauth.claim(db, row)
        assert row.used_at is None


def test_access_log_redacts_auth_links_and_webhook_query():
    record = logging.LogRecord('uvicorn.access', logging.INFO, '', 1,
                               '/invite/synthetic %s %s', ('/auth/email?t=synthetic',
                                                           '/ingest?token=synthetic'), None)
    assert web.TokenRedactFilter().filter(record)
    assert record.getMessage().count('[redacted]') == 3
    assert 'synthetic' not in record.getMessage()


def test_return_paths_are_local_even_for_malformed_input():
    assert deps.safe_next('//[') == '/'
    assert deps.safe_next('/account?notice=ok') == '/account?notice=ok'


def test_accounts_without_password_use_dummy_work(monkeypatch):
    seen = []

    class Hasher:
        def verify(self, digest, password):
            seen.append(digest)
            return True

    monkeypatch.setattr(security, '_hasher', Hasher())
    for stored in (None, '!sso', emailauth.NO_PASSWORD):
        assert not security.verify_password(stored, 'irrelevant')
    assert seen == [security._DUMMY_HASH] * 3


def test_link_requests_defer_account_dependent_work(app):
    with app.state.sessions() as db:
        db.add(m.User(email='known@app.test', pw_hash='!sso'))
        db.commit()
        for address in ('known@app.test', 'new@app.test'):
            res = emailauth._request_link(request_for(app), db, address, 'login')
            assert res.status_code == 200 and res.background.func is emailauth._deliver_link
            assert db.scalar(select(m.EmailLink)) is None


def test_assertion_use_is_persistent(app):
    with app.state.sessions() as db:
        org = m.Org(name='Workspace')
        db.add(org)
        db.commit()
        until = int(time.time()) + 60
        saml.remember_assertion(db, org.id, 'test-id', until)
    with app.state.sessions() as db, pytest.raises(saml.SamlError, match='already used'):
        saml.remember_assertion(db, org.id, 'test-id', until)


def test_credentials_rotate_without_extending_session(app):
    b = owner(app)
    with app.state.sessions() as db:
        first = db.scalar(select(m.Session))
    r = b.post('/account/password', {'current': PW, 'new': PW + ' again'}, form_page='/account')
    assert r.status_code == 303
    with app.state.sessions() as db:
        second = db.scalar(select(m.Session))
        assert second.id_hash != first.id_hash and second.expires_at == first.expires_at
    enable_mfa(app, b, 'alice@acme.test')
    with app.state.sessions() as db:
        third = db.scalars(select(m.Session)).one()
        assert third.id_hash != second.id_hash and third.expires_at == first.expires_at and third.mfa
    assert b.page('/account').status_code == 200


def test_join_rotates_existing_session_and_ends_the_others(app):
    a, b = owner(app), owner(app, 'bob@other.test')
    second = Browser(app)
    assert login(second, 'bob@other.test').status_code == 303
    assert second.c.get('/account').status_code == 200
    old = b.csrf('/account')
    link = invite(a, email='bob@other.test')
    assert b.post(link, {}).status_code == 303
    assert b.csrf('/account') != old
    assert second.c.get('/account').status_code == 303  # signed out
    assert a.c.get('/account').status_code == 200  # someone else's session stays


def test_two_step_on_and_off_end_the_other_sessions(app):
    b, second = owner(app), Browser(app)
    assert login(second, 'alice@acme.test').status_code == 303
    assert second.c.get('/account').status_code == 200
    secret, codes = enable_mfa(app, b, 'alice@acme.test')
    assert second.c.get('/account').status_code == 303

    assert login(second, 'alice@acme.test').headers['location'] == '/login/mfa'
    assert second.post('/login/mfa', {'code': codes[0]}).status_code == 303
    assert second.c.get('/account').status_code == 200
    old = b.csrf('/account')
    r = b.post('/account/mfa/disable', {'password': PW, 'code': totp_at(secret, step() + 1)},
               form_page='/account')
    assert r.status_code == 303 and r.headers['location'] == '/account?notice=mfa-off'
    assert b.csrf('/account') != old
    assert second.c.get('/account').status_code == 303


def test_api_token_display_and_immediate_revocation(app):
    b = owner(app)
    raw = make_token(b)
    page = f'/p/{b.pid}/settings'
    assert raw not in b.page(page).text
    with app.state.sessions() as db:
        token = db.scalars(select(m.ApiToken)).one()
        assert token.token_hash == security.sha256_hex(raw)
    url = f'/api/v1/projects/{b.pid}/rules'
    assert b.c.get(url, headers=auth(raw)).status_code == 200
    assert b.post(f'{page}/tokens/{token.id}/revoke', {}, form_page=page).status_code == 303
    r = b.c.get(url, headers=auth(raw))
    assert r.status_code == 401 and raw not in r.text


def test_scim_rename_ends_sessions_and_old_links_only_in_own_directory(app):
    a, other = owner(app), owner(app, 'owner@other.test')
    email = 'bob@acme.test'
    b = join(app, a, email)
    headers = scim_setup(app, a)
    other_headers = scim_setup(app, other, 'other.test')
    res = a.c.post('/scim/v2/Users', headers=headers, json={'userName': email})
    url = '/scim/v2/Users/' + res.json()['id']
    with app.state.sessions() as db:
        raw = emailauth.issue(db, email, 'login')
    body = {'userName': 'robert@acme.test'}
    assert other.c.put(url, headers=other_headers, json=body).status_code == 404
    assert b.page('/account').status_code == 200
    assert a.c.put(url, headers=headers, json=body).status_code == 200
    assert b.page('/account').status_code == 303
    with app.state.sessions() as db:
        assert emailauth.valid(db, raw) is None


def test_deploy_json_writes_require_bearer_even_with_owner_cookie(app):
    b = owner(app)
    url = f'/api/v1/projects/{b.pid}/deploys'
    assert b.c.post(url, json={}).status_code == 401
    assert b.c.delete(url + '/example').status_code == 401
