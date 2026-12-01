"""OTLP/HTTP trace receiver of the console: ``POST /v1/traces`` with a project
API token.

Point any OpenTelemetry exporter at the console (``OTEL_EXPORTER_OTLP_ENDPOINT``
= the console URL, ``OTEL_EXPORTER_OTLP_HEADERS`` = ``Authorization=Bearer
<project token>``). The token names the project; the body is an OTLP
``ExportTraceServiceRequest`` in JSON or protobuf, optionally gzip-compressed.

Each conversation in the request (otel_voice.group_calls) joins the call it
names when one of its ids matches a call already in the project, or a call an
earlier batch of the same trace was filed under; otherwise a call is created.
The spans are kept on the call (content attributes dropped) and the per-stage
latency (STT, turn detection, LLM, TTS, end to end) is recomputed over every
span the call has received.
"""

from __future__ import annotations

import datetime as dt
import gzip
import zlib
from typing import Any, Dict, List, Optional

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, Response
from markupsafe import Markup, escape
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session as DbSession
from starlette.concurrency import run_in_threadpool

from .. import latency_stages, otel_voice
from ..theme import REPORT as _C
from . import db as m
from . import monitoring, usage
from .deps import ensure_not_suspended
from .security import sha256_hex

MAX_SPANS_PER_CALL = 5000
MAX_CALLS_PER_REQUEST = 500
PROTOBUF = "application/x-protobuf"


# ------------------------------------------------------------------ request

def token_project(request: Request, db: DbSession) -> m.Project:
    """The project of the API token in the bearer header (or
    ``X-Hotato-Token``). The token alone scopes the request."""
    raw = request.headers.get("x-hotato-token") or ""
    auth = request.headers.get("authorization", "")
    if not raw and auth.lower().startswith("bearer "):
        raw = auth[7:]
    raw = raw.strip()
    if not raw:
        raise HTTPException(401, "missing token: send Authorization: Bearer <project API token>")
    tok = db.scalar(select(m.ApiToken).where(m.ApiToken.token_hash == sha256_hex(raw),
                                             m.ApiToken.revoked_at.is_(None)))
    if tok is None:
        raise HTTPException(401, "invalid or revoked token")
    project = db.get(m.Project, tok.project_id)
    if project is None:
        raise HTTPException(404, "not found")
    ensure_not_suspended(request, db, project.org_id)
    now = m.utcnow()
    if tok.last_used_at is None or now - tok.last_used_at > dt.timedelta(minutes=1):
        tok.last_used_at = now
        db.commit()
    return project


async def read_body(request: Request) -> bytes:
    """The request body, decompressed (gzip or deflate), both sides capped at
    the console's body limit."""
    limit = request.app.state.settings.max_body_bytes
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit:
        raise HTTPException(413, f"body larger than {limit} bytes")
    buf = bytearray()
    async for chunk in request.stream():
        buf += chunk
        if len(buf) > limit:
            raise HTTPException(413, f"body larger than {limit} bytes")
    raw = bytes(buf)
    enc = request.headers.get("content-encoding", "").strip().lower()
    if enc in ("", "identity"):
        return raw
    if enc not in ("gzip", "deflate"):
        raise HTTPException(415, f"unsupported content encoding {enc!r}: send gzip or none")
    if enc == "gzip":
        return _inflate(raw, 31, limit, enc)
    try:  # deflate: zlib-wrapped (RFC 1950), else raw (RFC 1951)
        return _inflate(raw, 15, limit, enc)
    except HTTPException as exc:
        if exc.status_code != 400:
            raise
        return _inflate(raw, -15, limit, enc)


def _inflate(raw: bytes, wbits: int, limit: int, enc: str) -> bytes:
    """Decompress every member of ``raw`` (gzip allows several back to back),
    the total capped at ``limit`` bytes."""
    out = bytearray()
    rest = raw
    while True:
        d = zlib.decompressobj(wbits=wbits)
        try:
            out += d.decompress(rest, limit + 1 - len(out))
        except (zlib.error, gzip.BadGzipFile):
            raise HTTPException(400, f"body is not valid {enc}") from None
        if len(out) > limit or d.unconsumed_tail:
            raise HTTPException(413, f"decompressed body larger than {limit} bytes")
        if not d.eof:
            raise HTTPException(400, f"body is truncated {enc}")
        rest = d.unused_data
        if wbits != 31 or not rest:
            if rest:
                raise HTTPException(400, f"body has data after its {enc} stream")
            return bytes(out)


