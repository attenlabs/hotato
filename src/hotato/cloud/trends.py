"""hotato Cloud trends: turn timing over time, per agent, with deploy markers.

One page, ``/p/{pid}/trends``, with period tabs (24 h, 7 d, 30 d, 90 d): reply
P50 and P95, talk-over rate, dead-air rate and slow-reply rate as server-drawn
inline SVG charts (no script, no chart library), a per-agent table that drills
down to the calls, and a marker on every chart for each recorded deploy.

Every figure comes from builder B's read models (``queries.timing_*``) and so
from the engine ``hotato check`` runs; the definitions come from
``timing.glossary()`` and show as the tooltip of every metric.

Deploy markers: the app recorded no deploy or release, so this module owns the
minimal record (:class:`Deploy`, table ``deploys``) and its API, for the REST API
description to list:

    POST   /api/v1/projects/{pid}/deploys        scope ingest
           {"label": "v14 new TTS voice", "at": "2026-12-06T14:02:00Z" (optional,
            default now), "version": "v14" (optional), "agent_id": "..." (optional;
            without it the marker shows on every agent)}      -> 201 {"ok", "id"}
    GET    /api/v1/projects/{pid}/deploys        scope read, newest first, up to 200
    DELETE /api/v1/projects/{pid}/deploys/{id}   scope ingest

A CI step posts one after each release. The page also has a form for it.
"""

from __future__ import annotations

import datetime as dt
import math
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from markupsafe import Markup, escape
from sqlalchemy import DateTime, ForeignKey, String, select
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.orm import Session as DbSession

from hotato.theme import BORDER, INK, MUTED

from . import db as m
from . import queries, timing
from .deps import (
    ProjectCtx,
    csrf_guard,
    get_db,
    member_ctx,
    project_ctx,
    redirect,
    render,
    require_user,
    token_project,
    user_projects,
)

router = APIRouter()

PERIODS = {"24h": "24 hours", "7d": "7 days", "30d": "30 days", "90d": "90 days"}
DEFAULT_PERIOD = "7d"
MAX_LABEL = 120

# Okabe-Ito, lightened where the dark surface needs it (all clear 3:1 on the
# card colour; every series also differs in marker shape and dash, so colour is
# never the only cue).
SKY, ORANGE, VERMILION, PURPLE, GREEN = "#56B4E9", "#E69F00", "#E8703A", "#CC79A7", "#2BC29A"


# ------------------------------------------------------------- deploy records

class Deploy(m.Base):
    """A release of the agent (a prompt, voice, model or code change), recorded
    so the trend charts can mark where a metric moved."""
    __tablename__ = "deploys"
    id: Mapped[str] = m._pk()
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"),
                                            index=True)
    at: Mapped[dt.datetime] = mapped_column(DateTime, index=True)
    label: Mapped[str] = mapped_column(String(MAX_LABEL))
    version: Mapped[Optional[str]] = mapped_column(String(80), nullable=True)
    agent_id: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    source: Mapped[str] = mapped_column(String(20), default="api")
    created_at: Mapped[dt.datetime] = mapped_column(DateTime, default=m.utcnow)


_ready: set = set()


def ensure_table(db: DbSession) -> None:
    """Create the deploys table once per engine when the schema was built before
    this module was imported (a database opened by another entry point)."""
    bind = db.get_bind()
    if id(bind) not in _ready:
        Deploy.__table__.create(bind, checkfirst=True)
        _ready.add(id(bind))


def _parse_at(v: Any, now: dt.datetime) -> dt.datetime:
    if v in (None, ""):
        return now
    if not isinstance(v, str):
        raise ValueError("at must be an ISO 8601 time")
    try:
        t = dt.datetime.fromisoformat(v.strip().replace("Z", "+00:00"))
    except ValueError:
        raise ValueError("at must be an ISO 8601 time, such as 2026-12-06T14:02:00Z")
    if t.tzinfo is not None:
        t = t.astimezone(dt.timezone.utc).replace(tzinfo=None)
    if t > now + dt.timedelta(days=1):
        raise ValueError("at is in the future")
    return t


