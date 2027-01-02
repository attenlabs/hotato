# hotato with Retell

Score a Retell call for turn-taking timing: did the agent stop when the caller
took the floor, and how many seconds both talked at once. The first run uses the
call bundled in the hotato install, so it needs no Retell account and no key.

## Try it offline

```bash
hotato connect --setup retell
hotato check --demo
hotato pin apx-6b6440627a76
```

1. `setup` prints the Retell recording scaffold: how to keep caller and agent on
   separate channels, plus the command that scores the result.
2. `check --demo` analyzes the bundled two-channel call and writes a
   self-contained HTML report under `hotato-output/`. It lists the barge-in
   incident with its timestamp and measured overlap.
3. `pin` turns that incident into a portable check you can commit.

Run these from an empty working directory: step 2 writes `hotato-output/`. The
bundled call is read from disk and nothing is uploaded.

## With your Retell account

Pull a call by its id:

```bash
export RETELL_API_KEY=your-api-key
hotato scan --from retell --call-id CALL_ID   # into hotato-output/retell-calls/
hotato check hotato-output/retell-calls/retell__CALL_ID.wav
```

Scoring is offline once the recording is on disk. The only network call is the
direct download of the recording from Retell to your machine.

Gate CI on what you pinned:

```bash
hotato prove --contracts contracts
```

This re-scores the recording you pinned. On a hosted Retell assistant, `prove`
does not call your live assistant, so CI stays red until a new recording is
scored: make the change in Retell, place the call again, pull the new recording
(`hotato scan --from retell --call-id NEW_CALL_ID`), and pin it as a new contract
with the same limits ([`docs/RECAPTURE.md`](../../docs/RECAPTURE.md)).
Automatic replay needs an agent that CI can run: LiveKit, Pipecat or a local
process (`--replay-agent`, [`docs/REPLAY.md`](../../docs/REPLAY.md)).

See [`docs/CI.md`](../../docs/CI.md) for the workflow file.
