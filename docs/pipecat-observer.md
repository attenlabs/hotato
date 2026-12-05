# Pipecat: a turn-taking report for every bot session

This page shows how to add hotato's observer to a Pipecat pipeline. An
observer sees the frames the pipeline moves without being a processor in it,
so the pipeline does not change. When the pipeline ends, the observer scores
the session for talk-over, cut-offs and dead air and writes hotato's
turn-taking report next to an event log. It runs offline, in your bot
process, with no hotato service.

For a pass/fail assertion around a Pipecat Evals run, use the one line in
[integrations-pipecat-livekit.md](integrations-pipecat-livekit.md) instead.

```bash
pip install 'hotato[pipecat]'
```

## Attach it

```python
from hotato.integrations.pipecat_observer import HotatoObserver

worker = PipelineWorker(pipeline, observers=[HotatoObserver(out_dir="hotato-output")])
await runner.run(worker)
```

On Pipecat releases before 1.3 the worker is `PipelineTask`; the
`observers=[...]` argument is the same.

## What you get

When the output transport passes on the `EndFrame` or `CancelFrame` (or the
observer is cleaned up at shutdown), it writes, under
`hotato-output/<label>/` (the label defaults to `pipecat-<UTC start time>`):

| File | What it holds |
| --- | --- |
| `session.wav` | two channels on one timeline: what the user sent (channel 0) and what the bot played (channel 1); `hotato autopsy` opens it |
| `turn-taking.json` | the turn-taking report: `talk_over`, `barge_in`, `dead_air` and `response_latency`, each measured and checked against its limit, plus every incident with its time |
| `events.jsonl` | user and bot speaking starts and stops, interruptions, function calls and errors, each with `t_sec` on the recording's timeline |
| `summary.txt` | the PASS/FAIL summary, also logged on the `hotato.pipecat` logger |

Read the result in code as `observer.report` after the run, or with
`await observer.finish()`. `on_report=callback` (sync or async) receives
`(report, run_dir)` after the files are written. Limits are keywords, as in
[integrations-pipecat-livekit.md](integrations-pipecat-livekit.md#the-four-checks):
`HotatoObserver(max_dead_air_sec=4.0)`.

## How the two sides are recorded

- User: each `InputAudioRawFrame` when it first enters the pipeline, from
  the input transport.
- Bot: each `OutputAudioRawFrame` the output transport passes on. It does that
  only after writing the chunk to the transport, so this is the audio that
  went out, not the TTS service's faster-than-real-time output.
- Each chunk is placed at its push time on the pipeline clock. A chunk within
  0.2 s of the end of the previous one is appended to it; a later chunk starts
  a new run after silence. Times are accurate to about one audio chunk.
- Both sides are mixed to mono and resampled to 16 kHz (`sample_rate=`).

## Alert on every production session

Each finished session folder is a call for `hotato monitor`: point it at the
`out_dir` and the same rules and channels as for Vapi and Retell calls apply
(Slack, PagerDuty, Microsoft Teams, email, a webhook):

```bash
hotato monitor run --stack pipecat --sessions hotato-output --every 30s --rules rules.json
```

Set `label=` to your agent's name to give rule windows and PagerDuty keys a
per-agent `agent_id`. Details: [MONITOR.md](MONITOR.md#livekit-and-pipecat-sessions).

## Content stays out by default

The event log holds frame types, times, function names and call ids.
Transcription and TTS text are recorded only with `include_content=True`;
function-call arguments never are.

A scoring failure, such as no bot audio reaching the observer, is logged and
kept on `observer.error`. It never breaks the pipeline. A direct `finish()`
raises it.

Run end to end on a real Pipecat pipeline (real input and output transports,
`PipelineTask`, audio at real time) with pipecat-ai 1.18.0 (the failure this
fixed was also seen on 1.17.0); the test is `tests/test_pipecat_observer_real_pipeline.py`. Frames and processors are recognised by
class name, and Pipecat is imported only when `HotatoObserver` is first
called, so `import hotato` and this module work without it.
