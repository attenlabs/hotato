# Which channel is the caller

A two-channel call recording has the caller on one channel and the agent on the
other. No voice platform documents which is which, and a swapped recording
gives wrong answers without any error: a missed interruption reads as a
talk-over, and a warning becomes a critical. This page says how hotato picks the
caller channel, how to change it, and when it warns that a recording looks
swapped.

## The default and the flag

- By default the caller is the **left** channel (channel 0) and the agent the
  **right** channel (channel 1).
- `--caller-channel left|right` changes it (a channel number such as `0` or `1`
  also works). It is taken by `hotato check`, `hotato scan` (a folder and
  `--stereo`) and every other command that reads a two-channel recording.
- `--caller-channel right` puts the agent on the left channel unless
  `--agent-channel` says otherwise.
- A report made with a non-default mapping gets its own report id, and
  `hotato pin` follows it.

Every `hotato check` report, folder `hotato scan` report and `hotato scan
--stereo` result states the mapping it used and why: a terminal line such as

    channels: caller = left (channel 0), agent = right (channel 1); the default; no voice platform documents the order, so check it once

a `channel_mapping` block in the JSON (`caller_channel`, `agent_channel`,
`caller_side`, `agent_side`, `source` = `default` or `flag`, `why`,
`swap_check`), and a row in the HTML report. A one-channel recording reports
`caller_channel: null`: the caller and the agent are not separated.

## The swap warning

hotato warns, and never swaps on its own, when both of these hold under the
mapping used:

1. the channel mapped as the caller starts speaking first, at least 1.0 s before
   the channel mapped as the agent (or the agent channel never speaks), and
2. the channel mapped as the caller speaks for longer overall.

In most calls the agent greets first and holds the floor longer, so a recording
where the "caller" does both is likely reversed. The warning names both
measurements and the flag to re-run with. The result is in
`channel_mapping.swap_check` (`suspected`, `rule`, `first_speech_sec`,
`active_sec`, `reason`).

Measured on 196 two-channel recordings, each scored in its correct order and
again with the channels swapped:

| Set | Recordings | False warnings (correct order) | Warned when swapped |
|---|---:|---:|---:|
| Bundled demo and `examples/` calls | 21 | 0 | 17 (81%) |
| `corpus/suites/gold` | 40 | 0 | 31 (78%) |
| `corpus/suites/silver` | 40 | 0 | 32 (80%) |
| `corpus/suites/*-defects` | 32 | 0 | 28 (88%) |
| `corpus/classes` | 22 | 0 | 17 (77%) |
| `corpus/vapi-defaults` | 16 | 0 | 15 (94%) |
| `corpus/real` (real meeting clips) | 13 | 0 | 9 (69%) |
| Real Vapi test calls (not in the repository) | 12 | 0 | 12 (100%) |
| **All** | **196** | **0 (0.0%)** | **161 (82.1%)** |

Limits: all but the 12 Vapi test calls are this repository's fixtures, which
put the agent first by design. An outbound call where the person answers and
speaks first is not covered by these numbers; there the warning can fire on a
correctly mapped recording, so read its reason before re-running.

## Vapi

Vapi documents its stereo recording only as the customer and the assistant on
separate channels; it does not document which channel is which. So when a call
carries the two parties as separate one-channel recordings, `hotato capture`
and `hotato vapi health` download both and build the stereo file themselves,
customer (caller) on the left, assistant (agent) on the right. The fields read,
in order:

1. `artifact.recording.mono.customerUrl` and `artifact.recording.mono.assistantUrl`
2. else `artifact.presignedCustomerUrl` and `artifact.presignedAssistantUrl`

If the shorter recording ends first it is padded with silence; the two files
are taken to start together. When the two files cannot be merged (a download is
refused, a file is not a one-channel recording, the sample rates differ),
hotato prints one line on stderr with the reason and uses Vapi's stereo file
instead: `artifact.recording.stereoUrl`, then `artifact.presignedStereoUrl`,
then the deprecated `artifact.stereoRecordingUrl` and `call.stereoRecordingUrl`.
Its channel order is the default above, and the swap warning watches it.

For other platforms hotato uses the platform's stereo file as delivered, with
the default mapping; check one call per platform with the swap warning, and set
`--caller-channel` if it fires.