def add_deploy(db: DbSession, project_id: str, *, label: Any, at: Any = None, version: Any = None,
               agent_id: Any = None, source: str = "api",
               now: Optional[dt.datetime] = None) -> Deploy:
    """Validate and add one marker (the caller commits). ValueError names the field."""
    ensure_table(db)
    now = now or m.utcnow()
    label = label.strip() if isinstance(label, str) else ""
    if not label or len(label) > MAX_LABEL:
        raise ValueError(f"label is required, at most {MAX_LABEL} characters")
    out: Dict[str, Optional[str]] = {}
    for k, v, n in (("version", version, 80), ("agent_id", agent_id, 200)):
        if v in (None, ""):
            out[k] = None
        elif isinstance(v, str) and len(v.strip()) <= n:
            out[k] = v.strip() or None
        else:
            raise ValueError(f"{k} must be a string of at most {n} characters")
    d = Deploy(project_id=project_id, at=_parse_at(at, now), label=label, source=source, **out)
    db.add(d)
    db.flush()
    return d


def deploys_between(db: DbSession, pid: str, start: dt.datetime, end: dt.datetime,
                    agent: Optional[str] = None) -> List[Deploy]:
    """Markers in [start, end], oldest first. With an agent filter: that agent's
    and the project-wide ones (no agent id)."""
    ensure_table(db)
    q = select(Deploy).where(Deploy.project_id == pid, Deploy.at >= start, Deploy.at <= end)
    if agent:
        q = q.where((Deploy.agent_id == agent) | (Deploy.agent_id.is_(None)))
    return list(db.scalars(q.order_by(Deploy.at).limit(200)))


def _deploy_json(d: Deploy) -> dict:
    return {"id": d.id, "at": d.at.strftime("%Y-%m-%dT%H:%M:%SZ"), "label": d.label,
            "version": d.version, "agent_id": d.agent_id, "source": d.source}


@router.post("/api/v1/projects/{pid}/deploys", status_code=201)
async def api_add_deploy(pid: str, request: Request, db: DbSession = Depends(get_db)):
    project = token_project(request, pid, db)
    try:
        body = await request.json()
    except ValueError:
        raise HTTPException(400, "body is not valid JSON")
    if not isinstance(body, dict):
        raise HTTPException(400, "body must be a JSON object")
    try:
        d = add_deploy(db, project.id, label=body.get("label"), at=body.get("at"),
                       version=body.get("version"), agent_id=body.get("agent_id"))
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": "invalid_deploy", "detail": str(exc)},
                            status_code=422)
    db.commit()
    return {"ok": True, **_deploy_json(d)}


@router.get("/api/v1/projects/{pid}/deploys")
def api_list_deploys(pid: str, request: Request, db: DbSession = Depends(get_db)):
    project = token_project(request, pid, db, scope="read")
    ensure_table(db)
    rows = db.scalars(select(Deploy).where(Deploy.project_id == project.id)
                      .order_by(Deploy.at.desc()).limit(200))
    return {"ok": True, "deploys": [_deploy_json(d) for d in rows]}


@router.delete("/api/v1/projects/{pid}/deploys/{deploy_id}")
def api_delete_deploy(pid: str, deploy_id: str, request: Request,
                      db: DbSession = Depends(get_db)):
    project = token_project(request, pid, db)
    ensure_table(db)
    d = db.scalar(select(Deploy).where(Deploy.id == deploy_id, Deploy.project_id == project.id))
    if d is None:
        raise HTTPException(404, "not found")
    db.delete(d)
    db.commit()
    return {"ok": True}


# --------------------------------------------------------------------- series

def period_of(v: Optional[str]) -> str:
    return v if v in PERIODS else DEFAULT_PERIOD


