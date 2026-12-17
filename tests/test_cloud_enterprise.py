"""hotato cloud enterprise controls: audit log, retention and purge, PII
redaction, bulk export, and OIDC single sign-on against a mock IdP (no network).
Skips cleanly without the cloud extra; the SSO tests also need the sso extra."""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import io
import json
import os
import re
import zipfile
from urllib.parse import parse_qs, urlsplit

import pytest

for _mod in ("fastapi", "sqlalchemy", "jinja2", "argon2", "cryptography", "httpx", "multipart"):
    pytest.importorskip(_mod)

import httpx  # noqa: E402
from sqlalchemy import select, text  # noqa: E402
from sqlalchemy.exc import DBAPIError  # noqa: E402

from hotato.cloud import audit, oidc, redact, retention, saml  # noqa: E402
from hotato.cloud import db as m  # noqa: E402
from hotato.cloud.app import create_app  # noqa: E402
from hotato.cloud.config import Settings  # noqa: E402
from tests.test_cloud_app import (  # noqa: E402
    PW,
    SECRET,
    Browser,
    auth,
    make_event,
    make_testrun,
    make_token,
)


def make_app(tmp_path, **kw):
    return create_app(Settings.from_env(secret=SECRET, database_url="sqlite://",
                                        allow_signup=True, artifact_dir=str(tmp_path / "art"),
                                        **kw))


@pytest.fixture()
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("HOTATO_CLOUD_REDACT_ENGINE", "regex")
    oidc.clear_cache()
    return make_app(tmp_path)


@pytest.fixture()
def alice(app):
    b = Browser(app)
    b.pid = b.signup("alice@acme.test", "Acme")
    with app.state.sessions() as db:
        b.org = db.get(m.Project, b.pid).org_id
    return b


def sec(b, path="", data=None):
    """POST a Security form of b's workspace."""
    return b.post(f"/orgs/{b.org}/security{path}", data or {},
                  form_page=f"/orgs/{b.org}/security")


def log_rows(app, org_id):
    with app.state.sessions() as db:
        return [audit.as_dict(e) for e in reversed(audit.entries(db, org_id))]


def invite(owner, role="member", email="guest@example.test"):
    r = owner.post(f"/p/{owner.pid}/settings/invites", {"role": role, "email": email},
                   form_page=f"/p/{owner.pid}/settings")
    return re.search(r"(/invite/[A-Za-z0-9_\-]+)", r.text).group(1)


def join(app, owner, email, role="member"):
    b = Browser(app)
    link = invite(owner, role, email)
    r = b.post(link, {"email": email, "password": PW}, form_page=link)
    assert r.status_code == 303, r.text
    b.pid, b.org = owner.pid, owner.org
    return b


# ------------------------------------------------------------------ audit log

def test_sign_in_sign_out_and_data_actions_are_logged(app, alice):
    make_token(alice, alice.pid)
    alice.post("/logout", {}, form_page="/")
    r = alice.post("/login", {"email": "alice@acme.test", "password": "wrong password"})
    assert r.status_code == 401
    r = alice.post("/login", {"email": "alice@acme.test", "password": PW})
    assert r.status_code == 303
    rows = log_rows(app, alice.org)
    actions = [r["action"] for r in rows]
    assert actions == ["auth.sign_in", "web.token_create", "auth.sign_out",
                       "auth.sign_in_failed", "auth.sign_in"]
    assert rows[0]["target"] == {"method": "signup"}
    assert rows[1]["target"] == {"pid": alice.pid} and rows[1]["actor_label"] == "alice@acme.test"
    assert rows[3]["actor_kind"] == "anonymous" and rows[3]["target"]["reason"] == "bad_credentials"
    assert rows[4]["target"] == {"method": "password"}
    assert [r["seq"] for r in rows] == [1, 2, 3, 4, 5]
    assert all(r["prev_hash"] == p["hash"] for p, r in zip(rows, rows[1:]))
    with app.state.sessions() as db:
        assert audit.verify(db, alice.org) == (True, 5, "")


