"""``hotato ab --handoff FILE.html``: the before/after page you can send.

It holds verdicts and timings of the pinned calls, and counts for the
variants. Agent commands, contract ids, file names, paths, transcripts and
audio are never read into it: every field is copied by name from the
``hotato.ab`` result. The bytes are scanned for audio before they are written.
"""

from __future__ import annotations

import os
from typing import Any, Callable, Dict, List, Optional

from . import audio_scan as _audio_scan
from . import handoff as _handoff

__all__ = ["check_path", "pair_status", "render_html", "write"]

FIXED, STILL, WORSE, SAME, UNSCORABLE = (
    "FIXED", "STILL FAILING", "WORSE", "PASSES IN BOTH", "NOT SCORABLE")

_CSS = (".FIXED,.PASSES{color:#0b6b2e}.STILL,.WORSE{color:#a00000}"
        ".bar{display:block;height:14px;background:#c0392b;margin-top:6px}")


def check_path(path: str) -> None:
    """Refuse a bad destination before any agent is started or billed."""
    if not path.lower().endswith((".html", ".htm")):
        raise ValueError("--handoff needs a file name ending in .html")
    if os.path.isdir(path):
        raise ValueError("--handoff names a folder; give a file name ending in .html")


def _usable(side: Optional[dict]) -> bool:
    return bool(side) and side["passed"] is not None and side["did_yield"] is not None


def pair_status(before: Optional[dict], after: Optional[dict]) -> str:
    """One pinned call's status. Nothing is FIXED unless both sides were
    measured: a crashed or refused replay is NOT SCORABLE."""
    if not (_usable(before) and _usable(after)):
        return UNSCORABLE
    if after["passed"]:
        return SAME if before["passed"] else FIXED
    return WORSE if before["passed"] else STILL


def _sec(x: Any) -> str:
    return "not measured" if x is None else f"{x:.2f} s"


def _call(n: int, pair: Dict[str, Any]) -> str:
    before, after = pair["a"], pair["b"]
    status = pair_status(before, after)
    longest = max([s["talk_over_sec"] or 0.0 for s in (before, after) if _usable(s)] or [0.0])

    def cells(show: Callable[[dict], str]) -> str:
        return "".join(f"<td>{show(s) if _usable(s) else 'not measured'}</td>"
                       for s in (before, after))

    def stop(s: dict) -> str:
        return _sec(s["seconds_to_yield"]) if s["did_yield"] else "did not stop for the caller"

    def talk(s: dict) -> str:
        t = s["talk_over_sec"]
        width = 0 if not t or not longest else max(1, round(100 * t / longest))
        return _sec(t) + (f'<span class="bar" style="width:{width}%"></span>' if width else "")

    want = ("the agent stops when the caller speaks" if pair["expect"] == "yield"
            else "the agent keeps talking")
    note = "" if status != UNSCORABLE else (
        "<p>At least one version could not be measured on this call, so there is no result.</p>")
    return (
        f'<h2>Pinned call {n}: <span class="sev {status.split()[0]}">{status}</span></h2>'
        f"<p>Expected: {want}.</p>{note}"
        "<table><tr><th></th><th>Before</th><th>After</th></tr>"
        f"<tr><th>Check</th>{cells(lambda s: 'PASS' if s['passed'] else 'FAIL')}</tr>"
        f"<tr><th>Agent stopped after</th>{cells(stop)}</tr>"
        f"<tr><th>Both talking</th>{cells(talk)}</tr></table>")


def render_html(res: Dict[str, Any]) -> str:
    from . import __version__

    pairs: List[Dict[str, Any]] = res["pinned"]
    if any(p["same_caller_audio"] is False for p in pairs):
        raise ValueError("--handoff refused: the two versions did not hear the same caller audio")
    n, a, b = res["trials"], res["a"]["held"], res["b"]["held"]
    counts = f"Before passed {a} of {n}; after passed {b} of {n}." if n else \
        "No call could be measured on both versions."
    if res["variants_per_contract"]:
        counts += (" This counts each pinned call plus "
                   f"{res['variants_per_contract']} timing variants of it.")
    if n == 1:
        counts += " One call shows this call only, not calls in general."
    if res["excluded"]:
        counts += f" Left out because a version could not be measured: {len(res['excluded'])}."
    same = ("<p>In every pinned call measured on both versions, the caller audio "
            "sent to each was identical (SHA-256).</p>"
            if any(p["same_caller_audio"] for p in pairs) else "")
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<meta name="hotato-contains-audio" content="false">'
        f"<title>hotato: before and after</title><style>{_handoff._CSS}{_CSS}</style></head><body>"
        f'<p class="banner">{_handoff.NO_AUDIO_BANNER}</p>'
        "<h1>The same calls, before and after</h1>"
        f"<p>{counts}</p>" + "".join(_call(i, p) for i, p in enumerate(pairs, 1)) + same
        + "<p>Left out on purpose: audio, transcripts, agent commands, call ids, file names "
        f"and paths.</p><p>hotato {_handoff._e(__version__)}</p></body></html>\n")


def write(res: Dict[str, Any], path: str, write_text: Callable[[str, str], None]) -> str:
    """Render, scan, then write ``path``. Nothing is written when the scan hits."""
    page = render_html(res)
    hits = _audio_scan.scan_bytes(page.encode("utf-8"))
    if hits:
        raise ValueError("refusing to write --handoff: possible audio (" + "; ".join(hits) + ")")
    folder = os.path.dirname(path)
    if folder:
        os.makedirs(folder, exist_ok=True)
    write_text(path, page)
    return path
