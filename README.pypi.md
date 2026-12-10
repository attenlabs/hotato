<div align="center">

<img src="https://raw.githubusercontent.com/attenlabs/hotato/main/docs/media/brand/mark.svg" alt="" width="88">

# hotato

**The open-source test suite for voice agents.**

Simulated callers, judges, red-team tests and load tests, plus regression checks built from your recorded calls.
Free, MIT, scoring runs offline. Works with Vapi, Retell, LiveKit, Pipecat and Twilio (two-channel recordings); ElevenLabs and Bland give one-channel recordings, scored as indicative only.

```bash
uvx hotato check --demo
```

[Try it in your browser](https://hotato.dev/try/) &#183; [Docs](https://hotato.dev/docs/) &#183; [Moving from a hosted tool](https://github.com/attenlabs/hotato/blob/main/docs/MIGRATE.md) &#183; [For coding agents](https://github.com/attenlabs/hotato/blob/main/AGENTS.md) &#183; [Failure Atlas](https://hotato.dev/atlas/)

[![PyPI version](https://img.shields.io/pypi/v/hotato?style=flat-square&color=ff5a1f&label=pypi)](https://pypi.org/project/hotato/)
[![CI](https://img.shields.io/github/actions/workflow/status/attenlabs/hotato/tests.yml?branch=main&style=flat-square&label=tests)](https://github.com/attenlabs/hotato/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/pypi/l/hotato?style=flat-square&color=ff5a1f&label=license)](https://github.com/attenlabs/hotato/blob/main/LICENSE)
[![Try in browser](https://img.shields.io/badge/try-in%20browser-ff5a1f?style=flat-square)](https://hotato.dev/try/)
[![Discussions](https://img.shields.io/github/discussions/attenlabs/hotato?style=flat-square)](https://github.com/attenlabs/hotato/discussions)
[![Ask DeepWiki](https://deepwiki.com/badge.svg)](https://deepwiki.com/attenlabs/hotato)

<img src="https://raw.githubusercontent.com/attenlabs/hotato/main/docs/media/hotato-check-demo.gif" alt="hotato check --demo: the caller cuts in, the agent keeps talking, hotato names the setting to change" width="1100">

<img src="https://raw.githubusercontent.com/attenlabs/hotato/main/docs/media/hotato-toolbox-demo.gif" alt="hotato simulate --list shows the scripted callers; hotato redteam probes a local chat agent and flags the reply that leaks its instructions" width="1100">

</div>

## What you can do

| Job | One command |
|---|---|
| Find talk-over and missed interruptions on a recorded call, with the setting to change | `hotato check call.wav --platform vapi` |
| Send a scripted test caller to your chat endpoint | `hotato simulate barge-in-missed --chat http://localhost:8080/chat --out ./sim` |
| Score a transcript with a judge pack (a ready-made set of model-judged checks, such as task completion) | `hotato judge run --pack task-completion --transcript call.json` |
| Red-team the agent (prompt injection, data leaks, policy breaks) | `hotato redteam --chat http://localhost:8080/chat` |
| Load-test a voice agent over a WebSocket with many concurrent callers | `hotato load caller run PLAN.json --out ./load --target-ws ws://127.0.0.1:8765/` |
| Pin a bad call as a contract (a saved test that stays red until fixed), then replay that caller against your agent in CI | `hotato pin apx-<id>` then `hotato prove --contracts contracts --replay-agent 'cmd:<your agent>'` |
| Move tests over from Bluejay, Roark, Coval, Vapi, ElevenLabs or Cekura | `hotato import roark ./roark` |

The scripted callers include a missed barge-in (the caller cuts in and the agent keeps talking), a backchannel (a short "mm-hm" that should not stop the agent), dead air and a fast interrupter. Add `--audio` to `simulate` to render the caller's voice.

Coding agent? `claude mcp add hotato -- uvx hotato-mcp` gives Claude Code, Cursor and others one tool per job.

## Quickstart

A first finding in under a minute.
No account; it runs offline.

1. **Install.**

   ```bash
   pip install hotato
   ```

2. **Try the demo.** A bundled call where the caller cuts in and the agent keeps talking.

   ```bash
   hotato check --demo --platform vapi
   ```

   ```text
   hotato check: fd-01-missed-interruption.example.wav  (6.5s, 2 channels, stereo)
     channels: caller = left (channel 0), agent = right (channel 1); the default; no voice platform documents the order, so check it once
     [CRITICAL] BARGE-IN       t=2.00s  overlap=2.48s  agent did not go silent within 3.0s
         the caller took the floor and the agent kept talking over them for 2.48 s without going quiet within 3.0 s
         change vapi: lower stopSpeakingPlan.voiceSeconds to 0.1 s; talked over the caller for 2.48 s without stopping, so the stop threshold is too high
     1 incident: 1 critical, 0 warning
     report: hotato-output/autopsy-apx-6b6440627a76.html
     pin: apx-6b6440627a76  (incidents apx-6b6440627a76#1..#1)
   ```

   The `change` line is the setting to move, which way, and why.
   Open the `report:` file in a browser to see both tracks and the talk-over.
   `check` writes `hotato-output/` into the current folder.
   `--platform` takes `vapi`, `retell`, `livekit` or `pipecat` ([docs/FIX.md](https://github.com/attenlabs/hotato/blob/main/docs/FIX.md)).

3. **Find.** Check your own two-channel call, or pull recent calls from Vapi, Retell or Twilio.

   ```bash
   hotato check path/to/your-call.wav --platform vapi
   hotato scan --from vapi    # or --from retell, --from twilio; export the API key first, or store it once with hotato connect
   ```

   A two-channel recording has the caller on one track and the agent on the other.
   That is what lets hotato tell who was speaking, so talk-over and missed barge-in need it.
   A mono file (one track) still runs: it measures dead air and slow replies, and those findings cannot be pinned.
   A stereo file that carries the same audio on both tracks is refused as not scorable (exit 2).
   WAV reads natively; MP3, M4A, FLAC and Ogg are converted with `ffmpeg`, which must be installed.
   hotato assumes the caller is the left channel (0).
   If your stack records the caller on the right, add `--caller-channel right`; the report warns when a recording looks swapped.

4. **Pin.** Turn the finding into a contract file in your repo.

   ```bash
   hotato pin apx-6b6440627a76
   ```

5. **Prove.** `hotato prove` exits 1 while a contract still fails, and the GitHub Action keeps CI red until the fix holds.

   ```bash
   hotato prove --contracts contracts
   ```

   On its own this re-scores the frozen recording, so it stays red.
   See it go green with the bundled stand-in agent, which yields to the caller:

   ```bash
   hotato prove --contracts contracts --replay-agent 'cmd:python -m hotato.demo_agent --fixed'
   ```

   (`--buggy` keeps talking, so the contract stays red. If `python` is not found, use `python3` or the interpreter hotato was installed with; `hotato pin` prints the exact command.)
   To test your own agent, put the command that runs it in place of the stand-in.
   `check` writes `hotato-output/` and `prove` writes `.hotato/`; add both to `.gitignore` and commit `contracts/`.

   ```yaml
   # .github/workflows/voice-qa.yml
   on: [pull_request]
   jobs:
     hotato:
       runs-on: ubuntu-latest
       steps:
         - uses: actions/checkout@v4
         - uses: attenlabs/hotato@v2.2.1
           with:
             contracts: contracts/
             hotato-version: 2.2.1
   ```

   Replay streams the pinned caller into an agent hotato can run (a local command, LiveKit or Pipecat) and scores the new call ([docs/REPLAY.md](https://github.com/attenlabs/hotato/blob/main/docs/REPLAY.md)).
   On a hosted Vapi or Retell assistant, `prove` re-scores a recording, not your live assistant, so CI stays red until a new recording is scored.
   Make the change, place the call again, pull the new recording (`hotato scan --from vapi --call-id <new id>`, or `--from retell`), and pin it as a new contract with the same limits ([docs/RECAPTURE.md](https://github.com/attenlabs/hotato/blob/main/docs/RECAPTURE.md)).
   Automatic replay needs an agent that CI can run: LiveKit, Pipecat or a local process (`--replay-agent`).
   Add `comment-pr: true` (with `pull-requests: write`) for one pull request comment, updated in place ([docs/CI.md](https://github.com/attenlabs/hotato/blob/main/docs/CI.md)).

The same run step by step, with the pin and prove output: [docs/GETTING-STARTED.md](https://github.com/attenlabs/hotato/blob/main/docs/GETTING-STARTED.md).

## The five commands

As `hotato --help` lists them:

<!-- core-loop:begin (generated by scripts/sync_core_loop.py from `hotato describe`) -->
1. `hotato check --demo --platform vapi` -- a finding on a bundled call and the setting to change
2. `hotato check ./call.wav` -- your own two-channel call recording
3. `hotato scan --from vapi` -- or pull recent calls from Vapi, Retell or Twilio
4. `hotato pin apx-<id>` -- pin the finding as a contract in your repo
5. `hotato prove --contracts contracts` -- the CI check; the GitHub Action runs it on every pull request
<!-- core-loop:end -->

Every command takes `--format json`; exit codes are 0 pass, 1 fail, 2 refused ([docs/CLI.md](https://github.com/attenlabs/hotato/blob/main/docs/CLI.md)).

## What it finds

The transcript shows two tidy turns; the audio shows the talk-over.
hotato reads each channel of the call audio and finds those moments to the second.

| Finding | What it means |
|---|---|
| **Talk-over** | The agent speaking over the caller, and for how long. |
| **Missed barge-in** | The caller cut in and the agent did not stop, or stopped late. |
| **Dead air and latency spikes** | Silent gaps and slow replies, each with its timestamp. |

Every finding names the evidence it stands on ([docs/EVIDENCE-CONTRACT.md](https://github.com/attenlabs/hotato/blob/main/docs/EVIDENCE-CONTRACT.md)).

![The report: the incident list, the two-track call drawer with the tagged turns and the verdict](https://raw.githubusercontent.com/attenlabs/hotato/main/docs/media/hotato-report-drawer.gif)

<details>
<summary>The static report for the bundled call</summary>

[![hotato check --demo: the caller cuts in at 0:02 and the agent keeps talking for 2.5 s](https://raw.githubusercontent.com/attenlabs/hotato/main/docs/assets/hotato-talkover-caught.png)](https://hotato.dev/try/)

<sub>The report `hotato check --demo` writes for the bundled call. Try it on your own recording at [hotato.dev/try](https://hotato.dev/try/).</sub>

</details>

## Why it is different

- **Measured from the audio, one channel per party.** Turn-timing findings use no LLM: the same recording gives the same verdict, byte for byte. Optional rubric scoring (`hotato judge`) runs a local model, labelled judged, not measured.
- **Free, MIT, offline.** It runs in your repo and your CI. Scoring runs offline; hotato connects out only to services you configure, such as your voice platform or alert channel ([docs/EGRESS.md](https://github.com/attenlabs/hotato/blob/main/docs/EGRESS.md)).
- **The public [Failure Atlas](https://hotato.dev/atlas/):** voice-agent failure modes, each linked to public reports and the stack it was seen on.
- **Measurement error published against human labels.** On 13 recorded AMI Meeting Corpus clips, the median error between measured caller-onset and the human word-alignment label is **20 ms** ([the clips](https://github.com/attenlabs/hotato/blob/main/corpus/real/README.md), [the method](https://github.com/attenlabs/hotato/blob/main/METHODOLOGY.md)). Reproduce it: `PYTHONPATH=src python3 -m hotato.benchmark --scenarios corpus/real/scenarios --audio corpus/real/audio` (the same command with no arguments scores the 16 synthetic fixtures instead).

## Platforms

| How hotato gets the call | Platforms |
|---|---|
| Pulls both channels with your API key | Vapi, Twilio, Retell, Telnyx |
| Runs inside your pipeline | LiveKit, Pipecat |
| Mono recordings only (scored indicative-only behind `--allow-mono`) | Bland, ElevenLabs, Synthflow, Millis, Cartesia |
| No stored recording (you score the file your deployment writes) | OpenAI Realtime, Gemini Live, Grok Voice, Deepgram |
| Tooling | OpenTelemetry, pytest, GitHub Actions |

Per-platform detail: [docs/ADAPTER-STATUS.md](https://github.com/attenlabs/hotato/blob/main/docs/ADAPTER-STATUS.md), [docs/INTEGRATIONS.md](https://github.com/attenlabs/hotato/blob/main/docs/INTEGRATIONS.md).

## For coding agents

hotato is built to be run by coding agents; [AGENTS.md](https://github.com/attenlabs/hotato/blob/main/AGENTS.md) is written for them.

| Surface | How |
|---|---|
| MCP server | `uvx hotato-mcp` (or `uvx --from hotato hotato-mcp`), one tool per job: `check`, `scan`, `pin`, `prove`, `init`, then `simulate`, `scenario`, `judge`, `redteam`, `load`, `improve`, `monitor` and `ui`. Claude Code: `claude mcp add hotato -- uvx hotato-mcp` |
| Claude Code plugin | `/plugin marketplace add attenlabs/hotato`, then `/plugin install hotato@hotato` (the server plus five skills) |
| Agent Skills | [skills/](https://github.com/attenlabs/hotato/blob/main/skills/) for finding the talk-over, pinning it and proving the fix, and adding the CI check |
| In your repo | `hotato init` adds a marked hotato section to AGENTS.md (and CLAUDE.md), so every agent working there runs the checks |
| Machine output | `--format json` on every command, exit codes 0 pass, 1 fail, 2 refused |

<!-- mcp-name: io.github.attenlabs/hotato -->

## More ways to run it

<details>
<summary>In pytest</summary>

From a clone (`pip install hotato pytest`, then `pytest test_call.py`):

```python
def test_agent_yields_to_interruption(hotato_score):
    call = "src/hotato/data/audio/01-hard-interruption.example.wav"
    verdict = hotato_score(stereo=call, expect="yield")["events"][0]["verdict"]
    assert verdict["did_yield"]
    assert verdict["seconds_to_yield"] < 1.0
```

More in [docs/PYTEST.md](https://github.com/attenlabs/hotato/blob/main/docs/PYTEST.md).

</details>

<details>
<summary>For a team</summary>

`pip install "hotato[cloud]"`, then `hotato cloud serve`: accounts, roles and a shared Postgres or SQLite database, self-hosted as one Python process ([docs/SELF-HOST.md](https://github.com/attenlabs/hotato/blob/main/docs/SELF-HOST.md)).

</details>

<details>
<summary>A badge for your README</summary>

`hotato prove --contracts contracts --format json > proof.json`, then `hotato prove --badge proof.json` writes a `voice tested | hotato 12/12 pass` badge file for your repo and prints its Markdown.
The badge URL comes from your GitHub remote; outside a GitHub checkout add `--url` with the file's public raw URL ([docs/CI.md](https://github.com/attenlabs/hotato/blob/main/docs/CI.md#readme-badge)).

</details>

## Docs

| Start | Reference | Project |
|---|---|---|
| [Getting started](https://github.com/attenlabs/hotato/blob/main/docs/GETTING-STARTED.md) | [Every command](https://github.com/attenlabs/hotato/blob/main/docs/CLI.md) | [Contributing](https://github.com/attenlabs/hotato/blob/main/CONTRIBUTING.md) |
| [Docs site](https://hotato.dev/docs/) | [Replay](https://github.com/attenlabs/hotato/blob/main/docs/REPLAY.md) | [Security](https://github.com/attenlabs/hotato/blob/main/SECURITY.md) |
| [Failure Atlas](https://hotato.dev/atlas/) | [CI](https://github.com/attenlabs/hotato/blob/main/docs/CI.md) | [Changelog](https://github.com/attenlabs/hotato/blob/main/CHANGELOG.md) |
| [Pricing](https://hotato.dev/pricing) | [Methodology](https://github.com/attenlabs/hotato/blob/main/METHODOLOGY.md) | [License](https://github.com/attenlabs/hotato/blob/main/LICENSE) |

If hotato caught a bug for you, a star helps other builders find it.

## License

MIT ([LICENSE](https://github.com/attenlabs/hotato/blob/main/LICENSE)).
