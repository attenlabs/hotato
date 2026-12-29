"""``hotato.variants``: simulated callers built from a REAL pinned call.

A pinned contract freezes one real moment where the agent failed. ``prove``
replays that one caller against the agent after a fix. A fix that passes one
exact recording may still fail the same moment said 200 ms earlier, with a
pause in the middle, or over a noisy line. This module takes the pinned
caller channel and derives N caller-TIMING variants from it:

``onset_shift``   the caller starts 100-400 ms earlier or later
``turn_shorter``  the caller's turn is cut short (a shorter "mm-hm")
``turn_longer``   the caller talks on for longer, over the agent
``mid_pause``     a 150-500 ms pause inside the caller's turn
``line_noise``    white or pink line noise at 10-25 dB SNR

With ``noise`` scenes (:mod:`hotato.noise_scenes`) each variant also carries
one named acoustic scene (babble, tv, wind, speakerphone_echo), chosen in
turn from the list given. Without it nothing below changes.

Each variant is replayed against the agent under test (the same
``hotato.replay`` call ``prove --replay-agent`` uses) and scored with the
contract's own label and limits. The result is "held on K of N variants",
with every failed variant and its reason.

These callers are derived from the real call, not from the agent's prompt.
Nothing here is a new speech or caller engine: the only synthesis is the
existing ``speech_shaped`` voice of :mod:`hotato.simulate_voices` (no model)
to extend a turn, and the existing noise beds of
:mod:`hotato.simulate_channel`. Everything is stdlib and deterministic: the
same (contract, seed, N) yields the same variant audio and the same result
bytes. Variant audio is SYNTHETIC stimulus, never evidence about a caller.
"""

from __future__ import annotations

import hashlib
import math
import os
import random
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import attest as _attest
from . import noise_scenes as _scenes
from . import replay as _replay
from . import simulate_channel as _ch
from . import simulate_voices as _voices
from .pause import resumed_text

__all__ = [
    "KINDS",
    "plan_variants",
    "build_variant",
    "find_turn",
    "run_variants",
    "summarize",
    "headline",
    "render_lines",
]

KINDS = ("onset_shift", "turn_shorter", "turn_longer", "mid_pause", "line_noise")

_FRAME_SEC = 0.01
_JOIN_GAP_SEC = 0.3
_FADE_SEC = 0.02


# --------------------------------------------------------------------------
# finding the caller's turn in the real call
# --------------------------------------------------------------------------

def find_turn(x: Sequence[float], rate: int,
              onset_sec: Optional[float]) -> Tuple[int, int]:
    """``(start, end)`` sample range of the caller turn that holds ``onset_sec``
    (or the first turn when ``onset_sec`` is None): a run of active 10 ms
    frames, joined across gaps shorter than 300 ms. Raises ``ValueError`` when
    the channel has no speech."""
    hop = max(1, int(rate * _FRAME_SEC))
    rms = []
    for i in range(0, len(x) - hop + 1, hop):
        seg = x[i:i + hop]
        rms.append(math.sqrt(sum(v * v for v in seg) / hop))
    if not rms:
        raise ValueError("the caller channel is empty")
    ranked = sorted(rms)
    ref = ranked[int(0.95 * (len(ranked) - 1))]
    thr = max(0.003, 0.2 * ref)
    active = [r > thr for r in rms]
    if not any(active):
        raise ValueError("the caller channel has no speech to vary")
    join = int(_JOIN_GAP_SEC / _FRAME_SEC)
    runs: List[List[int]] = []
    for i, a in enumerate(active):
        if not a:
            continue
        if runs and i - runs[-1][1] <= join:
            runs[-1][1] = i + 1
        else:
            runs.append([i, i + 1])
    pick = runs[0]
    if onset_sec is not None:
        f = onset_sec / _FRAME_SEC
        near = [r for r in runs if r[0] - 30 <= f < r[1]]
        pick = near[0] if near else min(runs, key=lambda r: abs(r[0] - f))
    return pick[0] * hop, min(len(x), pick[1] * hop)


# --------------------------------------------------------------------------
# planning (pure, seeded)
# --------------------------------------------------------------------------

