# Getting started

One path, no forks: from first touch to a CI gate that guards every pull request,
in the same five steps as the README quickstart. A first finding takes under a
minute: the install takes about 5 s and the demo check 0.4 s.

The transcript passed and the call still failed: the agent talked over the caller,
ran through the interruption, or left a beat of dead air handing the floor back.
None of that is in the words. Hotato scores the turn timing between the two voices
of a recording, pins one caught moment as a contract, and re-runs it in CI.

## The five steps

### 1. Install

```bash
uv tool install hotato
```

No uv: `pipx install hotato`. No install: `uvx hotato ...`. `pip install hotato` only inside a virtualenv (Ubuntu and Debian refuse it outside one, PEP 668).
`hotato --version` should print the current release; an older one means an earlier install is first on PATH: remove it.

No account; everything below runs offline until you pull from a platform.

### 2. Try the demo

```bash
hotato check --demo --platform vapi
```

```console
hotato check: fd-01-missed-interruption.example.wav  (6.5s, 2 channels, stereo)
  channels: caller = left (channel 0), agent = right (channel 1); the default; no voice platform documents the order, so check it once
  [CRITICAL] BARGE-IN       t=2.00s  overlap=2.48s  agent did not go silent within 3.0s
      the caller took the floor and the agent kept talking over them for 2.48 s without going quiet within 3.0 s
      change vapi: lower stopSpeakingPlan.voiceSeconds to 0.1 s; talked over the caller for 2.48 s without stopping, so the stop threshold is too high
  1 incident: 1 critical, 0 warning
  report: hotato-output/autopsy-apx-6b6440627a76.html
  pin: apx-6b6440627a76  (incidents apx-6b6440627a76#1..#1)
```

A bundled call where the caller cuts in at 2.00 s and the agent talks over them
for 2.48 s. The check prints the finding, writes the HTML report, and prints the
id step 4 pins. It exits 0: the demo is setup, not a gate.
Open the `report:` file in a browser to see both tracks and the talk-over.
`check` writes `hotato-output/` into the current folder.

### 3. Find: check your own call, or pull one

```bash
hotato check path/to/your-call.wav --platform vapi
```

A two-channel recording has the caller on one track and the agent on the other.
That is what lets hotato tell who was speaking, so talk-over and missed
barge-in need it. A mono file (one track) still runs: it measures dead air and
slow replies, and those findings cannot be pinned. A stereo file whose two
tracks carry the same audio is refused as NOT SCORABLE (exit 2), because caller
and agent cannot be told apart. Check a file before you score it with
`hotato check call.wav --trust-only`.

WAV reads natively; MP3, M4A, FLAC and Ogg are converted with `ffmpeg`, which
must be installed.

hotato assumes the caller is the left channel (0). If your stack records the
caller on the right, add `--caller-channel right`; the report warns when a
recording looks swapped.

Or pull recent calls from Vapi, Retell or Twilio and write the health report:

```bash
hotato scan --from vapi      # or --from retell, --from twilio
```

Export the platform's API key first (`VAPI_API_KEY`, `RETELL_API_KEY`, or
`TWILIO_ACCOUNT_SID` and `TWILIO_AUTH_TOKEN`), or store it once with
`hotato connect`. Every talk-over, missed barge-in, dead-air gap and latency
spike is listed with its timestamp and an id.

### 4. Pin: turn the finding into a contract

```bash
hotato pin apx-6b6440627a76
```

```text
hotato pin: apx-6b6440627a76#1 -> BARGE-IN at t=2.00s in fd-01-missed-interruption.example.wav
  expect: yield (from the incident kind; pass --expect yield|hold to decide yourself)
  limits:   yield within 1.5 s, talk-over at most 1.5 s (--max-time-to-yield / --max-talk-over to change)
created hotato contract: pin-6b6440627a76-1-barge-in
  dir:      contracts/pin-6b6440627a76-1-barge-in.hotato
  expect:   yield
  scorable: yes
  label:    asserted (reviewer=unsigned; no signing key configured, so this is an operator-asserted expectation, not a cryptographically signed human label)
  passed:   False
  measured: did_yield=False seconds_to_yield=n/a talk_over=2.50s
  vs check: check printed overlap=2.48s (inside the caller's burst); the contract's talk_over=2.50s runs from the caller's onset to the agent's yield or the window end, and is the number prove re-checks
```

`passed: False` is expected: the contract records a call that failed. No
signing key is needed; without one the label is marked `asserted`. The two
talk-over figures differ because they are two measurements: `check` counts the
overlap inside the caller's burst (2.48 s); the contract counts from the
caller's onset to the agent's yield, and that is the number `prove` re-checks.

