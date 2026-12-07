"""Server-rendered HTML for the five workspace views, in the report house style.

MIRRORS ``hotato.report``'s visual system rather than reinventing it: it imports
that module's colour tokens (``_C``), HTML escaper (``_esc``) and finished
stylesheet fragments (``_CSS`` + the per-feature CSS blocks) so a workspace page
and a conversation report read as one product -- warm-charcoal ground, cream
text, ember accent, monospace for every number, and the same green/red/ember
PASS/FAIL/INCONCLUSIVE semantics. Those imports are wrapped in a defensive
fallback so this module keeps working even if the (separately-owned) report
internals shift; the fallback reproduces the same tokens.

Every renderer takes a model dict from :mod:`hotato.serve.data` and returns an
HTML string. NO renderer computes a number -- it only formats the honest
per-dimension data the data layer produced (no blended score can be introduced
here). All artifact/user text is escaped with ``_esc``; trace text honours the
``text_redacted`` flag so redacted spans never leak into the page.
"""
from __future__ import annotations

import html as _html
import json
import time as _time
from typing import Any, List, Optional
from urllib.parse import quote as _quote
from urllib.parse import urlencode as _urlencode

from .pin import PIN_REVIEW_DEPTH as _PIN_DEPTH

# --- house style, imported from the report with a same-look fallback ---------
try:
    from ..report import (
        _ASSERTIONS_CSS as _ASSERTIONS_CSS,
    )
    from ..report import (
        _C as _C,
    )
    from ..report import (
        _CONVERSATION_CSS as _CONVERSATION_CSS,
    )
    from ..report import (
        _CSS as _REPORT_CSS,
    )
    from ..report import (
        _SCORECARD_CSS as _SCORECARD_CSS,
    )
    from ..report import (
        _TRACE_CSS as _TRACE_CSS,
    )
    from ..report import (
        _TRANSCRIPT_CSS as _TRANSCRIPT_CSS,
    )
    from ..report import (
        _esc as _esc,
    )
    _HAVE_REPORT = True
except Exception:  # pragma: no cover - report is a hard sibling; fallback is belt-and-braces
    _HAVE_REPORT = False
    # ``report`` is the usual source; the palette itself lives one level
    # further down in ``theme``, so the fallback reads the same values rather
    # than restating them.
    from ..theme import REPORT as _C

    def _esc(x) -> str:
        return _html.escape("" if x is None else str(x))

    _REPORT_CSS = (
        ":root{color-scheme:dark}*{box-sizing:border-box}"
        "body{margin:0;background:%(bg)s;color:%(cream)s;"
        "font-family:ui-sans-serif,system-ui,-apple-system,'Segoe UI',Roboto,sans-serif;"
        "font-size:15px;line-height:1.5}"
        ".mono{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}"
        ".wrap{max-width:980px;margin:0 auto;padding:28px 20px 56px}"
        ".card{background:%(card)s;border:1px solid %(line)s;border-radius:16px;"
        "padding:18px 20px;margin-bottom:18px}"
        ".pill{background:%(card2)s;border:1px solid %(line)s;border-radius:999px;"
        "padding:3px 11px;font-size:12px;color:%(muted)s}"
        ".chip{color:%(on_accent)s;font-weight:800;font-size:12.5px;letter-spacing:0.06em;"
        "padding:5px 12px;border-radius:8px}.chip.small{padding:2px 9px;font-size:11px;border-radius:6px}"
        ".foot{margin-top:26px;border-top:1px solid %(line)s;padding-top:18px;"
        "color:%(cream)s;font-size:13px}"
    ) % _C
    _TRACE_CSS = _TRANSCRIPT_CSS = _CONVERSATION_CSS = _SCORECARD_CSS = _ASSERTIONS_CSS = ""


# Extra CSS for the workspace chrome (nav tabs, matrix, clusters, health) --
# built from the SAME _C tokens so it stays inside the house palette. The report
# is 860px-wide single-column; the workspace tables are wider, so `.wrap` is
# widened here and dense tables scroll inside their own overflow container.
_WORKSPACE_CSS = ("""
.wrap{max-width:1040px}
.wsbar{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin:2px 0 4px}
.wsbar .pill b{color:%(cream)s;font-weight:600}
nav.tabs{display:flex;flex-wrap:wrap;gap:2px;border-bottom:1px solid %(line)s;
 margin:14px 0 22px}
nav.tabs a{color:%(muted)s;text-decoration:none;font-size:13.5px;font-weight:600;
 padding:9px 14px;border-bottom:2px solid transparent;margin-bottom:-1px}
nav.tabs a:hover{color:%(cream)s}
nav.tabs a.active{color:%(cream)s;border-bottom-color:%(ember)s}
h2.vh{font-size:18px;font-weight:700;margin:0 0 4px}
.vsub{color:%(muted)s;font-size:13px;margin:0 0 14px}
.grid{display:flex;flex-wrap:wrap;gap:10px 22px}
.kv{display:flex;flex-direction:column;gap:2px;min-width:120px}
.kv .k{font-size:11.5px;color:%(muted)s;text-transform:lowercase}
.kv .v{font-size:16px;font-weight:650;
 font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
.flag{display:inline-block;background:%(card2)s;border:1px solid %(ember)s;
 color:%(ember)s;border-radius:6px;padding:1px 8px;font-size:11px;
 font-weight:700;margin-left:8px}
.dash{color:%(muted)s;font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
.tablewrap{overflow-x:auto;padding-bottom:4px}
table.ws{border-collapse:collapse;font-size:12.5px;width:100%%}
table.ws th{text-align:left;color:%(muted)s;font-weight:600;font-size:11.5px;
 padding:7px 14px 7px 0;border-bottom:1px solid %(line)s;white-space:nowrap}
table.ws td{text-align:left;padding:7px 14px 7px 0;border-bottom:1px solid %(card2)s;
 vertical-align:top}
table.ws td.mono,table.ws th.mono{
 font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
.dimrow{display:flex;flex-wrap:wrap;gap:5px}
.dimtag{display:inline-flex;align-items:center;gap:5px;background:%(card2)s;
 border:1px solid %(line)s;border-radius:6px;padding:1px 6px;font-size:10.5px;
 color:%(muted)s}
.dot{width:8px;height:8px;border-radius:50%%;display:inline-block}
.rel{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:12px}
form.filters{display:flex;flex-wrap:wrap;gap:8px;align-items:flex-end;margin:0 0 16px}
form.filters label{display:flex;flex-direction:column;gap:3px;font-size:11px;
 color:%(muted)s}
form.filters input,form.filters select{background:%(card2)s;color:%(cream)s;
 border:1px solid %(line)s;border-radius:7px;padding:5px 8px;font-size:12.5px;
 font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
form.filters button{background:%(ember)s;color:%(on_accent)s;border:none;border-radius:7px;
 padding:6px 14px;font-size:12.5px;font-weight:700;cursor:pointer}
.clbar{display:inline-block;height:12px;border-radius:4px;background:%(ember)s;
 opacity:0.85;vertical-align:-1px}
.cldim{color:%(muted)s;font-size:11.5px;margin:2px 0 0 0}
.members{margin:8px 0 0;padding-left:18px;color:%(cream)s;font-size:12px}
.members a{color:%(agent)s}
.hseries{margin:10px 0 4px}
.hbar-row{display:flex;align-items:center;gap:8px;margin:3px 0;font-size:12px}
.hbar-day{min-width:92px;color:%(muted)s;
 font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
.hbar{display:inline-block;height:11px;border-radius:3px;background:%(red)s;opacity:0.8}
.nohist{color:%(muted)s;font-size:12px;font-style:italic;margin:4px 0}
.notice{background:%(card2)s;border:1px solid %(line)s;border-left:3px solid %(ember)s;
 border-radius:10px;padding:10px 13px;font-size:12.5px;color:%(cream)s;margin:6px 0}
.dg{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:11px;
 color:%(muted)s;word-break:break-all}
.dg a{color:%(agent)s}
.origin.real{color:%(caller)s}.origin.simulated{color:%(agent)s}
/* origin badge: inline-block so the padded pill always wraps its label (no clip),
   real and simulated carry distinct track colours and always dark, legible text */
.cvchip{display:inline-block;line-height:1.5;vertical-align:1px;white-space:nowrap;
 color:%(on_accent)s;font-weight:800;margin-left:6px}
.cvchip.origin.real,.cvchip.origin.simulated,.cvchip.origin.muted{color:%(on_accent)s}
section.card.conversation .cvorigin{display:flex;align-items:center;gap:2px}
a.drill{color:%(agent)s;text-decoration:none}a.drill:hover{text-decoration:underline}
.tiles{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:10px}
.tile{background:%(card2)s;border:1px solid %(line)s;border-radius:10px;padding:9px 11px;
 font-size:12px}
.tile .td{color:%(muted)s;font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
 font-size:11.5px;margin-bottom:4px}
.tile .tv{font-size:17px;font-weight:650;
 font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace}
.tile.nodata{opacity:0.75}
.nodata-txt{color:%(muted)s;font-style:italic}
form.reviewform{display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin-top:6px;
 font-size:12px}
form.reviewform input,form.reviewform select{background:%(card2)s;color:%(cream)s;
 border:1px solid %(line)s;border-radius:7px;padding:4px 7px;font-size:12px}
form.reviewform button{background:%(ember)s;color:%(on_accent)s;border:none;
 border-radius:7px;padding:5px 12px;font-size:12px;font-weight:700;cursor:pointer}
""") % _C


_STATUS_COLOR = {"PASS": "green", "FAIL": "red", "INCONCLUSIVE": "ember",
                 "ERROR": "red", "NOT_RUN": "muted", "UNAVAILABLE": "muted",
                 # console score states: SCORED means the scorer ran, ember for
                 # a first-class refusal -- NOT_SCORABLE never reads as OK
                 "SCORED": "green", "NOT_SCORABLE": "ember"}

# The top tabs, ordered as one product: live calls first, their per-day
# trends and the human review queue, then the suite's CI history, the failure groupings, the shareable records, and the ship gate
# (R10). The scenario matrix, the conversation inspector, a single call, and a
# single record are drill-ins.
_TABS = (
    ("/local", "Your results"),
    ("/calls", "Calls"),
    ("/trends", "Trends"),
    ("/monitor", "Monitor"),
    ("/alerts", "Alerts"),
    ("/review", "Review"),
    ("/health", "Suite health"),
    ("/clusters", "Failure clusters"),
    ("/records", "Failure records"),
    ("/", "Release readiness"),
)


# =========================================================================
# atoms
# =========================================================================

def _status_chip(status: Optional[str]) -> str:
    """A semantic PASS/FAIL/INCONCLUSIVE chip in the report palette; a muted dash
    when a dimension carries no evaluation (honest 'no data', not a fake pass)."""
    if not status:
        return '<span class="dash">-</span>'
    color = _C.get(_STATUS_COLOR.get(status, "muted"), _C["muted"])
    return f'<span class="chip small" style="background:{color}">{_esc(status)}</span>'


def _dot(status: Optional[str]) -> str:
    color = _C.get(_STATUS_COLOR.get(status or "", "muted"), _C["muted"])
    return f'<span class="dot" style="background:{color}"></span>'


def _origin_bg(origin: Optional[str]) -> str:
    """Badge background for a conversation origin. Real uses the human-track
    colour, simulated the machine-track colour, so the two never read as one
    bucket; anything unspecified stays muted. Text on all three is dark."""
    if origin == "real":
        return _C["caller"]
    if origin == "simulated":
        return _C["agent"]
    return _C["muted"]


def _dim_row(per_dim: dict) -> str:
    """The five dimensions as compact coloured tags (never combined)."""
    tags = []
    for d in ("outcome", "policy", "conversation", "speech", "reliability"):
        st = per_dim.get(d)
        tags.append(f'<span class="dimtag">{_dot(st)}{_esc(d)}</span>')
    return '<div class="dimrow">' + "".join(tags) + "</div>"


def _pct(x: Optional[float]) -> str:
    return "-" if x is None else f"{x * 100:.0f}%"


def _reliability_cell(rel: Optional[dict]) -> str:
    if not rel or rel.get("reps", 0) == 0:
        return '<span class="dash">-</span>'
    reps = rel["reps"]
    scored = rel.get("scored", 0)
    passed = rel.get("passed", 0)
    flag = '<span class="flag">low sample, N=%d</span>' % reps if reps < 2 else ""
    passk = "pass^%d ✓" % scored if rel.get("pass_all") else "pass^%d ✗" % scored
    rate = _pct(rel.get("rate"))
    return (f'<span class="mono">{passed}/{scored} pass · {rate}</span> '
            f'<span class="mono" style="color:{_C["muted"]}">({passk})</span>{flag}')


def _drill(conversation_id: str, label: Optional[str] = None) -> str:
    cid = _esc(conversation_id)
    return f'<a class="drill" href="/conversation/{cid}">{_esc(label or conversation_id)}</a>'


# =========================================================================
# page scaffold
# =========================================================================

def _active_attr(href, active):
    """The active-tab attribute, kept OUT of the f-string expression: an f-string
    expression part cannot include a backslash on Python < 3.12 (PEP 701)."""
    return ' class="active"' if href == active else ""


def page(title: str, active: str, body: str, *, workspace: str) -> str:
    """Assemble a full, self-contained HTML document: all CSS inline (report
    fragments + workspace chrome), no external request, the report's ember logo
    + header, the four-tab nav, the view body, and the read-only footer."""
    css = (_REPORT_CSS + _TRACE_CSS + _TRANSCRIPT_CSS + _CONVERSATION_CSS
           + _SCORECARD_CSS + _ASSERTIONS_CSS + _WORKSPACE_CSS)
    tabs = "".join(
        f'<a href="{href}"{_active_attr(href, active)}>{_esc(label)}</a>'
        for href, label in _TABS
    )
    return (
        "<!doctype html>\n<html lang=\"en\"><head>"
        "<meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        "<meta name=\"referrer\" content=\"no-referrer\">"
        f"<title>{_esc(title)} · hotato workspace</title>"
        f"<style>{css}</style></head><body><div class=\"wrap\">"
        "<header class=\"top\" style=\"display:flex;align-items:flex-start;gap:14px;"
        f"border-bottom:1px solid {_C['line']};padding-bottom:16px;margin-bottom:8px\">"
        f"<div class=\"logo\" style=\"width:30px;height:30px;border-radius:9px;"
        f"background:{_C['ember']};flex:none;margin-top:2px\"></div>"
        "<div><div class=\"h1\" style=\"font-size:22px;font-weight:700;margin:0\">"
        "hotato workspace</div>"
        f"<div class=\"wsbar\"><span class=\"pill\">workspace <b>{_esc(workspace)}</b></span>"
        "<span class=\"pill\">self-hosted · read-only</span></div></div></header>"
        f"<nav class=\"tabs\">{tabs}</nav>"
        f"{body}{_footer()}"
        "</div></body></html>"
    )


