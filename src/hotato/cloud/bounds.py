"""Admission checks. Reject before parsing, allocating a full result or submitting work."""
from __future__ import annotations

import datetime as dt
import re
import threading

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy import select

from . import db as m
from .deps import hold_org


class RequestLimits:
    """Count actual bytes before Starlette parses forms or spools multipart files.
    The recording route has its own streaming cap; do not raise the general cap.
    """
    def __init__(self, app, max_uploads=4, max_exports=4):
        self.app = app
        self.uploads = threading.BoundedSemaphore(max_uploads)
        self.exports = threading.BoundedSemaphore(max_exports)

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            return await self.app(scope, receive, send)
        request = Request(scope)
        settings = request.app.state.settings
        if len(scope.get('query_string', b'')) > settings.max_query_bytes:
            error = f'query larger than {settings.max_query_bytes} bytes'
            return await JSONResponse({'ok': False, 'error': error}, 414)(scope, receive, send)
        path = scope["path"].rstrip("/")
        if request.method == "POST" and re.fullmatch(r"/p/[^/]+/upload", path):
            return await self._admit(self.uploads, "recording uploads", scope, receive, send)
        if request.method == "GET" and path.endswith((".zip", ".csv", ".jsonl", ".ndjson",
                                                      "/export", "/export.json")):
            return await self._admit(self.exports, "exports", scope, receive, send)
        limit = settings.max_body_bytes
        error = f'body larger than {limit} bytes'
        declared = request.headers.get('content-length', '')
        if declared and (not declared.isascii() or not declared.isdigit() or
                         len(declared) > 20 or int(declared) > limit):
            return await JSONResponse({'ok': False, 'error': error}, 413)(scope, receive, send)
        size = 0

        async def limited():
            nonlocal size
            msg = await receive()
            size += len(msg.get('body', b''))
            if size > limit:
                raise HTTPException(413, error)
            return msg

        await self.app(scope, limited, send)

    async def _admit(self, slots, label, scope, receive, send):
        if not slots.acquire(blocking=False):
            return await JSONResponse({"ok": False, "error": f"too many active {label}"},
                                      429, headers={"Retry-After": "5"})(scope, receive, send)
        try:
            return await self.app(scope, receive, send)
        finally:
            slots.release()


def check_repeats(settings, counts):
    """Reject oversized declared counts before constructing even one outcome list."""
    total = 0
    for repeats, passed, actual in counts:
        n = max(1, repeats or 0, passed or 0, actual)
        if n > settings.max_case_repeats:
            raise HTTPException(413, f"at most {settings.max_case_repeats} repeats per case")
        total += n
        if total > settings.max_scan_rows:
            raise HTTPException(413, "run exceeds repeat scan limit")


def check_rows(db, query, limit, label, *, status=413):
    """Probe at most limit+1 qualifying rows; no COUNT or payload materialisation."""
    if limit < 0 or db.execute(query.limit(1).offset(limit)).first() is not None:
        raise HTTPException(status, f'{label}: limit exceeded')


def scenario_room(request, db, ctx, count):
    limit = request.app.state.settings.max_scenarios
    hold_org(db, ctx.org.id)
    check_rows(db, select(m.Scenario.id).where(m.Scenario.project_id == ctx.project.id),
               limit - count, f'project holds at most {limit} scenarios', status=409)


def active_room(settings, db, org_id, *, webhook=False):
    hold_org(db, org_id)
    projects = select(m.Project.id).where(m.Project.org_id == org_id)
    if webhook:
        limit, name = settings.max_active_webhooks, 'webhooks'
        q = select(m.Job.id).where(m.Job.project_id.in_(projects), m.Job.kind == 'webhook',
                                   m.Job.status.in_(('queued', 'running')))
    else:
        limit, name = settings.max_active_runs, 'test runs'
        q = select(m.SimRun.test_run_pk).where(m.SimRun.project_id.in_(projects),
                                               m.SimRun.status.in_(('queued', 'running')))
    check_rows(db, q, limit - 1, f'workspace already has {limit} active {name}', status=429)


def issue_room(request, db, ctx, *, invite=False):
    hold_org(db, ctx.org.id)
    since = m.utcnow() - dt.timedelta(hours=1)
    limit = request.app.state.settings.max_issues_per_hour
    if invite:
        name = 'invitations'
        q = select(m.Invite.id).where(m.Invite.org_id == ctx.org.id, m.Invite.created_at >= since)
    else:
        name = 'API tokens'
        projects = select(m.Project.id).where(m.Project.org_id == ctx.org.id)
        q = select(m.ApiToken.id).where(m.ApiToken.project_id.in_(projects),
                                        m.ApiToken.created_at >= since)
    check_rows(db, q, limit - 1, f'workspace may create {limit} {name} per hour', status=429)


class Budget:
    """Shared allowance, including nested files, checked before writing."""
    def __init__(self, settings):
        self.files = self.rows = settings.max_export_rows
        self.bytes = settings.max_export_bytes

    def charge(self, *, rows=0, size=0):
        if rows > self.rows or size > self.bytes:
            raise HTTPException(413, 'export exceeds row or byte limit; request less data')
        self.rows -= rows
        self.bytes -= size

    def copy_file(self, zf, path, member):
        """Count bytes actually copied, even if the file changes during the read."""
        if not self.files:
            raise HTTPException(413, "export exceeds file limit; request less data")
        self.files -= 1
        # open-ok: regular recording, fixture or contract file under the artifact root
        with open(path, "rb") as src, zf.open(member, "w") as dst:
            while True:
                chunk = src.read(min(65536, self.bytes + 1))
                if not chunk:
                    return
                self.charge(size=len(chunk))
                dst.write(chunk)
