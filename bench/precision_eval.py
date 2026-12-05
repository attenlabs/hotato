#!/usr/bin/env python3
"""Before/after precision check for `hotato scan` on a 24-call dev set.

Dev set (not committed, WAVs are large): 12 scripted Vapi test calls and 12
piper-voiced generated calls with planted faults and planted good moments.
Ground truth committed beside this file:

  bench/precision/dev_truth.csv         verdict per baseline incident (judged
                                        from transcripts and timing, not by ear)
  bench/precision/generated_labels.json planted faults / good moments

Scoring of a run, per call:
  * a flag is TRUE when it lies within +-WINDOW_SEC of a baseline-TRUE incident
    (UNSURE counts as not true). A flag with no such neighbour, including a flag
    at a place nobody judged, counts as a FALSE alarm (conservative).
  * "per event": TRUE flags collapse by the baseline event they match; FALSE
    flags within CLUSTER_SEC of each other in one call collapse to one.
  * false alarms per minute on the 6 clean generated calls.
  * recall on the 6 planted faults, and the operator-noted problems on the real
    calls (PROBLEMS below; 2 more, clipped first words and an unregistered
    overlap on the greeting, are not timing events and are never found).

Usage:
  python bench/precision_eval.py --real DIR --generated DIR [--baseline-ref origin/main]

--baseline-ref runs the same walk on that git ref's source (git archive into a
temp dir, in a subprocess) so one command prints before and after.
"""
import argparse, csv, glob, json, os, subprocess, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
WINDOW_SEC = 2.0
CLUSTER_SEC = 1.5
# Operator-noted problems on the real calls: (call, [(t, ...)]) -- the true
# moment of each, in seconds, from the operator's notes and
# corpus/vapi-defaults/RESULTS.md (not from any scan output). A problem is
# found when a flag falls within +-PROBLEM_SLACK_SEC of a true moment.
PROBLEM_SLACK_SEC = 1.5
PROBLEMS = {
    "02 Stop ignored": ("02-one-word-stop", [47.60]),
    "03 agent stalled after mm-hm": ("03-backchannel-single", [26.93]),
    "04 over-yield to Right": ("04-backchannel-repeated", [20.57, 36.49]),
    "05 over-yield to Yeah": ("05-backchannel-then-real-interrupt", [17.64]),
    "07 dead air after correction": ("07-correction", [23.25]),
    "07 talk-on after No no": ("07-correction", [21.32]),
    "09 jump-in on a pause": ("09-long-mid-sentence-pause", [9.30]),
    "10 quiet interruption ignored": ("10-quiet-interruption", [13.18]),
}
PLANT_SLACK = 2.0


_OVERRIDES = {}


def _scan_kwargs():
    """ScanConfig overrides for an ablation (--set key=value); nothing by default."""
    if not _OVERRIDES:
        return {}
    from hotato.scan import ScanConfig
    return {"scan_cfg": ScanConfig(**_OVERRIDES)}


def scan_all(real_dir, gen_dir):
    from hotato.scan import scan_recording
    out = {}
    for p in sorted(glob.glob(os.path.join(real_dir, "*.wav"))):
        out[os.path.basename(p)[:-4]] = (p, 0, 1)
    for p in sorted(glob.glob(os.path.join(gen_dir, "g*.wav"))):
        out[os.path.basename(p)[:-4]] = (p, 0, 1)
    res = {}
    for name, (p, c, a) in out.items():
        s = scan_recording(p, caller_channel=c, agent_channel=a, **_scan_kwargs())
        res[name] = {"duration": s["duration_sec"],
                     "flags": [{"t": x["t_sec"], "kind": x["kind"]} for x in s["candidates"]]}
    return res


def child(args):
    sys.path.insert(0, args.src)
    for kv in args.set or []:
        k, v = kv.split("=")
        _OVERRIDES[k] = None if v == "None" else float(v)
    json.dump(scan_all(args.real, args.generated), sys.stdout)


def load_truth():
    rows = list(csv.DictReader(open(os.path.join(HERE, "precision", "dev_truth.csv"))))
    return rows, json.load(open(os.path.join(HERE, "precision", "generated_labels.json")))


