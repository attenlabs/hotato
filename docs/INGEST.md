# `hotato monitor run --webhook` -- the composable passive on-ramp

Wire a webhook to `hotato monitor run --webhook` once, and every completed call is
scanned for **candidate** turn-taking moments, automatically.

`ingest` surfaces candidates; you decide which matter and promote them
with `hotato pin` -- the yield/hold label always comes from
you.

Built by **composition**, adding only a per-stack webhook parser:

```
parse the webhook payload   ->  extract the call id / recording locator
fetch the recording         ->  hotato.capture (the SAME fetch the adapters use)
scan for candidates         ->  hotato.scan (no labels, no verdict)
write a candidate report     ->  JSON always; --out an HTML report (optional)
```

## How it runs

- **You own the trigger.** Wire it to a webhook handler, a serverless
  function, or a cron over your call log. It runs offline, self-hosted;
  the only network call is the same fetch `hotato capture` already makes.
- **You own the label.** A candidate is a timing event. Only you know
  whether a caller sound was "mhm" or "stop," so the label is yours.

## Contract

```
hotato monitor run --webhook --stack {vapi|retell|twilio|livekit|pipecat} \
    (--event PAYLOAD.json | --call-id ID | --recording-sid RE...) \
    [--out report.html] [--format text|json] [--allow-mono] [--top N] [--min-gap S]

hotato monitor run --webhook --stack deepgram --event EVENTS.jsonl \
    (--stereo CALL.wav | --caller CALLER.wav --agent AGENT.wav) \
    [--keep DIR] [--out report.html] [--format text|json] [--top N] [--min-gap S]
```

- **Exit 0** -- ran (candidates reported, possibly zero).
- **Exit 2** -- parse / fetch / IO error, or not-scorable input (a mono
  recording, for example, which can't attribute overlap to caller vs
  agent). Never a pass/fail.

`--format` controls stdout (`text` listing, or `json` candidates capped by
`--top`). `--out` additionally writes an HTML report with every
candidate. A webhook payload is **untrusted DATA**: `ingest` reads only
the named locator fields.

## Wire your webhook -> `hotato monitor run --webhook`

Point your platform's call-completed webhook at a small handler that saves
the payload and shells out to `ingest` -- identical for every stack:

```python
# a minimal webhook handler (framework-agnostic pseudocode)
import json, subprocess, tempfile, os

def on_call_completed(request):
    payload = request.body                       # the platform's webhook payload
    with tempfile.NamedTemporaryFile(
        "w", suffix=".json", delete=False) as fh:
        fh.write(payload)
        event_path = fh.name
    # ingest is one process; run it out-of-band so the webhook returns fast.
    subprocess.Popen([
        "hotato", "ingest", "--stack", "vapi",
        "--event", event_path,
        "--out", f"candidates/{request_id}.html",
    ], env={**os.environ, "VAPI_API_KEY": os.environ["VAPI_API_KEY"]})
    return 200
```

A cron over your call log works just as well when you'd rather batch:

```bash
# nightly: scan yesterday's calls for candidates
for id in $(your-call-log --since yesterday --ids); do
  hotato monitor run --webhook --stack vapi --call-id "$id" \
      --format json --out "candidates/$id.html" >> candidates/$id.json
done
```

### Per-stack recipe

Webhook field paths verified against live vendor docs (2026-07-07); an
unconfirmed field is parsed **defensively** -- missing, never fabricated.

| Stack | Webhook | Field ingest reads | Credentials for the fetch |
|-------|---------|--------------------|---------------------------|
| **vapi** | end-of-call-report | `message.call.id` (confirmed) | `VAPI_API_KEY` |
| **retell** | call webhook | top-level `event` + `call.call_id` (confirmed) | `RETELL_API_KEY` |
| **twilio** | `recordingStatusCallback` | `RecordingSid` (confirmed; form-encoded body) | `TWILIO_ACCOUNT_SID` + `TWILIO_AUTH_TOKEN` |
| **livekit** | egress webhook | `egressInfo.fileResults[].location` / `.filename` (defensive) | none -- egress lands in your storage |
| **pipecat** | your own event | `recording_path` / `recording_url` (defensive) | none -- you produced the file |
| **deepgram** | none (no webhook, no call history) | the agent's own event log of Deepgram server messages (`--event`) | none -- you recorded the audio |

For **vapi / retell / twilio**, `ingest` extracts the identifier and
delegates the fetch to the same adapter `hotato capture` uses
([ADAPTER-STATUS.md](ADAPTER-STATUS.md)) -- the recording URL always comes
from that validated fetch, not the raw payload.

For **livekit / pipecat**, the recording lands in *your* infra, so the
event carries the locator directly: `recording_url` (downloaded) or
`recording_path` (read locally). A Pipecat event is whatever you emit:

```json
{ "recording_path": "captured.wav" }
```

Or skip the payload entirely with a direct id:

```bash
hotato monitor run --webhook --stack vapi   --call-id  <id>   --out candidates.html   # + VAPI_API_KEY
hotato monitor run --webhook --stack twilio --recording-sid RE... --format json       # + TWILIO_*
hotato monitor run --webhook --stack pipecat --event event.json                        # local file
```

### Deepgram Voice Agent: the agent's own recording and event log

Deepgram's Voice Agent API is a live WebSocket and keeps no call history, so
there is nothing to fetch. The agent process has what is needed: the audio it
sent and played (one two-channel WAV, caller on channel 0 and agent on
channel 1, or two mono WAVs at one sample rate) and the server messages it
received, logged one JSON object per line with a client timestamp
(`t_sec`, or `timestamp` in epoch seconds/ms or ISO 8601):

```json
{"t_sec": 0.0, "message": {"type": "Welcome", "request_id": "req-123"}}
{"t_sec": 2.5, "message": {"type": "ConversationText", "role": "user", "content": "Where is my order?"}}
{"t_sec": 3.0, "message": {"type": "AgentStartedSpeaking", "total_latency": 0.45}}
```

```bash
hotato monitor run --webhook --stack deepgram --event events.jsonl --stereo call.wav --keep calls/
```

The scan runs on the two-channel WAV as for any other stack. With `--keep`,
the WAV and a `hotato.call-record.v1` record (transcript, function calls,
`UserStartedSpeaking` / `AgentStartedSpeaking` / `AgentAudioDone` times and
latencies) are written as `calls/deepgram__<request_id>.wav` and
`.call.json`; `--format json` also carries the record as `call_record`. The
audio paths are your own files, read directly. Nothing touches the network.
Setup per provider: [INTEGRATIONS.md](INTEGRATIONS.md).

## From a candidate to a regression test

`ingest` finds the moment; you decide what should have happened and
freeze it:

```bash
# 1. ingest surfaces a candidate at t=42.18s in a call recording
# 2. you listen, decide the agent should have yielded, and promote it:
hotato pin --stereo call.wav --onset 42.18 \
    --expect yield --id refund-cutoff-001 --out tests/hotato
# 3. it is now a permanent test:
hotato run --scenarios tests/hotato/scenarios --audio tests/hotato/audio
```

See [BAD-CALL-TO-CI.md](BAD-CALL-TO-CI.md) for the full loop.

## Notes on `--allow-mono`

Discovery needs one party per channel to attribute overlap. `--allow-mono`
(or `HOTATO_ALLOW_MONO=1`) lets the *fetch* pull a mono-only recording on
retell/twilio (matching `hotato capture`), but a mono mix still reports
**not-scorable** (exit 2): overlap can't split between caller and agent.
Record dual-channel for candidates.
