# hotato ui: the console on your laptop

`hotato ui` runs the hotato console on your own machine: the calls list, a page
per call with the recording and transcript, trends, the review queue,
workspaces and roles, redaction and the audit log, on a SQLite file.
No Docker, no account, no environment variables.

```bash
pip install 'hotato[ui]'
hotato ui --demo
```

The browser opens already signed in, on the demo workspace: calls with their
timelines, failing calls to pin, test runs and alerts. Open a failing call,
press **Add to test set**, then **Run test set**: the pinned failure becomes a
CI contract. Stop it with Ctrl-C; the next `hotato ui` picks up where you left
off, and so does `hotato ui --demo`. For a new set of demo calls, start with an
empty folder: `hotato ui --demo --dir demo2`.

Plain `hotato ui` starts with your own empty project. Its first call is one
command away: in the folder where `hotato ui` runs, `hotato check --demo`
writes a scored report to `hotato-output/`, which the console watches. Port
8765 taken? `hotato ui --demo --port 8766`.

## What the first run creates

Everything lives in one workspace directory (default `~/.hotato/console`,
change it with `--dir`; created readable by your user only on Linux and macOS):

| File | What it holds |
|---|---|
| `console.sqlite3` | the console database |
| `secret` | a random key (file mode 0600 on Linux and macOS) that encrypts stored provider keys and signs forms |
| `artifacts/` | recordings the console plays, including the ones attached to imported calls |

It also creates one local owner with an organisation ("Local workspace") and a
first project. The owner has no password. Each start mints a new sign-in token
and prints a link that carries it:

```text
  hotato ui  ·  /home/you/.hotato/console
  sign in:  http://127.0.0.1:8765/local/login?token=...
  watching: /home/you/project/hotato-output
  first run: the workspace is empty. Run `hotato check --demo` in /home/you/project for one scored call, or restart with `hotato ui --demo` for the demo workspace.
  stop:     press Ctrl-C
```

The `first run` line shows on the first start without `--demo` only. The
browser is pointed at that link (skipped with `--no-open`, when stdout is
not a terminal, in CI, or when `HOTATO_NO_BROWSER` is set). Opening the link
signs the browser in for 14 days. Signing out, or a new browser, needs the link
again; `hotato ui` prints a fresh one on every start.

## Your reports become calls

Every report under the watched folders appears on the Calls page within a few
seconds of being written. `./hotato-output` (where `hotato check` writes) is always watched; add more with `--watch`, as many
times as you need:

```bash
hotato check ./call.wav          # writes hotato-output/autopsy-<id>.json
hotato ui --watch ./monitor-store/events
```

Two kinds of file are imported, and every other JSON file is passed over:

- the `hotato check` envelope (`autopsy-<id>.json`);
- a `hotato.monitorevent.v1` document, the file the production monitor writes per
  call and `hotato cloud push` sends.

Each report is one call, keyed by its report id (`apx-` plus the start of the
recording's sha256). Running `hotato check` on the same recording again updates
that call; it never adds a second one.

The call page shows the recording and its two-track timeline when the
recording can be found: at the envelope's `source_path`, or beside the
envelope (in its folder or the folder above). A production-monitor event gets the
same through the envelope beside its `report_path` in the monitor store, so a
monitored LiveKit, Pipecat, Vapi or Retell call shows its recording; the
Calls and Agents pages name the platform (LiveKit, Pipecat, Vapi, Retell).
Watch the store's `events` folder, not the whole store: the envelopes under
`autopsy/` would otherwise import a second time as local calls. A file is attached only when its
bytes hash to the report id, so a different recording under the same name is
never shown against the wrong report.

To import once without running the server:

```bash
hotato ui import ./hotato-output
hotato ui import ./old-reports/autopsy-0123456789ab.json
```

Exit codes: 0 every report is in the console, 1 at least one report was
rejected (the reason is printed), 2 the path does not exist or holds no report.

How a report becomes a call: the envelope is mapped to a monitor event by the
same functions the scheduled monitor uses, then validated and stored by the
same code that takes `hotato cloud push` uploads. The console measures nothing
new: incidents, severities and the stability score are the ones in the report.

## The demo workspace

```bash
hotato ui --demo
```

fills a second organisation, "Demo workspace", with the hosted demo's content:
two projects on two stacks, production calls from the bundled recordings with
their alerts, and three finished test runs. The browser lands on its first
project. Your own workspace and its calls are left as they are; switch between
them with "Switch project". Running `--demo` again opens the demo workspace as
you left it.

## Console network

The console binds `127.0.0.1` and answers only requests addressed to this
machine (`127.0.0.1`, `localhost`, `::1`). A request with any other Host header
is refused with HTTP 403, so a web page on another site cannot reach the
console by pointing its own domain name at your machine.

`--host ADDR` binds another address (for example `--host 0.0.0.0` to reach the
console from another device on your network). It prints a warning, accepts
any Host header, and still needs the sign-in link: anyone you give the link to
can open the console while it runs.

## Console options

| Flag | Default | |
|---|---|---|
| `--port` | `8765` | listen port |
| `--dir` | `~/.hotato/console` | workspace directory |
| `--host` | `127.0.0.1` | bind address; any other address prints a warning |
| `--no-open` | off | print the sign-in link without opening a browser |
| `--demo` | off | fill the demo workspace |
| `--watch PATH` | `./hotato-output` | another folder to import reports from (repeatable) |

Paths go through Python's `pathlib`, and the folder watcher polls (no
filesystem-event API), so `hotato ui` behaves the same on Linux, macOS and
Windows.

## Calls from the results store

`hotato check`, `simulate`, the judges and the monitor keep their results in one
local SQLite file (`~/.hotato/hotato.db`, or `$HOTATO_STORE`). `hotato ui` copies
every call in it into the console at start and again whenever the file changes,
so a call scored on the command line shows up on the calls list with its audio,
timeline and failed checks. One console call per store call; a repeat updates it
in place.

```bash
hotato ui sync-store       # copy once, without the server
hotato ui --no-store       # do not read the results store
```

## A team server

The same app runs for a team on a shared database (Postgres): see
[SELF-HOST.md](SELF-HOST.md) and `hotato cloud serve`. It needs `pip install 'hotato[cloud]'`.
