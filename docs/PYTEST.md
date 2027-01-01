# Pytest: the fixture and the gate

Install hotato and the plugin registers itself: standard `pytest11` entry
point, zero `conftest.py`, zero imports. It adds two fixtures and one
opt-in session gate, both scoring with the CLI's engine and returning the
same envelope every hotato surface emits.

```bash
# install into the same environment that runs pytest
pip install hotato
```

## The `hotato_score` fixture

Score a recording or a suite inside any test and assert on the envelope --
the same inputs the CLI takes:

```python
from hotato.core import process_exit_code

def test_call_yields(hotato_score):
    env = hotato_score(stereo="call.wav", expect="yield")
    assert process_exit_code(env) == 0
    assert all(e["verdict"]["passed"] for e in env["events"])

def test_split_channels(hotato_score):
    env = hotato_score(caller="caller.wav", agent="agent.wav", expect="yield")
    assert env["events"][0]["verdict"]["passed"]

def test_selftest_battery(hotato_score):
    env = hotato_score(suite="barge-in")
    assert process_exit_code(env) == 0
```

The envelope is the [standard machine shape](API.md#the-envelope)
(`schema_version` "1", or "2" for runs containing unmeasured placeholders): per
event, a `verdict` (`passed`, `did_yield`, `seconds_to_yield`,
`talk_over_sec`), a `signals` bus, a `fix` on every failure, and `limits`.
Check `event.get("scorable", True)` before interpreting a verdict.
For a complete pass assert `process_exit_code(env) == 0`, not
`env["exit_code"]`: that field is also 1 for a failure only 2.7 counted, and
can be 0 for a recording that could not be judged.

## The `hotato_turn_taking` fixture

Assert the turn-taking checks (talk-over, an un-yielded barge-in, dead air,
and optionally response latency) on any two-channel recording, caller on
channel 0 and agent on channel 1:

```python
def test_no_dead_air(hotato_turn_taking):
    report = hotato_turn_taking("session.wav", max_dead_air_sec=4.0)
    assert report.metrics["turns"] >= 2
```

It fails the test with the measured numbers when a check goes past its
limit. For a Pipecat eval or a LiveKit AgentSession test, which capture the
recording for you in one line, see `docs/integrations-pipecat-livekit.md`.

## The `--hotato-suite` session gate

Opt in and the battery runs after your tests, printing a summary and
failing the whole session (exit 1) on a regression:

```bash
pytest --hotato-suite                    # default suite: barge-in
```

An empty name (`--hotato-suite=`) or an empty folder for the suite is an error. The two directory flags do nothing
without `--hotato-suite`; pytest's header says so. `--collect-only` lists tests
without running the battery.

The bundled battery self-tests the harness. Point the same flag at your own
labelled scenario and audio directories to gate on your own agent:

```bash
pytest --hotato-suite \
  --hotato-suite-scenarios corpus/suites/gold/scenarios \
  --hotato-suite-audio corpus/suites/gold/audio
```

Any directory in the same scenario shape works, including your own
labelled calls -- [`docs/SUBMITTING.md`](SUBMITTING.md) covers building fixtures from your own recordings.

## Two ready-made gates

- This flag rides on a test run you already have: turn-taking checks run
  with every `pytest` invocation, locally and in CI.
- The GitHub workflow (`docs/CI.md`) is the other ready-made gate -- it
  scores every pull request and posts a sticky results comment. Use either,
  or both.
- The plugin runs offline with deterministic, self-contained fixtures, so
  results stay stable run to run.