def test_token_writes_are_attributed_and_ingest_is_left_out(app, alice, monkeypatch):
    tok = make_token(alice, alice.pid)
    c = alice.c
    url = f"/api/v1/projects/{alice.pid}/events"
    assert c.post(url, json=[make_event()], headers=auth(tok)).status_code == 201
    assert "api.ingest_events" not in [r["action"] for r in log_rows(app, alice.org)]
    monkeypatch.setenv("HOTATO_CLOUD_AUDIT_INGEST", "true")
    assert c.post(url, json=[make_event("c2")], headers=auth(tok)).status_code == 201
    row = log_rows(app, alice.org)[-1]
    assert row["action"] == "api.ingest_events" and row["actor_kind"] == "token"
    assert row["actor_label"].startswith("ci (hto_")


def test_audit_log_is_append_only(app, alice):
    with app.state.sessions() as db:
        ev = audit.entries(db, alice.org)[0]
        ev.action = "forged"
        with pytest.raises(audit.AuditError):
            db.commit()
        db.rollback()
        with pytest.raises(audit.AuditError):
            db.delete(audit.entries(db, alice.org)[0])
            db.commit()
        db.rollback()
        for sql in ("UPDATE audit_events SET action = 'forged'", "DELETE FROM audit_events"):
            with pytest.raises(DBAPIError, match="append-only"):
                db.execute(text(sql))
            db.rollback()
        assert audit.verify(db, alice.org)[0]


def test_verify_finds_a_tampered_entry(app, alice):
    make_token(alice, alice.pid)
    with app.state.engine.begin() as conn:   # an attacker with database access
        conn.exec_driver_sql("DROP TRIGGER audit_events_no_update")
        conn.exec_driver_sql("UPDATE audit_events SET actor_label = 'mallory' WHERE seq = 2")
    with app.state.sessions() as db:
        ok, n, problem = audit.verify(db, alice.org)
    assert not ok and n == 1 and "entry 2" in problem
    assert "broken" in alice.page(f"/orgs/{alice.org}/audit").text


def test_audit_page_and_download_are_owner_only(app, alice):
    bob = join(app, alice, "bob@acme.test")
    assert bob.page(f"/orgs/{alice.org}/audit").status_code == 403
    assert bob.page(f"/orgs/{alice.org}/security").status_code == 403
    eve = Browser(app)
    eve.signup("eve@evil.test", "Evil")
    assert eve.page(f"/orgs/{alice.org}/audit").status_code == 404
    r = alice.page(f"/orgs/{alice.org}/audit")
    assert r.status_code == 200 and "intact" in r.text and "auth.sign_in" in r.text
    lines = alice.page(f"/orgs/{alice.org}/audit.jsonl").text.splitlines()
    first = json.loads(lines[0])
    assert first["action"] == "auth.sign_in" and first["seq"] == 1 and first["hash"]
    csv_text = alice.page(f"/orgs/{alice.org}/audit.csv").text
    assert csv_text.splitlines()[0].startswith("seq,at,actor_kind")
    assert alice.page(f"/orgs/{alice.org}/audit.xml").status_code == 404
    # the download itself is an entry
    assert log_rows(app, alice.org)[-1]["action"] == "download.audit_download"


def test_demo_sessions_write_nothing_to_the_log(tmp_path):
    from hotato.cloud import demoseed
    app = make_app(tmp_path, demo_org="demo")
    with app.state.sessions() as db:
        demoseed.seed_demo(db, "demo", app.state.settings.artifact_dir)
        before = db.query(m.AuditEvent).count()
    c = Browser(app).c
    c.get("/demo")
    with app.state.sessions() as db:
        call = db.scalars(select(m.Call).where(m.Call.audio_path.is_not(None))).first()
    c.get(f"/p/{call.project_id}/calls/{call.id}/audio")
    with app.state.sessions() as db:
        assert db.query(m.AuditEvent).count() == before


# ------------------------------------------------------------------ retention

