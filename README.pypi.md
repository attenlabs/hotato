# hotato

**Your voice agent cuts callers off.**

hotato finds where on your real calls, tells you which setting to change, and proves the fix in CI.

![hotato check --demo finds the moment in under a second](https://raw.githubusercontent.com/attenlabs/hotato/main/docs/media/hotato-check-demo.gif)

![The report: the incident list, the two-track call drawer with the tagged turns and the verdict](https://raw.githubusercontent.com/attenlabs/hotato/main/docs/media/hotato-report-drawer.gif)

[![PyPI version](https://img.shields.io/pypi/v/hotato?style=flat-square&color=ff5a1f&label=pypi)](https://pypi.org/project/hotato/)
[![Python versions](https://img.shields.io/pypi/pyversions/hotato?style=flat-square&color=ff5a1f&label=python)](https://pypi.org/project/hotato/)
[![CI](https://img.shields.io/github/actions/workflow/status/attenlabs/hotato/tests.yml?branch=main&style=flat-square&label=tests)](https://github.com/attenlabs/hotato/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/pypi/l/hotato?style=flat-square&color=ff5a1f&label=license)](https://github.com/attenlabs/hotato/blob/main/LICENSE)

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
     [CRITICAL] BARGE-IN       t=2.00s  overlap=2.48s  agent did not go silent within 3.0s
         the caller took the floor and the agent kept talking over them for 2.48 s without going quiet within 3.0 s
         change vapi: lower stopSpeakingPlan.voiceSeconds to 0.1 s; talked over the caller for 2.48 s without stopping, so the stop threshold is too high
     1 incident: 1 critical, 0 warning
     report: hotato-output/autopsy-apx-6b6440627a76.html
     pin: apx-6b6440627a76  (incidents apx-6b6440627a76#1..#1)
   ```

   The `change` line is the setting to move, which way, and why.
   `--platform` takes `vapi`, `retell`, `livekit` or `pipecat` ([docs/FIX.md](https://github.com/attenlabs/hotato/blob/main/docs/FIX.md)).

3. **Find.** Check your own two-channel call, or pull recent calls from Vapi, Retell or Twilio.

   ```bash
   hotato check ./call.wav --platform vapi
   hotato scan --from vapi    # or --from retell, --from twilio; export the API key first, or store it once with hotato connect
   ```

4. **Pin.** Turn the finding into a contract file in your repo.

   ```bash
   hotato pin apx-6b6440627a76
   ```

   ```text
   hotato pin: apx-6b6440627a76#1 -> BARGE-IN at t=2.00s in fd-01-missed-interruption.example.wav
     expect: yield (from the incident kind; pass --expect yield|hold to decide yourself)
     limits:   yield within 1.5 s, talk-over at most 1.5 s (--max-time-to-yield / --max-talk-over to change)
   created hotato contract: pin-6b6440627a76-1-barge-in
     dir:      contracts/pin-6b6440627a76-1-barge-in.hotato
   ```

5. **Prove.** The check exits 1 while the failure holds.

   ```bash
   hotato prove --contracts contracts
   ```

   ```text
   FAIL (FROZEN CLIP): this re-scored the frozen clip; it did not test your agent.
     lane       verdict  counts
     contracts  fail     contracts=1 passed=0 failed=1 tampered=0 refused=0 assertions_failed=0
   ```

   Add `--replay-agent 'cmd:python agent.py'` to replay the pinned caller against your changed agent ([docs/REPLAY.md](https://github.com/attenlabs/hotato/blob/main/docs/REPLAY.md)).
   That is how the setting change is proven.

   The GitHub Action runs it on every pull request, and CI stays red until the fix works:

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

   Add `comment-pr: true` (with `pull-requests: write`) for one pull request comment, updated in place ([docs/CI.md](https://github.com/attenlabs/hotato/blob/main/docs/CI.md)).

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
1. `hotato check --demo --platform vapi` -- a finding on a bundled call and the setting to change
2. `hotato check ./call.wav` -- your own two-channel call recording
3. `hotato scan --from vapi` -- or pull recent calls from Vapi, Retell or Twilio
4. `hotato pin apx-<id>` -- pin the finding as a check in your repo
5. `hotato prove --contracts contracts` -- the CI check; the GitHub Action runs it on every pull request
<!-- core-loop:end -->

## The report

The transcript shows two tidy turns; the audio shows the talk-over.
hotato reads each channel of the call audio and finds those moments to the second.

[![hotato check --demo: the caller cuts in at 0:02 and the agent keeps talking for 2.5 s](https://raw.githubusercontent.com/attenlabs/hotato/main/docs/assets/hotato-talkover-caught.png)](https://hotato.dev/try/)

<sub>The report `hotato check --demo` writes for the bundled call. Try it on your own recording at [hotato.dev/try](https://hotato.dev/try/).</sub>

[![PyPI version](https://img.shields.io/pypi/v/hotato?style=flat-square&color=ff5a1f&label=pypi)](https://pypi.org/project/hotato/)
[![Python versions](https://img.shields.io/pypi/pyversions/hotato?style=flat-square&color=ff5a1f&label=python)](https://pypi.org/project/hotato/)
[![CI](https://img.shields.io/github/actions/workflow/status/attenlabs/hotato/tests.yml?branch=main&style=flat-square&label=tests)](https://github.com/attenlabs/hotato/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/pypi/l/hotato?style=flat-square&color=ff5a1f&label=license)](https://github.com/attenlabs/hotato/blob/main/LICENSE)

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

## Integrations

Per-platform detail: [docs/ADAPTER-STATUS.md](https://github.com/attenlabs/hotato/blob/main/docs/ADAPTER-STATUS.md), [docs/INTEGRATIONS.md](https://github.com/attenlabs/hotato/blob/main/docs/INTEGRATIONS.md).

- **Pull both channels with your API key:** Vapi, Twilio, Retell, Telnyx.
- **Run inside your pipeline:** LiveKit, Pipecat.
- **Mono recordings only** (scored indicative-only behind `--allow-mono`): Bland, ElevenLabs, Synthflow, Millis, Cartesia.
- **No stored recording** (you score the file your deployment writes): OpenAI Realtime, Gemini Live, Grok Voice, Deepgram.
- **Tooling:** OpenTelemetry, pytest, GitHub Actions.

## Use it from your agent

hotato is built to be run by coding agents; [AGENTS.md](https://github.com/attenlabs/hotato/blob/main/AGENTS.md) is written for them.

- **MCP server:** `uvx hotato-mcp` (or `uvx --from hotato hotato-mcp`), one tool each for `check`, `scan`, `pin`, `prove` and `init`. Claude Code: `claude mcp add hotato -- uvx hotato-mcp`.
- **Claude Code plugin:** `/plugin marketplace add attenlabs/hotato`, then `/plugin install hotato@hotato` (the server plus three skills).
- **Agent Skills:** [skills/](https://github.com/attenlabs/hotato/blob/main/skills/) for finding the talk-over, pinning it and proving the fix, and adding the CI check.
- **In your repo:** `hotato init` adds a marked hotato section to AGENTS.md (and CLAUDE.md), so every agent working there runs the checks.
- **Machine output:** `--format json` on every command, exit codes 0 pass, 1 fail, 2 refused.

<!-- mcp-name: io.github.attenlabs/hotato -->

## More

[Docs](https://hotato.dev/docs/) &#183; [Every command](https://github.com/attenlabs/hotato/blob/main/docs/CLI.md) &#183; [Replay](https://github.com/attenlabs/hotato/blob/main/docs/REPLAY.md) &#183; [CI](https://github.com/attenlabs/hotato/blob/main/docs/CI.md) &#183; [Atlas](https://hotato.dev/atlas/) &#183; [Pricing](https://hotato.dev/pricing) &#183; [Contributing](https://github.com/attenlabs/hotato/blob/main/CONTRIBUTING.md) &#183; [Security](https://github.com/attenlabs/hotato/blob/main/SECURITY.md) &#183; [Changelog](https://github.com/attenlabs/hotato/blob/main/CHANGELOG.md)

If hotato caught a bug for you, a star helps other builders find it.

## License

MIT ([LICENSE](https://github.com/attenlabs/hotato/blob/main/LICENSE)).
