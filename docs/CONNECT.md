# Connect and scan: score every call across your stack

`hotato scan --from <stack>` connects once and ranks the turn-taking moments
across your recent calls, in two steps:

1. **`hotato connect <stack>`** -- store one stack's credentials, locally.
2. **`hotato scan --from <stack>`** -- bulk-fetch your recent recordings into
   a folder, then score every pulled call and write one offline report
   ranking the turn-taking moments it measured.

Everything scores offline; the only network call is the direct recording
download from vendor to machine. Your audio and keys stay between you and
the vendor.

## 1. Connect once

```
hotato connect vapi --api-key <key>
```

Runs a live auth check (lists one recent call), then writes the
credentials to `~/.hotato/connections.json` (mode `0600`, dir `0700`). The
key never prints and reaches only the vendor's API. Credentials also fall
back to the environment:

```
VAPI_API_KEY=<key> hotato connect vapi
```

Per-stack credentials:

| Stack | Flags (or env vars) |
| --- | --- |
| vapi | `--api-key` / `VAPI_API_KEY` |
| retell | `--api-key` / `RETELL_API_KEY` |
| twilio | `--account-sid` `--auth-token` / `TWILIO_ACCOUNT_SID` `TWILIO_AUTH_TOKEN` |
| telnyx | `--api-key` / `TELNYX_API_KEY` |
| bland | `--api-key` / `BLAND_API_KEY` |
| elevenlabs | `--api-key` / `ELEVENLABS_API_KEY` (+ `--agent-id` / `ELEVENLABS_AGENT_ID` for one agent's conversations) |
| synthflow | `--api-key` / `SYNTHFLOW_API_KEY` (+ `--model-id` / `SYNTHFLOW_MODEL_ID` to list) |
| millis | `--api-key` / `MILLIS_API_KEY` (+ `--base-url` for the EU region) |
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
each into a folder (override `--dir DIR`). `--since` accepts `7d`, `12h`,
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
produce one combined recording with no per-party channel; attributing
talk-over needs `--allow-mono`, and results stay indicative only:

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
(override the path with `--out`): every call's candidate moments ranked.
`--format json` emits the candidates plus a pull summary instead.

Dual-channel stacks get separated scoring. Mono/mixed stacks need
`--allow-mono`; without per-party separation their calls land in the
report's Skipped section.

A candidate is one measured timing moment you review and label with `hotato
pin`: a timestamp and a magnitude, not a verdict on intent.

## Which stacks pull, and how

See [`docs/ADAPTER-STATUS.md`](ADAPTER-STATUS.md) for the full map: which
stacks auto-pull dual-channel, which arrive as one mixed channel, which
capture in your own infra, and which endpoint each uses.