def series(db: DbSession, pid: str, period: str, agent: Optional[str] = None,
           now: Optional[dt.datetime] = None) -> List[Dict[str, Any]]:
    """The period's points, oldest first: hourly for 24 h, daily otherwise. Each
    is {"start", "end", "label", **timing.summarize}; a bucket with no calls has
    ``calls`` 0 and None figures (a gap, never a zero)."""
    now = now or m.utcnow()
    if period == "24h":
        first = (now - dt.timedelta(hours=23)).replace(minute=0, second=0, microsecond=0)
        step, n, fmt = dt.timedelta(hours=1), 24, "%H:00"
        buckets: list = [[] for _ in range(n)]
        for c in queries._timing_calls(db, pid, agent=agent, start=first, now=now):
            i = int((c.ts - first) / step)
            if 0 <= i < n:
                buckets[i].append(timing.call_timing(c))
        pts = [timing.summarize(b) for b in buckets]
    else:
        n = {"7d": 7, "30d": 30, "90d": 90}[period]
        rows = queries.timing_series(db, pid, days=n, agent=agent, now=now)
        first = dt.datetime.strptime(rows[0]["day"], "%Y-%m-%d")
        step, fmt, pts = dt.timedelta(days=1), "%b %d", rows
    out = []
    for i, p in enumerate(pts):
        s = first + step * i
        out.append({**p, "start": s, "end": s + step, "label": s.strftime(fmt),
                    "full": s.strftime("%Y-%m-%d %H:00 UTC" if period == "24h" else "%Y-%m-%d")})
    return out


# ------------------------------------------------------------------- charts

W, H = 480, 250
PAD_L, PAD_R, PAD_T, PAD_B = 46, 14, 34, 30


def _nice_max(hi: float) -> float:
    if hi <= 0:
        return 1.0
    exp = 10 ** math.floor(math.log10(hi))
    for k in (1, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10):
        if hi <= k * exp:
            return k * exp
    return 10 * exp


def _tick(v: float, unit: str) -> str:
    if unit == "%":
        return f"{v * 100:g}%"
    return f"{v:.2f}".rstrip("0").rstrip(".") + (" s" if unit == "s" else "")


def _val(v: Optional[float], unit: str) -> str:
    if v is None:
        return "no data"
    if unit == "%":
        return f"{v * 100:.1f}%"
    return f"{v:.2f} s" if unit == "s" else f"{v:.2f} {unit}"


def _dash(ln: Dict[str, Any]) -> str:
    return f' stroke-dasharray="{ln["dash"]}"' if ln.get("dash") else ""


def _marker(shape: str, x: float, y: float, colour: str) -> str:
    if shape == "square":
        return f'<rect x="{x - 3.5:.1f}" y="{y - 3.5:.1f}" width="7" height="7" fill="{colour}"/>'
    return f'<circle cx="{x:.1f}" cy="{y:.1f}" r="3.5" fill="{colour}"/>'


