# hotato docs

Your voice agent talks over people. hotato has the timestamps. It finds where on your real calls, names the setting to check, and replays the caller against your agent in CI.

## Start here

| I have | Next step |
|---|---|
| No recording yet | Run `hotato check --demo` and [follow the five steps](GETTING-STARTED.md). |
| One recorded call | Run `hotato check ./call.wav` to [find the moments](AUTOPSY.md). Check [which track is the caller](CHANNELS.md). |
| A platform account | [Connect your platform](CONNECT.md), then pull calls, for example `hotato scan --from vapi`. |
| A missed interruption | [Pin it as a CI test](BAD-CALL-TO-CI.md) and [choose a setting to check](FIX.md). |
| A red build after a fix | The default check re-scores the old clip. [Replay the caller](REPLAY.md) or [capture a new recording](RECAPTURE.md) to test the change. |
| Tests from a hosted platform | [Migrate](MIGRATE.md) or [import tests](IMPORT.md) from Bluejay, Roark, Coval, Vapi, ElevenLabs or Cekura. |

[All commands and flags](CLI.md) · [Commands retired in 2.0](RETIRED.md) · [Examples](../examples/README.md) · [Coding agents](../AGENTS.md)

## Inspect a recording

WAV needs no converter. MP3, M4A, FLAC and Ogg require `ffmpeg`.
Record caller and agent separately for talk-over and missed barge-in.
Mono can show gaps. A mono file as recorded can't support a yield or hold test;
see [CONTRACTS.md](CONTRACTS.md) for the speaker-separation route.

- [Four timing failures](WHY.md) and [what each kind of evidence supports](EVIDENCE-CONTRACT.md)
- [Check audio quality](TRUST.md), [look up refusal rules](TRUST-MATRIX.md) or [compare example verdicts](TRUST-GALLERY.md)
- [Separate speakers in mono](DIARIZE.md), [attach a transcript](TRANSCRIBE.md) or [measure simultaneous speech](FULL-DUPLEX.md)
- [Rank moments in a call](INVESTIGATE.md) or [across a folder](ANALYZE.md), then [trace the likely cause](EXPLAIN.md)
- [Read and export reports](REPORTS.md). The local view embeds clips; to send a call to engineering use `hotato check call.wav --handoff` (no audio).
- [Open the local console](LOCAL-UI.md) to review calls, transcripts and trends

## Run regression tests

- [Set up an existing repo](INIT.md) or [generate a starter project](STARTER.md)
- [Read a contract bundle](CONTRACTS.md): the clip, expected behavior, evidence and timing limits
- [Configure the GitHub Action](CI.md): PR checks, replay, `comment-pr: true` and status badges
- [Use pytest fixtures](PYTEST.md) or [add assertions to Pipecat or LiveKit tests](integrations-pipecat-livekit.md)
- [Replay with noise and timing variants](REPLAY.md), [compare two agent versions](AB.md) or [compare releases](RELEASE-COMPARE.md)
- [Tune a prompt or settings file](IMPROVE.md) and review `improve.patch` before applying it

Hosted replay sends caller audio to the provider and costs money.
Read the [Vapi](REPLAY.md#vapi-hosted) or [ElevenLabs](REPLAY.md#elevenlabs-agents-hosted)
requirements first. For hosted Retell, [place and score a fresh call](RECAPTURE.md).

## Connect your stack

| Where the call comes from | Guide |
|---|---|
| Vapi, Retell, Twilio or Telnyx | [Dual-channel pulls and endpoint details](ADAPTER-STATUS.md) |
| Bland, ElevenLabs, Synthflow, Millis or Cartesia | [Mixed recordings and `--allow-mono`](ADAPTER-STATUS.md) |
| OpenAI Realtime, Gemini Live, Grok Voice or Deepgram | [Capture recordings in your deployment](INTEGRATIONS-COVERAGE.md) |
| LiveKit or Pipecat | [LiveKit reporter](livekit-reporter.md) or [Pipecat observer](pipecat-observer.md) for per-session reports |
| ElevenLabs, Deepgram Voice Agent or Telnyx | [Variables and first commands](INTEGRATIONS.md) |

- [Ingest a completed-call webhook](INGEST.md) or [monitor new calls and send alerts](MONITOR.md)
- [Inspect a latency waterfall](latency-waterfall.md) or [split latency into STT, LLM and TTS stages](LATENCY-STAGES.md)
- [Export findings to OpenTelemetry](OTEL-EXPORT.md) and [read the voice span conventions](OTEL-VOICE-CONVENTIONS.md)

## Test before release

- [Write scenarios](SCENARIOS.md) from a prompt, table or failed call
- [Simulate callers](SIMULATE.md) with scripted turns, rendered audio or mocked tools
- [Score transcripts](JUDGE.md) with deterministic assertions or a model judge
- [Run adversarial caller scripts](REDTEAM.md) against a chat agent
- [Load-test an agent](LOAD.md) against declared limits

## Reference and deployment

- [Python scoring API](API.md) · [Python and TypeScript SDKs](SDK.md) · [MCP server](../packages/hotato-mcp/README.md)
- [Environment variables](ENVIRONMENT.md) · [Local models and weights](LOCAL-MODELS.md)
- [Self-host the team console](SELF-HOST.md) · [Team API](CLOUD-API.md) · [Compare with hosted platforms](COMPARE.md)
- [Measurement method](../METHODOLOGY.md) · [Benchmark](BENCHMARK.md) · [Validation](VALIDATION.md)
- [Reproducible evidence](EVIDENCE-PACK.md) · [Evidence standard](evidence/README.md) · [Case studies](case-studies/README.md) · [Gallery](GALLERY.md)
- [Security review packet](SECURITY-PACKET.md) · [Network access](EGRESS.md) · [Threat model](THREAT-MODEL.md)
- [Report a vulnerability](../SECURITY.md) · [Incident response](INCIDENT-RESPONSE.md) · [Release provenance](SUPPLY-CHAIN.md)

## Contributing

- [Contributor guide](../CONTRIBUTING.md) · [First issues](good-first-issues.md) · [Add a command package](CONTRIBUTING-PACKAGES.md)
- [Submit a recording](SUBMITTING.md) · [Consent and de-identification rules](CORPUS-GOVERNANCE.md)
- [Version policy](VERSIONING.md) · [Release checklist](RELEASE-CHECKLIST.md) · [Nightly site checks](TRUTH-CHECK.md) · [Changelog](../CHANGELOG.md)
