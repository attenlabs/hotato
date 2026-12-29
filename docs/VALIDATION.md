# What Hotato validates

A turn handoff is not one number. Hotato is validated on **three separate
jobs**, each with its own question and its own reported output. Judge each
on its own terms when you decide whether to trust it.

Everything below runs offline against recordings you control. Every threshold
is exposed and every frame is inspectable (`hotato check call.wav --onset 3 --expect yield --dump-frames frames.json`).

---

## Job 1: timing reproducibility

**The question:** given the same recording and the same reference config,
does Hotato produce the same timing measurements every run? (Deterministic
for a fixed hotato version; byte-identical re-runs are verified in CI on
Linux x86_64, Python 3.10-3.12 -- `.github/workflows/tests.yml`, job
`pytest`. Job `portability` runs that same suite on macOS and Windows
(Python 3.12). Job `determinism` runs a dedicated double-run digest check
on macOS and Windows: it scores the bundled self-test twice, hashes each
run, and fails the build when an OS disagrees with itself. Job
`determinism-compare` then publishes those per-OS digests side by side in
the job summary, marking them MATCH or DIFFER and raising a warning on a
difference; it reports the comparison rather than gating on it.)

**What is reported.** Per scored event: `did_yield` (true/false),
`seconds_to_yield`, and `talk_over_sec`, plus the exact thresholds used
(`max_talk_over`, `max_time_to_yield`) and the frame grid behind them. No
learned weights, no sampling, no RNG: the energy VAD and the reference framing
are deterministic, so the numbers are byte-stable.

**How to check it.** Score the same file twice and diff the output.

```text
$ hotato check 01-hard-interruption.example.wav --onset 2.4 --expect yield
hotato [single] stack=generic offline=True
  1/1 events pass  (failed=0)
  [PASS] 01-hard-interruption.example.wav: did_yield=True seconds_to_yield=0.35s talk_over=0.35s
  exit_code=0

$ hotato check 01-hard-interruption.example.wav --onset 2.4 --expect yield
  [PASS] 01-hard-interruption.example.wav: did_yield=True seconds_to_yield=0.35s talk_over=0.35s
```

`seconds_to_yield=0.35s` and `talk_over=0.35s` are identical across runs. This
is the property a regression test needs: under a fixed hotato version and the
same pinned audio, channel map, onset, label, and scoring config, a changed
result means one of those pinned inputs changed, not that the scorer drifted.

**What this job establishes.** That the measurement is stable and re-derivable
by hand from [`METHODOLOGY.md`](../METHODOLOGY.md). It is a claim about
stability, not that 0.35s is the absolute "true" yield latency or that the
reference thresholds fit your product.

**A known limit.** Over steady background noise on the agent's channel, an agent
that goes on in a voice too soft to rise above that noise can be read as having
stopped, so `--expect yield` can pass. Seen on generated calls, not on real ones so
far. If that channel is noisy, listen to it just after the stop.

---

## Job 2: candidate-discovery usefulness

**The question:** when Hotato scans a whole recording, does it surface the
moments a human reviewer would want to look at, ranked by salience?

**What is reported.** A ranked list of candidate turn-taking moments as **timing
facts only**: overlap onsets (caller became active while the agent was talking,
with the overlap length and whether the agent went silent), agent starts during
caller activity, and long response gaps. Each candidate is a timestamp and a
measurement -- the timing fact, reported without a verdict or an intent label.

```text
$ hotato scan --stereo fd-02-backchannel-yielded.example.wav --top 5
hotato scan: fd-02-backchannel-yielded.example.wav  (8.0s, 1 candidate moment)
Candidates are timing events. No pinnable barge-in or talk-over was found.
  note: the agent stopped for one short word, not counted: right if it was a "stop", wrong if it was a "yes" or an "mm-hm"; listen at 2.00 s
  [ 1] t=2.15s  long_response_gap            gap=5.81s  no agent onset before the end of the recording
        not pinnable: dead air (silence timing)
```

