"""``hotato ab --handoff FILE.html``: the before/after page you can send.

It holds the results and timings of the pinned calls. Every count on it is
counted from the calls it shows, so the top line cannot disagree with them;
variants are not on it. Agent commands, contract ids, file names, paths, transcripts and
audio are never read into it: every field is copied by name from the
``hotato.ab`` result. The bytes are scanned for audio before they are written.
"""

from __future__ import annotations

import os
import tempfile
from typing import Any, Callable, Dict, List

from . import audio_scan as _audio_scan
from . import handoff as _handoff

__all__ = ["check_path", "pair_status", "render_html", "write"]

FIXED, STILL, WORSE, SAME, UNSCORABLE = (
    "FIXED", "STILL FAILING", "WORSE", "PASSES IN BOTH", "NOT SCORABLE")

_CSS = (".FIXED,.PASSES{color:#0b6b2e}.STILL,.WORSE{color:#a00000}"
        ".bar{display:block;height:14px;background:#c0392b;margin-top:6px}")


def check_path(path: str) -> None:
    """Refuse a bad destination before any agent is started or billed: the
    folder is made and a file is written there and removed."""
    if not path.lower().endswith((".html", ".htm")):
        raise ValueError("--handoff needs a file name ending in .html")
    if os.path.isdir(path):
        raise ValueError("--handoff names a folder; give a file name ending in .html")
    folder = os.path.dirname(os.path.abspath(path))
    try:
        os.makedirs(folder, exist_ok=True)
        try:
            os.lstat(path)  # a name the system refuses (too long) fails here
        except FileNotFoundError:
            pass
        with tempfile.TemporaryFile(dir=folder):
            pass
    except OSError as exc:
        raise ValueError(f"--handoff cannot write there: {exc.strerror or exc}") from exc


def _usable(side: dict) -> bool:
    return side["passed"] is not None and side["did_yield"] is not None


def pair_status(before: dict, after: dict) -> str:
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
    # The bars compare the two sides, so there is none unless both were measured.
    longest = 0.0 if status == UNSCORABLE else max(s["talk_over_sec"] or 0.0 for s in (before, after))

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
    note = "".join(f"<p>{name}: no result, {s['no_result'] or 'the call could not be scored'}.</p>"
                   for name, s in (("Before", before), ("After", after)) if not _usable(s))
    checks = ""
    if any(_usable(s) and s["other_checks"] is not None for s in (before, after)):
        checks = ("<tr><th>Other checks saved with this call</th>"
                  f"{cells(lambda s: (s['other_checks'] or 'none').upper())}</tr>")
    return (
        f'<h2>Pinned call {n}: <span class="sev {status.split()[0]}">{status}</span></h2>'
        f"<p>Expected: {want}.</p>{note}"
        "<table><tr><th></th><th>Before</th><th>After</th></tr>"
        f"<tr><th>Result</th>{cells(lambda s: 'PASS' if s['passed'] else 'FAIL')}</tr>{checks}"
        f"<tr><th>Agent first stopped after</th>{cells(stop)}</tr>"
        f"<tr><th>Both talking, up to that stop</th>{cells(talk)}</tr></table>")


def render_html(res: Dict[str, Any]) -> str:
    from . import __version__
    from ._engine.score import ScoreConfig as _ScoreConfig

    limit = _ScoreConfig().max_search_sec
    pairs: List[Dict[str, Any]] = res["pinned"]
    if not pairs:
        raise ValueError("--handoff refused: the pinned contracts changed during the run, so no call can be paired")
    if any(p["same_caller_audio"] is False for p in pairs):
        raise ValueError("--handoff refused: the two versions did not hear the same caller audio")
    found = [pair_status(p["a"], p["b"]) for p in pairs]
    summary = f"Pinned calls: {len(pairs)}. " + ", ".join(
        f"{s} {found.count(s)}" for s in (FIXED, STILL, WORSE, SAME, UNSCORABLE) if s in found) + "."
    if len(pairs) == 1:
        summary += " One call shows this call only, not calls in general."
    if res["variants_per_contract"]:
        summary += " Timing variants were also run; this page shows the pinned calls only."
    same = ("<p>Both versions heard identical caller audio (SHA-256) in every call "
            "with a result.</p>" if any(s != UNSCORABLE for s in found) else "")
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<meta name="hotato-contains-audio" content="false">'
        f"<title>hotato: before and after</title><style>{_handoff._CSS}{_CSS}</style></head><body>"
        f'<p class="banner">{_handoff.NO_AUDIO_BANNER}</p>'
        "<h1>The same calls, before and after</h1>"
        f"<p>{summary}</p>" + "".join(_call(i, p) for i, p in enumerate(pairs, 1))
        + "<p>Times start when the caller speaks and end at the agent's first stop, or after "
        f"{limit:g} seconds if it does not stop. Anything the agent says after that is not "
        "measured here.</p>" + same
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