# ------------------------------------------------------------------ ingest

def _utc(ns: int) -> dt.datetime:
    try:
        return dt.datetime.fromtimestamp(ns / 1e9, tz=dt.timezone.utc).replace(tzinfo=None)
    except (OverflowError, OSError, ValueError):
        return m.utcnow()


def _find_call(db: DbSession, project: m.Project, group: dict) -> Optional[m.Call]:
    for cid in group["call_ids"]:
        row = db.scalar(select(m.Call).where(m.Call.project_id == project.id,
                                             m.Call.call_id == cid))
        if row is not None:
            return row
    for tid in group["trace_ids"]:
        pk = db.scalar(select(m.CallTraceId.call_pk).where(
            m.CallTraceId.project_id == project.id, m.CallTraceId.trace_id == tid))
        if pk is not None:
            row = db.get(m.Call, pk)
            if row is not None:
                return row
    return None


def _new_call(db: DbSession, project: m.Project, group: dict, call_id: str) -> m.Call:
    t0, t1 = otel_voice.call_bounds(group["records"])
    started = _utc(t0)
    monitoring.upsert_call(db, project, {
        "call_id": call_id, "stack": group["stack"], "agent_id": group["agent_id"],
        "started_at": started, "scored_at": m.utcnow(),
        "duration_s": round(max(0, t1 - t0) / 1e9, 3), "score": None,
        "incidents": [], "alerts_fired": [], "report_path": None})
    return db.scalar(select(m.Call).where(m.Call.project_id == project.id,
                                          m.Call.call_id == call_id))


def _merge(old: List[dict], new: List[dict]) -> tuple:
    """Spans of both, de-duplicated on (trace id, span id), capped at
    MAX_SPANS_PER_CALL. The resource attributes are not stored per span.
    Returns (spans, added, rejected)."""
    seen = {(s.get("trace_id"), s.get("span_id")) for s in old}
    out = list(old)
    added = rejected = 0
    for s in new:
        key = (s["trace_id"], s["span_id"])
        if key in seen:
            continue
        s = {k: v for k, v in s.items() if k != "resource"}
        if len(out) >= MAX_SPANS_PER_CALL:
            rejected += 1
            continue
        seen.add(key)
        out.append(s)
        added += 1
    return out, added, rejected


