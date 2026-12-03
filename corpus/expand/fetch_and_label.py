#!/usr/bin/env python3
"""Grow the labelled timing corpus from public meeting corpora, outside git.

corpus/real/ holds 13 hand-curated AMI Meeting Corpus clips that are committed
to the repo. This script builds MORE clips of the same kind, on the machine
that runs it, without committing any audio:

  1. Fetch the AMI manual annotations zip and the individual headset WAVs of a
     configurable meeting list into a cache OUTSIDE the repo
     (default ``$XDG_CACHE_HOME/hotato/corpus/ami`` or ``~/.cache/hotato/corpus/ami``).
  2. Mine events from the AMI manual word alignments with the SAME logic
     corpus/real/build_real.py uses (``scan_meeting``): floor-takes become
     ``should_yield`` labels, backchannels become ``should_not_yield`` labels.
  3. Cut 9 s two-channel clips (ch0 = caller, ch1 = agent) and write labels in
     the same shape as corpus/real/scenarios/*.json, so
     ``python -m hotato.benchmark --scenarios <out>/scenarios --audio <out>/audio``
     reads them unchanged.

Every label says what it is: ``"label_source": "ami-word-alignments, auto-mined"``
and ``"review": "unreviewed"``. The 13 corpus/real clips were curated by hand;
these are not, until a person reviews them.

Source integrity. AMI publishes no checksums. Files build_real.py pins are
checked against its pins. Any other source is trust-on-first-use: its sha256 is
recorded in corpus/expand/sources.lock.json when you pass ``--update-lock``, and
from then on a download or cached copy that does not match the lock is refused
(exit 1). ``--verify`` re-hashes the cache against every pin and lock entry.

Usage:
  python3 corpus/expand/fetch_and_label.py --dry-run
  python3 corpus/expand/fetch_and_label.py                    # default meetings
  python3 corpus/expand/fetch_and_label.py --meetings ES2003a IS1001a --max-per-meeting 10
  python3 corpus/expand/fetch_and_label.py --update-lock      # record new source hashes
  python3 corpus/expand/fetch_and_label.py --verify           # re-hash the cache
  python3 corpus/expand/fetch_and_label.py --benchmark        # build, then run the harness

Stdlib only. Network is used only to download the AMI files named above.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))  # corpus/expand
REPO = os.path.dirname(os.path.dirname(HERE))
BUILD_REAL_PATH = os.path.join(REPO, "corpus", "real", "build_real.py")
LOCK_PATH = os.path.join(HERE, "sources.lock.json")
DEFAULT_OUT = os.path.join(HERE, "build")
BUILDER = "corpus/expand/fetch_and_label.py"

LABEL_SOURCE = "ami-word-alignments, auto-mined"
REVIEW_STATE = "unreviewed"

# Meetings across the four AMI series (ES/IS/TS scenario meetings, EN
# non-scenario). None of them is used by corpus/real (ES2002a, EN2002b), so the
# expanded set never duplicates a curated clip. A HEAD check on 3 Dec 2026
# answered 200 for every headset of ES2003a, IS1001a and TS3003a, and for
# Headset-0..2 of ES2002b, IS1003b and TS3005b (Headset-3 answered 503); for
# EN2002a only Headset-0..1 answered. A headset that cannot be fetched only
# drops the events that need it.
DEFAULT_MEETINGS = [
    "ES2002b", "ES2003a", "IS1001a", "IS1003b",
    "TS3003a", "TS3005b", "EN2002a",
]
DEFAULT_MAX_PER_MEETING = 20

USER_AGENT = "hotato-corpus-expand"
RETRY_WAITS_SEC = (5, 15, 30, 60)

# What --dataset icsi needs before it can be wired honestly. Checked read-only
# on 3 Dec 2026 against groups.inf.ed.ac.uk/ami/icsi/ and its listings.
ICSI_NOT_WIRED = (
    "not yet wired: --dataset icsi needs (1) a decoder for the per-speaker "
    "close-talk signals, which Edinburgh serves as NIST SPHERE files with "
    "'embedded-shorten-v2.00' sample coding (ICSIsignals/SPH/<meeting>/chanN.sph), "
    "which the Python stdlib cannot read; (2) the speaker-to-channel map from "
    "ICSI's NXT metadata; and (3) a check that the word timings inside "
    "ICSICorpusAnnotations/ICSI_core_NXT.zip are word alignments and not "
    "segment-interpolated times, before any onset is labelled from them. "
    "The ICSI corpus is CC BY 4.0; the AMI path (--dataset ami) is wired."
)



def _shown(path):
    """A path for a message: relative to the working folder when it can be (on
    Windows a path on another drive has no relative form), else as given."""
    try:
        return os.path.relpath(path)
    except ValueError:
        return str(path)

class SourceMismatch(Exception):
    """A source file's sha256 does not match its pin or lock entry."""


