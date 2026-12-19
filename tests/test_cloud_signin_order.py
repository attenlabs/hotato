"""hotato cloud: a reset or a removal wins over whatever was under way when it came,
on a database file with several connections, and on PostgreSQL when
HOTATO_TEST_POSTGRES_URL names a server. No network."""

from __future__ import annotations

import os
import re
import threading
import uuid
from contextlib import contextmanager

import pytest

for _mod in ("fastapi", "sqlalchemy", "jinja2", "argon2", "cryptography", "httpx", "multipart"):
    pytest.importorskip(_mod)

from sqlalchemy import create_engine, select, text  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402

from hotato.cloud import db as m  # noqa: E402
from hotato.cloud.security import odd_local_part, totp_at  # noqa: E402
from tests.test_cloud_account_takeover import (  # noqa: E402
    BOB,
    _cli,
    opens,
    password_login,
    provision,
)
from tests.test_cloud_app import PW, SECRET, Browser  # noqa: E402
from tests.test_cloud_enterprise import (  # noqa: E402,F401
    CLIENT_ID,
    CLIENT_SECRET,
    MockIdP,
    idp,
    invite,
    join,
    sec,
    setup_sso,
    sso_login,
)
from tests.test_cloud_identity import step  # noqa: E402
from tests.test_cloud_sso_required import SCIM_PATCH, scim, signed_in  # noqa: E402

NEW = "a-brand-new-passphrase-9"


PG_URL = os.environ.get("HOTATO_TEST_POSTGRES_URL", "")


