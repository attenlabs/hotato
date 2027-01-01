# hotato with Twilio

Score a Twilio call for turn-taking timing: did the agent stop when the caller
took the floor, and how many seconds both talked at once. The first run uses the
call bundled in the hotato install, so it needs no Twilio account and no key.

## Try it offline

```bash
hotato connect --setup twilio
hotato check --demo
hotato pin apx-6b6440627a76
```

1. `setup` prints the Twilio recording scaffold: how to record both legs on
   separate channels, plus the command that scores the result.
2. `check --demo` analyzes the bundled two-channel call and writes a
   self-contained HTML report under `hotato-output/`. It lists the barge-in
   incident with its timestamp and measured overlap.
3. `pin` turns that incident into a portable check you can commit.

Run these from an empty working directory: step 2 writes `hotato-output/`. The
bundled call is read from disk and nothing is uploaded.

## With your Twilio account

```bash
export TWILIO_ACCOUNT_SID=your-account-sid
export TWILIO_AUTH_TOKEN=your-auth-token
hotato scan --from twilio --limit 10        # into hotato-output/twilio-calls/
hotato check hotato-output/twilio-calls/twilio__RECORDING_SID.wav
```

A single recording by id:

```bash
hotato scan --from twilio --call-id RECORDING_SID
```

Scoring is offline once the recording is on disk. The only network call is the
direct download of the recording from Twilio to your machine.

Gate CI on what you pinned:

```bash
hotato prove --contracts contracts
```

See [`docs/CI.md`](../../docs/CI.md) for the workflow file.