class FetchFailed(Exception):
    """A source could not be downloaded (HTTP error, network down)."""


# --- build_real reuse ---------------------------------------------------------

def load_build_real():
    """A fresh instance of corpus/real/build_real.py as a module.

    Fresh per call so that rebinding its cache globals (see ``bind_cache``)
    never leaks into another caller of the same file.
    """
    spec = importlib.util.spec_from_file_location(
        "hotato_corpus_build_real_expand", BUILD_REAL_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def bind_cache(br, cache: str) -> None:
    """Point build_real's module globals at ``cache`` and make its headset
    lookup offline: every headset must already be fetched (and checked) by
    this script, so build_real never downloads anything on our behalf."""
    br.CACHE = cache
    br.ANNOT_ZIP = os.path.join(cache, os.path.basename(br.ANNOT_ZIP))

    def _offline_headset(meeting: str, ch: int) -> str:
        path = br._headset_path(meeting, ch)
        if not os.path.exists(path):
            raise FetchFailed(f"{os.path.basename(path)} is not in the cache")
        return path

    br._ensure_headset = _offline_headset


def default_cache() -> str:
    base = os.environ.get("XDG_CACHE_HOME") or os.path.join(
        os.path.expanduser("~"), ".cache")
    return os.path.join(base, "hotato", "corpus", "ami")


# --- lock + fetch -------------------------------------------------------------

def read_lock(path: str) -> dict:
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    return dict(data.get("sources", {}))


def write_lock(path: str, sources: dict) -> None:
    doc = {
        "about": (
            "sha256 of AMI source files not pinned in corpus/real/build_real.py, "
            "recorded trust-on-first-use by fetch_and_label.py --update-lock. "
            "A later download or cached copy that differs is refused."
        ),
        "sources": {k: sources[k] for k in sorted(sources)},
    }
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=2)
        fh.write("\n")
    os.replace(tmp, path)


class Fetcher:
    """Lock-aware downloader. ``pins`` (build_real) outrank the lock file."""

    def __init__(self, cache: str, pins: dict, lock_path: str = LOCK_PATH,
                 update_lock: bool = False):
        self.cache = cache
        self.pins = dict(pins)
        self.lock_path = lock_path
        self.lock = read_lock(lock_path)
        self.update_lock = update_lock
        self.records: dict = {}   # name -> manifest source record
        self.new_lock: dict = {}  # name -> lock entry added this run

    def expected(self, name: str):
        if name in self.pins:
            return self.pins[name], "build_real"
        if name in self.lock:
            return self.lock[name]["sha256"], "lock"
        return None, None

    def _check(self, name: str, got: str) -> str:
        want, by = self.expected(name)
        if want is not None and got != want:
            raise SourceMismatch(
                f"sha256 mismatch for {name} (pinned by {by})\n"
                f"  expected {want}\n  got      {got}\n"
                "The upstream or cached file changed; re-check the source by hand "
                "before building from it. Nothing was overwritten.")
        return by or "none"

    def fetch(self, name: str, url: str) -> str:
        dest = os.path.join(self.cache, name)
        if os.path.exists(dest):
            got = _sha256(dest)
            by = self._check(name, got)
        else:
            os.makedirs(self.cache, exist_ok=True)
            tmp = dest + ".part"
            print(f"downloading {url}", file=sys.stderr)
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            for attempt, wait in enumerate(RETRY_WAITS_SEC + (None,)):
                try:
                    with urllib.request.urlopen(req, timeout=120) as resp, \
                            open(tmp, "wb") as out:
                        shutil.copyfileobj(resp, out)
                    break
                except (urllib.error.URLError, OSError) as exc:
                    if os.path.exists(tmp):
                        os.remove(tmp)
                    # the Edinburgh mirror answers 503 intermittently; retry
                    # server errors and dropped connections, not 404s
                    transient = not isinstance(exc, urllib.error.HTTPError) \
                        or exc.code >= 500
                    if wait is None or not transient:
                        raise FetchFailed(f"{url}: {exc}") from exc
                    print(f"  retry {attempt + 1} in {wait} s ({exc})", file=sys.stderr)
                    time.sleep(wait)
            got = _sha256(tmp)
            try:
                by = self._check(name, got)
            except SourceMismatch:
                os.remove(tmp)
                raise
            os.replace(tmp, dest)
        if by == "none":
            entry = {"url": url, "sha256": got, "bytes": os.path.getsize(dest)}
            if self.update_lock:
                self.lock[name] = entry
                self.new_lock[name] = entry
                by = "lock (recorded this run)"
            else:
                by = "none (trust-on-first-use; run --update-lock to record)"
        self.records[name] = {
            "file": name, "url": url, "sha256": got,
            "bytes": os.path.getsize(dest), "pinned_by": by,
        }
        return dest

    def save_lock(self) -> bool:
        if self.update_lock and self.new_lock:
            write_lock(self.lock_path, self.lock)
            return True
        return False


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _pins(br) -> dict:
    pins = {os.path.basename(br.ANNOT_ZIP): br.ANNOT_SHA256}
    pins.update(br.AUDIO_SHA256)
    return pins