def ingest(request: Request, db: DbSession, project: m.Project, doc: dict) -> Dict[str, Any]:
    """File one OTLP export under the project's calls. Returns
    ``{"created", "attached", "calls", "rejected", "message"}``."""
    records = otel_voice.flatten(doc)
    no_trace = [r for r in records if not (r["trace_id"] and r["span_id"])]
    records = [r for r in records if r["trace_id"] and r["span_id"]]
    groups = otel_voice.group_calls(records)
    over = sum(len(g["records"]) for g in groups[MAX_CALLS_PER_REQUEST:])
    groups = groups[:MAX_CALLS_PER_REQUEST]
    plan = []
    for g in groups:
        plan.append((g, _find_call(db, project, g)))
    new_ids = {(g["call_ids"] or g["trace_ids"])[0] for g, row in plan if row is None}
    known = set(db.scalars(select(m.CallUsage.call_id).where(
        m.CallUsage.project_id == project.id,
        m.CallUsage.call_id.in_(sorted(new_ids))))) if new_ids else set()
    # a request that would pass the plan's call allowance is refused whole
    usage.enforce(request, db, project.org_id, "scored_calls", len(new_ids - known))

    created = attached = rejected = 0
    calls: List[str] = []
    now = m.utcnow()
    for g, call in plan:
        if call is None:
            call = _find_call(db, project, g)  # an earlier group of this request
        if call is None:
            call = _new_call(db, project, g, (g["call_ids"] or g["trace_ids"])[0])
            created += 1
            origin = "otlp"
        else:
            origin = None
        row = db.get(m.CallTrace, call.id)
        if row is None:
            row = m.CallTrace(call_pk=call.id, project_id=project.id,
                              origin=origin or "attached", stack=g["stack"], spans=[],
                              latency={}, n_spans=0, received_at=now)
            db.add(row)
            if origin is None:
                attached += 1
        spans, _added, dropped = _merge(list(row.spans or []), g["records"])
        rejected += dropped
        row.spans, row.n_spans, row.updated_at = spans, len(spans), now
        row.latency = otel_voice.latency(spans)
        if row.stack == "otel" and g["stack"] != "otel":
            row.stack = g["stack"]
        if row.origin == "otlp":
            t0, t1 = otel_voice.call_bounds(spans)
            call.started_at = call.ts = _utc(t0)
            call.duration_s = round(max(0, t1 - t0) / 1e9, 3)
            call.agent_id = call.agent_id or g["agent_id"]
        for tid in g["trace_ids"]:
            if db.scalar(select(m.CallTraceId.id).where(
                    m.CallTraceId.project_id == project.id,
                    m.CallTraceId.trace_id == tid)) is None:
                db.add(m.CallTraceId(project_id=project.id, trace_id=tid, call_pk=call.id))
        db.flush()
        calls.append(call.call_id)
    db.commit()
    notes = []
    if no_trace:
        notes.append(f"{len(no_trace)} span(s) without a trace id or span id")
    if rejected:
        notes.append(f"{rejected} span(s) over the {MAX_SPANS_PER_CALL}-span limit of a call")
    if over:
        notes.append(f"{over} span(s) past the first {MAX_CALLS_PER_REQUEST} calls of the "
                     "request; send them in another request")
    rejected += len(no_trace) + over
    return {"created": created, "attached": attached, "calls": calls,
            "rejected": rejected, "message": "; ".join(notes)}


def _parse_and_ingest(request: Request, db: DbSession, project: m.Project, body: bytes,
                      ct: str) -> Dict[str, Any]:
    """Decode and file one request off the event loop. A concurrent request
    that created the same call or trace id first (a unique constraint) makes
    this one start over once, now finding what that request wrote; losing a
    second time is a 503 the exporter retries."""
    doc = otel_voice.parse_request(body, ct)
    try:
        return ingest(request, db, project, doc)
    except IntegrityError:
        db.rollback()
    try:
        return ingest(request, db, project, doc)
    except IntegrityError:
        db.rollback()
        raise HTTPException(503, "a concurrent request is filing the same call; retry",
                            headers={"Retry-After": "1"}) from None


async def receive(request: Request, db: DbSession) -> Response:
    """The ``POST /v1/traces`` handler: the OTLP response in the request's own
    encoding, with ``X-Hotato-Calls-Created`` / ``-Attached`` headers."""
    ct = request.headers.get("content-type", "")
    as_pb = ct.split(";")[0].strip().lower() in (PROTOBUF, "application/protobuf")
    try:
        project = token_project(request, db)  # auth before reading the body
        body = await read_body(request)
        try:
            res = await run_in_threadpool(_parse_and_ingest, request, db, project, body, ct)
        except otel_voice.OtlpError as exc:
            code = 415 if str(exc).startswith("unsupported content type") else 400
            raise HTTPException(code, str(exc)) from None
    except HTTPException as exc:
        return JSONResponse({"code": exc.status_code, "message": exc.detail},
                            status_code=exc.status_code, headers=getattr(exc, "headers", None))
    except usage.PlanLimit as exc:
        return JSONResponse(exc.body(), status_code=402)
    headers = {"X-Hotato-Calls-Created": str(res["created"]),
               "X-Hotato-Calls-Attached": str(res["attached"])}
    if as_pb:
        return Response(otel_voice.encode_partial_success(res["rejected"], res["message"]),
                        media_type=PROTOBUF, headers=headers)
    out: Dict[str, Any] = {}
    if res["rejected"] or res["message"]:
        out["partialSuccess"] = {"rejectedSpans": str(res["rejected"]),
                                 "errorMessage": res["message"]}
    return JSONResponse(out, headers=headers)


