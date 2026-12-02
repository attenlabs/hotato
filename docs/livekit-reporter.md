# LiveKit Agents: a turn-taking report for every session

This page shows how to attach hotato's reporter to a LiveKit Agents
`AgentSession`. When the job shuts down, the reporter scores the session's
own recording for talk-over, cut-offs and dead air, and writes hotato's
turn-taking report next to an event log of the session. It runs offline, in
your worker, with no hotato service.

For a pass/fail assertion inside a pytest audio test, use the one line in
[integrations-pipecat-livekit.md](integrations-pipecat-livekit.md) instead.
The reporter is for live jobs and for any flow where you want the files.

```bash
pip install 'hotato[livekit]'
```

## Attach it

```python
from hotato.integrations.livekit import RECORD_AUDIO_ONLY
from hotato.integrations.livekit_reporter import HotatoReporter

async def entrypoint(ctx: JobContext):
    session = AgentSession(stt=..., llm=..., tts=..., vad=...)
    HotatoReporter(out_dir="hotato-output").attach(session, ctx)
    await session.start(agent=MyAgent(), room=ctx.room, record=RECORD_AUDIO_ONLY)
```

Two lines change: the `attach` call, before `session.start()`, and
`record=RECORD_AUDIO_ONLY`. The reporter reads LiveKit's own two-channel
session recording (the user's input on channel 0, the agent's played-out
audio on channel 1), which LiveKit writes only when recording is on.
`RECORD_AUDIO_ONLY` turns the audio on and the trace, log and transcript
uploads off; `record=True` works too.

## What you get

Per session, under `hotato-output/<label>/` (the label defaults to
`livekit-<UTC start time>`):

| File | What it holds |
| --- | --- |
| `turn-taking.json` | the turn-taking report: `talk_over`, `barge_in`, `dead_air` and `response_latency`, each measured and checked against its limit, plus every incident with its time |
| `events.jsonl` | one line per session event (user and agent state changes, false interruptions, overlapping speech, tool batches, errors, close), each with `t_sec` on the recording's timeline |
| `livekit-<sha>.wav` | the decoded recording; `hotato autopsy` opens it as an HTML report |
| `summary.txt` | the PASS/FAIL summary, also logged on the `hotato.livekit` logger |

The checks and their default limits are the ones in
[integrations-pipecat-livekit.md](integrations-pipecat-livekit.md#the-four-checks).
Pass limits as keywords: `HotatoReporter(max_dead_air_sec=4.0,
max_response_latency_sec=1.5)`.

`t_sec` puts an event and an incident on one clock. A `talk_over` incident at
12.4 s next to an `agent_state_changed` to `speaking` at 12.3 s and no
`user_state_changed` to `listening` before it is the agent starting over the
user.

## Alert on every production session

Each finished session folder is a call for `hotato monitor`: point it at the
`out_dir` and the same rules and channels as for Vapi and Retell calls apply
(Slack, PagerDuty, Microsoft Teams, email, a webhook):

```bash
hotato monitor run --stack livekit --sessions hotato-output --every 30s --rules rules.json
```

Set `label=` to your agent's name to give rule windows and PagerDuty keys a
per-agent `agent_id`. Details: [MONITOR.md](MONITOR.md#livekit-and-pipecat-sessions).

## Content stays out by default

The event log holds states, times, tool names, call ids, error types and the
close reason. Transcripts, conversation items and tool arguments and outputs
are recorded only with `include_content=True`; without it the reporter does
not subscribe to the transcript events.

## Lifecycle

- In a job, `attach(session, ctx)` registers a shutdown callback.
  LiveKit closes the session, and with it the recorder, before it runs
  shutdown callbacks, so the recording is complete when it is read.
  `ctx` can be left out inside a job; the reporter looks it up.
- Without a job context (a test, or your own lifecycle), call
  `report = await reporter.finish()`. It closes the session first when it
  is still recording.
- `finish()` runs once. A second call, or the shutdown callback after a
  manual call, returns the same report, so a session is never scored twice.
- `on_report=callback` (sync or async) receives `(report, run_dir)` after the
  files are written: post the result to your CI, a store or a webhook there.
- At shutdown a failure, such as recording left off, is logged and kept on
  `reporter.error`. It never breaks the job's shutdown. A direct
  `finish()` raises it.
- The event log is bounded (`max_events=10000` by default); a final line
  counts what was dropped.

Verified against livekit-agents 1.9.0. LiveKit is imported only to look up
the job context, so `import hotato` and this module work without it.