def _footer() -> str:
    return (
        '<div class="foot">'
        '<div class="fline"><b>Self-hosted.</b> Every view reads your workspace '
        'with SELECTs; the two write actions are pin-to-contract on a call\'s '
        'candidate moments, which writes a contract the same way '
        '<span class="mono">hotato pin</span> does, and a review label a person '
        'submits from the review queue (one JSON file per label). Both land '
        'in the append-only audit log.</div>'
        '<div class="fline" style="color:%s">No telemetry, no external calls. '
        'Evidence (audio, traces, evaluations) stays on this machine. Every '
        'dimension is scored separately; there is no combined number.</div>'
        '</div>' % _C["muted"]
    )


# =========================================================================
# View 0 -- Your results (what check / scan / pin wrote in this folder)
# =========================================================================

def _sev_chip(severity: Optional[str]) -> str:
    """An incident severity chip: CRITICAL in the FAIL colour, WARNING in the
    INCONCLUSIVE colour."""
    sev = (severity or "").upper()
    if not sev:
        return '<span class="dash">-</span>'
    tone = "FAIL" if sev == "CRITICAL" else "INCONCLUSIVE"
    color = _C.get(_STATUS_COLOR.get(tone, "muted"), _C["muted"])
    return f'<span class="chip small" style="background:{color}">{_esc(sev)}</span>'


def _secs(x: Any) -> str:
    try:
        return "%.2f s" % float(x)
    except (TypeError, ValueError):
        return "n/a"


def render_local_results(m: dict) -> str:
    """The calls, incidents, scan summaries and pinned contracts that
    ``hotato check``, ``scan`` and ``pin`` wrote in the folder the viewer was
    started from. Read-only; every number is the one the command printed."""
    where = _esc(m.get("results_dir"))
    parts = ['<h2 class="vh">Your results</h2>',
             '<p class="vsub">What <span class="mono">hotato check</span>, '
             '<span class="mono">hotato scan</span> and <span class="mono">hotato '
             'pin</span> wrote in <span class="mono">%s</span> (its <span class="mono">'
             '%s/</span> and <span class="mono">%s/</span> folders). Start '
             '<span class="mono">hotato ui</span> from another folder, or pass '
             '<span class="mono">--results DIR</span>, to see that one.</p>'
             % (where, _esc(m.get("output_dir")), _esc(m.get("contracts_dir")))]

    calls = m.get("calls") or []
    scans = m.get("scans") or []
    contracts = m.get("contracts") or []
    if not (calls or scans or contracts):
        parts.append('<div class="notice">Nothing checked in this folder yet. Run '
                     '<span class="mono">hotato check ./call.wav</span> (or '
                     '<span class="mono">hotato check --demo</span>), '
                     '<span class="mono">hotato scan ./calls</span>, then '
                     '<span class="mono">hotato pin apx-&lt;id&gt;</span> here and '
                     'reload this page.</div>')
        return "".join(parts)

    parts.append('<div class="cldim" style="margin-bottom:10px">'
                 f'<span class="mono">{len(calls)}</span> call(s) &middot; '
                 f'<span class="mono">{m.get("incident_count", 0)}</span> incident(s) '
                 f'&middot; <span class="mono">{len(scans)}</span> scan(s) &middot; '
                 f'<span class="mono">{len(contracts)}</span> pinned contract(s)</div>')

    if calls:
        parts.append('<section class="card"><div class="cvsub">Calls and incidents'
                     '</div><div class="tablewrap"><table class="ws"><thead><tr>'
                     '<th>call</th><th>incidents</th><th>at</th><th>what happened</th>'
                     '</tr></thead><tbody>')
        for c in calls:
            cid = _esc(c.get("id"))
            report = c.get("report")
            link = (f' <a class="drill" href="/local/report/{_quote(report)}">report</a>'
                    if report else "")
            head = (f'<td class="mono" rowspan="{max(1, len(c["incidents"]))}">'
                    f'{cid}{link}<div class="cldim">{_esc(c.get("source"))}</div>'
                    f'<div class="cldim">{c["critical"]} critical, {c["warning"]} '
                    'warning</div>'
                    + (f'<div class="cldim mono">{_esc(c["pin_command"])}</div>'
                       if c.get("pin_command") else "")
                    + '</td>')
            if not c["incidents"]:
                parts.append(f'<tr>{head}<td colspan="3">no incidents</td></tr>')
                continue
            for i, inc in enumerate(c["incidents"]):
                parts.append(
                    '<tr>' + (head if i == 0 else "")
                    + f'<td>{_sev_chip(inc.get("severity"))} '
                    f'<span class="mono">{_esc(inc.get("kind"))}</span>'
                    f'<div class="cldim mono">{_esc(inc.get("id"))}</div></td>'
                    f'<td class="mono" style="white-space:nowrap">'
                    f'{_secs(inc.get("t_sec"))}</td>'
                    f'<td>{_esc(inc.get("detail"))}</td></tr>')
        parts.append('</tbody></table></div></section>')

    if scans:
        parts.append('<section class="card"><div class="cvsub">Folder scans</div>'
                     '<div class="tablewrap"><table class="ws"><thead><tr>'
                     '<th>scan</th><th>folder</th><th>health</th></tr></thead><tbody>')
        for sc in scans:
            report = sc.get("report")
            link = (f' <a class="drill" href="/local/report/{_quote(report)}">report</a>'
                    if report else "")
            parts.append(
                f'<tr><td class="mono">{_esc(sc.get("id"))}{link}'
                f'<div class="cldim">{_esc(sc.get("recorded_at"))}</div></td>'
                f'<td class="mono">{_esc(sc.get("directory"))}</td>'
                f'<td>{_esc(sc.get("headline"))}</td></tr>')
        parts.append('</tbody></table></div></section>')

    if contracts:
        parts.append('<section class="card"><div class="cvsub">Pinned contracts '
                     '(<span class="mono">hotato prove --contracts contracts</span> '
                     're-checks them)</div><div class="tablewrap"><table class="ws">'
                     '<thead><tr><th>contract</th><th>expect</th>'
                     '<th>when pinned</th><th>measured when pinned</th></tr></thead>'
                     '<tbody>')
        for k in contracts:
            passed = k.get("passed_when_pinned")
            status = None if passed is None else ("PASS" if passed else "FAIL")
            parts.append(
                f'<tr><td class="mono">{_esc(k.get("id"))}'
                f'<div class="cldim">{_esc(k.get("dir"))}</div></td>'
                f'<td class="mono">{_esc(k.get("expect"))}</td>'
                f'<td>{_status_chip(status)}<div class="cldim">'
                f'{_esc(k.get("created_at"))}</div></td>'
                f'<td class="mono">talk-over {_secs(k.get("talk_over_sec"))}, '
                f'time to yield {_secs(k.get("seconds_to_yield"))}</td></tr>')
        parts.append('</tbody></table></div></section>')
    return "".join(parts)


# =========================================================================
# View 1 -- Release readiness
# =========================================================================

def render_release_readiness(m: dict) -> str:
    cur_rel = m.get("current_release")
    cur = m["current"]
    parts = ['<h2 class="vh">Release readiness</h2>',
             '<p class="vsub">The pre-ship home screen: does the current release '
             'clear its required suites, and what changed since the last one? '
             'Each dimension is scored on its own. Drill into the per-scenario '
             'grid on the <a class="drill" href="/scenarios">scenario matrix'
             '</a>.</p>']

    if not cur_rel:
        parts.append('<div class="notice">No releases recorded yet in this '
                     'workspace. Your own checks are on <a class="drill" '
                     'href="/local">Your results</a>; gate a release on them with '
                     '<span class="mono">hotato prove --contracts contracts</span>.'
                     '</div>')
        return "".join(parts)

    sparse = ('<span class="flag">low sample, N=%d</span>' % cur["sample_n"]
              if cur.get("sparse") else "")
    parts.append('<section class="card">')
    parts.append('<div class="grid">')
    parts.append(_kv("current release", cur_rel["release_id"], mono=True))
    if cur_rel.get("model"):
        parts.append(_kv("model", cur_rel["model"], mono=True))
    parts.append(_kv("scenarios", str(cur["scenarios"])))
    parts.append(_kv("runs", str(cur["runs"])))
    parts.append(_kv("conversations", str(cur["conversations"]), raw_suffix=sparse))
    parts.append(_kv("inconclusive", str(cur["inconclusive_total"])))
    parts.append('</div>')

    # failures BY DIMENSION (never summed into one number)
    parts.append('<div class="cvsub" style="margin-top:16px">failures by '
                 'dimension</div><div class="dimrow">')
    for d in ("outcome", "policy", "conversation", "speech", "reliability"):
        c = cur["dim_counts"][d]
        st = None
        if c["FAIL"]:
            st = "FAIL"
        elif c["INCONCLUSIVE"] and not c["PASS"]:
            st = "INCONCLUSIVE"
        elif c["PASS"]:
            st = "PASS"
        parts.append(
            f'<span class="dimtag">{_dot(st)}{_esc(d)} '
            f'<span class="mono">{c["PASS"]}P/{c["FAIL"]}F/{c["INCONCLUSIVE"]}I</span></span>')
    parts.append('</div>')

    # origin split -- real and simulated ALWAYS separate
    osplit = cur["origin_split"]
    parts.append('<div class="cvsub" style="margin-top:16px">origin split '
                 '(never merged)</div><div class="dimrow">')
    for origin, n in osplit.items():
        cls = origin if origin in ("real", "simulated") else "muted"
        parts.append(f'<span class="dimtag"><span class="origin {_esc(cls)}">'
                     f'{_esc(origin)}</span> <span class="mono">{n}</span></span>')
    parts.append('</div>')
    parts.append('</section>')

    # required suites completeness
    parts.append('<section class="card"><div class="ctitle" '
                 'style="font-size:15px;font-weight:650;margin-bottom:8px">'
                 'Required suites</div>')
    req = m.get("required_suites") or []
    if not req:
        parts.append('<div class="cldim">No suites are marked '
                     '<span class="mono">required_for_release</span>.</div>')
    else:
        parts.append('<div class="tablewrap"><table class="ws"><thead><tr>'
                     '<th>suite</th><th>coverage</th><th>inconclusive policy</th>'
                     '<th>status</th></tr></thead><tbody>')
        for s in req:
            st = "PASS" if s["complete"] else "INCONCLUSIVE"
            parts.append(
                f'<tr><td class="mono">{_esc(s["suite_id"])}</td>'
                f'<td class="mono">{s["covered"]}/{s["scenarios"]} scenarios run</td>'
                f'<td class="mono">{_esc(s.get("inconclusive_policy"))}</td>'
                f'<td>{_status_chip(st)}</td></tr>')
        parts.append('</tbody></table></div>')
    parts.append('</section>')

    # new-vs-fixed since previous release
    parts.append('<section class="card"><div class="ctitle" '
                 'style="font-size:15px;font-weight:650;margin-bottom:8px">'
                 'Since previous release</div>')
    if not m.get("comparable_to_previous"):
        parts.append('<div class="cldim">No previous release to compare against.</div>')
    else:
        prev = m.get("previous_release") or {}
        parts.append('<div class="cldim" style="margin-bottom:8px">baseline: '
                     f'<span class="mono">{_esc(prev.get("release_id"))}</span> '
                     '&middot; compared per (scenario, dimension).</div>')
        parts.append(_change_list("New failures (regressions)", m["new_failures"], "FAIL"))
        parts.append(_change_list("Fixed since previous", m["fixed"], "PASS"))
    parts.append('</section>')

    return "".join(parts)


def _change_list(title: str, items: List[dict], status: str) -> str:
    if not items:
        return f'<div class="cldim">{_esc(title)}: none.</div>'
    rows = "".join(
        f'<li>{_status_chip(status)} <span class="mono">{_esc(i["scenario_id"])}</span> '
        f'&middot; <span class="rel">{_esc(i["dimension"])}</span></li>'
        for i in items
    )
    return (f'<div class="cvsub" style="margin-top:10px">{_esc(title)} '
            f'<span class="mono">({len(items)})</span></div>'
            f'<ul class="members">{rows}</ul>')


def _kv(label: str, value: str, *, mono: bool = False, raw_suffix: str = "") -> str:
    """A key/value tile. ``value`` is escaped; ``raw_suffix`` is appended as raw
    HTML (for pre-built markup like a low-sample flag) after the escaped value."""
    cls = "v mono" if mono else "v"
    return (f'<div class="kv"><span class="k">{_esc(label)}</span>'
            f'<span class="{cls}">{_esc(value)}{raw_suffix}</span></div>')


# =========================================================================
# View 2 -- Scenario matrix
# =========================================================================