def chart_svg(points: List[Dict[str, Any]], lines: List[Dict[str, Any]], *, unit: str,
              title: str, deploys: Optional[List[Deploy]] = None) -> Markup:
    """One chart as inline SVG. ``lines``: [{"key", "label", "colour", "dash", "shape"}], each
    key a figure of the points. A gap (None) breaks the line; a day on its own is a
    dot. Every point carries a <title> (its date, calls and values); a deploy marker
    is a dashed vertical rule with a diamond that carries its label."""
    n = len(points)
    pw, ph = W - PAD_L - PAD_R, H - PAD_T - PAD_B
    vals = [p[ln["key"]] for p in points for ln in lines if p.get(ln["key"]) is not None]
    t0, t1 = points[0]["start"], points[-1]["end"]

    def X(i: float) -> float:
        return PAD_L + pw * (i + 0.5) / n

    top = _nice_max(max(vals) * 1.05) if vals else 1.0
    if unit == "%":
        top = min(top, 1.0)  # a share never passes 100%

    def Y(v: float) -> float:
        return PAD_T + ph * (1 - v / top)

    summary = (f"{title}: " + ("no measured calls in this period" if not vals else
               "; ".join(f"{ln['label']} from {_val(next(p[ln['key']] for p in points if p.get(ln['key']) is not None), unit)}"
                         f" to {_val(next(p[ln['key']] for p in reversed(points) if p.get(ln['key']) is not None), unit)}"
                         for ln in lines)))
    o = [f'<svg xmlns="http://www.w3.org/2000/svg" class="tchart" viewBox="0 0 {W} {H}" role="img" width="100%" '
         f'aria-label="{escape(summary)}" font-family="ui-sans-serif,system-ui,sans-serif" font-size="13">']
    # gridlines and y labels
    for k in range(5):
        v = top * k / 4
        y = Y(v)
        o.append(f'<line x1="{PAD_L}" x2="{W - PAD_R}" y1="{y:.1f}" y2="{y:.1f}" stroke="{BORDER}" '
                 f'stroke-width="1"/>')
        o.append(f'<text x="{PAD_L - 6}" y="{y + 4:.1f}" text-anchor="end" fill="{MUTED}">'
                 f'{escape(_tick(v, unit))}</text>')
    # x labels, at most 5
    every = max(1, math.ceil(n / 5))
    for i in range(0, n, every):
        o.append(f'<text x="{X(i):.1f}" y="{H - 8}" text-anchor="middle" fill="{MUTED}">'
                 f'{escape(points[i]["label"])}</text>')
    # legend
    lx = PAD_L
    for ln in lines:
        o.append(f'<line x1="{lx}" x2="{lx + 18}" y1="13" y2="13" stroke="{ln["colour"]}" '
                 f'stroke-width="2.5"{_dash(ln)}/>')
        o.append(_marker(ln.get("shape", "circle"), lx + 9, 13, ln["colour"]))
        o.append(f'<text x="{lx + 24}" y="17" fill="{INK}">{escape(ln["label"])}</text>')
        lx += 36 + 7.5 * len(ln["label"])
    # deploy markers
    for d in deploys or []:
        if not (t0 <= d.at <= t1):
            continue
        x = PAD_L + pw * (d.at - t0) / (t1 - t0)
        tip = f"Deploy {d.label}" + (f" ({d.version})" if d.version else "") + \
              f", {d.at:%Y-%m-%d %H:%M} UTC" + (f", agent {d.agent_id}" if d.agent_id else "")
        o.append(f'<g class="deploy"><title>{escape(tip)}</title>'
                 f'<line x1="{x:.1f}" x2="{x:.1f}" y1="{PAD_T - 4}" y2="{PAD_T + ph}" stroke="{INK}" '
                 f'stroke-width="1.5" stroke-dasharray="4 3" opacity="0.75"/>'
                 f'<path d="M{x:.1f} {PAD_T - 11} l5 5 l-5 5 l-5 -5 z" fill="{INK}"/>'
                 f'<line x1="{x:.1f}" x2="{x:.1f}" y1="{PAD_T - 4}" y2="{PAD_T + ph}" stroke="transparent" '
                 f'stroke-width="12"/></g>')
    # lines: a run of consecutive points is one path; a lone point is a dot
    for ln in lines:
        key, col = ln["key"], ln["colour"]
        run: list = []
        runs = []
        for i, p in enumerate(points):
            if p.get(key) is None:
                if run:
                    runs.append(run)
                run = []
            else:
                run.append((X(i), Y(p[key])))
        if run:
            runs.append(run)
        for r in runs:
            if len(r) > 1:
                d = "M" + " L".join(f"{x:.1f} {y:.1f}" for x, y in r)
                o.append(f'<path d="{d}" fill="none" stroke="{col}" stroke-width="2.5" '
                         f'stroke-linejoin="round" stroke-linecap="round"'
                         f'{_dash(ln)}/>')
        for i, p in enumerate(points):
            if p.get(key) is None:
                continue
            tip = f"{p['full']}: {ln['label']} {_val(p[key], unit)}, {p['calls']} call{'s' if p['calls'] != 1 else ''}"
            o.append(f'<g><title>{escape(tip)}</title>{_marker(ln.get("shape", "circle"), X(i), Y(p[key]), col)}'
                     f'<circle cx="{X(i):.1f}" cy="{Y(p[key]):.1f}" r="9" fill="transparent"/></g>')
    if not vals:
        o.append(f'<text x="{W / 2}" y="{PAD_T + ph / 2}" text-anchor="middle" fill="{MUTED}">'
                 f'No measured calls in this period</text>')
    o.append("</svg>")
    return Markup("".join(o))


