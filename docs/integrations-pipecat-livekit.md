# Pipecat and LiveKit: turn-taking checks in the tests you already have

This page shows how to add hotato's turn-taking checks to an existing Pipecat
eval or LiveKit Agents test with one line. Pipecat Evals and LiveKit's pytest
helpers check what an agent says and which tools it calls. They do not
measure, from the call audio, whether the agent talked over the caller, kept
talking when the caller cut in, or left the caller waiting in silence. hotato
measures those four things from a two-channel recording (caller on channel 0,
agent on channel 1) and fails the test when one goes past its limit.

Install the extra for your framework. hotato imports the framework only when
you call one of these functions, so `import hotato` stays dependency-free.

```bash
pip install 'hotato[pipecat]'    # or
pip install 'hotato[livekit]'
```

## The four checks

| Check | What fails it | Default limit |
| --- | --- | --- |
| `talk_over` | the agent started speaking while the caller was still talking (it cut the caller off) for longer than the limit | 0.815 s of overlap |
| `barge_in` | the caller came in while the agent was talking, and the agent kept going past the limit without going quiet | 0.815 s of overlap |
| `dead_air` | a silence on both channels that the caller sat through, at or over the limit | 5.0 s |
| `response_latency` | the longest gap from the end of a caller turn to the agent's next onset, over the limit | off (reported, not gated) |

The defaults are the bars `hotato check` grades CRITICAL against, so a test
that passes here shows no CRITICAL incident in `hotato check` on the same
recording, except an unanswered last caller turn (below), which autopsy grades
CRITICAL from 5 s. Pass a number to tighten or loosen a limit, `None` to report a
check without gating on it, and `max_response_latency_sec=` to gate latency.
Numeric limits must be finite and non-negative.

A silence that runs to the very end of the recording (the caller's last turn
got no answer before the recording stopped) is reported in
`report.unbounded_gaps`, not failed: its length is set by when the recording
stopped.

A failed check raises `AssertionError` with the measured numbers and the
`hotato check` command that opens the same recording as an HTML report:

```
hotato turn-taking: 2 check(s) failed in greeting-and-question (run.hotato.wav, 20.00s)
  talk_over: 1.810s over the 0.815s limit at 1.19s -- overlap=1.81s  caller kept talking 1.96s
  dead_air: 6.140s over the 4.000s limit at 6.65s -- gap=6.14s  next agent onset 12.79s
  inspect: hotato check run.hotato.wav
```

## Pipecat Evals: one line around the run

Pipecat Evals records an audio-mode run when you pass `record_path=` (or set
`record: true` in a suite), but it mixes the user and the bot into ONE
channel, which cannot say who talked over whom. Wrap the run:

```python
from pipecat.evals.scenario import EvalScenarioFile
from pipecat.evals.session import EvalSession
from hotato.integrations.pipecat import turn_taking

async def test_scenario(tmp_path):
    scenario = EvalScenarioFile.load("scenarios.yaml").scenarios[0]
    session = EvalSession.from_scenario(
        scenario, "ws://localhost:7860/ws", record_path=str(tmp_path / "run.wav"))
    with turn_taking(max_dead_air_sec=4.0):        # the added line
        result = await session.run()
    assert result.passed
```

Inside the block, the eval client's recorder also writes a two-channel copy
next to each recording (`run.wav` -> `run.hotato.wav`). Pipecat's own mono
file is unchanged. Give each session in a block its own
`record_path`; a second one on the same path fails the block. On leaving the block each copy is checked. A block that
recorded nothing fails as well, with the reason (no `record_path`, or a
text-mode scenario), so a misconfigured eval does not pass. So does a block in
which one session should have been recorded and had no audio.

`turn_taking` works as `with` or `async with`. `assert_on_exit=False` only
collects: read `cap.recordings` and call `cap.check()` yourself. Full
example: `examples/pipecat-eval/`.

Scope: this patches the recorder in the process that runs the session, which
is the Python API above. `pipecat eval suite` runs each scenario in its own
process; for a suite, use the bot-side recorder below.

## Pipecat bot pipeline: one processor

When the eval runs in another process, or you test the bot without Pipecat
Evals, record on the bot's side. `recorder()` returns a stock
`AudioBufferProcessor` that keeps the user and bot tracks apart and writes
the stereo WAV when the pipeline ends (`EndFrame` or `CancelFrame`):

```python
from hotato.integrations.pipecat import recorder
from hotato.turn_checks import check_recording

rec = recorder("hotato-output/session.wav")         # the added line
pipeline = Pipeline([transport.input(), stt, llm, tts, transport.output(), rec])
...
check_recording("hotato-output/session.wav", max_dead_air_sec=4.0).assert_ok()
```

An older file at that path is moved to `session.wav.previous` when the recorder
is made, so a run without audio fails instead of being checked on an earlier call.

The recorder reads a session that runs at real time over a transport. Frames
pushed by `pipecat.tests.utils.run_test` arrive faster than real time, so
the timeline they produce is not a call's timeline. Full example:
`examples/pipecat-eval/bot_recorder.py`.

## LiveKit Agents: one line at the end of an audio test

