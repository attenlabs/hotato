"""Cloud Run front end (uvicorn billing.service:app).

  POST /stripe/webhook                verified, idempotent (billing.webhook)
  GET  /orders/<checkout id>          order state for the hotato.dev/thanks page (CORS: SITE_ORIGIN)
  POST /orders/<checkout id>/uploads  {name, size} -> signed resumable upload for one recording
  POST /orders/<checkout id>/done     {repo, stack} -> uploads complete, scoring starts
  GET  /r/<release token>/<file>      report.html or bundle.zip of a released sprint (private URL)
  GET  /healthz, /health

Env: STATE_BUCKET, SPRINT_BUCKET, SITE_ORIGIN (default https://hotato.dev),
GCP_PROJECT. Secrets (env first, else read from Secret Manager at run time, so an empty secret
never blocks a deploy): stripe-webhook-secret (comma-separated for rotation),
hosted-admin-token with HOSTED_APP_URL (optional), stripe-billing-key with OVERAGE_PRICE_IDS (optional). SPRINT_PRICE_ID (billing.webhook). DRY_RUN. Kill switch flags/billing-kill: 503 on every write.
"""
import os
import time

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse

import common
from billing import blobs as blobs_mod
from billing import sprint, webhook
from billing.hosted import HostedAdmin

MAX_BODY = 1024 * 1024
NO_STORE = {"Cache-Control": "no-store"}


def create_app(store=None, hosted=None, secrets=None, blobs=None):
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(CORSMiddleware,
                       allow_origins=[os.environ.get("SITE_ORIGIN", "https://hotato.dev")],
                       allow_methods=["GET", "POST"], allow_headers=["content-type"])
    store = store or common.Store()
    hosted_url = os.environ.get("HOSTED_APP_URL", "")
    if hosted is None and hosted_url:
        token = common.read_secret("hosted-admin-token")
        if token:
            hosted = HostedAdmin(hosted_url, token)
    handler = webhook.Handler(store, hosted)
    box = {"blobs": blobs, "whsec": None, "whsec_at": 0.0}

    def webhook_secrets():
        """Env STRIPE_WEBHOOK_SECRET, else Secret Manager stripe-webhook-secret; re-read every
        5 minutes so a rotated secret is picked up without a redeploy."""
        if secrets is not None:
            return secrets
        if box["whsec"] is None or time.time() - box["whsec_at"] > 300:
            box["whsec"], box["whsec_at"] = common.read_secret("stripe-webhook-secret") or "", time.time()
        return box["whsec"]

    def get_blobs():
        if box["blobs"] is None:
            box["blobs"] = blobs_mod.from_env()
        return box["blobs"]

    def open_for_writes():
        if store.exists(webhook.KILL_KEY):
            raise HTTPException(503, "paused; try again later")

    async def small_json(request):
        body = await request.body()
        if len(body) > 4096:
            raise HTTPException(413, "body too large")
        try:
            import json
            data = json.loads(body or b"{}")
        except ValueError:
            raise HTTPException(400, "body is not JSON")
        if not isinstance(data, dict):
            raise HTTPException(400, "body must be a JSON object")
        return data

    def base(request):
        return os.environ.get("BILLING_PUBLIC_URL") or str(request.base_url).rstrip("/")

    @app.post("/stripe/webhook")
    async def stripe_webhook(request: Request):
        body = await request.body()
        if len(body) > MAX_BODY:
            raise HTTPException(413, "body too large")
        status, out = handler.handle_request(
            body, request.headers.get("stripe-signature", ""),
            webhook_secrets())
        return JSONResponse(out, status_code=status)

    @app.get("/orders/{sid}")
    def order(sid: str, request: Request):
        v = sprint.view(store, get_blobs(), sid, base(request), hosted_url)
        if v is None:
            return JSONResponse({"ok": False, "status": "not_found_yet"}, status_code=404,
                                headers=NO_STORE)
        return JSONResponse({"ok": True, **v}, headers=NO_STORE)

    @app.post("/orders/{sid}/uploads")
    async def upload(sid: str, request: Request):
        open_for_writes()
        b = await small_json(request)
        try:
            out = sprint.request_upload(store, get_blobs(), sid, b.get("name"), b.get("size"))
        except sprint.NotFound:
            raise HTTPException(404, "no such order")
        except sprint.Refused as exc:
            raise HTTPException(409, str(exc))
        return JSONResponse({"ok": True, **out}, headers=NO_STORE)

    @app.post("/orders/{sid}/done")
    async def done(sid: str, request: Request):
        open_for_writes()
        b = await small_json(request)
        try:
            o = sprint.mark_done(store, get_blobs(), sid, b.get("repo"), b.get("stack"))
        except sprint.NotFound:
            raise HTTPException(404, "no such order")
        except sprint.Refused as exc:
            raise HTTPException(409, str(exc))
        return JSONResponse({"ok": True, "status": o["status"]}, headers=NO_STORE)

    @app.get("/r/{token}/{name}")
    def released(token: str, name: str):
        if name not in sprint.REVIEW_FILES:
            raise HTTPException(404, "not found")
        sid = sprint.resolve_release(store, token)
        if sid is None:
            raise HTTPException(404, "not found")
        url = get_blobs().signed_get(sprint.review_prefix(sid) + name, ttl_s=600,
                                     filename=f"hotato-sprint-{name}")
        return RedirectResponse(url, status_code=303, headers={**NO_STORE,
                                                               "Referrer-Policy": "no-referrer"})

    @app.get("/health")  # Cloud Run reserves /healthz on run.app; external checks use this
    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    return app


app = create_app() if os.environ.get("K_SERVICE") else None
