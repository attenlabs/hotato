"""The call report's presentation layer (report v2).

Everything here is a view over the incidents ``hotato.autopsy`` already
measures: nothing in this module changes what is detected. It turns the raw
incident list into

* **problems**: incidents in the same stretch of the call merged into one
  (``merge_problems``), worst first;
* a **scorecard**: four numbers, one per thing hotato checks, each derived
  from the turn data and the incidents (``build_scorecard``);
* one short **audio clip** per problem (``extract_clip``);
* the page itself (``render_page``): verdict, scorecard, timeline, one card
  per problem, what went well, a feedback link.

Platform suggestions come from ``hotato.fixline``; the fallback is ``hotato.fixmap``.
"""

from __future__ import annotations

import io
import wave
from typing import Dict, List, Optional, Tuple
from urllib.parse import quote

from . import channels as _channels
from . import errors as _errors
from . import fixmap as _fixmap
from . import scan as _scan
from . import words as _words
from .handoff import CLIP_WARNING
from .signal_check import is_judged as _is_judged

__all__ = [
    "MERGE_WINDOW_SEC", "CLIP_PAD_SEC", "CLIP_MAX_SEC", "AUDIO_CAP_BYTES",
    "CLIP_RATE", "ISSUE_URL",
    "clock", "merge_problems", "turn_data", "build_scorecard",
    "went_well", "extract_clip", "plan_clips", "feedback_url", "render_page",
]

MERGE_WINDOW_SEC = 2.0     # incidents this close (start to start) are one problem
TURN_GAP_SEC = 1.0         # caller speech closer than this is one caller turn
CLIP_PAD_SEC = 2.0         # clip starts this long before the problem, ends this long after
CLIP_MAX_SEC = 6.0
CLIP_RATE = 16000
AUDIO_CAP_BYTES = 2 * 1024 * 1024   # all embedded audio together, as written into the page (base64)
ISSUE_URL = "https://github.com/attenlabs/hotato/issues/new"

# scan kind -> family. "overlap" holds both ways of two people talking at once.
_FAMILY = {
    "overlap_while_agent_talking": "overlap",
    "agent_start_during_caller": "overlap",
    "long_response_gap": "wait",
    "agent_stop_no_caller": "quiet",
    "echo_correlated_activity": "echo",
}


def _family(inc: dict) -> str:
    return _FAMILY.get(inc.get("scan_kind"), "quiet")  # mono findings: silence


def clock(t: float) -> str:
    """Clock time m:ss, rounded to the nearest second."""
    s = int(t + 0.5)
    return f"{s // 60}:{s % 60:02d}"


def _sec(x: float) -> str:
    return f"{x:.1f}\u00a0s"


def _span(inc: dict) -> float:
    m = inc.get("measurements") or {}
    for key in ("overlap_sec", "gap_sec", "trailing_silence_sec",
                "silence_sec", "activity_sec"):
        v = m.get(key)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0:
            return float(v)
    return 0.0


def _size(inc: dict) -> float:
    """How big the fault is: overlap seconds or gap seconds."""
    return _span(inc)


def _crit(inc: dict) -> bool:
    return inc.get("severity") == "CRITICAL"


# --- merging -----------------------------------------------------------------

def _turn_index(t: float, turns: Optional[List[Tuple[float, float]]]) -> Optional[int]:
    if not turns:
        return None
    for i, (a, b) in enumerate(turns):
        if a - 1e-6 <= t <= b + 1e-6:
            return i
    return None


def merge_problems(incidents: List[dict],
                   caller_turns: Optional[List[Tuple[float, float]]] = None,
                   window: float = MERGE_WINDOW_SEC) -> List[dict]:
    """Group incidents into problems and order them for reading.

    Incidents of one family within ``window`` seconds of each other (start to
    start, chained) are one problem; so are overlap incidents that start
    inside the same caller turn. A problem carries its worst values and how
    many incidents it holds. Critical first, then by size of the fault
    (overlap or gap seconds), then by time. Detection is untouched: every
    incident stays in ``members``."""
    groups: Dict[str, List[List[dict]]] = {}
    for inc in sorted(incidents, key=lambda i: (i["t_sec"], i.get("rank", 0))):
        fam = _family(inc)
        placed = False
        for g in groups.setdefault(fam, []):
            last = g[-1]
            close = inc["t_sec"] - last["t_sec"] <= window
            ti = _turn_index(inc["t_sec"], caller_turns)
            same_turn = (fam == "overlap" and ti is not None
                         and any(_turn_index(m["t_sec"], caller_turns) == ti
                                 for m in g))
            if close or same_turn:
                g.append(inc)
                placed = True
                break
        if not placed:
            groups[fam].append([inc])
    # The two overlap kinds in one stretch are one moment to a listener:
    # fold overlap groups that touch (within the window, or one caller turn).
    ov = groups.get("overlap", [])
    folded: List[List[dict]] = []
    for g in sorted(ov, key=lambda g: g[0]["t_sec"]):
        if folded:
            prev = folded[-1]
            gap = g[0]["t_sec"] - max(m["t_sec"] for m in prev)
            ti = _turn_index(g[0]["t_sec"], caller_turns)
            same_turn = ti is not None and any(
                _turn_index(m["t_sec"], caller_turns) == ti for m in prev)
            if gap <= window or same_turn:
                prev.extend(g)
                continue
        folded.append(list(g))
    groups["overlap"] = folded

    problems = []
    for fam, gs in groups.items():
        for g in gs:
            members = sorted(g, key=lambda m: m["t_sec"])
            rep = max(members, key=lambda m: (_crit(m), _size(m)))
            t0 = members[0]["t_sec"]
            end = max(m["t_sec"] + _span(m) for m in members)
            problems.append({
                "family": fam,
                "severity": "CRITICAL" if any(_crit(m) for m in members) else "WARNING",
                "t_sec": t0,
                "end_sec": round(end, 3),
                "size_sec": round(max(_size(m) for m in members), 3),
                "count": len(members),
                "kinds": sorted({m["kind_key"] for m in members}),
                "incident_ids": [m["id"] for m in members if "id" in m],
                "representative": rep,
                "members": members,
            })
    problems.sort(key=lambda p: (not _crit(p), -p["size_sec"], p["t_sec"]))
    for i, p in enumerate(problems, 1):
        p["number"] = i
    return problems


# --- turn data and the scorecard ----------------------------------------------

def _runs(active: List[bool], min_frames: int) -> List[Tuple[int, int]]:
    return _scan._runs(active, min_frames)


def turn_data(caller: List[bool], agent: List[bool], hop: float,
              min_run_sec: float = 0.05, *,
              caller_trimmed: Optional[List[bool]] = None,
              agent_trimmed: Optional[List[bool]] = None,
              cfg=None, scan_cfg=None) -> dict:
    """Caller turns and the agent's reply times, from the two activity tracks
    the scanner walks. A reply is measured from the end of caller speech (the
    caller's last frame of energy, not the VAD's padded run end) to the start
    of the agent's next run, by the SAME walk the scanner lists
    ``long_response_gap`` from, so a reply time and a listed gap over the same
    silence are one number. When the agent was still talking at the turn end
    and stopped within the caller-proximity window (both stopped together),
    the wait runs from the agent's last frame of energy, as the scanner's
    does. A wait the caller ended by taking the floor again, or one no agent
    speech ever ended, is not a reply.

    ``caller_trimmed`` / ``agent_trimmed`` are the tracks without the VAD's
    tail pad (``VADResult.active_trimmed``); left out, the padded tracks are
    read as-is (a track with no pad, e.g. a transcript quantized to frames).
    """
    from ._engine.score import ScoreConfig

    if cfg is None:
        cfg = ScoreConfig()
    if scan_cfg is None:
        scan_cfg = _scan.ScanConfig()
    n = min(len(caller), len(agent))
    caller, agent = caller[:n], agent[:n]
    caller_ov = (caller_trimmed or caller)[:n]
    agent_ov = (agent_trimmed or agent)[:n]
    min_run = max(1, int(round(min_run_sec / hop)))
    cruns = _runs(caller, min_run)
    aruns = _runs(agent, min_run)
    turn_gap = max(1, int(round(TURN_GAP_SEC / hop)))
    merged: List[List[int]] = []
    for s, e in cruns:
        if merged and s - merged[-1][1] < turn_gap:
            merged[-1][1] = e
        else:
            merged.append([s, e])
    turns = [(round(s * hop, 3), round(e * hop, 3)) for s, e in merged]
    # The scanner's caller runs: a run the VAD kept alive only with its tail
    # pad is not speech (see scan_tracks).
    sruns = [(cs, ce) for cs, ce in cruns if sum(caller_ov[cs:ce]) >= min_run]
    waits = _scan.response_waits(
        caller, agent, caller_ov, agent_ov, sruns, aruns,
        silence_frames=max(1, int(round(scan_cfg.turn_end_silence_sec / hop))),
        proximity_frames=max(1, int(round(cfg.caller_proximity_sec / hop))),
        backchannel_max_sec=scan_cfg.backchannel_max_sec, hop=hop)
    replies = []
    spans = []
    for w in waits:
        if w["next_agent"] is None or w["end"] != w["next_agent"]:
            continue  # no reply came, or the caller took the floor again first
        replies.append(round(w["frames"] * hop, 3))
        spans.append((round(w["start_t"] * hop, 3),
                      round(w["next_agent"] * hop, 3)))
    return {"caller_turns": turns, "reply_times_sec": replies,
            "reply_spans_sec": spans}