Scan's defaults list a moment only when a listener would call it a problem: a
backchannel the agent talks through, a cut-in the agent yields to promptly, and
a caller's breath or pause under 0.7 s inside a turn are not listed. Measured before and after with
`bench/precision_eval.py` (dev: the 24 calls the thresholds were tuned on) and
`bench/precision_heldout.py` (300 labelled TurnFault-2ch synthetic calls, 180
clean and 120 stress, split by call number into a development half, even
numbers, which design choices were read off, and a held-out half, odd numbers,
which no value was chosen on and every quoted figure is read from). Before is
the listing on `main`; after is this release:

| Set | Flags | Per-event precision | False alarms per clean minute | Planted faults flagged within 2 s |
|---|---|---|---|---|
| dev (24 calls), before | 107 | 18.3% | 4.51 | 6/6 |
| dev (24 calls), after | 24 | 73.7% | 0.00 | 6/6 |
| clean, held-out half, before | 357 | 24.6% | 6.70 | 85/85 |
| clean, held-out half, after | 178 | 47.8% | 2.06 | 85/85 |
| clean, development half, before | 383 | 31.3% | 5.99 | 117/117 |
| clean, development half, after | 214 | 54.7% | 1.92 | 117/117 |

By the benchmark's tighter per-type onset tolerances (the right kind, within
0.25 s of a talk-over or barge-in, 0.5 s of a gap) both halves find every
planted fault before and after: 117 of 117 and 85 of 85.

On the dev set's real calls, 7 of the 8 operator-noted problems are still found
at their true moment (the eighth, a quiet interruption the agent talks over,
is not listed; see `METHODOLOGY.md`). What is left on the held-out clean calls
are mostly 2 to 5 s response gaps: scan lists a gap from `--min-gap` (default
2.0 s), and a caller pausing mid-turn or an agent answering in 3 s is such a
gap. With `--min-gap 5` (the dead-air bar `autopsy` grades critical) the same
held-out half measures 78.0% per-event precision and 0.61 false alarms per clean
minute (development half 86.0% and 0.32). Stress calls (pink noise, echo,
crosstalk, mu-law) stay hard: 11.6% per-event precision on the held-out half
(26.2% on the development half), with 16.1 false alarms per clean minute where
`main` gives 27.4. On their held-out half the change finds more talk-overs (8 to
9 of 20) and missed barge-ins (3 to 7 of 21), and no longer finds one planted
dead-air fault (18/18 to 17/18); unanswered turns stay 15/15.

Taking one voice's leak out of the other's channel before anything is counted
(22 Dec 2026, `METHODOLOGY.md`, "When a recording is not judged") changes only
the stress calls. The clean halves and the dev set above give the same flags.

| Stress calls | Flags | Per-event precision | False alarms per clean minute | Talk-overs found | Missed barge-ins found |
|---|---|---|---|---|---|
| held-out half, before | 641 | 11.6% | 16.10 | 9/20 | 7/21 |
| held-out half, after | 163 | 45.4% | 3.18 | 20/20 | 21/21 |
| development half, before | 122 | 47.5% | 2.23 | 13/14 | 15/15 |
| development half, after | 123 | 47.2% | 2.23 | 13/14 | 15/15 |

The one added flag on the development half is a real 0.27 s overlap in a noisy
call, just over the 0.25 s a talk-over needs to be listed.

One talk-over stays one incident across a pause of up to 0.25 s in either voice,
or of the agent up to a stop (about 0.35 s), and is measured across it: the demo call `fd-01` reads one 2.48 s talk-over
(2.50 s planted). A caller sound of 1.0 s or less inside a wait does not split
it. Gap, yield and stop times are read from the last frame of energy, about
0.15 s earlier than the detector's padded edge: an agent that stops 0.36 s after
the caller's onset reads 0.36 s (it read 0.51 s). How these rules were chosen:
the 0.25 s and 1.0 s values are existing fields (`burst_bridge_sec`,
`backchannel_max_sec`) with the sources in `METHODOLOGY.md`; between two
versions of the rule that keeps a caller's resumed sentence one talk-over, the
one kept was picked after both halves were read (the other lost missed
barge-ins on stress calls), so for that rule the held-out half is not unseen.

