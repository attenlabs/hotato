# The starter kit: `hotato init starter`

One command adds hotato to an existing voice-agent repo: it scaffolds the
CI gate, a stack-tuned config file, and the three directories the rest of
the docs assume already exist.

```bash
hotato init starter --stack vapi --out .
```

`--stack` is one of `vapi`, `retell`, `twilio`, `livekit`, `pipecat` --
every stack hotato has a shipped connector for
([`ADAPTER-STATUS.md`](ADAPTER-STATUS.md)). `--out` is usually `.`, the
repo root. Generation runs offline -- nothing to connect.

## What it writes

```
HOTATO.md                                # what was added, next steps (read this first)
hotato.yaml                              # config skeleton, tuned for --stack
.gitignore                               # excludes local/pulled recordings;
                                          #   keeps pinned fixture/contract clips committed
.github/workflows/hotato-contracts.yml   # the CI gate
fixtures/
  README.md
  scenarios/.gitkeep                     # -> hotato pin --out fixtures
  audio/.gitkeep
contracts/
  README.md
  .gitkeep                               # -> hotato contract create --out contracts
reports/
  README.md
  .gitkeep                               # local/CI scratch: check/scan output
```

Each file writes only when it doesn't already exist (`--force` to
overwrite), whole or not at all. Names are namespaced away from your own
files (`HOTATO.md`, not `README.md`; `hotato-contracts.yml`, not
`hotato.yml`), so a first run drops in cleanly next to files you already
have.

## Two input paths, chosen by `--stack`

**Auto-pull** (`vapi`, `retell`, `twilio`): hotato fetches the recording
itself once you connect a key. `hotato.yaml`'s `credentials.env` names the
exact variable(s) (`VAPI_API_KEY`; `RETELL_API_KEY`; `TWILIO_ACCOUNT_SID`
+ `TWILIO_AUTH_TOKEN`), the same ones `hotato connect <stack>` reads.
`recording.access` is `auto-pull`.

**Capture-in-your-infra** (`livekit`, `pipecat`): capture happens inside
your own deployment, so no credentials are needed. `credentials.env` is
`[]`, `recording.access` is `capture-in-your-infra`; `hotato connect --setup
<stack>` prints the one-line integration (`HotatoReporter` for LiveKit,
`HotatoObserver` for Pipecat) that records each session, and you point
`hotato contract create --stereo` at the WAV it writes.

## LiveKit and Pipecat runbook

LiveKit and Pipecat are the two stacks where capture and turn-taking
config live in your own code, ahead of any vendor API. Runbook for both,
capture through CI.

### LiveKit

