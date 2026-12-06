# hotato ui: the local viewer

`hotato ui` opens a viewer on your own machine over what hotato has already
written: calls, suite health, failure clusters, failure records, review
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
    http://127.0.0.1:8321/?token=...
  listening: http://127.0.0.1:8321
  stop:      press Ctrl-C
```

## What it shows

| Page | What it holds |
|---|---|
| `/calls` | calls and their findings |
| `/health` | suite health; with `--production-db`, project manifests and alerts from a production database |
| `/clusters` | failure clusters |
| `/records` | failure records |
| `/review` | review labels |
| `/alerts` | alerts, including a monitor store's alert transitions |
| `/monitor` | per-day trends and drift from a monitor store |
| `/trends`, `/scenarios` | trends and scenarios |

Every view reads with SELECTs. Two routes write: pin-to-contract (`POST /calls/<id>/pin`) and review
labels (`POST /review/<id>/label`). Both are CSRF-fenced and audited.

## Access and network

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

## Options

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
