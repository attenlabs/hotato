# hotato docs

Your voice agent talks over people. hotato has the timestamps. It finds where on your real calls, names the setting to change, and proves the fix in CI.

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
- [AB.md](AB.md) - `hotato ab`: replay the same pinned calls against two agent versions, pass-rate difference with a confidence interval
- [IMPROVE.md](IMPROVE.md) - `hotato improve`: tune one prompt or settings file against your pinned calls, keep only what raises the pass rate
- [RELEASE-COMPARE.md](RELEASE-COMPARE.md) - `hotato release compare`: what moved between two releases, per dimension
- [GETTING-STARTED.md](GETTING-STARTED.md) - one path from first touch to a CI gate
- [BAD-CALL-TO-CI.md](BAD-CALL-TO-CI.md) - one bad call to a CI gate, step by step
- [INIT.md](INIT.md) - `hotato init`: wire the checks into your agent repo
- [STARTER.md](STARTER.md) - `hotato init starter`: the starter kit
- [PYTEST.md](PYTEST.md) - the pytest fixtures
- [WHY.md](WHY.md) - four timing failures a text-level eval cannot see

## Your platform

- [CONNECT.md](CONNECT.md) - store a stack's credentials once
- [MONITOR.md](MONITOR.md) - `hotato monitor`: check every new production call, alert on a rule, turn a bad call into a test
- [INGEST.md](INGEST.md) - `hotato ingest`: a webhook-driven scan of every completed call for candidate moments
- [IMPORT.md](IMPORT.md) - `hotato import`: bring tests from Bluejay, Roark, Coval, Vapi, ElevenLabs or Cekura
- [MIGRATE.md](MIGRATE.md) - moving from a hosted tool: import its tests, check its recordings
- [ADAPTER-STATUS.md](ADAPTER-STATUS.md) - per-stack pull, endpoint, and channel-separation status
- [INTEGRATIONS-COVERAGE.md](INTEGRATIONS-COVERAGE.md) - every voice platform covered, how its calls arrive, and whether the voices come on separate channels
- [INTEGRATIONS.md](INTEGRATIONS.md) - ElevenLabs, Deepgram Voice Agent and Telnyx: variables and first commands
- [integrations-pipecat-livekit.md](integrations-pipecat-livekit.md) - one line in a Pipecat eval or LiveKit test asserts the turn-taking checks
- [livekit-reporter.md](livekit-reporter.md) - a turn-taking report for every LiveKit session
- [pipecat-observer.md](pipecat-observer.md) - a turn-taking report for every Pipecat bot session

## Test callers, judges and load

- [SCENARIOS.md](SCENARIOS.md) - write test callers from a system prompt, a sentence, a table or a failed call
- [SIMULATE.md](SIMULATE.md) - `hotato simulate`: a scenario through a scripted caller to a deterministic, labelled conversation
- [JUDGE.md](JUDGE.md) - `hotato judge`: score what a call said, with a local model or deterministic assertions
- [REDTEAM.md](REDTEAM.md) - `hotato redteam`: 21 adversarial caller scripts against a chat agent, a verdict per probe
- [LOAD.md](LOAD.md) - `hotato load`: a declared workload against a voice agent, judged against declared limits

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

- [ENVIRONMENT.md](ENVIRONMENT.md) - model authentication, judge model, reviewer display name, and retired-command notices
- [API.md](API.md) - the stdlib-only scoring core, Python API
- [SDK.md](SDK.md) - the Python and TypeScript SDKs: the commands' JSON output from code
- [LOCAL-MODELS.md](LOCAL-MODELS.md) - `hotato doctor` and the local models and weights some commands use; no paid API
- [LOCAL-UI.md](LOCAL-UI.md) - `hotato ui`: the console on your own machine, on a SQLite file
- [SELF-HOST.md](SELF-HOST.md) - `hotato cloud serve`: run the team console yourself
- [CLOUD-API.md](CLOUD-API.md) - the team app's `/api/v1` endpoints, generated from its OpenAPI document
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

- [good-first-issues.md](good-first-issues.md) - small tasks, each with the file to change and what done looks like
- [CONTRIBUTING-PACKAGES.md](CONTRIBUTING-PACKAGES.md) - adding a whole command package without editing `cli.py`
- [SUBMITTING.md](SUBMITTING.md) - the full path from a call to a merged corpus entry
- [CORPUS-GOVERNANCE.md](CORPUS-GOVERNANCE.md) - consent, PII, and publishing rules for contributed calls
- [RELEASE-CHECKLIST.md](RELEASE-CHECKLIST.md) - the maintainer gates to clear before a release
- [TRUTH-CHECK.md](TRUTH-CHECK.md) - the nightly read-only check that the live product does what hotato.dev says

See also the repository [`CONTRIBUTING.md`](../CONTRIBUTING.md), [`SECURITY.md`](../SECURITY.md), and [`CHANGELOG.md`](../CHANGELOG.md).
