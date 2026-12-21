# `hotato check --rank`: one recording in, ranked candidate moments out

Point it at one recording -- a local dual-channel WAV, or a live pull by
call id -- and it authenticates the source, runs the input-health gate,
scans for candidate turn-taking moments, and prints the exact command to
turn each barge-in or talk-over into a CI-ready contract (signed only with a signing key).
Dead air prints `not pinnable: dead air (silence timing)` and a slow reply
prints `not pinnable: latency spike (silence timing)`
instead: a yield/hold test measures what the agent does when the caller cuts
in, so it cannot stand in for a silence.

```bash
hotato pin --promote .hotato/investigate-state.json#1 --expect yield
```

Use the number of a barge-in or talk-over row; the output prints the command
only for those. Pinning any other row is refused with the rows that can be
pinned (the rule is in `hotato.incident_actions`).

The one decision that stays with you: which candidate is a bug, and whether
the agent should have *yielded* (stopped) or *held* (kept talking through a
backchannel, noise, or ack). `"mhm"` and `"stop"` can sound identical by
energy, so the label is yours.

## Scan one recording

```bash
hotato check call.wav --rank                        # a local WAV
hotato check --rank --stack vapi --call-id abc123    # or pull live
```

Give it a local `SOURCE` path, or `--stack`/`--call-id`, never both.
`--stack` takes the [pull stacks](CONNECT.md), including Telnyx and the
[additional adapters](INTEGRATIONS.md). LiveKit and Pipecat capture in your own infra: run `hotato connect
--setup <name>` and pass the resulting WAV as `SOURCE`. `--allow-mono`
accepts a mono/mixed recording, but a summed channel can't score separated
candidates.

Flags: `--min-gap` (min. gap in seconds to surface, default `2.0`), `--top`
(candidate limit, default `10`, `0` = all), `--caller-channel` /
`--agent-channel`, `--state PATH` (default `.hotato/investigate-state.json`).

### What it reports

The text report highlights one candidate and prints its `pin` command if eligible,
capture origin, input health and verdict status. Use the rank in that
command: the highlighted moment need not be `#1`. `--all` shows the
other candidates up to `--top`. JSON output also respects `--top`;
the state file keeps every candidate.

```bash
hotato check call.wav --rank --all --top 0
```

## Capture origin: tracked every run

Every run tags how the audio arrived: `frozen_regression` (a pinned hotato
fixture, replayed exactly), `provider_pulled` (fetched live from the
stack's own recording API -- for the stronger, signed claim see
[RECAPTURE.md](RECAPTURE.md)), or `operator_asserted_local` (a local WAV,
taken at face value).

## The verdict gate

Trust runs in contract mode, the same crosstalk/leakage bar `hotato contract
create` checks. Two outcomes:

- **NOT SCORABLE** (mono, identical channels, a silent required channel): no
  candidates scanned, the reason named, exit `2`. Fix the input and re-run.
- **Verdict path REFUSED** (a suspected channel swap or crosstalk/leakage):
  candidates still surface; a labeled event carries a verdict once you fix
  the crosstalk or confirm the mapping with `--confirm-channels`. See
  [TRUST.md](TRUST.md).

Scan runs whenever the input is scorable, so candidates appear even when the
verdict path is refused.

## State and candidate refs

State persists to `.hotato/investigate-state.json` (run-numbered, atomically
written) with a ranked `candidates` list. Unlike a folder health summary, it is a
valid `FILE#N` candidate ref for `hotato pin --promote`. `#1` is the top-ranked candidate.

## Label a candidate into a contract

Your `--expect` goes straight to `hotato pin --promote`,
which mints a signed label-record bound to the exact decoded audio when a
signing key is configured. Without one, `label_authority` floors at
`asserted`.

```bash
hotato pin --promote .hotato/investigate-state.json#1 \
    --expect yield \
    --max-talk-over 0.6 --max-time-to-yield 1.0 \
    --reviewer "$USER" --out contracts
```

Writes `contracts/<id>.hotato/`. The id defaults to a slug from the source,
onset, and label; `--id` names it, `--force` overwrites. `--pre`/`--post`
(defaults `2.0`/`6.0`) set the clip window before/after the onset;
`--no-clip` keeps the full recording. If the mapping was refused, verify it and rerun `check --rank` with
`--confirm-channels` before pinning. The state carries the confirmed mapping.
Confirmation does not clear crosstalk. Source
basenames are redacted by default; `--include-identifiers` keeps them.

A contract, not a bare fixture, is the point: it carries the trust block,
the CI policy, and the exact `hotato contract verify` command -- the
handoff into [BAD-CALL-TO-CI.md](BAD-CALL-TO-CI.md) and
[CONTRACTS.md](CONTRACTS.md).

Scanning, the gate, and labeling all run offline; audio stays on your
machine unless you pull it from your own stack
([THREAT-MODEL.md](THREAT-MODEL.md)).

## Exit codes

`hotato check --rank`:

- **`0`** -- candidate-eligible: trust + scan ran, candidates (if any)
  persisted. A verdict may still be refused; see `verdict_status`.
- **`2`** -- usage error (no `SOURCE`/`--stack`+`--call-id`, both given, a
  bad flag, a missing credential, an unreadable state file), or NOT
  SCORABLE.

`hotato pin`:

- **`0`** -- a CI-ready contract (signed only with a signing key) was written.
- **`2`** -- usage error (a bad `--expect`, a bad candidate ref, an
  unresolved source, an existing contract without `--force`), or not
  scorable.

## See also

- [BAD-CALL-TO-CI.md](BAD-CALL-TO-CI.md) -- the bad-call to CI-gate flow this feeds.
- [CONTRACTS.md](CONTRACTS.md) -- the failure-contract bundle.
- [TRUST.md](TRUST.md) -- the input-health scorability gate.
- [RECAPTURE.md](RECAPTURE.md) -- the stronger, signed fresh-recapture claim.
- CONVERSATION-TEST.md, SUITE-RUN.md -- the conversation-QA path.
