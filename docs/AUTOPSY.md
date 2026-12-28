# `hotato check <recording>`: one call in, the incidents out

Drop one call recording in with zero config and get the incident list:
each moment -- barge-in, talk-over, dead air, a latency spike -- with its
timestamp and magnitude, one HTML report, and an `apx-` id from its bytes.

```bash
hotato check call.wav
```

```
hotato check: call.wav  (12.0s, 2 channels, stereo)
  [WARNING]  DEAD AIR       t=6.65s  trailing silence=1.94s  no caller energy within 0.50s
      the agent went quiet for 1.94 s with no caller energy nearby
  [CRITICAL] BARGE-IN       t=2.99s  overlap=1.80s  agent did not go silent within 3.0s
      the caller took the floor and the agent kept talking over them for 1.80 s without going quiet within 3.0 s
  2 incidents: 1 critical, 1 warning
  report: hotato-output/local/listen-apx-cc33f46fad58.html
  pin: apx-cc33f46fad58  (incidents apx-cc33f46fad58#1..#2)
```

WAV and RF64 read natively (PCM, mu-law, A-law, 24-bit and float included); FLAC, Ogg, Opus, MP3 and M4A convert through `ffmpeg` when it is on PATH
(when it is not, the one-line message names the install command).
See [recording formats and limits](GETTING-STARTED.md#recording-formats-and-limits)
for streamed headers, metadata budgets and conversion limits.
Scoring runs offline; hotato connects only to services you configure. `hotato check`
with no recording prints the quick start on the bundled rendered example.

## Quick start from your platform (Vapi, Retell, Twilio, Telnyx, Bland, Synthflow, Millis, ElevenLabs, Cartesia)

You never touch a WAV: one command pulls your recent calls from the
platform's API, checks each, and leads the health report with the Voice
Stability Score: your dual-channel calls' critical-free share x 100.

```bash
export VAPI_API_KEY=YOUR_KEY          # or: hotato connect vapi
hotato scan --from vapi
```

```
Vapi: pulled 38 of 38 listed calls (0 skipped, last 7d) -> hotato-output/vapi-calls
hotato scan: vapi-calls  (38 recordings: 38 analyzed, 0 refused)
  Voice Stability Score: 74/100  (38 dual-channel calls; policy 9412d82c1328)
  health: 28 of 38 dual-channel calls had no critical incidents (74%)
  ...
```

The entries share one implementation and the same flags (Twilio takes
`--account-sid` and `--auth-token` in place of `--api-key`):

```bash
hotato scan --from vapi                    # VAPI_API_KEY / hotato connect vapi
hotato scan --from retell                  # RETELL_API_KEY / hotato connect retell
hotato scan --from twilio                  # TWILIO_ACCOUNT_SID + TWILIO_AUTH_TOKEN / hotato connect twilio
hotato scan --from telnyx                  # TELNYX_API_KEY / hotato connect telnyx
hotato scan --from bland                   # BLAND_API_KEY / hotato connect bland
hotato scan --from synthflow               # SYNTHFLOW_API_KEY + SYNTHFLOW_MODEL_ID / hotato connect synthflow
hotato scan --from millis                  # MILLIS_API_KEY / hotato connect millis
hotato scan --from elevenlabs              # ELEVENLABS_API_KEY / hotato connect elevenlabs
hotato scan --from cartesia                # CARTESIA_API_KEY + CARTESIA_AGENT_ID / hotato connect cartesia
```

For `scan --from` on Ultravox, Vocode, Daily, Plivo, Genesys, Amazon Connect,
Dialogflow CX and Kore, see [INTEGRATIONS.md](INTEGRATIONS.md). Those stacks
require `--allow-mono` except for Amazon Connect.

Synthflow lists calls per model and Cartesia per agent, so the list step
needs the second variable (Cartesia also takes `--agent-id`; `--call-id`
skips the list step). For ElevenLabs, `--agent-id` / `ELEVENLABS_AGENT_ID`
is optional and narrows the list to one agent.

| Flag | Meaning |
| :-- | :-- |
| `--since WINDOW` | how far back to pull (e.g. `7d`, `12h`, `2w`; default `7d`) |
| `--limit N` | maximum calls to pull (default 100) |
| `--dir PATH` | download directory (default `hotato-output/<stack>-calls`) |
| `--out PATH` | also write the HTML health report to PATH (the content-addressed report under `hotato-output/` is written either way) |
| `--call-id ID` | check this call id (repeatable; skips the list step). Optional for every stack: without it, hotato lists recent calls (Retell through `POST /v3/list-calls`) |
| `--api-key KEY` | vendor API key (else the `hotato connect` store, else the stack's env var) |
| `--account-sid SID` / `--auth-token TOKEN` | Twilio's credentials, in place of `--api-key` (else the `hotato connect` store, else `TWILIO_ACCOUNT_SID` / `TWILIO_AUTH_TOKEN`) |
| `--agent-id ID` | ElevenLabs and Cartesia: the agent whose calls to list (else the `hotato connect` store, else the stack's `*_AGENT_ID` env var) |
| `--format text\|json` | output format (default text) |

Credentials resolve exactly as `hotato scan --from` does -- an explicit flag,
then the `hotato connect` store, then the stack's env var (`VAPI_API_KEY`
/ `RETELL_API_KEY` / `TWILIO_ACCOUNT_SID` and `TWILIO_AUTH_TOKEN` /
`TELNYX_API_KEY` / `BLAND_API_KEY` / `SYNTHFLOW_API_KEY` /
`MILLIS_API_KEY` / `ELEVENLABS_API_KEY` / `CARTESIA_API_KEY`) -- and a
missing key is one actionable line. Vapi, Retell, Twilio and Telnyx fetch
the separated two-channel recording; Bland, Synthflow, Millis and
ElevenLabs export one mixed channel, and Cartesia (whose docs do not
confirm a channel count) is treated the same way, so each of their calls
runs the
measured-confidence mono path below (silence timing measured from the
mixed channel; talk-over attribution comes from a two-channel recording
-- the scope line states this once per run). Mono calls report into the
best-effort mono observations block with their own counts and never
enter the Voice Stability denominator, so a mono stack's report carries
its observations and no stability score
([EVIDENCE-CONTRACT.md](EVIDENCE-CONTRACT.md) states the tier policy, a
tier being what a recording can prove). The analysis runs on this machine;
recordings download straight from the platform and go nowhere else.

A window with no calls, a pull in which every recording failed to fetch,
or a pulled set with zero analyzable calls refuses with the reason (exit
2) -- no score is reported over zero calls.

## Stereo: the deterministic path

A two-channel recording (caller on one channel, agent on the other) runs
the existing whole-call scanner ([`hotato scan`](../src/hotato/scan.py))
unchanged: the same walk, the same measured numbers, byte-for-byte. The
same file produces byte-identical CLI text and a byte-identical report on
every run -- the report is even named by content (see the autopsy id
below), so the path is stable too.

The scanner's candidate kinds map to the incident vocabulary:

| Incident | From | CRITICAL when |
| :-- | :-- | :-- |
| `BARGE-IN` | the caller became active while the agent was talking (`overlap_while_agent_talking`) | the agent kept talking over the caller past the 0.815 s prompt-yield ceiling, or never went quiet in the search window |
| `TALK-OVER` | the agent started a fresh utterance over the caller (`agent_start_during_caller`) | the overlap exceeds the same 0.815 s ceiling |
| `DEAD AIR` | a response gap of 5 s or more (`long_response_gap`), or the agent stopping with no caller energy nearby (`agent_stop_no_caller`) | the gap is 5 s or more |
| `LATENCY SPIKE` | a response gap between 2 s and 5 s (`long_response_gap`) | never (a warning) |
| `ECHO SUSPECTED` | the caller channel tracks the agent's own audio (`echo_correlated_activity`), or a barge-in or talk-over whose onset falls inside a caller run the echo check flags | never (a caveat) |

An overlap inside an echo-flagged caller run is the agent hearing itself, not
a caller it talked over, so it is never scored as a BARGE-IN or TALK-OVER. It
is listed as an `ECHO SUSPECTED` warning at the same rank, keeps its measured
overlap, and carries `downgraded_from` (what the timing walk alone would have
called it). It cannot be pinned as a yield/hold contract, and the
turn-taking checks do not gate on it.

Each incident block carries the severity, the timestamp, the measured
magnitudes (`candidate_detail`), and the scanner's plain-English sentence
(`candidate_plain_english`) -- the same measured numbers, restated once. A
`LATENCY SPIKE` says "slow reply" in its sentence; "dead air" is kept for
`DEAD AIR`.

## Mono: best-effort, confidence-scored

A one-channel (mixed) recording is analyzed best-effort with the same
energy VAD, the voice-activity detector that marks each frame loud or
quiet. One mixed channel measures silence timing -- dead air and latency
gaps -- and every mono finding carries a **measured confidence** with its
derivation printed beside it: how far the gap's mean energy sits below the
speech-activity threshold the VAD measured for this recording (a 20 dB
margin or more scores 1.00). Talk-over and barge-in attribution comes from
a two-channel recording, where the caller and the agent are physically
separated; that scope is stated once, on one line, in the output. A mono
gap says everything stopped, not who stopped.

The stricter commands keep their bar: `run`, `scan`, `trust`, and the
contract path still refuse mono as NOT SCORABLE. Autopsy is discovery;
the CI gate stays deterministic and dual-channel. The full four-tier
policy behind this split -- dual-channel deterministic, mono with
provider metadata, raw mixed mono, refused -- is stated once in
[EVIDENCE-CONTRACT.md](EVIDENCE-CONTRACT.md).

An unreadable input -- a text file, a truncated header, a non-audio blob
-- is refused with the reason (exit 2), never scored. So is a two-channel
recording the input-health gate refuses: identical channels (a mono export
duplicated into two), a silent channel, or too little speech to attribute a
turn. That is the SAME gate, the same reason and the same next step
`hotato check --trust-only` gives, so the front door and the input-health check never
disagree about one file. Genuine mono -- one physical channel -- is
unchanged: it still runs the best-effort silence-timing pass with its scope
note.

## The report

One private listening file under `./hotato-output/local/`, in the
[report](REPORTS.md) house style: the per-channel energy
waveform with one labeled marker per incident, then a card per incident
with the same measured numbers the CLI printed. Zero external requests
and zero scripts; the page renders the same bytes for the same recording
on every run.

## With a voice trace: `--trace voice_trace.jsonl`

```bash
hotato check call.wav --trace voice_trace.jsonl
```

The file is a `hotato.voice_trace.v1` JSONL, with its
times on the recording's own clock (seconds from the start of the
recording). A file that is not that format, has a corrupt span line, or has
a span without a string `type` or with a non-numeric time is refused with
exit 2 and nothing is written.

* **Report.** The trace is drawn as one extra row under the waveform, on
  the same time scale and plot width.
* **JSON.** The envelope gains an additive `trace` block
  (`span_count`, `source_format`), and each incident the spans fall near
  gains an additive `trace_evidence` string. An incident with no spans near
  it has no `trace_evidence` key. Nothing else changes.
* **Barge-in and talk-over.** From one second before the caller onset to
  three seconds past the end of the overlap, the first
  `tts_cancel_requested` span is stated against the onset ("cancel
  requested at 3.40s, 0.41s after the caller onset"), and the first
  `tts_audio_stopped` span after it against the cancel ("audio stopped at
  4.10s, 0.70s after the cancel was requested"). A stop with no cancel span
  is stated against the onset alone.
* **Dead air and latency spikes.** Inside the gap: each `tool_call` span
  with the seconds of it that fall in the gap ("a tool call (lookup_order)
  took 2.00s of the 5.15s gap"), the `llm_first_token` time as an offset
  into the gap, and any `tool_timeout` or `tool_retry` span.

Only what the spans show is stated; no cause is named. Without `--trace`
the CLI text, JSON, stored envelope and report are byte-identical to a run
that never heard of traces. The report and envelope are named by the
recording's id, so a run with `--trace` replaces the stored files of an
earlier run on the same recording, and the later run without it replaces
them back.

## The autopsy id

`apx-` + the first 12 hex chars of the sha256 of the input file's bytes:
content-derived, so the same recording gets the same id on any machine,
whatever the file is named (an mp3 hashes its own bytes, so the id is
independent of the local ffmpeg build). Incidents are addressed as
`<autopsy-id>#<rank>` -- the `pin:` line prints both -- and the report is
`hotato-output/local/listen-<id>.html` (private; may contain audio).

## The persisted envelope

Every check writes `hotato-output/autopsy-<id>.json`. Only the local sidecar
`hotato-output/local/autopsy-<id>.json` holds `source_path`. Keep the pair
on the machine where you pin; `--from DIR` looks under `DIR/local/` too.
Older envelopes with an inline locator still work. The recording must
still match the id. The top-level envelope holds the mode
(stereo or mono), and the incidents with their onset, kind, and (on the
stereo path) the underlying scan candidate kind. Like the report it is
content-addressed and deterministic: the same recording writes the same
bytes on every run. The envelope carries the measured facts only; est.
cost figures live on the rendered surfaces (only under `--cost-config`),
never in the stored envelope. This is the offline store `hotato pin`
resolves an `apx-...#N` ref from without re-running the analysis.

## `hotato scan <directory>`: the folder health report

Point `hotato scan` at a folder and it runs the autopsy engine over every
recording in it -- stereo through the deterministic scanner, mono
best-effort, exactly the rules above; an unreadable file is listed as
refused with the reason, never skipped silently:

```bash
hotato scan ./calls
```

```
hotato scan: calls  (5 recordings: 4 analyzed, 1 refused)
  Voice Stability Score: 25/100  (4 dual-channel calls; policy 9412d82c1328)
  SMALL SAMPLE: 4 dual-channel calls, under the 20-call bar
  health: 1 of 4 dual-channel calls had no critical incidents (25%)
  ...
  evidence coverage (measured from this run):
    dual-channel timing: 4 calls -- deterministic two-channel timing walk
    refused: 1 file -- unreadable as call audio; every file listed with its reason, never scored
  ...
  worst calls (critical count, then worst measured magnitude):
     1. late-followup.wav  apx-6836885bd877  1 critical, 0 warning  worst 5.15s gap
  ...
  report:   hotato-output/scan-scn-46a5af300d6b.html
  envelope: hotato-output/scan-scn-46a5af300d6b.json
```

The HEALTH headline is a measured share -- **dual-channel calls** with
zero critical incidents over dual-channel calls analyzed. The **Voice
Stability Score** is that same share, times 100: `round(share x 100)` and
no second arithmetic (the machine field is `critical_free_call_rate`).
The share line prints directly beneath the score as its formula, the
eligible sample size and the analysis-policy sha print beside the score,
a `SMALL SAMPLE` label renders under 20 dual-channel calls, and the HTML
report carries a one-line "How this is calculated" note pointing at the
share line. A mono call **never enters the denominator**: mono-analyzed
calls report into the *Best-effort mono observations* block with their
own counts (measured silence timing from one mixed channel; talk-over
and barge-in attribution comes from a two-channel recording). With zero
dual-channel calls no score renders: the report states why and shows the
mono observations alone. Every number keeps its own denominator, because
one blended score would hide exactly the distinction the tool exists to
draw (see [METHODOLOGY.md](../METHODOLOGY.md)). The share sits beside
the **evidence coverage** block (a lane is one evidence path --
dual-channel timing, mono best-effort, refused with its reason -- each
carrying the count this run measured, so a lane reads as assessed only
when it carried evidence), a per-category breakdown (counts plus the
worst measured magnitude in each category), and the worst-calls ranking,
each call linking to its own per-call autopsy report, generated alongside
its envelope -- so `hotato pin` works straight from a folder scan.

The scan is deterministic end to end: the same directory with the same
flags produces byte-identical CLI text and a byte-identical HTML report,
and the outputs are content-addressed (`scn-` + 12 hex over the sorted
file-content manifest plus the analysis flags). The summary envelope
(`scan-<id>.json`) stores the aggregate with a `recorded_at` provenance
stamp written once, when that content is first seen; a re-run of
unchanged content resolves to the same file and leaves it untouched.

**Trend.** When prior summary envelopes for the same directory sit in the
output dir, the report renders a run-over-run strip from them -- each
prior run's share and critical count under its stored provenance
timestamp, with the current run beside them. The page stays
byte-identical given the same directory and the same prior-run store.

**Recurrence states.** An incident kind present in the current run that
also appears in stored prior runs of the same directory prints a
recurrence line, in the CLI text and in the report, each line carrying a
measured state:

```
RECURRING: DEAD AIR in 7 of 38 calls this run (23 in the stored window). Also present in 3 prior run(s): 2026-07-08T09:00:00Z, 2026-07-15T09:00:00Z, 2026-07-22T09:00:00Z.
```

The states, all derived from stored facts: `observed` (1-2 calls carry
the kind across this run plus the stored prior runs), `RECURRING` (3+),
`RECURRING, LOW SAMPLE` (3+ but the eligible dual-channel sample is
under 20 calls), and `ELEVATED` (this run and the most recent comparable
prior run -- same analysis policy, same evidence lanes, 20+ eligible
dual-channel calls in both -- have Wilson 95% intervals on the kind's
per-call rate that do not overlap, this run higher). Every count and
date is a measured aggregate or a stored envelope's `recorded_at`
provenance -- never extrapolation -- so the same directory and the same
prior-run store always print the same lines. The platform health
commands run the same aggregate over their download directory, so
re-running `hotato scan --from vapi` week over week builds the store the
recurrence lines read from.

`--cost-config` renders est. cost totals across the analyzed calls, from
your own per-incident figures, exactly as above. For one recording,
`hotato scan --stereo call.wav` lists that call's candidate turn-taking
moments, byte-for-byte on every run.

## Build against build: `hotato scan DIR --against PREVIOUS`

Record the same calls against two builds, scan both, and ask whether any
call got worse:

```bash
hotato scan ./build-b-calls --against ./build-a-calls --fail-on-worse
hotato scan ./build-b-calls --against hotato-output/scan-<id>.json --tolerance 0.25
```

`PREVIOUS` is the earlier build's folder of recordings (scanned the same
way, nothing written for it) or a scan summary envelope an earlier
`hotato scan DIR` stored (`scan-<id>.json`; an envelope stored by an older
release lacks the per-kind numbers and is refused with that reason). The
gate is separate from the trend strip, which reads prior runs of the same
directory; here you name the run to compare against.

Calls are matched by file name (the path inside the folder). Per call and
incident kind, only CRITICAL incidents decide:

| Verdict | When |
| :-- | :-- |
| worse | the critical count rose; or, with the count unchanged, the worst critical magnitude rose by more than the tolerance |
| better | the critical count fell; or, with the count unchanged, the worst critical magnitude fell by more than the tolerance |
| same | neither |

The magnitude is the incident's primary measurement: `overlap_sec` for
talk-over and barge-in, `gap_sec` for dead air. The tolerance is
`--tolerance SEC` (default 0.15); a change of exactly the tolerance is
same. A call is worse if any kind is worse, else better if any kind is
better. Changes in WARNING incidents (a latency spike, a short overlap) are
listed on their own and never change a verdict or the exit code. A call in
only one of the two runs is listed as unmatched and never fails the gate.

Text output is the usual folder report, then a tally line and a table of the
calls that changed (every matched call is in the JSON):

```
  build gate vs build-a (folder): 1 worse, 0 better, 2 same of 3 matched calls; 0 with warning changes (reported, never gating); 1 unmatched; tolerance 0.15s
  CALL      VERDICT  KIND          PREVIOUS -> CURRENT
  call.wav  worse    barge-in      critical 0 -> 1 (worst 1.80s)
  unmatched, only in this run: new.wav
  gate: WORSE
```

With `--format json` the folder envelope gains an additive `gate` block
(`result`, `tally`, `tolerance_sec`, per-call `calls`, `unmatched`).
A one-channel recording is compared on its silences only; `silences_only` in
the block, the text output and the HTML report say so. A matched pair with a
refusal, a call not judged, or one channel in one run and two in the other is
listed under `not_judged` in that block instead of under
`calls`, even if an incident was heard. The remaining pairs keep their own
results, but the overall `result` is `not_judged`: fewer incidents could just
mean that less was heard. The HTML report shows the same overall result.

Exit codes: 1 when `--fail-on-worse` is set and a judged pair is worse;
otherwise 2 for an incomplete gate, 0 for a complete one.
Exit 2 also covers unusable input (a `PREVIOUS` that is neither a folder nor a scan
envelope, no call matching by file name, a negative tolerance, or the gate
flags without `--against`). When the two runs used different `--min-gap`
values the text says so. Everything is read from the two runs' measured
numbers, so the same two inputs print the same output.

## `hotato pin <autopsy-ref>`: incident to contract

`hotato pin` turns one autopsy incident into a portable `.hotato` failure
contract -- that clip, its frame evidence, its thresholds, frozen --
through the same contract machinery (`hotato contract create` on the
recording at the incident's onset):

```bash
hotato pin apx-cc33f46fad58        # the first eligible critical incident
hotato pin apx-cc33f46fad58#2      # one specific incident
```

Resolution is offline, from the persisted envelope under
`./hotato-output/` (or `--from DIR`). Before delegating, pin re-hashes
the source recording: the CURRENT bytes must still hash to the pinned
autopsy id, so a file that changed on disk refuses rather than binding a
different call.

The incident kind maps to the contract's expect decision: BARGE-IN and
TALK-OVER -- the floor-holding events the yield/hold contract vocabulary
expresses -- default to `--expect yield` (the caller held the floor), and
`--expect hold` records the human's call that the agent was right to keep
talking. A mono-derived incident refuses (contracts require the
two-channel deterministic path); DEAD AIR and LATENCY SPIKE are
silence-timing measurements with no caller onset to pin, and ECHO
SUSPECTED is a caveat, so those refuse with the reason too. Every refusal
-- malformed ref, unknown id, rank out of range, missing or changed
source, mono -- exits 2 and leaves no artifact.

Success prints the bundle dir and the CI step:

```bash
hotato prove --contracts contracts
```

## est. cost, only from your figures

Cost lines render only when you supply your own per-incident figures;
hotato ships no default dollar amount:

```bash
hotato check call.wav --cost-config costs.json
```

```json
{"currency": "USD",
 "per_incident": {"dead-air": 3.0, "barge-in": 2.0,
                  "talk-over": 2.0, "latency-spike": 1.0}}
```

Each priced incident gets an `est. cost` line naming the kind the figure
came from, and the summary totals them. With no config, no figure
appears anywhere.

## The bundled examples

Three deterministic rendered example calls live in `examples/autopsy/`
(seeded renderer, seed = `sha256(id)`, byte-identical on any machine) --
rendered demonstrations of the failure patterns, one each:

```bash
hotato check examples/autopsy/audio/autopsy-01-barge-in-say-do.example.wav
hotato check examples/autopsy/audio/autopsy-02-latency-dead-air.example.wav
hotato check examples/autopsy/audio/autopsy-03-talk-over.example.wav
```

## From an incident to a regression gate

Turn one incident into a standing CI gate:

```bash
hotato pin apx-cc33f46fad58#2                # incident -> portable contract
hotato prove --contracts contracts           # the CI gate
```

The labeled-review path does the same through `hotato check --rank`:

```bash
hotato check call.wav --rank                  # ranked candidates + the label command
# Use #1 only if that row shows a pin command.
hotato pin --promote .hotato/investigate-state.json#1 --expect yield
hotato contract verify contracts/ --junit hotato.xml   # the CI gate
```

## Scope and method

Deterministic energy measurement over time: per-frame RMS, a transparent
activity threshold, and the timing walk between the tracks. Timing and
floor-holding, not intent or transcription -- the scanner cannot know
whether a caller sound was "mhm" or "stop", so what it reports is measured
timing, not an accuracy score. See [METHODOLOGY.md](../METHODOLOGY.md).

## Calls that could not be judged

When a voice is too quiet against the noise, or is also heard on the other
channel loudly enough to hide the other voice, the report says "not judged" with the reason
and what to change in the recording, and `hotato check` exits 2 if nothing was
found. Read it as "unknown", never as "clean". A caller sound of up to 1.0 s
that the agent talked through is shown as a short overlap to listen to and is
not counted. The limits are in
[METHODOLOGY.md](../METHODOLOGY.md#when-a-recording-is-not-judged).

## Which channel is the caller

Autopsy reads the caller on the left channel (channel 0) and the agent on the right (channel 1) unless told otherwise: `hotato check call.wav --caller-channel right` reads the other way round. Channel order can vary by recording type. Every report says which side it took as the caller and why: a `channels:` line in the terminal, `channel_mapping` in the JSON, a "channel map" row in the HTML. Folder reports (`hotato scan DIR`) say it once and count the calls that look swapped.

Reading a swapped recording the wrong way turns a missed interruption into a talk-over and a warning into a critical, with no error. So the report warns when the recording looks swapped: the channel taken as the caller speaks first, at least 1.0 s before the other channel, and speaks for longer overall (at least 1.5 times as long once each side has 2 turns, since about equal talk time is an ordinary call the caller opened). It only warns; it never swaps for you.

Measured on 196 two-channel recordings (the repository's fixture sets, bundled calls and the 12 real Vapi probe calls), in their right order and with the channels swapped: 0 false warnings in the right order; the warning fired on 161 swapped copies (82.1%; 69% to 100% per set). The 1.5 margin came later: on 300 labelled calls where the caller often opens, false warnings fell from 82 to 21 and swaps caught from 141 to 119; on 186 recordings of this repository it stays at 0 false warnings and catches 135 swaps instead of 152. The fixture sets are agent-first by design, so an outbound call that the human answers first falls outside that measurement and can trigger a false warning; a call the warning misses reads as a normal recording, so check the mapping once per platform.
