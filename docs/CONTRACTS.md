# Failure contracts

A failure contract packages ONE call moment into a portable, private
bundle: audio, frame-level timing evidence, an input-health report, a
PR card, a CI pass/fail policy, and the commands to replay and
re-verify it. It is the CI object -- `hotato contract verify` re-scores
a directory of contracts and exits non-zero when one regresses.

A contract's label always comes from a human (`label_source` is frozen
to `"human"`). Hotato measures whether the recorded timing matched that
label; `contract verify` re-measures the SAME recording later and
reports pass/fail.

> **A contract bundle contains call audio (`audio/event.wav`).** Do not
> commit a raw customer contract to a public repository; treat it like
> any recording of a caller. Use sanitized fixtures (synthetic or
> consent-cleared) for anything public, and keep customer contracts in a
> private repository or controlled artifact storage. `--include-identifiers`
> also writes a source basename and candidate ref into `contract.json`
> and the card; leave it off by default. This covers metadata only --
> full audio-handling rules are in
> [`SECURITY.md`](../SECURITY.md#audio-handling).

## Two lanes: same command, two different proofs

| | Lane A -- frozen recording | Lane B -- replay | Lane C -- fresh recapture |
| --- | --- | --- | --- |
| **Re-scores** | the SAME `audio/event.wav` the contract was created from | a new call: the pinned caller channel replayed against the agent under test, recorded in this run | a new recording of the SAME stimulus against your live agent |
| **A pass proves** | the evidence, policy, and scorer are still intact and still agree with the human label | the agent under test, given this incident's caller audio, now meets the label | the live agent's behavior on that stimulus still matches the label |
| **Leaves open** | whether the agent's behavior has changed since | how faithfully the bridge reproduces the real carrier and earlier conversation ([`docs/REPLAY.md`](REPLAY.md)) | nothing extra -- this lane speaks to the live agent |
| **Runs** | every push: `contract verify contracts/` | every push: `contract verify contracts/ --replay --agent TARGET` | when you recapture by hand or on a schedule -- see [`docs/RECAPTURE.md`](RECAPTURE.md) |

A frozen-recording pass is necessary but not sufficient: the recording
never changes, so it can only fail if someone edits the bundle's audio
or policy, and a pinned bad call stays red whatever you fix. Replay
([`docs/REPLAY.md`](REPLAY.md)) is the lane that turns green when the
agent is fixed: it runs the pinned caller against the agent built from
the pull request and scores the new call. A recapture
([`docs/RECAPTURE.md`](RECAPTURE.md)) checks the deployed agent over its
real phone or WebRTC path.

## The bundle

`hotato contract create` writes one self-contained directory, `<id>.hotato/`:

```
refund-cutoff-001.hotato/
  contract.json                      # the contract itself (schema hotato.contract.v1)
  audio/event.wav                    # the (clipped) two-channel recording, or the mono file
  evidence/
    frames.jsonl                     # per-frame timing evidence behind every measurement
    timeline.html                    # the to-scale caller/agent timeline, self-contained
    trust.json                       # the input-health (trust doctor) report
    card.svg                         # a self-contained 1200x630 SVG card (redacted by default)
  traces/                            # holds traces/voice_trace.jsonl when a voice trace is attached
  source/
    call_metadata.json               # redacted-by-default: stack, category, expect
    stack_config_snapshot.json       # placeholder until populated by hand
  policy/verify.yaml                 # the saved policy for verification
  reports/
    initial.html                     # the full scored report at creation time
    after.html                       # placeholder until a fix is re-captured and verified
  provenance.json                    # who/when/how this contract was created
  ci/
    github-action.yml                # a weekly + on-push CI scaffold
    junit.xml                        # this ONE contract's JUnit result at creation time
```

Every path above is also recorded, machine-readable, in
`contract.json["bundle"]["paths"]`.

## Create

From a candidate a sweep or scan already surfaced:

```bash
hotato scan --stereo call.wav --format json --out candidates.json
hotato pin --promote candidates.json#1 \
    --expect yield --id refund-cutoff-001 --out contracts
```

`#1` must be a barge-in or talk-over row (`overlap_while_agent_talking` or
`agent_start_during_caller`). A yield/hold contract measures what the agent
does when the caller cuts in, so `pin` refuses a dead-air, slow-reply or echo
row and lists the rows it can pin. `--onset` is held to the same rule: a time
must match an overlap onset within 0.02 seconds. Promotion checks the
kind and time again on the source recording.

The scan stores the recording’s basename and local folder. If you move the
recording, pass `--folder DIR` to `pin`.

Or start from a raw two-channel recording (use one of the two ways per contract ID):

```bash
hotato contract create --stereo bad-call.wav --onset 42.18 \
    --expect yield --id refund-cutoff-001 --out contracts \
    --max-talk-over 0.6 --max-time-to-yield 1.0
```

Both forms wrap the SAME round-trip guarantee `hotato pin`
gives: the moment is scored immediately, and a not-scorable input (the
agent silent at the onset, an unreadable file, a bad channel map) is
refused with a clear reason and exit code 2 -- no bundle is written. A
single-channel (mono) recording passed as `--stereo` is rejected:
caller and agent cannot be told apart on one channel.

`--caller FILE --agent FILE` (two mono WAVs) is a third input form,
scored and clipped identically.

### Redaction

By default the bundle and card hide a candidate ref and a source
recording's basename. Pass `--include-identifiers` to show them (in
`source/call_metadata.json`, `contract.json`, and `evidence/card.svg`).