def scan_turn_data(rms_c: List[float], rms_a: List[float], hop: float,
                   cfg=None, pitched=None) -> dict:
    """``turn_data`` on the scanner's own tracks (its adaptive gate and trimmed
    run ends) for one recording's frame RMS. The one place that decides how a
    recording's reply times are measured: ``run_autopsy`` (``hotato check``)
    and the cloud timing layer both call it. ``pitched`` is the file's
    ``scan.pitch_reader``; without it, street noise stays in the caller's track."""
    from ._engine.score import ScoreConfig

    if cfg is None:
        cfg = ScoreConfig()
    scan_cfg = _scan.ScanConfig()
    tracks = _scan.voice_tracks(rms_c, rms_a, hop, cfg, scan_cfg, pitched)
    sv_c, sv_a = tracks.caller, tracks.agent
    if tracks.buried:
        # One channel holds next to nothing but the other voice: nobody replied.
        return {"caller_turns": [], "reply_times_sec": [], "reply_spans_sec": []}
    return turn_data(sv_c.active, sv_a.active, hop, cfg.onset_min_run_sec,
                     caller_trimmed=sv_c.active_trimmed,
                     agent_trimmed=sv_a.active_trimmed, cfg=cfg, scan_cfg=scan_cfg)


def _tile_sev(problems: List[dict], pred) -> str:
    sel = [p for p in problems if pred(p)]
    if not sel:
        return "ok"
    return "critical" if any(_crit(p) for p in sel) else "warning"


def build_scorecard(problems: List[dict], turns: Optional[dict],
                    mode: str, flag_sec: float = 2.0) -> dict:
    """The four tiles. A tile that cannot be measured is left out."""
    card: Dict[str, dict] = {}
    if mode == "stereo":
        replies = (turns or {}).get("reply_times_sec") or []
        if replies:
            srt = sorted(replies)
            mid = len(srt) // 2
            typical = srt[mid] if len(srt) % 2 else (srt[mid - 1] + srt[mid]) / 2
            card["reply_time"] = {
                "typical_sec": round(typical, 2),
                "slowest_sec": round(max(replies), 2),
                "replies": len(replies),
                "within_threshold": sum(1 for r in replies if r <= flag_sec),
                "threshold_sec": flag_sec,
                "severity": _tile_sev(problems, lambda p: p["family"] == "wait"),
            }
        members = [m for p in problems for m in p["members"]]
        barge = [m for m in members
                 if m.get("scan_kind") == "overlap_while_agent_talking"]
        stopped = sum(1 for m in barge
                      if (m.get("agent_reaction") or {}).get("went_silent_within_search"))
        bsev = "ok"
        for m in barge:
            if _crit(m):
                bsev = "critical"
                break
            bsev = "warning"
        card["interruptions"] = {
            "caller_interruptions": len(barge),
            "agent_stopped": stopped,
            "severity": bsev,
        }
        talk = [m for m in members
                if m.get("scan_kind") == "agent_start_during_caller"]
        tsev = "ok"
        for m in talk:
            if _crit(m):
                tsev = "critical"
                break
            tsev = "warning"
        card["talk_over"] = {"times": len(talk), "severity": tsev}
    quiet = [m for p in problems if p["family"] == "quiet" for m in p["members"]]
    card["silence"] = {
        "gaps": len(quiet),
        "threshold_sec": flag_sec,
        "longest_sec": round(max((_size(m) for m in quiet), default=0.0), 2),
        "severity": _tile_sev(problems, lambda p: p["family"] == "quiet"),
    }
    return card


def went_well(card: dict, problems: List[dict], duration: float) -> Optional[str]:
    """One line on what the call did right, from measured values only."""
    bits = []
    rt = card.get("reply_time")
    if rt and rt["within_threshold"] * 4 >= rt["replies"] * 3:
        bits.append(f'{rt["within_threshold"]} of {rt["replies"]} agent replies '
                    f'started within {rt["threshold_sec"]:g} s')
    # longest stretch with no problem in it, if it is long enough to mention
    spans = sorted((p["t_sec"], p["end_sec"]) for p in problems)
    best = (0.0, 0.0)
    cursor = 0.0
    for a, b in spans:
        if a - cursor > best[1] - best[0]:
            best = (cursor, a)
        cursor = max(cursor, b)
    if duration - cursor > best[1] - best[0]:
        best = (cursor, duration)
    if best[1] - best[0] >= 5.0:
        bits.append(f"no problems from {clock(best[0])} to {clock(best[1])}")
    if not bits:
        return None
    line = "; ".join(bits)
    return line[0].upper() + line[1:] + "."


# --- audio clips --------------------------------------------------------------

def clip_window(p: dict, duration: float) -> Tuple[float, float]:
    w0 = max(0.0, p["t_sec"] - CLIP_PAD_SEC)
    w1 = min(duration, p["end_sec"] + CLIP_PAD_SEC)
    if w1 - w0 > CLIP_MAX_SEC:
        w1 = w0 + CLIP_MAX_SEC
    if w1 - w0 < 1.0:
        w1 = min(duration, w0 + 1.0)
    return round(w0, 3), round(w1, 3)