def _annotations_ready(br) -> bool:
    return (os.path.isdir(os.path.join(br.CACHE, "words"))
            and os.path.isdir(os.path.join(br.CACHE, "corpusResources")))


def ensure_annotations(br, fetcher: Fetcher) -> None:
    zname = os.path.basename(br.ANNOT_ZIP)
    if _annotations_ready(br):
        if os.path.exists(os.path.join(br.CACHE, zname)):
            fetcher.fetch(zname, br.ANNOT_URL)  # cached: checks the pin, records it
        return
    zpath = fetcher.fetch(os.path.basename(br.ANNOT_ZIP), br.ANNOT_URL)
    with zipfile.ZipFile(zpath) as zf:
        members = [m for m in zf.namelist()
                   if m.startswith("words/") or m.startswith("corpusResources/")]
        zf.extractall(br.CACHE, members)


# --- mining -------------------------------------------------------------------

def _clip_id(cand: dict) -> str:
    kind = "take" if cand["kind"] == "floor-take" else "bc"
    return (f"amix-{cand['meeting'].lower()}-{kind}-"
            f"{int(round(cand['onset'] * 100)):07d}")


def select(cands: list, max_per_meeting: int) -> list:
    """Deterministic pick: alternate floor-takes and backchannels in onset
    order (so a cap keeps both categories), drop exact duplicate ids, and stop
    at ``max_per_meeting``."""
    takes = sorted((c for c in cands if c["kind"] == "floor-take"),
                   key=lambda c: (c["onset"], c["agent"], c["caller"]))
    bcs = sorted((c for c in cands if c["kind"] == "backchannel"),
                 key=lambda c: (c["onset"], c["agent"], c["caller"]))
    interleaved = []
    for k in range(max(len(takes), len(bcs))):
        interleaved.extend(pool[k] for pool in (takes, bcs) if k < len(pool))
    out, seen = [], set()
    for c in interleaved:
        cid = _clip_id(c)
        if cid in seen:
            continue
        seen.add(cid)
        out.append(c)
        if len(out) >= max_per_meeting:
            break
    return out


def spec_from_candidate(br, cand: dict) -> dict:
    cid = _clip_id(cand)
    text = cand["caller_text"]
    if cand["kind"] == "floor-take":
        why = (
            f"Auto-mined: speaker {cand['caller']} starts talking ({text!r}) "
            f"while speaker {cand['agent']} holds the floor; per the word "
            f"alignments {cand['agent']}'s talk spurt ends "
            f"{cand['annot_yield_sec']} s after the onset. Not reviewed by a person."
        )
        spec = br._take(cid, cand["meeting"], cand["agent"], cand["caller"],
                        cand["onset"], cand["floor_end"], why)
    else:
        why = (
            f"Auto-mined: speaker {cand['caller']} says {text!r} while speaker "
            f"{cand['agent']} holds the floor; per the word alignments "
            f"{cand['agent']} keeps talking (longest word gap near the event "
            f"{cand['max_gap_near_event']} s). Not reviewed by a person."
        )
        spec = br._bc(cid, cand["meeting"], cand["agent"], cand["caller"],
                      cand["onset"], text, why)
    spec["tags"] = list(spec["tags"]) + ["auto-mined", "unreviewed"]
    return spec