def render_scenario_matrix(m: dict) -> str:
    f = m["filters"]
    parts = ['<h2 class="vh">Scenario matrix</h2>',
             '<p class="vsub">Scenarios &times; current/previous release, each '
             'dimension scored on its own, plus reliability (pass^k where a '
             'scenario has repetitions).</p>']

    # filter form (GET, query-param driven)
    parts.append(
        '<form class="filters" method="get" action="/scenarios">'
        f'<label>agent<input name="agent" value="{_esc(f.get("agent") or "")}" '
        'placeholder="agent id"></label>'
        f'<label>release<input name="release" value="{_esc(f.get("release") or "")}" '
        'placeholder="release id"></label>'
        f'<label>suite<input name="suite" value="{_esc(f.get("suite") or "")}" '
        'placeholder="suite id"></label>'
        '<label>status<select name="status">'
        + _opt("", f.get("status")) + _opt("PASS", f.get("status"))
        + _opt("FAIL", f.get("status")) + _opt("INCONCLUSIVE", f.get("status"))
        + '</select></label>'
        '<button type="submit">filter</button></form>'
    )

    parts.append('<div class="cldim" style="margin-bottom:10px">current: '
                 f'<span class="rel">{_esc(m.get("current_release"))}</span> '
                 f'&middot; previous: <span class="rel">{_esc(m.get("previous_release"))}</span> '
                 f'&middot; <span class="mono">{m["row_count"]}</span> scenarios</div>')

    if not m["rows"]:
        parts.append('<div class="notice">No scenarios match. Add scenarios with '
                     '<span class="mono">hotato test new NAME</span> or clear the '
                     'filters.</div>')
        return "".join(parts)

    parts.append('<div class="tablewrap"><table class="ws"><thead><tr>'
                 '<th>scenario</th><th>dimensions (current)</th><th>reliability</th>'
                 '<th>prev</th><th>agents</th></tr></thead><tbody>')
    for row in m["rows"]:
        cur = row["current"]
        prev = row["previous"]
        prev_agg = _status_chip(prev["aggregate"]) if prev.get("release_id") else '<span class="dash">-</span>'
        agents = ", ".join(_esc(a) for a in cur.get("agents") or []) or '<span class="dash">-</span>'
        goal = f'<div class="cldim">{_esc(row.get("goal"))}</div>' if row.get("goal") else ""
        parts.append(
            f'<tr><td class="mono">{_esc(row["scenario_id"])}{goal}</td>'
            f'<td>{_dim_row(cur["per_dim"])}</td>'
            f'<td>{_reliability_cell(cur.get("reliability"))}</td>'
            f'<td>{prev_agg}</td>'
            f'<td class="mono">{agents}</td></tr>')
    parts.append('</tbody></table></div>')
    return "".join(parts)


def _opt(value: str, current: Optional[str]) -> str:
    sel = " selected" if (current or "") == value else ""
    label = value or "(any)"
    return f'<option value="{_esc(value)}"{sel}>{_esc(label)}</option>'


# =========================================================================
# View 3 -- Conversation inspector
# =========================================================================

def render_conversation_inspector(m: dict) -> str:
    conv = m["conversation"]
    parts = [f'<h2 class="vh">Conversation <span class="mono">{_esc(conv["conversation_id"])}</span></h2>',
             '<p class="vsub">One conversation: its evidence manifest, '
             'transcript, trace, per-dimension evaluations and reviewer decisions. '
             'Every verdict links back to its source artifact.</p>']

    origin = m.get("origin") or "unspecified"
    ocls = origin if origin in ("real", "simulated") else "muted"
    parts.append('<section class="card conversation">')
    parts.append(f'<div class="cvorigin">origin '
                 f'<span class="cvchip origin {_esc(ocls)}" '
                 f'style="background:{_origin_bg(origin)}">{_esc(origin)}</span></div>')
    # lineage + digests (drill-to-evidence targets)
    parts.append('<table class="cvtab"><tbody>')
    parts.append(_cvrow("agent", conv.get("agent_id")))
    if m.get("run"):
        parts.append(_cvrow("run", m["run"].get("run_id")))
        parts.append(_cvrow("seed", m["run"].get("seed")))
        parts.append(_cvrow("provider route", m["run"].get("provider_route")))
    if m.get("scenario"):
        parts.append(_cvrow("scenario", m["scenario"].get("scenario_id")))
        parts.append(_cvrow("goal", m["scenario"].get("goal")))
    if m.get("release"):
        parts.append(_cvrow("release", m["release"].get("release_id")))
    parts.append(_cvrow_digest("artifact digest", m.get("artifact_digest")))
    parts.append(_cvrow("capture receipt", conv.get("capture_receipt")))
    parts.append('</tbody></table>')

    # manifest origin/provenance if the artifact resolved
    ev = m.get("evidence_status")
    man = m.get("manifest")
    if ev == "resolved" and isinstance(man, dict):
        parts.append('<div class="cvsub">artifact manifest '
                     '(<span class="mono">conversation.v1</span>, digest-bound)</div>')
        parts.append('<table class="cvtab"><tbody>')
        morigin = man.get("origin") or {}
        parts.append(_cvrow("manifest origin.kind", morigin.get("kind")))
        if morigin.get("provider"):
            parts.append(_cvrow("provider", morigin.get("provider")))
        if morigin.get("caller"):
            parts.append(_cvrow("caller", morigin.get("caller")))
        if isinstance(morigin.get("simulator"), dict):
            sim = morigin["simulator"]
            parts.append(_cvrow("simulator", json.dumps(sim, sort_keys=True)))
        for name, ref in (man.get("artifacts") or {}).items():
            sha = (ref or {}).get("sha256")
            parts.append('<tr><td>%s</td><td>%s</td></tr>' % (
                _esc(name + " sha256"), _digest_link(sha)))
        parts.append('</tbody></table>')
    elif ev == "unresolved":
        parts.append('<div class="notice">A conversation artifact digest is '
                     'bound to this row, but the artifact is not present in this '
                     'workspace\'s store, so transcript and trace cannot be '
                     'shown. (Evidence is refused, never fabricated.)</div>')
    else:
        parts.append('<div class="cldim">No conversation artifact is bound to '
                     'this row yet.</div>')
    parts.append('</section>')

    # per-dimension scorecard from evaluations (no blend)
    parts.append(_inspector_scorecard(m.get("evaluations") or [],
                                      m.get("assertion_runs") or []))

    # transcript (redaction respected)
    parts.append(_render_transcript(m.get("transcript")))
    # trace (respect text_redacted -> [redacted])
    parts.append(_render_trace(m.get("trace")))

    return "".join(parts)


def _cvrow(label: str, value: Any) -> str:
    if value in (None, ""):
        return ""
    return f'<tr><td>{_esc(label)}</td><td class="mono">{_esc(value)}</td></tr>'


def _cvrow_digest(label: str, digest: Optional[str]) -> str:
    if not digest:
        return ""
    return f'<tr><td>{_esc(label)}</td><td>{_digest_link(digest)}</td></tr>'


def _digest_link(digest: Optional[str]) -> str:
    """A digest rendered as a link to the raw evidence blob (drill-to-evidence).
    Only 64-hex digests become links; anything else renders as opaque text."""
    if isinstance(digest, str) and len(digest) == 64 and all(
            c in "0123456789abcdef" for c in digest):
        return f'<span class="dg"><a href="/evidence/{digest}">{digest}</a></span>'
    return f'<span class="dg">{_esc(digest)}</span>'


def _inspector_scorecard(evals: List[dict], assertion_runs: List[dict]) -> str:
    """The five-dimension scorecard for one conversation: per-dimension
    evaluation verdicts with rationale/citations, plus the deterministic vs
    model-judged assertion lanes kept visibly separate (invariant 2). No
    dimension is combined with another."""
    parts = ['<section class="card"><div class="scnote">Per-dimension results. '
             'Deterministic checks and model-judged/advisory results are shown in '
             'separate lanes; each dimension stands on its own.</div>'
             '<div class="scorecard">']
    by_dim = {d: [] for d in ("outcome", "policy", "conversation", "speech", "reliability")}
    other = []
    for e in evals:
        (by_dim[e["dimension"]] if e.get("dimension") in by_dim else other).append(e)
    ar_by_dim = {}
    for a in assertion_runs:
        ar_by_dim.setdefault(a.get("dimension"), []).append(a)

    for d in ("outcome", "policy", "conversation", "speech", "reliability"):
        ev = by_dim.get(d) or []
        ars = ar_by_dim.get(d) or []
        if not ev and not ars:
            parts.append(f'<div class="scdim"><div class="schead">'
                         f'<span class="scname">{_esc(d)}</span>'
                         f'<span class="sccounts">no evaluation</span></div></div>')
            continue
        parts.append('<div class="scdim"><div class="schead">'
                     f'<span class="scname">{_esc(d)}</span>'
                     f'<span class="sccounts mono">{_dim_counts_text(ev + ars)}</span></div>')
        for e in ev:
            parts.append(_eval_card(e))
        for a in ars:
            parts.append(_assertion_run_card(a))
        parts.append('</div>')

    for e in other:
        parts.append(_eval_card(e))
    parts.append('</div></section>')
    return "".join(parts)


def _dim_counts_text(items: List[dict]) -> str:
    c = {"PASS": 0, "FAIL": 0, "INCONCLUSIVE": 0}
    for i in items:
        if i.get("status") in c:
            c[i["status"]] += 1
    return f'{c["PASS"]} pass / {c["FAIL"]} fail / {c["INCONCLUSIVE"]} inconclusive'


def _eval_card(e: dict) -> str:
    refs = e.get("evidence_refs")
    cites = _render_citations(refs)
    reviews = e.get("reviews") or []
    rv = ""
    if reviews:
        items = "".join(
            f'<li><span class="mono">{_esc(r.get("reviewer"))}</span>: '
            f'{_esc(r.get("decision"))}'
            + (f' &middot; {_esc(r.get("rationale"))}' if r.get("rationale") else "")
            + f' <span class="cldim">[{_esc(r.get("adjudication_state") or "review")}]</span></li>'
            for r in reviews)
        rv = f'<ul class="members">{items}</ul>'
    prov = e.get("provenance")
    prov_html = ""
    if prov:
        prov_html = (f'<div class="jprov mono">provenance: '
                     f'{_esc(json.dumps(prov, sort_keys=True) if not isinstance(prov, str) else prov)}</div>')
    return (
        '<div class="acard">'
        '<div class="achead"><div>'
        f'<span class="kindtag mono">{_esc(e.get("evaluator_id") or "evaluation")}</span> '
        f'<span class="mono aid">{_esc(e.get("evaluation_id"))}</span></div>'
        f'{_status_chip(e.get("status"))}</div>'
        f'{cites}{prov_html}{rv}</div>'
    )


def _assertion_run_card(a: dict) -> str:
    lane = "deterministic" if a.get("deterministic") else "model-judged / advisory"
    reason = f'<div class="asrtreason">{_esc(a.get("reason"))}</div>' if a.get("reason") else ""
    cites = _render_citations(a.get("evidence_refs"))
    return (
        '<div class="acard">'
        '<div class="achead"><div>'
        f'<span class="kindtag mono">{_esc(a.get("kind") or "assertion")}</span> '
        f'<span class="mono aid">{_esc(a.get("assertion_id"))}</span> '
        f'<span class="detflag mono">{_esc(lane)}</span></div>'
        f'{_status_chip(a.get("status"))}</div>'
        f'{reason}{cites}</div>'
    )


def _render_citations(refs: Any) -> str:
    """Render evaluation/assertion evidence refs as drill-to-evidence links: a
    64-hex ref becomes a link to the raw blob; other refs render as text so the
    citation is always visible."""
    if not refs:
        return ""
    items = refs if isinstance(refs, list) else [refs]
    out = []
    for r in items:
        if isinstance(r, dict):
            out.append('<span class="dg">' + _esc(json.dumps(r, sort_keys=True)) + '</span>')
        else:
            s = str(r)
            # accept "sha256:<hex>" or bare hex
            hexpart = s.split(":")[-1]
            out.append(_digest_link(hexpart) if (len(hexpart) == 64 and all(
                c in "0123456789abcdef" for c in hexpart)) else f'<span class="dg">{_esc(s)}</span>')
    return '<div class="jcite">evidence: ' + " · ".join(out) + "</div>"


def _render_transcript(transcript: Any) -> str:
    """Transcript panel in the report style. Segments may be a list of
    ``{start,end,text}`` (or ``{t0,t1,text}``) or a dict wrapping ``segments``.
    A segment flagged ``redacted`` shows ``[redacted]`` rather than its text."""
    segs = _transcript_segments(transcript)
    if segs is None:
        return ('<section class="card"><div class="cvsub">transcript</div>'
                '<div class="cldim">No transcript artifact bound to this '
                'conversation.</div></section>')
    if not segs:
        return ('<section class="card"><div class="cvsub">transcript</div>'
                '<div class="cldim">Transcript present but empty.</div></section>')
    rows = []
    for s in segs:
        t0 = s.get("start", s.get("t0"))
        t1 = s.get("end", s.get("t1"))
        stamp = ""
        if t0 is not None:
            stamp = f'{_fmt_t(t0)}-{_fmt_t(t1)}' if t1 is not None else _fmt_t(t0)
        redacted = s.get("redacted") or s.get("text_redacted")
        text = "[redacted]" if redacted else (s.get("text") or "")
        spk = f'<span class="tt mono">{_esc(s.get("speaker"))}</span> ' if s.get("speaker") else ""
        rows.append(f'<div class="trow"><span class="tt mono">{_esc(stamp)}</span>'
                    f'{spk}<span class="tx">{_esc(text)}</span></div>')
    return ('<details class="card transcript" open><summary>transcript</summary>'
            '<div class="tnote">Context for the evaluation, not itself a score.</div>'
            f'<div class="trows">{"".join(rows)}</div></details>')


def _transcript_segments(transcript: Any) -> Optional[list]:
    if transcript is None:
        return None
    if isinstance(transcript, dict):
        for key in ("segments", "utterances", "turns"):
            if isinstance(transcript.get(key), list):
                return transcript[key]
        return []
    if isinstance(transcript, list):
        return transcript
    return []


def _fmt_t(x: Any) -> str:
    try:
        return f"{float(x):.2f}s"
    except (TypeError, ValueError):
        return _esc(x)


def _render_trace(trace: Any) -> str:
    """Trace-span table in the report style. Honours ``text_redacted`` on any
    span (renders ``[redacted]`` for that span's text/detail) so redacted
    content never reaches the page."""
    spans = _trace_spans(trace)
    if spans is None:
        return ('<section class="card"><div class="cvsub">trace</div>'
                '<div class="cldim">No trace artifact bound to this '
                'conversation.</div></section>')
    if not spans:
        return ('<section class="card"><div class="cvsub">trace</div>'
                '<div class="anempty">No spans in this trace.</div></section>')
    rows = []
    for sp in spans:
        redacted = sp.get("text_redacted")
        detail = "[redacted]" if redacted else _span_detail(sp)
        rows.append(
            '<tr>'
            f'<td>{_esc(sp.get("type") or sp.get("kind") or "")}</td>'
            f'<td>{_esc(sp.get("name") or "")}</td>'
            f'<td>{_esc(_span_time(sp, "start"))}</td>'
            f'<td>{_esc(_span_time(sp, "end"))}</td>'
            f'<td>{_esc(detail)}</td></tr>')
    return ('<details class="card trace" open><summary>trace (context, not a score)</summary>'
            '<div class="tnote">Tool/turn events. Redacted spans show '
            '<span class="mono">[redacted]</span>.</div>'
            '<div class="anwrap"><table class="tracetab mono"><thead><tr>'
            '<th>span</th><th>name</th><th>start</th><th>end</th><th>detail</th>'
            f'</tr></thead><tbody>{"".join(rows)}</tbody></table></div></details>')


