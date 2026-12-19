<div align="center">

<img src="https://raw.githubusercontent.com/attenlabs/hotato/main/docs/media/brand/mark.svg" alt="hotato logo" width="80">

# hotato

**Your voice agent talks over people. hotato has the timestamps.**

**Find** the call where your voice agent talked over the caller. **Pin** it as a test. **Prove** the fix in CI.

<img src="https://raw.githubusercontent.com/attenlabs/hotato/main/docs/media/hotato-check-demo.gif" alt="Voice agent regression test in four commands: hotato check finds the moment the agent talks over the caller and names the Vapi setting to change, hotato pin saves it as a test, hotato prove fails on it, then passes once the agent yields" width="900">

**Try it now.** No account, no API key, runs offline.

```bash
uvx hotato check --demo --brief
```

[Website](https://hotato.dev) · [Docs](https://hotato.dev/docs/) · [Try it in your browser](https://hotato.dev/try/) · [Failure Atlas](https://hotato.dev/atlas/) · [CI setup](https://github.com/attenlabs/hotato/blob/main/docs/CI.md) · [For coding agents](https://github.com/attenlabs/hotato/blob/main/AGENTS.md) · [Discussions](https://github.com/attenlabs/hotato/discussions)

[![PyPI](https://img.shields.io/pypi/v/hotato?style=flat-square&labelColor=0d1117&color=ff5a1f&label=pypi&logo=pypi&logoColor=white)](https://pypi.org/project/hotato/)
[![Python](https://img.shields.io/pypi/pyversions/hotato?style=flat-square&labelColor=0d1117&color=30363d&label=python&logo=python&logoColor=white)](https://pypi.org/project/hotato/)
[![Tests](https://img.shields.io/github/actions/workflow/status/attenlabs/hotato/tests.yml?branch=main&style=flat-square&labelColor=0d1117&label=tests&logo=githubactions&logoColor=white)](https://github.com/attenlabs/hotato/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-30363d?style=flat-square&labelColor=0d1117)](https://github.com/attenlabs/hotato/blob/main/LICENSE)
[![Runs offline](https://img.shields.io/badge/runs-offline-ff5a1f?style=flat-square&labelColor=0d1117)](https://github.com/attenlabs/hotato/blob/main/docs/EGRESS.md)
[![No API key](https://img.shields.io/badge/API%20key-not%20needed-ff5a1f?style=flat-square&labelColor=0d1117)](https://github.com/attenlabs/hotato#quickstart)
[![Zero dependencies](https://img.shields.io/badge/dependencies-zero-ff5a1f?style=flat-square&labelColor=0d1117)](https://github.com/attenlabs/hotato/blob/main/pyproject.toml)
[![MCP Registry](https://img.shields.io/badge/MCP-registry-ff5a1f?style=flat-square&labelColor=0d1117&logo=modelcontextprotocol&logoColor=white)](https://registry.modelcontextprotocol.io/v0/servers/io.github.attenlabs%2Fhotato/versions/latest)
[![Agent Skills](https://img.shields.io/badge/agent%20skills-5-ff5a1f?style=flat-square&labelColor=0d1117&logo=claude&logoColor=white)](https://github.com/attenlabs/hotato/tree/main/skills)

</div>

| At a glance | |
|---|---|
| **Catches** | Talk-over, missed barge-in, dead air, slow replies. Each with a timestamp, and the setting to change. [Details](https://github.com/attenlabs/hotato#what-it-catches-talk-over-barge-in-dead-air-latency) |
| **Platforms** | Vapi, Retell, Twilio, LiveKit, Pipecat, or any two-channel WAV. [Details](https://github.com/attenlabs/hotato#works-with-vapi-retell-twilio-livekit-pipecat-and-more) |
| **In CI** | A bad call becomes a test. The GitHub Action stays red until the agent is fixed. Exit 0 pass, 1 fail, 2 refused. [Set it up](https://github.com/attenlabs/hotato#voice-agent-regression-tests-in-ci) |
| **In your coding agent** | `uvx hotato-mcp` gives Claude Code, Cursor or any MCP client one tool per job. [Set it up](https://github.com/attenlabs/hotato#pass-it-to-your-coding-agent) |
| **Measured** | Timing comes from the audio, byte for byte the same each run. Offline, MIT, zero dependencies. [How](https://github.com/attenlabs/hotato#measured-not-guessed) |

## Quickstart

A first finding in under a minute.

1. **Install.**

   ```bash
   uv tool install hotato
   ```

   No uv: `pipx install hotato`. No install at all: put `uvx` in front, as in `uvx hotato check --demo`.
   Use `pip install hotato` only inside a virtualenv; Ubuntu and Debian refuse it outside one (PEP 668, "externally-managed-environment").
   `hotato --version` should print the current release. An older version means an earlier install is first on PATH: remove it (for a `pip --user` one on Ubuntu or Debian, `python3 -m pip uninstall --break-system-packages hotato`). Upgrade later with `uv tool upgrade hotato`.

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

   - **`change`** is the setting to move, which way, and why.
   - **`report`** prints a path. Open it in a browser to see both tracks, the talk-over shaded.
   - **`--brief`** prints just the four lines from the animation above.
   - **`--platform`** takes `vapi`, `retell`, `livekit` or `pipecat`. Setting names per platform: [docs/FIX.md](https://github.com/attenlabs/hotato/blob/main/docs/FIX.md).

3. **Find.** Check your own two-channel call, or pull recent calls from Vapi, Retell or Twilio.

   ```bash
   hotato check path/to/your-call.wav --platform vapi
   hotato scan --from vapi    # or --from retell, --from twilio; export the API key first, or store it once with hotato connect
   ```

   <details>
   <summary>Recording formats and channels</summary>

   - **Two-channel** (caller on one track, agent on the other) is what lets hotato tell who spoke, so talk-over and missed barge-in need it.
   - **Mono** still runs: it measures dead air and slow replies, and those findings cannot be pinned.
   - **Same audio on both tracks** is refused as not scorable (exit 2).
   - **Formats:** WAV reads natively. MP3, M4A, FLAC and Ogg need `ffmpeg` installed.
   - **Channel order:** hotato assumes the caller is left (channel 0). If yours is on the right, add `--caller-channel right`. The report warns when a call looks swapped.

   </details>

4. **Pin.** Turn the finding into a contract file in your repo.

   ```bash
   hotato pin apx-6b6440627a76
   ```

5. **Prove.** `hotato prove --contracts contracts` exits 1 while a contract still fails. The GitHub Action keeps CI red until the fix holds.

   ```bash
   hotato prove --contracts contracts
   ```

   On its own this re-scores the frozen recording, so it stays red.
   To see it go green, replay the call against the bundled stand-in agent, which yields:

   ```bash
   hotato prove --contracts contracts --replay-agent demo
   ```

   - **`demo`** is short for `cmd:python -m hotato.demo_agent --fixed`.
   - **Your own agent:** put `cmd:` and the command that runs it in place of `demo`.
   - **Commit** `contracts/`. Add `hotato-output/` and `.hotato/` to `.gitignore`.

   ```yaml
   # .github/workflows/voice-qa.yml
   on: [pull_request]
   jobs:
     hotato:
       runs-on: ubuntu-latest
       steps:
         - uses: actions/checkout@v4
         - uses: attenlabs/hotato@v2.8.0
           with:
             contracts: contracts/
             hotato-version: 2.8.0
   ```

   <details>
   <summary>Replay, and hosted Vapi, ElevenLabs or Retell agents</summary>

   - **Replay** streams the pinned caller into an agent hotato can run (a local command, LiveKit or Pipecat) and scores the new call. Details: [docs/REPLAY.md](https://github.com/attenlabs/hotato/blob/main/docs/REPLAY.md).
   - **Hosted Vapi or ElevenLabs:** `--replay-agent vapi:<assistantId>` or `elevenlabs:<agentId>` with `--replay-allow-remote` does the same against your hosted agent. Each replay is a call the vendor bills, and the caller audio is sent to it. Both were tested on local stand-ins, not live accounts.
   - **Hosted Retell:** `prove` re-scores the recording, so CI stays red until a new one is scored. Make the change, place the call again, pull it with `hotato scan --from retell --call-id <new id>`, and pin it with the same limits. Details: [docs/RECAPTURE.md](https://github.com/attenlabs/hotato/blob/main/docs/RECAPTURE.md).

   </details>

The same run step by step, with the pin and prove output: [docs/GETTING-STARTED.md](https://github.com/attenlabs/hotato/blob/main/docs/GETTING-STARTED.md).

## What it catches: talk-over, barge-in, dead air, latency

The transcript shows two tidy turns. The audio shows the talk-over.
hotato reads each channel of the call and finds those moments to the second.

| Finding | What it means |
|---|---|
| **Talk-over** | The agent speaks over the caller, and for how long. |
| **Missed barge-in** | The caller cut in and the agent did not stop, or stopped late. |
| **Dead air** | Silent gaps where nobody speaks, each with its timestamp. |
| **Slow replies** | Latency spikes before the agent answers. |

<img src="https://raw.githubusercontent.com/attenlabs/hotato/main/docs/media/report-two-track.png" alt="hotato check on the bundled call: the agent keeps talking 2.48 s after the caller cuts in, the overlap shaded on the caller and agent tracks" width="900">

<img src="https://raw.githubusercontent.com/attenlabs/hotato/main/docs/media/hotato-report-drawer.gif" alt="The HTML report hotato check writes: the summary, the incident list, then the call drawer with both tracks, the talk-over shaded and the setting to change" width="900">

Every finding names the evidence it stands on. The rules: [docs/EVIDENCE-CONTRACT.md](https://github.com/attenlabs/hotato/blob/main/docs/EVIDENCE-CONTRACT.md).

## Voice agent regression tests in CI

<img src="https://raw.githubusercontent.com/attenlabs/hotato/main/docs/media/flow.svg" alt="The loop: a call (a recording or scan --from vapi), then hotato check (the finding and the setting), then hotato pin (a contract in your repo), then hotato prove (CI red until it is fixed)" width="900">

- **Pin** a bad call once. It becomes a contract file in your repo.
- **Prove** runs on every pull request through the GitHub Action. The yaml is in [Quickstart step 5](https://github.com/attenlabs/hotato#quickstart).
- **Red until fixed.** The check fails while the agent still talks over that caller.
- **One comment per pull request:** add `comment-pr: true` with `pull-requests: write`. It updates in place.

**Exit codes:** 0 pass, 1 fail, 2 refused.
Full guide: [docs/CI.md](https://github.com/attenlabs/hotato/blob/main/docs/CI.md). All flags: [docs/CLI.md](https://github.com/attenlabs/hotato/blob/main/docs/CLI.md).

<details>
<summary>A badge for your README</summary>

`hotato prove --contracts contracts --format json > proof.json`, then `hotato prove --badge proof.json` writes a `voice tested | hotato 12/12 pass` badge file for your repo and prints its Markdown.
The badge URL comes from your GitHub remote. Outside a GitHub checkout, add `--url` with the file's public raw URL. Details: [docs/CI.md](https://github.com/attenlabs/hotato/blob/main/docs/CI.md#readme-badge).

</details>

## Pass it to your coding agent

An MCP server and Agent Skills. Once installed, Claude Code, Cursor or any MCP client runs the loop for you.
[AGENTS.md](https://github.com/attenlabs/hotato/blob/main/AGENTS.md) is written for them.

**MCP server** in Claude Code:

```bash
claude mcp add hotato -- uvx hotato-mcp
```

If Claude Code then says `Executable not found in $PATH: uvx`, give it the full path:

```bash
claude mcp add hotato -- "$(command -v uvx)" hotato-mcp
```

**In Cursor** (`.cursor/mcp.json`) **or any MCP client:**

```json
{ "mcpServers": { "hotato": { "command": "uvx", "args": ["hotato-mcp"] } } }
```

**Claude Code plugin** (the server plus five skills):

Two steps, one command each. First add the marketplace:

```text
/plugin marketplace add attenlabs/hotato
```

Then install the plugin:

```text
/plugin install hotato@hotato
```

- **Agent Skills:** `npx skills add attenlabs/hotato` installs them in any Agent Skills client. [skills/](https://github.com/attenlabs/hotato/blob/main/skills/) covers finding interruptions, pinning and proving a fix, adding the CI check, simulating before release and watching production calls.
- **In your repo:** `hotato init` adds a hotato section to AGENTS.md and CLAUDE.md, so every agent working there runs the checks.
- **Machine output:** `--format json` on every command.

<details>
<summary>Every MCP tool</summary>

`uvx hotato-mcp` (or `uvx --from hotato hotato-mcp`) serves one tool per job: `check`, `scan`, `pin`, `prove`, `init`, then `simulate`, `scenario`, `judge`, `redteam`, `load`, `improve`, `monitor` and `ui`.

</details>

<!-- mcp-name: io.github.attenlabs/hotato -->

## Simulate, red-team, monitor

Simulated callers, red teaming and regression tests for Vapi, Retell, Twilio, LiveKit and Pipecat agents.

| Job | One command |
|---|---|
| **Check** a recorded call | `hotato check call.wav --platform vapi` |
| **Simulate** a test caller | `hotato simulate barge-in-missed --chat http://localhost:8080/chat --out ./sim` |
| **Judge** a transcript with a rubric pack | `hotato judge run --pack task-completion --transcript call.json` |
| **Red-team** the agent | `hotato redteam --chat http://localhost:8080/chat` |
| **Load-test** over a WebSocket | `hotato load caller run PLAN.json --out ./load --target-ws ws://127.0.0.1:8765/` |
| **Monitor** production calls and alert | `hotato monitor run --stack vapi --every 5m --rules rules.json --store ./monitor` |
| **Pin and replay** in CI | `hotato pin apx-<id>` then `hotato prove --contracts contracts --replay-agent 'cmd:<your agent>'` |
| **Import** tests from Bluejay, Roark, Coval, Vapi, ElevenLabs or Cekura | `hotato import roark ./roark` |

<img src="https://raw.githubusercontent.com/attenlabs/hotato/main/docs/media/hotato-toolbox-demo.gif" alt="hotato redteam sends six prompt-injection probes to a chat agent and flags the one reply that leaks a protected string from its instructions" width="900">

- **Scripted callers** include a missed barge-in, a backchannel ("mm-hm" that should not stop the agent), dead air and a fast interrupter.
- **Add `--audio`** to `simulate` to render the caller's voice.

<details>
<summary>The five core commands, as <code>hotato --help</code> lists them</summary>

<!-- core-loop:begin (generated by scripts/sync_core_loop.py from `hotato describe`) -->
1. `hotato check --demo --platform vapi` -- a finding on a bundled call and the setting to change
2. `hotato check ./call.wav` -- your own two-channel call recording
3. `hotato scan --from vapi` -- or pull recent calls from Vapi, Retell or Twilio
4. `hotato pin apx-<id>` -- pin the finding as a contract in your repo
5. `hotato prove --contracts contracts` -- the CI check; the GitHub Action runs it on every pull request
<!-- core-loop:end -->

</details>

## Measured, not guessed

- **Deterministic.** Turn timing comes from the audio, one channel per party, with no LLM. The same recording gives the same verdict, byte for byte.
- **Offline.** Scoring runs on your machine. hotato connects only to services you configure, such as your voice platform. The list: [docs/EGRESS.md](https://github.com/attenlabs/hotato/blob/main/docs/EGRESS.md).
- **Zero dependencies.** The core is the Python standard library only.
- **Checked against people.** On 13 recorded AMI Meeting Corpus clips, the median error between measured caller-onset and the human word-alignment label is **20 ms**. The clips: [corpus/real](https://github.com/attenlabs/hotato/blob/main/corpus/real/README.md). The method: [METHODOLOGY.md](https://github.com/attenlabs/hotato/blob/main/METHODOLOGY.md).
- **Free.** MIT, at any volume.

<details>
<summary>Reproduce the 20 ms</summary>

```bash
PYTHONPATH=src python3 -m hotato.benchmark --scenarios corpus/real/scenarios --audio corpus/real/audio
```

The same command with no arguments scores the 16 synthetic fixtures instead.

</details>

## Works with Vapi, Retell, Twilio, LiveKit, Pipecat and more

| How hotato gets the call | Platforms |
|---|---|
| **Pulls both channels** with your API key | Vapi, Twilio, Retell, Telnyx |
| **Runs inside your pipeline** | LiveKit, Pipecat |
| **Mono only**, indicative automatically on `scan --from`; `monitor run` needs `--allow-mono` | Bland, ElevenLabs, Synthflow, Millis, Cartesia |
| **No stored recording**: you score the file your deployment writes | OpenAI Realtime, Gemini Live, Grok Voice, Deepgram |
| **Tooling** | OpenTelemetry, pytest, GitHub Actions |

Per-platform detail: [docs/ADAPTER-STATUS.md](https://github.com/attenlabs/hotato/blob/main/docs/ADAPTER-STATUS.md) and [docs/INTEGRATIONS.md](https://github.com/attenlabs/hotato/blob/main/docs/INTEGRATIONS.md).

## If you need ...

| If you need | hotato has |
|---|---|
| **Mono or MP3 recordings** | `hotato check` reads mono and ffmpeg formats (MP3, M4A, FLAC). Mono measures silence timing and is labelled mono. Talk-over needs two channels. [Diarize](https://github.com/attenlabs/hotato/blob/main/docs/DIARIZE.md) |
| **To keep the tests you already have** | `hotato import` reads tests from Bluejay, Roark, Coval, Vapi, ElevenLabs and Cekura and reports every field it could not map. hotato runs beside your current tool. [Import](https://github.com/attenlabs/hotato/blob/main/docs/IMPORT.md) |
| **A browser view for reviewers** | `hotato ui` is a local console with calls, recordings, transcripts, trends and a review queue. `hotato check` writes an HTML report. [UI](https://github.com/attenlabs/hotato/blob/main/docs/LOCAL-UI.md), [reports](https://github.com/attenlabs/hotato/blob/main/docs/REPORTS.md) |
| **A drop-in for Pipecat or LiveKit** | An observer and a reporter that write a report per session. [Pipecat](https://github.com/attenlabs/hotato/blob/main/docs/pipecat-observer.md), [LiveKit](https://github.com/attenlabs/hotato/blob/main/docs/livekit-reporter.md) |
| **Settings tuning (VAD, endpointing)** | `hotato improve` sweeps values in one settings file against your pinned calls and writes `improve.patch`. Coding agents reach it over MCP. [Improve](https://github.com/attenlabs/hotato/blob/main/docs/IMPROVE.md) |
| **CI for an agent hosted on Vapi** | `hotato prove --contracts contracts --replay-agent vapi:<assistantId> --replay-allow-remote` replays a pinned call against your assistant and scores the new one. Each replay is a paid Vapi call, and the pinned caller audio is sent to Vapi. Tested on a local stand-in, not a live account. [Replay](https://github.com/attenlabs/hotato/blob/main/docs/REPLAY.md#vapi-hosted) |
| **CI for an agent hosted on ElevenLabs** | `--replay-agent elevenlabs:<agentId>` does the same for an ElevenLabs agent. Each replay is billed by ElevenLabs, and the pinned caller audio is sent to it. Tested on a local stand-in, not a live account. [Replay](https://github.com/attenlabs/hotato/blob/main/docs/REPLAY.md#elevenlabs-agents-hosted) |
| **A PR comment with the timeline** | Set `comment-pr: true` on the Action. A contracts run adds the barge-in timeline. [CI](https://github.com/attenlabs/hotato/blob/main/docs/CI.md) |
| **Background noise and echo** | `--noise babble,tv,wind,speakerphone_echo` adds synthesized scenes to the `--variants` of your pinned calls. [Scenes](https://github.com/attenlabs/hotato/blob/main/docs/REPLAY.md) |
| **Stress beyond one call** | Caller-timing variants (`--variants`), `hotato simulate`, `hotato load`, `hotato ab`. [Simulate](https://github.com/attenlabs/hotato/blob/main/docs/SIMULATE.md), [load](https://github.com/attenlabs/hotato/blob/main/docs/LOAD.md), [A/B](https://github.com/attenlabs/hotato/blob/main/docs/AB.md) |
| **Results in Langfuse, Phoenix, LangSmith or Braintrust** | OpenTelemetry export, opt-in. [OTel export](https://github.com/attenlabs/hotato/blob/main/docs/OTEL-EXPORT.md) |
| **Regulated call data** | Runs on your machine by default. No telemetry. Every network path is opt-in and listed. [Security packet](https://github.com/attenlabs/hotato/blob/main/docs/SECURITY-PACKET.md) |

## How hotato compares

| | hotato | Hosted testing platforms |
|---|---|---|
| **Where the call audio lives** | your machine or VPC | the vendor's service |
| **Price at scale** | $0 at any volume | metered per seat, run or event |
| **Turn timing from two-channel audio** | built in, deterministic | varies by platform |
| **CI gate on a pinned call** | built in | platform-specific |
| **Works offline** | yes | often needs the service |
| **Hosted parallel runs at scale** | you run it | managed for you |
| **Team review queues, saved views** | limited | mature |

**A hosted platform fits better** when you need mature team review, a searchable trace explorer or vendor-run load at high concurrency.
The two compose. Full comparison: [docs/COMPARE.md](https://github.com/attenlabs/hotato/blob/main/docs/COMPARE.md).

## FAQ

<details>
<summary><b>Does it need an account, or send my audio anywhere?</b></summary>

No account. Scoring runs on your machine.
hotato reaches the network only for a command whose job is to, such as `scan --from vapi`, or a replay against a hosted agent, which sends it the caller audio. Every such path: [docs/EGRESS.md](https://github.com/attenlabs/hotato/blob/main/docs/EGRESS.md).

</details>

<details>
<summary><b>Does it use an LLM to score calls?</b></summary>

Not for turn timing. Talk-over, barge-in, dead air and latency are measured from the audio.
Optional rubric scoring (`hotato judge`) runs a local model and is labelled judged, not measured.

</details>

<details>
<summary><b>Which voice platforms does it work with?</b></summary>

Two-channel pulls from Vapi, Twilio, Retell and Telnyx. Inside LiveKit and Pipecat pipelines. Mono recordings from Bland, ElevenLabs, Synthflow, Millis and Cartesia, scored as indicative. Any two-channel WAV from anywhere.

</details>

<details>
<summary><b>How is it different from an LLM eval framework?</b></summary>

LLM eval frameworks score text: transcripts and model outputs.
hotato measures timing in the call audio, which a transcript cannot show, and turns a bad call into a CI test.
Use both: `hotato judge` covers transcript rubrics too.

</details>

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

`pip install "hotato[cloud]"`, then `hotato cloud serve`: accounts, roles and a shared Postgres or SQLite database, self-hosted as one Python process. Setup: [docs/SELF-HOST.md](https://github.com/attenlabs/hotato/blob/main/docs/SELF-HOST.md).

</details>

## Docs

| Start | Reference | Project |
|---|---|---|
| [Getting started](https://github.com/attenlabs/hotato/blob/main/docs/GETTING-STARTED.md) | [Every command](https://github.com/attenlabs/hotato/blob/main/docs/CLI.md) | [Contributing](https://github.com/attenlabs/hotato/blob/main/CONTRIBUTING.md) |
| [Docs site](https://hotato.dev/docs/) | [CI](https://github.com/attenlabs/hotato/blob/main/docs/CI.md) | [Security](https://github.com/attenlabs/hotato/blob/main/SECURITY.md) |
| [Moving from a hosted tool](https://github.com/attenlabs/hotato/blob/main/docs/MIGRATE.md) | [Replay](https://github.com/attenlabs/hotato/blob/main/docs/REPLAY.md) | [Changelog](https://github.com/attenlabs/hotato/blob/main/CHANGELOG.md) |
| [Failure Atlas](https://hotato.dev/atlas/) | [Methodology](https://github.com/attenlabs/hotato/blob/main/METHODOLOGY.md) | [Examples gallery](https://github.com/attenlabs/hotato/blob/main/docs/GALLERY.md) |
| [Pricing](https://hotato.dev/pricing) | [Compare](https://github.com/attenlabs/hotato/blob/main/docs/COMPARE.md) | [License](https://github.com/attenlabs/hotato/blob/main/LICENSE) |

## Contributing

- **Start small:** pick a [good first issue](https://github.com/attenlabs/hotato/issues?q=is%3Aopen+label%3A%22good+first+issue%22). Each one names the file and what done looks like.
- **Read first:** [CONTRIBUTING.md](https://github.com/attenlabs/hotato/blob/main/CONTRIBUTING.md).
- **Ask or share a catch:** [Discussions](https://github.com/attenlabs/hotato/discussions).

## License

MIT. See [LICENSE](https://github.com/attenlabs/hotato/blob/main/LICENSE).