def _ingest_calls(app, alice, n_old=2, n_new=1, days_old=40):
    tok = make_token(alice, alice.pid)
    now = dt.datetime.now(dt.timezone.utc)
    evs = []
    for i in range(n_old):
        t = (now - dt.timedelta(days=days_old, hours=i)).isoformat()
        evs.append(make_event(f"old{i}", started_at=t, scored_at=t))
    for i in range(n_new):
        evs.append(make_event(f"new{i}"))
    r = alice.c.post(f"/api/v1/projects/{alice.pid}/events", json=evs, headers=auth(tok))
    assert r.status_code == 201, r.text
    for cid in [c for c in ("old0", "new0") if any(e["call_id"] == c for e in evs)]:
        r = alice.c.put(f"/api/v1/projects/{alice.pid}/calls/{cid}/transcript",
                        json={"transcript": [{"role": "caller", "text": "hi there", "t": 0.5}]},
                        headers=auth(tok))
        assert r.status_code == 200, r.text
    return tok


def test_retention_form_validates_and_saves(app, alice):
    r = sec(alice, "/retention", {"calls_days": "0"})
    assert r.status_code == 400 and "1 to 3650" in r.text
    r = sec(alice, "/retention", {"calls_days": "abc"})
    assert r.status_code == 400
    r = sec(alice, "/retention", {"calls_days": "30", "runs_days": "90"})
    assert r.status_code == 303
    with app.state.sessions() as db:
        pol = retention.policy(db, alice.org)
        assert (pol.calls_days, pol.runs_days, pol.recordings_days) == (30, 90, None)
    page = alice.page(f"/orgs/{alice.org}/security").text
    assert 'value="30"' in page and 'value="90"' in page
    assert log_rows(app, alice.org)[-1]["action"] == "enterprise.retention_save"


def test_purge_removes_old_calls_and_keeps_new_ones_and_usage(app, alice):
    _ingest_calls(app, alice)
    sec(alice, "/retention", {"calls_days": "30"})
    st = app.state
    dry = retention.purge(st.settings, st.sessions, dry=True)
    assert dry[alice.org] == {"calls": 2}
    with st.sessions() as db:
        assert db.query(m.Call).count() == 3
    res = retention.purge(st.settings, st.sessions)
    assert res[alice.org]["calls"] == 2
    with st.sessions() as db:
        assert sorted(db.scalars(select(m.Call.call_id))) == ["new0"]
        assert db.query(m.CallTranscript).count() == 1
        assert db.query(m.CallUsage).count() == 3          # billing keeps its counts
        pol = retention.policy(db, alice.org)
        assert pol.last_purge_at is not None and pol.last_purge_result["calls"] == 2
    row = log_rows(app, alice.org)[-1]
    assert row["action"] == "retention.purge" and row["actor_kind"] == "system"
    assert row["target"]["calls"] == 2
    # nothing left to purge: no new entry
    n = len(log_rows(app, alice.org))
    retention.purge(st.settings, st.sessions)
    assert len(log_rows(app, alice.org)) == n


def test_purge_recordings_transcripts_and_runs(app, alice):
    tok = _ingest_calls(app, alice)
    st = app.state
    root = os.path.realpath(st.settings.artifact_dir)
    os.makedirs(os.path.join(root, "rec"), exist_ok=True)
    outside = os.path.join(os.path.dirname(root), "keep.wav")
    for name in ("a.wav", "shared.wav"):
        open(os.path.join(root, "rec", name), "wb").close()
    open(outside, "wb").close()
    with st.sessions() as db:
        old = {c.call_id: c for c in db.scalars(select(m.Call))}
        old["old0"].audio_path = "rec/a.wav"
        old["old1"].audio_path = "../keep.wav"            # never followed out of the root
        old["new0"].audio_path = "rec/shared.wav"
        db.commit()
    assert alice.c.post(f"/api/v1/projects/{alice.pid}/testruns", json=make_testrun("r-old"),
                        headers=auth(tok)).status_code == 201
    with st.sessions() as db:
        tr = db.scalar(select(m.TestRun))
        tr.received_at = m.utcnow() - dt.timedelta(days=100)
        db.commit()
    sec(alice, "/retention", {"recordings_days": "10", "transcripts_days": "10",
                              "runs_days": "60"})
    res = retention.purge(st.settings, st.sessions)[alice.org]
    assert res == {"recordings": 2, "files": 1, "transcripts": 1, "runs": 1}
    assert not os.path.exists(os.path.join(root, "rec", "a.wav"))
    assert os.path.exists(os.path.join(root, "rec", "shared.wav")) and os.path.exists(outside)
    with st.sessions() as db:
        assert db.query(m.Call).count() == 3               # calls themselves stay
        assert db.query(m.TestRun).count() == 0 and db.query(m.TestCaseRow).count() == 0


