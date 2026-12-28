"""Before/after compare view for ``hotato prove``.

One self-contained HTML page: each pinned moment drawn twice on a shared
time axis (before the fix, after the fix) with its status chip (FIXED,
STILL FAILING, REGRESSED, SAME). Everything comes from the run envelopes
``prove`` already scored: the caller onset, the time to yield and the
talk-over seconds. Nothing is re-scored here and nothing is fetched; the
page works offline from file://.
"""

from __future__ import annotations

from typing import Dict, List, Optional

from . import autopsy_view as _v
from . import compare
from .signal_check import refusal_reason
from .verify import _event_key, _load_side

__all__ = ["compare_rows", "render_compare_html", "write_compare"]

_CSS_EXTRA = """
.cmpwrap{margin:0 0 14px}
.mrow{margin:10px 0 0;display:grid;grid-template-columns:70px minmax(0,1fr) 150px;gap:8px;align-items:center}
.mrow .lab{font-size:12px;font-weight:700;text-transform:uppercase;letter-spacing:.04em;color:var(--muted)}
.mrow svg{display:block;width:100%;height:44px;background:var(--card2);border-radius:6px}
.mrow .nums{font-size:12.5px;color:var(--muted);font-variant-numeric:tabular-nums}
.mrow .nums b{color:var(--ink)}
.chip.still,.chip.regr{background:var(--red)}
.chip.same{background:var(--muted)}
.mhead{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
.mhead .mid{font-weight:650}
@media (max-width:640px){.mrow{grid-template-columns:56px minmax(0,1fr)}.mrow .nums{grid-column:2}}
"""

_EPS = 1e-9


def _num(x) -> Optional[float]:
    return float(x) if isinstance(x, (int, float)) and not isinstance(x, bool) else None


def _facts(e: dict) -> dict:
    scorable = compare.scorable(e)
    v = (e.get("verdict") or {}) if scorable else {}
    m = e.get("measurements") or {}
    return {
        "passed": bool(v.get("passed")),
        "scorable": scorable,
        **({"reason": refusal_reason(e)} if not scorable else {}),
        "onset": _num(m.get("caller_onset_sec")),
        "yield": _num(v.get("seconds_to_yield")),
        "did_yield": v.get("did_yield"),
        "talk_over": _num(v.get("talk_over_sec")),
        "expected_yield": bool(e.get("expected_yield", True)),
    }


def compare_rows(before_events: List[dict], after_events: List[dict]) -> List[dict]:
    """Pair moments on event id; status from the two verdicts."""
    b_by = {k: e for e in before_events if (k := _event_key(e))}
    a_by = {k: e for e in after_events if (k := _event_key(e))}
    rows = []
    for key in sorted(set(b_by) & set(a_by)):
        b, a = _facts(b_by[key]), _facts(a_by[key])
        if not (b["scorable"] and a["scorable"]):
            status = "n/a"
        elif not b["passed"] and a["passed"]:
            status = "FIXED"
        elif not b["passed"] and not a["passed"]:
            status = "STILL FAILING"
        elif b["passed"] and not a["passed"]:
            status = "REGRESSED"
        else:
            status = "SAME"
        rows.append({"id": key, "title": b_by[key].get("title") or key,
                     "before": b, "after": a, "status": status})
    return rows


_CHIP = {"FIXED": "fixed", "STILL FAILING": "still", "REGRESSED": "regr",
         "SAME": "same", "n/a": "same"}