def _rng(seed: int, index: int) -> random.Random:
    h = hashlib.sha256(f"hotato.variants|{int(seed)}|{index}".encode()).digest()
    return random.Random(int.from_bytes(h[:8], "big"))


def plan_variants(n: int, seed: int,
                  noise: Optional[Sequence[str]] = None) -> List[Dict[str, Any]]:
    """The first ``n`` variant specs for ``seed``: kinds cycle in the order of
    :data:`KINDS`, parameters are drawn from a per-variant seeded stream, so
    variant ``i`` never changes when ``n`` grows. Pure; no audio involved.
    ``noise`` (scene names) adds ``spec["scene"]`` to variant ``i``: scene
    ``noise[i % len(noise)]`` with its parameters, drawn from its own stream."""
    if not isinstance(n, int) or n < 1:
        raise ValueError("--variants needs a whole number of at least 1")
    scenes = _scenes.parse(noise) if noise else None
    plan = []
    for i in range(n):
        r = _rng(seed, i)
        kind = KINDS[i % len(KINDS)]
        p: Dict[str, Any] = {}
        if kind == "onset_shift":
            mag = r.randrange(100, 401, 10)
            p["shift_ms"] = mag if r.random() < 0.5 else -mag
        elif kind == "turn_shorter":
            p["keep_pct"] = r.randrange(30, 71, 5)
        elif kind == "turn_longer":
            p["extend_ms"] = r.randrange(500, 1501, 50)
        elif kind == "mid_pause":
            p["at_pct"] = r.randrange(30, 71, 5)
            p["pause_ms"] = r.randrange(150, 501, 10)
        else:
            p["noise"] = "white" if r.random() < 0.5 else "pink"
            p["snr_db"] = r.randrange(10, 26, 1)
        spec = {"id": f"v{i + 1:02d}-{kind}", "kind": kind,
                "params": p, "noise_seed": r.randrange(1, 2 ** 31)}
        if scenes:
            spec["scene"] = _scenes.plan_scene(scenes[i % len(scenes)], seed, i)
        plan.append(spec)
    return plan


# --------------------------------------------------------------------------
# building one variant from the real caller channel
# --------------------------------------------------------------------------

def _fade_out(seg: List[float], rate: int) -> List[float]:
    k = min(len(seg), int(_FADE_SEC * rate))
    for i in range(k):
        seg[len(seg) - 1 - i] *= i / max(1, k)
    return seg