def test_retention_main_reports(app, alice, monkeypatch, capsys, tmp_path):
    url = f"sqlite:///{tmp_path / 'r.sqlite3'}"
    monkeypatch.setenv("HOTATO_CLOUD_SECRET", SECRET)
    monkeypatch.setenv("DATABASE_URL", url)
    assert retention.main(["--dry-run"]) == 0
    assert "0 workspace(s) with a policy" in capsys.readouterr().out


# ------------------------------------------------------------------ redaction

PII = "My name is Jane Doe, email jane.doe@example.com, call me at 415-555-0100."


def test_redaction_masks_transcripts_on_ingest(app, alice):
    tok = make_token(alice, alice.pid)
    c = alice.c
    c.post(f"/api/v1/projects/{alice.pid}/events", json=[make_event("c1"), make_event("c2")],
           headers=auth(tok))

    def put(cid):
        r = c.put(f"/api/v1/projects/{alice.pid}/calls/{cid}/transcript",
                  json={"transcript": [{"role": "caller", "text": PII, "t": 1.0}]},
                  headers=auth(tok))
        assert r.status_code == 200, r.text

    put("c1")
    assert sec(alice, "/redaction", {"on": "1"}).status_code == 303
    put("c2")
    run = make_testrun("r1")
    run["cases"][0]["runs"][0]["transcript"][0]["text"] = PII
    assert c.post(f"/api/v1/projects/{alice.pid}/testruns", json=run,
                  headers=auth(tok)).status_code == 201
    with app.state.sessions() as db:
        tr = {db.get(m.Call, t.call_pk).call_id: t for t in db.scalars(select(m.CallTranscript))}
        assert "jane.doe@example.com" in tr["c1"].lines[0]["text"]     # before it was on
        text2 = tr["c2"].lines[0]["text"]
        assert "jane.doe@example.com" not in text2 and "[EMAIL]" in text2
        assert "415-555-0100" not in text2 and "[PHONE]" in text2 and "[NAME]" in text2
        assert "jane.doe" not in tr["c2"].search
        case = db.scalar(select(m.TestCaseRow))
        assert "[EMAIL]" in case.runs[0]["transcript"][0]["text"]
    # the purge run redacts what was stored before, once
    res = retention.purge(app.state.settings, app.state.sessions)
    assert res[alice.org]["redacted"] == 1
    with app.state.sessions() as db:
        assert all("[EMAIL]" in t.lines[0]["text"] for t in db.scalars(select(m.CallTranscript)))
        assert retention.policy(db, alice.org).redact_backfilled_at is not None
    assert "redacted" not in retention.purge(app.state.settings, app.state.sessions)[alice.org]


def test_redaction_is_per_workspace(app, alice):
    sec(alice, "/redaction", {"on": "1"})
    bob = Browser(app)
    bob.pid = bob.signup("bob@other.test", "Other")
    tok = make_token(bob, bob.pid)
    bob.c.post(f"/api/v1/projects/{bob.pid}/events", json=[make_event("b1")], headers=auth(tok))
    bob.c.put(f"/api/v1/projects/{bob.pid}/calls/b1/transcript",
              json={"transcript": [{"role": "caller", "text": PII, "t": 1.0}]}, headers=auth(tok))
    with app.state.sessions() as db:
        assert "jane.doe@example.com" in db.scalar(select(m.CallTranscript)).lines[0]["text"]


def test_redact_engine_falls_back_to_regex(monkeypatch):
    monkeypatch.setenv("HOTATO_CLOUD_REDACT_ENGINE", "auto")
    monkeypatch.setattr(redact, "_PRESIDIO", {"error": "ImportError: no presidio"})
    assert redact.active_engine() == "regex"
    out, counts = redact.redact_text("ssn 123-45-6789")
    assert out == "ssn [SSN]" and counts == {"SSN": 1}


