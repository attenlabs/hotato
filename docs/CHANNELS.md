# Which channel is the caller

A two-channel call recording has the caller on one channel and the agent on the
other. Channel order can vary by platform and recording type. A swapped recording
gives wrong answers without any error: a missed interruption reads as a
talk-over, and a warning becomes a critical. This page says how hotato picks the
caller channel, how to change it, and when it warns that a recording looks
swapped.

## The default and the flag

- By default the caller is the **left** channel (channel 0) and the agent the
  **right** channel (channel 1).
- `--caller-channel left|right` changes it (a channel number such as `0` or `1`
  also works). It is taken by `hotato check`, `hotato scan` (a folder and
  `--stereo`) and `hotato check --trust-only`. For vendor pulls, apply the flag when
  checking the downloaded file, not on `scan --from`.
- `--caller-channel right` puts the agent on the left channel unless
  `--agent-channel` says otherwise.
- A report made with a non-default mapping gets its own report id, and
  `hotato pin` follows it.

Every `hotato check` report, folder `hotato scan` report and `hotato scan
--stereo` result holds the mapping it used and why, as a `channel_mapping`
block in the JSON (`caller_channel`, `agent_channel`, `caller_side`,
`agent_side`, `source` = `default` or `flag`, `why`, `swap_check`) and a row in
the HTML report. The terminal shows it when you choose the channels yourself,
and with `hotato check --verbose`:

    channels: caller = left (channel 0), agent = right (channel 1); the default; no voice platform documents the order, so check it once

A one-channel recording reports
`caller_channel: null`: the caller and the agent are not separated.

`source` is `browser-toggle` only in a report made on the hotato.dev/try page
after the visitor set "Caller is on the: Right" there; the command line writes
`default` or `flag`. Such a report's `swap_check` also carries
`suspected_under_default` (bool): whether the default mapping looked swapped,
so a re-scored report still shows what the page first saw.

## The swap warning

hotato warns, and never swaps on its own, when either rule holds under the
mapping used.

Rule 1, who speaks first. Both of these hold:

1. the channel mapped as the caller starts speaking first, at least 1.0 s before
   the channel mapped as the agent (or the agent channel never speaks), and
2. the channel mapped as the caller speaks for longer overall: at least 1.5 times
   as long when each channel has 2 or more speech turns, since about equal talk
   time in an exchange is an ordinary call the caller opened.

Rule 2, talk-time shape, for calls where the caller really does speak first.
Each channel has at least 2 speech turns, and the channel mapped as the caller:

1. speaks at least 1.5 times as long overall as the channel mapped as the agent, and
2. has a longest turn at least 1.5 times the agent channel's longest turn.

In most calls the agent greets first, holds the floor longer and talks in the
long turns, so a recording where the "caller" does that is likely reversed. The
warning names the measurements and the exact flag to re-run with (for example
`--caller-channel right`). The result is in `channel_mapping.swap_check`
(`suspected`, `fired` = `first-speaker` or `talk-time-shape`, `rule`,
`first_speech_sec`, `active_sec`, `turns`, `longest_turn_sec`, `fix_flag`,
`reason`).

Rule 1 alone, measured on 196 two-channel recordings, each scored in its
correct order and again with the channels swapped:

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

Rule 2 added (7 Dec 2026), measured on the 164 repository recordings that
render and pass the input-health gate here (the committed two-channel WAVs and
the rendered `corpus/suites`), both orders: still 0 false warnings in the
correct order; warned when swapped on 135 (82.3%), against 134 for rule 1
alone (the `corpus/vapi-defaults` greeting overlap is the new one). Its use is
the caller-first call rule 1 cannot see: a new user's own caller-first call,
and a caller-first test call built from the bundled demo calls, both warn
swapped and stay quiet in order. The 2-turn floor keeps it off one-turn clips
where the caller cuts the agent off at once (two suite clips fire without it).

The 1.5 margin in rule 1 (22 Dec 2026), both rules on, measured without and with
it, each recording in its correct order and swapped:

| Set | Recordings | False warnings, without | with | Warned when swapped, without | with |
|---|---:|---:|---:|---:|---:|
| TurnFault-2ch labelled calls (from their labelled speech times) | 300 | 82 | 21 | 141 | 119 |
| This repository's two-channel recordings | 186 | 0 | 0 | 152 | 135 |

The labelled calls often open with the caller, which this repository's own
recordings do not, so they are where a false warning shows.

Limits: all but the 12 Vapi test calls are this repository's fixtures, which
put the agent first by design. An outbound call where the person answers,
speaks first and then talks most of the call can still trip either rule on a
correctly mapped recording, so read the warning's reason before re-running.

## Two separate recordings

Scoring a caller file and an agent file together (for example,
`hotato check --caller caller.wav --agent agent.wav --onset 2.4`) assumes both start at the same instant, because the delay
between them is read as the agent's timing. There is no clock in the files to
check that. When the two lengths differ by more than 0.5 s, hotato refuses with
exit 2 and reports the skew and missing shared start time unless you pass `--aligned` (`aligned=True` in the library) to say that
both start together. Direct pair scoring records `pair_alignment` on the event
(`caller_sec`, `agent_sec`, `length_skew_sec`, `alignment_source` =
`equal-length` for a match within 0.5 s, or `attested` for an explicit
confirmation). Scoring uses the common duration. `--aligned` does not shift
or resample the tracks. On `prove` it applies within each before/after pair.
Equal lengths are not proof of alignment; they
only mean the one visible sign of a mismatch is absent. The Vapi merge passes no
attestation, so a skewed pair there falls back to Vapi's stereo file if available.

## Near-identical channels

A recording whose two channels are exactly equal is refused as not scorable. One
that is nearly equal (a mono call copied to both channels, then re-encoded or
given a different gain per channel) is scored with a warning when the
absolute, mean-centered waveform correlation at zero lag over the whole call
is at least 0.98. Inverted copies count too. The warning appears in the
whole-call `hotato check` report and `hotato check --trust-only`. It does not
change the score or override other checks, such as the leakage gate.

## Vapi

Vapi documents its stereo recording only as the customer and the assistant on
separate channels; it does not document which channel is which. So when a call
carries the two parties as separate one-channel recordings, `hotato scan --from vapi`
downloads both and builds the stereo file itself,
customer (caller) on the left, assistant (agent) on the right. The fields read,
in order:

1. `artifact.recording.mono.customerUrl` and `artifact.recording.mono.assistantUrl`
2. else `artifact.presignedCustomerUrl` and `artifact.presignedAssistantUrl`

If the shorter recording ends first it is padded with silence; the two files
are taken to start together. When the two files cannot be merged (a download is
refused, a file is not a one-channel recording, the sample rates differ, or the
lengths differ by more than 0.5 s),
hotato prints one line on stderr with the reason and uses Vapi's stereo file
instead: `artifact.recording.stereoUrl`, `artifact.recording.stereoRecordingUrl`,
`artifact.recording.stereo.url`, then `artifact.presignedStereoUrl`,
then the deprecated `artifact.stereoRecordingUrl` and `call.stereoRecordingUrl`.
Its channel order is the default above, and the swap warning watches it.

For other platforms hotato uses the platform's stereo file as delivered, with
the default mapping; check one call per platform with the swap warning, and set
`--caller-channel` if it fires.