This writes `contracts/pin-6b6440627a76-1-barge-in.hotato`. The contract bundle
is content-addressed: the clipped audio, the frame-level evidence, the policy,
and its own attestation. Commit it:

```bash
git add contracts/
git commit -m 'Pin the demo talk-over as a hotato contract'
```

### 5. Prove: the check, then the GitHub Action

```bash
hotato prove --contracts contracts
```

```text
FAIL (FROZEN CLIP): this re-scored the frozen clip; it did not test your agent.
  lane       verdict  counts
  contracts  fail     contracts=1 passed=0 failed=1 tampered=0 refused=0 assertions_failed=0
```

On its own this re-scores the frozen recording, so it stays red. To see it go
green, replay the pinned caller against the bundled stand-in agent, which
yields to the caller ([`REPLAY.md`](REPLAY.md)):

```bash
hotato prove --contracts contracts --replay-agent 'cmd:python -m hotato.demo_agent --fixed'
```

If `python` is not found, use `python3` or the interpreter hotato was
installed with; `hotato pin` prints the exact command. Use `--buggy` instead
of `--fixed` for a stand-in that keeps talking: the contract stays red. To test your own agent, put the command that runs it in
place of the stand-in. `check` writes `hotato-output/` and `prove` writes
`.hotato/`; add both to `.gitignore` and commit `contracts/`.

This re-measures the stored evidence deterministically: exit 0 pass, exit 1
while the failure reproduces. Run the same check on every pull request with the
GitHub Action:

```yaml
# .github/workflows/voice-qa.yml
on: [pull_request]
jobs:
  hotato:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: attenlabs/hotato@v2.3.0
        with:
          contracts: contracts/
          hotato-version: 2.3.0
```

Add `comment-pr: true` (with `pull-requests: write`) for one pull request
comment, updated in place. The commit-SHA pin and the other inputs are in
[`CI.md`](CI.md).

## When the gate is red

A committed contract holds a call that already failed, so exit 1 is the correct
reading, the way a snapshot test stays red until you update the snapshot. The
audio is frozen, so the gate turns green once you fix the agent and recapture the
call. Until then the red names one moment on one call, waiting for review.

To get to green, fix the agent, then replay the pinned caller against it, in CI
on every push:

```bash
hotato prove --contracts contracts/ --replay-agent 'cmd:python agent.py --replay'
```

Replay streams the contract's caller channel into the agent under test, records
the new call and scores it with the same policy: red while the agent still fails
the moment, green once it does not ([`REPLAY.md`](REPLAY.md)).

On a hosted Vapi or Retell assistant, `prove` re-scores a recording, not your
live assistant, so the gate stays red until a new recording is scored: make the
change, place the call again, pull the new recording (`hotato scan --from vapi
--call-id <new id>`, or `--from retell`) and follow
[`RECAPTURE.md`](RECAPTURE.md). Automatic replay needs an agent that CI can run:
LiveKit, Pipecat or a local process (`--replay-agent`).

## Reference

The five steps are the whole loop. The pages below go deeper on it; take them
one at a time, in whatever order the work calls for.

- [`START.md`](START.md): the guided demo, both acts (timing and say-do), in detail.
- [`INVESTIGATE.md`](INVESTIGATE.md): capture-origin authentication and candidate ranking.
- [`CONTRACTS.md`](CONTRACTS.md): what a contract bundle holds and what `verify` proves.
- [`CI.md`](CI.md): the copy-paste GitHub Action with a commit-SHA pin and a PR results comment.
- [`RECAPTURE.md`](RECAPTURE.md): the path from a red gate to a green one.
- [`ASSERTIONS.md`](ASSERTIONS.md) and [`TRACE.md`](TRACE.md): the say-do check from traces you already log.
- [`MCP.md`](MCP.md): drive the loop from Claude Code, Cursor, or any MCP client.
- [`../AGENTS.md`](../AGENTS.md): the same loop, written for a coding agent, plus the machine contract.

Symptom-first walkthroughs, each opening with the direct answer and running on
what ships in the repo:

- [`scenarios/browser-vs-pstn.md`](scenarios/browser-vs-pstn.md): passes in the browser, fails on the phone; score the same moment clean and codec-degraded.
- [`latency-waterfall.md`](latency-waterfall.md): perceived latency worse than the dashboard; the per-hop waterfall from your traces.
- [`scenarios/dtmf-verification.md`](scenarios/dtmf-verification.md): verifying DTMF from the evidence your pipeline logs.
- [`scenarios/echo-self-interruption.md`](scenarios/echo-self-interruption.md): the agent interrupts itself; TTS bleed measured and gated.
- [`scenarios/false-interruption-replay.md`](scenarios/false-interruption-replay.md): stops talking on "mhm"; pin the false yield as a CI contract.
