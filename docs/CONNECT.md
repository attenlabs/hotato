# Connect and scan: score every call across your stack

`hotato scan --from <stack>` writes a health report for recent calls.
To set it up:

1. **`hotato connect <stack>`** -- store one stack's credentials, locally.
2. **`hotato scan --from <stack>`** -- bulk-fetch your recent recordings into
   a folder, then score the folder and rank its worst calls.

Everything scores offline; network requests include authentication, listing and
downloading calls from your vendor. Your audio and keys stay between you and
the vendor.

## 1. Connect once

```
hotato connect vapi --api-key <key>
```

Tries to list one recent call, then writes the credentials to
`~/.hotato/connections.json` (mode `0600`, dir `0700`). HTTP 401/403
stops the command (exit 2); an inconclusive probe can still store the
credentials (exit 0). The
key never prints and reaches only the vendor's API. Credentials also fall
back to the environment:

```
VAPI_API_KEY=<key> hotato connect vapi
```

Credentials for the nine stacks below. See [INTEGRATIONS.md](INTEGRATIONS.md)
for eight more, including Amazon Connect and Ultravox:

| Stack | Flags (or env vars) |
| --- | --- |
| vapi | `--api-key` / `VAPI_API_KEY` |
| retell | `--api-key` / `RETELL_API_KEY` |
| twilio | `--account-sid` `--auth-token` / `TWILIO_ACCOUNT_SID` `TWILIO_AUTH_TOKEN` |
| telnyx | `--api-key` / `TELNYX_API_KEY` |
| bland | `--api-key` / `BLAND_API_KEY` |
| elevenlabs | `--api-key` / `ELEVENLABS_API_KEY` (+ `--agent-id` / `ELEVENLABS_AGENT_ID` for one agent's conversations) |
| synthflow | `--api-key` / `SYNTHFLOW_API_KEY` (+ `--model-id` / `SYNTHFLOW_MODEL_ID` to list) |
| millis | `--api-key` / `MILLIS_API_KEY` (+ `--base-url` / `MILLIS_BASE_URL` for the EU region; without it, `https://api-west.millis.ai`) |
| cartesia | `--api-key` / `CARTESIA_API_KEY` (+ `--agent-id` / `CARTESIA_AGENT_ID` to list) |

`connect retell` checks the key by listing one call through Retell's
`POST /v3/list-calls`. `--no-verify` skips the live check for any
stack. LiveKit and Pipecat capture in your own infra: `hotato connect --setup livekit`
prints the recording setup for them. `hotato connect --setup telnyx` prints the
settings that make Telnyx record dual-channel WAV, and `hotato connect --setup bland`
prints the `record: true` option that makes Bland keep a (mono) recording.

## 2. Pull and score recent recordings

```
hotato scan --from vapi --since 7d --limit 50
```

Lists recent recordings via the vendor's verified endpoint, then downloads
each into a folder (override `--dir DIR`). The defaults are `--since 7d` and `--limit 100`.
`--since` accepts `7d`, `12h`,
`30m`, `2w`. A recording that fails to fetch is a clean skip with its
reason; the pull continues. A pull in which **every** listed recording
failed to fetch exits 2 -- an outage, not a completed pull -- so a cron or
CI wrapper reading only the exit code sees it red.

Retell lists recent calls through `POST /v3/list-calls`
([API reference](https://docs.retellai.com/api-references/list-calls)), so
`hotato scan --from retell --since 7d` works like the others. `--call-id`
is optional for every stack; it skips the list step and pulls those ids:

```
hotato scan --from retell --call-id c1 --call-id c2
```

For Twilio, `--call-id` values are Recording SIDs (`RE...`). For Telnyx
they are recording ids; a Telnyx recording must be dual-channel WAV.

**Mono / mixed stacks** (bland, elevenlabs, synthflow, millis, cartesia)
produce one combined recording with no per-party channel,
so talk-over cannot be attributed. `scan --from` implies `--allow-mono`
for these stacks. Results stay indicative only:

```
hotato scan --from bland --allow-mono --limit 20
```

An ElevenLabs pull also writes each conversation's transcript and metadata
as `<audio>.call.json` (a `hotato.call-record.v1` file) beside the audio.
Deepgram Voice Agent keeps no call history to pull; record the session in
your agent process and score the WAV with `hotato check` instead. Per-provider setup:
[`docs/INTEGRATIONS.md`](INTEGRATIONS.md).

## 3. What the scan writes

After the pull, scan runs the same zero-config scoring as `hotato check`
over the pulled folder and writes one self-contained offline HTML report
(also copy it with `--out PATH`). `--format json` prints the folder health
summary and a pull summary. Dual-channel calls contribute to the stability
score. Mixed calls get their own best-effort observations, not a verdict.
For ranked candidates to promote, use `hotato check call.wav --rank` on a
downloaded dual-channel file.

## Which stacks pull, and how

See [`docs/ADAPTER-STATUS.md`](ADAPTER-STATUS.md) for the full map: which
stacks auto-pull dual-channel, which arrive as one mixed channel, which
capture in your own infra, and which endpoint each uses.