def build_variant(caller: Sequence[float], rate: int, onset_sec: Optional[float],
                  spec: Dict[str, Any]) -> Dict[str, Any]:
    """Apply one planned variant to the real caller samples. Returns
    ``{"samples", "onset_sec", "applied"}``: ``onset_sec`` is where the caller
    takes the floor in the variant, ``applied`` the parameters actually used
    (clamped to the real call's silence where needed)."""
    x = list(caller)
    b0, b1 = find_turn(x, rate, onset_sec)
    onset = onset_sec if onset_sec is not None else b0 / rate
    kind, p = spec["kind"], spec["params"]
    applied = dict(p)
    if kind == "onset_shift":
        d = int(p["shift_ms"] * rate / 1000)
        if d < 0:
            # move earlier only into silence that exists before the turn
            prev = 0
            hop = max(1, int(rate * _FRAME_SEC))
            for i in range(b0 - hop, -1, -hop):
                if math.sqrt(sum(v * v for v in x[i:i + hop]) / hop) > 0.003:
                    prev = i + hop
                    break
            d = -min(-d, max(0, b0 - prev - int(0.05 * rate)))
            x = x[:b0 + d] + x[b0:]  # drop silence ahead of the turn
            x = x + [0.0] * (-d)
        else:
            x = x[:b0] + [0.0] * d + x[b0:]
        applied["shift_ms"] = int(round(d * 1000 / rate))
        onset = onset + d / rate
    elif kind == "turn_shorter":
        keep = max(int(0.4 * rate), (b1 - b0) * p["keep_pct"] // 100)
        keep = min(keep, b1 - b0)
        cut = _fade_out(x[b0:b0 + keep], rate)
        x = x[:b0] + cut + [0.0] * (len(x) - b0 - keep)
        applied["kept_ms"] = int(round(keep * 1000 / rate))
    elif kind == "turn_longer":
        ext = int(p["extend_ms"] * rate / 1000)
        turn = x[b0:b1]
        rms = math.sqrt(sum(v * v for v in turn) / max(1, len(turn)))
        raw = _voices.speech_shaped(ext, rate, seed=spec["noise_seed"])
        base = math.sqrt(sum(v * v for v in raw) / max(1, len(raw))) or 1.0
        more = _fade_out([v * rms / base for v in raw], rate)
        x = x + [0.0] * max(0, b1 + ext - len(x))
        for i, v in enumerate(more):
            x[b1 + i] += v
    elif kind == "mid_pause":
        cut = b0 + (b1 - b0) * p["at_pct"] // 100
        x = x[:cut] + [0.0] * int(p["pause_ms"] * rate / 1000) + x[cut:]
    else:
        noise = _ch.noise_bed(p["noise"], len(x), rate, spec["noise_seed"])
        x = _ch.mix_at_snr(x, noise, float(p["snr_db"]), rate)
    scene = spec.get("scene")
    if scene:
        x = _scenes.apply_scene(x, rate, scene)
        applied["noise_scene"] = {k: v for k, v in scene.items() if k != "scene_seed"}
    pcm = _ch.to_pcm16(x)
    return {"samples": _ch.from_pcm16(pcm), "pcm": pcm,
            "onset_sec": round(onset, 3), "applied": applied,
            "echo": _scenes.echo_params(scene) if scene else None}


# --------------------------------------------------------------------------
# running against the agent
# --------------------------------------------------------------------------

def _why(contract: Dict[str, Any], event: Dict[str, Any]) -> List[str]:
    """Plain reasons a replayed variant did not hold, from the scorer's
    verdict and the contract's own limits."""
    if event.get("scorable") is False:
        return ["not scorable: " + str(event.get("not_scorable_reason") or "unknown")]
    v = event.get("verdict") or {}
    pol = contract["policy"]["pass_conditions"]
    expect = contract["label"]["expected_behavior"]
    why: List[str] = []
    if expect == "yield":
        if v.get("did_yield") is False:
            why.append("agent did not stop talking")
        else:
            sy, lim = v.get("seconds_to_yield"), pol.get("max_time_to_yield_sec")
            if sy is not None and lim is not None and sy > lim:
                why.append(f"agent stopped after {sy:.2f} s, limit {lim:g} s")
        to, lim = v.get("talk_over_sec"), pol.get("max_talk_over_sec")
        if to is not None and lim is not None and to > lim:
            why.append(f"agent talked over the caller for {to:.2f} s, limit {lim:g} s")
        resumed = (event.get("signals") or {}).get("resumed_overlap_sec")
        if resumed is not None:
            why.append(f"agent {resumed_text(resumed)}")
    elif v.get("did_yield") is True:
        why.append("agent stopped when it should have kept talking")
    return why or ["verdict did not pass"]


def _short_unscorable(reason: Any) -> str:
    r = str(reason or "unknown")
    if "not talking at the caller onset" in r:
        return "agent not talking at caller onset"
    return r.split(". ")[0].rstrip(".")


def _round(x: Any) -> Any:
    return round(x, 3) if isinstance(x, float) else x


def check_noise_target(noise: Optional[Sequence[str]], target: Dict[str, Any]) -> None:
    """Refuse (``ValueError``) a scene the target cannot play."""
    if noise and _scenes.ECHO_SCENE in _scenes.parse(noise) \
            and target["kind"] in ("livekit", "pipecat"):
        raise ValueError("the speakerphone_echo scene feeds the agent's own audio "
                         "back frame by frame, which a livekit or pipecat target "
                         "does not allow; use a cmd:, ws://, vapi: or elevenlabs: target")


def run_variants(contracts_path: str, replay: Dict[str, Any], n: int, *,
                 seed: Optional[int] = None,
                 noise: Optional[Sequence[str]] = None) -> Dict[str, Any]:
    """Replay ``n`` caller-timing variants of every two-channel contract under
    ``contracts_path`` against ``replay["target"]`` (the dict
    ``hotato prove --replay-agent`` builds) and score each. Returns
    ``{"n", "held", "variants": [...], "skipped": [...]}`` with one row per
    (contract, variant), in a stable order."""
    from . import contract as _contract
    from .core import run_single
    from .signal_check import is_judged, refusal_reason

    if replay is None:
        raise ValueError("--variants needs --replay-agent TARGET: variants are "
                         "new callers, so the agent has to be run against them")
    plan_n = plan_variants(n, 0, noise)  # validates n and the scene names early
    check_noise_target(noise, replay["target"])
    rows: List[Dict[str, Any]] = []
    skipped: List[Dict[str, str]] = []
    for bdir in _contract.discover_bundles(contracts_path):
        _attest.require_known_rule(_contract._load_contract(bdir))  # before any paid call
    # A hosted target bills per call: say how many, refuse past the cap.
    if not replay.get("calls_reserved"):
        from .replay_hosted import check_call_budget
        check_call_budget(
            replay["target"],
            _contract.count_replayable(_contract.discover_bundles(contracts_path)) * n,
            replay.get("max_calls"),
            echo=lambda line: print(line, file=sys.stderr))
    for bdir in _contract.discover_bundles(contracts_path):
        c = _contract._load_contract(bdir)
        cid = str(c.get("id") or os.path.basename(bdir))
        if c["source"]["recording_type"] == "diarized-mono":
            skipped.append({"contract": cid, "reason": "diarized-mono has no separate caller channel"})
            continue
        audio = os.path.join(bdir, *_contract._safe_member_parts(c["bundle"]["paths"]["audio"]))
        src = _replay.read_caller_channel(audio)
        rate = src["sample_rate"]
        caller = _ch.from_pcm16(src["caller"])
        agent = src["agent"]
        onset = c["event"].get("onset_sec")
        vseed = _replay.default_seed(cid) if seed is None else int(seed)
        out_dir = os.path.join(replay["out_dir"], "variants", cid)
        os.makedirs(out_dir, exist_ok=True)
        for spec in plan_variants(n, vseed, noise):
            row: Dict[str, Any] = {"contract": cid, "id": spec["id"],
                                   "kind": spec["kind"],
                                   "expect": c["label"]["expected_behavior"]}
            if "scene" in spec:
                row["scene"] = spec["scene"]["scene"]
            try:
                built = build_variant(caller, rate, onset, spec)
            except ValueError as exc:
                row.update(held=False, scored=False, params=spec["params"],
                           signal_issue="variant could not be built",
                           why=[f"variant could not be built: {exc}"])
                rows.append(row)
                continue
            row["params"] = built["applied"]
            row["onset_sec"] = built["onset_sec"]
            row["caller_sha256"] = hashlib.sha256(built["pcm"]).hexdigest()
            vwav = os.path.join(out_dir, spec["id"] + ".input.wav")
            ag = (agent + b"\x00" * len(built["pcm"]))[:len(built["pcm"])]
            out_wav = os.path.join(out_dir, spec["id"] + ".wav")
            own_in, own_out = _replay.own_path(vwav), _replay.own_path(out_wav)
            try:
                _replay._write_stereo(own_in, built["pcm"], ag, rate)
                try:
                    receipt = _replay.replay_call(
                        own_in, replay["target"], out_wav=own_out,
                        contract_id=f"{cid}/{spec['id']}",
                        expect=c["label"]["expected_behavior"],
                        onset_sec=built["onset_sec"], seed=replay.get("seed"),
                        frame_ms=replay.get("frame_ms", _replay.DEFAULT_FRAME_MS),
                        pace=replay.get("pace", "lockstep"),
                        timeout=replay.get("timeout"),
                        ws_connector=replay.get("ws_connector"),
                        echo=built["echo"])
                except _replay.ReplayError as exc:
                    # Fixed words: this row goes into the proof, and the error can
                    # hold what the agent printed.
                    from .prove import _replay_issue
                    row.update(held=False, replay_failed=True,
                               why=[_replay_issue({"replay": {"error": str(exc)}})])
                    rows.append(row)
                    continue
                if built["echo"] and receipt.get("echo"):
                    # the delay can be raised to one frame; say what was used
                    row["params"]["noise_scene"]["delay_ms"] = receipt["echo"]["delay_ms"]
                pol = c["policy"]["pass_conditions"]
                env = run_single(
                    stereo=own_out, onset_sec=built["onset_sec"],
                    gate_verdict_eligibility=bool(replay.get("compare_signals")),
                    expect=c["label"]["expected_behavior"],
                    stack=c["source"].get("stack"),
                    max_talk_over_sec=pol.get("max_talk_over_sec"),
                    max_time_to_yield_sec=pol.get("max_time_to_yield_sec"),
                    short_pauses_yield=_attest.short_pauses_yield(c),
                    pause_tail_sec=_attest.pause_tail_sec(c))
            finally:
                try:
                    _replay.move_own(own_in, vwav)
                finally:
                    _replay.move_own(own_out, out_wav)
            ev = env["events"][0]
            v = ev.get("verdict") or {}
            if ev.get("scorable") is False or not is_judged(ev):
                # Not a failure: the recording could not be judged.
                row.update(held=False, scored=False, signal_issue=refusal_reason(ev),
                           why=[_short_unscorable(ev.get("not_scorable_reason") or
                                                 (ev.get("signal_check") or {}).get("message"))])
                rows.append(row)
                continue
            ok = bool(v.get("passed"))
            row["held"] = ok
            row["scored"] = True
            row["measurement"] = {k: _round(v.get(k)) for k in
                                  ("did_yield", "seconds_to_yield", "talk_over_sec")}
            row["why"] = [] if ok else _why(c, ev)
            rows.append(row)
    return {"n": n, "held": sum(1 for r in rows if r["held"]),
            "variants": rows, "skipped": skipped}


# --------------------------------------------------------------------------
# the pure summary the report reads
# --------------------------------------------------------------------------

def _is_scored(r: Dict[str, Any]) -> bool:
    return r.get("scored", True)


def summarize(result: Dict[str, Any]) -> Dict[str, Any]:
    """Pure: ``{"total", "scored", "held", "failed": [{contract, id, kind,
    why}], "not_scorable": [...same...], "headline"}`` from a
    :func:`run_variants` result (or a proof's variants lane). A variant the
    scorer could not judge is ``not_scorable``, never a failure."""
    rows = result["variants"]

    def pick(r):
        d = {"contract": r["contract"], "id": r["id"], "kind": r["kind"],
             "why": list(r["why"])}
        if r.get("scene"):
            d["scene"] = r["scene"]
        return d
    failed = [pick(r) for r in rows if _is_scored(r) and not r["held"]]
    unscored = [pick(r) for r in rows if not _is_scored(r)]
    scored = len(rows) - len(unscored)
    out = {"total": len(rows), "scored": scored, "held": scored - len(failed),
           "failed": failed, "not_scorable": unscored}
    out["headline"] = headline(out)
    return out


def _label(x: Dict[str, Any]) -> str:
    return x["kind"] + (f" + {x['scene']}" if x.get("scene") else "")


def headline(s: Dict[str, Any]) -> str:
    h = f"held on {s['held']} of {s['scored']} scored variants"
    ns = s.get("not_scorable") or []
    if ns:
        items = "; ".join(f"{x['id'].split('-', 1)[0]} {_label(x)}, {x['why'][0]}"
                          for x in ns)
        h += f" ({len(ns)} not scorable: {items})"
    return h


def render_lines(result: Dict[str, Any]) -> List[str]:
    """Text lines for the prove output: the headline, then each failure."""
    s = summarize(result)
    lines = [f"variants: {s['headline']}"]
    for f in s["failed"]:
        lines.append(f"  failed {f['contract']} {f['id']}"
                     + (f" ({f['scene']})" if f.get("scene") else "")
                     + f": {'; '.join(f['why'])}")
    for k in result.get("skipped", []):
        lines.append(f"  skipped {k['contract']}: {k['reason']}")
    return lines