PANELS = (
    ("reply", "Reply time", "reply_time",
     [{"key": "reply_p50_s", "label": "P50", "colour": SKY, "shape": "circle"},
      {"key": "reply_p95_s", "label": "P95", "colour": ORANGE, "dash": "6 3", "shape": "square"}], "s"),
    ("talk_over", "Talk-over rate", "talk_over_rate",
     [{"key": "talk_over_rate", "label": "Talk-over", "colour": VERMILION, "shape": "circle"}], "s/min"),
    ("dead_air", "Dead-air rate", "dead_air_rate",
     [{"key": "dead_air_rate", "label": "Calls with dead air", "colour": PURPLE, "shape": "circle"}], "%"),
    ("slow", "Slow-reply rate", "slow_reply_rate",
     [{"key": "slow_reply_rate", "label": "Slow replies", "colour": GREEN, "shape": "circle"}], "%"),
)


def panels(points: List[Dict[str, Any]], deploys: List[Deploy]) -> List[Dict[str, Any]]:
    gl = {g["key"]: g for g in timing.glossary()}
    out = []
    for pid_, title, gkey, lines, unit in PANELS:
        g = gl.get(gkey, {})
        tip = " ".join(x for x in (g.get("definition"), g.get("how")) if x)
        out.append({"id": pid_, "title": title, "tip": tip, "unit": unit,
                    "svg": chart_svg(points, lines, unit=unit, title=title, deploys=deploys)})
    return out


# ---------------------------------------------------------------------- pages

def tiles(summary: Dict[str, Any]) -> List[Dict[str, Any]]:
    """The five headline figures of a timing summary, each with its glossary
    definition as the tooltip: for the overview and agent pages."""
    gl = {g["key"]: g for g in timing.glossary()}

    def tip(k):
        g = gl.get(k, {})
        return " ".join(x for x in (g.get("definition"), g.get("how")) if x)
    s = summary
    return [
        {"label": "Reply P50", "value": _val(s.get("reply_p50_s"), "s"), "tip": tip("reply_p50")},
        {"label": "Reply P95", "value": _val(s.get("reply_p95_s"), "s"), "tip": tip("reply_p95")},
        {"label": "Talk-over rate", "value": _val(s.get("talk_over_rate"), "s/min"),
         "tip": tip("talk_over_rate")},
        {"label": "Dead-air rate", "value": _val(s.get("dead_air_rate"), "%"),
         "tip": tip("dead_air_rate")},
        {"label": "Slow-reply rate", "value": _val(s.get("slow_reply_rate"), "%"),
         "tip": tip("slow_reply_rate")},
    ]


def _agent_rows(db: DbSession, pid: str, period: str, now) -> List[Dict[str, Any]]:
    rows = queries.timing_by_agent(db, pid, since=period, now=now)
    for r in rows:
        r["p50"], r["p95"] = _val(r["reply_p50_s"], "s"), _val(r["reply_p95_s"], "s")
        r["slow"] = _val(r["slow_reply_rate"], "%")
        r["talk"] = _val(r["talk_over_rate"], "s/min")
        r["dead"] = _val(r["dead_air_rate"], "%")
    return rows


