# Which setting to check

`hotato check` finds where your voice agent cut a caller off.
Add `--platform` to see the first setting to check, the direction, a suggested value, and why.
If the channels look swapped and the caller's side is unknown, the times stay the same but advice waits.
Check the recording and run again with `--caller-channel left` or `--caller-channel right`.
If background sound counted as speech on either channel, listen to the moment first.
The times and severity stay, but no setting is suggested even if you name the caller's channel.
Noise that the scanner left out does not block advice, and `--onset`, where you name the moment yourself, still names a setting.

```bash
hotato check call.wav --platform vapi
```

```text
  [CRITICAL] Did not stop when interrupted (barge-in)  t=2.00s  overlap=2.48s  agent did not go silent within 3.0s
      the caller took the floor and the agent kept talking over them for 2.48 s without going quiet within 3.0 s
      first setting to check (vapi): lower stopSpeakingPlan.voiceSeconds to 0.1 s if the caller was interrupting, not saying "mm-hm" (listen at 2.00 s); talked over the caller for 2.48 s without stopping; the audio shows that it kept going, not why, so this is the first setting to check
```

- Platforms: `vapi`, `retell`, `livekit`, `pipecat`. Repeat the flag, or comma-separate, for several.
- The HTML report shows the same line on each problem card, with a link to the platform's doc.
- `--format json` carries it as a `fix` list on each incident. When advice is withheld, the list is empty and `channel_mapping.advice_withheld` explains why.

## From your live config

With `--from vapi` or `--from retell`, an id, and the API key, hotato reads the agent's config and says from what value to what value.

```bash
export VAPI_API_KEY=...           # or: hotato connect vapi
hotato check call.wav --from vapi --agent-id ASSISTANT_ID
```

```text
      first setting to check (vapi): lower stopSpeakingPlan.voiceSeconds from 0.3 to 0.2 s if the caller was interrupting, not saying "mm-hm" (listen at 2.00 s); talked over the caller for 2.48 s without stopping; the audio shows that it kept going, not why, so this is the first setting to check
```

- `--call-id` reads the config as it ran: Vapi call overrides, the Retell agent version.
- `--agent-id` reads the saved assistant (Vapi) or agent (Retell).
- Reads are GET requests. hotato never writes to your platform.
- Without a key, the line keeps the direction and a suggested value.

## What each incident moves

| Incident | Vapi | Retell | LiveKit Agents | Pipecat |
|---|---|---|---|---|
| Talk-over: the agent starts before the caller finishes | raise `startSpeakingPlan.waitSeconds` | lower `responsiveness` | raise `turn_handling.endpointing.min_delay` | raise `SpeechTimeoutUserTurnStopStrategy.user_speech_timeout` |
| Missed barge-in, or a late stop | lower `stopSpeakingPlan.voiceSeconds` (`numWords` when set) | raise `interruption_sensitivity` | lower `turn_handling.interruption.min_duration` | lower `VADParams.start_secs` |
| Stopped for a backchannel ("mhm") | raise `stopSpeakingPlan.voiceSeconds` (`numWords` when set) | lower `interruption_sensitivity` | raise `turn_handling.interruption.min_duration` | raise `VADParams.start_secs` |
| Slow reply (2 to 5 s) | lower `transcriptionEndpointingPlan.onNoPunctuationSeconds` | raise `responsiveness`, then set `enable_dynamic_responsiveness` | lower `turn_handling.endpointing.min_delay` | lower `SpeechTimeoutUserTurnStopStrategy.user_speech_timeout` |
| Dead air after the caller finished (5 s or more) | LLM, tool or TTS time | LLM, tool or TTS time | lower `turn_handling.endpointing.max_delay` | lower `LLMUserAggregatorParams.user_turn_stop_timeout` |
| Dead air after the agent finished | | lower `reminder_trigger_ms` | | |
| Echo on the caller channel | `backgroundSpeechDenoisingPlan.smartDenoisingPlan.enabled` | `denoising_mode` | | |

- Names and defaults come from each platform's public docs, read 7 Dec 2026. The source cites each one.
- `SpeechTimeoutUserTurnStopStrategy` is not Pipecat's default. The setting applies only to a bot that uses that strategy.
- The step is hotato's: one bounded move per round.
- The same threshold that ignores "mhm" also delays "stop". Re-check both after each move.

## When one setting cannot fix both

One call misses a real interruption and another stops for "mhm": moving one sensitivity setting trades one failure for the other.
Try these where your platform has them, then re-run both calls:

| Platform | What to try |
|---|---|
| Vapi | `stopSpeakingPlan.numWords` (words before the agent stops); `stopSpeakingPlan.acknowledgementPhrases` (words that do not interrupt) |
| LiveKit Agents | `turn_handling.interruption.min_words`; `interruption.mode` set to `adaptive` |
| Pipecat | `MinWordsUserTurnStartStrategy(min_words=N)` |
| Retell | no word-count setting that hotato knows of; only `interruption_sensitivity` |

- A higher word count can also delay or drop a one-word "stop".

## Prove the fix

Pin the incident, change the setting, and replay the pinned caller against the changed agent:

```bash
hotato pin apx-6b6440627a76
hotato prove --contracts contracts --replay-agent 'cmd:python agent.py --replay'
```

- `prove --replay-agent` streams the pinned caller audio into your agent and scores the new call.
- It exits 1 while the agent still talks over the caller, and 0 once the change works.
- Targets: a local process, a LiveKit or Pipecat worker, or a bridge ([REPLAY.md](REPLAY.md)).
