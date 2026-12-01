"""Render a leaderboard results file as a static HTML fragment.

The fragment is one ``<section class="hotato-leaderboard">`` with no scripts,
no external assets and no inline styles, so a static site can include it as-is
and style it with its own CSS. Every row carries the run date, the hotato
version, the battery version and the config hash it was measured with, both as
``data-*`` attributes and as visible text; the section header repeats the run
stamp.
"""

from __future__ import annotations

import html
from typing import Any, Dict, List

from .harness import RESULTS_SCHEMA

__all__ = ["render_fragment", "format_cell"]


def _e(value: Any) -> str:
    return html.escape(str(value), quote=True)


def _sec(v: Any) -> str:
    return f"{float(v):.2f} s"


def format_cell(agg: Dict[str, Any]) -> str:
    """One metric aggregate as text: ``0.29 s (0.27-0.31, n=5)`` or ``80% (4/5)``."""
    if agg.get("unit") == "rate":
        if not agg.get("n"):
            return "no scored calls"
        return f"{round(agg['rate'] * 100)}% ({agg['k']}/{agg['n']})"
    if agg.get("median_sec") is None:
        return "no scored calls"
    return (f"{_sec(agg['median_sec'])} ({agg['p25_sec']:.2f}–"
            f"{agg['p75_sec']:.2f}, n={agg['n']})")


def _cell_html(agg: Dict[str, Any], rank: Any) -> str:
    attrs = f' data-rank="{_e(rank)}"' if rank is not None else ""
    if agg.get("unit") == "rate":
        if not agg.get("n"):
            return f'<td class="lb-cell lb-empty"{attrs}>no scored calls</td>'
        return (f'<td class="lb-cell"{attrs}><span class="lb-median">'
                f'{round(float(agg["rate"]) * 100)}%</span> <span class="lb-n">'
                f'{int(agg["k"])}/{int(agg["n"])}</span></td>')
    if agg.get("median_sec") is None:
        return f'<td class="lb-cell lb-empty"{attrs}>no scored calls</td>'
    return (f'<td class="lb-cell"{attrs}><span class="lb-median">'
            f'{_sec(agg["median_sec"])}</span> <span class="lb-spread">'
            f'{float(agg["p25_sec"]):.2f}–{float(agg["p75_sec"]):.2f}</span> '
            f'<span class="lb-n">n={int(agg["n"])}</span></td>')


def render_fragment(results: Dict[str, Any], *, method_href: str = "LEADERBOARD-METHOD.md") -> str:
    if results.get("schema") != RESULTS_SCHEMA:
        raise ValueError(f"not a leaderboard results file (schema {results.get('schema')!r})")
    run = results["run"]
    cols: List[Dict[str, Any]] = results["columns"]
    stamp = (f"Run {run['run_date']} · hotato {run['hotato_version']} · "
             f"battery {run['battery_id']} v{run['battery_version']} · "
             f"{run['repeats']} calls per scenario per target")
    first = cols[0] if cols else None
    order_note = (f"Rows are ordered by {first['scenario_title'].lower()} "
                  f"{first['label'].lower()}, then by each next column to break a "
                  f"tie; each column carries its own rank."
                  if first else "")
    out: List[str] = []
    out.append(
        f'<section class="hotato-leaderboard" data-schema="{_e(RESULTS_SCHEMA)}" '
        f'data-run-date="{_e(run["run_date"])}" '
        f'data-hotato-version="{_e(run["hotato_version"])}" '
        f'data-battery-version="{_e(run["battery_version"])}" '
        f'data-battery-sha256="{_e(run["battery_sha256"])}">')
    out.append('<header class="lb-header">')
    out.append("<h2>Turn-taking leaderboard</h2>")
    out.append(f'<p class="lb-stamp">{_e(stamp)}</p>')
    out.append("<p class=\"lb-lede\">Each platform's agent takes the same scripted "
               "calls. hotato measures the timing between the two voices of each "
               "two-channel recording: how fast the agent stops when the caller "
               "cuts in, how long both talk at once, whether it talks through a "
               "backchannel, and how long it waits before answering.</p>")
    out.append("</header>")
    out.append('<table class="lb-table">')
    out.append(f"<caption>Median over scored calls, interquartile range beside it, "
               f"n = scored probes. {_e(order_note)}</caption>")
    out.append("<thead><tr><th scope=\"col\">Rank</th><th scope=\"col\">Platform</th>"
               "<th scope=\"col\">Config</th>")
    for c in cols:
        better = "lower is better" if c["better"] == "lower" else "higher is better"
        out.append(f'<th scope="col" data-column="{_e(c["key"])}" title="{_e(better)}">'
                   f'<span class="lb-col-scenario">{_e(c["scenario_title"])}</span> '
                   f'<span class="lb-col-metric">{_e(c["label"])}</span></th>')
    out.append('<th scope="col">Calls scored</th><th scope="col">Measured with</th></tr></thead>')
    out.append("<tbody>")
    for t in results["targets"]:
        s = t["stamp"]
        rank = t["ranks"].get(first["key"]) if first else None
        origin = (' <span class="lb-badge lb-simulated">simulated</span>'
                  if t["origin"] == "simulated" else "")
        out.append(
            f'<tr data-target="{_e(t["id"])}" data-platform="{_e(t["platform"])}" '
            f'data-origin="{_e(t["origin"])}" data-run-date="{_e(s["run_date"])}" '
            f'data-hotato-version="{_e(s["hotato_version"])}" '
            f'data-battery-version="{_e(s["battery_version"])}" '
            f'data-config-sha256="{_e(s["config_sha256"])}">')
        out.append(f'<td class="lb-rank">{_e(rank) if rank is not None else "–"}</td>')
        out.append(f'<th scope="row" class="lb-platform">{_e(t["label"])}{origin}</th>')
        out.append(f'<td class="lb-config">{_e(t["config_rule"])}</td>')
        for c in cols:
            out.append(_cell_html(t["headline"][c["key"]], t["ranks"].get(c["key"])))
        calls = t["calls"]
        out.append(f'<td class="lb-calls">{int(calls["scored"])}/{int(calls["total"])}</td>')
        out.append(f'<td class="lb-provenance">{_e(s["run_date"])}, hotato '
                   f'{_e(s["hotato_version"])}, battery v{_e(s["battery_version"])}, '
                   f'config <code>{_e(s["config_sha256"][:12])}</code></td>')
        out.append("</tr>")
    out.append("</tbody></table>")
    out.append('<details class="lb-battery"><summary>The battery</summary><ul>')
    for sc in results["battery"]["scenarios"]:
        out.append(f'<li><strong>{_e(sc["title"])}</strong>: {_e(sc["what"])}</li>')
    out.append("</ul>")
    out.append(f'<p>Method, default-config rule and how to reproduce: '
               f'<a href="{_e(method_href)}">leaderboard method</a>.</p>')
    out.append("</details>")
    out.append("</section>")
    return "\n".join(out) + "\n"