# ------------------------------------------------------------------ export

def test_export_zip_has_every_kind_of_data(app, alice):
    tok = _ingest_calls(app, alice, n_old=0, n_new=1)
    alice.c.post(f"/api/v1/projects/{alice.pid}/testruns", json=make_testrun("r1"),
                 headers=auth(tok))
    r = alice.page(f"/orgs/{alice.org}/export?format=jsonl")
    assert r.status_code == 200 and r.headers["content-type"] == "application/zip"
    zf = zipfile.ZipFile(io.BytesIO(r.content))
    manifest = json.loads(zf.read("manifest.json"))
    folder = manifest["projects"][0]["folder"]
    assert folder.endswith(alice.pid) and manifest["projects"][0]["calls"] == 1
    calls = [json.loads(x) for x in zf.read(f"{folder}/calls.jsonl").splitlines()]
    assert calls[0]["call_id"] == "new0" and calls[0]["transcript"][0]["text"] == "hi there"
    cases = [json.loads(x) for x in zf.read(f"{folder}/test_cases.jsonl").splitlines()]
    assert cases[0]["case_id"] == "refund" and cases[0]["runs"]
    for name in ("test_runs.jsonl", "contracts.jsonl", "labels.jsonl"):
        assert f"{folder}/{name}" in zf.namelist()
    r = alice.page(f"/orgs/{alice.org}/export?format=csv&project={alice.pid}")
    zf = zipfile.ZipFile(io.BytesIO(r.content))
    head = zf.read(f"{folder}/calls.csv").decode().splitlines()[0]
    assert head.startswith("id,call_id,stack")
    assert alice.page(f"/orgs/{alice.org}/export?format=xml").status_code == 400
    assert alice.page(f"/orgs/{alice.org}/export?project=nope").status_code == 404
    assert log_rows(app, alice.org)[-1]["action"] == "download.data_export"
    bob = join(app, alice, "bob@acme.test")
    assert bob.page(f"/orgs/{alice.org}/export").status_code == 403


# ------------------------------------------------------------------ SSO (OIDC)

ISSUER = "https://idp.example.test"
CLIENT_ID, CLIENT_SECRET = "hotato-client", "s3cret-value"


class MockIdP:
    """Discovery, keys and token endpoint of an OIDC provider, over an httpx
    MockTransport. ``authorize`` plays the browser's trip through the IdP."""

    def __init__(self, google=False):
        from joserfc.jwk import RSAKey
        self.key = RSAKey.generate_key(2048, parameters={"kid": "k1"})
        self.issuer = "https://accounts.google.com" if google else ISSUER
        self.codes = {}
        self.claims = {}
        self.overrides = {}
        self.token_calls = 0

    def doc(self):
        return {"issuer": self.issuer, "authorization_endpoint": self.issuer + "/authorize",
                "token_endpoint": self.issuer + "/token", "jwks_uri": self.issuer + "/jwks",
                "id_token_signing_alg_values_supported": ["RS256"],
                "token_endpoint_auth_methods_supported": ["client_secret_basic"]}

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/.well-known/openid-configuration"):
            return httpx.Response(200, json=self.doc())
        if path == "/jwks":
            return httpx.Response(200, json={"keys": [self.key.as_dict(private=False)]})
        if path == "/token":
            self.token_calls += 1
            form = parse_qs(request.content.decode())
            basic = base64.b64encode(f"{CLIENT_ID}:{CLIENT_SECRET}".encode()).decode()
            if request.headers.get("authorization") != f"Basic {basic}":
                return httpx.Response(401, json={"error": "invalid_client"})
            code = form.get("code", [""])[0]
            grant = self.codes.pop(code, None)
            if grant is None:
                return httpx.Response(400, json={"error": "invalid_grant"})
            verifier = form.get("code_verifier", [""])[0]
            digest = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            if digest.decode().rstrip("=") != grant["challenge"]:
                return httpx.Response(400, json={"error": "invalid_grant"})
            return httpx.Response(200, json={"access_token": "at", "token_type": "Bearer",
                                             "id_token": self.id_token(grant)})
        return httpx.Response(404)

    def id_token(self, grant):
        from joserfc import jwt
        now = int(dt.datetime.now(dt.timezone.utc).timestamp())
        claims = {"iss": self.issuer, "aud": CLIENT_ID, "iat": now, "exp": now + 300,
                  "nonce": grant["nonce"], **grant["claims"]}
        claims.update(self.overrides)
        return jwt.encode({"alg": "RS256", "kid": "k1"}, claims, self.key)

    def authorize(self, location, **claims):
        """The IdP's half: read the request, sign the person in, send them back."""
        q = {k: v[0] for k, v in parse_qs(urlsplit(location).query).items()}
        assert location.startswith(self.issuer + "/authorize?")
        assert q["response_type"] == "code" and q["code_challenge_method"] == "S256"
        assert q["client_id"] == CLIENT_ID and "openid" in q["scope"].split()
        code = f"code-{len(self.codes)}-{q['state'][:6]}"
        self.codes[code] = {"nonce": q["nonce"], "challenge": q["code_challenge"],
                            "claims": claims}
        return q, f"/sso/callback?code={code}&state={q['state']}"