1. **Capture.** `hotato connect --setup livekit` prints the two lines that
   record each session (`HotatoReporter(...).attach(session, ctx)` and
   `record=RECORD_AUDIO_ONLY`); the WAV lands at
   `hotato-output/livekit-*/livekit-*.wav`. Without `AgentSession` recording,
   use two audio-only Track egresses (recipe in
   [integrations-pipecat-livekit.md](integrations-pipecat-livekit.md#livekit-track-egress-two-mono-files));
   `adapters/livekit_capture.py` is the older in-process template.
2. **Find the turn-taking config.** On `AgentSession(turn_handling=
   TurnHandlingOptions(...))`: `turn_detection`
   (`inference.TurnDetector()` / `"realtime_llm"` / `"vad"` / `"stt"` /
   `"manual"`), `endpointing` (`min_delay`, `max_delay`), and
   `interruption` (`enabled`, `mode`, `min_duration`, `min_words`,
   `false_interruption_timeout`, `resume_false_interruption`).
3. **Score it.**
   `hotato check hotato-output/livekit-*/livekit-*.wav`, or for two egress
   files join them into one two-channel WAV first, then
   `hotato check call.wav --onset <sec> --expect yield`
   (convert the egress output to WAV first: `ffmpeg -i caller.ogg caller.wav`).
4. **Fixture, contract, CI.** Same as every stack -- see "Turn your first
   bad call into a contract" below.

### Pipecat

1. **Capture.** `hotato connect --setup pipecat` prints the one observer
   (`HotatoObserver(out_dir=...)`) that records the user on channel 0 and the
   bot on channel 1; the WAV lands at `hotato-output/pipecat-*/session.wav`.
   `adapters/pipecat_capture.py` is the older in-process template.
2. **Find the turn-taking config.** On `PipelineTask`'s user-turn
   strategies: start (`VADUserTurnStartStrategy`,
   `TranscriptionUserTurnStartStrategy`,
   `MinWordsUserTurnStartStrategy(min_words=...)`,
   `KrispVivaIPUserTurnStartStrategy(...)`) and stop
   (`SpeechTimeoutUserTurnStopStrategy(user_speech_timeout=...)`,
   `TurnAnalyzerUserTurnStopStrategy(turn_analyzer=...)`) --
   `MinWordsInterruptionStrategy` is deprecated since pipecat 0.0.99 in
   favor of `MinWordsUserTurnStartStrategy`.
3. **Score it.**
   `hotato check captured.wav --onset <sec> --expect yield`
   (write the WAV from `AudioBufferProcessor`'s `on_audio_data` handler
   first).
4. **Fixture, contract, CI.** Same as every stack -- see "Turn your first
   bad call into a contract" below.

Both APIs move. Full field-level detail, with the verified-against date:
[`ADAPTER-STATUS.md`](ADAPTER-STATUS.md) (capture).

## The CI gate

`.github/workflows/hotato-contracts.yml` runs on push, pull request, and
weekly. Two guarded steps that pass clean, as a no-op, until you add a
first contract or fixture (a fresh scaffold's normal starting state):

```bash
hotato contract verify contracts --junit hotato.xml --format json > contracts-verify.json
```

A second step scores the fixtures directory the same way.

The JUnit file publishes as a build artifact on every run (`always()`),
whether the gate passed, failed, or had nothing to check yet.

The three auto-pull stacks also get a `weekly-sweep` job: a passive,
candidate-only sweep of recent calls (`hotato scan --from <stack>`),
ranked by salience for you to review and label. It ships disabled (`if:
false`) -- flip it to `true` once the stack's credential env var(s) are
repo secrets (Settings -> Secrets and variables -> Actions). A live pull
runs only on your say-so, made once, in your own CI config.
`livekit`/`pipecat` skip this job; capture already happens in your own
deployment.

## Turn your first bad call into a contract

```bash
# auto-pull stacks
hotato connect vapi --api-key <key>
hotato scan --from vapi --out hotato-sweep.html
# open hotato-sweep.html, pick a candidate moment, then:
hotato pin --promote hotato-sweep.json#1 \
    --expect yield --id refund-cutoff-001 --out contracts

# capture-in-your-infra stacks
# once your deployment writes a two-channel WAV:
hotato pin --stereo call.wav --onset 42.18 \
    --expect yield --id refund-cutoff-001 --out contracts
```

Commit the resulting `contracts/refund-cutoff-001.hotato/` directory. The
next push runs it through the CI gate above.

**A contract bundle contains call audio** (`audio/event.wav`). If this
repo is or could become public, commit a sanitized fixture (synthetic or
consent-cleared) and keep customer contracts in a private repository or
controlled artifact storage. See [`CONTRACTS.md`](CONTRACTS.md).

## Read more

- The bundle layout and the create/verify/inspect/pack/unpack commands:
  [`CONTRACTS.md`](CONTRACTS.md)
- The underlying fixture primitive, one bad call to a CI gate in five steps:
  [`BAD-CALL-TO-CI.md`](BAD-CALL-TO-CI.md)
- Per-stack connector support, verified against the vendor's live docs:
  [`ADAPTER-STATUS.md`](ADAPTER-STATUS.md)
- The connect-once bulk pull-and-analyze recipe: [`CONNECT.md`](CONNECT.md)
- An agent adding hotato to a repo end to end: [`../AGENTS.md`](../AGENTS.md)