### The opt-in diarized-mono path

A single-channel recording can still become a contract, through the
SAME quality-gated diarizer front-end the diarized-mono score
uses:

```bash
hotato contract create --mono call.wav --diarize \
    --expect yield --id refund-cutoff-002 --out contracts
```

This keeps an indicative-only verdict in its tier: a `low`-confidence
separation tier carries `measurement.indicative_only: true` into
`contract.json` and every renderer; a `refuse` tier (not two clean
parties, extreme overlap, unstable segmentation, voices too similar) is
refused exactly like a plain mono file, with the specific reason. This
evidence lives in `evidence/trust.json`'s separation confidence tier:
`evidence/timeline.html` points there instead of the frame-level
to-scale timeline (`evidence/frames.jsonl`) a dual-channel contract
carries.

## Verify

```bash
hotato contract verify contracts/
hotato contract verify contracts/ --format json --junit contracts-junit.xml
hotato contract verify contracts/refund-cutoff-001.hotato --html verify.html
```

`DIR` is a contracts directory (every `*.hotato` subdirectory carrying a
`contract.json`) or one bundle directly. For each contract, `verify`
re-scores the SAME bundled audio against the SAME policy in its own
`contract.json` -- this is what changes after an engine upgrade, a
threshold change, or a re-captured recording swapped into
`audio/event.wav` -- and reports pass/fail per contract and overall.

A contract also keeps the pause rule it was pinned under. One pinned by release
2.10 or earlier still counts a short agent pause as a yield. A new contract carries `scorer.config_marker`
`default-score-config+pause-rule-0.70+caller-tail-0.20`: an agent that pauses for
under 0.70 s and goes on once the caller is done has not yielded, also when the
last 0.20 s of the caller's word is still heard. One pinned by 2.11.1
up to 2.11.3 lacks the last part and can fail an agent that talked on. A diarized mono contract keeps
the earlier reading. Pin the call again to move an old contract to the rule.
Hotato 2.11.3 and earlier do not know the new marker and count every short pause in
such a contract as a stop, without a warning: update hotato everywhere your tests
run before you pin new ones.

One rule holds for every contract, whenever it was pinned: a yield test fails when
the agent stops and then talks over the same caller turn again for more than
0.815 s. A pause of up to 0.25 s of either side does not end that talk-over; only the
time when both are heard is counted. Pinning again does not change this.

Exit codes are the CI contract:

| Exit | Meaning |
| ---: | --- |
| `0` | every contract passes |
| `1` | at least one regressed (or is no longer scorable), or an embedded assertion deterministically FAILed (below -- it still counts toward this exit) |
| `2` | usage error, empty directory, missing or corrupt `contract.json`, unreadable transcript or malformed assertions |

`--junit` writes one `<testcase>` per contract; the workflow
`hotato init starter` writes runs this on push, on PR, and weekly, and
publishes the JUnit file as an artifact.