A flag is a candidate you label; a harmless one is simply a call you label `hold`
and move on from. The validation artifact is the [trust gallery](TRUST-GALLERY.md).

**What this job establishes.** That scan widens the net for you to make the
call. It is a claim about recall at the numbers above, not that every candidate is a
bug or that a quiet region is clean.

---

## Job 3: contract verification

**The question:** once you have labelled a moment's expected behavior
(`yield` = stop for the caller, `hold` = keep the floor through a backchannel),
does Hotato's PASS/FAIL verdict agree with that label on the audio, against an
explicit, portable, CI-enforced policy?

Today this job runs on a fixture (`hotato pin` / `hotato prove`): a
labelled recording plus an explicit threshold policy, scored the same way on
every CI machine. Scoring the same input twice produces the same digest on
each OS that runs the check (job `determinism`, macOS and Windows), and job
`portability` runs the suite on both; the broader test suite is verified on
Linux (see Job 1). The portable
contract bundle (`hotato contract create` / `hotato contract verify` --
audio, timing evidence, trace evidence, label, policy, and a CI command, all
in one artifact) carries this job forward; only the artifact
changes, not the verdict's shape.

**What is reported.** Per fixture: the verdict (`PASS`/`FAIL`), the measured
signals behind it, and the named fix class when the failure maps cleanly to a
config family. Agreement is checked against **your** label, not against an
opaque key.

```text
$ hotato check --demo --all --format text
hotato demo: bundled calls an agent fails
hotato [suite] stack=generic offline=True
  0/2 events pass  (failed=2)
  [FAIL] fd-01-missed-interruption: did_yield=False seconds_to_yield=n/a talk_over=2.50s
         fix[config]: Missed interruption: the agent kept talking over the caller
  [FAIL] fd-02-backchannel-yielded: did_yield=True seconds_to_yield=0.19s talk_over=0.17s
         fix[engagement-control]: False barge-in: a backchannel was treated as a bid for the floor
  note: one sensitivity setting cannot fix both failing calls; docs/FIX.md lists what to try per platform.
  exit_code=1
  (that is the score of the two calls, which fail on purpose; this demo command ends with exit code 0)
```

Both labelled failures are caught, and the battery-level note reports the
disagreement plainly: a missed interruption and a false stop failing in the
same run means no single threshold satisfies both. Reporting that
disagreement, instead of inventing a fix, is part of the validated behavior.

**What this job establishes.** That the verdict follows the audio and the
label consistently. It is a claim about consistency, not that the label was
correct (you own the label) or that a passing fixture means the agent is good
in general.

---

## What Hotato measures, and where it stops

Read this as the scope of the claim, stated once, plainly.

- **Timing, not semantic intent.** Hotato measures timing; whether a caller
  sound meant "stop" or "mhm, go on" is a label you supply.
- **A likely layer, not certainty.** A slow yield can be TTS buffering,
  transport, or VAD. `diagnose` names a likely layer and stays
  `unknown_root_cause` when one recording can't separate them. A voice trace
  (once the trace layer ships) narrows the candidates further, short of
  proof.
- **Timing, not task success.** Whether the call booked the appointment,
  resolved the ticket, or satisfied the caller is a QA platform's job (see
  [COMPARE.md](COMPARE.md)).
- **A demonstration, not a vendor ranking.** Hotato scores calls, not
  platforms. A provider-default example shows one setting failing both ways on
  one assistant, one config, one date, one scripted caller.
- **Timing, not tone.** Sentiment, satisfaction, and CSAT sit outside what
  Hotato measures.
- **Reproducible timing measurements, with the method exposed.** The three
  jobs above are the whole claim -- deliberately no headline percentage.

The validation plan for the launch battery (external testers, consented
fixtures, before/after) lives in
[docs/evidence/validation-plan.md](evidence/validation-plan.md).