def _trace_spans(trace: Any) -> Optional[list]:
    if trace is None:
        return None
    if isinstance(trace, dict):
        for key in ("spans", "events"):
            if isinstance(trace.get(key), list):
                return trace[key]
        return []
    if isinstance(trace, list):
        return trace
    return []


def _span_time(sp: dict, which: str) -> str:
    aliases = {"start": ("start", "start_sec", "t0", "ts"),
               "end": ("end", "end_sec", "t1", "te")}
    for key in aliases.get(which, (which,)):
        if key in sp and sp[key] is not None:
            return _fmt_t(sp[key])
    return ""


def _span_detail(sp: dict) -> str:
    for key in ("detail", "text", "summary", "arguments", "result"):
        if key in sp and sp[key] not in (None, ""):
            v = sp[key]
            return v if isinstance(v, str) else json.dumps(v, sort_keys=True)
    return ""


# =========================================================================
# View 4 -- Failure clusters
# =========================================================================

def render_failure_clusters(m: dict) -> str:
    f = m["filters"]
    parts = ['<h2 class="vh">Failure clusters</h2>',
             '<p class="vsub">%s: failed evaluations and assertions grouped by '
             '(dimension + assertion kind + reason-class). This is what was '
             '<i>observed</i>, deliberately not a claim about causality.</p>'
             % _esc(m.get("label", "clusters by observable signature"))]

    parts.append(
        '<form class="filters" method="get" action="/clusters">'
        f'<label>dimension<input name="dimension" value="{_esc(f.get("dimension") or "")}" '
        'placeholder="outcome…"></label>'
        f'<label>kind<input name="kind" value="{_esc(f.get("kind") or "")}" '
        'placeholder="tool_result…"></label>'
        '<button type="submit">filter</button></form>'
    )

    parts.append(f'<div class="cldim" style="margin-bottom:10px">'
                 f'<span class="mono">{m["cluster_count"]}</span> clusters over '
                 f'<span class="mono">{m["failure_total"]}</span> failed records.</div>')

    if not m["clusters"]:
        parts.append('<div class="notice">No failures in scope. Either nothing '
                     'has failed, or your filters exclude everything.</div>')
        return "".join(parts)

    maxc = max(c["count"] for c in m["clusters"]) or 1
    for c in m["clusters"]:
        width = int(round(220 * c["count"] / maxc))
        members = c["members"][:25]
        mlist = "".join(
            _cluster_member(mem) for mem in members)
        more = ("" if len(c["members"]) <= 25
                else f'<li class="cldim">… and {len(c["members"]) - 25} more</li>')
        parts.append(
            '<section class="card">'
            '<div class="fcrow">'
            f'<span class="fck">{_status_chip("FAIL")} <span class="rel">{_esc(c["dimension"])}</span> '
            f'&middot; <span class="mono">{_esc(c["kind"])}</span></span>'
            f'<span class="clbar" style="width:{width}px"></span>'
            f'<span class="fcn mono">{c["count"]}</span></div>'
            f'<div class="cldim">lane: <span class="mono">{_esc(c["lane"])}</span> '
            f'&middot; signature: <span class="mono">{_esc(c["reason_class"])}</span></div>'
            f'<ul class="members">{mlist}{more}</ul>'
            '</section>')
    return "".join(parts)


def _cluster_member(mem: dict) -> str:
    cid = mem.get("conversation_id")
    link = _drill(cid) if cid else '<span class="dash">(no conversation)</span>'
    extra = []
    if mem.get("assertion_id"):
        extra.append('assert <span class="mono">%s</span>' % _esc(mem["assertion_id"]))
    if mem.get("evaluation_id"):
        extra.append('eval <span class="mono">%s</span>' % _esc(mem["evaluation_id"]))
    if mem.get("reason"):
        extra.append('&middot; %s' % _esc(mem["reason"]))
    tail = (" &middot; " + " ".join(extra)) if extra else ""
    return f'<li>{link}{tail}</li>'


# =========================================================================
# View 5 -- Suite health (CI-suite history from the fleet registry)
# =========================================================================

def render_production_health(m: dict) -> str:
    parts = ['<h2 class="vh">Suite health</h2>',
             '<p class="vsub">Your CI suite\'s history from the fleet registry: '
             'ingest volume, evaluated coverage, and per-dimension '
             'failure rate over time; real and simulated kept strictly '
             'apart, no combined number.</p>']

    parts.append('<section class="card"><div class="grid">')
    parts.append(_kv("ingested (total)", str(m["ingested_total"])))
    parts.append(_kv("days of history", str(m["days_of_history"])))
    parts.append('</div></section>')

    production_evidence = m.get("production_evidence")
    if not m["enough_history"] and m["ingested_total"] == 0:
        parts.append('<div class="notice">No conversations ingested yet. Pull '
                     'production calls with <span class="mono">hotato monitor run '
                     '--stack STACK</span> to populate health.</div>')
        if production_evidence is None:
            return "".join(parts)

    for origin, stats in m["origins"].items():
        if stats["ingested"] == 0:
            continue
        cls = origin if origin in ("real", "simulated") else "muted"
        parts.append('<section class="card">')
        parts.append(f'<div class="cvorigin">origin '
                     f'<span class="cvchip origin {_esc(cls)}" '
                     f'style="background:{_origin_bg(origin)}">{_esc(origin)}</span></div>')
        parts.append('<div class="grid" style="margin-top:8px">')
        parts.append(_kv("ingested", str(stats["ingested"])))
        parts.append(_kv("evaluated", str(stats["evaluated"])))
        parts.append(_kv("coverage", _pct(stats["coverage"])))
        parts.append('</div>')

        parts.append('<div class="cvsub" style="margin-top:14px">failure rate by '
                     'dimension over time</div>')
        series = stats.get("series") or {}
        for d in ("outcome", "policy", "conversation", "speech", "reliability"):
            s = series.get(d)
            parts.append(f'<div class="hseries"><div class="cldim">'
                         f'<span class="rel">{_esc(d)}</span></div>')
            if not s or not s.get("enough_history"):
                nd = (s or {}).get("days_with_data", 0)
                parts.append(f'<div class="nohist">not enough history to trend '
                             f'({nd} day(s) with data; need at least 2)</div></div>')
                continue
            for pt in s["points"]:
                width = int(round(200 * pt["rate"]))
                parts.append(
                    '<div class="hbar-row">'
                    f'<span class="hbar-day">{_esc(pt["day"])}</span>'
                    f'<span class="hbar" style="width:{width}px"></span>'
                    f'<span class="mono">{_pct(pt["rate"])} '
                    f'({pt["fail"]}/{pt["total"]})</span></div>')
            parts.append('</div>')
        parts.append('</section>')

    if m.get("release_markers"):
        parts.append('<section class="card"><div class="cvsub">release markers</div>'
                     '<div class="dimrow">')
        for mk in m["release_markers"]:
            parts.append(f'<span class="dimtag"><span class="rel">{_esc(mk["release_id"])}</span> '
                         f'<span class="mono">{_esc(mk.get("day") or "-")}</span></span>')
        parts.append('</div></section>')
    if production_evidence is not None:
        parts.append(_render_production_evidence_bridge(production_evidence))
    return "".join(parts)


def _production_state_chip(value: str) -> str:
    colours = {
        "COMPLETE": _C["green"],
        "DEGRADED": _C["red"],
        "QUIESCENT": _C["ember"],
        "OPEN": _C["agent"],
        "EXPIRED": _C["muted"],
        "FIRING": _C["red"],
        "RESOLVED": _C["green"],
    }
    return (
        '<span class="chip small" style="background:%s">%s</span>'
        % (colours.get(value, _C["muted"]), _esc(value))
    )


def _production_lane(lane: str, item: dict, *, required: bool) -> str:
    availability = str(item.get("availability") or "missing")
    authority = str(item.get("authority") or "unavailable")
    colour = _C["green"] if availability == "available" else _C["ember"]
    eligibility = (
        "execution-claim eligible"
        if item.get("eligible_for_execution_claim")
        else "execution-claim ineligible"
    )
    requirement = "required" if required else "optional"
    return (
        '<div class="dimtag" style="border-left:3px solid %s">'
        '<span class="rel">%s</span> '
        '<span class="mono">%s</span>'
        '<div class="cldim">authority <span class="mono">%s</span> &middot; '
        '%s &middot; %s</div></div>'
        % (
            colour,
            _esc(lane),
            _esc(availability),
            _esc(authority),
            _esc(eligibility),
            requirement,
        )
    )


def _render_production_evidence_bridge(model: dict) -> str:
    """Render the separate mode=ro projection without merging fleet counts."""

    source = model["source"]
    summary = model["summary"]
    parts = [
        '<h2 class="vh" style="margin-top:28px">Production evidence plane</h2>',
        '<p class="vsub">A separate SQLite source projected read-only. No event '
        'payload column is read, production rows are not imported into fleet, and these counts '
        'are not added to the workspace aggregates above.</p>',
        '<section class="card"><div class="grid">',
        _kv("sessions", str(summary["sessions_total"])),
        _kv("alerts", str(summary["alerts_total"])),
        _kv("source access", source["access"], mono=True),
        _kv("workspace scope", source["workspace_scope"], mono=True),
        '</div><div class="cldim" style="margin-top:10px">source '
        '<span class="mono">%s</span> &middot; schema %s</div></section>'
        % (_esc(source["path"]), _esc(source["schema_version"])),
    ]

    firing = [item for item in model["alerts"] if item["state"] == "FIRING"]
    if model["alerts"]:
        parts.append('<section class="card"><div class="cvsub">alerts</div>')
        parts.append(
            '<div class="cldim">%d firing &middot; %d returned%s</div>'
            % (
                len(firing),
                len(model["alerts"]),
                " (bounded view)" if summary["alerts_truncated"] else "",
            )
        )
        parts.append('<ul class="members">')
        for alert in model["alerts"]:
            parts.append(
                '<li>%s <span class="rel">%s</span> on '
                '<span class="mono">%s</span> &middot; condition '
                '<span class="mono">%s</span> &middot; generation %s</li>'
                % (
                    _production_state_chip(alert["state"]),
                    _esc(alert["rule_id"]),
                    _esc(alert["session_id"]),
                    _esc(alert["condition"]),
                    _esc(alert["generation"]),
                )
            )
        parts.append('</ul></section>')

    if not model["sessions"]:
        parts.append('<div class="notice">The production evidence database has no '
                     'sessions.</div>')
        return "".join(parts)

    for entry in model["sessions"]:
        manifest = entry["manifest"]
        required = set(manifest["required_evidence_lanes"])
        missing = entry["missing_required_lanes"]
        parts.append('<section class="card">')
        parts.append(
            '<div class="fcrow"><span><span class="rel">%s</span> %s</span>'
            '<span class="mono">%s events</span></div>'
            % (
                _esc(manifest["session_id"]),
                _production_state_chip(manifest["status"]),
                _esc(manifest["event_count"]),
            )
        )
        sources = ", ".join(entry["event_sources"]) or "none"
        parts.append(
            '<div class="cldim">event sources <span class="mono">%s</span> '
            '&middot; payload storage <span class="mono">%s</span></div>'
            % (_esc(sources), _esc(manifest["payload_storage"]))
        )
        if missing:
            parts.append(
                '<div class="notice">missing required lanes: '
                '<span class="mono">%s</span></div>'
                % _esc(", ".join(missing))
            )
        parts.append('<div class="dimrow">')
        for lane, item in manifest["evidence"].items():
            parts.append(_production_lane(lane, item, required=lane in required))
        parts.append('</div></section>')
    if summary["sessions_truncated"]:
        parts.append('<div class="notice">Session list is bounded; use the '
                     'production CLI for the complete database.</div>')
    return "".join(parts)


# =========================================================================
# View 6 -- Failure records (read-only viewer over hotato.failure-record.v1)
# =========================================================================

_RECORD_LANES = ("outcome", "policy", "conversation", "speech", "reliability")


def _record_origin_cls(origin: Optional[str]) -> str:
    """A record's origin is ``captured``, ``fixture``, or ``simulated`` (never
    ``real`` -- that axis belongs to conversations). Simulated keeps the
    machine-track colour; a captured, fixture, or unspecified origin stays
    muted."""
    return "simulated" if origin == "simulated" else "muted"


def render_records_list(m: dict) -> str:
    """The read-only Failure Record index. Each row keeps its five dimensions
    separate and the deterministic gate apart from the model advisory; there is
    no combined number. An empty workspace renders an explicit empty state, never
    a fabricated record."""
    parts = ['<h2 class="vh">Failure records</h2>',
             '<p class="vsub">Share-safe Failure Records projected from failing '
             'results. Each keeps its five dimensions separate, with the '
             'deterministic gate shown apart from the model advisory. Read-only.</p>']

    records = m.get("records") or []
    if not records:
        parts.append('<div class="notice">No failure records in this workspace. '
                     'Render one with <span class="mono">hotato record render '
                     'RESULT --out DIR</span> and place it under the workspace '
                     '<span class="mono">records/</span> directory to view it '
                     'here.</div>')
        return "".join(parts)

    parts.append(f'<div class="cldim" style="margin-bottom:10px">'
                 f'<span class="mono">{m.get("record_count", len(records))}</span> '
                 'records.</div>')
    parts.append('<div class="tablewrap"><table class="ws"><thead><tr>'
                 '<th>record</th><th>status</th><th>dimensions</th>'
                 '<th>gate</th><th>advisory</th><th>origin</th>'
                 '</tr></thead><tbody>')
    for r in records:
        rid = _esc(r.get("record_id_ref"))
        head = (f'<div class="cldim">{_esc(r.get("headline"))}</div>'
                if r.get("headline") else "")
        subj = (f'<div class="cldim">{_esc(r.get("test_id"))}</div>'
                if r.get("test_id") else "")
        origin = r.get("origin")
        parts.append(
            f'<tr><td class="mono"><a class="drill" href="/records/{rid}">{rid}</a>'
            f'{subj}{head}</td>'
            f'<td>{_status_chip(r.get("status"))}</td>'
            f'<td>{_dim_row(r.get("lane_status") or {})}</td>'
            f'<td>{_status_chip(r.get("gate_status"))}</td>'
            f'<td class="mono">{_esc(r.get("advisory_status"))}</td>'
            f'<td><span class="origin {_record_origin_cls(origin)}">'
            f'{_esc(origin)}</span></td></tr>')
    parts.append('</tbody></table></div>')
    return "".join(parts)