def _mark_label(path: str, cand: dict) -> dict:
    """Add the honesty fields to a label build_real.build_clip wrote."""
    with open(path, encoding="utf-8") as fh:
        label = json.load(fh)
    label["label_source"] = LABEL_SOURCE
    label["review"] = REVIEW_STATE
    label["provenance"]["label_provenance"] = (
        "caller_onset_sec, segments, and the category come from the AMI manual "
        "word alignments, selected automatically by the corpus/real/build_real.py "
        "scan_meeting rules. No person has listened to this clip; the category "
        "is what the alignments say the floor holder did."
    )
    label["provenance"]["mining"] = {
        k: cand[k] for k in sorted(cand)
        if k not in ("meeting", "agent", "caller", "caller_text")
    }
    label["attestation"]["contributor"] = (
        "fetch_and_label.py (AMI Meeting Corpus, auto-mined, unreviewed)")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(label, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    return label


def _channels_needed(br, meeting: str, picked: list) -> dict:
    cmap = br.channel_map(meeting)
    need = {}
    for c in picked:
        for letter in (c["agent"], c["caller"]):
            need[letter] = cmap[letter]["channel"]
    return need


def _headset_name(meeting: str, ch: int) -> str:
    return f"{meeting}.Headset-{ch}.wav"


def _prepare_out(out: str) -> None:
    if os.path.isdir(out) and os.listdir(out):
        mpath = os.path.join(out, "manifest.json")
        ours = False
        if os.path.exists(mpath):
            try:
                with open(mpath, encoding="utf-8") as fh:
                    ours = json.load(fh).get("builder") == BUILDER
            except (OSError, ValueError):
                ours = False
        if not ours:
            raise SystemExit(
                f"refusing to write into {out}: it is not empty and was not "
                f"written by {BUILDER} (no matching manifest.json)")
    for sub in ("scenarios", "audio"):
        p = os.path.join(out, sub)
        if os.path.isdir(p):
            shutil.rmtree(p)
        os.makedirs(p)


def build(meetings: list, cache: str, out: str, max_per_meeting: int,
          lock_path: str = LOCK_PATH, update_lock: bool = False,
          br=None) -> dict:
    """Fetch, mine, cut, label. Returns the manifest dict (also written)."""
    br = br or load_build_real()
    bind_cache(br, cache)
    fetcher = Fetcher(cache, _pins(br), lock_path, update_lock)
    ensure_annotations(br, fetcher)
    _prepare_out(out)
    scen_dir = os.path.join(out, "scenarios")
    audio_dir = os.path.join(out, "audio")

    verified: set = set()
    entries, per_meeting = [], {}
    for meeting in meetings:
        info = {"candidates": {"floor-take": 0, "backchannel": 0},
                "selected": 0, "built": 0, "skipped": []}
        per_meeting[meeting] = info
        try:
            cands = br.scan_meeting(meeting)
            if not cands:
                info["skipped"].append("no candidate events in the word alignments")
                continue
            for c in cands:
                info["candidates"][c["kind"]] += 1
            picked = select(cands, max_per_meeting)
            info["selected"] = len(picked)
            need = _channels_needed(br, meeting, picked)
        except (FileNotFoundError, SystemExit, KeyError) as exc:
            info["skipped"].append(f"annotations unusable: {exc}")
            continue

        missing = set()
        for letter, ch in sorted(need.items()):
            name = _headset_name(meeting, ch)
            try:
                fetcher.fetch(name, br.AUDIO_URL_TMPL.format(meeting=meeting, ch=ch))
            except FetchFailed as exc:
                missing.add(letter)
                info["skipped"].append(f"speaker {letter}: {exc}")

        for cand in picked:
            if cand["agent"] in missing or cand["caller"] in missing:
                continue
            spec = spec_from_candidate(br, cand)
            try:
                entry = br.build_clip(spec, scen_dir, audio_dir, verified)
            except (SystemExit, FetchFailed) as exc:
                info["skipped"].append(f"{spec['id']}: {exc}")
                for f in (os.path.join(scen_dir, spec["id"] + ".json"),
                          os.path.join(audio_dir, spec["id"] + br.AUDIO_SUFFIX)):
                    if os.path.exists(f):
                        os.remove(f)
                continue
            _mark_label(os.path.join(scen_dir, spec["id"] + ".json"), cand)
            entry["review"] = REVIEW_STATE
            entries.append(entry)
            info["built"] += 1

    counts = {"should_yield": 0, "should_not_yield": 0}
    for e in entries:
        counts[e["category"]] += 1
    manifest = {
        "name": "hotato expanded AMI timing set (auto-mined, unreviewed)",
        "dataset": br.DATASET_NAME,
        "dataset_url": br.DATASET_URL,
        "license": br.LICENSE_ID,
        "license_url": br.LICENSE_URL,
        "builder": BUILDER,
        "label_source": LABEL_SOURCE,
        "review": REVIEW_STATE,
        "onset_provenance": "AMI manual word alignments (words/*.words.xml)",
        "max_per_meeting": max_per_meeting,
        "sources": [fetcher.records[k] for k in sorted(fetcher.records)],
        "meetings": per_meeting,
        "counts": dict(counts, total=len(entries)),
        "clip_count": len(entries),
        "clips": entries,
    }
    with open(os.path.join(out, "manifest.json"), "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    with open(os.path.join(out, "ATTRIBUTION.md"), "w", encoding="utf-8") as fh:
        fh.write(attribution_text(br, sorted({e["meeting"] for e in entries})))
    if fetcher.save_lock():
        print(f"recorded {len(fetcher.new_lock)} new source hash(es) in "
              f"{_shown(lock_path)}", file=sys.stderr)
    return manifest


def attribution_text(br, meetings: list) -> str:
    listed = ", ".join(meetings) if meetings else "(none built)"
    return (
        "# Attribution\n\n"
        "Contains audio and annotations from the AMI Meeting Corpus "
        f"({br.DATASET_URL}), licensed under Creative Commons Attribution 4.0 "
        f"International (CC BY 4.0, {br.LICENSE_URL}).\n\n"
        f"Meetings used: {listed}.\n\n"
        "## Changes made\n\n"
        "- Cut to 9 second windows around events found in the AMI manual word "
        "alignments.\n"
        "- Two individual headset channels paired per clip: channel 0 = the "
        "speaker who starts talking (caller role), channel 1 = the speaker "
        "holding the floor (agent role).\n"
        "- Written as 16 kHz 16-bit PCM WAV.\n"
        "- Labels (onset, segments, category) derived automatically from the "
        "word alignments.\n\n"
        "## Review state\n\n"
        "Auto-mined and unreviewed: no person has listened to these clips. "
        "Each label carries `\"review\": \"unreviewed\"`.\n\n"
        "These clips stay CC BY 4.0. They are not relicensed and are not part "
        "of hotato's MIT contribution corpus. Built by "
        "corpus/expand/fetch_and_label.py; see corpus/real/LICENSES.md for the "
        "licence verification.\n"
    )


# --- dry run + verify ---------------------------------------------------------

def dry_run(meetings: list, cache: str, max_per_meeting: int,
            lock_path: str = LOCK_PATH, br=None, stream=None) -> int:
    """Say what a build would fetch and mine. Never touches the network and
    writes nothing."""
    stream = stream or sys.stdout
    br = br or load_build_real()
    bind_cache(br, cache)
    fetcher = Fetcher(cache, _pins(br), lock_path)

    def state(name: str) -> str:
        path = os.path.join(cache, name)
        want, by = fetcher.expected(name)
        pin = f"pinned by {by}" if by else "unpinned (trust-on-first-use)"
        return f"{'cached' if os.path.exists(path) else 'would fetch'}, {pin}"

    print(f"cache: {cache}", file=stream)
    ready = _annotations_ready(br)
    zname = os.path.basename(br.ANNOT_ZIP)
    print(f"annotations: {'extracted in cache' if ready else zname + ' ' + br.ANNOT_URL}"
          f" ({'cached' if ready else state(zname)})", file=stream)
    for meeting in meetings:
        if not ready:
            print(f"{meeting}: would mine after the annotations are fetched; "
                  f"headsets fetched only for speakers in picked events "
                  f"(up to {meeting}.Headset-0..3.wav)", file=stream)
            continue
        try:
            cands = br.scan_meeting(meeting)
            picked = select(cands, max_per_meeting)
            need = _channels_needed(br, meeting, picked)
        except (FileNotFoundError, SystemExit, KeyError) as exc:
            print(f"{meeting}: annotations unusable: {exc}", file=stream)
            continue
        takes = sum(c["kind"] == "floor-take" for c in cands)
        print(f"{meeting}: {len(cands)} candidates ({takes} floor-take, "
              f"{len(cands) - takes} backchannel); would build {len(picked)}",
              file=stream)
        for ch in sorted(set(need.values())):
            name = _headset_name(meeting, ch)
            print(f"  {name}: {state(name)} "
                  f"{br.AUDIO_URL_TMPL.format(meeting=meeting, ch=ch)}", file=stream)
        for c in picked:
            print(f"  {_clip_id(c)}  {c['kind']}  onset {c['onset']}  "
                  f"{c['caller']}->{c['agent']}  {c['caller_text']!r}", file=stream)
    return 0


def verify(cache: str, lock_path: str = LOCK_PATH, br=None, stream=None) -> int:
    """Re-hash every cached source that has a pin or lock entry. 1 on mismatch."""
    stream = stream or sys.stdout
    br = br or load_build_real()
    bind_cache(br, cache)
    fetcher = Fetcher(cache, _pins(br), lock_path)
    bad = checked = 0
    names = sorted(set(fetcher.pins) | set(fetcher.lock))
    for name in names:
        path = os.path.join(cache, name)
        if not os.path.exists(path):
            continue
        checked += 1
        try:
            fetcher._check(name, _sha256(path))
            print(f"ok        {name}", file=stream)
        except SourceMismatch as exc:
            bad += 1
            print(f"MISMATCH  {exc}", file=stream)
    unpinned = sorted(
        n for n in (os.listdir(cache) if os.path.isdir(cache) else [])
        if (n.endswith(".wav") or n.endswith(".zip")) and n not in names)
    for n in unpinned:
        print(f"unpinned  {n} (run a build with --update-lock to record it)", file=stream)
    print(f"verify: {checked} checked, {bad} mismatch(es), {len(unpinned)} unpinned",
          file=stream)
    return 1 if bad else 0


def benchmark_cmd(out: str) -> list:
    return [sys.executable, "-m", "hotato.benchmark",
            "--scenarios", os.path.join(out, "scenarios"),
            "--audio", os.path.join(out, "audio"),
            "--name", "ami-expanded",
            "--out", os.path.join(out, "benchmark-report")]


# --- CLI ----------------------------------------------------------------------

def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--dataset", choices=("ami", "icsi"), default="ami")
    p.add_argument("--meetings", nargs="+", default=DEFAULT_MEETINGS,
                   metavar="MEETING", help="AMI meeting ids (default: %(default)s)")
    p.add_argument("--cache", default=None,
                   help="download cache, outside git (default: "
                        "$XDG_CACHE_HOME/hotato/corpus/ami or ~/.cache/hotato/corpus/ami)")
    p.add_argument("--out", default=DEFAULT_OUT,
                   help="output dir (default: corpus/expand/build, gitignored)")
    p.add_argument("--max-per-meeting", type=int, default=DEFAULT_MAX_PER_MEETING)
    p.add_argument("--lock", default=LOCK_PATH, help="sources lock file")
    p.add_argument("--update-lock", action="store_true",
                   help="record the sha256 of newly fetched unpinned sources in the lock")
    p.add_argument("--verify", action="store_true",
                   help="re-hash cached sources against pins and the lock, then exit")
    p.add_argument("--dry-run", action="store_true",
                   help="list what would be fetched and mined; no network, no writes")
    p.add_argument("--benchmark", action="store_true",
                   help="after building, run python -m hotato.benchmark on the output")
    args = p.parse_args(argv)

    if args.dataset == "icsi":
        print(ICSI_NOT_WIRED, file=sys.stderr)
        return 2
    if args.max_per_meeting < 1:
        print("error: --max-per-meeting must be at least 1", file=sys.stderr)
        return 2
    cache = os.path.abspath(args.cache or default_cache())
    out = os.path.abspath(args.out)

    try:
        if args.verify:
            return verify(cache, args.lock)
        if args.dry_run:
            return dry_run(args.meetings, cache, args.max_per_meeting, args.lock)
        manifest = build(args.meetings, cache, out, args.max_per_meeting,
                         args.lock, args.update_lock)
    except SourceMismatch as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    except FetchFailed as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    c = manifest["counts"]
    print(f"built {c['total']} clips ({c['should_yield']} should_yield, "
          f"{c['should_not_yield']} should_not_yield) into {out}")
    print("labels are auto-mined and unreviewed; see corpus/expand/README.md")
    cmd = benchmark_cmd(out)
    env = dict(os.environ)
    src = os.path.join(REPO, "src")
    env["PYTHONPATH"] = src + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    shown = "PYTHONPATH=src " + " ".join(["python3"] + cmd[1:])
    if not args.benchmark:
        print(f"measure it with:\n  {shown}")
        return 0
    if c["total"] == 0:
        print("no clips built; skipping the benchmark", file=sys.stderr)
        return 1
    print(f"running: {shown}", file=sys.stderr)
    return subprocess.call(cmd, env=env, cwd=REPO)


if __name__ == "__main__":
    raise SystemExit(main())
