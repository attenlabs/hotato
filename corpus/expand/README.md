# corpus/expand/: grow the labelled timing set, outside git

`corpus/real/` commits 13 clips from the AMI Meeting Corpus, each chosen and
checked by hand. That is enough to show how onset error is measured and too few
to lean on. `fetch_and_label.py` builds more clips of the same kind on your
machine. It commits nothing: the audio, the labels and the manifest land in
`corpus/expand/build/`, which is gitignored.

## What it does

1. **Fetch.** Downloads the AMI manual annotations zip and the individual
   headset WAVs for a list of meetings into a cache outside the repo:
   `$XDG_CACHE_HOME/hotato/corpus/ami`, else `~/.cache/hotato/corpus/ami`
   (override with `--cache`). Only the headsets of speakers in picked events
   are fetched. The Edinburgh mirror answers 503 now and then, so server errors
   are retried with backoff; a headset that still fails only drops the events
   that need it, and the manifest says so.
2. **Mine.** Runs the event miner from `corpus/real/build_real.py`
   (`scan_meeting`, imported, not copied) over the AMI word alignments. A
   floor-take (someone starts a long turn while another speaker is talking, and
   that speaker stops within 2.5 s) becomes a `should_yield` label. A
   backchannel (a short "mm-hmm", "okay", "yeah" while the floor holder keeps
   talking) becomes a `should_not_yield` label. `--max-per-meeting N` (default
   20) caps each meeting, alternating the two kinds so a cap keeps both.
3. **Cut and label.** Uses `build_real.build_clip` to cut a 9 s window from both
   speakers' headsets (channel 0 = caller, channel 1 = agent), check that each
   speaker is louder on their own headset, and write the label in the same shape
   as `corpus/real/scenarios/*.json`. It then adds:
   - `"label_source": "ami-word-alignments, auto-mined"`
   - `"review": "unreviewed"`
   - `provenance.mining`: the miner's numbers for that event
   - the CC BY 4.0 `attribution` block, as in `corpus/real/`
4. **Write** `build/scenarios/<id>.json`, `build/audio/<id>.example.wav`,
   `build/manifest.json` (sources with sha256 and how each is pinned, sha256 per
   clip, counts per category and per meeting, every skipped event and why), and
   `build/ATTRIBUTION.md`.

Clip ids start with `amix-`, so they never collide with the curated `ami-` ids.
The default meeting list (ES2002b, ES2003a, IS1001a, IS1003b, TS3003a, TS3005b,
EN2002a) covers all four AMI series and leaves out the two meetings
`corpus/real/` uses.

## Auto-mined means unreviewed

No person has listened to these clips. The category is what the word
alignments say the floor holder did, under the same rules that produced the
candidates for `corpus/real/`. When those candidates were reviewed by hand, 4 of
17 were dropped (headset bleed, or a floor holder who read as silent at the
onset), so expect weak clips here. A first build of one meeting (IS1001a, 9
clips, 3 Dec 2026) showed it: the benchmark measured caller-onset errors of
0.12 to 3.0 s (median 2.42 s) and 3 of 3 backchannels as yields. On those clips
the caller headset carries the floor holder's voice before the onset (energy
about a tenth of the agent channel's), so the energy detector fires at the start
of the clip. Until a review pass screens such clips out, report this set
separately and never pool it into the curated `corpus/real/` onset figure.

A review pass could cross-check each clip's labelled onset against an
independent voice activity detector (for example Silero VAD or pyannote) and
flag the disagreements for a person. That is not implemented here.

## Source integrity

AMI publishes no checksums. The annotations zip and the four headsets that
`build_real.py` pins are checked against its pins. Every other file is
trust-on-first-use:

- A plain build fetches it and records its sha256 in `build/manifest.json` with
  `"pinned_by": "none (trust-on-first-use; ...)"`.
- `--update-lock` also records it in `corpus/expand/sources.lock.json`.
- From then on, a download or cached copy that does not match the lock is
  refused (exit 1) and nothing is overwritten.
- `--verify` re-hashes the cache against every pin and lock entry (exit 1 on any
  mismatch) and lists cached files that have no pin.

## Commands

```bash
# what would be fetched and mined (no network, writes nothing)
python3 corpus/expand/fetch_and_label.py --dry-run

# build the default meetings, recording new source hashes in the lock
python3 corpus/expand/fetch_and_label.py --update-lock

# a smaller build
python3 corpus/expand/fetch_and_label.py --meetings ES2003a IS1001a --max-per-meeting 10

# build, then run the benchmark harness on the result
python3 corpus/expand/fetch_and_label.py --benchmark
# which runs:
PYTHONPATH=src python3 -m hotato.benchmark \
  --scenarios corpus/expand/build/scenarios \
  --audio     corpus/expand/build/audio \
  --name      ami-expanded \
  --out       corpus/expand/build/benchmark-report

# re-hash the cache against the pins and the lock
python3 corpus/expand/fetch_and_label.py --verify
```

The default build downloads roughly 1 GB of headset audio (about 30 to 80 MB per
headset) plus the 23 MB annotations zip.

`--dataset icsi` exits 2. The ICSI Meeting Corpus is also CC BY 4.0 and hosted
by Edinburgh, but its per-speaker signals are NIST SPHERE files compressed with
shorten, which the Python standard library cannot decode, and its NXT word
timings have not been checked as true alignments. The exit message lists what
is needed.

## Licence and attribution

The output contains audio and annotations from the AMI Meeting Corpus
(<https://groups.inf.ed.ac.uk/ami/corpus/>), licensed under Creative Commons
Attribution 4.0 International (CC BY 4.0). Changes: cut to 9 s windows, two
headset channels paired as caller and agent, 16 kHz 16-bit PCM, labels derived
automatically from the word alignments. The clips stay CC BY 4.0. They are not
relicensed MIT and are not part of the MIT contribution corpus, so
`corpus/validate.py` reports the same three licence-policy differences it
reports for `corpus/real/`. The licence check is in `corpus/real/LICENSES.md`.
If you share a build, keep `build/ATTRIBUTION.md` with it.