def _strip(f: dict, t_max: float, label: str) -> str:
    W, H = 600, 44

    def X(t):
        return max(0.0, min(W, t / t_max * W))

    out = [f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="{_v._esc(label)}">']
    out.append(f'<line x1="0" x2="{W}" y1="{H / 2}" y2="{H / 2}" stroke="var(--line)"/>')
    on, y, tov = f["onset"], f["yield"], f["talk_over"]
    if on is not None:
        end = on + (tov or 0.0)
        if tov:
            out.append(f'<rect x="{X(on):.1f}" y="6" width="{max(3.0, X(end) - X(on)):.1f}" '
                       f'height="{H - 12}" fill="var(--red)" fill-opacity="0.35"/>')
        out.append(f'<line x1="{X(on):.1f}" x2="{X(on):.1f}" y1="2" y2="{H - 2}" '
                   'stroke="var(--caller)" stroke-width="2" stroke-dasharray="3 3"/>')
    if on is not None and y is not None and f["did_yield"]:
        out.append(f'<line x1="{X(on + y):.1f}" x2="{X(on + y):.1f}" y1="2" y2="{H - 2}" '
                   'stroke="var(--green)" stroke-width="2.5"/>')
    out.append("</svg>")
    return "".join(out)


def _fmt(x: Optional[float]) -> str:
    return "n/a" if x is None else f"{x:.2f} s"


def _nums(f: dict) -> str:
    return (f'yield <b>{_fmt(f["yield"] if f["did_yield"] else None)}</b><br>'
            f'talk-over <b>{_fmt(f["talk_over"])}</b>')


def render_compare_html(rows: List[dict], *, before_label: str = "before",
                        after_label: str = "after", version: str = "") -> str:
    esc = _v._esc
    counts: Dict[str, int] = {}
    for r in rows:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    chips = "".join(f'<span class="chip {_CHIP[s]}">{esc(s)} {n}</span>'
                    for s, n in counts.items())
    t_max = 1.0
    for r in rows:
        for side in ("before", "after"):
            f = r[side]
            if f["onset"] is not None:
                t_max = max(t_max, f["onset"] + (f["yield"] or 0.0) + (f["talk_over"] or 0.0) + 1.0)
    cards = []
    for r in rows:
        body = [f'<section class="card cmpwrap" id="m-{esc(r["id"])}"><div class="mhead">'
                f'<span class="chip {_CHIP[r["status"]]}">{esc(r["status"])}</span>'
                f'<span class="mid">{esc(r["title"])}</span></div>']
        for lab, side, name in ((before_label, "before", "before the fix"),
                                (after_label, "after", "after the fix")):
            f = r[side]
            if not f["scorable"]:
                body.append(f'<div class="mrow"><span class="lab">{esc(lab)}</span>'
                            f'<span>Not judged: {esc(f["reason"])}</span></div>')
                continue
            aria = r["id"] + " " + name
            body.append(f'<div class="mrow"><span class="lab">{esc(lab)}</span>'
                        f'{_strip(f, t_max, aria)}'
                        f'<span class="nums">{_nums(f)}</span></div>')
        body.append("</section>")
        cards.append("".join(body))
    legend = ('<div class="legend"><span><span class="sw" style="background:var(--caller)"></span>caller starts</span>'
              '<span><span class="sw" style="background:var(--red);opacity:.5"></span>talk-over</span>'
              '<span><span class="sw" style="background:var(--green)"></span>agent yields</span></div>')
    title = f"hotato prove: {len(rows)} moment{'' if len(rows) == 1 else 's'}, before and after"
    return ('<!doctype html><html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            f'<title>{esc(title)}</title><style>{_v._CSS}{_CSS_EXTRA}</style></head><body>'
            '<main class="wrap"><div class="head"><span class="logo"></span><b>hotato</b>'
            f'<span>prove</span>{f"<span>hotato {esc(version)}</span>" if version else ""}</div>'
            f'<h1>{esc(title)}</h1><div class="chips">{chips}</div>{legend}'
            + "".join(cards) + '</main></body></html>\n')


def write_compare(before_path: str, after_path: str, out_path: str) -> Optional[str]:
    """Write the compare page; return the path, or None when nothing pairs."""
    from . import __version__

    _b, b_events = _load_side(before_path, "before")
    _a, a_events = _load_side(after_path, "after")
    rows = compare_rows(b_events, a_events)
    if not rows:
        return None
    with open(out_path, "w", encoding="utf-8") as fh:
        fh.write(render_compare_html(rows, version=__version__))
    return out_path
