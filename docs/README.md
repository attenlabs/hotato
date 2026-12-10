# hotato docs

Your voice agent cuts callers off. hotato finds where on your real calls, tells you which setting to change, and proves the fix in CI.

## The loop

Five commands: `check` one recording (or `scan --from vapi|retell|twilio` to
pull recent calls), `pin` the incident as a contract file in your repository,
and `prove` re-checks the pinned evidence on every pull request, holding the
build red until the failure clears. `init` adds the GitHub Action and the
starter files.

New here? Run `hotato check --demo`, then `hotato check ./call.wav` on one of
your own recordings (**[AUTOPSY.md](AUTOPSY.md)**), or follow
**[GETTING-STARTED.md](GETTING-STARTED.md)** from first touch to a CI gate.
Every command, with an example: **[CLI.md](CLI.md)**. Commands removed in 2.0.0
and what replaced them: **[RETIRED.md](RETIRED.md)**.

## Find, pin, prove

- [FIX.md](FIX.md) - `check --platform`: which setting to change for each incident, and how `prove --replay-agent` proves the change
- [AUTOPSY.md](AUTOPSY.md) - `check` and `scan`: one recording (or a folder, or your platform's recent calls) in, the incident list out; `pin` turns an incident into a check
- [INVESTIGATE.md](INVESTIGATE.md) - `check --rank`: one recording in, ranked candidate moments out
- [ANALYZE.md](ANALYZE.md) - a folder of recordings in, the worst moments ranked
- [EXPLAIN.md](EXPLAIN.md) - `check --explain`: root-cause-by-layer attribution from existing results
- [EVIDENCE-CONTRACT.md](EVIDENCE-CONTRACT.md) - the four-tier evidence policy: what every verdict stands on
- [CONTRACTS.md](CONTRACTS.md) - failure contracts: a portable CI bundle of one call moment
- [CI.md](CI.md) - `prove` and the GitHub Action: fail the pull request on the pinned evidence, offline
- [REPLAY.md](REPLAY.md) - replay a pinned caller against the agent under test in CI
- [RECAPTURE.md](RECAPTURE.md) - prove the current agent, not the frozen recording
- [GETTING-STARTED.md](GETTING-STARTED.md) - one path from first touch to a CI gate
- [BAD-CALL-TO-CI.md](BAD-CALL-TO-CI.md) - one bad call to a CI gate, step by step
- [INIT.md](INIT.md) - `hotato init`: wire the checks into your agent repo
- [STARTER.md](STARTER.md) - `hotato init starter`: the starter kit
- [PYTEST.md](PYTEST.md) - the pytest fixtures
- [WHY.md](WHY.md) - four timing failures a text-level eval cannot see

## Your platform

- [CONNECT.md](CONNECT.md) - store a stack's credentials once
- [IMPORT.md](IMPORT.md) - `hotato import`: bring tests from Bluejay, Roark, Coval, Vapi, ElevenLabs or Cekura
- [MIGRATE.md](MIGRATE.md) - moving from a hosted tool: import its tests, check its recordings
- [ADAPTER-STATUS.md](ADAPTER-STATUS.md) - per-stack pull, endpoint, and channel-separation status
- [INTEGRATIONS.md](INTEGRATIONS.md) - ElevenLabs, Deepgram Voice Agent and Telnyx: variables and first commands
- [integrations-pipecat-livekit.md](integrations-pipecat-livekit.md) - one line in a Pipecat eval or LiveKit test asserts the turn-taking checks
- [livekit-reporter.md](livekit-reporter.md) - a turn-taking report for every LiveKit session
- [pipecat-observer.md](pipecat-observer.md) - a turn-taking report for every Pipecat bot session

## Working with audio and traces

- [TRUST.md](TRUST.md) - is this recording scorable?
- [TRUST-MATRIX.md](TRUST-MATRIX.md) - the input-condition-to-behaviour contract for the trust check
- [TRUST-GALLERY.md](TRUST-GALLERY.md) - eight recordings, eight verdicts, verbatim output
- [CHANNELS.md](CHANNELS.md) - which channel is the caller, `--caller-channel`, and the swap warning
- [DIARIZE.md](DIARIZE.md) - diarize a mono recording to make it scorable
- [TRANSCRIBE.md](TRANSCRIBE.md) - attach a transcript beside the timing score
- [FULL-DUPLEX.md](FULL-DUPLEX.md) - score the moment both sides speak at once
- [REPORTS.md](REPORTS.md) - the HTML, Markdown and CSV reports
- [latency-waterfall.md](latency-waterfall.md) - per-hop latency waterfall from a scored call
- [LATENCY-STAGES.md](LATENCY-STAGES.md) - per-turn STT, LLM, TTS, and end-to-end latency from Pipecat or LiveKit OTel traces
- [OTEL-VOICE-CONVENTIONS.md](OTEL-VOICE-CONVENTIONS.md) - the `hotato.voice` OpenTelemetry conventions
- [OTEL-EXPORT.md](OTEL-EXPORT.md) - export findings as OTel spans

## Reference

- [API.md](API.md) - the stdlib-only scoring core, Python API
- [METHODOLOGY.md](../METHODOLOGY.md) - how the timing measurement works, end to end
- [BENCHMARK.md](BENCHMARK.md) - the measurement-error harness over labelled recordings
- [SECURITY-PACKET.md](SECURITY-PACKET.md) - one page for a security review: licence, data flow, provenance, SBOM, reporting
- [THREAT-MODEL.md](THREAT-MODEL.md) - which commands are offline, which reach the network
- [EGRESS.md](EGRESS.md) - every network path in the package, with the flag that turns it on and its default
- [SUPPLY-CHAIN.md](SUPPLY-CHAIN.md) - how releases are built and published
- [INCIDENT-RESPONSE.md](INCIDENT-RESPONSE.md) - severity levels, roles, notification and post-mortems
- [VERSIONING.md](VERSIONING.md) - SemVer, the public surface, deprecation windows
- [VALIDATION.md](VALIDATION.md) - the separate jobs hotato is validated on
- [EVIDENCE-PACK.md](EVIDENCE-PACK.md) - the reproducible proof artifacts, ranked
- [GALLERY.md](GALLERY.md) - every image and worked example, each reproducible
- [COMPARE.md](COMPARE.md) - where hotato sits next to broad QA platforms
- [evidence/README.md](evidence/README.md) - the evidence standard: what counts, and ranking
- [case-studies/README.md](case-studies/README.md) - the honesty standard every case study meets

## Contributing

- [SUBMITTING.md](SUBMITTING.md) - the full path from a call to a merged corpus entry
- [CORPUS-GOVERNANCE.md](CORPUS-GOVERNANCE.md) - consent, PII, and publishing rules for contributed calls
- [RELEASE-CHECKLIST.md](RELEASE-CHECKLIST.md) - the maintainer gates to clear before a release

See also the repository [`CONTRIBUTING.md`](../CONTRIBUTING.md), [`SECURITY.md`](../SECURITY.md), and [`CHANGELOG.md`](../CHANGELOG.md).