By default `verify` re-measures stored evidence, not the current agent.
A green CI run here means the evidence, policy, and scorer are
still intact; checking today's deployed agent takes the fresh-recapture
lane above. See
[`docs/RECAPTURE.md`](RECAPTURE.md#claim-language-what-each-kind-of-evidence-lets-you-accurately-say)
for exactly what each kind of evidence lets you claim.

### Embedded assertions (optional)

A contract can carry its own `assertions` block (schema
`hotato.contract.v1`; see `schema/contract.v1.json`) -- the same
`{version, assertions}` document as an `assertions.yaml`. When present, `contract verify` evaluates it through
the SAME `assert.v1` engine and reports it as a per-contract
`assertions` field, separate from the timing pass/fail in
`summary`/`passed`. Pass `--transcript FILE` (a plain JSON array of
`{role, text, start, end}` turns, or hotato's own `{"segments": [...]}`
shape) to give transcript context to `phrase`/`pii`/`policy`
assertions; `tool_call` assertions read the bundle's own attached trace
(`traces/voice_trace.jsonl`) if one exists. A `mock_backend` can replay
that trace into an in-memory sandbox for `state` assertions. See the
[worked booking example](SIMULATE.md#check-tool-calls-and-final-mock-state).
`--replay` scores new audio, so the old trace is not evidence for that run.
Missing context reports `INCONCLUSIVE` (`inconclusive_policy: refuse`
gates this as exit 2). A deterministic FAIL contributes to the batch's nonzero
exit code exactly like a timing regression; the batch result also
carries a separate `assertions_failed` count. See
[`schema/assert.v1.json`](../src/hotato/schema/assert.v1.json) for the
result shape and `hotato.assert_` for the deterministic kinds.

## Inspect

```bash
hotato pin --inspect contracts/refund-cutoff-001.hotato
hotato pin --inspect contracts/refund-cutoff-001.hotato/contract.json --format json
```

## Pack / unpack

A bundle directory travels as one file:

```bash
hotato pin --pack contracts/refund-cutoff-001.hotato
# -> contracts/refund-cutoff-001.hotato.pack (deterministic; a MANIFEST.sha256.json
#    of every member travels inside it)

hotato pin --unpack contracts/refund-cutoff-001.hotato.pack \
    --out restored/refund-cutoff-001.hotato
# every member is verified against the packed sha256 manifest; any mismatch
# (a corrupt or tampered archive) is refused (exit 2) and nothing partial is
# left behind
```

Packing the SAME bundle directory twice produces byte-identical
archives (sorted member order, fixed timestamps, and every other value
written into each member's ZipInfo, including its `create_system`
byte): a contract's pack is a pure function of its bundle contents,
deterministic for a fixed hotato version. Byte-identical re-runs are
verified in CI on Linux x86_64, Python 3.10, 3.11, and 3.12 -- see
[VALIDATION.md](VALIDATION.md) Job 1.

### Security: unpack treats an archive as hostile input

A `.hotato` archive travels between teams, so `contract unpack`
verifies everything about it before trusting a single byte. Before or
during extraction it refuses (exit 2) on any of the following, writing
only inside a scratch temp directory removed on any failure:

* path traversal (`..`), absolute paths, and Windows-style backslash /
  drive-letter paths (`C:\...`) in a member name;
* symlink members and encrypted members;
* duplicate member names;
* any member not declared in its own `MANIFEST.sha256.json`;
* more members than a legitimate bundle could plausibly need;
* a declared or measured decompressed size past the cap (default 512
  MiB; set `HOTATO_CONTRACT_MAX_UNPACK_BYTES` or pass `--max-bytes` to
  raise it for a trusted archive) -- checked against the bytes measured
  live during extraction, beyond what the archive's own (untrusted)
  size metadata claims;
* a single member whose compression ratio is far beyond anything a
  legitimate bundle member produces (a zip-bomb signal), even under the
  total-bytes cap.

The sha256-per-member check (above) still runs on top of all of this: a
member can pass every hardening check and still be refused for not
matching the packed manifest.

## CI

The minimal wiring (`hotato init starter` and the drop-in [`ci/github_action.yml`](../ci/github_action.yml) run the same
check through `hotato prove --contracts`):

```bash
uvx hotato contract verify contracts/ --junit contracts-junit.xml \
    --format json > contracts-verify.json
```

Gate a pull request or a scheduled job on the process exit code; do not
parse stdout to decide pass or fail.

## What a contract proves, precisely

Hotato proves timing behavior against this explicit contract -- not
authorization, identity, compliance, or policy safety. `verify` reports
coincidence, not causation: a passing re-verify after a config change
coincides with the change, distinct from a controlled experiment. See
`docs/VALIDATION.md` and `docs/THREAT-MODEL.md`.

## Read more

- Proving the CURRENT agent, not just the frozen recording:
  [`docs/RECAPTURE.md`](RECAPTURE.md)
- The underlying regression-fixture primitive `contract create` wraps:
  [`docs/BAD-CALL-TO-CI.md`](BAD-CALL-TO-CI.md)
- Battery-scale before/after proof: [`docs/FIX-LOOP.md`](retired/FIX-LOOP.md)
- Input-health (trust doctor): [`docs/TRUST.md`](TRUST.md) ·
  [`docs/TRUST-MATRIX.md`](TRUST-MATRIX.md)
- Diarized-mono scoring: [`docs/DIARIZE.md`](DIARIZE.md)
- PR cards (one measured moment as an image): [`docs/CARDS.md`](retired/CARDS.md)
- Voice traces over OpenTelemetry: [`docs/OTEL-VOICE-CONVENTIONS.md`](OTEL-VOICE-CONVENTIONS.md) ·
  [`docs/OTEL-EXPORT.md`](OTEL-EXPORT.md)
- Audio-handling rules (what raw audio may contain, redaction limits,
  distribution): [`SECURITY.md`](../SECURITY.md#audio-handling)
