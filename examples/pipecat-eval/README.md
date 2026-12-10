# hotato with Pipecat

Score a Pipecat bot for turn-taking timing: did the bot stop when the caller took
the floor, and how many seconds both talked at once. The first run uses the call
bundled in the hotato install, so it needs no running bot and no key.

## Try it offline

```bash
hotato connect --setup pipecat
hotato check --demo
hotato pin apx-6b6440627a76
```

1. `setup` prints the Pipecat recording scaffold: how to record caller and bot on
   separate channels, plus the command that scores the result.
2. `check --demo` analyzes the bundled two-channel call and writes a
   self-contained HTML report under `hotato-output/`. It lists the barge-in
   incident with its timestamp and measured overlap.
3. `pin` turns that incident into a portable check you can commit.

Run these from an empty working directory: step 2 writes `hotato-output/`. The
bundled call is read from disk and nothing is uploaded.

## With your bot

Run your bot, then add the turn-taking check to a Pipecat Evals scenario with
`test_turn_taking.py` in this directory. It writes a two-channel copy of the
recorded session and fails the test on talk-over, an un-yielded barge-in, or dead
air:

```bash
pip install 'hotato[pipecat]' pytest pytest-asyncio
export BOT_URL=ws://localhost:7860/ws
pytest examples/pipecat-eval -q
```

Score a recording from a running bot directly:

```bash
hotato check recorded-session.wav
```

Gate CI on what you pinned:

```bash
hotato prove --contracts contracts
```

See [`docs/integrations-pipecat-livekit.md`](../../docs/integrations-pipecat-livekit.md)
and [`docs/CI.md`](../../docs/CI.md).