def _record_lane_observed(dim: dict) -> str:
    assertions = dim.get("assertions") or []
    if not assertions:
        return "No assertion ran in this dimension."
    return assertions[0].get("observed") or ""


def _record_reliability_line(rel: dict) -> str:
    if not rel or rel.get("pass_at_1") is None:
        return ("no repetition data (trials=%s); rates and interval are not "
                "shown for a single run" % (rel or {}).get("trials", 0))
    interval = rel.get("wilson_interval")
    line = ("pass@1=%.3f pass@k=%.3f pass^k=%.3f (%s of %s trials passed)" % (
        rel["pass_at_1"], rel["pass_at_k"], rel["pass_caret_k"],
        rel.get("passes"), rel.get("trials")))
    if interval:
        line += ("; %g%% Wilson interval [%.6f, %.6f]" % (
            interval["confidence"] * 100, interval["lower"], interval["upper"]))
    return line


def render_record_detail(record: dict) -> str:
    """One Failure Record in the workspace chrome: its headline, the five lanes
    each with its own status and observed line, the deterministic gate shown
    apart from the model advisory, reliability with denominators, the evidence
    references (id, kind, relative locator, clipped digest -- never a payload),
    and the relative reproduction command. Every record string is escaped; the
    page carries no script and no remote asset. The record is already share-safe
    (validated: no absolute path, no embedded payload), so every field shown is
    safe to display."""
    subj = record.get("subject") or {}
    gate = record.get("gate") or {}
    advisory = record.get("advisory") or {}
    dims = record.get("dimensions") or {}

    parts = [
        '<h2 class="vh">Failure record '
        f'<span class="mono">{_esc(subj.get("test_id"))}</span></h2>',
        f'<p class="vsub">{_esc(record.get("headline"))}</p>',
    ]

    # summary card
    parts.append('<section class="card"><div class="grid">')
    parts.append(_kv("status", record.get("status") or "-"))
    parts.append(_kv("origin", (record.get("origin") or {}).get("kind") or "-"))
    parts.append(_kv("gate", gate.get("status") or "-"))
    parts.append(_kv("advisory", advisory.get("status") or "-"))
    parts.append('</div>')
    parts.append('<div class="dg" style="margin-top:12px">record id: '
                 f'{_esc(record.get("record_id"))}</div>')
    parts.append('</section>')

    # five lanes, each scored on its own (no blend)
    parts.append('<section class="card"><div class="cvsub">Five dimensions, each '
                 'scored on its own (never combined)</div>'
                 '<div class="tablewrap"><table class="ws"><thead><tr>'
                 '<th>dimension</th><th>status</th><th>observed</th>'
                 '</tr></thead><tbody>')
    for lane in _RECORD_LANES:
        d = dims.get(lane) or {}
        parts.append(
            f'<tr><td class="rel">{_esc(lane)}</td>'
            f'<td>{_status_chip(d.get("status"))}</td>'
            f'<td>{_esc(_record_lane_observed(d))}</td></tr>')
    parts.append('</tbody></table></div></section>')

    # gate authority (deterministic) shown APART from the model advisory
    adv_gate = "enabled" if advisory.get("gate_enabled") else "not enabled"
    adv_reason = (f' &middot; reason <span class="mono">'
                  f'{_esc(advisory.get("reason_code"))}</span>'
                  if advisory.get("reason_code") else "")
    parts.append('<section class="card"><div class="cvsub">Gate authority</div>'
                 '<div class="cldim">Deterministic gate: '
                 f'{_status_chip(gate.get("status"))} &middot; policy '
                 f'<span class="mono">{_esc(gate.get("policy"))}</span> &middot; '
                 f'exit <span class="mono">{_esc(gate.get("exit_code"))}</span></div>'
                 '<div class="cldim" style="margin-top:6px">Model advisory: '
                 f'{_status_chip(advisory.get("status"))} &middot; gate '
                 f'<span class="mono">{_esc(adv_gate)}</span>{adv_reason}</div>'
                 '</section>')

    # reliability, values copied with denominators
    rel = dims.get("reliability") or {}
    parts.append('<section class="card"><div class="cvsub">Reliability</div>'
                 f'<div class="cldim mono">{_esc(_record_reliability_line(rel))}</div>'
                 '</section>')

    # evidence references: id / kind / relative locator / clipped digest -- no payloads
    evidence = record.get("evidence") or []
    parts.append('<section class="card"><div class="cvsub">Evidence references</div>')
    if not evidence:
        parts.append('<div class="cldim">No evidence entries.</div>')
    else:
        parts.append('<div class="tablewrap"><table class="ws"><thead><tr>'
                     '<th>reference</th><th>kind</th><th>locator</th><th>digest</th>'
                     '</tr></thead><tbody>')
        for item in evidence:
            digest = item.get("digest") or ""
            short = digest if len(digest) <= 27 else digest[:24] + "..."
            parts.append(
                f'<tr><td class="mono">{_esc(item.get("evidence_id"))}</td>'
                f'<td class="mono">{_esc(item.get("kind"))}</td>'
                f'<td class="mono">{_esc(item.get("locator") or "(digest only)")}</td>'
                f'<td class="dg">{_esc(short)}</td></tr>')
        parts.append('</tbody></table></div>')
    parts.append('</section>')

    # reproduction: relative argv only (the record guarantees no absolute path)
    repro = record.get("reproduction") or {}
    argv = repro.get("argv") or []
    cmd = " ".join(str(a) for a in argv)
    parts.append('<section class="card"><div class="cvsub">Reproduce</div>'
                 f'<div class="dg">{_esc(cmd)}</div></section>')
    return "".join(parts)


# =========================================================================
# View 7 -- Calls (the console feed + one call)
# =========================================================================

def _utc_stamp(epoch: Any) -> str:
    """An arrival-clock epoch as a compact UTC stamp; a dash when absent."""
    if isinstance(epoch, bool) or not isinstance(epoch, (int, float)):
        return "-"
    return _time.strftime("%Y-%m-%d %H:%M:%SZ", _time.gmtime(epoch))


def _fmt_ms(value: Any) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "-"
    return f"{value:.0f} ms"


def _fmt_sec(value: Any) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "-"
    return f"{value:.3f}s"


def _call_link(subject: str) -> str:
    href = "/calls/" + _quote(str(subject), safe="")
    return f'<a class="drill" href="{_esc(href)}">{_esc(subject)}</a>'


def _latency_cell(latency: Optional[dict]) -> str:
    if not latency or not latency.get("hop_count"):
        return '<span class="dash">-</span>'
    auth = ", ".join(latency.get("authorities") or [])
    return (f'<span class="mono">p50 {_fmt_ms(latency.get("p50_ms"))} &middot; '
            f'p95 {_fmt_ms(latency.get("p95_ms"))} '
            f'({latency["hop_count"]} hops)</span>'
            f'<div class="cldim">authority: <span class="mono">{_esc(auth)}</span></div>')


def _evidence_cell(evidence: Optional[dict]) -> str:
    if not evidence:
        return '<span class="dash">-</span>'
    if evidence.get("status") == "invalid":
        return '<span class="flag">invalid manifest</span>'
    have = evidence.get("available_required", 0)
    need = evidence.get("required", 0)
    missing = evidence.get("missing") or []
    cell = f'<span class="mono">{have}/{need} lanes</span>'
    if missing:
        cell += ('<div class="cldim">missing: <span class="mono">'
                 f'{_esc(", ".join(missing))}</span></div>')
    return cell


def _worst_cell(row: dict) -> str:
    parts = []
    worst = row.get("worst")
    if worst:
        parts.append(f'<span class="rel">{_esc(worst["dimension"])}</span> '
                     f'<span class="mono">{_fmt_sec(worst.get("worst_sec"))}</span>')
    if row.get("reason"):
        parts.append(f'<div class="cldim">{_esc(row["reason"])}</div>')
    return "".join(parts) or '<span class="dash">-</span>'


def _calls_filters_form(f: dict) -> str:
    state_opts = "".join(_opt(v, f.get("state")) for v in
                         ("", "COMPLETE", "QUIESCENT"))
    scor_opts = "".join(_opt(v, f.get("scorability")) for v in
                        ("", "SCORED", "NOT_SCORABLE", "ERROR"))
    return (
        '<form class="filters" method="get" action="/calls">'
        f'<label>session state<select name="state">{state_opts}</select></label>'
        f'<label>scorability<select name="scorability">{scor_opts}</select></label>'
        f'<label>since<input name="since" value="{_esc(f.get("since") or "")}" '
        'placeholder="epoch or RFC3339"></label>'
        f'<label>until<input name="until" value="{_esc(f.get("until") or "")}" '
        'placeholder="epoch or RFC3339"></label>'
        '<button type="submit">filter</button></form>'
    )


def _calls_trends_html(trends: Optional[dict]) -> str:
    if not trends:
        return ""
    states = trends.get("states") or {}
    share = trends.get("candidate_share")
    share_txt = "-" if share is None else f"{share * 100:.0f}%"
    parts = ['<section class="card"><div class="cvsub">window trends</div>',
             '<div class="grid" style="margin-top:8px">',
             _kv("calls", str(trends.get("volume", 0))),
             _kv("scored", str(states.get("SCORED", 0))),
             _kv("not scorable", str(states.get("NOT_SCORABLE", 0))),
             _kv("errors", str(states.get("ERROR", 0))),
             _kv("with candidate moments",
                 f'{trends.get("with_candidate_moments", 0)} ({share_txt} of scored)'),
             '</div>']
    hop_latency = trends.get("hop_latency_ms") or {}
    if hop_latency:
        parts.append('<div class="cvsub" style="margin-top:14px">hop latency by '
                     'kind (nearest-rank, never pooled across kinds)</div>'
                     '<div class="dimrow">')
        for kind, item in hop_latency.items():
            auth = ", ".join(item.get("authorities") or [])
            if item.get("status") == "INCONCLUSIVE":
                values = " &middot; INCONCLUSIVE"
            else:
                values = (f' &middot; p50 {_fmt_ms(item.get("p50_ms"))} &middot; '
                          f'p95 {_fmt_ms(item.get("p95_ms"))}')
            parts.append(
                f'<span class="dimtag"><span class="rel">{_esc(kind)}</span> '
                f'<span class="mono">n={item.get("count", 0)}{values}</span>'
                f'<div class="cldim">authority: <span class="mono">{_esc(auth)}'
                '</span></div></span>')
        parts.append('</div>')
    parts.append(f'<div class="cldim" style="margin-top:8px">{_esc(trends.get("provenance") or "")}</div>')
    parts.append('</section>')
    return "".join(parts)


def _latency_distribution_html(dist: Optional[dict]) -> str:
    """W2.5b panel: per-kind P5/P25/P50/P75/P95 (nearest-rank) with n. Under
    the scored-call floor it reads INCONCLUSIVE and shows counts only -- the
    data layer withheld the percentiles, so none can render here."""
    if not dist:
        return ""
    names = dist.get("percentiles") or []
    scored = dist.get("scored_calls", 0)
    floor = dist.get("min_scored_calls", 0)
    parts = ['<section class="card" id="latency-distribution">'
             '<div class="cvsub">latency distribution &middot; scored calls '
             f'&middot; nearest-rank &middot; <span class="mono">n = {_esc(scored)}'
             '</span> scored calls</div>']
    if dist.get("status") == "INCONCLUSIVE":
        parts.append(
            f'<div style="margin-top:8px">{_status_chip("INCONCLUSIVE")} '
            f'<span class="cldim">{_esc(scored)} scored call(s) in this window; '
            f'percentiles are reported from {_esc(floor)} scored calls.</span>'
            '</div>')
    kinds = dist.get("kinds") or {}
    if dist.get("status") != "MEASURED":
        names = []  # no percentile column at all under the scored-call floor
    if kinds:
        head = "".join(f'<th class="mono">{_esc(n.upper())}</th>' for n in names)
        parts.append('<div class="tablewrap" style="margin-top:10px">'
                     '<table class="ws"><thead><tr><th>hop kind</th>'
                     '<th class="mono">n</th><th class="mono">calls</th>'
                     f'{head}<th>authority</th></tr></thead><tbody>')
        for kind, item in kinds.items():
            pct = item.get("percentiles_ms")
            if not names:
                cells = ""
            elif pct:
                cells = "".join(f'<td class="mono">{_fmt_ms(pct.get(n))}</td>'
                                for n in names)
            else:
                cells = (f'<td colspan="{len(names)}">'
                         f'{_status_chip("INCONCLUSIVE")}</td>')
            auth = ", ".join(item.get("authorities") or [])
            parts.append(
                f'<tr><td class="rel">{_esc(kind)}</td>'
                f'<td class="mono">{_esc(item.get("n", 0))}</td>'
                f'<td class="mono">{_esc(item.get("calls", 0))}</td>{cells}'
                f'<td class="mono">{_esc(auth)}</td></tr>')
        parts.append('</tbody></table></div>')
    parts.append(f'<div class="cldim" style="margin-top:8px">'
                 f'{_esc(dist.get("provenance") or "")}</div></section>')
    return "".join(parts)


def _calls_next_link(m: dict) -> str:
    page = m.get("page") or {}
    nxt = page.get("next_cursor")
    if not nxt:
        return ""
    f = m.get("filters") or {}
    pairs = [(k, f[k]) for k in ("state", "scorability", "since", "until")
             if f.get(k)]
    if page.get("limit") is not None:  # keep the page size stable across pages
        pairs.append(("limit", page["limit"]))
    pairs.append(("cursor", nxt))
    href = "/calls?" + _urlencode(pairs)
    return (f'<div style="margin-top:10px"><a class="drill" '
            f'href="{_esc(href)}">older calls &rarr;</a></div>')


