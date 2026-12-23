# A LiveKit Agents audio test with one added line

`test_turn_taking.py` is a pytest for a LiveKit Agents voice agent that ends
with one hotato line:

```python
await assert_turn_taking(session, max_dead_air_sec=4.0)
```

LiveKit records an `AgentSession` that runs with audio as a two-channel file
(caller on channel 0, agent on channel 1); `assert_turn_taking` scores that
file and fails the test on a turn-taking problem. A text-only
`session.run(user_input=...)` test has no audio to measure, so the example
joins a room through LiveKit's `fake_job_context`.

## Try it offline

No LiveKit server or key needed. From an empty working directory:

```bash
hotato connect --setup livekit
hotato check --demo
hotato pin apx-6b6440627a76
```

1. `connect --setup livekit` prints the two lines that record a session and
   write the report, the one-line pytest assertion, and the commands that
   score the result.
2. `check --demo` analyzes the two-channel call bundled in the hotato install
   and writes an HTML report under `hotato-output/`:

   ```
   check --demo: the call bundled in this install
     <site-packages>/hotato/data/demo/failing/audio/fd-01-missed-interruption.example.wav
   hotato check: fd-01-missed-interruption.example.wav  (6.5s, 2 channels, stereo)
     [CRITICAL] Did not stop when interrupted (barge-in)  t=2.00s  overlap=2.48s  agent did not go silent within 3.0s
         the caller took the floor and the agent kept talking over them for 2.48 s without going quiet within 3.0 s
         first setting to check (vapi): lower stopSpeakingPlan.voiceSeconds to 0.1 s if the caller was interrupting, not saying "mm-hm" (listen at 2.00 s); talked over the caller for 2.48 s without stopping; the audio shows that it kept going, not why, so this is the first setting to check
     1 incident: 1 critical, 0 warning
     report: hotato-output/autopsy-apx-6b6440627a76.html
     pin: apx-6b6440627a76  (incidents apx-6b6440627a76#1..#1)
   ```

   The second line is the path of the bundled file in your install.
3. `pin` turns that incident into a check under `contracts/` that
   `hotato prove --contracts contracts` re-runs in CI.

## With your LiveKit agent

```bash
pip install 'hotato[livekit]' pytest pytest-asyncio
export LIVEKIT_URL=... LIVEKIT_API_KEY=... LIVEKIT_API_SECRET=...
pytest examples/livekit-pytest -q
```

Before it runs against your agent, replace `my_agent.MyAgent` and
`build_session_kwargs` with your own, and fill in `drive_the_caller` with
however your tests already publish the caller's audio into the room. Without
`livekit-agents` installed, or without `LIVEKIT_URL` set, the test is skipped
(`1 skipped`) rather than failed.

For a whole repo with the checks already wired in, see
[`../livekit-starter/`](../livekit-starter/); the guide is
[`docs/integrations-pipecat-livekit.md`](../../docs/integrations-pipecat-livekit.md).
