"""The hosted machine API's OpenAPI document (hotato.cloud_openapi) and the
reference page generated from it (scripts/build_cloud_api_doc.py)."""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

for _mod in ("fastapi", "sqlalchemy", "jinja2", "argon2", "cryptography", "httpx"):
    pytest.importorskip(_mod)

from fastapi.testclient import TestClient  # noqa: E402

from hotato import cloud_openapi  # noqa: E402
from hotato.cloud.app import create_app  # noqa: E402
from hotato.cloud.config import Settings  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SECRET = "openapi-test-secret-openapi-test-secret"


def test_document_covers_only_the_v1_machine_api():
    spec = cloud_openapi.build()
    paths = set(spec["paths"])
    assert paths == {
        "/api/v1/projects/{pid}/testruns",
        "/api/v1/projects/{pid}/events",
        "/api/v1/projects/{pid}/rules",
        "/api/v1/projects/{pid}/calls/{call_id}/transcript",
        # the GitHub Action's three routes: the pinned set, its bundles, the run it reports
        "/api/v1/projects/{pid}/testset",
        "/api/v1/projects/{pid}/testset/bundle.zip",
        "/api/v1/projects/{pid}/testset/runs",
    }
    assert spec["components"]["securitySchemes"]["bearerAuth"]["scheme"] == "bearer"
    assert spec["security"] == [{"bearerAuth": []}]
    for ops in spec["paths"].values():
        for op in ops.values():
            assert "401" in op["responses"]


def test_served_without_a_session_and_carries_no_secret():
    app = create_app(Settings.from_env(secret=SECRET, database_url="sqlite://"))
    cloud_openapi.install(app)
    resp = TestClient(app).get(cloud_openapi.PATH)
    assert resp.status_code == 200
    body = resp.text
    assert SECRET not in body
    assert "/api/admin" not in body
    assert json.loads(body)["info"]["version"] == cloud_openapi.API_VERSION


def test_reference_page_is_current():
    proc = subprocess.run(
        [sys.executable, os.path.join(ROOT, "scripts", "build_cloud_api_doc.py"), "--check"],
        capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