An `AgentSession` that runs with audio inside a job context records the
session as a two-channel Ogg Opus file: the user's input on channel 0 and
the agent's played audio on channel 1. That is hotato's layout, so
`assert_turn_taking` decodes that file and checks it:

```python
from livekit.agents import AgentSession
from livekit.agents.testing import fake_job_context
from hotato.integrations.livekit import RECORD_AUDIO_ONLY, assert_turn_taking

with fake_job_context(room=room):
    session = AgentSession(...)
    await session.start(agent=MyAgent(), room=room, record=RECORD_AUDIO_ONLY)
    ...                                                    # the conversation
    await assert_turn_taking(session, max_dead_air_sec=4.0)    # the added line
```

- Recording has to be on. Left unset, `session.start(record=...)` defers to
  the job's server-side setting, which a fake job leaves off.
  `RECORD_AUDIO_ONLY` is `{"audio": True, "traces": False, "logs": False,
  "transcript": False}`. LiveKit turns on every key it is not given. In a
  hosted LiveKit Cloud job the same options decide what the SDK uploads to
  LiveKit Cloud.
- `assert_turn_taking` closes the session first if it is still recording,
  because LiveKit finishes the file on close. Call it inside the
  `fake_job_context` block: the job's session directory is temporary.
- The decoded WAV is kept under `hotato-output/` (`keep_dir=` to move it), so
  a failure opens with `hotato check`.
- A text-only test (`session.run(user_input=...)` with no room) has no audio.
  `assert_turn_taking` says so and fails rather than passing.
  The session must supply its own recorder output path; a job directory's
  `audio.ogg` alone is not enough. For a known recording, pass the file
  directly to `check_session`.
- Decoding uses PyAV, which `livekit-agents` already installs, and falls back
  to `ffmpeg` on PATH.

`check_session(session_or_path)` returns the report without asserting, and
accepts a file path too. Full example: `examples/livekit-pytest/`. To drive
the caller side from hotato instead of your own participant, see
[`docs/LIVEKIT-CALLER-SESSION.md`](retired/LIVEKIT-CALLER-SESSION.md).

## LiveKit Track Egress: two mono files

When you cannot record the session with `AgentSession` (an agent you do not
control, or a room recorded by the server), capture each participant's audio
on its own track. RoomComposite mixes both parties into one channel and cannot
attribute overlap, so use two audio-only Track egresses, one per party:

```python
from livekit import api

lkapi = api.LiveKitAPI(LIVEKIT_URL, LIVEKIT_API_KEY, LIVEKIT_API_SECRET)

async def egress_track(track_sid, out_name):
    req = api.TrackEgressRequest(
        room_name="my-room",
        track_id=track_sid,                       # the participant's AUDIO track sid
        file=api.DirectFileOutput(
            filepath=out_name,                    # + your s3=/gcp=/azure= storage
        ),
    )
    return await lkapi.egress.start_track_egress(req)

await egress_track(CALLER_AUDIO_TRACK_SID, "caller.ogg")   # the human/customer
await egress_track(AGENT_AUDIO_TRACK_SID,  "agent.ogg")    # your agent
```

Convert to PCM WAV (the scorer reads WAV), join the two mono tracks into one
two-channel WAV (caller on channel 0) and score it:

```bash
ffmpeg -i caller.ogg caller.wav ; ffmpeg -i agent.ogg agent.wav
ffmpeg -i caller.wav -i agent.wav -filter_complex "[0:a][1:a]join=inputs=2:channel_layout=stereo" call.wav
hotato check call.wav --onset 42.18 --expect yield
```

This needs `LIVEKIT_URL` and an API key and secret. The Egress API evolves:
check `TrackEgressRequest` and `DirectFileOutput` against your LiveKit server
version. Egress can also start automatically at room creation.

## Any recording: the pytest fixture

Have a two-channel WAV from somewhere else (LiveKit Track Egress, Twilio dual
channel, a Vapi stereo recording)? The `hotato_turn_taking` fixture is
registered with the pytest plugin:

```python
def test_call(hotato_turn_taking):
    hotato_turn_taking("call.wav", max_dead_air_sec=4.0)
```

From Python without pytest: `hotato.turn_checks.check_recording(path)` or
`check_tracks(caller_pcm16, agent_pcm16, sample_rate)` for two in-memory
tracks. Send any report to Langfuse, Phoenix or LangSmith with
`report.to_otel()` (`docs/OTEL-EXPORT.md`).

## What is measured

The checks run hotato's deterministic whole-call scanner, the same walk
`hotato check` runs, on speech energy over time. They read the timeline the
framework's recorder produced:

- Pipecat Evals' recorder places each side's audio from when it was produced
  or received, and closes up pauses shorter than 0.2 s inside one side's
  audio.
- Pipecat's `AudioBufferProcessor` inserts silence to keep the user and bot
  tracks in step.
- LiveKit's recorder places the user's audio where it arrived and the agent's
  where the output reported it played.

Verified against pipecat-ai 1.19.0 and livekit-agents 1.9.7 (December 2026):
`tests/test_integrations_real_recorders.py` records a clean call and a
talk-over with each framework's own recorder and checks both results. It
needs no server, model or key.
The Pipecat Evals route relies on the eval recorder's internal track
objects. If a later Pipecat changes them, `turn_taking` fails with a message
naming the verified version rather than passing.
