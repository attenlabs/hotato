# Python and TypeScript SDKs

Use hotato from code instead of the command line. Both return the data of one command's `--format json`, under the same field names; the table says which command.

## Python: `hotato.sdk`

No subprocess is spawned; each function calls the code behind the matching command and returns a frozen dataclass.

```python
from hotato.sdk import run_suite, verify_contracts

result = run_suite()  # the bundled labelled battery
print(result.passed, result.failed)
for event in result.events:
    print(event.event_id, event.passed, event.seconds_to_yield)

report = verify_contracts("contracts/")
```

| Function | Same data as |
| --- | --- |
| `run_suite`, `run_single` | scoring a battery or one recording |
| `verify_contracts` | `hotato contract verify DIR` (`count`, `results`, `summary`, ...). Not the proof of `hotato prove --contracts`, which has `lanes` and `overall`. |
| `replay` | replaying contracts against a live agent (`docs/REPLAY.md`) |
| `investigate` | the investigate report |
| `transcribe` | cached transcription (needs the `transcribe` extra) |

An event that cannot be scored passes through with its own reason; bad input raises `ValueError` or a subclass, a missing optional extra raises `BackendUnavailable`.

## TypeScript: `@hotato/sdk`

Source and tests live in `sdk/typescript`. It starts the `hotato` command and types its JSON: `runSuite` and `verifyContracts`. No runtime dependencies; Node 18.17 or newer.

```bash
cd sdk/typescript
npm ci
HOTATO_BIN=/path/to/hotato npm test
```

It is not on npm. [`sdk/typescript/README.md`](../sdk/typescript/README.md) shows how to install it in a project from a checkout.
