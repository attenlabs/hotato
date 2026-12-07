# hotato ui: the viewer and the console on your laptop

`hotato ui` has two parts. `hotato ui --demo`, `--watch`, `--dir` and `hotato ui import`
run the hotato console on your own machine: calls, the turn
timeline with incident markers, tests, alerts and settings, on a SQLite file.
No Docker, no account, no environment variables.

```bash
pip install 'hotato[cloud]'
hotato ui --demo
```

The browser opens already signed in, on the demo workspace: calls with their
timelines, failing calls to pin, test runs and alerts. Open a failing call,
press **Add to test set**, then **Run test set**: the pinned failure becomes a
CI contract. Stop it with Ctrl-C; the next `hotato ui` picks up where you left
off.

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
- a `hotato.monitorevent.v1` document, the file `hotato monitor` writes per
  call and `hotato cloud push` sends.

Each report is one call, keyed by its report id (`apx-` plus the start of the
recording's sha256). Running `hotato check` on the same recording again updates
that call; it never adds a second one.

The call page shows the recording and its two-track timeline when the
recording can be found: at the envelope's `source_path`, or beside the
envelope (in its folder or the folder above). A `hotato monitor` event gets the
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
them with "Switch project". Running `--demo` again refreshes the demo data in
place.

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


## The plain viewer: hotato ui

`hotato ui` opens a viewer on your own machine over what hotato has already
written. It opens on **Your results**: the calls, incidents and pinned
contracts that `hotato check`, `hotato scan` and `hotato pin` wrote in the
folder you start it from (`hotato-output/` and `contracts/`; `--results DIR`
for another folder), each call linked to its report. Its other pages hold
production calls, suite health, failure clusters, failure records, review
labels, alerts and trends. It uses the Python standard library only, so there
is nothing to install, no account and no database server.

```bash
hotato ui
```

The command prints a sign-in link that carries a bearer token. Open it in the
browser (the browser opens by itself when stdout is a terminal). Stop the
server with Ctrl-C.

```text
  hotato workspace  ·  'default'  ·  self-hosted
  Open this in your browser:
    http://127.0.0.1:8321/local?token=...
  listening: http://127.0.0.1:8321
  stop:      press Ctrl-C
```

## What it shows

| Page | What it holds |
|---|---|
| `/local` | Your results: what check, scan and pin wrote in this folder |
| `/calls` | production calls and their findings (with `--production-db`) |
| `/health` | suite health; with `--production-db`, project manifests and alerts from a production database |
| `/clusters` | failure clusters |
| `/records` | failure records |
| `/review` | review labels |
| `/alerts` | alerts, including a monitor store's alert transitions |
| `/monitor` | per-day trends and drift from a monitor store |
| `/trends`, `/scenarios` | trends and scenarios |

Every view reads with SELECTs. Two routes write: pin-to-contract (`POST /calls/<id>/pin`) and review
labels (`POST /review/<id>/label`). Both are CSRF-fenced and audited.

## Viewer access and network

The server binds `127.0.0.1` and nothing leaves the machine: no telemetry and
no external calls. A bearer token is generated on first start and stored with
file mode 0600; every request is authenticated and written to an append-only
audit log.

`--host ADDR` binds another address (for example `--host 0.0.0.0` to reach the
viewer from another device on your network). A non-loopback host exposes the
workspace to your network and prints a warning.

## Production data

```bash
hotato ui --production-db prod.sqlite3 --score-production
```

`--production-db` opens a separate production SQLite database read-only,
without payload access, and shows its project manifests and alerts under
`/health`. `--score-production` runs the score-on-arrival worker next to the
server: completed sessions are scored one at a time with the deterministic
scorer and recorded as SCORED, NOT_SCORABLE (with the reason) or ERROR in a
`console.sqlite3` sidecar beside the evidence database. The sidecar is derived
data: `--rebuild-scores` regenerates it from the evidence database and exits,
and the same evidence always rebuilds to identical content.

`hotato monitor` writes a monitor store. `--monitor-store DIR` (the directory
`monitor run --store` writes to) adds its per-day trends and drift to
`/monitor` and its alert transitions to `/alerts`.

## Viewer options

| Flag | Default | |
|---|---|---|
| `--port` | `8321` | listen port |
| `--host` | `127.0.0.1` | bind address; a non-loopback address prints a warning |
| `--token` / `--token-file` | stored token | bearer token (else the stored one, else a generated one) |
| `--no-open` | off | print the sign-in link without opening a browser |
| `--registry PATH` | `~/.hotato/fleet` | registry home directory |
| `--workspace ID` | `default` | workspace id to serve |
| `--production-db PATH` | none | production SQLite database, opened read-only |
| `--score-production` | off | with `--production-db`: score completed sessions as they arrive |
| `--rebuild-scores` | off | with `--production-db`: rebuild the sidecar, then exit |
| `--monitor-store DIR` | none | also show a `hotato monitor` store |

The browser does not open when stdout is not a terminal, in CI, or when
`HOTATO_NO_BROWSER` is set.

Exit codes: 0 the server ran and shut down cleanly, 2 usage error (an unusable
registry, token, production database or monitor store, or the port was
unavailable).

## Next

A failing call in the viewer is pinned as a check and gated in CI the same way
as one from the command line: `hotato pin` saves it, `hotato prove --contracts
contracts/` is the gate ([CONTRACTS.md](CONTRACTS.md)).

## From laptop to team

The local console is the same application as the team console in
[CLOUD-API.md](CLOUD-API.md). When a team needs shared accounts, Postgres and a public
address, self-host it with [SELF-HOST.md](SELF-HOST.md) and send the same
reports with `hotato cloud push`.
