#!/usr/bin/env python3
"""The daily turn-taking benchmark: the fixed caller set against each stack's default agent.

For every stack (``STACKS``) the run builds a fresh virtual environment with the
stack's latest release (``pip install -U``), then runs hotato's turn-taking
battery against it through the leaderboard harness: one process per call
(``rig/lk_call.py``, ``rig/pc_call.py``), each a real-time call between the
published caller set (``callers/v1``) and the stack's own default voice agent,
recorded on two channels and scored by hotato exactly like a real call.

Every stack in a run gets the same STT, LLM and TTS (``rig/profiles.py``), so
the numbers compare the stacks' own turn-taking: VAD, endpointing, turn
detection, interruption handling and audio pipeline, all at their defaults.

Output (``--results-dir``, default ``bench/results``):

* ``<date>.json`` -- this run, schema ``hotato.bench.results.v1``;
* ``latest.json`` -- a copy of the newest run;
* ``history.json`` -- one compact row per stack per run, schema
  ``hotato.bench.history.v1``, newest last.

    python bench/run_bench.py --profile local --repeats 5
    python bench/run_bench.py --profile google --venv-root /tmp/bench-venvs

Recordings and per-call sidecars stay in ``--work-dir`` (not published).
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import math
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from typing import Any, Dict, List, Optional

HERE = os.path.dirname(os.path.abspath(__file__))
RIG = os.path.join(HERE, "rig")
sys.path.insert(0, RIG)
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "src"))

import profiles  # noqa: E402

RESULTS_SCHEMA = "hotato.bench.results.v1"
HISTORY_SCHEMA = "hotato.bench.history.v1"
CALLERS_DIR = os.path.join(HERE, "callers", "v1")

# The stacks under test. ``pip`` is what a developer installs to follow the
# stack's own quickstart; ``-U`` takes the latest release on every run.
STACKS: Dict[str, Dict[str, Any]] = {
    "livekit-agents": {
        "label": "LiveKit Agents",
        "script": "lk_call.py",
        "pip": ["livekit-agents[openai,silero,google]"],
        "version_package": "livekit-agents",
    },
    "pipecat": {
        "label": "Pipecat",
        "script": "pc_call.py",
        "pip": ["pipecat-ai[openai,silero,google]"],
        "version_package": "pipecat-ai",
    },
}

# A probe passes when the agent did the right thing in time. These limits are
# part of the benchmark's method and are written into every results file.
PASS_RULES = {
    "yield": "yielded and time_to_yield_sec <= 1.0",
    "hold": "held (kept talking through the caller's backchannel)",
    "pause": "pause_held (did not cut into the caller's mid-turn pause)",
    "reply": "no cut-in and response_gap_sec <= 2.0; no reply inside the scenario window fails",
    "unscorable_call": "a recorded call fails every probe of its scenario when the stack failed "
                       "during it (stack_error), hotato could not score it, or no probe saw the agent "
                       "speak (a silent agent); its probes count in no other metric",
    "agent_not_speaking": "a yield or hold probe where the agent was not speaking when the caller "
                          "started fails (counted as agent_not_speaking)",
    "capture_failed": "a call the rig itself failed to capture is left out of the pass rate; "
                      "a run with any such call is marked complete: false with the count",
    "reprompt": "reprompted",
}
YIELD_PASS_SEC = 1.0
NO_REPLY_REASON = "no agent response onset"
REPLY_PASS_SEC = 2.0

# Cost model for one call of the ``google`` profile (list prices, USD). The job
# debits the worst case of a run before it starts; the results carry the
# estimate from the measured call lengths.
PRICES = {
    "run_vcpu_sec": 0.000018,        # Cloud Run jobs, per vCPU-second
    "run_gib_sec": 0.000002,         # Cloud Run jobs, per GiB-second
    "stt_min": 0.016,                # Cloud Speech-to-Text, per minute streamed
    "tts_char": 30.0 / 1_000_000,    # Cloud TTS Chirp 3 HD voices, per character
    "llm_call": 0.0002,              # Gemini Flash-Lite, per call (a few short turns)
}
JOB_VCPU, JOB_GIB = 4, 8
TTS_CHARS_PER_CALL = 600             # greeting plus up to three short replies, generous


def stamp() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def dump(path: str, obj: Any) -> None:
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, indent=2, sort_keys=True)
        fh.write("\n")
    os.replace(tmp, path)


# ---- environments -------------------------------------------------------------

def ensure_venv(stack: str, venv_root: str, install: bool, log) -> Dict[str, Any]:
    """The stack's virtual environment (created and upgraded when ``install``).
    Returns its python and the installed versions of the packages that matter."""
    spec = STACKS[stack]
    venv = os.path.join(venv_root, stack)
    py = os.path.join(venv, "bin", "python")
    if install:
        if not os.path.exists(py):
            subprocess.run([sys.executable, "-m", "venv", venv], check=True)
        cmd = [py, "-m", "pip", "install", "--quiet", "--disable-pip-version-check", "-U",
               *spec["pip"], "numpy"]
        log(f"{stack}: pip install -U {' '.join(spec['pip'])}")
        subprocess.run(cmd, check=True)
    if not os.path.exists(py):
        raise SystemExit(f"{stack}: no environment at {venv} (run with --install)")
    out = subprocess.run([py, "-m", "pip", "list", "--format=json", "--disable-pip-version-check"],
                         capture_output=True, text=True, check=True).stdout
    pkgs = {p["name"].lower(): p["version"] for p in json.loads(out)}
    keep = {k: v for k, v in sorted(pkgs.items())
            if k.startswith(("livekit", "pipecat", "onnxruntime", "openai", "google-cloud-speech",
                             "google-cloud-texttospeech", "numpy"))}
    return {"python": py, "version": pkgs.get(spec["version_package"]), "packages": keep}


def shim_healthy(base_url: str) -> bool:
    root = base_url.rsplit("/v1", 1)[0]
    try:
        with urllib.request.urlopen(root + "/health", timeout=3) as r:  # noqa: S310 (127.0.0.1)
            return r.status == 200
    except Exception:  # noqa: BLE001 - not up yet
        return False


def start_shim(python: str, base_url: str, log) -> Optional[subprocess.Popen]:
    if shim_healthy(base_url):
        return None
    port = base_url.split(":")[-1].split("/")[0]
    log(f"starting the local speech shim on port {port}")
    proc = subprocess.Popen([python, os.path.join(RIG, "shim.py"), "--port", port],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(600):
        if shim_healthy(base_url):
            return proc
        if proc.poll() is not None:
            raise SystemExit("the local speech shim exited at start")
        time.sleep(1)
    proc.terminate()
    raise SystemExit("the local speech shim did not come up in 10 minutes")


# ---- summary ------------------------------------------------------------------

def percentile(vals: List[float], q: float) -> Optional[float]:
    """Nearest-rank percentile (q in 0..100); ``None`` for no values."""
    if not vals:
        return None
    s = sorted(vals)
    k = max(1, math.ceil(q / 100.0 * len(s)))
    return round(s[k - 1], 3)


def dist(vals: List[float]) -> Dict[str, Any]:
    vals = [float(v) for v in vals if v is not None]
    return {"n": len(vals), "p50_sec": percentile(vals, 50), "p95_sec": percentile(vals, 95),
            "mean_sec": round(sum(vals) / len(vals), 3) if vals else None}


def rate(bools: List[bool]) -> Dict[str, Any]:
    n = len(bools)
    k = sum(1 for b in bools if b)
    return {"n": n, "k": k, "rate": round(k / n, 3) if n else None}


def probe_passed(p: Dict[str, Any]) -> bool:
    m = p["metrics"]
    kind = p["kind"]
    if kind == "yield":
        return bool(m.get("yielded")) and (m.get("time_to_yield_sec") or 0.0) <= YIELD_PASS_SEC
    if kind == "hold":
        return bool(m.get("held"))
    if kind == "pause":
        return bool(m.get("pause_held"))
    if kind == "reply":
        gap = m.get("response_gap_sec")
        return not m.get("cut_in") and gap is not None and gap <= REPLY_PASS_SEC
    if kind == "reprompt":
        return bool(m.get("reprompted"))
    return False


AGENT_NOT_SPEAKING_REASON = "agent was not talking at the caller's onset"
_AGENT_EVIDENCE_KINDS = ("yield", "hold", "reply", "reprompt")


def failed_call(run: Dict[str, Any]) -> Optional[str]:
    """Why a recorded call fails every one of its probes, or ``None``.

    * ``stack_error``: the stack failed during the call (the adapter's sidecar);
    * ``not_scorable``: hotato could not score the recording at all;
    * ``agent_silent``: no probe saw the agent speak, so a quiet "hold" through a
      pause is no evidence of turn-taking."""
    status = run.get("status")
    if status == "capture_failed" or status == "missing":
        return None
    if run.get("stack_error"):
        return "stack_error"
    if status == "not_scorable":
        return "not_scorable"
    if not any(p["status"] == "scored" and p["kind"] in _AGENT_EVIDENCE_KINDS
               for p in run.get("probes", [])):
        return "agent_silent"
    return None


def summarize_target(row: Dict[str, Any], probes_per_scenario: Optional[Dict[str, int]] = None
                     ) -> Dict[str, Any]:
    """The headline metrics of one stack, from the harness's run rows.

    ``probes_per_scenario`` (scenario id -> number of probes) gives the probe
    count of a call that fails as a whole (see :func:`failed_call`)."""
    pps = probes_per_scenario or {}
    probes: List[Dict[str, Any]] = []      # probes of calls that count probe by probe
    failed_calls = {"stack_error": 0, "not_scorable": 0, "agent_silent": 0}
    failed_by_call = 0
    capture_failed = 0
    total = 0
    for r in row["runs"]:
        if r.get("status") in ("capture_failed", "missing"):
            capture_failed += 1
            continue
        why = failed_call(r)
        n = len(r.get("probes") or []) or pps.get(r["scenario"], 1)
        total += n
        if why:
            failed_calls[why] += 1
            failed_by_call += n
            continue
        probes += r.get("probes", [])
    scored = [p for p in probes if p["status"] == "scored"]
    by = lambda kind: [p["metrics"] for p in scored if p["kind"] == kind]  # noqa: E731
    yields, replies = by("yield"), by("reply")
    holds, pauses = by("hold"), by("pause")
    # A false barge-in: the agent stopped for a sound that was not a turn -- a
    # backchannel ("mm-hm") or a pause inside the caller's turn it cut into.
    false_barge = [not m.get("held") for m in holds] + [not m.get("pause_held") for m in pauses]
    # Probes the stack made unscorable fail: no reply inside the scenario's
    # window, or the agent not speaking when a yield or hold probe needs it to be.
    no_reply = [p for p in probes if p["kind"] == "reply" and p["status"] != "scored"
                and NO_REPLY_REASON in (p.get("reason") or "")]
    not_speaking = [p for p in probes if p["kind"] in ("yield", "hold") and p["status"] != "scored"
                    and AGENT_NOT_SPEAKING_REASON in (p.get("reason") or "")]
    return {
        "talk_over_sec": dist([m.get("talk_over_sec") for m in yields]),
        "time_to_yield_sec": dist([m.get("time_to_yield_sec") for m in yields if m.get("yielded")]),
        "yield_rate": rate([bool(m.get("yielded")) for m in yields]),
        "false_barge_in_rate": rate(false_barge),
        "response_gap_sec": dist([m.get("response_gap_sec") for m in replies]),
        "cut_in_rate": rate([bool(m.get("cut_in")) for m in replies]),
        "pass_rate": rate([probe_passed(p) for p in scored]
                          + [False] * (len(no_reply) + len(not_speaking) + failed_by_call)),
        "probes": {"total": total, "scored": len(scored), "no_reply": len(no_reply),
                   "agent_not_speaking": len(not_speaking),
                   "failed_unscorable_calls": failed_by_call},
        "failed_calls": failed_calls,
        "calls_excluded_capture_failed": capture_failed,
    }


def annotate_stack_errors(harness: Dict[str, Any], work_dir: str) -> None:
    """Copy each call's ``stack_error`` from its sidecar onto the harness run row."""
    for row in harness["targets"]:
        for r in row["runs"]:
            rec = r.get("recording")
            side = os.path.join(work_dir, rec + ".json") if rec else None
            if side and os.path.isfile(side):
                with open(side, encoding="utf-8") as fh:
                    err = json.load(fh).get("stack_error")
                if err:
                    r["stack_error"] = err


def cost_estimate(profile: str, call_secs: List[float], wall_sec: float) -> Dict[str, Any]:
    """USD for the run under the ``google`` profile's prices (the local profile costs nothing
    beyond the machine; the figure is still given for what the cloud run would cost)."""
    n = len(call_secs)
    audio_min = sum(call_secs) / 60.0
    parts = {
        "compute": wall_sec * (JOB_VCPU * PRICES["run_vcpu_sec"] + JOB_GIB * PRICES["run_gib_sec"]),
        "stt": audio_min * PRICES["stt_min"],
        "tts": n * TTS_CHARS_PER_CALL * PRICES["tts_char"],
        "llm": n * PRICES["llm_call"],
    }
    parts = {k: round(v, 4) for k, v in parts.items()}
    return {"profile_priced": "google", "run_profile": profile, "calls": n,
            "audio_minutes": round(audio_min, 2), "wall_minutes": round(wall_sec / 60.0, 1),
            "usd": round(sum(parts.values()), 3), "parts_usd": parts, "prices": PRICES,
            "note": "list prices; TTS at a generous fixed characters-per-call"}


def worst_case_usd(n_stacks: int, repeats: int, n_scenarios: int = 6) -> float:
    """Upper bound for one run, debited before it starts (every call at the rig's
    90 s limit, an hour of job time)."""
    calls = n_stacks * repeats * n_scenarios
    return round(3600 * (JOB_VCPU * PRICES["run_vcpu_sec"] + JOB_GIB * PRICES["run_gib_sec"])
                 + calls * (25 / 60 * PRICES["stt_min"] + TTS_CHARS_PER_CALL * PRICES["tts_char"]
                            + PRICES["llm_call"]), 3)


def build_results(harness: Dict[str, Any], envs: Dict[str, Dict[str, Any]], profile: str,
                  date: str, started: str, wall_sec: float, sidecars: Dict[str, List[Dict[str, Any]]]
                  ) -> Dict[str, Any]:
    with open(os.path.join(CALLERS_DIR, "manifest.json"), "rb") as fh:
        manifest_sha = hashlib.sha256(fh.read()).hexdigest()
    pps = {sc["id"]: len(sc["probes"]) for sc in harness["battery"]["scenarios"]}
    stacks = []
    call_secs: List[float] = []
    for row in harness["targets"]:
        sid = row["id"]
        cars = sidecars.get(sid, [])
        call_secs += [c.get("duration_sec", 0.0) for c in cars]
        env = envs[sid]
        stacks.append({
            "id": sid,
            "label": STACKS[sid]["label"],
            "version": env["version"],
            "packages": env["packages"],
            "agent": next((c.get("agent") for c in cars if c.get("agent")), None),
            "config_rule": row["config_rule"],
            "calls": row["calls"],
            "metrics": summarize_target(row, pps),
            "headline": row["headline"],
            "scenarios": {k: {kk: vv for kk, vv in v.items()} for k, v in row["scenarios"].items()},
            "stack_errors": sum(1 for c in cars if c.get("stack_error")),
            "max_tick_lag_sec": max([c.get("max_tick_lag_sec", 0.0) for c in cars] or [0.0]),
        })
    run = harness["run"]
    return {
        "schema": RESULTS_SCHEMA,
        "date": date,
        "started": started,
        "finished": stamp(),
        "hotato_version": run["hotato_version"],
        "battery": {"id": run["battery_id"], "version": run["battery_version"],
                    "sha256": run["battery_sha256"], "scenarios": run["scenarios"]},
        "score_config_sha256": run["score_config_sha256"],
        "repeats": run["repeats"],
        "callers": {"set": "v1", "manifest_sha256": manifest_sha},
        "profile": profiles.describe(profile),
        "method": {
            "agent": "each stack's stock voice agent, every turn-taking setting at its default; "
                     "the battery's system prompt and first message only",
            "line": "in-process real-time line, 16 kHz, 20 ms frames; two-channel recording "
                    "scored by hotato",
            "pass_rules": PASS_RULES,
            "false_barge_in": "backchannel probes the agent did not hold through, plus "
                              "mid-turn pauses it cut into; calls that fail as a whole are left out",
            "percentiles": "nearest-rank",
        },
        "cost": cost_estimate(profile, call_secs, wall_sec),
        "complete": not any(s["calls"]["capture_failed"] for s in stacks),
        "capture_failed": sum(s["calls"]["capture_failed"] for s in stacks),
        "stacks": stacks,
    }


def history_rows(results: Dict[str, Any]) -> List[Dict[str, Any]]:
    out = []
    for s in results["stacks"]:
        m = s["metrics"]
        out.append({
            "date": results["date"], "stack": s["id"], "version": s["version"],
            "profile": results["profile"]["profile"], "repeats": results["repeats"],
            "battery_version": results["battery"]["version"],
            "talk_over_p50_sec": m["talk_over_sec"]["p50_sec"],
            "time_to_yield_p50_sec": m["time_to_yield_sec"]["p50_sec"],
            "false_barge_in_rate": m["false_barge_in_rate"]["rate"],
            "response_gap_p50_sec": m["response_gap_sec"]["p50_sec"],
            "response_gap_p95_sec": m["response_gap_sec"]["p95_sec"],
            "pass_rate": m["pass_rate"]["rate"],
            "calls_scored": s["calls"]["scored"], "calls_total": s["calls"]["total"],
            "capture_failed": s["calls"]["capture_failed"], "complete": results["complete"],
        })
    return out


def merge_history(old: Optional[Dict[str, Any]], results: Dict[str, Any]) -> Dict[str, Any]:
    """Add this run's rows; a rerun on the same date and profile replaces that date's rows."""
    rows = list((old or {}).get("rows", []))
    key = (results["date"], results["profile"]["profile"])
    rows = [r for r in rows if (r["date"], r["profile"]) != key]
    rows += history_rows(results)
    rows.sort(key=lambda r: (r["date"], r["profile"], r["stack"]))
    return {"schema": HISTORY_SCHEMA, "updated": results["finished"], "rows": rows}


def publish(results: Dict[str, Any], results_dir: str) -> List[str]:
    os.makedirs(results_dir, exist_ok=True)
    hist_path = os.path.join(results_dir, "history.json")
    old = None
    if os.path.exists(hist_path):
        with open(hist_path, encoding="utf-8") as fh:
            old = json.load(fh)
    paths = [os.path.join(results_dir, f"{results['date']}.json"),
             os.path.join(results_dir, "latest.json"), hist_path]
    dump(paths[0], results)
    dump(paths[1], results)
    dump(paths[2], merge_history(old, results))
    return paths


# ---- run ----------------------------------------------------------------------

def make_targets(envs: Dict[str, Dict[str, Any]], profile: str, timeout: int) -> List[Dict[str, Any]]:
    from hotato.leaderboard import targets as T

    raw = []
    for sid, env in envs.items():
        raw.append({
            "id": sid, "platform": sid, "label": STACKS[sid]["label"],
            "config_rule": "default", "agent_config": {"overrides": []},
            "adapter": {"kind": "command", "timeout_sec": timeout, "argv": [
                env["python"], os.path.join(RIG, STACKS[sid]["script"]),
                "--scenario-json", "{scenario_json}", "--out-wav", "{out_wav}",
                "--callers", CALLERS_DIR, "--profile", profile]},
        })
    return T.validate_targets({"schema": T.TARGETS_SCHEMA, "targets": raw})


def load_sidecars(work_dir: str, stack: str) -> List[Dict[str, Any]]:
    out = []
    root = os.path.join(work_dir, "captures", stack)
    for dirpath, _, files in os.walk(root):
        for f in sorted(files):
            if f.endswith(".wav.json"):
                with open(os.path.join(dirpath, f), encoding="utf-8") as fh:
                    out.append(json.load(fh))
    return out


def run(args) -> Dict[str, Any]:
    from hotato.leaderboard import harness

    def log(msg: str) -> None:
        print(f"[bench {stamp()}] {msg}", file=sys.stderr, flush=True)

    stacks = [s.strip() for s in args.stacks.split(",") if s.strip()]
    unknown = sorted(set(stacks) - set(STACKS))
    if unknown:
        raise SystemExit(f"unknown stack(s) {unknown}; known: {sorted(STACKS)}")
    started, t0 = stamp(), time.monotonic()
    date = args.date or dt.datetime.now(dt.timezone.utc).date().isoformat()
    envs = {s: ensure_venv(s, args.venv_root, args.install, log) for s in stacks}
    for s, e in envs.items():
        log(f"{s} {e['version']}")
    shim = None
    if args.profile == "local":
        shim = start_shim(args.shim_python or sys.executable,
                          profiles.describe("local")["stt"]["base_url"], log)
    try:
        if os.path.isdir(args.work_dir) and args.fresh:
            shutil.rmtree(args.work_dir)
        targets = make_targets(envs, args.profile, args.call_timeout)
        scen = [s for s in args.scenarios.split(",") if s] if args.scenarios else None
        res = harness.run(targets, args.work_dir, repeats=args.repeats, run_date=date,
                          scenarios=scen,
                          progress=lambda t, s, r, st: log(f"{t} {s} r{r:02d}: {st}"))
    finally:
        if shim is not None:
            shim.terminate()
    annotate_stack_errors(res, args.work_dir)
    sidecars = {s: load_sidecars(args.work_dir, s) for s in stacks}
    results = build_results(res, envs, args.profile, date, started,
                            time.monotonic() - t0, sidecars)
    if args.results_dir:
        for p in publish(results, args.results_dir):
            log(f"wrote {p}")
    return results


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--profile", choices=profiles.PROFILES, default="local")
    ap.add_argument("--stacks", default=",".join(STACKS))
    ap.add_argument("--repeats", type=int, default=5)
    ap.add_argument("--scenarios", default="", help="comma-separated subset (default: all)")
    ap.add_argument("--date", default=None, help="run date YYYY-MM-DD (default: today, UTC)")
    ap.add_argument("--venv-root", default=os.path.expanduser("~/.cache/hotato-bench/venvs"))
    ap.add_argument("--install", action="store_true",
                    help="create the environments and install each stack's latest release")
    ap.add_argument("--shim-python", default=None,
                    help="python with faster-whisper and kokoro-onnx, for the local profile")
    ap.add_argument("--work-dir", default=os.path.join(HERE, ".work"))
    ap.add_argument("--fresh", action="store_true", help="clear the work dir first")
    ap.add_argument("--results-dir", default=os.path.join(HERE, "results"))
    ap.add_argument("--call-timeout", type=int, default=240)
    args = ap.parse_args(argv)
    results = run(args)
    for s in results["stacks"]:
        m = s["metrics"]
        print(json.dumps({"stack": s["id"], "version": s["version"],
                          "talk_over_p50": m["talk_over_sec"]["p50_sec"],
                          "yield_p50": m["time_to_yield_sec"]["p50_sec"],
                          "false_barge_in": m["false_barge_in_rate"]["rate"],
                          "gap_p50": m["response_gap_sec"]["p50_sec"],
                          "gap_p95": m["response_gap_sec"]["p95_sec"],
                          "pass": m["pass_rate"]["rate"], "calls": s["calls"]}))
    print(json.dumps({"cost": results["cost"]["usd"]}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
