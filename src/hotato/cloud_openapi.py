"""The public OpenAPI document for the machine API, served at /api/openapi.json.

Only the versioned machine API (``/api/v1/*``, bearer-token auth) is described.
The browser UI routes, the operator billing API (``/api/admin/v1``) and the
interactive docs pages stay off: nothing here needs a session, and the document
carries no settings, hosts or secrets, only the route shapes.

docs/CLOUD-API.md is generated from this document by
scripts/build_cloud_api_doc.py (``--check`` in CI keeps the two in step).

Serving it is two lines at the end of ``hotato.cloud.app.create_app``::

    from .. import cloud_openapi
    cloud_openapi.install(app)

It lives outside ``hotato.cloud`` so the stdlib-only core never imports it and
the owner of the app factory wires it in.
"""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.responses import JSONResponse

API_VERSION = "v1"
PUBLIC_PREFIX = "/api/v1/"
PATH = "/api/openapi.json"

DESCRIPTION = (
    "The hotato cloud machine API: push test runs and monitor events into a project, "
    "fetch its alert rules, attach call transcripts, and fetch the pinned test set for a CI "
    "gate and report the run back. Every call authenticates with "
    "a project API token (Settings > API tokens) sent as `Authorization: Bearer <token>`; "
    "a token is valid for exactly one project, and a project id it does not own answers "
    "404. No cookies are read, so there is no CSRF surface. Errors are JSON: "
    "`{\"ok\": false, \"error\": ...}`. Versioning and deprecation policy: docs/VERSIONING.md."
)

SECURITY_SCHEME = {
    "type": "http",
    "scheme": "bearer",
    "description": ("A project API token, created under Settings > API tokens and shown "
                    "once. The server stores only its SHA-256 hash."),
}

# The handlers read raw JSON (size-capped, validated by hotato.cloud.schemas), so
# FastAPI cannot infer the bodies; they are declared here.
_JSON = "application/json"
REQUEST_BODIES = {
    ("post", "/api/v1/projects/{pid}/testruns"): (
        "One `hotato.testrun.v1` artifact, as written by `hotato test run` / `hotato suite "
        "run`. Re-posting the same `run_id` replaces the earlier record."),
    ("post", "/api/v1/projects/{pid}/events"): (
        "`hotato.monitorevent.v1` events: one object, or a list of at most 1000. The batch "
        "is all-or-nothing; re-posting a `call_id` updates that call."),
    ("put", "/api/v1/projects/{pid}/calls/{call_id}/transcript"): (
        "`{\"transcript\": [{\"role\": \"caller\"|\"agent\", \"text\", \"t\", \"end\"?}], "
        "\"source\"?}`. A second PUT replaces the transcript."),
    ("post", "/api/v1/projects/{pid}/testset/runs"): (
        "The GitHub Action's report: `{\"run_id\", \"repo\"?, \"ref\"?, \"sha\"?, \"results\": "
        "[{\"id\", \"set\": \"expected-pass\"|\"known-failing\", \"outcome\": \"pass\"|\"fail\"|"
        "\"known-failing\"|\"fixed\"|\"error\", \"expect\"?, \"detail\"?}], \"gates\": [{\"name\", "
        "\"passed\", \"limit_text\"?, \"detail\"?}]}`. The run shows under Tests; re-posting a "
        "`run_id` replaces it."),
}

PARAM_TEXT = {
    "pid": "The project id (shown in Settings). The token must belong to this project.",
    "call_id": "The call id the monitor event was sent with.",
}

COMMON_ERRORS = {
    "401": "Missing, invalid or revoked bearer token.",
    "402": "The organisation is suspended, or the request would pass its plan allowance.",
    "404": "The project (or call) is not one this token can see.",
}
WRITE_ERRORS = {
    "400": "The body is not valid JSON.",
    "413": "The body is larger than the server's limit.",
    "422": "The artifact failed validation; `detail` names the failing field.",
}


def build() -> dict:
    """The document for the routes in ``hotato.cloud.api`` (the /api/v1 router),
    built on a side app so no UI or admin route can leak in."""
    from hotato.cloud import api

    side = FastAPI(title="hotato cloud API", version=API_VERSION,
                   description=DESCRIPTION)
    side.include_router(api.router)
    spec = side.openapi()
    spec["paths"] = {p: ops for p, ops in spec.get("paths", {}).items()
                     if p.startswith(PUBLIC_PREFIX)}
    spec.setdefault("components", {})["securitySchemes"] = {"bearerAuth": SECURITY_SCHEME}
    spec["security"] = [{"bearerAuth": []}]
    for path, ops in spec.get("paths", {}).items():
        for method, op in ops.items():
            body = REQUEST_BODIES.get((method, path))
            if body:
                op["requestBody"] = {"required": True, "description": body,
                                     "content": {_JSON: {"schema": {"type": ["object", "array"]}}}}
            responses = op.setdefault("responses", {})
            extra = dict(COMMON_ERRORS)
            if method in ("post", "put"):
                extra.update(WRITE_ERRORS)
            for code, text in extra.items():
                responses.setdefault(code, {"description": text})
            # FastAPI's generated 422 describes its own parameter validation; this
            # API reports body validation in its own shape instead.
            if method in ("post", "put"):
                responses["422"] = {"description": WRITE_ERRORS["422"]}
            else:
                responses.pop("422", None)
            for p in op.get("parameters") or []:
                p.setdefault("description", PARAM_TEXT.get(p["name"], ""))
    return spec


def install(app: FastAPI) -> None:
    cache: dict = {}

    @app.get(PATH, include_in_schema=False)
    def openapi_json():
        if "spec" not in cache:
            cache["spec"] = build()
        return JSONResponse(cache["spec"])
