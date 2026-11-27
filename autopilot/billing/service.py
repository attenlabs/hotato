"""Cloud Run front end for the Stripe webhook (uvicorn billing.service:app).

  POST /stripe/webhook        verified, idempotent (billing.webhook)
  GET  /orders/<checkout id>  JSON the hotato.dev/thanks page links to: offer, status, invite link
  GET  /healthz

Env: STATE_BUCKET, STRIPE_WEBHOOK_SECRET (Secret Manager, comma-separated for rotation),
HOSTED_APP_URL + HOSTED_ADMIN_TOKEN (optional: no hosted provisioning without them), DRY_RUN.
"""
import os

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

import common
from billing import webhook
from billing.hosted import HostedAdmin

MAX_BODY = 1024 * 1024


def create_app(store=None, hosted=None, secrets=None):
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    store = store or common.Store()
    if hosted is None and os.environ.get("HOSTED_APP_URL") and os.environ.get("HOSTED_ADMIN_TOKEN"):
        hosted = HostedAdmin(os.environ["HOSTED_APP_URL"], os.environ["HOSTED_ADMIN_TOKEN"])
    handler = webhook.Handler(store, hosted)

    @app.post("/stripe/webhook")
    async def stripe_webhook(request: Request):
        body = await request.body()
        if len(body) > MAX_BODY:
            raise HTTPException(413, "body too large")
        status, out = handler.handle_request(
            body, request.headers.get("stripe-signature", ""),
            secrets if secrets is not None else os.environ.get("STRIPE_WEBHOOK_SECRET", ""))
        return JSONResponse(out, status_code=status)

    @app.get("/orders/{session_id}")
    def order(session_id: str):
        view = webhook.order_view(store, session_id)
        if view is None:
            return JSONResponse({"ok": False, "status": "not_found_yet"}, status_code=404,
                                headers={"Cache-Control": "no-store"})
        base = os.environ.get("HOSTED_APP_URL", "").rstrip("/")
        if view.get("invite_path") and base:
            view["invite_url"] = base + view.pop("invite_path")
        return JSONResponse({"ok": True, **view}, headers={"Cache-Control": "no-store"})

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    return app


app = create_app() if os.environ.get("K_SERVICE") else None
