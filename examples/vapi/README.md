# hotato with Vapi

Score a Vapi call for turn-taking timing: did the agent stop when the caller
took the floor, and how many seconds both talked at once. The first run uses the
call bundled in the hotato install, so it needs no Vapi account and no key.

## Try it offline

```bash
hotato connect --setup vapi
hotato check --demo
hotato pin apx-6b6440627a76
```

1. `setup` prints the Vapi recording scaffold: the stereo artifact keeps the
   customer on channel 0 and the assistant on channel 1, plus the command that
   scores the result.
2. `check --demo` analyzes the bundled two-channel call and writes a
   self-contained HTML report under `hotato-output/`. It lists the barge-in
   incident with its timestamp and measured overlap.
3. `pin` turns that incident into a portable check you can commit.

Run these from an empty working directory: step 2 writes `hotato-output/`. The
bundled call is read from disk and nothing is uploaded.

## With your Vapi account

```bash
export VAPI_API_KEY=your-private-key
hotato scan --from vapi                         # recent calls and the health report
hotato scan --from vapi --limit 10        # recordings into hotato-pull-vapi/
hotato check hotato-pull-vapi/CALL.wav     # incidents for one call
```

A single call by id:

```bash
hotato scan --from vapi --call-id CALL_ID --expect yield
```

Scoring is offline once the recording is on disk. The only network call `scan` makes is the
direct download of the recording from Vapi to your machine.

Gate CI on what you pinned:

```bash
hotato prove --contracts contracts
```

This re-scores the recording you pinned, so it stays red after a fix. To test
the assistant itself, replay the pinned caller against it:

```bash
export VAPI_API_KEY=...
hotato prove --contracts contracts --replay-agent vapi:ASSISTANT_ID --replay-allow-remote
```

Each replay is a paid Vapi call, and the caller audio is sent to Vapi. It was
tested on a local stand-in, not a live account
([`docs/REPLAY.md`](../../docs/REPLAY.md#vapi-hosted)). To prove a fix from a call
you place yourself instead, follow
[`docs/RECAPTURE.md`](../../docs/RECAPTURE.md).

See [`docs/CI.md`](../../docs/CI.md) for the workflow file.
