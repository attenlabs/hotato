---
name: pin-and-prove-a-voice-fix
description: Use after hotato found a talk-over, interruption or missed barge-in on a voice-agent call and the user wants it fixed and kept fixed, or asks to turn a bad call into a regression test. Pins the incident as a contract in the repo, then proves a setting or code change fixed it. Offline.
license: MIT
---

# Pin the failure, then prove the fix

1. Pin the incident `hotato check` reported (run in the same directory, so
   `hotato-output/` holds its result):

   ```bash
   hotato pin apx-6b6440627a76 --format json        # the top critical incident
   hotato pin 'apx-<id>#1' --format json    # one incident by rank; <id> is check's JSON "id"
   ```

   It writes `contracts/<id>.hotato/`. The default label is `--expect yield`
   (the agent should have stopped for the caller). If the agent was right to
   talk through a backchannel ("mhm"), ask the user, then pass `--expect hold`.

   Only BARGE-IN and TALK-OVER incidents on a two-channel recording can be
   pinned. For any other kind, or a one-channel recording, `hotato pin` exits 2
   and says why: fix the cause and run `hotato check` again.

2. Confirm it fails now (exit 1 while the failure holds):

   ```bash
   hotato prove --contracts contracts --format json
   ```

3. Apply the change from the incident's `fix` (the platform setting), then
   replay the pinned caller against the changed agent:

   ```bash
   hotato prove --contracts contracts --replay-agent 'cmd:python agent.py' --format json
   ```

   Exit 0 means every pinned call now passes. Without `--replay-agent`, prove
   re-scores the frozen clip, which only shows the failure was recorded.

Rules: never delete or relabel a contract to turn CI green. Report a fix as
done only after `hotato prove` exits 0. A contract contains call audio.
Commit only the specific `.hotato/` bundle the user approved for this repository.
