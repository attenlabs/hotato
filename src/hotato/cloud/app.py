"""Application factory."""

from __future__ import annotations

from typing import Callable, Optional

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse
from jinja2 import Environment, PackageLoader, select_autoescape
from starlette.exceptions import HTTPException

from . import (
    admin,
    agents,
    alertroutes,
    api,
    assets,
    billingroutes,
    callroutes,
    connections,
    demo,
    deps,
    emailauth,
    enterprise,
    jobs,
    nav,
    observability,
    oidc,
    plans,
    ratelimit,
    reviewroutes,
    runs,
    settingsroutes,
    simroutes,
    simrun,
    teamroutes,
    trends,
    usage,
    web,
)
from . import db as m
from .config import Settings
from .security import Vault
from .style import APP_CSS, APP_JS

# The page routers by area, included right after web.router in this order.
PAGE_ROUTERS = (callroutes, reviewroutes, alertroutes, simroutes, teamroutes, billingroutes,
                settingsroutes)

CSP = ("default-src 'none'; style-src 'self'; script-src 'self'; img-src 'self' data:; "
       "media-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'; "
       "connect-src 'self'")


def create_app(settings: Optional[Settings] = None, *,
               probe: Optional[Callable] = None,
               executor: Optional[simrun.RunExecutor] = None,
               case_runner: Optional[Callable] = None,
               job_runner: Optional[jobs.JobRunner] = None, **overrides) -> FastAPI:
    """Refuses to build without HOTATO_CLOUD_SECRET (see config.Settings).
    ``executor`` schedules console test runs (default: an in-process thread);
    ``case_runner`` runs one simulated call (default: the shipped engine);
    ``job_runner`` runs background jobs (jobs.py; default: an in-process thread
    pool, or inline when ``executor`` is the inline one)."""
    settings = settings or Settings.from_env(**overrides)
    # The demo's read-only gate sits on the app itself, ahead of every route.
    app = FastAPI(title="hotato cloud", docs_url=None, redoc_url=None, openapi_url=None,
                  dependencies=[Depends(deps.refuse_demo_writes)])
    engine = m.engine_for(settings)
    m.ensure_schema(engine)
    env = Environment(loader=PackageLoader("hotato.cloud", "templates"),
                      autoescape=select_autoescape(["html"]), trim_blocks=True, lstrip_blocks=True)
    env.globals.update(spark=deps.spark, spark_bars=deps.spark_bars, fmt_ts=deps.fmt_ts, fmt_pct=deps.fmt_pct,
                       fmt_num=deps.fmt_num, fmt_dur=deps.fmt_dur, safe_href=deps.safe_href,
                       timeline_svg=deps.timeline_svg, is_demo=deps.is_demo,
                       stack_label=connections.stack_label,
                       email_links=emailauth.links_ready(settings),
                       sso_ready=oidc.available(),
                       nav_groups=nav.groups, help_links=nav.help_links,
                       field_assets=assets.field_assets,
                       request_id=observability.REQUEST_ID.get)
    st = app.state
    st.settings, st.engine, st.sessions = settings, engine, m.make_session_factory(engine)
    st.vault, st.templates = Vault(settings.secret), env
    st.probe = probe or connections.probe
    plans.log_missing_checkout(settings)   # names an unset checkout link in the log, once
    queue = settings.background == "queue"
    st.executor = executor or (simrun.QueueExecutor() if queue else simrun.ThreadExecutor())
    st.case_runner = case_runner or simrun.EngineCaseRunner()
    st.job_runner = job_runner or (jobs.InlineJobRunner()
                                   if isinstance(st.executor, simrun.InlineExecutor)
                                   else jobs.QueueJobRunner() if queue
                                   else jobs.ThreadJobRunner())
    st.agent_cache = agents.AgentListCache()
    web.install_log_redaction()
    observability.configure_logging(settings)
    st.css, st.js = APP_CSS, APP_JS
    trends.install(app)
    @app.exception_handler(deps.LoginRedirect)
    async def _login(request: Request, exc: deps.LoginRedirect):
        if request.url.path.startswith("/api/"):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        from urllib.parse import quote
        return RedirectResponse("/login?next=" + quote(exc.next, safe="/"), status_code=303)

    @app.exception_handler(HTTPException)
    async def _http(request: Request, exc: HTTPException):
        if request.url.path.startswith("/api/"):
            return JSONResponse({"ok": False, "error": exc.detail}, status_code=exc.status_code,
                                headers=getattr(exc, "headers", None))
        return deps.render(request, "error.html", exc.status_code, status=exc.status_code,
                           message=str(exc.detail))

    @app.exception_handler(usage.PlanLimit)
    async def _plan_limit(request: Request, exc: usage.PlanLimit):
        if request.url.path.startswith("/api/"):
            return JSONResponse(exc.body(), status_code=402)
        return deps.render(request, "plan_limit.html", 402, limit=exc,
                           label=plans.METRIC_LABELS[exc.metric])

    app.include_router(runs.router)  # before web: /tests/new ahead of /tests/{run_pk}
    from . import promptgen  # before simroutes: /scenarios/generate ahead of /scenarios/{sid}
    app.include_router(promptgen.router)
    from . import testset  # CI and schedule page, test-set API; before web
    testset.install(app)
    app.include_router(trends.router)
    # The pages, by area. web keeps sign-in, sign-up, home, onboarding,
    # connections, agents, upload, invites and health; each area router after it
    # holds its own pages. No two of them match the same method and path, so
    # their order among themselves never decides a match (test_cloud_routes_stable).
    app.include_router(web.router)
    for area in PAGE_ROUTERS:
        app.include_router(area.router)
    app.include_router(emailauth.router)
    app.include_router(demo.router)
    app.include_router(api.router)
    app.include_router(admin.router)
    from . import access, account, mfa, scim
    app.include_router(mfa.router)
    app.include_router(account.router)
    app.include_router(access.router)
    scim.install(app)        # /scim/v2, with SCIM-shaped errors
    enterprise.install(app)  # SSO, audit log, retention, redaction, export
    try:  # the OpenAPI description of /api/v1, where that module is present
        from .. import cloud_openapi
    except ImportError:
        cloud_openapi = None
    if cloud_openapi is not None:
        cloud_openapi.install(app)
    app.include_router(assets.router)   # last: /static/<field file>, after every named file
    # Outermost to innermost: request id and logs (observability), security
    # headers, the rate limit, then the audit log and SSO enforcement
    # (enterprise.install above). A 429 carries the request id and the security
    # headers, and is refused before the audit or SSO middleware reads the
    # body or the database.
    ratelimit.install(app, settings)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        resp = await call_next(request)
        h = resp.headers
        h.setdefault("Content-Security-Policy", CSP)
        h.setdefault("X-Content-Type-Options", "nosniff")
        h.setdefault("X-Frame-Options", "DENY")
        h.setdefault("Referrer-Policy", "same-origin")
        h.setdefault("Cross-Origin-Opener-Policy", "same-origin")
        if deps.is_https(request):
            h.setdefault("Strict-Transport-Security", "max-age=31536000")
        if not request.url.path.startswith("/static/"):
            h.setdefault("Cache-Control", "no-store")
        return resp

    observability.install(app)  # outermost: every response carries X-Request-ID
    return app