# Auto-refresh (R7): poll the view's JSON mirror with If-None-Match every few
# seconds; a 304 costs nothing, a changed ETag re-fetches the server-rendered
# page and swaps only the feed region. No external code, no websocket; with
# JavaScript off the page is complete as served and a manual reload refreshes.
_CALLS_POLL_JS = """
<script>
(function () {
  "use strict";
  var updated = document.getElementById("calls-updated");
  var live = document.getElementById("calls-live");
  if (!updated || !live || !window.fetch || !window.DOMParser) { return; }
  var etag = live.getAttribute("data-etag") || null;
  var freshAt = Date.now();
  updated.hidden = false;
  function tick() {
    var s = Math.max(0, Math.round((Date.now() - freshAt) / 1000));
    updated.textContent = "updated " + s + "s ago";
  }
  function swap(html) {
    var doc = new DOMParser().parseFromString(html, "text/html");
    var next = doc.getElementById("calls-live");
    if (next) { live.replaceWith(next); live = next; }
  }
  function poll() {
    var url = new URL(window.location.href);
    url.searchParams.set("format", "json");
    var headers = etag ? {"If-None-Match": etag} : {};
    fetch(url.toString(), {headers: headers}).then(function (r) {
      if (r.status === 304) { freshAt = Date.now(); tick(); return; }
      if (!r.ok) { return; }
      var next = r.headers.get("ETag");
      var changed = next !== null && next !== etag;
      etag = next;
      freshAt = Date.now();
      tick();
      if (changed) {
        fetch(window.location.href)
          .then(function (page) { return page.text(); })
          .then(swap)
          .catch(function () {});
      }
    }).catch(function () {});
  }
  setInterval(tick, 1000);
  setInterval(poll, 5000);
  tick();
}());
</script>
"""


def render_calls_feed(m: dict, *, etag: Optional[str] = None) -> str:
    parts = ['<h2 class="vh">Calls '
             '<span class="pill mono" id="calls-updated" hidden></span></h2>',
             '<p class="vsub">Production call sessions with their derived score '
             'records: per-dimension observations, the measured failure-reason '
             'sentence, per-hop latency, and evidence completeness. SCORED, '
             'NOT_SCORABLE, and ERROR are all shown -- a refusal is a state, '
             'not a gap.</p>']

    if not m.get("configured"):
        parts.append('<div class="notice">The calls you scored with '
                     '<span class="mono">hotato check</span> and '
                     '<span class="mono">hotato scan</span> are on <a class="drill" '
                     'href="/local">Your results</a>. This feed shows production '
                     'calls: point the viewer at a production evidence database '
                     'with <span class="mono">hotato ui --production-db DB '
                     '--score-production</span>.</div>')
        return "".join(parts)

    src = m.get("source") or {}
    parts.append('<div class="cldim" style="margin-bottom:10px">evidence '
                 f'<span class="mono">{_esc(src.get("production_db"))}</span> '
                 '&middot; sidecar '
                 f'<span class="mono">{_esc(src.get("console_db"))}</span> '
                 '&middot; <span class="mono">sqlite-mode-ro</span></div>')

    if not (m.get("sidecar") or {}).get("present"):
        parts.append('<div class="notice">No score sidecar beside this evidence '
                     'database yet. Start scoring with <span class="mono">hotato '
                     'ui --production-db DB --score-production</span>, or build it '
                     'once with <span class="mono">hotato ui --production-db DB '
                     '--rebuild-scores</span>.</div>')
        return "".join(parts)

    parts.append(_calls_filters_form(m.get("filters") or {}))

    data_etag = f' data-etag="{_esc(etag)}"' if etag else ""
    parts.append(f'<div id="calls-live"{data_etag}>')
    contracts = m.get("contracts")
    if contracts is not None:
        parts.append(
            '<div class="wsbar" style="margin-bottom:10px"><span class="pill">'
            f'<b class="mono">{_esc(contracts.get("count", 0))}</b> contracts '
            'protecting this agent</span>'
            '<span class="cldim">counted from the fleet registry\'s contracts '
            'table for this workspace &middot; pin a candidate moment on any '
            'call to add one</span></div>')
    parts.append(_calls_trends_html(m.get("trends")))
    parts.append(_latency_distribution_html(m.get("latency_distribution")))

    rows = m.get("rows") or []
    parts.append(f'<div class="cldim" style="margin-bottom:10px">'
                 f'<span class="mono">{m.get("row_count", len(rows))}</span> '
                 'calls on this page (newest arrival first).</div>')
    if not rows:
        parts.append('<div class="notice">No scored calls in this window. '
                     'Clear the filters, or wait for the next scoring cycle '
                     'to pick up completed sessions.</div>')
    else:
        parts.append('<div class="tablewrap"><table class="ws"><thead><tr>'
                     '<th>time</th><th>call</th><th>duration</th>'
                     '<th>session</th><th>score</th>'
                     '<th>worst dimension &middot; measured reason</th>'
                     '<th>latency</th><th>evidence</th></tr></thead><tbody>')
        for row in rows:
            when = row.get("evidence_time_at")
            if when:
                time_cell = (f'<span class="mono">{_esc(when)}</span>'
                             '<div class="cldim">evidence clock</div>')
            else:
                time_cell = (f'<span class="mono">{_utc_stamp(row.get("received_at"))}'
                             '</span><div class="cldim">arrival clock</div>')
            duration = row.get("duration_ms")
            if duration is None:
                dur_cell = '<span class="dash">-</span>'
            else:
                dur_cell = (f'<span class="mono">{_fmt_ms(duration)}</span>'
                            '<div class="cldim">derived</div>')
            parts.append(
                f'<tr><td>{time_cell}</td>'
                f'<td class="mono">{_call_link(row["subject"])}</td>'
                f'<td>{dur_cell}</td>'
                f'<td>{_production_state_chip(str(row.get("session_state")))}</td>'
                f'<td>{_status_chip(row.get("score_state"))}</td>'
                f'<td>{_worst_cell(row)}</td>'
                f'<td>{_latency_cell(row.get("latency"))}</td>'
                f'<td>{_evidence_cell(row.get("evidence"))}</td></tr>')
        parts.append('</tbody></table></div>')
    parts.append(_calls_next_link(m))
    parts.append('</div>')  # /calls-live
    parts.append(_CALLS_POLL_JS)
    return "".join(parts)


def render_call_detail(m: dict) -> str:
    score = m.get("score") or {}
    session = m.get("session")
    parts = [f'<h2 class="vh">Call <span class="mono">{_esc(m.get("subject"))}</span></h2>',
             '<p class="vsub">One call\'s derived score record: per-dimension '
             'observations, ranked candidate moments, the timing waterfall, and '
             'the evidence behind each number. Every figure states where it '
             'came from.</p>']

    # summary: score state, reason, session state, provenance (I5)
    parts.append('<section class="card">')
    parts.append('<div class="fcrow"><span>'
                 f'{_status_chip(score.get("state"))} ')
    if session is not None:
        parts.append(_production_state_chip(str(session.get("state"))))
    parts.append('</span><span class="mono">%s events</span></div>'
                 % _esc(score.get("event_count")))
    if score.get("reason"):
        parts.append(f'<div class="notice">{_esc(score["reason"])}</div>')
    parts.append('<div class="grid" style="margin-top:10px">')
    parts.append(_kv("scorer version", str(score.get("scorer_version")), mono=True))
    timing = score.get("timing") or {}
    if isinstance(timing.get("end_to_end_ms"), (int, float)):
        parts.append(_kv("end to end", _fmt_ms(timing["end_to_end_ms"]) +
                         " (derived)", mono=True))
    if session is not None:
        parts.append(_kv("received", _utc_stamp(session.get("last_event")) +
                         " (arrival clock)", mono=True))
    parts.append('</div>')
    parts.append('<div class="dg" style="margin-top:10px">config '
                 f'{_esc(score.get("config_sha256"))}</div>')
    parts.append('<div class="dg">evidence log '
                 f'{_esc(score.get("evidence_sha256"))}</div>')
    parts.append('<div class="cldim" style="margin-top:8px">raw session: '
                 '<a class="drill" href="/health">production evidence plane</a>'
                 '</div>')
    export = (session or {}).get("export_regression")
    if export:
        # R11: the finalized session's offline-verifiable regression bundle,
        # through the existing production CLI path -- the exact command.
        parts.append('<div class="cldim" style="margin-top:4px">regression '
                     'bundle: <span class="mono">'
                     f'{_esc(export.get("command"))}</span></div>')
    parts.append('</section>')

    # per-dimension observations -- each stands on its own, nothing combined
    dims = score.get("dimensions") or {}
    parts.append('<section class="card"><div class="cvsub">Per-dimension '
                 'observations (each on its own, never combined)</div>')
    if not dims:
        parts.append('<div class="cldim">No dimension observations on this '
                     'record.</div>')
    else:
        parts.append('<div class="tablewrap"><table class="ws"><thead><tr>'
                     '<th>dimension</th><th>candidate moments</th>'
                     '<th>worst measured magnitude</th></tr></thead><tbody>')
        for kind in sorted(dims):
            item = dims.get(kind) or {}
            parts.append(
                f'<tr><td class="rel">{_esc(kind)}</td>'
                f'<td class="mono">{_esc(item.get("candidate_count", 0))}</td>'
                f'<td class="mono">{_fmt_sec(item.get("worst_sec"))}</td></tr>')
        parts.append('</tbody></table></div>')
    parts.append('</section>')

    # ranked candidate moments with measured magnitudes; a SCORED call with a
    # recorded audio reference gets a pin form per top-ranked moment (R9) --
    # a plain HTML POST that works without JavaScript, enhanced by _PIN_JS.
    candidates = score.get("candidates") or []
    audio = score.get("audio")
    pinnable = bool(score.get("state") == "SCORED" and (audio or {}).get("path"))
    parts.append('<section class="card"><div class="cvsub">Ranked candidate '
                 'moments</div>')
    if not candidates:
        parts.append('<div class="cldim">No candidate moments on this record.'
                     '</div>')
    else:
        pin_head = '<th>pin</th>' if pinnable else ''
        parts.append('<div class="tablewrap"><table class="ws"><thead><tr>'
                     '<th>#</th><th>kind</th><th>at</th><th>measured</th>'
                     f'<th>what was measured</th>{pin_head}</tr></thead><tbody>')
        for rank, cand in enumerate(candidates, start=1):
            durations = cand.get("durations") or {}
            measured = " &middot; ".join(
                f'{_esc(k)} <span class="mono">{_fmt_sec(v)}</span>'
                for k, v in durations.items()) or '<span class="dash">-</span>'
            sentence = cand.get("plain_english")
            sentence_html = (_esc(sentence) if sentence
                             else '<span class="dash">-</span>')
            pin_cell = ''
            if pinnable:
                if rank <= _PIN_DEPTH:
                    pin_cell = '<td>%s</td>' % _pin_form(
                        m.get("subject"), rank - 1,
                        score.get("evidence_sha256"))
                else:
                    pin_cell = '<td><span class="dash">-</span></td>'
            parts.append(
                f'<tr><td class="mono">{rank}</td>'
                f'<td class="rel">{_esc(cand.get("kind"))}</td>'
                f'<td class="mono">{_fmt_sec(cand.get("t_sec"))}</td>'
                f'<td>{measured}</td>'
                f'<td>{sentence_html}</td>{pin_cell}</tr>')
        parts.append('</tbody></table></div>')
        if pinnable:
            parts.append(
                '<div class="cldim" style="margin-top:6px">Pinning mints a '
                'portable <span class="mono">.hotato</span> failure contract '
                'from that exact moment through the fleet review machinery '
                '(label + contract + registration, one atomic step) and it '
                'counts toward the contracts protecting this agent. The top '
                'five ranked moments -- the fleet review-queue depth -- carry '
                'a pin form.</div>')
    parts.append('</section>')

    # timing waterfall: turn spans (derived vs reported kept apart) + hops
    parts.append(_call_timing_waterfall(timing, score.get("hops") or [],
                                        m.get("latency")))

    # evidence lanes for this session
    parts.append(_call_evidence_section(session))

    # local audio reference -- a path in the evidence, shown as recorded
    audio = score.get("audio")
    parts.append('<section class="card"><div class="cvsub">Audio</div>')
    if not audio:
        parts.append('<div class="cldim">This record carries no audio '
                     'reference.</div>')
    else:
        parts.append(f'<div class="dg">{_esc(audio.get("path"))}</div>')
        parts.append('<div class="cldim" style="margin-top:6px">'
                     f'source <span class="mono">{_esc(audio.get("source"))}</span> '
                     f'&middot; duration <span class="mono">{_fmt_sec(audio.get("duration_sec"))}</span> '
                     f'&middot; sample rate <span class="mono">{_esc(audio.get("sample_rate"))}</span> '
                     '&middot; the recording stays on this machine; the path is '
                     'shown exactly as the evidence recorded it.</div>')
    parts.append('</section>')

    # scorer config snapshot (the hashed block, expandable)
    config = score.get("config")
    if config:
        parts.append('<details class="card"><summary>scorer config '
                     f'(<span class="mono">{_esc(score.get("config_sha256"))}</span>)'
                     '</summary><div class="dg" style="margin-top:8px">'
                     f'{_esc(json.dumps(config, sort_keys=True, indent=2))}'
                     '</div></details>')
    if pinnable:
        parts.append(_PIN_JS)
    return "".join(parts)


