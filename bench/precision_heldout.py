#!/usr/bin/env python3
"""Held-out check of `hotato scan` precision on the TurnFault-2ch labelled calls.

The 24 calls in bench/precision_eval.py are the DEV set: thresholds were chosen
there. This script scores the same walk on calls it was never tuned on: the
synthetic clean (180) and stress (120) sets of the turn-faults benchmark (branch
turn-bench-2026-12-05, bench/turn-faults). The benchmark is read, never written:
only its labels.json and audio are opened.

  python bench/precision_heldout.py [--data DIR] [--baseline-ref origin/main] [--set KEY=VALUE]

DIR holds audio/ and labels.json (default ~/.cache/hotato/turn-bench/data/synth,
the directory `make -C bench/turn-faults turn-bench` builds).

Scoring, per call set (flags = every candidate `hotato scan` lists):
  * a flag is TRUE when within +-WINDOW_SEC of a planted fault; any other flag is
    a FALSE alarm. (Same rule as precision_eval.py.)
  * per event: planted faults with at least one TRUE flag, against FALSE alarms
    clustered within CLUSTER_SEC in one call.
  * false alarms per clean minute: flags on calls with no planted fault, over
    their minutes (raw flags and clusters).
  * validation / test: calls split by even / odd number (--part). Anything chosen
    from looking at these calls was chosen on the validation half; the test half
    is reported once, at the end.
  * recall per fault type: the benchmark's own onset tolerances, with each fault
    type matched to the scan kinds that report it.
"""
import argparse, glob, json, os, subprocess, sys, tempfile
from multiprocessing import Pool

WINDOW_SEC = 2.0
CLUSTER_SEC = 1.5
TOL = {"talk_over": 0.25, "missed_barge_in": 0.25, "dead_air": 0.5, "unanswered": 0.5}
KINDS = {"talk_over": ("agent_start_during_caller",),
         "missed_barge_in": ("overlap_while_agent_talking",),
         "dead_air": ("long_response_gap", "agent_stop_no_caller"),
         "unanswered": ("long_response_gap", "agent_stop_no_caller")}
_OVERRIDES = {}
_MIN_GAP = [None]


def _scan_one(path):
    from hotato.scan import scan_recording
    kw = {}
    if _OVERRIDES:
        from hotato.scan import ScanConfig
        kw = {"scan_cfg": ScanConfig(**_OVERRIDES)}
    if _MIN_GAP[0] is not None:
        kw["min_gap_sec"] = _MIN_GAP[0]
    s = scan_recording(path, caller_channel=0, agent_channel=1, **kw)
    return [{"t": c["t_sec"], "kind": c["kind"]} for c in s["candidates"]]


def child(a):
    sys.path.insert(0, a.src)
    _MIN_GAP[0] = a.min_gap
    for kv in a.set or []:
        k, v = kv.split("=")
        _OVERRIDES[k] = None if v == "None" else float(v)
    labels = json.load(open(os.path.join(a.data, "labels.json")))
    paths = [os.path.join(a.data, "audio", cid + ".wav") for cid in sorted(labels)]
    with Pool(min(3, a.jobs)) as pool:
        flags = pool.map(_scan_one, paths, chunksize=4)
    json.dump({cid: f for cid, f in zip(sorted(labels), flags)}, sys.stdout)


def _part(cid, part):
    """validation = even call numbers, test = odd. Design decisions were read off
    the validation calls only; the test calls are scored once, at the end."""
    if part == "all":
        return True
    even = int(cid.rsplit("-", 1)[-1]) % 2 == 0
    return even if part == "validation" else not even


