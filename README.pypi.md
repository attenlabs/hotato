<div align="center">

<img src="https://raw.githubusercontent.com/attenlabs/hotato/main/docs/media/brand/mark.svg" alt="hotato logo" width="80">

# hotato

**Your voice agent talks over people. hotato has the timestamps.**

Find where a voice agent talks over a caller or ignores an interruption.
Pin it as a test, then replay the caller against your agent in CI. Open source, offline.

<img src="https://raw.githubusercontent.com/attenlabs/hotato/main/docs/media/hotato-check-demo.gif" alt="hotato finds a missed interruption, suggests a Vapi setting, pins the call, then replays the caller against an agent that stops talking" width="900">

**Try it now.** No account, API key or recording needed:

```bash
uvx hotato check --demo --brief
```

</div>

```text
[CRITICAL] Did not stop when interrupted  t=2.00s  overlap=2.48s
  first setting to check (vapi): lower stopSpeakingPlan.voiceSeconds to 0.1 s
  only if the caller was interrupting, not saying "mm-hm" (listen at 2.00 s)
report: hotato-output/local/listen-apx-6b6440627a76.html
pin: apx-6b6440627a76
```

Two seconds into the [scripted call](https://github.com/attenlabs/hotato/blob/main/src/hotato/data/demo/failing/scenarios/fd-01-missed-interruption.json),
the caller says “Stop, I did not agree to the warranty.” The agent keeps reading the total.
The words alone don't tell you they spoke over each other for **2.48 seconds**.

Open the `report:` file locally and listen at 2.00 s before trying the suggested change.
The setting shown is for agents on Vapi; on Retell, LiveKit or Pipecat, add `--platform` with that name.
Exit 0 means the check ran, not that the call passed.
Use the `pin:` ID in [Quickstart](https://github.com/attenlabs/hotato#quickstart) step 4 to save this moment as a test.

`uvx` comes with [uv](https://docs.astral.sh/uv/) and fetches the package on first use.
Without uv, start at [Quickstart](https://github.com/attenlabs/hotato#quickstart) step 1.
Scoring runs locally, without an LLM.

**Next:** [Quickstart](https://github.com/attenlabs/hotato#quickstart) to use your own call · [Docs](https://github.com/attenlabs/hotato/blob/main/docs/README.md) · [Browser demo](https://hotato.dev/try/) · [Pipecat and LiveKit tests](https://github.com/attenlabs/hotato#pipecat-and-livekit-tests) · [Examples](https://github.com/attenlabs/hotato/blob/main/examples/README.md) · [Coding agents](https://github.com/attenlabs/hotato#pass-it-to-your-coding-agent)

[![PyPI](https://img.shields.io/pypi/v/hotato?style=flat-square&labelColor=0d1117&color=ff5a1f&label=pypi&logo=pypi&logoColor=white)](https://pypi.org/project/hotato/)
[![Glama](https://glama.ai/mcp/servers/attenlabs/hotato/badges/score.svg)](https://glama.ai/mcp/servers/attenlabs/hotato)
[![Python](https://img.shields.io/pypi/pyversions/hotato?style=flat-square&labelColor=0d1117&color=30363d&label=python&logo=python&logoColor=white)](https://pypi.org/project/hotato/)
[![Tests](https://img.shields.io/github/actions/workflow/status/attenlabs/hotato/tests.yml?branch=main&style=flat-square&labelColor=0d1117&label=tests&logo=githubactions&logoColor=white)](https://github.com/attenlabs/hotato/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-30363d?style=flat-square&labelColor=0d1117)](https://github.com/attenlabs/hotato/blob/main/LICENSE)
[![MCP Registry](https://img.shields.io/badge/MCP-registry-ff5a1f?style=flat-square&labelColor=0d1117&logo=modelcontextprotocol&logoColor=white)](https://registry.modelcontextprotocol.io/v0/servers/io.github.attenlabs%2Fhotato/versions/latest)
[![Agent Skills](https://img.shields.io/badge/agent%20skills-5-ff5a1f?style=flat-square&labelColor=0d1117&logo=claude&logoColor=white)](https://github.com/attenlabs/hotato/tree/main/skills)

## Highlights

- **Find** talk-over, missed barge-ins (the caller cuts in and the agent keeps talking), dead air and slow replies on a [two-track timeline](https://github.com/attenlabs/hotato/blob/main/docs/REPORTS.md).
- **See what to change** in [Vapi, Retell, LiveKit or Pipecat](https://github.com/attenlabs/hotato/blob/main/docs/FIX.md), with a suggested value and direction.
- **Pin** a missed interruption as a [test with timing limits](https://github.com/attenlabs/hotato/blob/main/docs/CONTRACTS.md) in your repo.
- **Replay** the caller against the [agent built from your pull request](https://github.com/attenlabs/hotato/blob/main/docs/REPLAY.md).
- **Compare** two versions on the [same pinned calls](https://github.com/attenlabs/hotato/blob/main/docs/AB.md), including variations in caller timing and noise.
- **Check the measurement:** [20 ms median caller-onset error on 13 AMI clips](https://github.com/attenlabs/hotato#measured-not-guessed).

## Quickstart

For a first finding in under a minute, start with the bundled call.
Run the demo in an empty directory so the test it saves (a “contract”) stays separate from yours.

1. **Install.** `uvx` runs hotato without installing it. Requires Python 3.9 or later.

   ```bash
   uv tool install hotato
   ```

   Without uv, use `pipx install hotato` or, in a virtual environment, `pip install hotato`.
   The core has [no third-party runtime dependencies](https://github.com/attenlabs/hotato/blob/main/pyproject.toml).

2. **Try the demo.** Drop `--brief` to see why hotato suggests that setting.

   ```bash
   hotato check --demo --platform vapi
   ```

   Open the HTML file on the `report:` line. The shaded region is where both voices are active.
   The `first setting to check` line is a suggestion. It doesn't edit the agent.

   <img src="https://raw.githubusercontent.com/attenlabs/hotato/main/docs/media/report-two-track.png" alt="Caller and agent tracks with 2.48 seconds of overlap shaded after the interruption at 2.00 seconds" width="900">

3. **Find.** Have your own recording? Choose one command below. Otherwise skip to step 4.

   To detect talk-over and missed interruptions, record the caller and agent on separate channels.
   A local mono file measures silence only.

   ```bash
   hotato check path/to/your-call.wav --platform vapi
   hotato scan --from vapi
   ```

   The first reads a file. `--platform vapi` selects the setting names, not a network connection. The second uses your [platform credentials](https://github.com/attenlabs/hotato/blob/main/docs/CONNECT.md)
   to download recent calls. You can also scan Retell or Twilio.

   Check the [channel order](https://github.com/attenlabs/hotato/blob/main/docs/CHANNELS.md) first: caller left, agent right by default.
   If the caller is on the right, add `--caller-channel right`.
   WAV and RF64 read natively; MP3, M4A, FLAC and Ogg need `ffmpeg`. See [formats and limits](https://github.com/attenlabs/hotato/blob/main/docs/GETTING-STARTED.md#recording-formats-and-limits).

4. **Pin.** Use the `pin:` ID from the demo or a talk-over or barge-in on your own call.
   On your own call the line can read `pin: apx-…#1 (barge-in)`. The ID is `apx-…#1`, without the words in brackets.

   ```bash
   hotato pin apx-6b6440627a76
   ```

   The contract records what the agent should do, the audio clip and the timing limits.
   Here the agent should yield within 1.5 seconds and talk over the caller for at most 1.5 seconds.
   `check` lists moments for you to look at; the test fails only past its limits. So a `[WARNING]` moment
   can save as a test that already passes (`stored clip within limits: True`).

   **Keep customer audio private.** Only commit `contracts/` where the audio belongs.
   Ignore `hotato-output/`, `.hotato/` and `hotato-replay/` (step 5 writes both voices there). To send a call to engineering:
   `hotato check call.wav --handoff` (no audio). To listen yourself:
   `hotato check call.wav`; that view, in `hotato-output/local/`, contains audio. [Audio handling](https://github.com/attenlabs/hotato/blob/main/SECURITY.md#audio-handling)

5. **Prove.** Replay the pinned caller against an agent and score the new call.
   This uses a bundled stand-in that yields. It is not your agent.
   `demo` runs `python -m hotato.demo_agent --fixed` with hotato's own Python.

   ```bash
   hotato prove --contracts contracts --replay-agent demo
   ```

   ```text
   PASS: ran hotato's demo agent, not yours (use cmd:... for yours)
   ```

   **Your agent goes here:** replace `demo` with your own, for example
   `--replay-agent 'cmd:python your_agent.py'`. That program reads the caller audio and writes agent audio
   using the [replay protocol](https://github.com/attenlabs/hotato/blob/main/docs/REPLAY.md#the-protocol-hotatoreplayv1). LiveKit, Pipecat and Vapi have
   [their own targets](https://github.com/attenlabs/hotato/blob/main/docs/REPLAY.md#agent-targets).

   Second option, with no agent: re-score the saved recording.

   ```bash
   hotato prove --contracts contracts
   ```

   ```text
   FAIL (FROZEN CLIP): this re-scored the frozen clip; it did not test your agent.
   ```

   This exits 1: the saved clip still has the talk-over. Editing your agent can't change the recording.
   If a saved clip is already within its limits, the line starts `RE-SCORED (FROZEN CLIP)` and the command
   exits 0; your agent is still not tested. In the table under that line, `lane` is the kind of check that ran,
   `tampered` counts contracts whose files changed after saving, and `refused` counts those whose two channels look swapped or mixed.

   To run on pull requests, save this workflow as `.github/workflows/voice-qa.yml`.

   ```yaml
   on: [pull_request]
   jobs:
     hotato:
       runs-on: ubuntu-latest
       steps:
         - uses: actions/checkout@v4
         - uses: attenlabs/hotato@v2.12.0
           with:
             contracts: contracts/
             hotato-version: 2.12.0
             replay-agent: demo  # bundled stand-in, NOT your agent: put your agent here
   ```

   With `demo` left in, a pass says nothing about your agent. See the
   [replay workflow](https://github.com/attenlabs/hotato/blob/main/docs/CI.md#replay-the-pinned-caller-against-the-pr-build) for a real one.
   Delete the `replay-agent` line to run the frozen check instead; it stays red on the demo.
   Before the check blocks merges, run hotato on a few calls from your own agent where you know what
   happened, and set the limits from those. The [accuracy figures below](https://github.com/attenlabs/hotato#measured-not-guessed) come
   from meeting recordings, not from voice agent calls.

   [Full walkthrough and output](https://github.com/attenlabs/hotato/blob/main/docs/GETTING-STARTED.md) · [Action inputs](https://github.com/attenlabs/hotato/blob/main/action.yml) · [CI setup](https://github.com/attenlabs/hotato/blob/main/docs/CI.md)

## Measured, not guessed

When did the caller start speaking? hotato detects speech on the caller's channel
without seeing the annotated start time. The benchmark takes the absolute difference.

On 13 clips from the [AMI Meeting Corpus](https://github.com/attenlabs/hotato/blob/main/corpus/real/README.md), the
median error between measured caller-onset and the human word-alignment label is **20 ms**.

That figure is about onset time, not about the verdict. Two limits on the yield verdict:

- On 3 of 7 real clips where the speaker rightly kept the floor, a natural pause [measures as a yield](https://github.com/attenlabs/hotato/blob/main/corpus/real/README.md).
- In a synthetic noise test, at 15 dB signal-to-noise and below, the [yield measurement disappears](https://github.com/attenlabs/hotato/blob/main/docs/BENCHMARK.md).

<img src="https://raw.githubusercontent.com/attenlabs/hotato/main/docs/media/onset-error.svg" alt="Absolute caller-onset error on 13 AMI clips: median 20 ms. One clip had 1,430 ms error at the default settings." width="820">

Both speakers were human. This tests the timestamp, not whether an agent should have stopped.
On one clip, the detector joined a brief sound to the speech that followed and
[marked the start 1.43 seconds early](https://github.com/attenlabs/hotato/blob/main/docs/BENCHMARK.md).

Reproduce it with the PyPI package on the clips in the same release:

```bash
git clone --depth 1 --branch v2.12.0 https://github.com/attenlabs/hotato && cd hotato
uvx --from hotato==2.12.0 python -m hotato.benchmark --scenarios corpus/real/scenarios --audio corpus/real/audio
```

Without uv, install as in [Quickstart](https://github.com/attenlabs/hotato#quickstart) step 1, with `hotato==2.12.0` as the package, and start the second line at `python`.

[Measurement method](https://github.com/attenlabs/hotato/blob/main/METHODOLOGY.md) · [Benchmark guide](https://github.com/attenlabs/hotato/blob/main/docs/BENCHMARK.md) · [Evidence rules](https://github.com/attenlabs/hotato/blob/main/docs/EVIDENCE-CONTRACT.md)

## What it catches: talk-over, barge-in, dead air, latency

| What happened? | What hotato measures | Can I pin it? |
|---|---|---|
| **Started before the caller finished (talk-over)** | The agent starts before the caller finishes. How long do they overlap? | Yes |
| **Did not stop when interrupted (barge-in)** | The caller cuts in. How long until the agent stops? | Yes |
| **Dead air** | How long are both sides silent? | No |
| **Slow reply** | How long from the end of the caller's turn to the agent's answer? | No |

A caller saying “mm-hm” might want the agent to keep going. Use `--expect hold`
when you pin that moment. Test it alongside a “stop” interruption before lowering
an interruption threshold. [How to choose the setting](https://github.com/attenlabs/hotato/blob/main/docs/FIX.md)

Talk-over and barge-in need separate tracks. A mixed mono file gives indicative
gap timings only. Two copies of the same track can't separate the speakers.
[Check your recording](https://github.com/attenlabs/hotato/blob/main/docs/TRUST.md) or [see how to capture both channels](https://github.com/attenlabs/hotato/blob/main/docs/INTEGRATIONS-COVERAGE.md).

<details>
<summary>See the incident list and open a call in the report</summary>

<img src="https://raw.githubusercontent.com/attenlabs/hotato/main/docs/media/hotato-report-drawer.gif" alt="Opening an incident to compare the caller and agent tracks and read the suggested setting" width="900">

</details>

## Voice agent regression tests in CI

`hotato prove` returns **0** for pass, **1** for failure and **2** for refusal or bad input.
Choose the evidence you want the job to check:

| Question | Run |
|---|---|
| Does the original clip still fail the same limits? | [Frozen check](https://github.com/attenlabs/hotato/blob/main/docs/CI.md) on the saved contract |
| Does the new build stop for that caller? | [Replay](https://github.com/attenlabs/hotato/blob/main/docs/REPLAY.md) against the changed agent |
| What if I can't run the agent in CI? | [Record a fresh call](https://github.com/attenlabs/hotato/blob/main/docs/RECAPTURE.md) and check it against the same limits |

Hosted replay on Vapi or ElevenLabs requires `--replay-allow-remote`.
It sends caller audio to the provider and incurs charges. The integrations were tested
against local stand-ins, not live accounts. [Network paths](https://github.com/attenlabs/hotato/blob/main/docs/EGRESS.md)

### Pipecat and LiveKit tests

Already testing your agent with Pipecat Evals or LiveKit Agents? Add one line to a test that runs with audio,
and it fails when the agent talks over the caller, ignores an interruption or leaves a silence longer than your limit.
A last caller turn that never gets an answer is reported, not failed:

```python
# Pipecat Evals: around the run, with record_path set on the session
with turn_taking(max_dead_air_sec=4.0):
    result = await session.run()

# LiveKit Agents: at the end of a session started with record=RECORD_AUDIO_ONLY
await assert_turn_taking(session, max_dead_air_sec=4.0)
```

Imports, setup and limits: [the guide](https://github.com/attenlabs/hotato/blob/main/docs/integrations-pipecat-livekit.md) ·
[hotato in Pipecat's documentation](https://docs.pipecat.ai/pipecat/evals/platforms/hotato)

<details>
<summary>Prefer a pytest assertion?</summary>

In a clone with `hotato` and `pytest` installed, save this as `test_call.py`
and run `pytest test_call.py` from the repo root.

```python
def test_agent_yields_to_interruption(hotato_score):
    call = "src/hotato/data/audio/01-hard-interruption.example.wav"
    verdict = hotato_score(stereo=call, expect="yield")["events"][0]["verdict"]
    assert verdict["did_yield"]
    assert verdict["seconds_to_yield"] < 1.0
```

[pytest fixtures](https://github.com/attenlabs/hotato/blob/main/docs/PYTEST.md)

</details>

## How hotato compares

| If you need to | Start with | Why |
|---|---|---|
| Measure an interruption in a recording without uploading it | **hotato** | Local timing from separate channels, a suggested setting and a test you can replay in CI. |
| Check the agent's words or tool calls inside its framework | the framework's own tests, if it has them | They run beside your agent's code. |
| Run simulated callers inside the platform you deploy on | the voice platform's built-in tests, if it has them | Run scenarios alongside your agent configuration. |
| Compare prompts across a dataset | a tracing tool | Follow traces and evaluate outputs across runs. |
| Run large call simulations without operating workers | a hosted call simulator | The vendor runs the calls. |
| Turn team reviews into evaluations | a hosted review tool | The vendor runs the shared workspace. |

**A hosted platform fits better** if you want someone else to operate the load tests,
keep searchable run history or manage a shared review workspace.
With hotato you run the jobs and maintain any [team server](https://github.com/attenlabs/hotato/blob/main/docs/SELF-HOST.md) yourself.

You can keep both. [Import tests](https://github.com/attenlabs/hotato/blob/main/docs/IMPORT.md) from Bluejay, Roark, Coval, Vapi,
ElevenLabs or Cekura and inspect the report for fields that didn't map.
[Compare deployments](https://github.com/attenlabs/hotato/blob/main/docs/COMPARE.md) · [Migration guide](https://github.com/attenlabs/hotato/blob/main/docs/MIGRATE.md)

## Pass it to your coding agent

Add the [MCP server](https://github.com/attenlabs/hotato/blob/main/packages/hotato-mcp/README.md) to Claude Code:

```bash
claude mcp add hotato -- uvx hotato-mcp
```

Then ask:

> Check the bundled demo call. Show me the overlap and the suggested setting.
> Pin the missed interruption, then compare the frozen check with replay against `demo`.

For Cursor, put this in `.cursor/mcp.json`:

```json
{ "mcpServers": { "hotato": { "command": "uvx", "args": ["hotato-mcp"] } } }
```

Install the [five Agent Skills](https://github.com/attenlabs/hotato/tree/main/skills) with
`npx skills add attenlabs/hotato`. See [AGENTS.md](https://github.com/attenlabs/hotato/blob/main/AGENTS.md) for the agent workflow.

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

## Beyond a recorded call

[Simulate a caller](https://github.com/attenlabs/hotato/blob/main/docs/SIMULATE.md) before release, [score a transcript](https://github.com/attenlabs/hotato/blob/main/docs/JUDGE.md)
or [monitor new calls](https://github.com/attenlabs/hotato/blob/main/docs/MONITOR.md) and alert on timing failures.

<details>
<summary>Watch a red-team check against a chat agent</summary>

<img src="https://raw.githubusercontent.com/attenlabs/hotato/main/docs/media/hotato-toolbox-demo.gif" alt="hotato flags a chat reply that leaks a protected string during a scripted red-team check" width="900">

[Red-team guide](https://github.com/attenlabs/hotato/blob/main/docs/REDTEAM.md) · [Load testing](https://github.com/attenlabs/hotato/blob/main/docs/LOAD.md)

</details>

[All guides](https://github.com/attenlabs/hotato/blob/main/docs/README.md) · [CLI reference](https://github.com/attenlabs/hotato/blob/main/docs/CLI.md) · [Failure Atlas](https://hotato.dev/atlas/) · [Changelog](https://github.com/attenlabs/hotato/blob/main/CHANGELOG.md)

## Contributing

Caught an interruption? [Share the timing](https://github.com/attenlabs/hotato/issues/new?template=first_catch.yml),
not the recording. Leave out names, identifiers and reports with embedded audio.

[Support](https://github.com/attenlabs/hotato/blob/main/SUPPORT.md) · [Good first issues](https://github.com/attenlabs/hotato/blob/main/docs/good-first-issues.md) · [Contributing guide](https://github.com/attenlabs/hotato/blob/main/CONTRIBUTING.md) · [PR checklist](https://github.com/attenlabs/hotato/blob/main/.github/PULL_REQUEST_TEMPLATE.md) · [Security](https://github.com/attenlabs/hotato/blob/main/SECURITY.md)

## License

[MIT](https://github.com/attenlabs/hotato/blob/main/LICENSE). The [AMI clips](https://github.com/attenlabs/hotato/blob/main/corpus/real/README.md) are licensed separately under CC BY 4.0.