def evaluate(res, rows, labels):
    true_by_call = {}
    for r in rows:
        if r["verdict"] == "TRUE":
            true_by_call.setdefault(r["call"], []).append((float(r["time_sec"]), r["event_id"]))
    gen = {l["call"]: l for l in labels}
    tot = {"flags": 0, "true": 0, "events": 0, "true_events": 0}
    clean_fa, clean_min, clean_fa_ev = 0, 0.0, 0
    per_call = {}
    for call, d in res.items():
        flags = sorted(d["flags"], key=lambda f: f["t"])
        trues, falses, ev_true = 0, [], set()
        for f in flags:
            m = [e for t, e in true_by_call.get(call, []) if abs(t - f["t"]) <= WINDOW_SEC]
            if m:
                trues += 1
                ev_true.add(m[0])
            else:
                falses.append(f["t"])
        clusters = 0
        last = None
        for t in falses:
            if last is None or t - last > CLUSTER_SEC:
                clusters += 1
            last = t
        tot["flags"] += len(flags)
        tot["true"] += trues
        tot["events"] += len(ev_true) + clusters
        tot["true_events"] += len(ev_true)
        per_call[call] = (len(flags), trues, len(falses), clusters)
        if call in gen and not gen[call]["planted"]:
            clean_fa += len(falses)
            clean_min += d["duration"] / 60.0
            clean_fa_ev += clusters
    planted = [(l["call"], p) for l in labels for p in l["planted"]]
    found = 0
    for call, p in planted:
        if any(abs(f["t"] - p["t"]) <= PLANT_SLACK + 1.0 for f in res.get(call, {"flags": []})["flags"]):
            found += 1
    pf = 0
    problem_hits = {}
    for name, (call, moments) in PROBLEMS.items():
        fl = res.get(call, {"flags": []})["flags"]
        # a problem with several moments is found only when EVERY moment is
        hit = all(any(abs(f["t"] - m) <= PROBLEM_SLACK_SEC for f in fl) for m in moments)
        problem_hits[name] = hit
        pf += hit
    return {
        "flags": tot["flags"], "true_flags": tot["true"],
        "precision_raw": tot["true"] / max(1, tot["flags"]),
        "events": tot["events"], "true_events": tot["true_events"],
        "precision_event": tot["true_events"] / max(1, tot["events"]),
        "clean_fa_per_min": clean_fa / max(1e-9, clean_min),
        "clean_fa_event_per_min": clean_fa_ev / max(1e-9, clean_min),
        "clean_minutes": clean_min,
        "planted_found": found, "planted_total": len(planted),
        "problems_found": pf, "problems_total": len(PROBLEMS) + 2,
        "per_call": per_call,
        "problem_hits": problem_hits,
    }


def show(tag, m):
    print(f"{tag:8} flags {m['flags']:3d} (true {m['true_flags']:2d})  "
          f"precision raw {m['precision_raw']*100:5.1f}%  "
          f"per event {m['precision_event']*100:5.1f}% ({m['true_events']}/{m['events']})  "
          f"false alarms/min clean {m['clean_fa_per_min']:.2f} "
          f"(per event {m['clean_fa_event_per_min']:.2f})  "
          f"planted {m['planted_found']}/{m['planted_total']}  "
          f"real-call problems {m['problems_found']}/{m['problems_total']}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--real", default=os.path.expanduser("~/Projects/hotato-recordings/data"))
    ap.add_argument("--generated", default=os.path.expanduser("~/Projects/hotato-parity/evidence/sanity/generated"))
    ap.add_argument("--baseline-ref", default=None, help="git ref to compare against, e.g. origin/main")
    ap.add_argument("--src", default=os.path.join(ROOT, "src"))
    ap.add_argument("--child", action="store_true")
    ap.add_argument("--set", action="append", help="ScanConfig override KEY=VALUE (ablation; after-run only)")
    ap.add_argument("--problems", action="store_true", help="print the per-problem table")
    ap.add_argument("--per-call", action="store_true")
    ap.add_argument("--list", action="store_true", help="list every remaining false flag")
    a = ap.parse_args()
    if a.child:
        return child(a)
    rows, labels = load_truth()
    runs = []
    if a.baseline_ref:
        with tempfile.TemporaryDirectory() as td:
            arc = subprocess.run(["git", "-C", ROOT, "archive", a.baseline_ref, "src"],
                                 check=True, capture_output=True).stdout
            subprocess.run(["tar", "-x", "-C", td], input=arc, check=True)
            out = subprocess.run([sys.executable, __file__, "--child", "--src", os.path.join(td, "src"),
                                  "--real", a.real, "--generated", a.generated],
                                 check=True, capture_output=True, text=True).stdout
        runs.append(("before", json.loads(out)))
    out = subprocess.run([sys.executable, __file__, "--child", "--src", a.src,
                          "--real", a.real, "--generated", a.generated]
                         + [x for kv in (a.set or []) for x in ("--set", kv)],
                         check=True, capture_output=True, text=True).stdout
    runs.append(("after", json.loads(out)))
    for tag, res in runs:
        m = evaluate(res, rows, labels)
        show(tag, m)
        if a.list:
            tb = {}
            for r in rows:
                if r["verdict"] == "TRUE":
                    tb.setdefault(r["call"], []).append(float(r["time_sec"]))
            for c, d in res.items():
                for f in d["flags"]:
                    if not any(abs(t - f["t"]) <= WINDOW_SEC for t in tb.get(c, [])):
                        print(f"   FALSE {c:32} {f['t']:8.2f} {f['kind']}")
        if a.problems:
            for name, hit in m["problem_hits"].items():
                print(f"   {tag:7} {'found' if hit else 'LOST ':5}  {name}")
        if a.per_call:
            for c, v in m["per_call"].items():
                print(f"   {c:36} flags {v[0]:2d} true {v[1]:2d} false {v[2]:2d} false-events {v[3]}")


if __name__ == "__main__":
    main()
