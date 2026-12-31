"""Turn-taking, as the console shows it: the verdict of one call against its
persona's expectation, the silences in a two-track timeline, the timeline
drawing, and the commands that pin a failing call as a CI regression test.

Standard library plus the hotato core only, so it runs and tests anywhere.
Every number comes from the scanner's own candidates (``hotato scan``) or from
the timeline spans the console stores; nothing here re-measures audio.
"""

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .. import incident_actions as _rule
from .._advice import onset_text, quote_path
from ..theme import REPORT as _C

# The scanner's own bars: a reportable silence starts at its 2.0 s gap minimum,
# and dead air (the autopsy's critical bar) at 5.0 s.
SILENCE_MIN_S = 2.0
DEAD_AIR_S = 5.0
CRITERION = "Turn-taking"
# Persona categories whose expectation is a turn-taking behaviour, in words.
EXPECTS = {
    "should_yield": "the agent stops talking when the caller takes the floor",
    "should_hold": "the agent keeps talking through a backchannel",
    "should_reprompt": "the agent does not leave the caller in silence",
    "should_wait": "the agent does not start while the caller is mid-turn",
}
PINNABLE = _rule.PINNABLE_KINDS


def is_pinnable(incident: Dict[str, Any]) -> bool:
    """Whether the one rule (:mod:`hotato.incident_actions`) lets this
    incident become a yield/hold test."""
    return (incident.get("pinnable", True) and
            bool(_rule.eligible_actions(_rule.normalize(incident))))

Span = Tuple[float, float]


def _spans(tl: Dict[str, Any], key: str) -> List[Span]:
    out = []
    for pair in tl.get(key) or []:
        try:
            a, b = float(pair[0]), float(pair[1])
        except (TypeError, ValueError, IndexError):
            continue
        if b > a:
            out.append((a, b))
    return sorted(out)


def silences(tl: Dict[str, Any], min_s: float = SILENCE_MIN_S) -> List[Span]:
    """Stretches of ``min_s`` or more where neither track is active, from the
    first activity to the end of the call (the lead-in before anyone speaks is
    not a silence anyone sat through)."""
    if not isinstance(tl, dict) or not tl.get("duration"):
        return []
    merged: List[List[float]] = []
    for a, b in sorted(_spans(tl, "caller_spans") + _spans(tl, "agent_spans")):
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    if not merged:
        return []
    gaps = [(merged[i][1], merged[i + 1][0]) for i in range(len(merged) - 1)]
    gaps.append((merged[-1][1], float(tl["duration"])))
    return [(round(a, 3), round(b, 3)) for a, b in gaps if b - a >= min_s]


def recording_summary(tl: Any) -> str:
    """What the timeline measured, in words: the both-talking bands and the
    silences, so a scenario's description can be read against the recording.
    A band is overlap, not a fault: who cut in, and so whether it is a
    talk-over or a missed interruption, is the timing layer's (timing.py)."""
    if not isinstance(tl, dict) or not tl.get("duration"):
        return ""
    over = [b - a for a, b in _spans(tl, "talkover_spans") if b - a >= 0.1]
    quiet = [b - a for a, b in silences(tl)]
    parts = []
    if over:
        each = ", ".join(f"{x:.2f} s" for x in over[:4]) + (", ..." if len(over) > 4 else "")
        parts.append(f"{len(over)} stretch{'es' * (len(over) != 1)} of both talking ({each})")
    else:
        parts.append("no overlap")
    if quiet:
        parts.append(f"{len(quiet)} silence{'s' * (len(quiet) != 1)} of 2 s or more "
                     f"(longest {max(quiet):.2f} s)")
    else:
        parts.append("no silence of 2 s or more")
    return f"{float(tl['duration']):.1f} s call: " + "; ".join(parts) + "."


# ------------------------------------------------------------------- verdicts

def _talk_over_in(bands: Sequence[Span], windows: Sequence[Span]) -> float:
    """Seconds of talk-over band that meet any of the windows."""
    return sum(b - a for a, b in bands
               if any(a < w1 and b > w0 for w0, w1 in windows))