@pytest.fixture(params=["sqlite", "postgres"])
def url(request, tmp_path):
    if request.param == "sqlite":
        yield f"sqlite:///{tmp_path}/h.sqlite3"
        return
    if not PG_URL:
        pytest.skip("set HOTATO_TEST_POSTGRES_URL to run on PostgreSQL")
    at = make_url(PG_URL).set(drivername="postgresql+psycopg")
    name = "t_" + uuid.uuid4().hex[:12]
    admin = create_engine(at, isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    yield at.set(database=name).render_as_string(hide_password=False)
    with admin.connect() as conn:
        conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    admin.dispose()


@pytest.fixture()
def app(tmp_path, url):
    from hotato.cloud import oidc
    from hotato.cloud.app import create_app
    from hotato.cloud.config import Settings
    oidc.clear_cache()
    return create_app(Settings.from_env(
        secret=SECRET, database_url=url, allow_signup=True,
        artifact_dir=str(tmp_path / "art"), mail_outbox=str(tmp_path / "out"), verify_email=False))


@pytest.fixture()
def alice(app):
    b = Browser(app)
    b.pid = b.signup("alice@acme.test", "Acme")
    with app.state.sessions() as db:
        b.org = db.get(m.Project, b.pid).org_id
    return b


def _id(app, email):
    with app.state.sessions() as db:
        return db.scalar(select(m.User.id).where(m.User.email == email))


def _remove(app, alice, email):
    s = f"/p/{alice.pid}/settings"
    assert alice.post(f"{s}/members/{_id(app, email)}/remove", {}, form_page=s).status_code == 303


@pytest.mark.parametrize("how", ["sign-on", "reset", "reset with password"])
def test_a_login_past_its_password_check_gets_no_session(app, alice, idp, monkeypatch, capsys, how):  # noqa: F811
    from hotato.cloud import deps
    setup_sso(app, alice, idp)
    out = Browser(app)
    out.signup(BOB, "Evil")
    out.post("/logout", {}, form_page="/account")
    cli, real = _cli(app, monkeypatch), deps.password_holds

    def meanwhile(*a):
        monkeypatch.setattr(deps, "password_holds", real)
        if how == "sign-on":
            assert sso_login(app, idp, BOB)[1].status_code == 303
        else:
            assert cli.reset_user(BOB, set_password=how != "reset", password=NEW) == 0
        return real(*a)
    monkeypatch.setattr(deps, "password_holds", meanwhile)
    assert out.post("/login", {"email": BOB, "password": PW}).status_code == 401
    assert not signed_in(out) and not opens(out, alice.pid)


def _answer(future):
    from concurrent.futures import wait

    _, pending = wait([future], timeout=120)
    assert not pending, "hang guard: concurrent request did not finish"
    return future.result()


class _Race:
    """Each worker tries once before the change, during it and after it."""

    def __init__(self, workers):
        self.ready = threading.Barrier(workers + 1)
        self.done = threading.Event()

    def rendezvous(self):
        try:
            self.ready.wait(120)
        except threading.BrokenBarrierError:
            pytest.fail("hang guard: concurrent requests did not rendezvous")

    def attempts(self):
        yield
        self.rendezvous()
        yield
        while not self.done.is_set():
            yield
        yield

    @contextmanager
    def running(self, threads):
        for thread in threads:
            thread.start()
        try:
            self.rendezvous()
            yield
        finally:
            self.done.set()
            for thread in threads:
                thread.join(120)
                assert not thread.is_alive(), "hang guard: request worker did not finish"


def test_logins_in_a_loop_win_nothing_when_the_real_person_arrives(app, alice, idp):  # noqa: F811
    setup_sso(app, alice, idp)
    for i in range(6):
        who = f"p{i}@acme.test"
        with app.state.sessions() as db:
            db.query(m.LoginAttempt).delete()
            db.commit()
        Browser(app).signup(who, "Evil")
        stop, got = _Race(2), []

        def loop(who=who, stop=stop, got=got):
            for _ in stop.attempts():
                b = Browser(app)
                try:
                    if b.post("/login", {"email": who, "password": PW}).status_code == 303:
                        got.append(b)
                except Exception:     # a busy database refuses; it must never let in
                    pass
        threads = [threading.Thread(target=loop) for _ in range(2)]
        with stop.running(threads):
            assert sso_login(app, idp, who)[1].status_code == 303
        assert not [b for b in got if opens(b, alice.pid)]


@pytest.mark.parametrize("set_password", [True, False])
@pytest.mark.parametrize("when", ["before the step", "after the step"])
def test_the_second_factor_step_does_not_outlive_a_reset(app, alice, monkeypatch, capsys,  # noqa: F811
                                                         set_password, when):
    from hotato.cloud import web
    cli = _cli(app, monkeypatch)
    out = join(app, alice, BOB)
    out.post("/logout", {}, form_page="/account")
    with app.state.sessions() as db:
        db.add(m.OrgAuthPolicy(org_id=alice.org, require_mfa="all"))
        db.commit()
    real = web.verify_password

    def reset():
        assert cli.reset_user(BOB, set_password=set_password, password=NEW) == 0

    def slow(h, pw):
        ok = real(h, pw)
        monkeypatch.setattr(web, "verify_password", real)
        reset()
        return ok
    if when == "before the step":
        monkeypatch.setattr(web, "verify_password", slow)
    out.post("/login", {"email": BOB, "password": PW})
    key = re.search(r'class="token">([A-Z2-7]+)<', out.c.get("/login/mfa").text)
    assert bool(key) == (when == "after the step")
    if key:
        page = out.c.get("/login/mfa").text
        token = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
        reset()
        out.c.post("/login/mfa", data={"csrf_token": token, "code": totp_at(key.group(1), step())})
    assert not opens(out, alice.pid) and not signed_in(out)
    with app.state.sessions() as db:
        assert db.get(m.UserMfa, _id(app, BOB)) is None


def test_a_required_second_factor_still_signs_an_honest_person_in(app, alice):
    bob = join(app, alice, BOB)
    bob.post("/logout", {}, form_page="/account")
    with app.state.sessions() as db:
        db.add(m.OrgAuthPolicy(org_id=alice.org, require_mfa="all"))
        db.commit()
    bob.post("/login", {"email": BOB, "password": PW})
    key = re.search(r'class="token">([A-Z2-7]+)<', bob.c.get("/login/mfa").text).group(1)
    assert bob.post("/login/mfa", {"code": totp_at(key, step())}, form_page="/login/mfa").status_code == 200
    assert opens(bob, alice.pid)


@pytest.mark.parametrize("how", ["removed", "demoted", "account deleted", "scim off", "scim delete"])
def test_a_former_owner_does_not_return_by_an_earlier_invitation(app, alice, idp, how):  # noqa: F811
    setup_sso(app, alice, idp)
    bob = join(app, alice, BOB, role="owner")
    bob.pid, bob.org = alice.pid, alice.org
    link, hers = invite(bob, "owner", "private@mail.test"), invite(alice, "member", "gail@mail.test")
    s = f"/p/{alice.pid}/settings"
    if how == "removed":
        _remove(app, alice, BOB)
    elif how == "demoted":
        assert alice.post(f"{s}/members/{_id(app, BOB)}/role", {"role": "viewer"},
                          form_page=s).status_code == 303
    elif how == "account deleted":
        bob.post("/account/delete", {"confirm": BOB, "password": PW}, form_page="/account")
    else:
        h = scim(app, alice)
        sid = provision(alice, h, BOB).json()["id"]
        if how == "scim delete":
            alice.c.delete(f"/scim/v2/Users/{sid}", headers=h)
        else:
            alice.c.patch(f"/scim/v2/Users/{sid}", headers=h, json={
                "schemas": [SCIM_PATCH],
                "Operations": [{"op": "replace", "value": {"active": False}}]})
    back, gail = Browser(app), Browser(app)
    token = back.csrf("/login")
    r = back.c.post(link, data={"csrf_token": token, "email": "private@mail.test", "password": PW})
    assert r.status_code == 404 and not signed_in(back) and not opens(back, alice.pid)
    assert gail.post(hers, {"email": "gail@mail.test", "password": PW},       # another owner's
                     form_page=hers).status_code == 303 and opens(gail, alice.pid)


@pytest.mark.parametrize("what", ["token", "invitation"])
@pytest.mark.parametrize("how", ["removed", "reset"])
def test_what_an_owner_makes_while_being_removed_does_not_work(app, alice, monkeypatch, capsys,
                                                               what, how):
    from hotato.cloud import web
    bob = join(app, alice, BOB, role="owner")
    cli, real = _cli(app, monkeypatch), web.new_secret_token
    s = f"/p/{alice.pid}/settings"
    bob.page(s)

    def meanwhile(*a):
        monkeypatch.setattr(web, "new_secret_token", real)
        _remove(app, alice, BOB) if how == "removed" else cli.reset_user(BOB)
        return real(*a)
    monkeypatch.setattr(web, "new_secret_token", meanwhile)
    if what == "token":
        r = bob.post(f"{s}/tokens", {"name": "t"}, form_page=s)
        made = re.search(r"hto_[A-Za-z0-9_\-]{20,}", r.text)
        assert r.status_code == 403 and not made
    else:
        r = bob.post(f"{s}/invites", {"role": "owner", "email": "x@mail.test"}, form_page=s)
        assert r.status_code == 403 and "/invite/" not in r.text
    with app.state.sessions() as db:
        assert db.scalar(select(m.ApiToken).where(m.ApiToken.revoked_at.is_(None))) is None
        assert db.scalar(select(m.Invite).where(m.Invite.used_at.is_(None))) is None


@pytest.mark.parametrize("c", ["\ufe0f", "\ufe00", "\U000e0100", "\u034f", "\u115f", "\u17b4",
                               "\u180b", "\u2800", "\u3164", "\u200b", "\u00ad", "\u2060"])
def test_an_unseen_character_is_not_part_of_an_address(c):
    assert odd_local_part(f"bo{c}b@acme.test") and odd_local_part(f"bob{c}@acme.test")


@pytest.mark.parametrize("email", ["bob@acme.test", "jos\u00e9@acme.test", "\u0431\u043e\u0431@acme.test",
                                   "\u0932\u0940\u0932\u093e@acme.test", "\u5c71\u7530@acme.test", "o'neil+x@acme.test"])
def test_ordinary_addresses_in_any_script_are_accepted(email):
    assert not odd_local_part(email)


def test_a_missing_database_driver_is_an_error_not_a_listing(monkeypatch, capsys, tmp_path):
    from hotato.cloud import cli
    monkeypatch.setenv("HOTATO_CLOUD_SECRET", SECRET)
    monkeypatch.setenv("HOTATO_CLOUD_ARTIFACT_DIR", str(tmp_path / "a"))
    monkeypatch.setenv("DATABASE_URL", "oracle://u:hidden-word@db.invalid/x")
    assert cli.check_accounts() == 2 and cli.reset_user(BOB) == 2
    out = capsys.readouterr()
    assert "DATABASE_URL" in out.err and "hidden-word" not in out.err + out.out


def test_an_upgrade_that_stopped_half_way_is_finished_at_the_next_start(app, alice, idp):  # noqa: F811
    from hotato.cloud.db import ensure_schema
    setup_sso(app, alice, idp)
    sso_login(app, idp, BOB)
    with app.state.sessions() as db:
        db.execute(text("UPDATE users SET mailbox_proved_at = NULL"))
        db.commit()
    ensure_schema(app.state.engine)
    with app.state.sessions() as db:
        proved = dict(db.execute(select(m.User.email, m.User.mailbox_proved_at)).all())
    assert proved[BOB] is not None and proved["alice@acme.test"] is None
    assert signed_in(password_login(app, "alice@acme.test"))


@pytest.mark.parametrize("what", ["token", "invitation"])
@pytest.mark.parametrize("how", ["reset", "demoted", "removed"])
def test_an_owner_making_things_in_a_loop_keeps_none(app, alice, monkeypatch, capsys, what, how):
    """No hook: real threads against the real removal."""
    cli, s = _cli(app, monkeypatch), f"/p/{alice.pid}/settings"
    for i in range(4):
        who = f"p{i}@acme.test"
        with app.state.sessions() as db:
            db.query(m.LoginAttempt).delete()
            db.commit()
        bob = join(app, alice, who, role="owner")
        csrf, uid, stop = bob.csrf(s), _id(app, who), _Race(3)

        def loop(bob=bob, csrf=csrf, stop=stop):
            mine = Browser(app)
            mine.c.cookies.update(bob.c.cookies)
            path = "/tokens" if what == "token" else "/invites"
            for _ in stop.attempts():
                try:
                    mine.c.post(s + path, data={"csrf_token": csrf, "name": "t", "role": "owner",
                                                "email": "x@mail.test"})
                except Exception:     # a busy database refuses
                    pass
        threads = [threading.Thread(target=loop) for _ in range(3)]
        with stop.running(threads):
            if how == "reset":
                assert cli.reset_user(who, set_password=True, password=NEW) == 0
            elif how == "removed":
                _remove(app, alice, who)
            else:
                assert alice.post(f"{s}/members/{uid}/role", {"role": "viewer"},
                                  form_page=s).status_code == 303
        with app.state.sessions() as db:
            assert not db.scalars(select(m.ApiToken).where(
                m.ApiToken.created_by == uid, m.ApiToken.revoked_at.is_(None))).all()
            assert not db.scalars(select(m.Invite).where(
                m.Invite.created_by == uid, m.Invite.used_at.is_(None))).all()


def test_a_removed_owner_does_not_return_by_a_second_invitation_from_another(app, alice):
    spare = invite(alice, "owner", BOB)
    bob = join(app, alice, BOB, role="owner")
    _remove(app, alice, BOB)
    bob = password_login(app, BOB)
    token = bob.csrf("/account")
    assert bob.c.post(spare, data={"csrf_token": token}).status_code == 404
    assert not opens(bob, alice.pid)
    again = invite(alice, "member", BOB)                  # a new one works
    assert bob.post(again, {}, form_page=again).status_code == 303 and opens(bob, alice.pid)


def test_a_webhook_token_does_not_outlive_its_maker_removed_meanwhile(app, alice, monkeypatch):
    from hotato.cloud import connections
    monkeypatch.setattr(connections, "public_webhook_base", lambda b: True)
    bob, s = join(app, alice, BOB, role="owner"), f"/p/{alice.pid}/settings"
    uid = _id(app, BOB)
    with app.state.sessions() as db:
        db.add(m.Connection(project_id=alice.pid, provider="vapi",
                            secret_enc=app.state.vault.encrypt("k")))
        db.commit()

    def registrar(provider, key, url, token, **kw):
        _remove(app, alice, BOB)             # and nothing is locked while the platform answers
        return {"updated": ["a"], "skipped": [], "failed": []}
    app.state.webhook_registrar = registrar
    bob.post(f"{s}/connections/vapi/webhook/register", {"back": "settings"}, form_page=s)
    with app.state.sessions() as db:
        made = db.scalars(select(m.ApiToken).where(m.ApiToken.created_by == uid)).all()
    assert len(made) == 1 and made[0].revoked_at is not None


@pytest.mark.parametrize("slow", ["/token", "/jwks"])
def test_an_answer_from_the_provider_the_owner_just_left_is_refused(app, alice, idp, slow):  # noqa: F811
    import httpx
    setup_sso(app, alice, idp)
    new = MockIdP()
    new.issuer = "https://new-idp.example.test"
    moved = []

    def move():
        sec(alice, "/sso", {"issuer": new.issuer, "client_id": CLIENT_ID, "default_role": "member",
                            "client_secret": CLIENT_SECRET, "jit": "1"})
        start = sec(alice, "/sso/test").headers["location"]
        _q, back = new.authorize(start, sub="a", email="alice@acme.test", email_verified=True)
        assert "passed" in alice.c.get(back).text
        assert sec(alice, "/sso/state", {"action": "enable"}).status_code == 303

    def handler(req):
        if req.url.host == "new-idp.example.test":
            return new.handler(req)
        if req.url.path == slow and not moved:
            moved.append(1)
            move()
        return idp.handler(req)
    from hotato.cloud import oidc
    app.state.sso_transport = httpx.MockTransport(handler)
    oidc.clear_cache()                      # the provider's keys are asked for again
    late, r = sso_login(app, idp, "mallory@acme.test")
    assert moved and r.status_code == 403 and not signed_in(late)


def test_a_start_with_nothing_to_do_does_not_write(app, alice):
    from hotato.cloud.db import ensure_schema
    if app.state.engine.dialect.name != "sqlite":
        pytest.skip("SQLite has one writer at a time")
    with app.state.engine.connect() as busy:
        busy.exec_driver_sql("BEGIN IMMEDIATE")
        assert ensure_schema(app.state.engine) == []
        busy.rollback()


def test_servers_that_start_together_all_start(url):
    from concurrent.futures import ThreadPoolExecutor

    from hotato.cloud.db import ensure_schema, make_engine
    if url.startswith("sqlite"):
        pytest.skip("one server per SQLite file")
    engines = [make_engine(url, pool_size=1, max_overflow=0) for _ in range(4)]
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(ensure_schema, engines))
    for e in engines:
        e.dispose()