def _wav_size(seconds: float, channels: int) -> int:
    """Bytes this clip takes in the page: its WAV as base64."""
    wav = 44 + int(round(seconds * CLIP_RATE)) * channels * 2
    return 4 * ((wav + 2) // 3)


def plan_clips(problems: List[dict], duration: float, channels: int,
               cap: int = AUDIO_CAP_BYTES) -> Tuple[List[dict], int]:
    """Which problems get a clip. Worst first until the byte cap is reached;
    the rest are left out. Returns ``(chosen, left_out_count)`` where chosen
    is ``[{"number", "start", "end", "bytes"}]``."""
    used = 0
    chosen: List[dict] = []
    left = 0
    for p in problems:
        w0, w1 = clip_window(p, duration)
        size = _wav_size(w1 - w0, channels)
        if used + size > cap:
            left += 1
            continue
        used += size
        chosen.append({"number": p["number"], "start": w0, "end": w1, "bytes": size})
    return chosen, left


def extract_clip(path: str, t0: float, t1: float,
                 rate: int = CLIP_RATE,
                 channels: Tuple[int, int] = (0, 1)) -> Tuple[bytes, int]:
    """A 16 kHz 16-bit WAV of ``path`` from ``t0`` to ``t1`` seconds: stereo
    (the caller channel left, the agent channel right; ``channels`` names which
    source channels those are) for a two-channel source, mono for a one-channel
    one. Returns ``(wav_bytes, channels)``."""
    with _errors.wav_read(path) as wf:
        nch = wf.getnchannels()
        sw = wf.getsampwidth()
        sr = wf.getframerate()
        total = wf.getnframes()
        f0 = max(0, min(total, int(round(t0 * sr))))
        f1 = max(f0, min(total, int(round(t1 * sr))))
        wf.setpos(f0)
        raw = wf.readframes(f1 - f0)
    flat = _scan._decode(raw[: (len(raw) // (sw * nch)) * sw * nch], sw)
    out_ch = 2 if nch >= 2 else 1
    pick = channels if out_ch == 2 else (0,)
    chans = [flat[c::nch] for c in pick]
    n_out = int(round((f1 - f0) / sr * rate))
    res = [_resample(c, sr, rate, n_out) for c in chans]
    import array
    inter = array.array("h")
    for i in range(n_out):
        for c in res:
            v = int(round(c[i] * 32767.0))
            inter.append(max(-32768, min(32767, v)))
    import sys
    if sys.byteorder == "big":
        inter.byteswap()
    frames = inter.tobytes()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wo:
        wo.setnchannels(out_ch)
        wo.setsampwidth(2)
        wo.setframerate(rate)
        wo.writeframes(frames)
    return buf.getvalue(), out_ch


def _resample(x: List[float], sr: int, rate: int, n_out: int) -> List[float]:
    if not x or n_out <= 0:
        return [0.0] * max(0, n_out)
    if sr == rate:
        out = x[:n_out]
        return out + [0.0] * (n_out - len(out))
    ratio = sr / rate
    out = []
    n = len(x)
    if ratio > 1.0:  # downsample: average each output sample's span
        for i in range(n_out):
            a = int(i * ratio)
            b = max(a + 1, int((i + 1) * ratio))
            seg = x[a:min(b, n)]
            out.append(sum(seg) / len(seg) if seg else 0.0)
    else:  # upsample: linear interpolation
        for i in range(n_out):
            pos = i * ratio
            a = int(pos)
            frac = pos - a
            v0 = x[min(a, n - 1)]
            v1 = x[min(a + 1, n - 1)]
            out.append(v0 + (v1 - v0) * frac)
    return out


# --- copy ----------------------------------------------------------------------

def _title(p: dict) -> str:
    return p.get("assumption", "") + _moment(p)


def _moment(p: dict) -> str:
    inc = p["representative"]
    m = inc.get("measurements") or {}
    sk = inc.get("scan_kind")
    if sk == "overlap_while_agent_talking":
        # the worst barge-in member decides the sentence
        bm = [x for x in p["members"]
              if x.get("scan_kind") == "overlap_while_agent_talking"]
        w = max(bm, key=lambda x: (_crit(x), _size(x)))
        if _stopped(w) == "agreement":
            heard = (w.get("words") or {}).get("said")
            return ("The agent stopped although the caller only agreed"
                    + (f': "{heard}"' if heard else ""))
        reaction = w.get("agent_reaction") or {}
        if not reaction.get("went_silent_within_search"):
            return ("Missed barge-in: the caller tried to interrupt; the agent "
                    f"kept talking {_size(w):.2f}\u00a0s")
        # A short caller word ends the overlap well before the agent stops.
        after = reaction.get("after_sec")
        if after is None:
            return "Late barge-in: the caller interrupted; the agent stopped late"
        return (f"Late barge-in: the caller interrupted; the agent talked on for "
                f"{after:.2f}\u00a0s before stopping")
    if sk == "agent_start_during_caller":
        if _scan.stopped_at_own_pause(inc):
            return ("Talk-over: the caller came in at a pause of the agent, and the "
                    "agent stopped")
        return "Talk-over: the agent started talking before the caller finished"
    if sk == "long_response_gap":
        wait = _sec(float(m.get("gap_sec") or 0))
        if (inc.get("agent_reaction") or {}).get("wait_ended_by") == "caller":
            return f"The caller waited {wait} and spoke again before the agent"
        if _scan.no_reply_seen(p["representative"]):
            return f"The caller waited {wait} and the recording ended with no answer"
        return f"The caller waited {wait} for an answer"
    if sk == "agent_stop_no_caller":
        return (f'The agent went quiet for '
                f'{_sec(float(m.get("trailing_silence_sec") or 0))} and nobody spoke')
    if sk == "echo_correlated_activity":
        return "The caller channel may carry an echo of the agent's voice"
    return f'Nobody spoke for {_sec(float(m.get("silence_sec") or 0))}'


_GLOSS = {
    "barge-in": "barge-in (did not stop when interrupted: the caller cut in while the agent was talking)",
    "talk-over": "talk-over (started before the caller finished: the agent began speaking while the caller was still talking)",
    "response gap": "response gap (the silence after the caller finishes)",
    "agent silence": "agent silence (the agent stops and nobody speaks)",
    "echo": "possible echo (the agent's own voice may be coming back on the caller channel)",
}


def _smallprint(p: dict, seen: Optional[set] = None) -> str:
    bits = []

    def term(name: str) -> str:
        if seen is None or name in seen:
            return name
        seen.add(name)
        return _GLOSS[name]

    for m in p["members"]:
        d = m.get("measurements") or {}
        sk = m.get("scan_kind")
        t = clock(m["t_sec"])
        if sk == "overlap_while_agent_talking":
            r = m.get("agent_reaction") or {}
            name = "barge-in" if r.get("went_silent_within_search") else term("barge-in")
            s = f'{name} at {t}: overlap {d.get("overlap_sec", 0):.2f} s'
            if r.get("went_silent_within_search"):
                s += f', agent stopped after {r.get("after_sec", 0):.2f} s'
            elif r.get("paused_and_went_on_sec") is not None:
                # The finding's own words (scan.candidate_detail), from its field.
                s += (f', agent went silent for {r["paused_and_went_on_sec"]:.2f} s, '
                      "then talked on")
            elif r.get("recording_ended_after_sec") is not None:
                s += (f', recording ended {r["recording_ended_after_sec"]:.2f} s later '
                      "with no lasting stop by the agent")
            else:
                s += ", agent did not stop within 3 s"
            bits.append(s)
        elif sk == "agent_start_during_caller":
            s = f'{term("talk-over")} at {t}: overlap {d.get("overlap_sec", 0):.2f} s'
            if d.get("caller_kept_talking_sec") is not None:
                s += f', caller kept talking {d["caller_kept_talking_sec"]:.2f} s'
            bits.append(s)
        elif sk == "long_response_gap":
            bits.append(f'{term("response gap")} at {t}: {d.get("gap_sec", 0):.2f} s'
                        + (", no reply before the recording ended"
                           if _scan.no_reply_seen(m) else ""))
        elif sk == "agent_stop_no_caller":
            bits.append(f'{term("agent silence")} at {t}: {d.get("trailing_silence_sec", 0):.2f} s')
        elif sk == "echo_correlated_activity":
            bits.append(f'{term("echo")} at {t}: caller-channel activity '
                        f'{d.get("activity_sec", 0):.2f} s')
        else:
            s = f'silence at {t}: {d.get("silence_sec", 0):.2f} s'
            if "confidence" in m:
                s += f', confidence {m["confidence"]:.2f}'
            bits.append(s)
    return "; ".join(bits)


_WHY = {
    "overlap_while_agent_talking":
        "When the agent will not stop, callers repeat themselves, talk louder or hang up.",
    "agent_start_during_caller":
        "When the agent cuts in, callers lose their thought and repeat themselves.",
    "long_response_gap":
        "After a long wait callers say \"hello?\", repeat the question or hang up.",
    "agent_stop_no_caller":
        "When the agent goes quiet mid-call, callers say \"hello?\" or hang up.",
    "echo_correlated_activity":
        "The agent can end up reacting to its own voice instead of the caller.",
    None:
        "A long silence leaves callers unsure the line is still working.",
}


# A barge-in the agent stopped for: within the scanner's yield_ok_sec it
# stopped promptly, so the problem is that it stopped for a short sound (the
# scanner lists a prompt stop only for a noise; a short word is a note); later
# than that it stopped, but slowly.
_WHY_STOPPED_FAST = (
    "The agent stopped for a short sound on the caller's line that does not "
    "sound like a voice. If it was a click or a cough, the agent cut its own answer off and the caller has to wait "
    "for it to start again.")
_WHY_STOPPED_LATE = (
    "The agent did stop, but late: until it did, the caller was talking over "
    "it and may repeat themselves.")


_WHY_STOPPED_AGREEMENT = (
    "A short \"yes\" or \"mm-hm\" says go on. The agent cut its own answer off, and "
    "the caller has to wait for it to start again.")


def _worst_barge(p: dict) -> Optional[dict]:
    bm = [x for x in p["members"]
          if x.get("scan_kind") == "overlap_while_agent_talking"]
    return max(bm, key=lambda x: (_crit(x), _size(x))) if bm else None


def _stopped(w: Optional[dict]) -> Optional[str]:
    """``"fast"`` / ``"late"`` for a barge-in the agent stopped for, by the
    scanner's own yield_ok_sec, ``"agreement"`` when the caller's words only
    agreed (check --words); None when it did not stop."""
    if (w or {}).get("reason") == _words.STOPPED_FOR_AGREEMENT:
        return "agreement"
    r = (w or {}).get("agent_reaction") or {}
    if not r.get("went_silent_within_search"):
        return None
    after = r.get("after_sec")
    if after is not None and float(after) <= _scan.ScanConfig().yield_ok_sec:
        return "fast"
    return "late"


def _why(p: dict) -> str:
    sk = p["representative"].get("scan_kind")
    if sk == "overlap_while_agent_talking":
        how = _stopped(_worst_barge(p))
        if how == "agreement":
            return _WHY_STOPPED_AGREEMENT
        if how == "fast":
            return _WHY_STOPPED_FAST
        if how == "late":
            return _WHY_STOPPED_LATE
    return _WHY.get(sk, _WHY[None])


_STACK_NAMES = "livekit, pipecat, vapi, retell or twilio"
_PLATFORM_NAMES = {"vapi": "Vapi", "retell": "Retell", "livekit": "LiveKit",
                   "pipecat": "Pipecat"}


def _fix(p: dict, stack: Optional[str]) -> Optional[Tuple[str, str, bool]]:
    """(what to change, trade-off, generic) from the existing fix map, or None
    when the map has no entry (reply delays and silences) or the stack owns
    the setting itself."""
    inc = p["representative"]
    sk = inc.get("scan_kind")
    kw = dict(stack=stack)
    if sk == "overlap_while_agent_talking":
        how = _stopped(_worst_barge(p))
        if how in ("fast", "agreement"):
            # Stopping for "mhm" is a discrimination problem with no setting
            # that fixes it (the threshold that ignores "mhm" also ignores
            # "stop"), so no setting is suggested.
            fix = _fixmap.classify_event(
                expected_yield=False, did_yield=True,
                reasons=["backchannel treated as a bid for the floor"], **kw)
        elif how == "late":
            fix = _fixmap.classify_event(expected_yield=True, did_yield=True,
                                         reasons=["yielded in too slowly"], **kw)
        else:
            fix = _fixmap.classify_event(expected_yield=True, did_yield=False,
                                         reasons=["agent did not yield"], **kw)
    elif sk == "agent_start_during_caller":
        fix = _fixmap.classify_event(expected_yield=True, did_yield=True,
                                     reasons=["talk-over too long"], **kw)
    elif sk == "echo_correlated_activity":
        fix = _fixmap.classify_event(expected_yield=False, did_yield=True,
                                     reasons=["phantom yield"],
                                     echo_suspected=True, **kw)
    elif sk == "long_response_gap":
        if _scan.no_reply_seen(inc):
            return None  # no reply was seen, so no delay was measured
        fix = _fixmap.gap_fix("slow_reply", stack)
    elif sk == "agent_stop_no_caller":
        fix = _fixmap.gap_fix("agent_silence", stack)
    else:
        return None
    if not fix or not fix.get("knob"):
        return None
    k = fix["knob"]
    text = f'{k["direction"][0].upper()}{k["direction"][1:]}. Setting: {k["parameter"]}.'
    if sk == "overlap_while_agent_talking" and how != "fast":
        # Energy is not intent: a long "mm-hm" or a cough measures the same.
        text = ("Listen first: change this only if the caller was "
                f"interrupting, not saying \"mm-hm\" or coughing. {text}")
    stack_specific_exists = sk not in ("long_response_gap", "agent_stop_no_caller")
    return text, k["trade_off"], (k["stack"] == "generic" and stack_specific_exists)


# --- feedback link --------------------------------------------------------------

def feedback_url(version: str, verdict: str, problems: List[dict]) -> str:
    """A prefilled GitHub issue: version, problem family, clock time and the
    measured numbers. Never audio, a file name or a path."""
    lines = [f"hotato version: {version}", f"Verdict shown: {verdict}", ""]
    if problems:
        lines.append("Problems shown:")
        for p in problems[:8]:
            lines.append(f'- {_family_name(p)} at {clock(p["t_sec"])}, '
                         f'{_smallprint(p)}')
    else:
        lines.append("Problems shown: none")
    lines += ["", "What I think is wrong with this verdict:", ""]
    body = "\n".join(lines)
    title = "Wrong verdict: " + (_family_name(problems[0]) if problems else
                                 "not judged" if verdict.startswith("Not judged")
                                 else "no problems found")
    return (f"{ISSUE_URL}?labels=bug&title={quote(title, safe='')}"
            f"&body={quote(body, safe='')}")


def _family_name(p: dict) -> str:
    if p["family"] == "wait" and _scan.no_reply_seen(p["representative"]):
        return "no reply"
    return {"overlap": "talk-over or interruption", "wait": "slow reply",
            "quiet": "silence", "echo": "echo"}[p["family"]]


# --- the page --------------------------------------------------------------------

_CSS = """
:root{--bg:#0d1117;--card:#161b22;--card2:#1c2128;--line:#30363d;--ink:#e6edf3;
--muted:#a8b2bd;--caller:#d29922;--agent:#4493f8;--red:#f85149;--amber:#d29922;
--green:#3fb950;--ember:#ff5a1f;--on:#0d1117;color-scheme:dark}
@media (prefers-color-scheme:light){:root{--bg:#ffffff;--card:#f6f8fa;--card2:#eaeef2;
--line:#d0d7de;--ink:#1f2328;--muted:#59636e;--caller:#9a6700;--agent:#0969da;
--red:#cf222e;--amber:#9a6700;--green:#1a7f37;--ember:#bc4c00;--on:#ffffff;color-scheme:light}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);
font:15px/1.5 ui-sans-serif,system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
.wrap{max-width:860px;margin:0 auto;padding:24px 20px 48px}
a{color:var(--agent)}
.head{display:flex;gap:10px;flex-wrap:wrap;align-items:center;color:var(--muted);font-size:13px;margin:0 0 14px}
.head b{color:var(--ink)}
.logo{width:16px;height:16px;border-radius:5px;background:var(--ember)}
h1{font-size:26px;line-height:1.25;margin:0 0 4px;letter-spacing:-0.01em}
.sub{color:var(--muted);margin:0 0 18px;font-size:14px}
.tiles{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin:0 0 18px}
.tile{background:var(--card);border:1px solid var(--line);border-top:4px solid var(--green);
border-radius:10px;padding:10px 12px;min-width:0}
.tile.unjudged{border-top-color:var(--line)}
.tile.warning{border-top-color:var(--amber)}.tile.critical{border-top-color:var(--red)}
.tile .k{font-size:12px;color:var(--muted);font-weight:600;text-transform:uppercase;letter-spacing:.04em}
.tile .v{font-size:19px;font-weight:700;line-height:1.25;margin:3px 0 2px}
.tile .n{font-size:12.5px;color:var(--muted)}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px 16px;margin:0 0 14px}
.tl{padding:12px 14px 8px;margin:0 0 20px}
.tlgrid{display:grid;grid-template-columns:48px 1fr;column-gap:8px}
.lanes{position:relative}
.lanes span{position:absolute;left:0;font-size:12px;font-weight:700}
.plot{position:relative}
.plot svg{position:absolute;left:0;width:100%}
.pin{position:absolute;width:24px;height:24px;margin-left:-12px;border-radius:50%;
color:var(--on);font:700 13px/24px ui-sans-serif,system-ui,sans-serif;text-align:center;
text-decoration:none;background:var(--amber);z-index:2}
.pin.critical{background:var(--red)}
.pin:focus-visible{outline:3px solid var(--ink);outline-offset:2px}
.stem{position:absolute;width:2px;margin-left:-1px;background:var(--amber);opacity:.85}
.stem.critical{background:var(--red)}
.tick{position:absolute;font-size:11.5px;color:var(--muted);transform:translateX(-50%);white-space:nowrap}
.legend{display:flex;flex-wrap:wrap;gap:4px 14px;font-size:12.5px;color:var(--muted);margin:0 0 8px}
.sw{display:inline-block;width:11px;height:11px;border-radius:3px;margin-right:5px;vertical-align:-1px}
.pcard{border-left:5px solid var(--amber)}
.pcard.critical{border-left-color:var(--red)}
.pcard:target{outline:2px solid var(--ink)}
.phead{display:flex;gap:10px;align-items:flex-start}
.num{flex:none;width:26px;height:26px;border-radius:50%;background:var(--amber);color:var(--on);
font-weight:700;text-align:center;line-height:26px;font-size:14px}
.critical .num{background:var(--red)}
.ptitle{font-size:16.5px;font-weight:650;line-height:1.35}
.ptitle .at{color:var(--muted);font-weight:600;margin-right:6px;font-variant-numeric:tabular-nums}
.seen{color:var(--muted);font-size:13px;margin:2px 0 0}
.clip{display:flex;gap:12px;align-items:center;margin:10px 0 8px}
.play{flex:none;border:0;border-radius:999px;background:var(--ink);color:var(--bg);
font:600 14px/1 ui-sans-serif,system-ui,sans-serif;padding:10px 16px;cursor:pointer;min-height:40px}
.play:focus-visible{outline:3px solid var(--agent);outline-offset:2px}
.mini{position:relative;flex:1;min-width:0;padding-left:40px}
.mini svg{display:block;width:100%;height:60px;background:var(--card2);border-radius:6px}
.mini .ml{position:absolute;left:6px;font-size:10.5px;color:var(--muted)}
.mini .ph{position:absolute;top:0;bottom:16px;width:2px;background:var(--ink);left:40px;display:none}
.mini .ax{display:flex;justify-content:space-between;font-size:11px;color:var(--muted);margin-top:2px}
.row{margin:6px 0 0;font-size:14px}
.row b{font-weight:650}
.pin-cmd{user-select:all;overflow-wrap:anywhere}
.small{color:var(--muted);font-size:12.5px;margin:8px 0 0}
.well{border-left:5px solid var(--green)}
.foot{margin:22px 0 0;font-size:14px}
details.more{margin-top:16px;border-top:1px solid var(--line);padding-top:12px}
details.more summary{cursor:pointer;color:var(--muted);font-size:13px}
.facts{border-collapse:collapse;font-size:12.5px;margin:10px 0}
.facts th,.facts td{text-align:left;padding:3px 14px 3px 0;border-bottom:1px solid var(--line)}
.facts th{color:var(--muted);font-weight:600}
.note{color:var(--muted);font-size:12.5px;margin:6px 0}
.hotato-attribution{color:var(--muted)!important}
.chips{display:flex;gap:8px;flex-wrap:wrap;margin:0 0 12px}
.chip{display:inline-block;border-radius:999px;padding:2px 10px;font:700 11.5px/18px ui-sans-serif,system-ui,sans-serif;
letter-spacing:.05em;color:var(--on);background:var(--muted);white-space:nowrap}
.chip.fail{background:var(--red)}.chip.warn{background:var(--amber)}.chip.pass,.chip.fixed{background:var(--green)}
.chip.new{background:var(--agent)}
table.ilist{width:100%;border-collapse:collapse;font-size:14px}
.ilist th{color:var(--muted);font-size:12px;font-weight:600;text-transform:uppercase;letter-spacing:.04em;text-align:left;padding:4px 10px 6px 0}
.ilist td{padding:7px 10px 7px 0;border-top:1px solid var(--line);vertical-align:top}
.ilist a{color:var(--ink);text-decoration:none;font-weight:600}
.ilist a:hover{text-decoration:underline}
.num.critical{background:var(--red)}
.ilist .num{display:inline-block;width:22px;height:22px;line-height:22px;font-size:12px;margin-right:6px}
.ilist .at{font-variant-numeric:tabular-nums;color:var(--muted)}
details.drawer{margin-top:12px;border-top:1px solid var(--line);padding-top:10px}
details.drawer>summary{cursor:pointer;font-weight:650;font-size:14px;list-style:none;display:flex;gap:8px;align-items:center}
details.drawer>summary::-webkit-details-marker{display:none}
details.drawer>summary::before{content:"▸";color:var(--muted)}
details.drawer[open]>summary::before{content:"▾"}
.dgrid{display:grid;grid-template-columns:minmax(0,1.5fr) minmax(0,1fr);gap:16px;margin-top:10px}
.dwave svg{display:block;width:100%;background:var(--card2);border-radius:8px}
.wgrid{display:grid;grid-template-columns:56px minmax(0,1fr);column-gap:8px}
.wlab span{display:flex;align-items:center;font-size:12px;font-weight:700}
.waxis{position:relative;height:18px;margin-top:3px}
.waxis span{position:absolute;transform:translateX(-50%);font-size:11px;color:var(--muted);white-space:nowrap}
.dhead{display:flex;gap:10px;align-items:center;width:100%}
.dhead .play{padding:7px 14px;min-height:34px;font-size:13px}
.dleg{display:flex;gap:12px;flex-wrap:wrap;font-size:12px;color:var(--muted);margin:6px 0 0}
.tlog{margin:10px 0 0;font-size:13.5px}
.tr{display:grid;grid-template-columns:44px 56px 1fr;gap:6px;padding:3px 0;border-top:1px solid var(--line)}
.tr .t{color:var(--muted);font-variant-numeric:tabular-nums}
.tr .who{font-weight:700}.tr .who.caller{color:var(--caller)}.tr .who.agent{color:var(--agent)}
.tr.tag .what{color:var(--ink)}
.tg{display:inline-block;border-radius:5px;padding:0 7px;font:700 11.5px/18px ui-sans-serif,system-ui,sans-serif;
letter-spacing:.04em;color:var(--on);background:var(--red)}
.tg.sil{background:var(--amber)}
.vpanel{background:var(--card2);border:1px solid var(--line);border-radius:10px;padding:12px 14px;font-size:13.5px;min-width:0}
.vpanel .vh{display:flex;gap:8px;align-items:center;margin:0 0 6px;font-weight:700}
.vpanel .meas{margin:8px 0 0;padding:0;list-style:none;color:var(--muted);font-size:12.5px}
.vpanel .meas b{color:var(--ink)}
.fixslot{margin-top:10px;border-left:3px solid var(--ember);padding:6px 10px;background:var(--card);border-radius:6px;font-size:13.5px}
.fixslot b{color:var(--ember)}
@media (max-width:640px){.dgrid{grid-template-columns:minmax(0,1fr)}.ilist .kind{display:none}}
@media (max-width:640px){.tiles{grid-template-columns:repeat(2,1fr)}h1{font-size:21px}
.tlgrid{grid-template-columns:40px 1fr}.clip{flex-wrap:wrap}.mini{flex-basis:100%}}
"""

_JS = """
(function(){var cur=null;
function stop(){if(cur){cur.a.pause();cur.b.textContent='Play the moment';cur=null}}
function play(card){var a=card.querySelector('audio');if(!a)return;
var b=card.querySelector('.play');
if(cur&&cur.a===a){stop();return}
stop();cur={a:a,b:b};a.currentTime=0;b.textContent='Stop';
var r=a.play();if(r&&r.catch)r.catch(function(){stop()})}
document.querySelectorAll('.pcard').forEach(function(c){
var a=c.querySelector('audio');if(!a)return;
var b=c.querySelector('.play');
b.addEventListener('click',function(e){e.preventDefault();e.stopPropagation();play(c)});
a.addEventListener('ended',function(){stop()})});
document.querySelectorAll('a.pin').forEach(function(l){l.addEventListener('click',function(e){
var c=document.getElementById(l.getAttribute('href').slice(1));if(!c)return;
e.preventDefault();c.scrollIntoView({block:'center'});history.replaceState(null,'','#'+c.id);
if(c.querySelector('audio'))play(c)})})})();
"""


def _esc(s) -> str:
    import html
    return html.escape(str(s), quote=True)


def _nice_step(dur: float, max_ticks: int = 6) -> float:
    for step in (1.0, 2.0, 5.0, 10.0, 15.0, 30.0, 60.0, 120.0, 300.0, 600.0):
        if dur / step <= max_ticks:
            return step
    return 1200.0


def _peaks(rms: List[float], a: int, b: int, buckets: int, peak: float) -> List[float]:
    seg = rms[a:b] or [0.0]
    out = []
    n = len(seg)
    for i in range(buckets):
        lo = i * n // buckets
        hi = max(lo + 1, (i + 1) * n // buckets)
        out.append(min(1.0, max(seg[lo:hi]) / peak) if peak else 0.0)
    return out


def _bars(rms, a, b, buckets, peak, x0, width, y_mid, half, color) -> str:
    bw = width / buckets
    parts = []
    for i, v in enumerate(_peaks(rms, a, b, buckets, peak)):
        h = max(0.8, v * (half - 2))
        parts.append(f'<rect x="{x0 + i * bw:.2f}" y="{y_mid - h:.2f}" '
                     f'width="{bw + 0.15:.2f}" height="{2 * h:.2f}" fill="{color}" '
                     'fill-opacity="0.85"/>')
    return "".join(parts)


def _lanes(problems: List[dict], dur: float, min_sep_px: float = 28.0,
           plot_px: float = 280.0, max_lanes: int = 4) -> Dict[int, int]:
    """Stagger pin labels into rows so none overlap, assuming a narrow plot."""
    lane_last: List[float] = []
    out: Dict[int, int] = {}
    for p in sorted(problems, key=lambda p: p["t_sec"]):
        x = p["t_sec"] / dur * plot_px
        chosen = None
        for i, last in enumerate(lane_last):
            if x - last >= min_sep_px:
                chosen = i
                break
        if chosen is None:
            if len(lane_last) < max_lanes:
                lane_last.append(x)
                chosen = len(lane_last) - 1
            else:
                chosen = min(range(len(lane_last)), key=lambda i: lane_last[i])
        lane_last[chosen] = x
        out[p["number"]] = chosen
    return out


def _timeline(problems, tracks, dur: float, mode: str) -> str:
    LH = 46
    PIN = 28
    lanes = _lanes(problems, dur)
    nl = (max(lanes.values()) + 1) if lanes else 0
    pins_h = nl * PIN + (4 if nl else 0)
    body_h = len(tracks) * LH
    axis_h = 20
    total = pins_h + body_h + axis_h
    colors = {"caller": "var(--caller)", "agent": "var(--agent)", "audio": "var(--caller)"}
    W = 1000
    svg = [f'<svg viewBox="0 0 {W} {body_h}" preserveAspectRatio="none" '
           f'style="top:{pins_h}px;height:{body_h}px" aria-hidden="true">']
    for p in problems:
        x1 = p["t_sec"] / dur * W
        x2 = max(x1 + 3, min(p["end_sec"], dur) / dur * W)
        col = "var(--red)" if _crit(p) else "var(--amber)"
        svg.append(f'<rect x="{x1:.1f}" y="0" width="{x2 - x1:.1f}" height="{body_h}" '
                   f'fill="{col}" fill-opacity="0.18"/>')
    for ti, (name, rms) in enumerate(tracks):
        peak = max(rms) if rms else 1.0
        mid = ti * LH + LH / 2
        svg.append(f'<line x1="0" x2="{W}" y1="{mid}" y2="{mid}" stroke="var(--line)" '
                   'stroke-width="1" vector-effect="non-scaling-stroke"/>')
        svg.append(_bars(rms, 0, len(rms), 320, peak, 0, W, mid, LH / 2, colors[name]))
    svg.append("</svg>")
    gut = []
    for ti, (name, _r) in enumerate(tracks):
        gut.append(f'<span style="top:{pins_h + ti * LH + LH / 2 - 9}px;'
                   f'color:{colors[name]}">{_esc("mixed" if name == "audio" else name)}</span>')
    plot = [f'<div class="plot" style="height:{total}px">', "".join(svg)]
    step = _nice_step(dur)
    k = 0
    while k * step <= dur + 1e-9:
        x = k * step / dur * 100
        style = f"left:{x:.2f}%;top:{pins_h + body_h + 3}px"
        if k == 0:
            style += ";transform:none"
        plot.append(f'<span class="tick" style="{style}">{clock(k * step)}</span>')
        k += 1
    for p in problems:
        x = min(99.0, max(1.0, p["t_sec"] / dur * 100))
        sev = "critical" if _crit(p) else "warning"
        ln = lanes[p["number"]]
        top = ln * PIN
        plot.append(f'<div class="stem {sev}" style="left:{x:.2f}%;top:{top + 24}px;'
                    f'height:{pins_h + body_h - top - 24}px"></div>')
        plot.append(f'<a class="pin {sev}" href="#p{p["number"]}" style="left:{x:.2f}%;top:{top}px" '
                    f'aria-label="Problem {p["number"]} at {clock(p["t_sec"])}">{p["number"]}</a>')
    plot.append("</div>")
    return (f'<div class="tlgrid"><div class="lanes" style="height:{total}px">{"".join(gut)}</div>'
            + "".join(plot) + "</div>")


def _mini(p: dict, tracks, hop_by_track, w0: float, w1: float) -> str:
    W, LH = 600, 30
    cols = {"caller": "var(--caller)", "agent": "var(--agent)", "audio": "var(--caller)"}
    parts = [f'<svg viewBox="0 0 {W} {LH * len(tracks)}" preserveAspectRatio="none" aria-hidden="true">']
    span = max(0.001, w1 - w0)
    x1 = (p["t_sec"] - w0) / span * W
    x2 = (min(p["end_sec"], w1) - w0) / span * W
    col = "var(--red)" if _crit(p) else "var(--amber)"
    parts.append(f'<rect x="{x1:.1f}" y="0" width="{max(3.0, x2 - x1):.1f}" '
                 f'height="{LH * len(tracks)}" fill="{col}" fill-opacity="0.22"/>')
    for ti, (name, rms) in enumerate(tracks):
        hop = hop_by_track[name]
        a, b = int(w0 / hop), max(int(w0 / hop) + 1, int(w1 / hop))
        peak = max(rms) if rms else 1.0
        mid = ti * LH + LH / 2
        parts.append(_bars(rms, a, b, 120, peak, 0, W, mid, LH / 2, cols[name]))
    parts.append("</svg>")
    for ti, (name, _r) in enumerate(tracks):
        lab = "mixed" if name == "audio" else name
        parts.append(f'<span class="ml" style="top:{ti * 30 + 2}px">{lab}</span>')
    return "".join(parts)


def _tile(kind: str, sev: str, key: str, val: str, note: str) -> str:
    return (f'<div class="tile {sev if sev != "ok" else ""}" data-tile="{kind}">'
            f'<div class="k">{_esc(key)}</div><div class="v">{_esc(val)}</div>'
            f'<div class="n">{_esc(note)}</div></div>')


def _tiles(card: dict, *, mono: bool = False, short: Optional[List[dict]] = None,
           judged: bool = True) -> str:
    out = []
    if not judged:
        # Nothing found in a call that could not be judged is not a measured
        # zero, and not green.
        card = {k: dict(t, severity="unjudged") if t["severity"] == "ok" else t
                for k, t in card.items()}
    unclear = "the recording is not clear enough to tell"
    rt = card.get("reply_time")
    if rt:
        out.append(_tile("reply_time", rt["severity"], "Reply time",
                         "not judged", unclear) if rt["severity"] == "unjudged" else
                   _tile("reply_time", rt["severity"], "Reply time",
                         f'typical {_sec(rt["typical_sec"])}',
                         f'slowest {_sec(rt["slowest_sec"])}, flagged over {rt["threshold_sec"]:g}\u00a0s'))
    it = card.get("interruptions")
    if it:
        if it["caller_interruptions"]:
            missed = it["caller_interruptions"] - it["agent_stopped"]
            out.append(_tile("interruptions", it["severity"],
                             "Barge-in: agent stopped for",
                             f'{it["agent_stopped"]} of {it["caller_interruptions"]}',
                             f'caller interruptions; {missed} missed '
                             f'(the agent kept talking over the caller)'))
        else:
            if short:
                n = len(short)
                val = f'{n} short overlap{"" if n == 1 else "s"}'
                why = ('not counted: could be an "mm-hm" or a "stop", listen at '
                       + ", ".join(_sec(r["t_sec"]) for r in short[:3])
                       + (f" and {n - 3} more" if n > 3 else ""))
            elif judged:
                val, why = "none", "the agent talked through no caller cut-in"
            else:
                val, why = "not judged", unclear
            out.append(_tile("interruptions", it["severity"], "Interruptions", val, why))
    to = card.get("talk_over")
    if to:
        n = to["times"]
        out.append(_tile("talk_over", to["severity"], "Agent cut in on the caller",
                         f'{n} time{"" if n == 1 else "s"}' if n or judged else "not judged",
                         unclear if not n and not judged else
                         "the agent started while the caller was still talking; "
                         "overlap after the caller cut in counts under barge-in"))
    sl = card.get("silence")
    if sl:
        n = sl["gaps"]
        label = "no activity" if mono else "agent quiet, nobody speaking"
        out.append(_tile("silence", sl["severity"], "Silence",
                         f'{n} gap{"" if n == 1 else "s"}' if n or judged else "not judged",
                         unclear if not n and not judged else
                         f'{label}, over {sl["threshold_sec"]:g}\u00a0s'))
    return f'<div class="tiles">{"".join(out)}</div>'


def _problem_card(p: dict, stack: Optional[str], clip: Optional[dict],
                  tracks, hop_by_track, duration: float, cost_text: str,
                  seen: set, speech=None, words=None) -> str:
    sev = "critical" if _crit(p) else "warning"
    inc = p["representative"]
    head = (f'<div class="phead"><span class="num">{p["number"]}</span><div>'
            f'<div class="ptitle"><span class="at">{clock(p["t_sec"])}</span>{_esc(_title(p))}</div>')
    if p["count"] > 1:
        head += f'<div class="seen">Seen {p["count"]} times in this stretch</div>'
    head += "</div></div>"
    parts = [f'<section class="card pcard {sev}" id="p{p["number"]}" data-incidents="'
             f'{_esc(" ".join(p["incident_ids"]))}" data-family="{p["family"]}">', head]
    notice = p.get("advice_withheld")
    parts.append(f'<div class="row"><b>Why it matters.</b> {_esc(_why(p))}</div>')
    parts += [f'<div class="row">At {m["t_sec"]:.2f} s: {_esc(_words.would_clear(m))}.</div>'
              for m in p["members"] if _words.would_clear(m)]
    if notice == _channels.NOISE_NOTICE:
        parts.append(f'<div class="row">{_esc(notice)}</div>')
    platform_fixes = inc.get("fix") if not notice and isinstance(inc.get("fix"), list) else []
    for f in platform_fixes:
        name = _PLATFORM_NAMES.get(f["platform"], f["platform"])
        line = f["text"].split(": ", 1)[1] if ": " in f["text"] else f["text"]
        parts.append(f'<div class="row fixline" data-platform="{_esc(f["platform"])}">'
                     f'<b>First setting to check ({_esc(name)}).</b> {_esc(line[0].upper() + line[1:])}.'
                     + (f' <a href="{_esc(f["doc"])}" rel="noopener">Docs</a>' if f.get("doc") else "")
                     + f' <span class="small">Applies if the agent runs on {_esc(name)}.</span></div>')
    fx = None if notice or platform_fixes else _fix(p, stack)
    if fx:
        text, trade, generic = fx
        parts.append(f'<div class="row"><b>First setting to check.</b> {_esc(text)} {_esc(trade[0].upper() + trade[1:])}</div>')
        if generic:
            parts.append('<div class="small">Running on LiveKit, Pipecat, Vapi, Retell or Twilio? '
                         'Re-run with <code>--stack</code> and your platform\'s name for its exact setting name.</div>')
    if inc.get("id") and (inc.get("eligible_actions") or {}).get("pin"):
        # A merged card's number need not match its representative's rank.
        command = f'hotato pin {inc["id"]}'
        parts.append('<div class="row"><b>Save this moment as a test.</b> Run in the same folder: '
                     f'<code class="pin-cmd">{_esc(command)}</code></div>')
    small = _smallprint(p, seen)
    if inc.get("trace_evidence"):
        parts.append(f'<div class="small itrace">Trace: {_esc(inc["trace_evidence"])}</div>')
    if cost_text:
        small += f"; {cost_text}"
    learn = ""
    if inc.get("atlas"):
        learn = (f' <a href="{_esc(inc["atlas"]["url"])}" rel="noopener">Learn more</a>')
    parts.append(f'<div class="small">{_esc(small)}.{learn}</div>')
    parts.append(_drawer(p, tracks, hop_by_track, duration, speech, words, clip))
    parts.append("</section>")
    return "".join(parts)


# --- call drawer, status chips (report UI) -----------------------------------

DRAWER_PAD_SEC = 3.0
DRAWER_MAX_SEC = 14.0
SPEECH_GAP_SEC = 0.4        # speech runs closer than this read as one line
SPEECH_MIN_SEC = 0.15


def speech_spans(active: List[bool], hop: float) -> List[Tuple[float, float]]:
    """Speech runs (seconds) from one track's activity frames, short
    gaps closed and blips dropped. Presentation only: the same activity the
    scanner walked, never a new detection."""
    out: List[List[float]] = []
    for s, e in _runs(active, 1):
        a, b = s * hop, e * hop
        if out and a - out[-1][1] < SPEECH_GAP_SEC:
            out[-1][1] = b
        else:
            out.append([a, b])
    return [(round(a, 3), round(b, 3)) for a, b in out if b - a >= SPEECH_MIN_SEC]


def drawer_window(p: dict, duration: float) -> Tuple[float, float]:
    w0 = max(0.0, p["t_sec"] - DRAWER_PAD_SEC)
    w1 = min(duration, p["end_sec"] + DRAWER_PAD_SEC)
    if w1 - w0 > DRAWER_MAX_SEC:
        w1 = w0 + DRAWER_MAX_SEC
    if w1 - w0 < 2.0:
        w1 = min(duration, w0 + 2.0)
    return round(w0, 3), round(w1, 3)


def problem_status(p: dict) -> Tuple[str, str]:
    """(css class, label) for the chip on a problem. A problem found by
    ``check`` is a failure; a caller or a later step (pin, prove) may set
    ``status`` to ``fixed`` / ``new`` / ``pass``."""
    st = str(p.get("status") or "").lower()
    if st in ("fixed", "pass", "new"):
        return st, st.upper()
    return ("fail", "FAIL") if _crit(p) else ("warn", "WARN")


def _tags_for(p: dict) -> List[Tuple[float, str, str]]:
    """(t, tag text, css) for each member incident, from measurements."""
    out = []
    for m in p["members"]:
        sk = m.get("scan_kind")
        ms = m.get("measurements") or {}
        t = float(m["t_sec"])
        if m.get("reason") == _words.STOPPED_FOR_AGREEMENT:
            out.append((t, "STOPPED FOR AN AGREEMENT", ""))
        elif sk == "overlap_while_agent_talking":
            out.append((t, f"INTERRUPT, agent talked on {_sec(_span(m))}", ""))
        elif sk == "agent_start_during_caller":
            out.append((t, f"TALK-OVER {_sec(_span(m))}", ""))
        elif sk == "long_response_gap":
            out.append((t, f"{_sec(float(ms.get('gap_sec') or 0))} silence", "sil"))
        elif sk == "agent_stop_no_caller":
            out.append((t, f"{_sec(float(ms.get('trailing_silence_sec') or 0))} silence", "sil"))
        elif sk == "echo_correlated_activity":
            out.append((t, "ECHO", ""))
        else:
            out.append((t, f"{_sec(float(ms.get('silence_sec') or 0))} silence", "sil"))
    return out


def _drawer_wave(p, tracks, hop_by_track, w0: float, w1: float) -> str:
    """Waveform svg (no text inside, so nothing shrinks with the width) with
    the track labels and time axis as HTML outside the plot."""
    W, LH = 640, 56
    n = len(tracks)
    span = max(0.001, w1 - w0)
    cols = {"caller": "var(--caller)", "agent": "var(--agent)", "audio": "var(--caller)"}

    def X(t):
        return max(0.0, min(W, (t - w0) / span * W))

    col = "var(--red)" if _crit(p) else "var(--amber)"
    x1 = X(p["t_sec"])
    x2 = max(x1 + 3, X(p["end_sec"]))
    out = [f'<svg viewBox="0 0 {W} {n * LH}" preserveAspectRatio="none" '
           f'style="height:{n * LH}px" role="img" aria-label="Waveform of the '
           f'{"caller and agent tracks" if n > 1 else "mixed track"} from '
           f'{clock(w0)} to {clock(w1)}">']
    out.append(f'<rect x="{x1:.1f}" y="0" width="{x2 - x1:.1f}" height="{n * LH}" '
               f'fill="{col}" fill-opacity="0.2"/>')
    for ti, (name, rms) in enumerate(tracks):
        hop = hop_by_track[name]
        a, b = int(w0 / hop), max(int(w0 / hop) + 1, int(w1 / hop))
        peak = max(rms) if rms else 1.0
        mid = ti * LH + LH / 2
        out.append(f'<line x1="0" x2="{W}" y1="{mid}" y2="{mid}" stroke="var(--line)"/>')
        out.append(_bars(rms, a, b, 200, peak, 0, W, mid, LH / 2, cols[name]))
    out.append(f'<line x1="{x1:.1f}" x2="{x1:.1f}" y1="0" y2="{n * LH}" stroke="{col}" '
               'stroke-width="1.6" stroke-dasharray="3 3"/>')
    out.append("</svg>")
    labels = "".join(
        f'<span style="color:{cols[name]};height:{LH}px">{"mixed" if name == "audio" else name}</span>'
        for name, _r in tracks)
    step = 1.0 if span <= 8 else 2.0
    ticks = []
    k = int(w0 / step) + 1
    while k * step < w1:
        ticks.append(f'<span style="left:{(k * step - w0) / span * 100:.2f}%">{clock(k * step)}</span>')
        k += 1
    return (f'<div class="wgrid"><div class="wlab">{labels}</div><div>{"".join(out)}'
            f'<div class="waxis">{"".join(ticks)}</div></div></div>')


def _transcript_rows(p, speech, w0: float, w1: float, words) -> str:
    rows = []   # (t, order, html)
    for who in ("caller", "agent"):
        for a, b in (speech or {}).get(who, []):
            if b >= w0 and a <= w1:
                txt = f'speaks {_sec(b - a)}'
                rows.append((a, 1, f'<div class="tr"><span class="t">{clock(a)}</span>'
                                   f'<span class="who {who}">{who}</span>'
                                   f'<span class="what">{txt}</span></div>'))
    for seg in words or []:
        if w0 <= seg["start"] <= w1:
            who = seg.get("who") or "caller"
            rows.append((seg["start"], 0, f'<div class="tr"><span class="t">{clock(seg["start"])}</span>'
                         f'<span class="who {_esc(who)}">{_esc(who)}</span>'
                         f'<span class="what">{_esc(seg["text"])}</span></div>'))
    for t, text, css in _tags_for(p):
        rows.append((t, 2, f'<div class="tr tag"><span class="t">{clock(t)}</span><span></span>'
                           f'<span class="what"><span class="tg {css}">{_esc(text)}</span></span></div>'))
    if not rows:
        return '<div class="note">No speech runs in this stretch.</div>'
    rows.sort(key=lambda r: (r[0], r[1]))
    return f'<div class="tlog">{"".join(r[2] for r in rows)}</div>'


def _fix_slot(p: dict) -> str:
    """SLOT: "Change this setting: X -> Y". Rendered only when the incident
    data carries a ``fix`` field (another builder fills it). A dict reads
    ``setting``/``from``/``to``; a string is shown as-is."""
    if p.get("advice_withheld"):
        return ""
    fx = p["representative"].get("fix")
    if not fx:
        return "<!-- SLOT change-this-setting: filled from incident['fix'] -->"
    if isinstance(fx, dict):
        name = fx.get("setting") or fx.get("parameter") or ""
        a, b = fx.get("from"), fx.get("to")
        line = f"{name} {a} → {b}" if (a is not None and b is not None) else str(name)
        if fx.get("why"):
            line += f" ({fx['why']})"
        advice = [line]
    elif isinstance(fx, list):
        # The card above already gives the full reason for each platform.
        advice, only_if = [], None
        for f in fx:
            if not isinstance(f, dict) or not f.get("text"):
                continue
            text = str(f["text"])
            platform = f.get("platform")
            prefix = f"first setting to check ({platform}): "
            if text.startswith(prefix):
                action = text[len(prefix):]
                # The same condition holds for every platform: said once, below.
                if f.get("only_if"):
                    action = action.replace(f" if {f['only_if']}", "", 1)
                    only_if = f["only_if"]
                why = f.get("why")
                if f.get("setting") and why and action.endswith(f"; {why}"):
                    # Pipecat's non-default strategy is a condition on the
                    # setting, not part of the measurement we can omit.
                    _, sep, condition = str(why).partition("; only if ")
                    action = action.removesuffix(f"; {why}") + sep + condition
                text = f"{action} ({_PLATFORM_NAMES.get(platform, platform)})"
            advice.append(text)
        if not advice:
            return "<!-- SLOT change-this-setting: filled from incident['fix'] -->"
        if only_if:
            advice.append(f"Only if {only_if}.")
    else:
        advice = [str(fx)]
    lines = "<br>".join(_esc(text) for text in advice)
    return ('<!-- SLOT change-this-setting -->'
            f'<div class="fixslot" data-slot="change-this-setting"><b>First setting to check:</b> {lines}</div>')


def _drawer(p, tracks, hop_by_track, duration, speech, words, clip=None) -> str:
    w0, w1 = drawer_window(p, duration)
    cls, label = problem_status(p)
    measured = []
    for m in p["members"][:4]:
        for k, v in (m.get("measurements") or {}).items():
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                name = k[:-4] if k.endswith("_sec") else k
                unit = " s" if k.endswith("_sec") else ""
                measured.append(f'<li>{_esc(name.replace("_", " "))} <b>{_esc(f"{v:g}")}{unit}</b></li>')
    measured = measured[:3]
    legend = ('<span><span class="sw" style="background:var(--caller)"></span>caller</span>'
              '<span><span class="sw" style="background:var(--agent)"></span>agent</span>'
              if len(tracks) > 1 else
              '<span><span class="sw" style="background:var(--caller)"></span>mixed audio</span>')
    legend += '<span><span class="sw" style="background:var(--red);opacity:.5"></span>the problem</span>'
    play = ""
    if clip:
        play = ('<button class="play" type="button">Play the moment</button>'
                f'<audio preload="none" src="data:audio/wav;base64,{clip["b64"]}"></audio>')
    opened = " open" if p["number"] == 1 else ""
    return (
        f'<details class="drawer" id="d{p["number"]}"{opened}><summary><span class="dhead">'
        f'<span>Call drawer: {clock(w0)} to {clock(w1)}</span>{play}</span></summary>'
        f'<div class="dgrid"><div>'
        f'<div class="dwave">{_drawer_wave(p, tracks, hop_by_track, w0, w1)}</div>'
        f'<div class="dleg">{legend}</div>'
        f'{_transcript_rows(p, speech, w0, w1, words)}</div>'
        f'<div class="vpanel"><div class="vh"><span class="chip {cls}">{label}</span></div>'
        f'<ul class="meas">{"".join(measured)}</ul>{_fix_slot(p)}</div></div></details>')


def _incident_list(problems: List[dict]) -> str:
    """The incident list: one row per problem with a status chip, linked to
    its card. Chip counts on top."""
    if not problems:
        return ('<section class="card" id="incidents"><div class="chips">'
                '<span class="chip pass">PASS</span><span>no problems found</span></div></section>')
    counts: Dict[str, int] = {}
    for p in problems:
        cls, label = problem_status(p)
        counts[label] = counts.get(label, 0) + 1
    chips = "".join(f'<span class="chip {c}">{_esc(l)} {counts[l]}</span>'
                    for c, l in (("fail", "FAIL"), ("warn", "WARN"), ("fixed", "FIXED"),
                                 ("new", "NEW"), ("pass", "PASS")) if l in counts)
    rows = []
    for p in problems:
        cls, label = problem_status(p)
        sev = "critical" if _crit(p) else "warning"
        rows.append(
            f'<tr><td><span class="chip {cls}">{label}</span></td>'
            f'<td class="at">{clock(p["t_sec"])}</td>'
            f'<td class="kind">{_esc(_family_name(p))}</td>'
            f'<td><a href="#p{p["number"]}"><span class="num {sev}">{p["number"]}</span>'
            f'{_esc(_title(p))}</a></td></tr>')
    return ('<section class="card" id="incidents"><div class="chips">' + chips + '</div>'
            '<table class="ilist"><thead><tr><th>Status</th><th>At</th><th class="kind">Kind</th>'
            '<th>Moment</th></tr></thead><tbody>' + "".join(rows) + '</tbody></table></section>')


def render_page(result: dict, tracks, problems: List[dict], scorecard: dict,
                clips: Dict[int, str], left_out: int, *, version: str,
                stack: Optional[str] = None, trace: Optional[dict] = None,
                attribution: str = "", money=None, speech=None,
                words=None) -> str:
    dur = result["duration_sec"] or 1.0
    n = len(problems)
    judged = _is_judged(result)
    if result["mode"] == "mono":
        verdict = (f'{n} long silence{"s" if n != 1 else ""}' if n else "No long silences found")
    elif n:
        verdict = f'{n} problem{"" if n == 1 else "s"} a caller would notice'
    elif not judged:
        verdict = "Not judged: the recording is not clear enough"
    elif _channels.assumption((result.get("channel_mapping") or {}).get("advice_withheld")):
        verdict = "Check the channels first: caller and agent may be swapped"
    else:
        verdict = "No turn-taking problems found"
    hop_by_track = {name: (dur / len(rms) if rms else 0.01) for name, rms in tracks}
    body = ['<main class="wrap">',
            '<div class="head"><span class="logo"></span><b>hotato</b>'
            f'<span>{_esc(result["source"])}</span><span>{clock(dur)} long</span>'
            f'<span>hotato {_esc(version)}</span></div>',
            f'<h1>{_esc(verdict)}</h1>']
    if n:
        crit = sum(1 for p in problems if _crit(p))
        sub = (f'{crit} serious, {n - crit} smaller' if crit else
               f'{n} smaller, none serious')
        body.append(f'<p class="sub">{_esc(sub)}. Worst first.</p>')
    else:
        if result["mode"] == "mono":
            body.append(f'<p class="sub">Checked {clock(dur)} of the call: silence only '
                        '(one mixed channel, so interruptions and talk-over were not measured).</p>')
        else:
            body.append(f'<p class="sub">Checked {clock(dur)} of the call for slow replies, '
                        'interruptions, talk-over and silence.</p>')
    if result["mode"] == "mono":
        body.append('<p class="note">One mixed channel can measure silence only. '
                    'Telling who talked over whom needs a two-channel recording '
                    '(caller and agent on separate channels).</p>')
    mapping = result.get("channel_mapping")
    notice = (mapping or {}).get("advice_withheld")
    assumption = _channels.assumption(notice)
    if mapping and mapping.get("caller_channel") is not None:
        swap = mapping.get("swap_check") or {}
        if swap.get("suspected"):
            body.append('<p class="note"><b>Check the channels.</b> '
                        f'{_esc(swap["reason"])}.</p>')
    if notice:
        if assumption:
            body.append(f'<p class="note">{_esc(notice)}</p>')
        problems = [dict(p, assumption=assumption, advice_withheld=notice) for p in problems]
    for fault in (result.get("signal_check") or {}).get("faults") or []:
        text = fault["message"]
        body.append(f'<p class="note"><b>Warning:</b> {_esc(text)}.</p>')
    for note in _scan.short_notes(result):
        body.append(f'<p class="note"><b>Note:</b> {_esc(note)}.</p>')
    for line in _words.lines(result):
        body.append(f'<p class="note">{_esc(line)}.</p>')
    for warning in result.get("input_warnings") or []:
        body.append(f'<p class="note"><b>Warning:</b> {_esc(warning)}</p>')
    body.append(_tiles(scorecard, mono=result["mode"] == "mono",
                       short=result.get("short_overlaps"), judged=judged))
    if problems or (judged and not assumption):
        body.append(_incident_list(problems))
    # timeline
    if result["mode"] == "mono":
        legend = '<span><span class="sw" style="background:var(--caller)"></span>mixed audio</span>'
    else:
        caller, agent, hint = "caller", "agent", ""
        if mapping and mapping.get("caller_channel") is not None:
            caller += f': {mapping["caller_side"]}'
            agent += f': {mapping["agent_side"]}'
            flag = _channels.swap_flag(mapping["caller_channel"], mapping["agent_channel"])
            if not notice:
                hint = f'<span>Reversed? Use <code>{_esc(flag)}</code></span>'
        legend = (f'<span><span class="sw" style="background:var(--caller)"></span>{_esc(caller)}</span>'
                  f'<span><span class="sw" style="background:var(--agent)"></span>{_esc(agent)}</span>'
                  + hint)
    body.append(f'<section class="card tl"><div class="legend">{legend}</div>'
                + _timeline(problems, tracks, dur, result["mode"]) + "</section>")
    if trace is not None:
        from . import autopsy_trace as _at
        from . import report as _report
        body.append('<section class="card tl"><div class="legend">Trace</div>'
                    + _at.trace_row_svg(trace.get("spans") or [], dur, _report._C, 64, 624)
                    + "</section>")
    if left_out:
        body.append(f'<p class="note">{left_out} audio clip{"" if left_out == 1 else "s"} '
                    'left out to keep the embedded audio under 2 MB; the largest problems have theirs.</p>')
    seen: set = set()
    for p in problems:
        cost = ""
        if money:
            amts = [m["est_cost"] for m in p["members"] if m.get("est_cost")]
            if amts:
                cost = "est. cost " + money(sum(a["amount"] for a in amts), amts[0]["currency"])
        body.append(_problem_card(p, stack, clips.get(p["number"]) and {"b64": clips[p["number"]]},
                                  tracks, hop_by_track, dur, cost, seen,
                                  speech, words))
    cost = result.get("cost")
    if cost and cost["priced_incidents"] and money:
        body.append(f'<section class="card"><b>est. cost total: '
                    f'{_esc(money(cost["total"], cost["currency"]))}</b>'
                    f'<div class="note">{cost["priced_incidents"]} priced finding'
                    f'{"" if cost["priced_incidents"] == 1 else "s"}, your figures from '
                    f'{_esc(cost["source"])}.</div></section>')
    well = went_well(scorecard, problems, dur) if judged else None
    if well:
        body.append(f'<section class="card well"><b>What went well.</b> {_esc(assumption + well)}</section>')
    url = feedback_url(version, verdict, problems)
    body.append(f'<p class="foot">Wrong verdict? <a href="{_esc(url)}" rel="noopener">Tell us</a></p>')
    ch = result["channels"]
    facts = [("file", result["source"]), ("duration", f'{dur:.1f}s'),
             ("channels", f'{ch} ({result["mode"]})'),
             ("findings measured", str(result["total_incidents"]))]
    if mapping and mapping.get("caller_channel") is not None:
        facts.insert(3, ("channel map",
                         f'caller = {mapping["caller_side"]} (channel '
                         f'{mapping["caller_channel"]}), agent = '
                         f'{mapping["agent_side"]} (channel '
                         f'{mapping["agent_channel"]}); {mapping["why"]}'))
    rows = "".join(f'<tr><th>{_esc(k)}</th><td>{_esc(v)}</td></tr>' for k, v in facts)
    method = ("and silence timing on one mixed track." if result["mode"] == "mono" else
              "and the timing walk between the two tracks. Timing and who is talking, "
              "not intent or transcription.")
    body.append(
        '<details class="more"><summary>Recording and method</summary>'
        f'<table class="facts">{rows}</table>'
        '<div class="note">Waveforms are the measured energy per frame that the analysis walked. '
        'Each numbered pin is one problem; several nearby findings of the same kind are shown as one.</div>'
        '<div class="note"><b>Method.</b> Deterministic energy measurement over time: per-frame RMS, '
        f'a transparent activity threshold, {method} Offline; nothing leaves this file.</div>'
        '</details>')
    body.append("</main>")
    title = f'hotato: {result["source"]}, {verdict}'
    has_audio = any(clips.get(p["number"]) for p in problems)
    return ('<!doctype html><html lang="en"><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width, initial-scale=1">'
            f'<title>{_esc(title)}</title><style>{_CSS}</style></head><body>'
            + (CLIP_WARNING if has_audio else "")
            + "".join(body) + (f"<script>{_JS}</script>" if has_audio else "")
            + f"{attribution}</body></html>\n")
