"""The app without the saml extra: it starts, the SAML page says which extra to
install, the SAML routes answer 404, and OpenID Connect settings still work.
Runs with or without python3-saml installed (the extra is switched off here).
Skips cleanly without the cloud extra; no network."""

from __future__ import annotations

import re

import pytest

for _mod in ("fastapi", "sqlalchemy", "jinja2", "argon2", "cryptography", "httpx", "multipart"):
    pytest.importorskip(_mod)

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import select  # noqa: E402

from hotato.cloud import db as m  # noqa: E402
from hotato.cloud import jobs, saml  # noqa: E402
from hotato.cloud.app import create_app  # noqa: E402
from hotato.cloud.config import Settings  # noqa: E402

CSRF_RE = re.compile(r'name="csrf_token" value="([0-9a-f]+)"')


@pytest.fixture()
def owner(tmp_path, monkeypatch):
    monkeypatch.setattr(saml, "available", lambda: False)
    app = create_app(Settings.from_env(secret="test-secret-test-secret-test-secret",
                                       database_url="sqlite://", allow_signup=True,
                                       artifact_dir=str(tmp_path / "art")),
                     job_runner=jobs.InlineJobRunner())
    c = TestClient(app, follow_redirects=False)
    tok = CSRF_RE.search(c.get("/signup").text).group(1)
    r = c.post("/signup", data={"csrf_token": tok, "email": "a@example.com",
                                "password": "correct horse battery", "org_name": "Acme"})
    assert r.status_code == 303
    with app.state.sessions() as db:
        org = db.scalar(select(m.Org.id))
    return c, org


def test_the_page_names_the_extra_to_install(owner):
    c, org = owner
    r = c.get(f"/orgs/{org}/security/saml")
    assert r.status_code == 200 and "hotato[saml]" in r.text


def test_the_security_page_and_health_still_work(owner):
    c, org = owner
    assert c.get(f"/orgs/{org}/security").status_code == 200
    assert c.get("/healthz").status_code == 200


def test_the_sign_on_routes_answer_404(owner):
    c, org = owner
    assert c.get(f"/sso/saml/{org}/start").status_code == 404
    assert c.get(f"/sso/saml/{org}/metadata").status_code == 404
    assert c.post(f"/sso/saml/{org}/acs", data={"SAMLResponse": "x"}).status_code == 404


def test_the_tables_exist_for_an_older_database(owner):
    c, org = owner
    with c.app.state.sessions() as db:
        assert db.scalar(select(saml.SamlConnection)) is None
        assert db.scalar(select(saml.SamlRequest)) is None
        assert db.scalar(select(saml.SamlAssertionSeen)) is None