def _off(alice, h, sid, active=False):
    return alice.c.patch(f"/scim/v2/Users/{sid}", headers=h, json={
        "schemas": [SCIM_PATCH], "Operations": [{"op": "replace", "value": {"active": active}}]})


def _role(app, org, email):
    with app.state.sessions() as db:
        return db.scalar(select(m.Membership.role).where(
            m.Membership.org_id == org, m.Membership.user_id == _id(app, email)))


def test_a_demoted_owner_does_not_make_himself_owner_again(app, alice):
    s = f"/p/{alice.pid}/settings"
    for i in range(6):
        who = f"p{i}@acme.test"
        with app.state.sessions() as db:
            db.query(m.LoginAttempt).delete()
            db.commit()
        bob = join(app, alice, who, role="owner")
        csrf, uid, stop = bob.csrf(s), _id(app, who), _Race(3)

        def loop(path, role, bob=bob, csrf=csrf, uid=uid, stop=stop):
            mine = Browser(app)
            mine.c.cookies.update(bob.c.cookies)
            for _ in stop.attempts():
                try:
                    mine.c.post(f"{s}/members/{uid}/{path}", data={"csrf_token": csrf, "role": role})
                except Exception:     # a busy database refuses
                    pass
        threads = [threading.Thread(target=loop, args=a) for a in
                   (("role", "owner"), ("role", "owner"), ("project-role", "member"))]
        with stop.running(threads):
            assert alice.post(f"{s}/members/{uid}/role", {"role": "viewer"}, form_page=s).status_code == 303
        assert _role(app, alice.org, who) == "viewer"
        with app.state.sessions() as db:
            assert db.scalar(select(m.ProjectRole).where(m.ProjectRole.user_id == uid)) is None


