<div align="center">

<img src="https://raw.githubusercontent.com/attenlabs/hotato/main/docs/media/brand/mark.svg" alt="hotato logo" width="80">

# hotato

**Your voice agent talks over people. hotato has the timestamps.**

Find where a voice agent talks over a caller or ignores an interruption.
Pin it as a test, then replay the caller against your agent in CI. Open source, offline.

[![PyPI](https://img.shields.io/pypi/v/hotato?style=flat-square&labelColor=0d1117&color=ff5a1f&label=pypi&logo=pypi&logoColor=white)](https://pypi.org/project/hotato/)
[![Python](https://img.shields.io/pypi/pyversions/hotato?style=flat-square&labelColor=0d1117&color=30363d&label=python&logo=python&logoColor=white)](https://pypi.org/project/hotato/)
[![Tests](https://img.shields.io/github/actions/workflow/status/attenlabs/hotato/tests.yml?branch=main&style=flat-square&labelColor=0d1117&label=tests&logo=githubactions&logoColor=white)](https://github.com/attenlabs/hotato/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-30363d?style=flat-square&labelColor=0d1117)](https://github.com/attenlabs/hotato/blob/main/LICENSE)

[Website](https://hotato.dev) · [Quickstart](https://github.com/attenlabs/hotato#quickstart) · [Docs](https://github.com/attenlabs/hotato/blob/main/docs/README.md) · [Browser demo](https://hotato.dev/try/) · [Examples](https://github.com/attenlabs/hotato/blob/main/examples/README.md)

<img src="https://raw.githubusercontent.com/attenlabs/hotato/main/docs/media/hotato-check-demo.gif" alt="hotato finds a missed interruption, suggests a Vapi setting, pins the call, then replays the caller against an agent that stops talking" width="900">

</div>

Try it on the bundled call. No account, API key or recording needed:

```bash
uvx hotato check --demo --brief
```

```text
[CRITICAL] Did not stop when interrupted  t=2.00s  overlap=2.48s
  first setting to check (vapi): lower stopSpeakingPlan.voiceSeconds to 0.1 s
  only if the caller was interrupting, not saying "mm-hm" (listen at 2.00 s)
report: hotato-output/local/listen-apx-6b6440627a76.html
pin: apx-6b6440627a76
```

`uvx` comes with [uv](https://docs.astral.sh/uv/) and runs hotato without installing it.
Without uv, start at [Quickstart](https://github.com/attenlabs/hotato#quickstart) step 1. Scoring runs on your machine, without an LLM.

## What it finds

| What goes wrong | What hotato measures | Can I pin it as a test? |
|---|---|---|
| **The agent starts before the caller has finished** (talk-over) | How long both talk at once | Yes |
| **The agent keeps talking when the caller cuts in** (barge-in) | How long until the agent stops | Yes |
| **Nobody says anything** (dead air) | How long both sides are silent | No |
| **The answer takes too long** (slow reply) | Time from the end of the caller's turn to the answer | No |

Talk-over and barge-in need the caller and the agent on separate channels.
A mixed mono file measures silence only. [How to record both channels](https://github.com/attenlabs/hotato/blob/main/docs/INTEGRATIONS-COVERAGE.md)

## Quickstart

Your first finding takes under a minute. Start in an empty directory, so the demo's test stays separate from yours.

1. **Install.** Requires Python 3.9 or later. The core has no third-party dependencies.

   ```bash
   uv tool install hotato
   ```

   Without uv: `pipx install hotato`, or `pip install hotato` in a virtual environment.

2. **Try the demo.** Open the file on the `report:` line to see and hear both sides.

   ```bash
   hotato check --demo --platform vapi
   ```

   <img src="https://raw.githubusercontent.com/attenlabs/hotato/main/docs/media/hotato-report-drawer.gif" alt="The report: opening an incident to compare the caller and agent tracks and read the suggested setting" width="900">

3. **Find.** Check your own calls. Read a file, or pull recent calls with your [platform credentials](https://github.com/attenlabs/hotato/blob/main/docs/CONNECT.md).

   ```bash
   hotato check path/to/your-call.wav --platform vapi
   hotato scan --from vapi
   ```

   `--platform` picks the setting names: `vapi`, `retell`, `livekit` or `pipecat`.
   hotato expects the caller on the left; if not, add `--caller-channel right`.
   MP3, M4A, FLAC and Ogg need `ffmpeg`. [Formats and limits](https://github.com/attenlabs/hotato/blob/main/docs/GETTING-STARTED.md#recording-formats-and-limits)

4. **Pin.** Save the moment as a test. Use the ID on the `pin:` line, without the words in brackets.

   ```bash
   hotato pin apx-6b6440627a76
   ```

   This saves the audio clip and its limits in `contracts/`. Here the agent must stop within
   1.5 seconds. If the caller only said “mm-hm”, pin it with `--expect hold`.

5. **Prove.** Replay the caller against an agent. `demo` is a bundled stand-in that stops when
   interrupted (`python -m hotato.demo_agent --fixed`).

   ```bash
   hotato prove --contracts contracts --replay-agent demo
   ```

   ```text
   PASS: ran hotato's demo agent, not yours (use cmd:... for yours)
   ```

   **Your agent goes here:** replace `demo` with your own, for example
   `--replay-agent 'cmd:python your_agent.py'`. LiveKit, Pipecat and Vapi have
   [their own targets](https://github.com/attenlabs/hotato/blob/main/docs/REPLAY.md#agent-targets). Replay on Vapi and ElevenLabs
   was tested against local stand-ins, not live accounts.

   Without `--replay-agent`, hotato scores the saved recording again. The demo stays red, because
   changing your agent can't change an old recording:

   ```bash
   hotato prove --contracts contracts
   ```

[The full walkthrough](https://github.com/attenlabs/hotato/blob/main/docs/GETTING-STARTED.md)

**Keep customer audio private.** Pinned tests in `contracts/` and reports in `hotato-output/local/` contain audio.
Ignore `hotato-output/`, `.hotato/` and `hotato-replay/` in git. To share a call without its audio, run `hotato check call.wav --handoff`. [Audio handling](https://github.com/attenlabs/hotato/blob/main/SECURITY.md#audio-handling)

### Run it on every pull request

Save this as `.github/workflows/voice-qa.yml`:

```yaml
on: [pull_request]
jobs:
  hotato:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: attenlabs/hotato@v2.12.1
        with:
          contracts: contracts/
          hotato-version: 2.12.1
          replay-agent: "cmd:python -m hotato.demo_agent --fixed"  # bundled stand-in, NOT your agent: put your command here
```

`hotato prove` exits **0** for a pass, **1** for a failure and **2** for a refusal or bad input.

[CI setup](https://github.com/attenlabs/hotato/blob/main/docs/CI.md) · [GitLab, Jenkins, Azure and CircleCI](https://github.com/attenlabs/hotato/blob/main/docs/CI.md#gitlab-ci-jenkins-azure-pipelines-circleci-hotato-init-ci) · [No agent in CI? Record a fresh call](https://github.com/attenlabs/hotato/blob/main/docs/RECAPTURE.md)

## Use it from your tests

With `hotato` and `pytest` installed, in a clone of this repository:

```python
def test_agent_yields_to_interruption(hotato_score):
    call = "src/hotato/data/audio/01-hard-interruption.example.wav"
    verdict = hotato_score(stereo=call, expect="yield")["events"][0]["verdict"]
    assert verdict["did_yield"]
    assert verdict["seconds_to_yield"] < 1.0
```

[pytest fixtures](https://github.com/attenlabs/hotato/blob/main/docs/PYTEST.md) · [Pipecat and LiveKit tests](https://github.com/attenlabs/hotato/blob/main/docs/integrations-pipecat-livekit.md) · [hotato in Pipecat's documentation](https://docs.pipecat.ai/pipecat/evals/platforms/hotato)

## Pass it to your coding agent

Add the [MCP server](https://github.com/attenlabs/hotato/blob/main/packages/hotato-mcp/README.md) to Claude Code:

```bash
claude mcp add hotato -- uvx hotato-mcp
```

For Cursor, put this in `.cursor/mcp.json`:

```json
{ "mcpServers": { "hotato": { "command": "uvx", "args": ["hotato-mcp"] } } }
```

Or install the [five Agent Skills](https://github.com/attenlabs/hotato/tree/main/skills) with
`npx skills add attenlabs/hotato`. [AGENTS.md](https://github.com/attenlabs/hotato/blob/main/AGENTS.md) has the agent workflow.

<!-- mcp-name: io.github.attenlabs/hotato -->

<details>
<summary>Core commands at a glance</summary>

<!-- core-loop:begin (generated by scripts/sync_core_loop.py from `hotato describe`) -->
1. `hotato check --demo --platform vapi` -- a finding on a bundled call and the setting to check
2. `hotato check ./call.wav` -- your own two-channel call recording
3. `hotato scan --from vapi` -- or pull recent calls from Vapi, Retell or Twilio
4. `hotato pin apx-<id>` -- pin the finding as a contract in your repo
5. `hotato prove --contracts contracts` -- re-score the stored clips; add --replay-agent to test the agent
<!-- core-loop:end -->

</details>

## Measured, not guessed

On 13 clips from the [AMI Meeting Corpus](https://github.com/attenlabs/hotato/blob/main/corpus/real/README.md), the
median error between measured caller-onset and the human word-alignment label is **20 ms**.
On one clip it was [1.43 seconds](https://github.com/attenlabs/hotato/blob/main/docs/BENCHMARK.md).

That is about when speech starts, not about the verdict. Two limits on the verdict:

- On 3 of 7 real clips where the speaker rightly kept the floor, a natural pause [measures as a yield](https://github.com/attenlabs/hotato/blob/main/corpus/real/README.md).
- In a synthetic noise test, at 15 dB signal-to-noise and below, the [yield measurement disappears](https://github.com/attenlabs/hotato/blob/main/docs/BENCHMARK.md).

[Run the benchmark yourself](https://github.com/attenlabs/hotato/blob/main/docs/BENCHMARK.md) · [Method](https://github.com/attenlabs/hotato/blob/main/METHODOLOGY.md) · [Evidence rules](https://github.com/attenlabs/hotato/blob/main/docs/EVIDENCE-CONTRACT.md)

## More you can do

| Goal | Guide |
|---|---|
| Choose which setting to change in Vapi, Retell, LiveKit or Pipecat | [Fix](https://github.com/attenlabs/hotato/blob/main/docs/FIX.md) |
| Compare two agent versions on the same pinned calls | [A/B](https://github.com/attenlabs/hotato/blob/main/docs/AB.md) |
| Simulate callers with accents, noise and interruptions | [Simulate](https://github.com/attenlabs/hotato/blob/main/docs/SIMULATE.md) |
| Probe what a chat agent gives away | [Red team](https://github.com/attenlabs/hotato/blob/main/docs/REDTEAM.md) |
| Watch new calls and get an alert | [Monitor](https://github.com/attenlabs/hotato/blob/main/docs/MONITOR.md) |
| Share results with your team on your own server | [Self-host](https://github.com/attenlabs/hotato/blob/main/docs/SELF-HOST.md) |
| Choose between hotato and other tools | [Compare](https://github.com/attenlabs/hotato/blob/main/docs/COMPARE.md) |

<details>
<summary>Watch a red-team check against a chat agent</summary>

<img src="https://raw.githubusercontent.com/attenlabs/hotato/main/docs/media/hotato-toolbox-demo.gif" alt="hotato flags a chat reply that leaks a protected string during a scripted red-team check" width="900">

</details>

[All guides](https://github.com/attenlabs/hotato/blob/main/docs/README.md) · [CLI reference](https://github.com/attenlabs/hotato/blob/main/docs/CLI.md) · [Failure Atlas](https://hotato.dev/atlas/) · [Changelog](https://github.com/attenlabs/hotato/blob/main/CHANGELOG.md)

## Contributing

Caught an interruption? [Share the timing](https://github.com/attenlabs/hotato/issues/new?template=first_catch.yml),
not the recording. Leave out names, identifiers and reports with embedded audio.

[Good first issues](https://github.com/attenlabs/hotato/blob/main/docs/good-first-issues.md) · [Contributing guide](https://github.com/attenlabs/hotato/blob/main/CONTRIBUTING.md) · [Support](https://github.com/attenlabs/hotato/blob/main/SUPPORT.md) · [Security](https://github.com/attenlabs/hotato/blob/main/SECURITY.md)

## License

[MIT](https://github.com/attenlabs/hotato/blob/main/LICENSE). The [AMI clips](https://github.com/attenlabs/hotato/blob/main/corpus/real/README.md) are licensed separately under CC BY 4.0.
