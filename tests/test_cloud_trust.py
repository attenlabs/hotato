# ruff: noqa: F811  (fixtures imported from test_cloud_enterprise are used by name)
"""hotato cloud, the Security page's data statements: each line comes from the running
settings or the workspace's own policy. Skips cleanly without the cloud extra."""

from __future__ import annotations

import pytest

for _mod in ("fastapi", "sqlalchemy", "jinja2", "argon2", "cryptography", "httpx", "multipart"):
    pytest.importorskip(_mod)

from hotato.cloud import enterprise  # noqa: E402
from hotato.cloud.config import Settings  # noqa: E402
from tests.test_cloud_enterprise import alice, app  # noqa: E402,F401

SECRET = "test-secret-test-secret-test-secret"


def facts(monkeypatch, region=None, **kw):
    if region is None:
        monkeypatch.delenv(enterprise.REGION_ENV, raising=False)
    else:
        monkeypatch.setenv(enterprise.REGION_ENV, region)
    st = Settings.from_env(secret=SECRET, **kw)
    return enterprise.data_facts(st, None, "patterns")


def test_self_hosted_facts_name_the_disk_not_a_cloud(monkeypatch, tmp_path):
    f = facts(monkeypatch, database_url=f"sqlite:///{tmp_path}/d.db", artifact_dir=str(tmp_path))
    where = dict(f["where"])
    assert where["Account data, calls, runs"] == "a SQLite database file on this server"
    assert where["Recordings and contract bundles"] == "a folder on this server's disk"
    assert f["region"] == "" and "Google" not in str(f)


def test_hosted_facts_state_region_and_bucket(monkeypatch, tmp_path):
    f = facts(monkeypatch, region="us-central1", database_url="postgresql://u:p@h/db",
              artifact_dir=str(tmp_path), artifact_bucket="b")
    where = dict(f["where"])
    assert where["Service region"] == "us-central1"
    assert where["Account data, calls, runs"] == "a PostgreSQL database"
    assert where["Recordings and contract bundles"] == "a Cloud Storage bucket"
    # nothing asserted that the settings cannot show
    assert "private" not in str(f) and "Google Cloud" not in str(f) and "encrypted at rest" not in str(f)


def test_retention_and_deletion_read_the_policy_and_settings(app, alice, monkeypatch):
    monkeypatch.delenv(enterprise.REGION_ENV, raising=False)
    page = alice.page(f"/orgs/{alice.org}/security").text
    assert "Where your data lives" in page and "How long it stays" in page
    assert "kept until you delete them" in page and "stored as sent" in page
    st = app.state.settings
    assert f"after {st.delete_grace_days} day" in page
    r = alice.post(f"/orgs/{alice.org}/security/retention",
                   {"calls_days": "30", "recordings_days": "", "transcripts_days": "", "runs_days": ""},
                   form_page=f"/orgs/{alice.org}/security")
    assert r.status_code == 303
    page = alice.page(f"/orgs/{alice.org}/security").text
    assert "deleted after 30 days" in page
    # nothing the code cannot know
    for word in ("SOC", "ISO 27001", "HIPAA", "GDPR", "sub-processor", "subprocessor"):
        assert word not in page