def _call_timing_waterfall(timing: dict, hops: List[dict],
                           latency: Optional[dict]) -> str:
    spans = timing.get("turn_spans") if isinstance(timing, dict) else None
    spans = spans if isinstance(spans, list) else []
    parts = ['<section class="card"><div class="cvsub">Timing waterfall</div>']
    if isinstance(timing, dict) and timing.get("provenance"):
        parts.append(f'<div class="cldim">{_esc(timing["provenance"])}</div>')
    if spans:
        durations = [s.get("duration_ms") for s in spans
                     if isinstance(s.get("duration_ms"), (int, float))]
        scale = max(durations) if durations else 0
        parts.append('<div class="tablewrap"><table class="ws"><thead><tr>'
                     '<th>turn</th><th>started</th><th>ended</th>'
                     '<th>duration (derived)</th><th></th>'
                     '<th>event-reported</th></tr></thead><tbody>')
        for index, span in enumerate(spans, start=1):
            duration = span.get("duration_ms")
            width = 0
            if isinstance(duration, (int, float)) and scale:
                width = int(round(200 * duration / scale))
            reported = span.get("reported") or {}
            reported_html = " &middot; ".join(
                f'{_esc(k)} <span class="mono">{_fmt_ms(v)}</span>'
                for k, v in reported.items()) or '<span class="dash">-</span>'
            parts.append(
                f'<tr><td class="mono">{index}</td>'
                f'<td class="mono">{_esc(span.get("started_at") or "-")}</td>'
                f'<td class="mono">{_esc(span.get("ended_at") or "-")}</td>'
                f'<td class="mono">{_fmt_ms(duration)}</td>'
                f'<td><span class="clbar" style="width:{width}px"></span></td>'
                f'<td>{reported_html}</td></tr>')
        parts.append('</tbody></table></div>')
        parts.append('<div class="cldim">derived durations come from evidence '
                     'event timestamps; event-reported values are what the '
                     'reporting event submitted and are kept apart.</div>')
    else:
        parts.append('<div class="cldim">No turn spans on this record.</div>')

    parts.append('<div class="cvsub" style="margin-top:14px">Per-hop latency'
                 '</div>')
    if latency and latency.get("hop_count"):
        parts.append(f'<div class="cldim">{_latency_cell(latency)}</div>')
    if hops:
        parts.append('<div class="tablewrap"><table class="ws"><thead><tr>'
                     '<th>#</th><th>kind</th><th>at</th><th>latency</th>'
                     '<th>authority</th><th>source</th><th>event</th>'
                     '</tr></thead><tbody>')
        for hop in hops:
            parts.append(
                f'<tr><td class="mono">{_esc(hop.get("seq"))}</td>'
                f'<td class="rel">{_esc(hop.get("kind"))}</td>'
                f'<td class="mono">{_esc(hop.get("at"))}</td>'
                f'<td class="mono">{_fmt_ms(hop.get("latency_ms"))}</td>'
                f'<td class="mono">{_esc(hop.get("authority"))}</td>'
                f'<td class="mono">{_esc(hop.get("source"))}</td>'
                f'<td class="mono">{_esc(hop.get("event_id"))}</td></tr>')
        parts.append('</tbody></table></div>')
    else:
        parts.append('<div class="cldim">No hop rows on this record.</div>')
    parts.append('</section>')
    return "".join(parts)


def _call_evidence_section(session: Optional[dict]) -> str:
    parts = ['<section class="card"><div class="cvsub">Evidence lanes</div>']
    if session is None:
        parts.append('<div class="notice">This session is no longer present in '
                     'the evidence database; the derived record above is what '
                     'was scored.</div></section>')
        return "".join(parts)
    completeness = session.get("completeness") or {}
    if completeness.get("status") == "invalid":
        parts.append('<div class="notice">The session\'s evidence manifest did '
                     'not validate: <span class="mono">'
                     f'{_esc(completeness.get("detail"))}</span></div></section>')
        return "".join(parts)
    lanes = session.get("evidence") or {}
    required = set(session.get("required_evidence_lanes") or [])
    missing = completeness.get("missing") or []
    if missing:
        parts.append('<div class="notice">missing required lanes: '
                     f'<span class="mono">{_esc(", ".join(missing))}</span></div>')
    parts.append('<div class="dimrow">')
    for lane, item in lanes.items():
        parts.append(_production_lane(lane, item, required=lane in required))
    parts.append('</div></section>')
    return "".join(parts)


# =========================================================================
# pin-to-contract (R9): the per-call pin form + result surfaces
# =========================================================================

def _pin_form(subject: Any, index: int, evidence_sha256: Any) -> str:
    """One candidate moment's pin form: a plain HTML POST to
    ``/calls/<subject>/pin`` that works with JavaScript off. The hidden
    ``evidence_sha256`` binds the pin to the exact evidence log this page
    rendered from, so a pin against a rebuilt sidecar refuses instead of
    pinning a different moment."""
    action = "/calls/%s/pin" % _quote(str(subject or ""), safe="")
    return (
        f'<form class="pinform" method="post" action="{_esc(action)}">'
        f'<input type="hidden" name="candidate" value="{int(index)}">'
        '<input type="hidden" name="evidence_sha256" '
        f'value="{_esc(evidence_sha256)}">'
        '<select name="expect">'
        '<option value="yield">expect yield</option>'
        '<option value="hold">expect hold</option></select> '
        '<button type="submit">Pin to contract</button>'
        '<span class="pinout mono" hidden></span></form>')


# Fetch enhancement for the pin forms: with JavaScript on, the form posts to
# the same route's JSON mirror and shows the contract id (or the refusal
# reason) inline; with JavaScript off, the form's own POST renders the full
# result page. Same-origin fetch carries the session cookie and the Origin
# header the CSRF fence checks.
_PIN_JS = """
<script>
(function () {
  "use strict";
  if (!window.fetch || !window.URLSearchParams || !window.FormData) { return; }
  document.addEventListener("submit", function (ev) {
    var form = ev.target;
    if (!form.classList || !form.classList.contains("pinform")) { return; }
    ev.preventDefault();
    var out = form.querySelector(".pinout");
    var button = form.querySelector("button");
    function show(text) {
      if (out) { out.hidden = false; out.textContent = " " + text; }
    }
    if (button) { button.disabled = true; }
    fetch(form.action + "?format=json", {
      method: "POST",
      body: new URLSearchParams(new FormData(form))
    }).then(function (r) {
      return r.json().then(function (m) { return {ok: r.ok, m: m}; });
    }).then(function (res) {
      show(res.ok ? "contract " + res.m.contract_id + " \\u00b7 " + res.m.dir
                  : (res.m.message || "pin refused"));
    }).catch(function () {
      show("the pin request did not complete; reload and retry");
    }).then(function () { if (button) { button.disabled = false; } });
  });
}());
</script>
"""


def render_pin_result(m: dict) -> str:
    """The no-JavaScript success page: the minted contract's id and bundle
    path, plus the way back to the call and the feed."""
    call_href = "/calls/%s" % _quote(str(m.get("subject") or ""), safe="")
    return (
        '<h2 class="vh">Pinned to contract</h2>'
        '<section class="card">'
        '<div class="grid">'
        + _kv("contract", str(m.get("contract_id")), mono=True)
        + _kv("bundle", str(m.get("dir")), mono=True)
        + _kv("label", str(m.get("label_id")), mono=True)
        + _kv("expect", str(m.get("expect")), mono=True)
        + '</div>'
        '<div class="cldim" style="margin-top:10px">Minted from candidate '
        f'moment <span class="mono">#{_esc(m.get("candidate"))}</span> of call '
        f'<span class="mono">{_esc(m.get("subject"))}</span> through the fleet '
        'label/contract machinery; verify it any time with <span class="mono">'
        f'{_esc(m.get("verify"))}</span>.</div>'
        '<div class="cldim" style="margin-top:6px">'
        f'<a class="drill" href="{_esc(call_href)}">back to this call</a> '
        '&middot; <a class="drill" href="/calls">back to the feed</a></div>'
        '</section>')


def render_pin_refused(reason: str) -> str:
    return ('<h2 class="vh">Pin refused</h2>'
            f'<div class="notice">{_esc(reason)}</div>'
            '<div class="cldim">Nothing was written: a refused pin leaves no '
            'contract, no label, and no registry row.</div>')


def render_write_refused(title: str, reason: str) -> str:
    return (f'<h2 class="vh">{_esc(title)}</h2>'
            f'<div class="notice">{_esc(reason)}</div>'
            '<div class="cldim">Nothing was written.</div>')


# =========================================================================
# View 8 -- Trends (per-day tiles)
# =========================================================================

def _console_unwired_notice(m: dict, what: str) -> Optional[str]:
    """The shared not-configured / no-sidecar notices, or ``None``."""
    if not m.get("configured"):
        return ('<div class="notice">Point the workspace at a production '
                f'evidence database to see {_esc(what)} here: <span class="mono">'
                'hotato ui --production-db DB --score-production</span>.</div>')
    if not (m.get("sidecar") or {}).get("present"):
        return ('<div class="notice">No score sidecar beside this evidence '
                'database yet. Start scoring with <span class="mono">hotato '
                'ui --production-db DB --score-production</span>, or build it '
                'once with <span class="mono">hotato ui --production-db DB '
                '--rebuild-scores</span>.</div>')
    return None


def _trend_tile(tile: dict, kinds: List[str]) -> str:
    day = f'<div class="td">{_esc(tile.get("day"))}</div>'
    if not tile.get("has_data"):
        return (f'<div class="tile nodata">{day}'
                '<div class="nodata-txt">no data</div></div>')
    states = tile.get("states") or {}
    parts = [f'<div class="tile">{day}',
             f'<div class="tv">{_esc(tile.get("calls_scored"))}</div>'
             '<div class="cldim">calls scored</div>']
    others = []
    if states.get("NOT_SCORABLE"):
        others.append(f'{states["NOT_SCORABLE"]} not scorable')
    if states.get("ERROR"):
        others.append(f'{states["ERROR"]} error')
    if others:
        parts.append(f'<div class="cldim">{_esc(" · ".join(others))}</div>')
    incidents = tile.get("incidents")
    parts.append('<div style="margin-top:6px">')
    if incidents is None:
        parts.append('<div class="cldim">incidents: '
                     '<span class="nodata-txt">no data</span></div>')
    else:
        for kind in kinds:
            parts.append(f'<div class="cldim"><span class="rel">{_esc(kind)}'
                         f'</span> <span class="mono">{_esc(incidents.get(kind, 0))}'
                         '</span></div>')
    parts.append('</div></div>')
    return "".join(parts)


def render_console_trends(m: dict) -> str:
    window = m.get("window") or {}
    parts = ['<h2 class="vh">Trends</h2>',
             '<p class="vsub">One tile per UTC day: calls scored and incidents '
             '(scorer-surfaced candidate moments) by type, from the console '
             'score sidecar. A day with no score record reads no data.</p>']
    notice = _console_unwired_notice(m, "per-day trends")
    if notice:
        parts.append(notice)
        return "".join(parts)
    parts.append(
        '<form class="filters" method="get" action="/trends">'
        f'<label>days<input name="days" value="{_esc(window.get("days") or "")}">'
        '</label>'
        f'<label>end (UTC day)<input name="end" value="{_esc(window.get("end") or "")}" '
        'placeholder="YYYY-MM-DD"></label>'
        '<button type="submit">show</button></form>')
    latest = m.get("latest_day_with_data")
    parts.append(
        '<div class="cldim" style="margin-bottom:10px">'
        f'<span class="mono">{_esc(window.get("start"))}</span> to '
        f'<span class="mono">{_esc(window.get("end"))}</span> &middot; '
        f'<span class="mono">{_esc(m.get("days_with_data", 0))}</span> of '
        f'<span class="mono">{_esc(window.get("days"))}</span> days with data '
        f'&middot; day = <span class="mono">{_esc(m.get("day_authority"))}</span>'
        '</div>')
    if latest and latest not in {t.get("day") for t in m.get("days") or []}:
        href = "/trends?" + _urlencode([("days", window.get("days")),
                                        ("end", latest)])
        parts.append('<div class="notice">The latest day with data is '
                     f'<span class="mono">{_esc(latest)}</span>, outside this '
                     f'window: <a class="drill" href="{_esc(href)}">show the '
                     'window ending that day</a>.</div>')
    kinds = m.get("incident_kinds") or []
    parts.append('<div class="tiles">')
    for tile in m.get("days") or []:
        parts.append(_trend_tile(tile, kinds))
    parts.append('</div>')
    return "".join(parts)


# =========================================================================
# View 9 -- Review queue
# =========================================================================

def _review_form(row: dict) -> str:
    """One flagged call's label form. Plain HTML POST; neither the label nor
    the reviewer is pre-filled -- a person chooses both."""
    action = "/review/%s/label" % _quote(str(row.get("subject") or ""), safe="")
    opts = ['<option value="">choose rubric</option>']
    for item in row.get("flagged") or []:
        opts.append(f'<option value="{_esc(item["rubric_id"])}">'
                    f'{_esc(item["rubric_id"])}</option>')
    return (
        f'<form class="reviewform" method="post" action="{_esc(action)}">'
        '<input type="hidden" name="evidence_sha256" '
        f'value="{_esc(row.get("evidence_sha256"))}">'
        f'<select name="rubric" required>{"".join(opts)}</select>'
        '<label><input type="radio" name="label" value="pass" required> pass '
        '(meets the rubric: the flag was wrong)</label>'
        '<label><input type="radio" name="label" value="fail"> fail '
        '(a failure: the flag was right)</label>'
        '<input name="reviewer" required maxlength="120" '
        'placeholder="reviewer name">'
        '<input name="note" maxlength="2000" placeholder="note (optional)">'
        '<button type="submit">Record label</button></form>')


def render_review_queue(m: dict) -> str:
    labels = m.get("labels") or {}
    parts = ['<h2 class="vh">Review</h2>',
             '<p class="vsub">Calls the scorer flagged (at least one candidate '
             'moment). Record a pass or fail per flagged rubric under your '
             'name; each label is saved as one JSON file and feeds '
             '<span class="mono">hotato test calibrate --review-labels</span>.'
             '</p>',
             '<p class="vsub"><b>pass</b> = the call meets this rubric (the '
             'flag was wrong); <b>fail</b> = the call fails this rubric (the '
             'flag was right). A flag counts as an automated fail, so '
             'calibration reads a fail label as agreement.</p>']
    parts.append(
        '<div class="cldim" style="margin-bottom:10px">labels '
        f'<span class="mono">{_esc(labels.get("dir"))}</span> &middot; '
        f'<span class="mono">{_esc(labels.get("count", 0))}</span> recorded '
        f'&middot; calibrate: <span class="mono">{_esc(labels.get("calibrate"))}'
        '</span></div>')
    if labels.get("unreadable"):
        parts.append('<div class="notice">Unreadable label file(s), not '
                     'counted: <span class="mono">'
                     f'{_esc(", ".join(labels["unreadable"]))}</span></div>')
    notice = _console_unwired_notice(m, "the review queue")
    if notice:
        parts.append(notice)
        return "".join(parts)
    rows = m.get("rows") or []
    parts.append(f'<div class="cldim" style="margin-bottom:10px">'
                 f'<span class="mono">{_esc(m.get("row_count", 0))}</span> of '
                 f'<span class="mono">{_esc(m.get("flagged_total", 0))}</span> '
                 'flagged calls shown (newest arrival first).</div>')
    if not rows:
        parts.append('<div class="notice">No flagged calls to review.</div>')
        return "".join(parts)
    parts.append('<div class="tablewrap"><table class="ws"><thead><tr>'
                 '<th>call</th><th>flagged rubrics</th><th>labels</th>'
                 '</tr></thead><tbody>')
    for row in rows:
        flagged = "".join(
            f'<div><span class="rel">{_esc(f["rubric_id"])}</span> '
            f'<span class="mono">{_esc(f["candidate_count"])} moment(s)</span>'
            '</div>' for f in row.get("flagged") or [])
        recorded = "".join(
            f'<div>{_status_chip(lab["label"].upper())} '
            f'<span class="rel">{_esc(lab["rubric_id"])}</span> '
            f'<span class="cldim">{_esc(lab["reviewer"])} &middot; '
            f'{_esc(lab["created_at"])}</span></div>'
            for lab in row.get("labels") or []
        ) or '<span class="dash">-</span>'
        parts.append(
            f'<tr><td class="mono">{_call_link(row["subject"])}'
            f'<div class="cldim">{_esc(row.get("reason") or "")}</div></td>'
            f'<td>{flagged}</td>'
            f'<td>{recorded}{_review_form(row)}</td></tr>')
    parts.append('</tbody></table></div>')
    return "".join(parts)


