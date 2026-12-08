<p align="center">
<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/attenlabs/hotato/main/.github/assets/hotato-banner-dark.svg">
  <img src="https://raw.githubusercontent.com/attenlabs/hotato/main/.github/assets/hotato-banner.svg" alt="hotato: regression tests for voice agents" width="560" style="max-width:100%;height:auto;">
</picture>
</p>

# hotato

**Regression tests for voice agents. Find the calls where your voice agent broke. Keep them fixed.**

![hotato check --demo finds the moment in under a second](https://raw.githubusercontent.com/attenlabs/hotato/main/docs/media/hotato-check-demo.gif)

![The report: the incident list, the two-track call drawer with the tagged turns and the verdict](https://raw.githubusercontent.com/attenlabs/hotato/main/docs/media/hotato-report-drawer.gif)

[![PyPI version](https://img.shields.io/pypi/v/hotato?style=flat-square&color=ff5a1f&label=pypi)](https://pypi.org/project/hotato/)
[![Python versions](https://img.shields.io/pypi/pyversions/hotato?style=flat-square&color=ff5a1f&label=python)](https://pypi.org/project/hotato/)
[![CI](https://img.shields.io/github/actions/workflow/status/attenlabs/hotato/tests.yml?branch=main&style=flat-square&label=tests)](https://github.com/attenlabs/hotato/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/pypi/l/hotato?style=flat-square&color=ff5a1f&label=license)](https://github.com/attenlabs/hotato/blob/main/LICENSE)

The caller cut in and your agent kept talking. The transcript shows two tidy turns; the audio shows the talk-over.
hotato reads the call audio, finds those moments to the second, and turns each one into a test that keeps CI red until it is fixed.

[![hotato check --demo: the caller cuts in at 0:02 and the agent keeps talking for 2.5 s](https://raw.githubusercontent.com/attenlabs/hotato/main/docs/assets/hotato-talkover-caught.png)](https://hotato.dev/try/)

<sub>The report `hotato check --demo` writes for the bundled call. Try it on your own recording at [hotato.dev/try](https://hotato.dev/try/).</sub>

## Quickstart

A first finding in under a minute: the install takes about 5 s and the demo check 0.4 s. No account; it runs offline.

1. **Install.**

   ```bash
   pip install hotato
   ```

2. **Try the demo.** A bundled call where the caller cuts in at 2.00 s and the agent talks over them for 2.48 s:

   ```bash
   hotato check --demo        # prints the finding and its id: pin: apx-6b6440627a76
   ```

3. **Find.** Check your own call, or pull recent calls from Vapi, Retell or Twilio. Every talk-over, missed barge-in, dead-air gap and latency spike is listed with its timestamp and an id.

   ```bash
   hotato check ./call.wav
   hotato scan --from vapi    # or --from retell, --from twilio; export the API key first, or store it once with hotato connect
   ```

4. **Pin.** Turn the finding into a contract file in your repo:

   ```bash
   hotato pin apx-6b6440627a76          # writes contracts/pin-6b6440627a76-1-barge-in.hotato
   ```

5. **Prove.** The check fails (exit 1) while the failure holds, and the GitHub Action runs it on every pull request:

   ```bash
   hotato prove --contracts contracts   # exit 1 while the failure reproduces
   ```

   ```yaml
   # .github/workflows/voice-qa.yml
   on: [pull_request]
   jobs:
     hotato:
       runs-on: ubuntu-latest
       steps:
         - uses: actions/checkout@v4
         - uses: attenlabs/hotato@v1.27.0
           with:
             contracts: contracts/
             hotato-version: 1.27.0
   ```

   Add `comment-pr: true` (with `pull-requests: write`) for one pull request comment, updated in place ([docs/CI.md](https://github.com/attenlabs/hotato/blob/main/docs/CI.md)). Add `--replay-agent 'cmd:python agent.py'` to `prove` to replay the pinned caller against your new agent: CI stays red until the fix makes it green ([docs/REPLAY.md](https://github.com/attenlabs/hotato/blob/main/docs/REPLAY.md)).

The same run, step by step: [docs/GETTING-STARTED.md](https://github.com/attenlabs/hotato/blob/main/docs/GETTING-STARTED.md).

Show the result in your README: `hotato contract verify contracts --format json > contract-verify.json`, then `hotato prove --badge contract-verify.json` writes a `voice tested | hotato 12/12 pass` badge file for your repo and prints its Markdown. The badge URL comes from your GitHub remote; outside a GitHub checkout add `--url` with the file's public raw URL ([docs/CI.md](https://github.com/attenlabs/hotato/blob/main/docs/CI.md#readme-badge)).

Or in pytest, from a clone (`pip install hotato pytest`, then `pytest test_call.py`):

```python
def test_agent_yields_to_interruption(hotato_score):
    call = "src/hotato/data/audio/01-hard-interruption.example.wav"
    verdict = hotato_score(stereo=call, expect="yield")["events"][0]["verdict"]
    assert verdict["did_yield"]
    assert verdict["seconds_to_yield"] < 1.0
```

The five commands, as `hotato --help` lists them:

<!-- core-loop:begin (generated by scripts/sync_core_loop.py from `hotato describe`) -->
1. `hotato check --demo` -- a finding on a bundled call, no setup
2. `hotato check ./call.wav` -- your own two-channel call recording
3. `hotato scan --from vapi` -- or pull recent calls from Vapi, Retell or Twilio
4. `hotato pin apx-<id>` -- pin the finding as a check in your repo
5. `hotato prove --contracts contracts` -- the CI check; the GitHub Action runs it on every pull request
<!-- core-loop:end -->

## What it finds

- **Talk-over:** the agent speaking over the caller, and for how long.
- **Missed barge-in:** the caller cut in and the agent did not stop, or stopped late.
- **Dead air and latency spikes:** silent gaps and slow replies, each with its timestamp.

Every finding names the evidence it stands on ([docs/EVIDENCE-CONTRACT.md](https://github.com/attenlabs/hotato/blob/main/docs/EVIDENCE-CONTRACT.md)).

## Why it is different

- **Measured from the audio, one channel per party.** No LLM judge in the loop; the same recording gives the same verdict, byte for byte.
- **Free, MIT, offline.** It runs in your repo and your CI; no call leaves your machine.
- **The public [Failure Atlas](https://hotato.dev/atlas/):** voice-agent failure modes, each linked to public reports and the stack it was seen on.
- **Measurement error published against human labels.** On 13 recorded AMI Meeting Corpus clips, the median error between measured caller-onset and the human word-alignment label is **20 ms** ([the clips](https://github.com/attenlabs/hotato/blob/main/corpus/real/README.md), [the method](https://github.com/attenlabs/hotato/blob/main/METHODOLOGY.md)). Reproduce it: `PYTHONPATH=src python3 -m hotato.benchmark --scenarios corpus/real/scenarios --audio corpus/real/audio` (the same command with no arguments scores the 16 synthetic fixtures instead).

## Also in the box, under the same loop

- **Scores calls** on outcome, policy, conversation, speech and reliability ([docs/CONVERSATION-TEST.md](https://github.com/attenlabs/hotato/blob/main/docs/CONVERSATION-TEST.md)).
- **Monitors production:** `hotato monitor run --stack vapi` scores each new call and alerts Slack, PagerDuty, Teams, email or a webhook ([docs/MONITOR.md](https://github.com/attenlabs/hotato/blob/main/docs/MONITOR.md)).
- **Local viewer:** `hotato ui` opens the calls, incidents and contracts that check, scan and pin wrote, in a browser tab, nothing to install ([docs/LOCAL-UI.md](https://github.com/attenlabs/hotato/blob/main/docs/LOCAL-UI.md)).
- **MCP for coding agents:** `uvx --from "hotato[mcp]" hotato-mcp` ([docs/MCP.md](https://github.com/attenlabs/hotato/blob/main/docs/MCP.md)).

**Integrations** ([per-platform detail](https://github.com/attenlabs/hotato/blob/main/docs/ADAPTER-STATUS.md), [docs/INTEGRATIONS.md](https://github.com/attenlabs/hotato/blob/main/docs/INTEGRATIONS.md)):

- **Pull both channels with your API key:** Vapi, Twilio, Retell, Telnyx.
- **Run inside your pipeline:** LiveKit, Pipecat.
- **Mono recordings only** (scored indicative-only behind `--allow-mono`): Bland, ElevenLabs, Synthflow, Millis, Cartesia.
- **No stored recording** (you score the file your deployment writes): OpenAI Realtime, Gemini Live, Grok Voice, Deepgram.
- **Tooling:** OpenTelemetry, pytest, GitHub Actions.

## More

[Docs](https://hotato.dev/docs/) &#183; [Every command](https://github.com/attenlabs/hotato/blob/main/docs/CLI.md) &#183; [Replay](https://github.com/attenlabs/hotato/blob/main/docs/REPLAY.md) &#183; [CI](https://github.com/attenlabs/hotato/blob/main/docs/CI.md) &#183; [Atlas](https://hotato.dev/atlas/) &#183; [Pricing](https://hotato.dev/pricing) &#183; [Contributing](https://github.com/attenlabs/hotato/blob/main/CONTRIBUTING.md) &#183; [Security](https://github.com/attenlabs/hotato/blob/main/SECURITY.md) &#183; [Changelog](https://github.com/attenlabs/hotato/blob/main/CHANGELOG.md)

## License

MIT ([LICENSE](https://github.com/attenlabs/hotato/blob/main/LICENSE)).

mcp-name: io.github.attenlabs/hotato