def test_what_a_sign_on_reads_it_reads_after_the_lock(app, alice, idp, monkeypatch):  # noqa: F811
    """The directory switches bob off in the last moment before the sign-on takes the lock."""
    from hotato.cloud import oidc
    setup_sso(app, alice, idp)
    h, real = scim(app, alice), oidc.hold_org
    sid = provision(alice, h, BOB).json()["id"]

    def late(*a):
        monkeypatch.setattr(oidc, "hold_org", real)
        assert _off(alice, h, sid).status_code == 200
        real(*a)
    monkeypatch.setattr(oidc, "hold_org", late)
    bob, r = sso_login(app, idp, BOB)
    assert r.status_code == 403 and not signed_in(bob) and _role(app, alice.org, BOB) is None


def test_the_directory_removes_a_member_it_already_counts_as_off(app, alice, idp):  # noqa: F811
    setup_sso(app, alice, idp)
    h = scim(app, alice)
    sid = provision(alice, h, BOB).json()["id"]
    assert _off(alice, h, sid).status_code == 200
    with app.state.sessions() as db:            # as an older version could leave it
        db.add(m.Membership(org_id=alice.org, user_id=_id(app, BOB), role="member"))
        db.commit()
    assert _off(alice, h, sid).status_code == 200 and _role(app, alice.org, BOB) is None