def render_review_label_result(m: dict) -> str:
    lab = m.get("label") or {}
    return (
        '<h2 class="vh">Label recorded</h2>'
        '<section class="card"><div class="grid">'
        + _kv("call", str(lab.get("subject")), mono=True)
        + _kv("rubric", str(lab.get("rubric_id")), mono=True)
        + _kv("label", str(lab.get("label")), mono=True)
        + _kv("reviewer", str(lab.get("reviewer")))
        + _kv("label id", str(lab.get("label_id")), mono=True)
        + '</div>'
        f'<div class="cldim" style="margin-top:10px">Saved as <span class="mono">'
        f'{_esc(m.get("path"))}</span>.</div>'
        '<div class="cldim" style="margin-top:6px">'
        '<a class="drill" href="/review">back to the review queue</a></div>'
        '</section>')


# =========================================================================
# error pages
# =========================================================================

def render_404(what: str) -> str:
    return (f'<h2 class="vh">Not found</h2><div class="notice">{_esc(what)}</div>')


def render_400(what: str) -> str:
    return (f'<h2 class="vh">Bad request</h2><div class="notice">{_esc(what)}</div>')


_GATE_CSS = ("""
.gate{max-width:560px;margin:0 auto}
.gate .brand{display:flex;align-items:center;gap:12px;margin:8vh 0 22px}
.gate .mark{width:36px;height:36px;border-radius:11px;background:%(ember)s;flex:none;
 box-shadow:0 6px 18px -8px %(ember)s}
.gate h1{font-size:23px;font-weight:700;margin:0;letter-spacing:-0.01em}
.gate .lede{color:%(cream)s;font-size:14.5px;margin:0 0 22px;line-height:1.6}
.gate ol{margin:0 0 20px;padding-left:20px;line-height:1.75;font-size:14px;color:%(cream)s}
.gate ol li{margin:0 0 4px}
.gate code{color:%(ember)s;font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
 font-size:13px}
.gate .urlbox{background:%(card2)s;border:1px solid %(line)s;border-left:3px solid %(ember)s;
 border-radius:10px;padding:12px 14px;font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
 font-size:13px;color:%(cream)s;word-break:break-all;margin:0 0 22px}
.gate .note{color:%(muted)s;font-size:12.5px;border-top:1px solid %(line)s;padding-top:16px;
 line-height:1.65}
""") % _C


def _standalone_page(title: str, inner: str) -> str:
    """A self-contained, unauthenticated page in the workspace house style (warm
    charcoal ground, ember mark). It shares no workspace data and never shows the
    token; used for the courtesy landing page and the access-token notice."""
    css = _REPORT_CSS + _GATE_CSS
    return (
        "<!doctype html>\n<html lang=\"en\"><head>"
        "<meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">"
        "<meta name=\"referrer\" content=\"no-referrer\">"
        f"<title>{_esc(title)} · hotato workspace</title>"
        f"<style>{css}</style></head><body><div class=\"wrap\">"
        f"<div class=\"gate\">{inner}</div></div></body></html>"
    )


def render_landing_html(*, workspace: str, host_display: str = "") -> str:
    """The courtesy home page shown when the workspace root is opened without a
    token. It welcomes the user, explains this is their local read-only workspace,
    and shows exactly how to get in. It reveals no token and no workspace data."""
    ws = _esc(workspace)
    host = _esc(host_display or "127.0.0.1:8321")
    inner = (
        '<div class="brand"><div class="mark"></div>'
        '<h1>hotato workspace</h1></div>'
        f'<p class="lede">This is your local workspace for <b>{ws}</b>. It runs on '
        'this machine and is read-only. Open it with the access link that hotato '
        'printed in your terminal.</p>'
        '<ol>'
        '<li>Switch to the terminal where you ran <code>hotato ui</code>.</li>'
        '<li>Open the link it printed (it looks like the one below), or click it.</li>'
        '<li>Closed that terminal? Run <code>hotato ui</code> again to reprint '
        'the link.</li>'
        '</ol>'
        f'<div class="urlbox">http://{host}/?token=…</div>'
        '<div class="note">The access token stays in your terminal and is never '
        'shown on this page. Nothing leaves this machine: the workspace is served '
        'locally, read-only, with no telemetry and no external calls.</div>'
    )
    return _standalone_page("Local workspace", inner)


def render_401_html(*, host_display: str = "") -> str:
    """The access-token notice returned for a token-gated path opened without a
    valid token (HTML clients). It points the user to the workspace home for
    step-by-step access and to the bearer header for API clients."""
    host = _esc(host_display or "127.0.0.1:8321")
    inner = (
        '<div class="brand"><div class="mark"></div>'
        '<h1>Access token needed</h1></div>'
        '<p class="lede">This view needs the workspace access token. Open the '
        'workspace home for step-by-step access, or send the token as a bearer '
        'header from an API client.</p>'
        f'<div class="urlbox">http://{host}/</div>'
        '<div class="note">Open <code>/</code> to see how to get in, or send '
        '<code>Authorization: Bearer &lt;token&gt;</code>. The workspace is local '
        'and read-only.</div>'
    )
    return _standalone_page("Access token needed", inner)



# =========================================================================
# View 10 -- Alerts
# =========================================================================

def _epoch_iso(value) -> str:
    import datetime as _dt

    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return str(value)
    try:
        return _dt.datetime.fromtimestamp(float(value), _dt.timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ")
    except (OverflowError, OSError, ValueError):
        return str(value)


def render_alerts(m: dict) -> str:
    parts = ['<h2 class="vh">Alerts</h2>',
             '<p class="vsub">Every stored alert transition, newest first: the '
             'production alert rules (stored with the production evidence) '
             'and the call monitor\'s rules (<span class="mono">'
             'hotato monitor run</span>), each from its own source.</p>']
    prod = m.get("production") or {}
    parts.append('<section class="card"><div class="cvsub">production alert '
                 'transitions</div>')
    if not prod.get("configured"):
        parts.append('<div class="cldim">Not wired: start with <span class="mono">'
                     '--production-db DB</span> to list them.</div></section>')
    else:
        rows = prod.get("transitions") or []
        parts.append('<div class="cldim">%d of %d transition(s)%s</div>' % (
            len(rows), prod.get("total", 0),
            " (bounded view)" if prod.get("truncated") else ""))
        if rows:
            parts.append('<div class="tablewrap"><table class="ws"><thead><tr>'
                         '<th>time (UTC)</th><th>state</th><th>rule</th>'
                         '<th>session</th><th>condition</th><th>from</th>'
                         '</tr></thead><tbody>')
            for r in rows:
                parts.append(
                    f'<tr><td class="mono">{_esc(_epoch_iso(r.get("at")))}</td>'
                    f'<td>{_production_state_chip(str(r.get("state")))}</td>'
                    f'<td class="mono">{_esc(r.get("rule_id"))}</td>'
                    f'<td class="mono">{_esc(r.get("session_id"))}</td>'
                    f'<td class="mono">{_esc(r.get("condition"))}</td>'
                    f'<td class="mono">{_esc(r.get("previous_state") or "-")}</td></tr>')
            parts.append('</tbody></table></div>')
        parts.append('</section>')
    mon = m.get("monitor") or {}
    parts.append('<section class="card"><div class="cvsub">call monitor alerts'
                 '</div>')
    if not mon.get("configured"):
        parts.append('<div class="cldim">Not wired: start with <span class="mono">'
                     '--monitor-store DIR</span> (the <span class="mono">hotato '
                     'monitor run --store</span> directory) to list them.</div>'
                     '</section>')
        return "".join(parts)
    open_now = mon.get("open") or []
    parts.append('<div class="cldim">%d of %d transition(s) &middot; open now: %s'
                 '</div>' % (
                     mon.get("returned", 0), mon.get("total", 0),
                     _esc(", ".join(f'{o["rule_id"]} ({o["agent_id"] or "all agents"})'
                                    for o in open_now) or "none")))
    rows = mon.get("transitions") or []
    if rows:
        parts.append('<div class="tablewrap"><table class="ws"><thead><tr>'
                     '<th>time (UTC)</th><th>state</th><th>rule</th><th>agent</th>'
                     '<th>call</th><th>what matched</th></tr></thead><tbody>')
        for r in rows:
            parts.append(
                f'<tr><td class="mono">{_esc(r.get("at") or "-")}</td>'
                f'<td>{_production_state_chip(str(r.get("state")))}</td>'
                f'<td class="mono">{_esc(r.get("rule_id"))}</td>'
                f'<td class="mono">{_esc(r.get("agent_id") or "all agents")}</td>'
                f'<td class="mono">{_esc(r.get("call_id") or "-")}</td>'
                f'<td>{_esc(r.get("detail") or "")}</td></tr>')
        parts.append('</tbody></table></div>')
    parts.append('</section>')
    return "".join(parts)


# =========================================================================
# View 11 -- Monitor trends
# =========================================================================

def _monitor_tile(tile: dict, kinds: List[str]) -> str:
    day = f'<div class="td">{_esc(tile.get("day"))}</div>'
    if not tile.get("has_data"):
        return (f'<div class="tile nodata">{day}'
                '<div class="nodata-txt">no data</div></div>')
    vss = tile.get("voice_stability_score")
    parts = [f'<div class="tile">{day}',
             f'<div class="tv">{_esc("n/a" if vss is None else vss)}</div>'
             '<div class="cldim">Voice Stability Score</div>',
             f'<div class="cldim">{_esc(tile.get("calls"))} calls &middot; '
             f'{_esc(tile.get("alerts_fired"))} alerts</div>']
    incidents = tile.get("incidents")
    parts.append('<div style="margin-top:6px">')
    if incidents is None:
        parts.append('<div class="cldim">incidents: '
                     '<span class="nodata-txt">no data</span></div>')
    else:
        for kind in kinds:
            parts.append(f'<div class="cldim"><span class="rel">{_esc(kind)}'
                         f'</span> <span class="mono">{_esc(incidents.get(kind, 0))}'
                         '</span></div>')
    parts.append('</div></div>')
    return "".join(parts)


def render_monitor_trends(m: dict) -> str:
    parts = ['<h2 class="vh">Monitor</h2>',
             '<p class="vsub">One tile per UTC day of monitored calls: the Voice '
             'Stability Score over that day\'s two-channel calls, incidents by '
             'type and alerts fired, plus every drift rule\'s status. A day '
             'with no call reads no data.</p>']
    if not m.get("configured"):
        parts.append('<div class="notice">No monitor store is wired: start with '
                     '<span class="mono">--monitor-store DIR</span>, the '
                     '<span class="mono">hotato monitor run --store</span> '
                     'directory.</div>')
        return "".join(parts)
    window = m.get("window") or {}
    parts.append(
        '<form class="filters" method="get" action="/monitor">'
        f'<label>days<input name="days" value="{_esc(window.get("days") or "")}">'
        '</label>'
        f'<label>end (UTC day)<input name="end" value="{_esc(window.get("end") or "")}" '
        'placeholder="YYYY-MM-DD"></label>'
        f'<label>agent<input name="agent" value="{_esc(m.get("agent") or "")}">'
        '</label><button type="submit">show</button></form>')
    t = m.get("totals") or {}
    vss = t.get("voice_stability_score")
    parts.append('<section class="card"><div class="grid">'
                 + _kv("calls", str(t.get("calls", 0)))
                 + _kv("Voice Stability Score", "n/a" if vss is None else str(vss))
                 + _kv("two-channel calls", str(t.get("dual_scored", 0)))
                 + _kv("alerts fired", str(t.get("alerts_fired", 0)))
                 + '</div><div class="cldim" style="margin-top:10px">'
                 f'<span class="mono">{_esc(window.get("start"))}</span> to '
                 f'<span class="mono">{_esc(window.get("end"))}</span> &middot; '
                 f'<span class="mono">{_esc(m.get("days_with_data", 0))}</span> of '
                 f'<span class="mono">{_esc(window.get("days"))}</span> days with '
                 'calls</div></section>')
    drift = m.get("drift") or []
    if drift:
        parts.append('<section class="card"><div class="cvsub">drift rules</div>'
                     '<div class="tablewrap"><table class="ws"><thead><tr>'
                     '<th>rule</th><th>agent</th><th>status</th><th>metric</th>'
                     '<th>baseline</th><th>recent</th><th>change</th>'
                     '<th>threshold</th></tr></thead><tbody>')
        for r in drift:
            if r.get("status") == "INCONCLUSIVE":
                base = f'{r.get("n_baseline")} of {r.get("need_baseline")} calls'
                rec = f'{r.get("n_recent")} of {r.get("need_recent")} calls'
            else:
                base, rec = r.get("baseline_mean"), r.get("recent_mean")
            parts.append(
                f'<tr><td class="mono">{_esc(r.get("rule_id"))}</td>'
                f'<td class="mono">{_esc(r.get("agent_id") or "all agents")}</td>'
                f'<td class="mono">{_esc(r.get("status"))}</td>'
                f'<td class="mono">{_esc(r.get("metric"))}</td>'
                f'<td class="mono">{_esc(base)}</td><td class="mono">{_esc(rec)}</td>'
                f'<td class="mono">{_esc("-" if r.get("change") is None else r.get("change"))}</td>'
                f'<td class="mono">{_esc(r.get("threshold"))}</td></tr>')
        parts.append('</tbody></table></div></section>')
    kinds = m.get("incident_kinds") or []
    parts.append('<div class="tiles">')
    for tile in m.get("days") or []:
        parts.append(_monitor_tile(tile, kinds))
    parts.append('</div>')
    if m.get("unreadable_events"):
        parts.append('<div class="notice">%d event file(s) could not be read and '
                     'are not counted.</div>' % len(m["unreadable_events"]))
    return "".join(parts)