# ------------------------------------------------------------------ console views

def call_trace(db: DbSession, call: m.Call) -> Optional[m.CallTrace]:
    return db.get(m.CallTrace, call.id)


def _ms(v: Optional[float]) -> str:
    return "-" if v is None else f"{v:.0f}"


def view(row: Optional[m.CallTrace]) -> Optional[dict]:
    """What the call page card and the trace page show of a call's trace."""
    if row is None:
        return None
    lat = row.latency if isinstance(row.latency, dict) else {}
    stages = []
    for s in lat.get("stages") or []:
        p50, p95 = latency_stages.stage_cells(s)
        stages.append({"key": s["stage"], "label": s["label"], "p50": p50, "p95": p95,
                       "n": s["n"], "excluded": s.get("excluded", 0),
                       "status": s["status"]})
    keys = [k for k, _ in latency_stages.STAGES]
    turns = []
    for t in lat.get("turns") or []:
        st = t.get("stages") or {}
        turns.append({"turn": t["turn"], "start_sec": t["start_sec"],
                      "cells": [_ms((st.get(k) or {}).get("ms")) for k in keys],
                      "bases": [(st.get(k) or {}).get("basis") or "" for k in keys]})
    return {"stages": stages, "turns": turns, "stage_labels": [lab for _, lab in latency_stages.STAGES],
            "recognized": bool(lat.get("recognized")), "message": lat.get("message"),
            "turn_basis": lat.get("turn_basis"), "n_spans": row.n_spans,
            "origin": row.origin, "stack": row.stack, "updated_at": row.updated_at,
            "min_turns": latency_stages.MIN_TURNS}


_ROW_H, _LABEL_W, _VW, _MAX_ROWS = 18, 200, 900, 300


def _fmt(x: float) -> str:
    return f"{x:.1f}"


def waterfall_svg(row: Optional[m.CallTrace]) -> Optional[Markup]:
    """The call's spans on one time axis, one row per span in start order
    (at most 300 rows): name, offset from the first span, and duration."""
    spans = [s for s in (row.spans if row is not None else None) or [] if s.get("start_ns")]
    if not spans:
        return None
    spans.sort(key=lambda s: (s["start_ns"], s.get("name", "")))
    t0, t1 = otel_voice.call_bounds(spans)
    total = max(t1 - t0, 1)
    shown = spans[:_MAX_ROWS]
    pw = _VW - _LABEL_W - 10
    h = _ROW_H * len(shown) + 24
    p = [f'<svg class="tl-svg" viewBox="0 0 {_VW} {h}" width="100%" role="img" '
         f'aria-label="Span waterfall, {len(shown)} of {len(spans)} spans">']
    for i, s in enumerate(shown):
        y = i * _ROW_H
        start = s["start_ns"] - t0
        end = (s.get("end_ns") or s["start_ns"]) - t0
        x = _LABEL_W + pw * start / total
        w = max(pw * (end - start) / total, 1.5)
        color = _C["red"] if s.get("status") == "error" else _C["agent"]
        dur_ms = (end - start) / 1e6
        title = escape(f"{s.get('name', 'span')}: +{start / 1e9:.3f}s, {dur_ms:.1f} ms")
        p.append(f'<g><title>{title}</title>'
                 f'<text x="{_LABEL_W - 8}" y="{y + 13}" fill="{_C["cream"]}" font-size="11" '
                 f'text-anchor="end">{escape(str(s.get("name", "span"))[:32])}</text>'
                 f'<rect x="{_fmt(x)}" y="{y + 4}" width="{_fmt(w)}" height="{_ROW_H - 7}" '
                 f'fill="{color}" rx="2"/></g>')
    y = len(shown) * _ROW_H + 16
    p.append(f'<text x="{_LABEL_W}" y="{y}" fill="{_C["muted"]}" font-size="11">0 s</text>'
             f'<text x="{_VW - 10}" y="{y}" fill="{_C["muted"]}" font-size="11" '
             f'text-anchor="end">{total / 1e9:.2f} s</text></svg>')
    return Markup("".join(p))