def test_a_rename_by_the_directory_ends_invitations_to_the_old_address(app, alice, idp):  # noqa: F811
    setup_sso(app, alice, idp)
    h, spare = scim(app, alice), invite(alice, "owner", BOB)
    sid = provision(alice, h, BOB).json()["id"]
    assert alice.c.patch(f"/scim/v2/Users/{sid}", headers=h, json={"schemas": [SCIM_PATCH], "Operations": [
        {"op": "replace", "path": "userName", "value": "robert@acme.test"}]}).status_code == 200
    back = Browser(app)
    r = back.c.post(spare, data={"csrf_token": back.csrf("/login"), "email": BOB, "password": PW})
    assert r.status_code == 404 and not opens(back, alice.pid)


@pytest.mark.parametrize("pair", ["the two last owners", "remove and demote", "directory and owner"])
def test_two_removals_at_once_both_get_an_answer_and_an_owner_stays(app, alice, idp, pair):  # noqa: F811
    from concurrent.futures import ThreadPoolExecutor
    setup_sso(app, alice, idp)
    h, s = scim(app, alice), f"/p/{alice.pid}/settings"
    carl = join(app, alice, "carl@acme.test", role="owner")
    for i in range(6):
        who = f"p{i}@acme.test"
        with app.state.sessions() as db:
            db.query(m.LoginAttempt).delete()
            db.commit()
        if pair == "the two last owners":
            first = Browser(app)
            pid = first.signup(f"a{i}@own.test", f"W{i}")
            first.pid, page = pid, f"/p/{pid}/settings"
            with app.state.sessions() as db:
                first.org = db.get(m.Project, pid).org_id
            second = join(app, first, f"b{i}@own.test", role="owner")
            ids = _id(app, f"b{i}@own.test"), _id(app, f"a{i}@own.test")
            jobs = [(b.c, f"{page}/members/{u}/remove", b.csrf(page), {}) for b, u in
                    zip((first, second), ids)]
        else:
            sid = provision(alice, h, who).json()["id"]
            uid = _id(app, who)
            jobs = [(carl.c, f"{s}/members/{uid}/role", carl.csrf(s), {"role": "auditor"}),
                    (alice.c, f"{s}/members/{uid}/remove", alice.csrf(s), {})]
        with ThreadPoolExecutor(2) as pool:
            got = [pool.submit(lambda c, p, t, d: c.post(p, data=dict(d, csrf_token=t)).status_code, *j)
                   for j in jobs[:1 if pair == "directory and owner" else 2]]
            if pair == "directory and owner":
                got.append(pool.submit(lambda sid=sid: _off(alice, h, sid).status_code))
            codes = [_answer(g) for g in got]
        assert max(codes) < 500, codes
        if pair == "the two last owners":
            with app.state.sessions() as db:
                assert len(db.scalars(select(m.Membership).where(m.Membership.org_id == first.org)).all()) == 1
        else:
            assert _role(app, alice.org, who) is None


