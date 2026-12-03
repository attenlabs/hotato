# hotato docs

Open-source voice agent testing and monitoring: simulate, evaluate, monitor, gate CI. Free to self-host, hosted when you want it.

## The platform at a glance

- Simulate: [SIMULATE.md](SIMULATE.md) (scenarios, the persona pack, red-team callers) and [TESTS.md](TESTS.md) (persona-driven conversation tests)
- Evaluate: [ASSERTIONS.md](ASSERTIONS.md), [RUBRIC.md](RUBRIC.md), [CONVERSATION-TEST.md](CONVERSATION-TEST.md) (per-dimension scorecards)
- Monitor: [MONITOR.md](MONITOR.md) (`hotato monitor`: Vapi and Retell production calls, alert rules to Slack, PagerDuty or a webhook)
- Review, trends and latency: [WORKSPACE.md](WORKSPACE.md) (review queue, trends) and [LATENCY-STAGES.md](LATENCY-STAGES.md)
- CI gate: [CI.md](CI.md) and [CONTRACTS.md](CONTRACTS.md)
- Team console: [CLOUD.md](CLOUD.md) (the team web app, self-hosted or hosted) and [SELF-HOST.md](SELF-HOST.md); its machine API: [CLOUD-API.md](CLOUD-API.md)
- Every command, with an example: [CLI.md](CLI.md)
- Atlas: [hotato.dev/atlas](https://hotato.dev/atlas/) (public voice-agent failure modes across stacks)

## Where to begin

Find what broke in your agent calls. Pin it and CI stays red until you fix it.
The loop: `autopsy` one recording (or `scan` a folder, or pull a platform's
recent calls with `vapi health`), `pin` the incident as a portable failure
check, and `prove` re-measures that stored evidence on every push, holding the
build red until a fresh recording of the same moment clears it. This index maps
every doc to the step it belongs to.

New here? Run `hotato autopsy ./call.wav` on one recording
(**[AUTOPSY.md](AUTOPSY.md)**), or start with
**[GETTING-STARTED.md](GETTING-STARTED.md)**. The whole loop on one page:
**[LIFECYCLE.md](LIFECYCLE.md)**. Wiring hotato into your own agent repo
(a config, a pytest test, a GitHub workflow and an AGENTS.md section in one
command): **[INIT.md](INIT.md)**.

## The loop: find what broke, then pin it

- [AUTOPSY.md](AUTOPSY.md) - `autopsy`, `scan`, and the `<stack> health` commands: one recording (or a folder, or your platform's recent calls) in, the incident list and health report out; `pin` graduates an incident
- [EVIDENCE-CONTRACT.md](EVIDENCE-CONTRACT.md) - the four-tier evidence policy: what every verdict stands on
- [CONTRACTS.md](CONTRACTS.md) - failure contracts: a portable CI bundle of one call moment
- [CI.md](CI.md) - `prove` and the CI gate: fail the pull request on the pinned evidence, offline
- [GETTING-STARTED.md](GETTING-STARTED.md) - one path from first touch to a CI gate
- [INIT.md](INIT.md) - `hotato init --ci github --agents`: wire talk-over, cut-off and dead-air checks into your agent repo; the LiveKit and Pipecat starter repos; the measured time to first finding
- [START.md](START.md) - guided first run on the bundled demo data
- [WHY.md](WHY.md) - four timing failures a text-level eval cannot see

## Continuous use

- [CONNECT.md](CONNECT.md) - store a stack's credentials once; feed every hotato command from your platform
- [ADAPTER-STATUS.md](ADAPTER-STATUS.md) - per-stack pull, endpoint, and channel-separation status
- [INTEGRATIONS.md](INTEGRATIONS.md) - ElevenLabs, Deepgram Voice Agent and Telnyx: variables and first commands
- [PRODUCTION-MONITORING.md](PRODUCTION-MONITORING.md) - turn production call events into offline regression candidates
- [WORKSPACE.md](WORKSPACE.md) - `hotato serve` and `hotato console`: the self-hosted team web workspace and the live call console
- [SELF-HOST.md](SELF-HOST.md) - run the full workspace in your own VPC

## Working with audio

- [TRUST.md](TRUST.md) - is this recording even scorable?
- [TRUST-MATRIX.md](TRUST-MATRIX.md) - the input-condition-to-behaviour contract for the trust check
- [TRUST-GALLERY.md](TRUST-GALLERY.md) - eight recordings, eight verdicts, verbatim output
- [DIARIZE.md](DIARIZE.md) - diarize a mono recording to make it scorable
- [TRANSCRIBE.md](TRANSCRIBE.md) - attach a transcript beside the timing score
- [FULL-DUPLEX.md](FULL-DUPLEX.md) - score the moment both sides speak at once

## Reference

- [API.md](API.md) - the stdlib-only scoring core, Python API
- [SDK.md](SDK.md) - the typed Python SDK facade over the CLI
- [MCP.md](MCP.md) - the hotato MCP server and its tools, over stdio
- [METHODOLOGY.md](../METHODOLOGY.md) - how the timing measurement works, end to end
- [SECURITY-PACKET.md](SECURITY-PACKET.md) - one page for a security review: licence, data flow, provenance, SBOM, reporting
- [THREAT-MODEL.md](THREAT-MODEL.md) - which commands are offline, which reach the network
- [SUPPLY-CHAIN.md](SUPPLY-CHAIN.md) - how releases and images are built, signed and verified
- [INCIDENT-RESPONSE.md](INCIDENT-RESPONSE.md) - severity levels, roles, notification and post-mortems
- [VERSIONING.md](VERSIONING.md) - SemVer, the public surface, deprecation windows, hosted API versions
- [EGRESS.md](EGRESS.md) - every network call site mapped to its command
- [VALIDATION.md](VALIDATION.md) - the three separate jobs hotato is validated on
- [EVIDENCE-PACK.md](EVIDENCE-PACK.md) - the reproducible proof artifacts, ranked
- [GALLERY.md](GALLERY.md) - every image and worked example, each reproducible
- [COMPARE.md](COMPARE.md) - where hotato sits next to broad QA platforms
- [evidence/README.md](evidence/README.md) - the evidence standard: what counts, and ranking
- [case-studies/README.md](case-studies/README.md) - the honesty standard every case study meets

## Lab: the deep toolkit

Every command in this section lives under `hotato lab` (`hotato lab --help`).
The public commands are durable. hotato lab moves faster, and every command
name that worked before 1.17 still runs unchanged.

### Investigate and evaluate

- [INVESTIGATE.md](INVESTIGATE.md) - one recording in, ranked candidate moments out
- [ANALYZE.md](ANALYZE.md) - drop a folder, rank and hear the worst moments
- [ASSERTIONS.md](ASSERTIONS.md) - deterministic typed assertions over transcript, trace, and timing
- [RUBRIC.md](RUBRIC.md) - the model-judged rubric lane, scored with a pinned local model
- [CUSTOM-METRICS.md](CUSTOM-METRICS.md) - your own checks as Python functions, reported like the built-in ones
- [metrics.md](metrics.md) - the metric catalog: every metric hotato computes or judges, by family, generated from the code
- [EXPLAIN.md](EXPLAIN.md) - root-cause-by-layer attribution from existing results
- [STATE-ADAPTERS.md](STATE-ADAPTERS.md) - ground state assertions in your system of record
- [scenarios/dtmf-verification.md](scenarios/dtmf-verification.md) - verify DTMF reached the far end
- [scenarios/echo-self-interruption.md](scenarios/echo-self-interruption.md) - diagnose self-interruption from echo bleed

### Observe

- [OBSERVE.md](OBSERVE.md) - LLM and voice observability from your OpenTelemetry spans, locally
- [TRACE.md](TRACE.md) - voice traces: the pipeline-event timeline
- [OTEL.md](OTEL.md) - ingest OTel traces into the `voice_trace` span format
- [OTEL-EXPORT.md](OTEL-EXPORT.md) - export findings as OTel spans to Langfuse, Phoenix, LangSmith
- [latency-waterfall.md](latency-waterfall.md) - per-hop latency waterfall from a scored call
- [LATENCY-STAGES.md](LATENCY-STAGES.md) - per-turn STT, LLM, TTS, and end-to-end latency with per-call P50/P95 from Pipecat or LiveKit OTel traces

### Test and simulate

- [SIMULATE.md](SIMULATE.md) - render a scenario into a deterministic labelled conversation
- [REDTEAM.md](REDTEAM.md) - the red-team caller probes by category, with severity, tactics, and the assert pack that scores each
- [TESTS.md](TESTS.md) - persona-driven simulated chat conversations with per-criterion verdicts and pass rates
- [IMPORT.md](IMPORT.md) - bring tests over from Bluejay, Roark, Coval, Vapi, ElevenLabs or Cekura, with a report of every field not mapped
- [CONVERSATION-TEST.md](CONVERSATION-TEST.md) - one file, one call, a per-dimension scorecard
- [SUITES.md](SUITES.md) - four tiered deterministic corpus suites
- [SUITE-RUN.md](SUITE-RUN.md) - execute a suite, per-dimension report
- [GENERATIVE-CALLER.md](GENERATIVE-CALLER.md) - the bounded caller engine: scripts, graphs, replay
- [DRIVE-A-CALL.md](DRIVE-A-CALL.md) - originate a call against a live agent, then score
- [CALLER-LOAD.md](CALLER-LOAD.md) - replay a bounded caller program under load
- [LOAD-AND-RECOVERY.md](LOAD-AND-RECOVERY.md) - schedule calls under load, keep per-call evidence
- [COUNTEREXAMPLES.md](COUNTEREXAMPLES.md) - reduce a scripted failure to a minimal repro
- [PIPER-CALLER-TTS.md](PIPER-CALLER-TTS.md) - local Piper TTS adapter for caller speech
- [scenarios/browser-vs-pstn.md](scenarios/browser-vs-pstn.md) - score the same moment through telephony degradation
- [scenarios/load-and-recovery.md](scenarios/load-and-recovery.md) - behaviour under concurrent load, with receipts

### Fix and gate, the long way

- [BAD-CALL-TO-CI.md](BAD-CALL-TO-CI.md) - turn one bad call into a CI gate, step by step
- [STARTER.md](STARTER.md) - `hotato lab init starter` scaffolds a CI gate and config
- [PYTEST.md](PYTEST.md) - the pytest fixtures and opt-in session gate
- [integrations-pipecat-livekit.md](integrations-pipecat-livekit.md) - one line in a Pipecat eval or LiveKit test asserts the turn-taking checks
- [livekit-reporter.md](livekit-reporter.md) - attach to a LiveKit AgentSession: a turn-taking report and event log for every session
- [pipecat-observer.md](pipecat-observer.md) - a Pipecat pipeline observer: a turn-taking report and event log for every bot session
- [FIX-LOOP.md](FIX-LOOP.md) - the closed loop: find, fix, prove it is fixed
- [FIX-PLANS.md](FIX-PLANS.md) - the guarded fix ladder: diagnose, inspect, plan, apply
- [FIX-TRIAL.md](FIX-TRIAL.md) - before/after fix proof, fail-closed and clone-only
- [APPLY.md](APPLY.md) - guarded, clone-only staged apply of a fix patch
- [RECAPTURE.md](RECAPTURE.md) - prove the current agent, not the frozen recording
- [REPLAY.md](REPLAY.md) - replay a pinned caller against the agent under test in CI, so the PR stays red until the call passes
- [RELEASE-COMPARE.md](RELEASE-COMPARE.md) - diff two releases per dimension
- [CARDS.md](CARDS.md) - render one measured moment as a PR-native SVG card
- [scenarios/false-interruption-replay.md](scenarios/false-interruption-replay.md) - a false-stop becomes a contract replayed in CI

### Pipe your stack in

- [INGEST.md](INGEST.md) - a passive webhook on-ramp scanning completed calls
- [SET-AND-FORGET.md](SET-AND-FORGET.md) - a passive scheduled sweep for regression monitoring
- [TRANSPORT-RUNTIME.md](TRANSPORT-RUNTIME.md) - lifecycle, delivered media, and assertion facts across transports
- [CALLER-SIDECAR-PROTOCOL.md](CALLER-SIDECAR-PROTOCOL.md) - the caller/transport sidecar WebSocket protocol
- [LIVEKIT-CALLER-SESSION.md](LIVEKIT-CALLER-SESSION.md) - direct LiveKit room transport for the caller engine

### Fleet, reports, and benchmarks

- [GUARDIAN-FLEET.md](GUARDIAN-FLEET.md) - a control plane running the evidence workflow continuously
- [REPORTS.md](REPORTS.md) - reporting surfaces: doctor, report, team, export
- [BENCHMARK.md](BENCHMARK.md) - the measurement-error harness over labelled recordings
- [BENCH-SPEC.md](BENCH-SPEC.md) - frozen batteries, scoring protocol, verify
- [BENCHMARK-STACKS.md](BENCHMARK-STACKS.md) - run one battery through your configured stacks

## Contributing

- [SUBMITTING.md](SUBMITTING.md) - the full path from a call to a merged corpus entry
- [CORPUS-GOVERNANCE.md](CORPUS-GOVERNANCE.md) - consent, PII, and publishing rules for contributed calls
- [RFC-ROLEPLAY-FIXTURES.md](RFC-ROLEPLAY-FIXTURES.md) - a share-safe role-play fixture format
- [RELEASE-CHECKLIST.md](RELEASE-CHECKLIST.md) - the maintainer gates to clear before a release

See also the repository [`CONTRIBUTING.md`](../CONTRIBUTING.md), [`SECURITY.md`](../SECURITY.md), and [`CHANGELOG.md`](../CHANGELOG.md).
