<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/attenlabs/hotato/main/.github/assets/hotato-banner-dark.svg">
  <img src="https://raw.githubusercontent.com/attenlabs/hotato/main/.github/assets/hotato-banner.svg" alt="hotato: simulate, monitor and gate voice agents in CI" width="560" style="max-width:100%;height:auto;">
</picture>

<p>
<a href="https://pypi.org/project/hotato/"><img src="https://img.shields.io/pypi/v/hotato?style=flat-square&color=ff5a1f&label=pypi" alt="PyPI version"></a>
<a href="https://pypistats.org/packages/hotato"><img src="https://img.shields.io/pypi/dm/hotato?style=flat-square&color=ff5a1f&label=downloads" alt="Downloads per month"></a>
<a href="https://pypi.org/project/hotato/"><img src="https://img.shields.io/pypi/pyversions/hotato?style=flat-square&color=ff5a1f&label=python" alt="Python versions"></a>
<a href="https://github.com/attenlabs/hotato/actions/workflows/tests.yml"><img src="https://img.shields.io/github/actions/workflow/status/attenlabs/hotato/tests.yml?branch=main&style=flat-square&label=tests" alt="CI status"></a>
<a href="https://inspect.software/software/attenlabs/hotato"><img src="https://img.shields.io/endpoint?url=https%3A%2F%2Finspect.software%2Fbadge%2Fv1%2Fattenlabs%2Fhotato.json&style=flat-square&color=ff5a1f" alt="inspect.software software health: grade A"></a>
<a href="https://github.com/attenlabs/hotato/blob/main/LICENSE"><img src="https://img.shields.io/pypi/l/hotato?style=flat-square&color=ff5a1f&label=license" alt="MIT license"></a></p>
<!-- Stars badge (shields.io github/stars/attenlabs/hotato): add once the repo passes ~25 stars. -->

# hotato

**Open-source voice agent testing and monitoring: simulate, evaluate, monitor, gate CI. Free to self-host, hosted when you want it.**

**What hotato measures that others don't:** where the agent talked over the caller (talk-over), kept talking after a barge-in, or left the caller in dead air or a latency spike, measured from the call audio on any stack.
On 13 recorded AMI Meeting Corpus clips, the median error between measured caller-onset and the human word-alignment label is **20 ms**.

Find what broke in your agent calls. Pin it and CI stays red until you fix it.

Vapi, Retell, Twilio, Bland, Synthflow, Millis, LiveKit, Pipecat, or local audio. MIT.