@pytest.fixture()
def idp(app):
    pytest.importorskip("joserfc")
    p = MockIdP()
    app.state.sso_transport = httpx.MockTransport(p.handler)
    app.state.txt_records = {}
    app.state.txt_resolver = lambda name: app.state.txt_records.get(name, [])
    return p


def setup_sso(app, alice, idp, enable=True, domain="acme.test"):
    assert sec(alice, "/domains", {"domain": domain}).status_code == 303
    with app.state.sessions() as db:
        d = db.scalar(select(m.SsoDomain).where(m.SsoDomain.domain == domain))
    app.state.txt_records[f"_hotato-challenge.{domain}"] = [
        f"hotato-domain-verification={d.token}"]
    assert sec(alice, f"/domains/{d.id}/verify").status_code == 303
    r = sec(alice, "/sso", {"issuer": idp.issuer + "/", "client_id": CLIENT_ID,
                            "client_secret": CLIENT_SECRET, "default_role": "member",
                            "jit": "1"})
    assert r.status_code == 303, r.text
    if enable:
        r = sec(alice, "/sso/test")
        _q, back = idp.authorize(r.headers["location"], sub="alice-sub",
                                 email="alice@acme.test", email_verified=True)
        r = alice.c.get(back)
        assert r.status_code == 200 and "passed" in r.text, r.text
        assert sec(alice, "/sso/state", {"action": "enable"}).status_code == 303


def sso_login(app, idp, login, b=None, **claims):
    b = b or Browser(app)
    r = b.post("/sso", {"email": login}, form_page="/sso")
    assert r.status_code == 303, r.text
    q, back = idp.authorize(r.headers["location"], **{"sub": login + "-sub", "email": login,
                                                      "email_verified": True, **claims})
    assert q["login_hint"] == login
    return b, b.c.get(back)


def test_sso_end_to_end_opens_an_account_and_logs_it(app, alice, idp):
    setup_sso(app, alice, idp)
    page = alice.page(f"/orgs/{alice.org}/security").text
    assert "/sso/callback" in page and "verified" in page and "passed" in page
    carol, r = sso_login(app, idp, "carol@acme.test")
    assert r.status_code == 303 and r.headers["location"] == "/"
    assert carol.c.get("/").headers["location"] == f"/p/{alice.pid}/"
    with app.state.sessions() as db:
        u = db.scalar(select(m.User).where(m.User.email == "carol@acme.test"))
        assert u.pw_hash == oidc.NO_PASSWORD
        mem = db.scalar(select(m.Membership).where(m.Membership.user_id == u.id))
        assert (mem.org_id, mem.role) == (alice.org, "member")
        assert db.scalar(select(m.SsoIdentity)).subject == "carol@acme.test-sub"
        assert db.query(m.SsoLoginState).count() == 0
    row = log_rows(app, alice.org)[-1]
    assert row["action"] == "auth.sign_in" and row["target"]["method"] == "sso"
    assert row["actor_label"] == "carol@acme.test"
    # a second sign-in reuses the account
    sso_login(app, idp, "carol@acme.test")
    with app.state.sessions() as db:
        assert db.query(m.User).filter(m.User.email == "carol@acme.test").count() == 1