def evaluate(flags, labels, prefix, part="all"):
    ids = [c for c in sorted(labels) if c.startswith(prefix) and _part(c, part)]
    nflags = ntrue = events_true = fa_clusters = 0
    n_faults = 0
    clean_min = clean_fa = clean_fa_cl = 0.0
    by_type = {t: [0, 0] for t in TOL}
    by_dist = {}
    for cid in ids:
        lab, fl = labels[cid], sorted(flags[cid], key=lambda f: f["t"])
        faults = lab["faults"]
        n_faults += len(faults)
        falses = []
        for f in fl:
            if any(abs(g["t"] - f["t"]) <= WINDOW_SEC for g in faults):
                ntrue += 1
            else:
                falses.append(f)
        nflags += len(fl)
        events_true += sum(1 for g in faults
                           if any(abs(g["t"] - f["t"]) <= WINDOW_SEC for f in fl))
        cl, last = 0, None
        for f in falses:
            if last is None or f["t"] - last > CLUSTER_SEC:
                cl += 1
            last = f["t"]
        fa_clusters += cl
        for g in faults:
            by_type[g["type"]][1] += 1
            if any(f["kind"] in KINDS[g["type"]] and abs(f["t"] - g["t"]) <= TOL[g["type"]] for f in fl):
                by_type[g["type"]][0] += 1
        if not faults:
            clean_min += lab["duration"] / 60.0
            clean_fa += len(fl)
            clean_fa_cl += cl
            for f in fl:
                near = [(abs(d["t"] - f["t"]), d["type"]) for d in lab.get("distractors", [])
                        if abs(d["t"] - f["t"]) <= 2.5]
                k = min(near)[1] if near else "none nearby"
                by_dist[k] = by_dist.get(k, 0) + 1
    return {"calls": len(ids), "flags": nflags, "true_flags": ntrue,
            "faults": n_faults, "faults_found": events_true, "false_clusters": fa_clusters,
            "precision_event": events_true / max(1, events_true + fa_clusters),
            "precision_raw": ntrue / max(1, nflags),
            "clean_minutes": clean_min, "clean_flags": clean_fa,
            "fa_per_clean_min": clean_fa / max(1e-9, clean_min),
            "fa_clusters_per_clean_min": clean_fa_cl / max(1e-9, clean_min),
            "recall_by_type": {t: f"{v[0]}/{v[1]}" for t, v in by_type.items()},
            "clean_false_alarms_by_nearest_distractor": by_dist}


def show(tag, name, m):
    print(f"{tag:7} {name:6} flags {m['flags']:4d}  precision per event {m['precision_event']*100:5.1f}% "
          f"({m['faults_found']}/{m['faults_found']+m['false_clusters']})  raw {m['precision_raw']*100:5.1f}%  "
          f"false alarms/clean min {m['fa_per_clean_min']:.2f} (clusters {m['fa_clusters_per_clean_min']:.2f}, "
          f"{m['clean_minutes']:.1f} min)  recall " +
          " ".join(f"{t}:{v}" for t, v in m["recall_by_type"].items()))
    if m["clean_false_alarms_by_nearest_distractor"]:
        print("        clean-call false alarms by nearest distractor:",
              m["clean_false_alarms_by_nearest_distractor"])


def run_child(src, a):
    cmd = [sys.executable, __file__, "--child", "--src", src, "--data", a.data, "--jobs", str(a.jobs)]
    for kv in a.set or []:
        cmd += ["--set", kv]
    if a.min_gap is not None:
        cmd += ["--min-gap", str(a.min_gap)]
    return json.loads(subprocess.run(cmd, check=True, capture_output=True, text=True).stdout)


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    root = os.path.dirname(here)
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default=os.path.expanduser("~/.cache/hotato/turn-bench/data/synth"))
    ap.add_argument("--baseline-ref", default=None)
    ap.add_argument("--src", default=os.path.join(root, "src"))
    ap.add_argument("--set", action="append", help="ScanConfig override KEY=VALUE (after-run only)")
    ap.add_argument("--jobs", type=int, default=3, help="worker processes (at most 3)")
    ap.add_argument("--part", choices=("all", "validation", "test"), default="all")
    ap.add_argument("--min-gap", type=float, default=None,
                    help="scan --min-gap in seconds (default: the scan default, 2.0)")
    ap.add_argument("--child", action="store_true")
    a = ap.parse_args()
    if a.child:
        return child(a)
    labels = json.load(open(os.path.join(a.data, "labels.json")))
    runs = []
    if a.baseline_ref:
        with tempfile.TemporaryDirectory() as td:
            arc = subprocess.run(["git", "-C", root, "archive", a.baseline_ref, "src"],
                                 check=True, capture_output=True).stdout
            subprocess.run(["tar", "-x", "-C", td], input=arc, check=True)
            b, a_set = a.set, a.set
            a.set = None
            runs.append(("before", run_child(os.path.join(td, "src"), a)))
            a.set = a_set
    runs.append(("after", run_child(a.src, a)))
    for tag, flags in runs:
        for name, prefix in (("clean", "syn-"), ("stress", "str-"), ("all", "")):
            show(tag, name, evaluate(flags, labels, prefix, a.part))


if __name__ == "__main__":
    main()