def test_no_directory_change_waits_on_the_event_loop():
    import inspect

    from hotato.cloud import scim as mod
    writes = [x for x in mod.router.routes if set(x.methods) & {"POST", "PUT", "PATCH", "DELETE"}]
    assert len(writes) == 8
    for x in writes:
        assert not inspect.iscoroutinefunction(x.endpoint) and x.endpoint.__wrapped__


def test_a_refused_directory_change_changes_nothing_and_lets_go(app, alice, idp):  # noqa: F811
    setup_sso(app, alice, idp)
    h = scim(app, alice)
    sid = provision(alice, h, BOB).json()["id"]
    bad = {"schemas": [SCIM_PATCH], "Operations": [
        {"op": "replace", "path": "active", "value": False},
        {"op": "replace", "path": "userName", "value": "not-an-address"}]}
    assert alice.c.patch(f"/scim/v2/Users/{sid}", headers=h, json=bad).status_code == 400
    assert _role(app, alice.org, BOB) == "member"
    assert alice.c.post("/scim/v2/Users", headers={}, json=bad).status_code == 401
    assert alice.c.post("/scim/v2/Users", headers=h, content=b"[").status_code == 400
    assert _off(alice, h, sid).status_code == 200 and _role(app, alice.org, BOB) is None


def _group(alice, h, name, sid):
    return alice.c.post("/scim/v2/Groups", headers=h, json={
        "displayName": name, "members": [{"value": sid}]}).json()["id"]