**[hotato.dev](https://hotato.dev)** &#183; [Docs](https://github.com/attenlabs/hotato/blob/main/docs/README.md) &#183; [Atlas](https://hotato.dev/atlas/)

</div>

## The platform

| Area | What it does | Start here |
| :-- | :-- | :-- |
| **Simulate** | Seeded scripted callers: a persona pack, your own scenarios, and red-team callers (prompt injection, jailbreak, social engineering, PII leakage). | `hotato simulate --list` &#183; [SIMULATE.md](https://github.com/attenlabs/hotato/blob/main/docs/SIMULATE.md) |
| **Evaluate** | Turn-timing metrics from the audio, assertions over transcript and trace, judge rubrics on a local model, scorecards across outcome, policy, conversation, speech, reliability. | `hotato check ./call.wav` &#183; [ASSERTIONS.md](https://github.com/attenlabs/hotato/blob/main/docs/ASSERTIONS.md) &#183; [RUBRIC.md](https://github.com/attenlabs/hotato/blob/main/docs/RUBRIC.md) |
| **Monitor** | Checks every new production call on LiveKit, Pipecat, Vapi and Retell (plus Telnyx and ElevenLabs); alert rules page Slack, PagerDuty, Teams, email or a webhook. `hotato pull` fetches calls from Twilio, Bland, Synthflow, Millis and more. | `hotato monitor run --stack vapi --rules rules.json` &#183; [MONITOR.md](https://github.com/attenlabs/hotato/blob/main/docs/MONITOR.md) |
| **Review** | A review queue of flagged calls; each pass/fail label is saved as a file and calibrates the judge. | `/review` in `hotato console` &#183; [WORKSPACE.md](https://github.com/attenlabs/hotato/blob/main/docs/WORKSPACE.md) |
| **Trends and latency** | Per-turn STT, LLM and TTS latency with P50/P95 from OTel traces; daily trends and the latency distribution in the console. | `hotato trace latency --otel trace.json` &#183; [LATENCY-STAGES.md](https://github.com/attenlabs/hotato/blob/main/docs/LATENCY-STAGES.md) |
| **CI gate** | Pins a failing call as a content-addressed contract; the GitHub Action fails the pull request while it still fails. | `hotato pin apx-<id>` &#183; [CI.md](https://github.com/attenlabs/hotato/blob/main/docs/CI.md) |
| **Team console** | Self-hosted team web app: scored calls, persona test runs, alert rules and connections. | `docker compose up` &#183; [CLOUD.md](https://github.com/attenlabs/hotato/blob/main/docs/CLOUD.md) |
| **Atlas** | Public reports of voice-agent failure modes across stacks, grouped by mode, regenerated hourly. | https://hotato.dev/atlas/ |

## Quickstart

### CLI

Score one recording for talk-over and silence, then turn the failure it finds into a CI test. This runs on the bundled sample, with no account and no key:

```bash
pip install hotato
hotato check --demo                  # barge-in, talk-over and dead air from the audio; prints an apx- id
hotato pin apx-d492a51b53ff          # pin that incident as a contract in contracts/
hotato prove --contracts contracts   # the CI check: exit 1 while the failure reproduces
```

For your own call, `hotato check ./call.wav` prints the id to pin.

`pip install hotato pytest`, then assert on a recorded call in five lines
(`pytest test_call.py`, from a clone):

```python
def test_agent_yields_to_interruption(hotato_score):
    call = "src/hotato/data/audio/01-hard-interruption.example.wav"
    verdict = hotato_score(stereo=call, expect="yield")["events"][0]["verdict"]
    assert verdict["did_yield"]
    assert verdict["seconds_to_yield"] < 1.0
```

The `hotato_score` fixture comes from the pytest plugin that `pip install hotato` registers ([`docs/PYTEST.md`](https://github.com/attenlabs/hotato/blob/main/docs/PYTEST.md)).
Or straight from the shell:

```bash
pip install hotato
hotato check --demo             # a bundled failing call: what broke, and when
hotato check ./call.wav         # then your own recording
hotato vapi health              # or your recent Vapi calls
```

### Wire it into your agent repo

From the root of a LiveKit, Pipecat, Vapi, Retell, Twilio, ElevenLabs, Deepgram or Telnyx agent repo:

```bash
pip install hotato pytest
hotato init --ci github --agents             # stack read from your dependencies; --dry-run prints the plan
pytest -q tests/test_hotato_turn_taking.py   # talk-over, cut-off and dead air, offline
```

It writes `hotato.checks.json`, a pytest test on the hotato plugin, a GitHub workflow and an `AGENTS.md` section, and never overwrites a file that exists.
Committed starters: [`examples/livekit-starter`](https://github.com/attenlabs/hotato/blob/main/examples/livekit-starter/), [`examples/pipecat-starter`](https://github.com/attenlabs/hotato/blob/main/examples/pipecat-starter/). Details: [`docs/INIT.md`](https://github.com/attenlabs/hotato/blob/main/docs/INIT.md).

### Docker

The team console, self-hosted, from a clone, in one command:

```bash
docker compose up
```

Port 8080 taken? `HOTATO_PORT=8081 docker compose up`.

It starts the console with Postgres, generated secrets and a seeded demo workspace, and prints the URL (`http://localhost:8080`) and the first sign-in's password ([`docs/SELF-HOST.md`](https://github.com/attenlabs/hotato/blob/main/docs/SELF-HOST.md)). That owner's own project starts with the demo's failing calls as sample data: open one, press **Add to test set**, then **Run test set**. Pulls, test-set runs and webhook calls run as background jobs with a per-project and per-member limit; send the webhook token in an `Authorization: Bearer` header ([`docs/CLOUD.md`](https://github.com/attenlabs/hotato/blob/main/docs/CLOUD.md)).

The same console on your laptop, with no Docker and no account, filled with the demo workspace:

```bash
pip install 'hotato[cloud]'
hotato ui --demo
```

Details: [`docs/LOCAL-UI.md`](https://github.com/attenlabs/hotato/blob/main/docs/LOCAL-UI.md).

Advanced, for production installs that pass every secret by hand (no demo; the first `/signup` creates the first account):

```bash
export HOTATO_CLOUD_SECRET=$(python3 -c "import secrets; print(secrets.token_urlsafe(48))")
export POSTGRES_PASSWORD=$(python3 -c "import secrets; print(secrets.token_urlsafe(24))")
docker compose -f docker-compose.cloud.yml up -d --build
```

The read-only evidence workspace is `docker compose --profile workspace up -d` on `127.0.0.1:8321`.

### CI

The exit code **is** the verdict: `0` pass, `1` fail, `2` refuse (could not tell).

```yaml
# .github/workflows/voice-qa.yml
on: [pull_request]
jobs:
  hotato:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: attenlabs/hotato@v1.24.0
        with:
          contracts: contracts/
          hotato-version: 1.24.0
```

`contracts/` holds what `pin` wrote. Full workflow: [`docs/CI.md`](https://github.com/attenlabs/hotato/blob/main/docs/CI.md).
Add `comment-pr: true` (with `pull-requests: write`) for one pull request comment, updated in place:
the verdict, what failed with its evidence, and what changed against the base branch ([`docs/PR-COMMENT.md`](https://github.com/attenlabs/hotato/blob/main/docs/PR-COMMENT.md)).

## Why hotato

- **Offline and deterministic.** The core is stdlib-only Python with no network call of its own; the same recording gives the same report, byte for byte.
- **Audio-level timing.** It measures the gap between the two voices, where barge-in, talk-over and dead air live and a transcript cannot see.
- **MIT, no seat cap.** Self-host the CLI, the console and the team app; no per-seat, per-run or per-event meter.
- **Evidence you can re-run.** Every verdict carries its own evidence and links to the policy it stands on ([`docs/EVIDENCE-CONTRACT.md`](https://github.com/attenlabs/hotato/blob/main/docs/EVIDENCE-CONTRACT.md)).

## What it finds

| Failure | What hotato measures |
| :-- | :-- |
| **Say-do gap** | The caller interrupts to cancel (a barge-in), the agent says "canceled", the booking tool fires anyway: turn timing from the audio, the tool call from your OTel trace. |
| **Latency spike** | The pause before a reply going from 800 ms to over 2 s. |
| **Dead air** | That pause reaching 5 s, or the line going quiet. |
| **Talk-over** | The agent starts a fresh utterance over the caller. |

<img src="https://raw.githubusercontent.com/attenlabs/hotato/main/docs/assets/hotato-demo-report.png" alt="The hotato report for the bundled demo call: the agent talks over a 2.0 s interruption, marked FAIL with the fix" width="720" style="max-width:100%;height:auto;">

The voice failure atlas: public reports of voice-agent failure modes, grouped by mode and regenerated hourly: https://hotato.dev/atlas/

Bland, Synthflow and Millis mix both voices onto one channel, so `hotato <stack> health` measures
silence timing, dead air and latency gaps there, each finding with its measured confidence;
barge-in and talk-over need two channels.

## The core loop

<!-- core-loop:begin (generated by scripts/sync_core_loop.py from `hotato describe`) -->
1. `hotato check ./call.wav` -- drop one recording in, get the incidents out
2. `hotato scan ./calls` -- the folder health report over a directory
3. `hotato vapi health` -- pull recent Vapi calls and write the health report
4. `hotato pin apx-<id>` -- pin an incident from step 1 as a portable check
5. `hotato prove --contracts contracts` -- the CI check re-runs the stored evidence
<!-- core-loop:end -->

`hotato pin` turns one incident into a portable failure check; `hotato prove` re-measures every stored check
and fails the build rather than pass on evidence it cannot re-read.
Clearing a pinned check takes a fresh call of the same moment. In CI, `hotato contract verify contracts --replay --agent TARGET` replays each pinned caller against the agent built from the pull request and scores the new call, so the PR stays red until the call passes ([`docs/REPLAY.md`](https://github.com/attenlabs/hotato/blob/main/docs/REPLAY.md)). Against the deployed agent: `hotato drive <bundle>` (Vapi, Twilio or Telnyx) or [`docs/RECAPTURE.md`](https://github.com/attenlabs/hotato/blob/main/docs/RECAPTURE.md).

For continuous use: `hotato monitor run` on LiveKit, Pipecat, Vapi or Retell calls, and `hotato console --production-db evidence.db` to watch calls land live.

## Point your agent at it

Point Claude Code, Cursor, or any coding agent at this repo: it reads [`AGENTS.md`](https://github.com/attenlabs/hotato/blob/main/AGENTS.md) and runs the loop end to end offline, no key.
Over local stdio the MCP server adds the scorer plus read/verify/propose tools:
`uvx --from "hotato[mcp]" hotato-mcp` ([`docs/MCP.md`](https://github.com/attenlabs/hotato/blob/main/docs/MCP.md)). Deploying is yours.

## Go deeper

The whole loop, command by command: [`docs/LIFECYCLE.md`](https://github.com/attenlabs/hotato/blob/main/docs/LIFECYCLE.md).
First touch to a CI gate: [`docs/GETTING-STARTED.md`](https://github.com/attenlabs/hotato/blob/main/docs/GETTING-STARTED.md).
Feed it what you already have: [`docs/CONNECT.md`](https://github.com/attenlabs/hotato/blob/main/docs/CONNECT.md) &#183;
[`docs/TRACE.md`](https://github.com/attenlabs/hotato/blob/main/docs/TRACE.md) &#183; [`docs/SIMULATE.md`](https://github.com/attenlabs/hotato/blob/main/docs/SIMULATE.md) &#183; [`docs/TESTS.md`](https://github.com/attenlabs/hotato/blob/main/docs/TESTS.md).
Next to the hosted alternatives: [`docs/COMPARE.md`](https://github.com/attenlabs/hotato/blob/main/docs/COMPARE.md).
A report for every live session: [`docs/livekit-reporter.md`](https://github.com/attenlabs/hotato/blob/main/docs/livekit-reporter.md) (LiveKit AgentSession) &#183; [`docs/pipecat-observer.md`](https://github.com/attenlabs/hotato/blob/main/docs/pipecat-observer.md) (Pipecat observer).

The deep toolkit -- capture, simulation, load, benchmarking, the fix ladder,
the fleet control plane -- lives under `hotato lab` (`hotato lab --help`).
The public commands are durable; every command name that worked before 1.17 still runs unchanged.

## Specifications

| Property | Value |
| :-- | :-- |
| Footprint | ~10 MiB installed, 0 runtime dependencies (stdlib-only) |
| Reproducibility | byte-for-byte: the same recording, the same report |
| Exit codes | `0` pass &#183; `1` fail &#183; `2` refuse |
| Release integrity | OIDC Trusted Publishing + build-provenance attested |
| Runtime | offline, off the production data path |

<details>
<summary><b>Verify the measurement yourself</b></summary>

```bash
PYTHONPATH=src python3 -m hotato.benchmark \
  --scenarios corpus/real/scenarios --audio corpus/real/audio
```

On 13 recorded AMI Meeting Corpus clips, the median error between measured caller-onset and the human word-alignment label is **20 ms**. Provenance: [`corpus/real/README.md`](https://github.com/attenlabs/hotato/blob/main/corpus/real/README.md) &#183; method: [`METHODOLOGY.md`](https://github.com/attenlabs/hotato/blob/main/METHODOLOGY.md).

Timing is measurable only when the two voices arrive on separate channels; a mono or mixed export is marked **NOT SCORABLE** and refused (`hotato trust --stereo call.wav`). The full four-tier evidence policy (what each verdict stands on, per input) is [`docs/EVIDENCE-CONTRACT.md`](https://github.com/attenlabs/hotato/blob/main/docs/EVIDENCE-CONTRACT.md).

</details>

## Contribute

Issues and PRs welcome: [`CONTRIBUTING.md`](https://github.com/attenlabs/hotato/blob/main/CONTRIBUTING.md) &#183; [`SECURITY.md`](https://github.com/attenlabs/hotato/blob/main/SECURITY.md) &#183; [`CHANGELOG`](https://github.com/attenlabs/hotato/blob/main/CHANGELOG.md) &#183; [`docs/`](https://github.com/attenlabs/hotato/blob/main/docs/)

## License

MIT ([`LICENSE`](https://github.com/attenlabs/hotato/blob/main/LICENSE))

<div align="center"><sub>Know when to pass it on.</sub></div>

mcp-name: io.github.attenlabs/hotato