def test_sso_refuses_what_it_must(app, alice, idp):
    setup_sso(app, alice, idp)
    # an email on a domain the workspace has not verified
    _b, r = sso_login(app, idp, "carol@acme.test", email="carol@other.test")
    assert r.status_code == 403 and "not a verified domain" in r.text
    # the IdP says the email is not verified
    _b, r = sso_login(app, idp, "dan@acme.test", email_verified=False)
    assert r.status_code in (400, 403) and "not verified" in r.text
    # a token for another client
    idp.overrides = {"aud": "someone-else"}
    _b, r = sso_login(app, idp, "dan@acme.test")
    assert r.status_code == 400 and "another client" in r.text
    # a replayed nonce from another sign-in
    idp.overrides = {"nonce": "not-the-one"}
    _b, r = sso_login(app, idp, "dan@acme.test")
    assert r.status_code == 400 and "refused" in r.text
    idp.overrides = {}
    # a state the browser did not start (login CSRF), and a state used twice
    b = Browser(app)
    r = b.post("/sso", {"email": "dan@acme.test"}, form_page="/sso")
    _q, back = idp.authorize(r.headers["location"], sub="d", email="dan@acme.test")
    other = Browser(app)
    assert "another browser" in other.c.get(back).text
    sealed = b.c.cookies.get(oidc.STATE_COOKIE)      # the server seals it, so replay the browser's own copy
    assert sealed and b.c.get(back).status_code == 303
    b.c.cookies.set(oidc.STATE_COOKIE, sealed)
    assert "expired or was already used" in b.c.get(back).text
    with app.state.sessions() as db:
        assert db.scalar(select(m.User).where(m.User.email == "carol@other.test")) is None
    fails = [r for r in log_rows(app, alice.org) if r["action"] == "auth.sign_in_failed"]
    assert len(fails) == 4 and all(f["target"]["method"] == "sso" for f in fails)


def test_sso_without_jit_needs_an_invite(app, alice, idp):
    setup_sso(app, alice, idp)
    r = sec(alice, "/sso", {"issuer": ISSUER, "client_id": CLIENT_ID, "default_role": "viewer"})
    assert r.status_code == 303
    with app.state.sessions() as db:
        conn = db.get(m.SsoConnection, alice.org)
        assert conn.enabled and not conn.jit and conn.last_test_ok   # same IdP: test kept
    _b, r = sso_login(app, idp, "erin@acme.test")
    assert r.status_code == 403 and "invite" in r.text
    join(app, alice, "erin@acme.test")
    _b, r = sso_login(app, idp, "erin@acme.test")
    assert r.status_code == 303


def test_sso_setup_guards(app, alice, idp):
    r = sec(alice, "/sso", {"issuer": "ftp://x", "client_id": "a", "client_secret": "b"})
    assert r.status_code == 400 and "issuer" in r.text
    r = sec(alice, "/sso", {"issuer": "https://idp.example.test/other", "client_id": "a",
                            "client_secret": "b"})
    assert r.status_code == 400 and "names issuer" in r.text   # discovery mismatch
    setup_sso(app, alice, idp, enable=False)
    r = sec(alice, "/sso/state", {"action": "enable"})
    assert r.status_code == 400 and "Test sign-in" in r.text
    assert Browser(app).post("/sso", {"email": "x@acme.test"},
                             form_page="/sso").status_code == 404
    with app.state.sessions() as db:
        conn = db.get(m.SsoConnection, alice.org)
        assert conn.client_secret_enc and CLIENT_SECRET not in conn.client_secret_enc
    # another workspace cannot claim a domain already verified
    bob = Browser(app)
    bob.pid = bob.signup("bob@else.test", "Else")
    with app.state.sessions() as db:
        bob.org = db.get(m.Project, bob.pid).org_id
    sec(bob, "/domains", {"domain": "ACME.test."})
    with app.state.sessions() as db:
        d = db.scalar(select(m.SsoDomain).where(m.SsoDomain.org_id == bob.org))
    assert d.domain == "acme.test"
    app.state.txt_records["_hotato-challenge.acme.test"].append(
        f"hotato-domain-verification={d.token}")
    r = sec(bob, f"/domains/{d.id}/verify")
    assert r.status_code == 400 and "Another workspace" in r.text
    assert sec(bob, "/domains", {"domain": "not a domain"}).status_code == 400