def test_a_demoted_owner_does_not_map_his_group_to_owner(app, alice, idp):  # noqa: F811
    setup_sso(app, alice, idp)
    h, s, sec = scim(app, alice), f"/p/{alice.pid}/settings", f"/orgs/{alice.org}/security"
    for i in range(6):
        who = f"p{i}@acme.test"
        with app.state.sessions() as db:
            db.query(m.LoginAttempt).delete()
            db.commit()
        bob = join(app, alice, who, role="owner")
        gid = _group(alice, h, f"G{i}", provision(alice, h, who).json()["id"])
        csrf, uid, stop, seen = bob.csrf(sec), _id(app, who), _Race(3), set()

        def loop(bob=bob, csrf=csrf, gid=gid, stop=stop, seen=seen):
            mine = Browser(app)
            mine.c.cookies.update(bob.c.cookies)
            for _ in stop.attempts():
                seen.add(mine.c.post(f"{sec}/scim/groups/{gid}/role",
                                     data={"csrf_token": csrf, "role": "owner"}).status_code)
        threads = [threading.Thread(target=loop) for _ in range(3)]
        with stop.running(threads):
            assert alice.post(f"{s}/members/{uid}/role", {"role": "viewer"}, form_page=s).status_code == 303
        assert _role(app, alice.org, who) == "viewer" and max(seen) < 500, seen
        with app.state.sessions() as db:
            db.query(m.ScimGroup).update({"role": None})
            db.commit()


def test_a_group_mapping_sets_every_members_role_and_ends_their_sessions(app, alice, idp):  # noqa: F811
    setup_sso(app, alice, idp)
    h, sec = scim(app, alice), f"/orgs/{alice.org}/security"
    bob = join(app, alice, BOB, role="member")
    gid = _group(alice, h, "Team", provision(alice, h, BOB).json()["id"])
    assert alice.post(f"{sec}/scim/groups/{gid}/role", {"role": "auditor"}, form_page=sec).status_code == 303
    assert _role(app, alice.org, BOB) == "auditor" and not opens(bob, alice.pid)
    assert alice.post(f"{sec}/scim/groups/nope/role", {"role": "auditor"}, form_page=sec).status_code == 404
    assert alice.post(f"{sec}/scim/groups/{gid}/role", {"role": "king"}, form_page=sec).status_code == 400
    assert alice.post(f"{sec}/scim/groups/{gid}/role", {"role": ""}, form_page=sec).status_code == 303


