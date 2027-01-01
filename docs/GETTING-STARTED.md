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
  [CRITICAL] Did not stop when interrupted (barge-in)  t=2.00s  overlap=2.48s  agent did not go silent within 3.0s
      the caller took the floor and the agent kept talking over them for 2.48 s without going quiet within 3.0 s
      first setting to check (vapi): lower stopSpeakingPlan.voiceSeconds to 0.1 s if the caller was interrupting, not saying "mm-hm" (listen at 2.00 s); talked over the caller for 2.48 s without stopping; the audio shows that it kept going, not why, so this is the first setting to check
  1 incident: 1 critical, 0 warning
  report: hotato-output/local/listen-apx-6b6440627a76.html
  pin: apx-6b6440627a76  (incident apx-6b6440627a76#1)
  local view: contains audio, not for sharing
```

The last line of stdout is omitted: a `--handoff` command, with the local path,
that sends this call to engineering. A notice on stderr also gives the installed
demo path.
A bundled call where the caller cuts in at 2.00 s and the agent talks over them
for 2.48 s. The check prints the finding, writes the HTML report, and prints the
id step 4 pins. It exits 0: the demo is setup, not a gate.
Open the `report:` file in a browser to see both tracks and the talk-over.
The setting shown is for agents on Vapi; `--platform` picks another platform.
`check` writes `hotato-output/` into the current folder.

### 3. Find: check your own call, or pull one

No recording? Skip to step 4. Otherwise replace `path/to/your-call.wav` and
`call.wav` below with your recording's path.

```bash
hotato check path/to/your-call.wav --platform vapi
```

A two-channel recording has the caller on one track and the agent on the other.
That is what lets hotato tell who was speaking, so talk-over and missed
barge-in need it. A mono file (one track) still runs, but measures silence
only. It cannot tell who replied late, and those gaps cannot be pinned.
If you only have mono, [check whether the voices can be separated](DIARIZE.md).

A stereo file with identical tracks is refused as NOT SCORABLE (exit 2):
the two voices cannot be told apart. Check a file before you score it with
`hotato check call.wav --trust-only`.

WAV and RF64 read natively; MP3, M4A, FLAC and Ogg are converted with `ffmpeg`,
which must be installed. See [recording formats and limits](#recording-formats-and-limits).

hotato assumes the caller is the left channel (0). If your stack records the
caller on the right, add `--caller-channel right`; the report warns when a
recording looks swapped.

Or pull recent calls from Vapi, Retell or Twilio and write the health report:

```bash
hotato scan --from vapi      # or --from retell, --from twilio
```

Export the platform's API key first (`VAPI_API_KEY`, `RETELL_API_KEY`, or
`TWILIO_ACCOUNT_SID` and `TWILIO_AUTH_TOKEN`). To store it once, name the
platform: `hotato connect vapi` (or `retell`, `twilio`; see
[other platforms](CONNECT.md)). Every talk-over, missed barge-in, dead-air gap and latency
spike is listed with its timestamp and an id.

### 4. Pin: turn the finding into a contract

```bash
hotato pin apx-6b6440627a76
```

```text
hotato pin: apx-6b6440627a76#1 -> Did not stop when interrupted (barge-in) at t=2.00s in fd-01-missed-interruption.example.wav
  expect: yield (from the incident kind; pass --expect yield|hold to decide yourself)
  limits:   yield within 1.5 s, talk-over at most 1.5 s (--max-time-to-yield / --max-talk-over to change)
created hotato contract: pin-6b6440627a76-1-barge-in
  dir:      contracts/pin-6b6440627a76-1-barge-in.hotato
  expect:   yield
  scorable: yes
  stored clip within limits: False
  measured: did_yield=False seconds_to_yield=n/a talk_over=2.50s
            (check's 2.48s is the overlap inside the caller's speech; this 2.50s runs to the agent's yield or the window end)

To test your agent, replay: hotato prove --contracts contracts --replay-agent 'cmd:<your agent>'
(plain `hotato prove --contracts ...` only re-scores this stored clip; it does not run your agent)
try it with the bundled stand-in agent (it yields):
  hotato prove --contracts contracts --replay-agent demo
for your own agent, use the cmd: form above: https://github.com/attenlabs/hotato/blob/main/docs/REPLAY.md
```

On your own call the line can read `pin: apx-…#1 (barge-in)`. The ID is `apx-…#1`,
without the words in brackets.

`stored clip within limits: False` is expected: the contract records a call that failed.
`check` lists moments to look at; the test fails only past its limits. So a `[WARNING]`
moment can save as a test that already passes (`stored clip within limits: True`). No
signing key is needed; without one the label is marked `asserted`. The two
talk-over figures differ because they are two measurements: `check` counts the
overlap inside the caller's burst (2.48 s); the contract counts from the
caller's onset to the agent's yield, and that is the number `prove` re-checks.

**A contract contains call audio.** Only commit recordings you have permission
to share with everyone who can read the repository. Skip the next two commands
if you're outside a Git repository or it ignores `contracts/` (as the hotato
checkout does at its root). Otherwise stage just the demo contract:

```bash
git add contracts/pin-6b6440627a76-1-barge-in.hotato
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
proof: .hotato/proofs/proof/proof.json
To test your agent, add --replay-agent 'cmd:<your agent>': https://github.com/attenlabs/hotato/blob/main/docs/REPLAY.md
```

In that table, `lane` is the kind of check that ran, `tampered` counts contracts whose files
changed after saving, and `refused` counts those whose two channels look swapped or mixed.
If a saved clip is already within its limits, the line starts `RE-SCORED (FROZEN CLIP)` and the
command exits 0; your agent is still not tested.

On its own this re-scores the frozen recording, so it stays red. To see it go
green, replay the pinned caller against the bundled stand-in agent, which
yields to the caller ([`REPLAY.md`](REPLAY.md)):

```bash
hotato prove --contracts contracts --replay-agent demo
```

Its proof goes to `.hotato/proofs/proof-replay/`, beside the frozen one.

`demo` runs `python -m hotato.demo_agent --fixed` with hotato's own interpreter.
Use `demo:buggy` instead of `demo` for a stand-in that keeps talking: the contract stays red.
To test your own agent, replace `demo` with `'cmd:<the command that runs it>'`.
`check` writes `hotato-output/`, `prove` writes `.hotato/`, and a replay writes
`hotato-replay/`, with both voices in it; add all three to `.gitignore`.

Without replay, this re-measures the stored evidence: exit 0 within limits, exit 1
while the failure reproduces. Run the replay on every pull request with the
GitHub Action:

```yaml
# .github/workflows/voice-qa.yml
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

With the stand-in left in, a pass says nothing about your agent. Delete the
`replay-agent` line to run the frozen check instead; it stays red on the demo.
Before the check blocks merges, run hotato on a few calls from your own agent
where you know what happened, and set the limits from those: the
[published accuracy figures](../README.md#measured-not-guessed) come from
meeting recordings, not from voice agent calls.

Add `comment-pr: true` (with `pull-requests: write`) for one pull request
comment, updated in place. The commit-SHA pin and the other inputs are in
[`CI.md`](CI.md).

## When the gate is red

A committed contract holds a call that already failed, so exit 1 is the correct
reading, the way a snapshot test stays red until you update the snapshot. The
audio is frozen, so the gate turns green once you fix the agent and recapture the
call. Until then the red names one moment on one call, waiting for review.

To get to green, fix the agent, then replay the pinned caller against it, in CI
on every push. Replace `python agent.py --replay` with the command that runs
your agent; this example assumes you have written that program.

```bash
hotato prove --contracts contracts/ --replay-agent 'cmd:python agent.py --replay'
```

Replay streams the contract's caller channel into the agent under test, records
the new call and scores it with the same policy: red while the agent still fails
the moment, green once it does not ([`REPLAY.md`](REPLAY.md)).

For an agent hosted on Vapi or ElevenLabs, use `--replay-agent
vapi:<assistantId>` or `elevenlabs:<agentId>` with `--replay-allow-remote`. Each
replay is a call the vendor bills, and the caller audio is sent to it. Both were
tested on local stand-ins, not live accounts ([`REPLAY.md`](REPLAY.md)).

On a hosted Retell agent, `prove` re-scores the recording, so the gate stays red
until a new one is scored: make the change, place the call again, pull it
(`hotato scan --from retell --call-id <new id>`) and follow
[`RECAPTURE.md`](RECAPTURE.md).

## Recording formats and limits

Pass a finished, regular file, not a pipe. A recording saved by a streaming
recorder is fine. Hotato reads **8 kHz telephone audio** directly, including
G.711 mu-law and A-law. It skips unfamiliar recorder and editor chunks, even
after a **sized** audio chunk. You do not have to strip the tags first.

These are built-in limits, not CLI options. On bad input, `check FILE` and
`scan --stereo FILE` give a reason and exit 2. `analyze` lists the file as
skipped; the self-hosted upload reports it as unreadable. Hotato does not
score a prefix of a file that exceeds a limit.

| WAV limit | Default | What happens outside it |
| :-- | :-- | :-- |
| Sample rate | 100 to 192,000 Hz inclusive | Refused. Below 100 Hz a single sample lasts longer than the default 10 ms measurement step. The upper bound limits window and resampling work. |
| Channels | 1 to 32 | Refused. Two distinct tracks are needed to attribute talk-over. |
| Sample format | PCM 8/16/24/32 bits, float 32/64 bits, G.711 8 bits; these also work in supported extensible WAVs | Unsupported widths/codecs, incorrect bytes per frame, NaN and infinities are refused. |
| Structure and lengths | One `fmt ` before one `data`, at least one complete audio frame, chunks inside the recording | Missing or repeated audio chunks, partial frames and lengths past the container or file are refused. See the placeholder rules below. |
| Bytes behind the stated end (`_MAX_UNSTATED_SEC`) | Up to 1,024 whole chunks or ID3 tags, and less than 0.5 s worth of other bytes, are ignored. A second `data` chunk or recording counts as sound | Refused: the header ends before the file does, so part of the call would go unjudged. When only sound follows, `ffmpeg -ignore_length 1 -i input.wav -acodec pcm_s16le output.wav` exports all of it. |
| Top-level chunk count (`_MAX_WAV_CHUNKS`) | 1,024 per file, including `fmt `, `data`, `ds64` and empty tags | Refused before reading the next chunk header. |
| Metadata (`_MAX_METADATA_BYTES`) | 16 MiB total of all non-`data` payloads, including `fmt `, `ds64` and odd-byte padding; headers count separately above | Refused before reading or skipping the payload that crosses the budget. Audio does not use this budget. |
| RF64 size table | One leading `ds64`, at least 28 bytes, at most 1,024 optional 12-byte entries, all within that chunk | Missing, truncated, repeated or inconsistent size information is refused. A nonzero sample count must match the complete frames. |

**Streamed RIFF/WAVE:** `0` and `0xFFFFFFFF` in the RIFF size mean use the
actual file length. Either marker in the `data` size means that audio runs
to the end of the recording. A recorder that left the RIFF length at the
end of the header is also supported. Otherwise a concrete RIFF boundary
still applies. With an open-ended `data` chunk every remaining byte inside
that boundary is audio, except `LIST` (`INFO` or `adtl`) and `bext` chunks
that end exactly there: they are read as tags.
An empty body is still refused. **RF64** uses the 64-bit sizes in `ds64`
instead of guessing from the end of the file.

### Conversion and upload limits

Compressed files are decoded locally to a temporary PCM16 WAV. If conversion
fails or hits a limit, the temporary file is discarded. The decoded WAV must
pass the same checks as a native recording. The conversion budget is not a
file-size cap on native WAV or RF64.

| Limit | Default | What happens outside it |
| :-- | :-- | :-- |
| Decoded WAV (`_decode_limit`) | Smaller of 1 GiB and `64 KiB + 512 × input bytes` | ffmpeg output **at or above** this size is refused, even when the decoder reports success. |
| ffmpeg input | Local files only; FLAC, Ogg/Opus, MP3, AAC, MOV/MP4/M4A/3GP, Matroska/WebM, ASF/WMA, AMR, CAF and AIFF; 8 streams maximum, first audio stream only | Other demuxers, playlists, network inputs and excess streams are refused. |
| ffmpeg resources | 32 MiB per allocation (`-max_alloc`), 1,048,576 samples (`-max_samples`), one decoder thread and one filter thread | Decoder errors stop conversion. These settings do not cap total process memory. |
| ffmpeg timeout | 10 seconds per MiB of input, minimum 60 seconds, maximum 900 seconds | The process is stopped and the recording refused. |
| LiveKit PyAV path | Two-channel Ogg; at most `min(1,048,576, decoded budget in bytes / 4)` samples per input frame; stereo PCM16 output including its 44-byte header must fit the decoded budget | Invalid or oversized frames stop conversion. |
| Joining separate tracks | Two mono PCM16 views at the same rate; `36 + 4 × frames` must fit a 32-bit RIFF size (4,294,967,295 bytes) | The pair cannot be merged. |
| Self-hosted upload | 10 recordings per request, 100 MiB per recording, 250 MiB per request body | Excess count or body size rejects the request; an oversized recording is not scored. |

For a readable file in an unsupported format, export a plain WAV locally,
for example `ffmpeg -i input -map 0:a:0 -ar 16000 -c:a pcm_s16le call.wav`.
For a truncated recording, retrieve the complete original instead.

## Reference

The five steps are the whole loop. The pages below go deeper on it; take them
one at a time, in whatever order the work calls for.

- [`AUTOPSY.md`](AUTOPSY.md): everything `hotato check` and a folder scan report, and adding a trace of your agent's own steps.
- [`INVESTIGATE.md`](INVESTIGATE.md): capture-origin authentication and candidate ranking.
- [`CONTRACTS.md`](CONTRACTS.md): what a contract bundle holds and what `verify` proves.
- [`CI.md`](CI.md): the copy-paste GitHub Action with a commit-SHA pin and a PR results comment.
- [`RECAPTURE.md`](RECAPTURE.md): the path from a red gate to a green one.
- [`hotato-mcp`](../packages/hotato-mcp/README.md): drive the loop from Claude Code, Cursor, or any MCP client.
- [`../AGENTS.md`](../AGENTS.md): the same loop, written for a coding agent, plus the machine contract.
- [`latency-waterfall.md`](latency-waterfall.md): perceived latency worse than the dashboard; the per-hop waterfall from your traces.
