<!-- DRAFT for the LiveKit Agents docs (testing guide). Not submitted. -->

## Measuring turn-taking in an audio test

`session.run(user_input=...)` and `result.expect` test what the agent says
and which tools it calls. To check how the agent takes turns (talking over
the user, not yielding when the user cuts in, long silences), measure the
session's audio. An `AgentSession` started with audio inside a job context,
with audio recording on, already records the session as a two-channel file:
the user's input on channel 0 and the agent's played audio on channel 1.

[hotato](https://github.com/attenlabs/hotato) (MIT) reads that recording
with one line at the end of a test:

```python
from livekit.agents.testing import fake_job_context
from hotato.integrations.livekit import RECORD_AUDIO_ONLY, assert_turn_taking

with fake_job_context(room=room):
    await session.start(agent=MyAgent(), room=room, record=RECORD_AUDIO_ONLY)
    ...
    await assert_turn_taking(session, max_dead_air_sec=4.0)
```

It closes the session if it is still recording, decodes the recording, and
raises `AssertionError` with the measured overlap and silence durations when
a check fails. A text-only test has no audio, so this applies to tests that
run the session with audio.

### Suggested change in LiveKit itself (for discussion)

The recording's path is reachable today only through the job's
`session_directory` (`audio.ogg`) or the session's private recorder. A public
`AgentSession.recording_path` (set once the recorder has closed) would give
test tooling a supported way to find the file.