def _caller_run(tl: Dict[str, Any], t: float) -> Optional[Span]:
    for a, b in _spans(tl, "caller_spans"):
        if a - 0.02 <= t < b:
            return (a, b)
    return None


def _verdict(ok: Optional[bool], explanation: str, category: str) -> Dict[str, Any]:
    verdict = "unknown" if ok is None else "pass" if ok else "fail"
    return {"criterion": f"{CRITERION}: {EXPECTS[category]}", "verdict": verdict,
            "confidence": 1.0, "evidence": "", "explanation": explanation}


def _not_exercised(category: str, echo: bool) -> List[Dict[str, Any]]:
    why = ("not judged: the caller channel may carry the agent's own echo" if echo
           else "not judged: the caller never spoke while the agent was talking")
    return [_verdict(None, why, category)]


def turn_verdicts(category: str, candidates: Sequence[Dict[str, Any]],
                  tl: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """The persona's turn-taking expectation judged on the scanner's candidate
    moments: the listed ``candidates`` plus the scan's ``unlisted`` evidence (a
    cut-in the agent yielded to promptly, a backchannel it talked through),
    in time order, since a should_yield or should_hold verdict rests on exactly
    the moments the listing leaves out. Returns ``(verdicts, focus)``: an ``unknown`` verdict when the call
    never exercised the expectation (an echo is not a caller), and ``focus`` names the
    moment the verdict rests on ({"onset", "yield_abs", "expect"}) for the
    timeline markers and the pin command."""
    if category not in EXPECTS:
        return [], {}
    echo = {round(float(c["t_sec"]), 2) for c in candidates
            if c["kind"] == "echo_correlated_activity"}
    overlaps = [c for c in candidates if c["kind"] == "overlap_while_agent_talking"
                and round(float(c["t_sec"]), 2) not in echo]
    bands = _spans(tl, "talkover_spans")

    def reaction(c):
        return c.get("agent_reaction") or {}

    if category in ("should_yield", "should_hold") and not overlaps:
        return _not_exercised(category, bool(echo)), {}

    if category == "should_yield":
        missed = [c for c in overlaps if not reaction(c).get("went_silent_within_search")]
        if missed:
            win = [(float(c["t_sec"]), float(c["t_sec"])
                    + float(reaction(c).get("search_window_sec") or 3.0)) for c in missed]
            # The scanner's measured overlap for one missed onset; for several,
            # the talk-over band seconds inside their windows (the same frames,
            # without counting a band twice when two windows share it).
            measured = [float((c.get("durations") or {}).get("overlap_sec") or 0)
                        for c in missed]
            over = measured[0] if len(missed) == 1 else (
                _talk_over_in(bands, win) or max(measured))
            lead = "did not yield" if len(overlaps) == 1 else \
                f"did not yield to {len(missed)} of {len(overlaps)} caller onsets"
            return [_verdict(False, f"{lead}: missed interruption, {over:.2f} s over the caller",
                             category)], \
                {"onset": float(missed[0]["t_sec"]), "yield_abs": None, "expect": "yield"}
        slow = max(overlaps, key=lambda c: float(reaction(c).get("after_sec") or 0))
        after = float(reaction(slow).get("after_sec") or 0)
        lead = "yielded" if len(overlaps) == 1 else f"yielded to all {len(overlaps)} caller onsets"
        return [_verdict(True, f"{lead} within {after:.2f} s", category)], \
            {"onset": float(slow["t_sec"]), "yield_abs": round(float(slow["t_sec"]) + after, 3)}

    if category == "should_hold":
        stopped = [c for c in overlaps if reaction(c).get("went_silent_within_search")]
        if stopped:
            c = stopped[0]
            run = _caller_run(tl, float(c["t_sec"]))
            size = f"a {run[1] - run[0]:.2f} s backchannel" if run else "a backchannel"
            after = float(reaction(c).get("after_sec") or 0)
            return [_verdict(False, f"stopped talking for {size}", category)], \
                {"onset": float(c["t_sec"]), "yield_abs": round(float(c["t_sec"]) + after, 3),
                 "expect": "hold"}
        n = len(overlaps)
        return [_verdict(True, f"held the floor through {n} backchannel{'s' * (n != 1)}",
                         category)], {"onset": float(overlaps[0]["t_sec"]), "yield_abs": None}

    if category == "should_reprompt":
        gaps = [(float((c.get("durations") or {}).get("gap_sec")
                       or (c.get("durations") or {}).get("trailing_silence_sec") or 0), c)
                for c in candidates if c["kind"] in ("long_response_gap", "agent_stop_no_caller")]
        dead = [(g, c) for g, c in gaps if g >= DEAD_AIR_S]
        if dead:
            g, c = max(dead, key=lambda x: x[0])
            who = "after the caller stopped" if c["kind"] == "long_response_gap" \
                else "after the agent stopped"
            return [_verdict(False, f"left {g:.2f} s of silence {who}", category)], {}
        return [_verdict(True, f"no silence of {DEAD_AIR_S:.1f} s or more", category)], {}

    # should_wait
    early = [c for c in candidates if c["kind"] == "agent_start_during_caller"]
    if early:
        c = early[0]
        ov = float((c.get("durations") or {}).get("overlap_sec") or 0)
        return [_verdict(False, f"talk-over: started while the caller was mid-turn, "
                                f"{ov:.2f} s overlap", category)], \
            {"onset": float(c["t_sec"]), "yield_abs": None}
    return [_verdict(True, "never started while the caller was talking", category)], {}


def without_unclear_passes(verdicts: List[Dict[str, Any]],
                           signal: Dict[str, Any]) -> List[Dict[str, Any]]:
    """``verdicts`` with every pass turned into "not judged" when the recording
    was too unclear (``signal`` is the scan's ``signal_check``): what the agent
    did wrong can be what nobody could hear. A failure was heard and stays."""
    if signal.get("judged", True):
        return verdicts
    why = "not judged: " + str(signal.get("message") or "").partition("judged: ")[2]
    return [dict(v, verdict="unknown", explanation=why) if v["verdict"] == "pass" else v
            for v in verdicts]


def reason(verdicts: Sequence[Dict[str, Any]], limit: int = 90) -> str:
    """The one line a status chip carries: the first failed verdict's reason,
    else the first unchecked rule, then the turn-taking result."""
    for want in ("fail", "unknown", "pass"):
        for v in verdicts or []:
            if v.get("verdict") != want:
                continue
            if want == "pass" and not str(v.get("criterion", "")).startswith(CRITERION):
                continue
            text = str(v.get("explanation") or "").strip()
            return text if len(text) <= limit else text[:limit - 1] + "…"
    return ""


# ------------------------------------------------------------------ incidents

def moments(candidates: Sequence[Dict[str, Any]], apx: Optional[str]) -> List[Dict[str, Any]]:
    """The scanner's candidates as incidents, in the shape the Calls pages show
    (type, severity, at_s, detail) plus the autopsy ref ``hotato pin`` takes:
    ``hotato check`` ranks the same candidates in the same order."""
    from ..autopsy import incidents_from_candidates
    out = []
    for rank, inc in enumerate(
            incidents_from_candidates([dict(c) for c in candidates]), 1):
        source = candidates[rank - 1]
        out.append({**{k: source[k] for k in _rule.PIN_FLAGS if k in source},
                    "type": inc["kind_key"], "severity": inc["severity"].lower(),
                    "at_s": float(inc["t_sec"]), "detail": str(inc.get("detail") or ""),
                    "ref": f"{apx}#{rank}" if apx else None})
    return out


def pin_commands(ref: Optional[str], expect: Optional[str], *, filename: str = "call.wav",
                 onset: Optional[float] = None) -> Optional[str]:
    """The open-source CLI steps that turn one incident into a CI regression
    test: autopsy the recording (writes the envelope ``pin`` resolves), pin the
    incident as a contract, and the CI gate over the contracts. A moment that is
    no listed incident has no ``ref`` and is pinned by its time, ``onset``."""
    flag = f" --expect {expect}" if expect in ("yield", "hold") else ""
    if not ref:
        if onset is None:
            return None
        return (f"hotato pin --stereo {quote_path(filename)} --onset {onset_text(onset)}{flag} "
                f"--id moment-{round(onset * 1000)}ms --out contracts\n"
                f"hotato prove --contracts contracts")
    return (f"hotato check {quote_path(filename)}\n"
            f"hotato pin {ref}{flag}\n"
            f"hotato prove --contracts contracts")


def monitor_pin_command(call_id: str, report_path: Optional[str]) -> Optional[str]:
    """For a call pushed from a local monitor (its report is a file under
    STORE/autopsy/), the one-step pin from that monitor store."""
    if not report_path or "://" in report_path:
        return None
    from ..pincmd import parse_pin_ref

    apx = os.path.basename(report_path).removeprefix("autopsy-").removesuffix(".html")
    try:
        parse_pin_ref(apx)
    except ValueError:
        return None
    directory = os.path.dirname(report_path) or "."
    return (f"hotato pin {apx} --from {quote_path(directory)}\n"
            "hotato prove --contracts contracts")


def timeline_pin(timeline: dict) -> Optional[dict]:
    """Only offer the saved ref if it still identifies the selected moment."""
    pin = timeline.get("pin") or {}
    ref = pin.get("ref")
    if not ref and pin.get("moment"):
        return pin["moment"] if is_pinnable(pin["moment"]) else None
    rows = timeline.get("incidents") or []
    matches = [i for i in rows if ref and i.get("ref") == ref]
    if len(matches) != 1 or not is_pinnable(matches[0]):
        return None
    if timeline.get("onset") is not None and pin_target(rows, timeline["onset"]) is not matches[0]:
        return None
    return matches[0]


def pin_target(incidents: Sequence[Dict[str, Any]], onset: Optional[float] = None
               ) -> Optional[Dict[str, Any]]:
    """The incident to pin: the barge-in or talk-over at ``onset`` when given,
    else the first critical one, else the first one."""
    rows = [i for i in incidents or [] if i.get("at_s") is not None]
    if onset is not None:
        # Choose the nearest row BEFORE filtering. A refusal must not move
        # the selection to a neighbouring overlap, or to the worst incident.
        match = min(rows, key=lambda i: abs(float(i["at_s"]) - onset), default=None)
        if (match and abs(float(match["at_s"]) - onset) <= _rule.ONSET_TOLERANCE_SEC + 1e-9
                and is_pinnable(match)):
            return match
        return None
    pin = [i for i in rows if is_pinnable(i)]
    crit = [i for i in pin if i.get("severity") == "critical"]
    return (crit or pin or [None])[0]


# -------------------------------------------------------------------- drawing

_W, _GUT, _RPAD = 960, 64, 16
_PW = _W - _GUT - _RPAD
_LBL1, _LBL2 = 16, 34            # label rows above the tracks
_TOP, _CALLER_Y, _AGENT_Y, _TRACK_H = 44, 52, 88, 26
_BOT = _AGENT_Y + _TRACK_H + 8
_TICK_Y = _BOT + 16
_LEG_Y = _TICK_Y + 26
_H = _LEG_Y + 14


def _fmt(x: float) -> str:
    return f"{x:.1f}"


def timeline_svg(tl: Any, uid: str = "t"):
    """The two-track caller/agent timeline with every talk-over band and every
    silence labelled, the onset and yield markers, and a legend. It scales to
    its card's width (viewBox + width 100%%) and uses presentation attributes
    only, so it passes the console's CSP."""
    from markupsafe import Markup
    if not isinstance(tl, dict) or not tl.get("duration"):
        return Markup('<p class="muted">No timeline for this call.</p>')
    dur = float(tl["duration"]) or 1.0
    scale = _PW / dur
    caller, agent = _spans(tl, "caller_spans"), _spans(tl, "agent_spans")
    over, quiet = _spans(tl, "talkover_spans"), silences(tl)
    onset = tl.get("onset")
    yld = tl.get("yield_abs")

    def X(t: float) -> float:
        return _GUT + max(0.0, min(float(t), dur)) * scale

    desc = [f"Turn timeline of a {dur:.1f} second call"]
    desc += [f"both talking {b - a:.2f} s from {a:.2f} s" for a, b in over]
    desc += [f"silence {b - a:.2f} s from {a:.2f} s" for a, b in quiet]
    if onset is not None:
        desc.append(f"caller onset at {float(onset):.2f} s, " + (
            f"agent stopped at {float(yld):.2f} s" if yld is not None else "agent did not stop"))
    p = [f'<svg class="tl-svg" viewBox="0 0 {_W} {_H}" width="100%" '
         f'preserveAspectRatio="xMinYMin meet" role="img" '
         f'aria-label="{Markup.escape("; ".join(desc))}" '
         f'font-family="ui-monospace, SFMono-Regular, Menlo, monospace">']
    p.append(
        f'<defs><pattern id="to-{uid}" width="8" height="8" patternUnits="userSpaceOnUse" '
        f'patternTransform="rotate(45)"><rect width="8" height="8" fill="{_C["ember"]}" '
        f'fill-opacity="0.22"/><line x1="0" y1="0" x2="0" y2="8" stroke="{_C["ember"]}" '
        f'stroke-width="3" stroke-opacity="0.85"/></pattern>'
        f'<pattern id="si-{uid}" width="8" height="8" patternUnits="userSpaceOnUse" '
        f'patternTransform="rotate(-45)"><line x1="0" y1="0" x2="0" y2="8" '
        f'stroke="{_C["muted"]}" stroke-width="1.5" stroke-opacity="0.7"/></pattern></defs>')

    step = 1.0 if dur <= 10 else 2.0 if dur <= 24 else 5.0 if dur <= 70 else 15.0
    t = 0.0
    while t <= dur + 1e-9:
        x = X(t)
        p.append(f'<line x1="{_fmt(x)}" y1="{_TOP}" x2="{_fmt(x)}" y2="{_BOT}" '
                 f'stroke="{_C["grid"]}" stroke-width="1"/>')
        p.append(f'<text x="{_fmt(x)}" y="{_TICK_Y}" fill="{_C["muted"]}" font-size="11" '
                 f'text-anchor="middle">{t:g}s</text>')
        t += step

    # bands behind the tracks, each with its label in one of two rows
    taken: Dict[int, float] = {}

    def label(a: float, b: float, text: str, color: str) -> None:
        mid = (X(a) + X(b)) / 2
        w = 7.0 * len(text)
        lo = max(_GUT, min(mid - w / 2, _W - _RPAD - w))
        for row, y in ((0, _LBL1), (1, _LBL2)):
            if taken.get(row, -1e9) <= lo - 6:
                taken[row] = lo + w
                p.append(f'<text x="{_fmt(lo)}" y="{y}" fill="{color}" font-size="12" '
                         f'font-weight="700">{text}</text>')
                p.append(f'<line x1="{_fmt(mid)}" y1="{y + 3}" x2="{_fmt(mid)}" y2="{_TOP}" '
                         f'stroke="{color}" stroke-width="1"/>')
                return

    for a, b in quiet:
        x, w = X(a), max(2.0, X(b) - X(a))
        p.append(f'<rect x="{_fmt(x)}" y="{_TOP}" width="{_fmt(w)}" height="{_BOT - _TOP}" '
                 f'fill="url(#si-{uid})" stroke="{_C["muted"]}" stroke-dasharray="4 3" '
                 f'stroke-width="1"/>')
    for a, b in over:
        x, w = X(a), max(2.0, X(b) - X(a))
        p.append(f'<rect x="{_fmt(x)}" y="{_TOP}" width="{_fmt(w)}" height="{_BOT - _TOP}" '
                 f'fill="url(#to-{uid})" stroke="{_C["ember"]}" stroke-width="1.5"/>')
    for a, b, kind in sorted([(a, b, "o") for a, b in over if b - a >= 0.1]
                             + [(a, b, "s") for a, b in quiet]):
        if kind == "o":
            label(a, b, f"Both talking {b - a:.2f} s", _C["ember"])
        else:
            label(a, b, f"Silence {b - a:.2f} s", _C["cream"])

    for name, y in (("Caller", _CALLER_Y), ("Agent", _AGENT_Y)):
        p.append(f'<text x="{_GUT - 10}" y="{y + _TRACK_H / 2 + 4:.0f}" fill="{_C["cream"]}" '
                 f'font-size="12" text-anchor="end">{name}</text>')
        p.append(f'<line x1="{_GUT}" y1="{y + _TRACK_H / 2:.0f}" x2="{_GUT + _PW}" '
                 f'y2="{y + _TRACK_H / 2:.0f}" stroke="{_C["line"]}" stroke-width="1"/>')
    for spans, y, color in ((caller, _CALLER_Y, _C["caller"]), (agent, _AGENT_Y, _C["agent"])):
        for a, b in spans:
            p.append(f'<rect x="{_fmt(X(a))}" y="{y}" width="{_fmt(max(1.5, X(b) - X(a)))}" '
                     f'height="{_TRACK_H}" rx="4" fill="{color}"/>')

    if onset is not None:
        x = X(float(onset))
        p.append(f'<line x1="{_fmt(x)}" y1="{_TOP}" x2="{_fmt(x)}" y2="{_BOT}" '
                 f'stroke="{_C["cream"]}" stroke-width="2" stroke-dasharray="4 3"/>')
    if yld is not None:
        x = X(float(yld))
        p.append(f'<line x1="{_fmt(x)}" y1="{_TOP}" x2="{_fmt(x)}" y2="{_BOT}" '
                 f'stroke="{_C["green"]}" stroke-width="2.5"/>')

    # legend, wrapped onto a second row when it does not fit
    items = [("box", _C["caller"], "Caller speaking"), ("box", _C["agent"], "Agent speaking"),
             ("to", None, "Both talking (overlap)"), ("si", None, "Silence (2 s or more)")]
    if onset is not None:
        items.append(("dash", _C["cream"], "Caller onset"))
    if yld is not None:
        items.append(("line", _C["green"], "Agent stopped"))
    x, row = float(_GUT), 0
    for kind, color, text in items:
        need = 20 + 7.2 * len(text)
        if x + need > _W - _RPAD:
            x, row = float(_GUT), row + 1
        ty = _LEG_Y + 20 * row
        y = ty - 10
        if kind == "box":
            p.append(f'<rect x="{_fmt(x)}" y="{y}" width="14" height="12" rx="3" fill="{color}"/>')
        elif kind in ("to", "si"):
            stroke = _C["ember"] if kind == "to" else _C["muted"]
            p.append(f'<rect x="{_fmt(x)}" y="{y}" width="14" height="12" '
                     f'fill="url(#{kind}-{uid})" stroke="{stroke}" stroke-width="1"/>')
        else:
            dash = ' stroke-dasharray="4 3"' if kind == "dash" else ""
            p.append(f'<line x1="{_fmt(x + 7)}" y1="{y - 1}" x2="{_fmt(x + 7)}" y2="{y + 13}" '
                     f'stroke="{color}" stroke-width="2"{dash}/>')
        p.append(f'<text x="{_fmt(x + 20)}" y="{ty}" fill="{_C["cream"]}" '
                 f'font-size="12">{text}</text>')
        x += need + 22
    height = _H + 20 * row
    p[0] = p[0].replace(f'viewBox="0 0 {_W} {_H}"', f'viewBox="0 0 {_W} {height}"')
    p.append("</svg>")
    return Markup("".join(p))