@router.get("/p/{pid}/trends")
def trends_page(request: Request, period: str = DEFAULT_PERIOD, agent: str = "",
                ctx: ProjectCtx = Depends(project_ctx), user=Depends(require_user),
                db: DbSession = Depends(get_db)):
    period = period_of(period)
    agent = agent[:200]
    now = m.utcnow()
    pts = series(db, ctx.project.id, period, agent or None, now)
    deploys = deploys_between(db, ctx.project.id, pts[0]["start"], pts[-1]["end"], agent or None)
    summary = queries.timing_summary(db, ctx.project.id, since=period, agent=agent or None, now=now)
    agents = _agent_rows(db, ctx.project.id, period, now)
    return render(request, "trends.html", user=user, ctx=ctx, project=ctx.project, org=ctx.org,
                  section="trends", projects=user_projects(db, user), periods=PERIODS,
                  period=period, agent=agent, panels=panels(pts, deploys), points=pts,
                  deploys=deploys, summary=summary, tiles=tiles(summary), agents=agents,
                  glossary=[g for g in timing.glossary() if g["key"] in _GLOSSARY_SHOWN],
                  added=request.query_params.get("added") == "1",
                  bad=request.query_params.get("bad", "")[:200])


_GLOSSARY_SHOWN = {"reply_time", "reply_p50", "reply_p95", "slow_reply", "talk_over",
                   "talk_over_rate", "dead_air", "dead_air_rate", "slow_reply_rate"}


@router.post("/p/{pid}/trends/deploys", dependencies=[Depends(csrf_guard)])
def trends_add_deploy(request: Request, label: str = Form(""), at: str = Form(""),
                      version: str = Form(""), agent_id: str = Form(""),
                      ctx: ProjectCtx = Depends(member_ctx), db: DbSession = Depends(get_db)):
    base = f"/p/{ctx.project.id}/trends"
    try:
        add_deploy(db, ctx.project.id, label=label, at=at.strip() or None, version=version,
                   agent_id=agent_id, source="manual")
    except ValueError as exc:
        return redirect(base + "?bad=" + str(exc).replace(" ", "+")[:150])
    db.commit()
    return redirect(base + "?added=1")


CSS = f"""
.tabs{{display:flex;flex-wrap:wrap;gap:6px;margin:0 0 14px}}
.tabs a{{padding:7px 14px;border-radius:9px;border:1px solid {BORDER};color:{MUTED};text-decoration:none}}
.tabs a[aria-current=page]{{color:{INK};background:#1c2128;border-color:{MUTED}}}
.charts{{display:grid;gap:14px;grid-template-columns:repeat(auto-fit,minmax(min(100%,430px),1fr));margin-bottom:16px}}
.charts .card{{margin:0}}
.charts h2 abbr,.tiles abbr,th abbr{{text-decoration:underline dotted;cursor:help}}
.tchart{{display:block;width:100%;height:auto;max-width:100%}}
.tiles{{display:grid;gap:10px;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));margin:0 0 16px}}
.tiles .stat .v{{font-size:22px}}
.tiles a{{color:inherit;text-decoration:none;display:block}}
.tiles+p,.mono{{overflow-wrap:anywhere}}
.dl dt{{font-weight:650;margin-top:8px}}.dl dd{{margin:0;color:{MUTED}}}
.depform{{display:grid;gap:8px 12px;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));align-items:end}}
"""


@router.get("/static/trends.css")
def trends_css():
    return PlainTextResponse(CSS, media_type="text/css",
                             headers={"Cache-Control": "public, max-age=3600"})


# --------------------------------------------------- helpers for other pages

def install(app) -> None:
    """Called once by create_app: template globals for pages owned elsewhere
    (the agents list and agent page), each with a session of its own so the page
    code does not change."""
    def agent_timing(pid: str, since: str = "7d") -> Dict[Optional[str], Dict[str, Any]]:
        with app.state.sessions() as db:
            return {r["agent_id"]: r for r in _agent_rows(db, pid, period_of(since), None)}

    def timing_tiles(pid: str, agent: Optional[str] = None, since: str = "7d") -> List[Dict[str, Any]]:
        with app.state.sessions() as db:
            return tiles(queries.timing_summary(db, pid, since=period_of(since),
                                                agent=agent or None))
    app.state.templates.globals.update(agent_timing=agent_timing, timing_tiles=timing_tiles,
                                       timing_overview_tiles=tiles)
