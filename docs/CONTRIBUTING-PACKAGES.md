# Adding a command package

This page is for contributors who add a whole command to hotato (for example
simulated callers, judges or a production monitor). It covers the four seams a
package plugs into without editing `cli.py`: registering the command, declaring
its optional dependencies, keeping results in the shared local store, and
calling a local language model.

Rules that hold for every package:

- The core stays standard-library only. Anything heavier goes behind an extra.
- Models run locally (Ollama or llama.cpp). No paid per-call API on any path a user runs.
- A package owns its own files; `cli.py`, `retire.py` and `store.py` do not change for it.

## 1. Register a command

Drop one module into `src/hotato/commands/`. It defines `COMMAND` (or a list
`COMMANDS`):

```python
# src/hotato/commands/greet.py
from hotato.commands import Command


def configure(parser):
    parser.add_argument("who")
    parser.add_argument("--format", choices=("text", "json"), default="text")


def run(args) -> int:
    from hotato import mymodule  # heavy imports here, never at the module top
    print(mymodule.greet(args.who))
    return 0  # 0 pass, 1 fail/regression, 2 refuse


COMMAND = Command(
    name="greet",
    help="one line for hotato --help",
    configure=configure,
    run=run,
    extra="sim",              # the pip extra this command needs, if any
    requires=("kokoro",),     # modules that extra provides; missing = exit 2 with the install line
    exit_codes=((0, "pass"), (1, "a check failed"), (2, "refused")),  # shown in --help and describe
    examples=("hotato greet ana",),  # runnable lines; tests parse each one
)
```

That is all: `hotato greet ana` runs, `hotato --help` lists it, and
`hotato describe` includes it. What the seam does for you:

- Raise `ValueError` or `OSError` for bad input: the CLI prints one error line
  (or the JSON error object under `--format json`) and exits 2.
- A missing `requires` module exits 2 with `pip install 'hotato[EXTRA]'`.
- `listed=False` registers a command without listing it in `--help`; `describe`
  then reports it as `hidden`, otherwise `public`.
- `--help` ends with the `exit_codes` line; `describe` carries the same codes.
- Sub-subcommands may use `set_defaults(func=...)`: the `requires` check still
  runs first, then that function runs instead of `run`.
- If the name has a row in `src/hotato/retire.py` (`REMOVED`), the registered
  command replaces that row: the removal line stops printing and the command
  runs. `retire.REEXPOSED` lists the names the parity plan brings back.
- A name `cli.py` already uses is refused (`hotato.commands.builtin_names()`).

Then add an example for `hotato NAME` to `docs/cli-examples.json`, run
`make gen` and commit `docs/CLI.md` and `llms-full.txt` (CI's gen-check fails
otherwise). `docs/RETIRED.md` does not change: it lists the static table minus
`retire.REEXPOSED`. Document your command on your own page
(`docs/<YOUR-PACKAGE>.md`). After a merge, regenerate rather than hand-merge
these files: `make gen`.

Keep the module top to standard-library imports and `hotato.commands`: every
module here is imported when `hotato --help` runs.
`tests/test_commands_seam.py` checks this.

A separate Python package can register the same way through an entry point:

```toml
[project.entry-points."hotato.commands"]
greet = "my_package.greet_command"
```

A third-party plugin that fails to import, reuses a built-in name or whose
`configure` raises is skipped with one stderr line; the other commands run.

## 2. Declare the extra

Each package has an extra in `pyproject.toml` under
`[project.optional-dependencies]`: `sim`, `judge`, `redact`, `monitor`, `ui`,
`sso`, `cloud`, `scenarios`, `load`, `redteam`, `improve`, `integrations`. Add
your dependencies to your own extra with a lower bound and a comment naming
each licence. An empty extra means the package needs only the standard library.

hotato supports Python 3.9 to 3.13. When a dependency does not publish for part
of that range, give it an environment marker instead of letting the install
fail, for example `'kokoro>=0.9; python_version >= "3.10" and python_version < "3.13"'`.
On the other Pythons the extra installs without it, and your command's
`requires` makes the command exit 2 with the install line. Add the new extra's
requirements to `all` too: `tests/test_extras.py` checks that `all` is the
union of every extra except `dev` and the two diarization alternatives.

## 3. Keep results in the store

`hotato.store` is one SQLite file shared by the CLI, the console and the
monitor: `$HOTATO_STORE`, else `~/.hotato/hotato.db` (`$HOTATO_HOME` moves it).

```python
from hotato import store

with store.open_store() as db:
    call = db.add_call(platform="vapi", external_id="call_123", audio_path="call.wav")
    run = db.start_run("greet")
    res = db.add_result(run, call, envelope, kind="greet", ok=True)  # the --format json output
    db.add_verdict(res, "talk_over", passed=False, value=1.4, threshold=0.6, unit="s")
    db.add_judgment(rubric="task", model="qwen2.5:7b", call_id=call, score=0.8, passed=True)
    db.add_alert("talk_over_rate", "talk-over on 12% of calls", severity="critical")
    db.finish_run(run)
```

Tables: `calls`, `runs`, `results`, `verdicts` (deterministic checks),
`judgments` (model scores, always with the model name), `alerts`. Each has a
`meta` JSON column for your own fields. Read back with `calls()`, `runs()`,
`results()`, `verdicts()`, `judgments()`, `alerts(open_only=True)`.

Need your own tables? Register append-only migrations under your namespace,
prefixing table names with it:

```python
store.register_migrations("sim", [
    "CREATE TABLE sim_personas (id INTEGER PRIMARY KEY, name TEXT);",
])
```

Never edit a step that has shipped; add a new one.

## 4. Call a local model

`hotato.llm` talks to any OpenAI-compatible local server.

```python
from hotato import llm

text = llm.complete("Summarise this call: ...", system="Answer in one line.")
data = llm.client().chat_json([{"role": "user", "content": "Return {\"passed\": true}"}])
```

Configuration: `HOTATO_LLM_URL` (for example `http://127.0.0.1:11434/v1` for
Ollama, `http://127.0.0.1:8080/v1` for llama.cpp), `HOTATO_LLM_MODEL`,
`HOTATO_LLM_TIMEOUT` (seconds, default 120), or the same keys in
`~/.hotato/llm.json`. With no URL set, those two local ports are tried in turn.
Endpoints off the local network are refused unless `HOTATO_LLM_ALLOW_REMOTE=1`
(for a server the user runs elsewhere).

When nothing answers, `llm.LLMUnavailable` says how to start a server and the
CLI exits 2. Keep model-judged results labelled as such and apart from the
timing verdicts. Tests use a local fake server (`tests/test_llm.py`), never a
real model.