def test_require_sso_blocks_other_sign_ins_except_owners(app, alice, idp):
    setup_sso(app, alice, idp)
    frank = join(app, alice, "frank@acme.test")
    frank.c.cookies.clear()
    assert sec(alice, "/sso/state", {"action": "enforce"}).status_code == 303
    r = frank.post("/login", {"email": "frank@acme.test", "password": PW})
    assert r.status_code == 303 and r.headers["location"] == "/sso?email=frank%40acme.test"
    r = Browser(app).post("/signup", {"email": "gail@acme.test", "password": PW,
                                      "org_name": "G"}, form_page="/signup")
    assert r.status_code == 303 and r.headers["location"].startswith("/sso?")
    # the owner keeps the password form (break-glass); other domains are untouched
    alice.post("/logout", {}, form_page="/")
    r = alice.post("/login", {"email": "alice@acme.test", "password": PW})
    assert r.status_code == 303 and r.headers["location"] == "/"
    r = Browser(app).post("/login", {"email": "x@else.test", "password": PW})
    assert r.status_code == 401
    # SSO itself still works for frank
    _b, r = sso_login(app, idp, "frank@acme.test", b=frank)
    assert r.status_code == 303
    assert sec(alice, "/sso/state", {"action": "unenforce"}).status_code == 303
    frank.c.cookies.clear()
    assert frank.post("/login", {"email": "frank@acme.test", "password": PW}
                      ).headers["location"] == "/"


def test_google_needs_the_hosted_domain_claim():
    claims = {"email": "a@acme.test", "email_verified": True, "sub": "1"}
    with pytest.raises(oidc.SsoError, match="not managed"):
        oidc.claimed_email(claims, "https://accounts.google.com")
    assert oidc.claimed_email({**claims, "hd": "acme.test"},
                              "https://accounts.google.com") == "a@acme.test"
    assert oidc.claimed_email({"preferred_username": "B@Acme.test", "sub": "1"},
                              ISSUER) == "b@acme.test"
    with pytest.raises(oidc.SsoError, match="no email"):
        oidc.claimed_email({"sub": "1"}, ISSUER)


def test_sso_test_result_is_for_the_owner_who_started_it(app, alice, idp):
    setup_sso(app, alice, idp, enable=False)
    r = sec(alice, "/sso/test")
    _q, back = idp.authorize(r.headers["location"], sub="x", email="zed@else.test")
    r = alice.c.get(back)
    assert r.status_code == 200 and "not a verified domain yet" in r.text
    with app.state.sessions() as db:
        assert db.scalar(select(m.User).where(m.User.email == "zed@else.test")) is None


def test_security_page_without_the_sso_extra(app, alice, monkeypatch):
    monkeypatch.setattr(oidc, "available", lambda: False)
    monkeypatch.setattr(saml, "available", lambda: False)
    page = alice.page(f"/orgs/{alice.org}/security").text
    # customer wording; the pip hint is operator detail and no longer printed on the page
    assert "Single sign-on is not available on this server." in page
    assert "hotato[sso]" not in page and "Retention" in page
    assert Browser(app).c.get("/sso").status_code == 404


def test_login_page_links_to_sso_only_when_the_extra_is_installed(tmp_path, monkeypatch):
    monkeypatch.setattr(oidc, "available", lambda: True)
    page = Browser(make_app(tmp_path)).c.get("/login?next=/p/x").text
    assert 'href="/sso?next=/p/x"' in page and "Sign in with SSO" in page
    monkeypatch.setattr(oidc, "available", lambda: False)
    monkeypatch.setattr(saml, "available", lambda: False)
    assert "Sign in with SSO" not in Browser(make_app(tmp_path)).c.get("/login").text
