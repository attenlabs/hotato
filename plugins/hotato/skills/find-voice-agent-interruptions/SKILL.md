---
name: find-voice-agent-interruptions
description: Use when a voice agent interrupts callers, talks over them, cuts them off, misses a barge-in, leaves dead air or replies slowly, or when someone asks to test a Vapi, Retell, Twilio, LiveKit or Pipecat voice agent on its real calls. Runs hotato on call recordings to list each incident with timestamps and the platform setting to change. Offline; no account.
license: MIT
---

# Find where the voice agent cuts callers off

1. See a finding first (bundled call, no recording needed):

   ```bash
   hotato check --demo --platform vapi --format json
   ```

2. Check a real call. It needs two channels: caller on one, agent on the
   other. `--platform` (`vapi`, `retell`, `livekit`, `pipecat`) adds the
   setting to change to each incident.

   ```bash
   hotato check ./call.wav --platform vapi --format json
   hotato check ./calls/ --format json            # a folder of recordings
   ```

3. Or pull recent calls from the platform: Vapi, Retell, Twilio, Telnyx,
   Bland, Synthflow, Millis, ElevenLabs or Cartesia. The key comes from the
   environment; never ask for it in chat. Synthflow and Cartesia need a second
   value. The variables of each platform are in
   [docs/AUTOPSY.md](https://github.com/attenlabs/hotato/blob/main/docs/AUTOPSY.md),
   "Quick start from your platform".

   ```bash
   hotato scan --from vapi --since 7d --format json
   hotato scan --from retell --call-id CALL_ID --format json
   ```

   LiveKit and Pipecat keep no recording for you: check the file your
   pipeline writes with `hotato check`.

## Read the result

- `incidents[]`: kind (BARGE-IN, TALK-OVER, DEAD AIR, LATENCY SPIKE, ECHO
  SUSPECTED, SILENCE), time, measured seconds and `fix` (the setting, which
  way, why).
- ECHO SUSPECTED: the caller channel tracks the agent's own audio, so this may be
  the agent hearing itself. Listen to the moment: if you hear the caller, it is
  a real interruption.
- SILENCE: a gap of 2 s to 5 s on a one-channel recording, which cannot show
  who stopped talking.
- `id` (`apx-...`): the autopsy id `hotato pin` takes. `report_path`: the HTML report.
- Exit 0 analyzed, 2 refused; the stderr line names the next command.
- Caller and agent swapped? Add `--caller-channel right`. Unsure the file is
  usable: `hotato check ./call.wav --trust-only`.

Next: pin the incident and prove the fix (skill `pin-and-prove-a-voice-fix`).
