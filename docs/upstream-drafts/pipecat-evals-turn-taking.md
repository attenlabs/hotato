<!-- DRAFT for the Pipecat docs (Evals guide). Not submitted. -->

## Measuring turn-taking from a recorded eval

Pipecat Evals checks what your bot says and does. To also check how it takes
turns (whether it talks over the user, keeps talking when the user cuts in,
or leaves long silences), measure the eval's recording. You need the user
and the bot on separate channels; a mono mix cannot tell who talked over
whom.

[hotato](https://github.com/attenlabs/hotato) (MIT) does this with one line
around an existing eval run:

```python
from hotato.integrations.pipecat import turn_taking

session = EvalSession.from_scenario(scenario, bot_url, record_path="run.wav")
with turn_taking(max_dead_air_sec=4.0):
    result = await session.run()
```

It writes a two-channel copy of the recording (`run.hotato.wav`, user on the
left channel, bot on the right), checks it, and raises `AssertionError` with
the measured overlap and silence durations when a check fails. For
`pipecat eval suite`, which runs each scenario in its own process, add its
`recorder()` processor after `transport.output()` in the bot pipeline
instead.

### Suggested change in Pipecat itself (for discussion)

`EvalClientRecorder.write` mixes both sides to mono. An option to keep them
as two channels (for example `record_channels: 2` in the suite settings, or
`EvalSessionParams(record_stereo=True)`) would let any turn-taking analysis
read the recording directly, without patching the recorder class. Pipecat's
`AudioBufferProcessor(num_channels=2)` already uses the same layout (user
left, bot right).
