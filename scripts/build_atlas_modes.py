#!/usr/bin/env python3
"""Generate src/hotato/data/atlas_modes.json from the Atlas feed.

The Atlas (https://hotato.dev/atlas/) is the public catalogue of voice-agent
failure modes. hotato prints an Atlas id next to a finding the way a scanner
prints a CVE id. The mapping below is curated and deliberately small: only a
finding kind with a clear one-to-one match to a mode is listed. The feed
supplies the id, name and URL; the snapshot ships as package data so nothing
is fetched at runtime.

Usage:
    python3 scripts/build_atlas_modes.py                    # fetch the feed
    python3 scripts/build_atlas_modes.py --feed feed.json   # from a local copy
"""
import argparse
import json
import os
import sys
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FEED_URL = "https://hotato.dev/atlas/feed.json"
OUT = os.path.join(ROOT, "src", "hotato", "data", "atlas_modes.json")

# autopsy incident kind_key -> Atlas id. One-to-one only.
#   talk-over     the agent starts speaking while the caller holds the floor
#   dead-air      silence after the caller finishes, 5 s or more
#   latency-spike the same silence between 2 and 5 s (the mode names the silence)
# Not mapped: barge-in (no mode for "agent kept talking over a caller" that is
# not tied to a specific stack race), echo-suspected (a caveat, not a failure).
KIND_TO_ATLAS = {
    "talk-over": "VFA-2026-0004",
    "dead-air": "VFA-2026-0006",
    "latency-spike": "VFA-2026-0006",
}


def build(feed):
    by_id = {e["atlas_id"]: e for e in feed["entries"]}
    modes = {}
    for aid in sorted(set(KIND_TO_ATLAS.values())):
        e = by_id[aid]
        modes[aid] = {"id": aid, "name": e["pattern_class"], "url": e["url"]}
    return {
        "source": FEED_URL,
        "data_as_of": feed["data_as_of"],
        "kinds": dict(sorted(KIND_TO_ATLAS.items())),
        "modes": modes,
    }


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--feed", help="a local copy of feed.json (default: fetch)")
    ap.add_argument("--check", action="store_true", help="exit 1 if the snapshot ids drift from the feed")
    a = ap.parse_args(argv)
    if a.feed:
        feed = json.load(open(a.feed, encoding="utf-8"))
    else:
        with urllib.request.urlopen(FEED_URL, timeout=30) as r:
            feed = json.load(r)
    snap = build(feed)
    text = json.dumps(snap, indent=2, sort_keys=True) + "\n"
    if a.check:
        return 0 if open(OUT, encoding="utf-8").read() == text else 1
    with open(OUT, "w", encoding="utf-8") as fh:
        fh.write(text)
    print(f"wrote {OUT}: {len(snap['modes'])} modes, {len(snap['kinds'])} kinds")
    return 0


if __name__ == "__main__":
    sys.exit(main())