def test_two_last_owners_who_delete_their_accounts_at_once_leave_one(app):
    from concurrent.futures import ThreadPoolExecutor
    for i in range(6):
        with app.state.sessions() as db:
            db.query(m.LoginAttempt).delete()
            db.commit()
        a = Browser(app)
        a.pid = a.signup(f"a{i}@own.test", f"W{i}")
        with app.state.sessions() as db:
            a.org = db.get(m.Project, a.pid).org_id
        b = join(app, a, f"b{i}@own.test", role="owner")
        jobs = [(x.c, {"csrf_token": x.csrf("/account"), "confirm": who, "password": PW})
                for x, who in ((a, f"a{i}@own.test"), (b, f"b{i}@own.test"))]
        with ThreadPoolExecutor(2) as pool:
            got = sorted(_answer(g) for g in [pool.submit(
                lambda c, d: c.post("/account/delete", data=d).status_code, *j) for j in jobs])
        assert got == [303, 409], got
        with app.state.sessions() as db:
            assert [x.role for x in db.scalars(select(m.Membership).where(
                m.Membership.org_id == a.org))] == ["owner"]


def test_a_wait_for_a_lock_that_runs_out_says_try_again(app, alice, idp, monkeypatch):  # noqa: F811
    from sqlalchemy import text

    from hotato.cloud import deps
    setup_sso(app, alice, idp)
    h, s = scim(app, alice), f"/p/{alice.pid}/settings"
    join(app, alice, BOB)
    path, csrf = f"{s}/members/{_id(app, BOB)}/role", alice.csrf(s)

    def short(db):
        db.execute(text("SET LOCAL lock_timeout = '200ms'" if db.get_bind().dialect.name ==
                        "postgresql" else "PRAGMA busy_timeout=200"))
    monkeypatch.setattr(deps, "_bounded", short)
    with app.state.sessions() as db:
        deps.hold_org(db, alice.org)
        page = alice.c.post(path, data={"csrf_token": csrf, "role": "viewer"})
        made = provision(alice, h, "new@acme.test")
        db.rollback()
    assert page.status_code == 503 and "Try again" in page.text and page.headers["retry-after"]
    assert made.status_code == 503 and made.json()["status"] == "503"
    assert provision(alice, h, "new@acme.test").status_code == 201
    assert _role(app, alice.org, BOB) == "member"


def test_no_handler_on_the_event_loop_takes_a_lock(app):
    import inspect
    import re
    takes = re.compile(r"(?:await )?\b(?:hold_org|hold_user|still_owner|owner_now|owner_change|"
                       r"_owner_change|end_sessions|revoke_tokens_of|set_role)\(")
    for r in app.routes:
        f = getattr(r, "endpoint", None)
        if inspect.iscoroutinefunction(f) and f.__module__.startswith("hotato."):
            src = inspect.getsource(f)
            if "run_in_threadpool(make)" in src:        # token_create: all of it in a thread
                src = src[:src.index("    def make(")]
            assert not takes.search(src), f.__qualname__


def test_a_deleted_accounts_address_is_nowhere_in_the_audit_log(app, alice):
    bob = join(app, alice, BOB)
    assert bob.post("/account/delete", {"confirm": BOB, "password": PW}, form_page="/account").status_code == 303
    with app.state.sessions() as db:
        assert db.scalar(select(m.User).where(m.User.email == BOB)) is None
        events = [e.action for e in db.scalars(select(m.AuditEvent))]
        labels = [p.actor_label for p in db.scalars(select(m.AuditPii))]
    assert "account.deleted" in events and "account.account_delete" not in events
    assert BOB not in labels


def test_a_directory_delete_keeps_an_account_that_joins_elsewhere_meanwhile(app, alice, idp, monkeypatch):  # noqa: F811
    """The person joins another workspace after their membership here is gone."""
    from hotato.cloud import scim as mod
    setup_sso(app, alice, idp)
    h = scim(app, alice)
    sid, uid = provision(alice, h, BOB).json()["id"], None
    uid, other = _id(app, BOB), Browser(app)
    pid, real = other.signup("carol@else.test", "Else"), mod.revoke_sessions

    def join_now(db, user_id):
        real(db, user_id)
        with app.state.sessions() as mine:
            mine.add(m.Membership(org_id=mine.get(m.Project, pid).org_id, user_id=uid, role="member"))
            mine.commit()
    monkeypatch.setattr(mod, "revoke_sessions", join_now)
    assert alice.c.delete(f"/scim/v2/Users/{sid}", headers=h).status_code == 204
    with app.state.sessions() as db:
        assert db.get(m.User, uid) is not None
