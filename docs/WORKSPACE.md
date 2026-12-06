# The team workspace: `hotato ui` and `hotato ui --score-production`

A self-hosted, local web app for a team's voice-agent conversation QA:
the live call feed (with pin-to-contract on every scored moment), suite
health, failure clusters, failure records, release readiness, plus the
scenario-matrix and conversation-inspector drill-ins.
Stdlib-only (`http.server` + `sqlite3`) -- no framework, no build step,
nothing that phones home. It serves the same fleet registry and evidence
store the CLI writes, reading that data directly instead of passing a
database file around.

```
hotato ui --workspace default
```

On first start it prints where it is listening, the bearer token, and the URL to
open:

```
hotato ui : workspace 'default'
  registry:  /home/you/.hotato/fleet
  listening: http://127.0.0.1:8321
  token:     Ab3xQ_p1…                 (generated, stored 0600 at …/serve/default/token)
  open:      http://127.0.0.1:8321/?token=Ab3xQ_p1…
  audit log: /home/you/.hotato/fleet/serve/default/audit.jsonl   (append-only)
  writes:    two routes -- pin-to-contract (POST /calls/<id>/pin) and review labels (POST /review/<id>/label, one JSON file each under …/serve/default/review-labels); both CSRF-fenced and audited; every view reads with SELECTs. No telemetry, no external calls.
```

Open the `open:` URL in a browser; the server sets a session cookie and
redirects to strip the token from the address bar (see [Auth](#auth)).

## Flags

| flag | default | meaning |
|---|---|---|
| `--workspace`, `-w` | `default` | workspace id to serve |
| `--host` | `127.0.0.1` | bind address (see [Binding](#binding-127001-by-default)) |
| `--port` | `8321` | listen port |
| `--registry` | `~/.hotato/fleet` | registry home directory |
| `--production-db` | none | read session manifests and alerts from this separate Hotato production SQLite database in `/health` (mode=ro; see below) |
| `--score-production` | off | with `--production-db`: score completed sessions in the background into a `console.sqlite3` sidecar beside the evidence database (see below) |
| `--rebuild-scores` | off | with `--production-db`: deterministically regenerate the entire `console.sqlite3` sidecar from the evidence database, then exit |
| `--token` | none | supply the bearer token yourself |
| `--token-file` | none | read the bearer token from a file (first line) |

Exit codes: `0` clean shutdown (Ctrl-C); `2` usage error (unusable registry or
token, or the port was unavailable).

## `hotato ui --score-production`: the call console in one command

```
hotato ui --score-production --production-db .hotato/production.sqlite3
```

One command, one process, one browser tab: `serve` with the production
evidence database wired (read-only, `mode=ro`), the score-on-arrival worker
on, and the printed URL landing on the live call feed at `/calls`. Every
serve behavior is identical -- loopback bind by default, bearer-token auth on
every request, the append-only audit log, a `?format=json` mirror on every
view -- and `--workspace`, `--host`, `--port`, `--registry`, `--token`,
`--token-file`, and `--no-open` work exactly as they do on `serve`. The same
exit codes apply.

## The views

Every view has a machine mirror at `?format=json` (same auth, same data) so
agents and scripts can drive the workspace without scraping HTML.

The nav reads as one product: **Calls · Trends · Review · Suite health ·
Failure clusters · Failure records · Release readiness**; the scenario
matrix, one call, one conversation, and one record are drill-ins.

| View | URL | Shows |
|---|---|---|
| **Calls** | `/calls` | The console feed over scored production calls, with the "contracts protecting this agent" count in its header and the latency distribution panel (see [The call feed](#the-call-feed-calls)). |
| **Trends** | `/trends` | One tile per UTC day: calls scored and incidents by type from the console sidecar; a day without data reads *no data* (see [Trends](#trends-trends)). |
| **Review** | `/review` | The human review queue: flagged calls, each with a pass/fail label form; every label is saved as one JSON file (see [The review queue](#the-review-queue-review)). |
| **One call** | `/calls/<id>` | One call's derived score record: per-dimension observations, ranked candidate moments **each with a pin-to-contract form**, the timing waterfall, evidence lanes, and the audio path as recorded. |
| **Suite health** | `/health` | Your CI suite's history from the fleet registry: ingest counts, evaluated coverage, and per-dimension failure rate over time, **separated for real and simulated** conversations. Sparse days/dimensions read *not enough history* rather than a misleading point. No single combined quality score -- each dimension keeps its own number. (`/production` serves the same view for URL compatibility.) |
| **Failure clusters** | `/clusters` | Failed evaluations and assertions grouped by **observable signature** (dimension + assertion kind + reason-class), with counts and drill-through into the inspector -- it groups what was observed; the cause stays yours to determine. |
| **Failure records** | `/records` | The read-only Failure Record viewer over `hotato.failure-record.v1`. |
| **Release readiness** | `/` | Pre-ship home screen: per-release rollup of suites/runs/evaluations -- required-suite completion, scenario/run counts, **failures by dimension** (outcome / policy / conversation / speech / reliability), inconclusive count, real-vs-simulated split, and **new-vs-fixed since the previous release**. Small samples flagged (`low sample, N=3`), never smoothed. |
| **Scenario matrix** | `/scenarios` | Rows are scenarios, columns are the current and previous release, with a per-dimension status and **reliability** (`pass^k` where a scenario has repetitions). Filterable by `agent`, `release`, `suite`, `status`. |
| **Conversation inspector** | `/conversation/<id>` | One conversation: evidence manifest, transcript, trace spans, per-dimension evaluations with rationale and citations (deterministic checks and model-judged/advisory results in **separate lanes**), reviewer decisions. Every digest links to the raw evidence (`/evidence/<digest>`); redacted transcript segments and trace spans render `[redacted]`, in both HTML and JSON. |

### Optional production-evidence bridge

The fleet registry and the production event store have different storage
authorities. Pointing the workspace at both is explicit:

```bash
hotato ui --workspace default \
  --production-db .hotato/production.sqlite3
```

`/health` then adds a separate **Production evidence plane** section with
bounded session manifests, current alerts, event-source identifiers, every
evidence lane's availability and authority, and the required lanes still
missing. The JSON mirror exposes the same projection under
`production_evidence`.

The bridge opens the selected database with SQLite `mode=ro` for each
request. It never constructs the writer-side `ProductionStore`, never selects
the event `payload_json` column, and never imports a production row into the
fleet registry. Production counts therefore stay outside `ingested_total`,
the real/simulated buckets, and release trends. The production schema does not
carry a fleet workspace id, so the UI states `workspace_scope =
not_encoded_by_production_schema` instead of silently assigning those sessions
to the workspace being served.

### Score-on-arrival (`--score-production`)

```bash
hotato ui --workspace default \
  --production-db .hotato/production.sqlite3 --score-production
```

A background worker in the same process polls the evidence database (same
`mode=ro` read-only discipline) for sessions that reached
`COMPLETE`/`QUIESCENT` and scores each one with the deterministic scorer over
the session's recorded two-channel audio (the path named by the
`media.asset.available` event's `data.path`). Bind and auth are unchanged;
the server gains no new routes or write endpoints from this flag.

Each session becomes one durable record in `console.sqlite3` beside the
evidence database:

- **`SCORED`** -- per-dimension observations (candidate counts and worst
  measured magnitude per scan kind, never blended), the ranked candidate
  moments, and one plain-English failure-reason sentence built only from
  measured numbers;
- **`NOT_SCORABLE`** -- the scorer's refusal with its reason (audio lane
  unavailable, no recorded path, a one-channel or unreadable recording);
- **`ERROR`** -- a scorer crash or persist failure on that session, with its
  reason; the worker records it and continues to the next session.

Every record carries the scorer version and a config hash, and every timing
figure derives from evidence event timestamps: per-hop latency rows keep the
reporting event's declared `authority`, turn spans and the end-to-end figure
are labeled `derived:event_timestamps`, and reported turn fields
(`yield_latency_ms`, `overlap_ms`, `duration_ms`) stay in a separate
`reported` block. Sessions are scored one at a time and a record is claimed
only after its sidecar write commits.

The sidecar is derived data -- the evidence database stays the only
authority. `--rebuild-scores` regenerates the whole sidecar from the evidence
database and exits; the same evidence database always rebuilds to identical
content (the one wall-clock column, `created_at`, is excluded from the
canonical comparison). A sidecar written by a different schema version is
refused with that rebuild instruction.

### The call feed (`/calls`)

`/calls` renders the score sidecar joined read-only with the evidence
database's session metadata, newest arrival first. Each row shows the
evidence-clock timestamp beside the arrival stamp (each labeled with its
clock), the evidence-derived duration, the session state, the score state,
the worst dimension with the measured failure-reason sentence, per-call
hop-latency p50/p95 with the declared authorities behind it, and
evidence-lane completeness (missing required lanes named). `SCORED`,
`NOT_SCORABLE` (with its reason), and `ERROR` are all first-class rows: a
refused or crashed session is shown, never hidden and never rendered as OK.

Filters are query params -- `state` (session state), `scorability`
(`SCORED`/`NOT_SCORABLE`/`ERROR`), and a `since`/`until` window (epoch
seconds or RFC3339); a malformed filter or cursor is a 400, never a silently
dropped filter. Pagination is keyset (`cursor`, `limit`) -- every page is one
bounded query, and the trends strip above the table reports call volume, the
score-state split, the candidate-moment share, and per-kind hop-latency
p50/p95 (nearest-rank) over the whole filtered window; hop kinds keep their
own percentiles and state their authorities. With fewer than 5 scored calls
in the window each kind shows its count and reads `INCONCLUSIVE`, with no
p50/p95.

Below the trends strip, the **latency distribution panel** reports, per hop
kind, P5 / P25 / P50 / P75 / P95 (nearest-rank) over the hop latencies of the
`SCORED` calls in the filtered window, with `n` (hop values) and the number
of contributing calls beside each kind, plus its declared authorities. With
fewer than 5 scored calls in the window the panel reads `INCONCLUSIVE` and
shows the counts with no percentile (a kind with fewer than 5 contributing
calls reads `INCONCLUSIVE` the same way). The JSON mirror carries the panel
under `latency_distribution` (`percentiles_ms` is `null` when inconclusive).

The feed's JSON mirror carries an `ETag` and answers a matching
`If-None-Match` with a body-less 304. The page's small inline script polls
that mirror every few seconds, shows an "updated Ns ago" indicator, and
re-renders the rows only when the ETag changes -- no external code, and with
JavaScript off the page is complete as served (reload for the latest).

The feed header shows **"N contracts protecting this agent"** -- a read-only
`COUNT(*)` over the fleet registry's existing `contracts` table for the serve
workspace, the same table `hotato fleet` registration and the pin route
write through.

`/calls/<id>` is one call: per-dimension observations (candidate counts and
worst measured magnitude per scan kind, each on its own), the ranked
candidate moments with their measured magnitudes and plain-English timing
sentences, the timing waterfall (turn spans with derived durations kept apart
from event-reported values; every hop row with its timestamp, latency, and
declared authority), scorer version + config hash, the session's evidence
lanes, a link to the production evidence plane, and the local audio path
exactly as the evidence recorded it -- the recording stays on this machine.
Where the session has finalized (`COMPLETE`/`DEGRADED`), the view also shows
the exact `hotato production export-regression <id> --out DIR --db FILE`
command that exports it as an offline-verifiable regression candidate.

### Trends (`/trends`)

`/trends` reads the console sidecar (joined read-only with the evidence
database's sessions) and renders one tile per UTC day of the window, oldest
first. Each tile shows the **calls scored** that day (`SCORED` records; any
`NOT_SCORABLE` and `ERROR` counts are listed beneath) and the **incidents by
type** -- the candidate moments the deterministic scorer surfaced on that
day's scored calls, counted per scan kind. A session's day is the UTC day of
its arrival stamp (`received:arrival_clock`).

A day with no score record reads **no data** -- in the JSON mirror
`has_data` is `false` and every count is `null`, never `0`. A day whose
sessions all landed `NOT_SCORABLE`/`ERROR` shows `0` calls scored (a counted
value) and *no data* for incidents (nothing was measured).

The window is query-param driven: `days` (1-90, default 14) and `end`
(`YYYY-MM-DD`, default the server's current UTC day); a malformed value is a
400. When the latest day with data falls outside the window, the page links
to the window ending on that day.

### The review queue (`/review`)

`/review` lists the calls the scorer flagged -- `SCORED` calls with at least
one candidate moment -- newest arrival first, each with the rubrics that
flagged it (the scan kinds with a candidate moment, for example
`overlap_while_agent_talking`) and every label already recorded for it.

Each row carries a plain HTML form: choose the rubric, choose `pass` or
`fail`, enter your name, optionally add a note, and submit. Neither the label
nor the reviewer is pre-filled. The POST (`/review/<id>/label`) refuses with
its reason and writes nothing when the label or reviewer is missing, the
rubric did not flag that call, the call is not flagged, or the page is stale
(the form binds the score record's `evidence_sha256`).

An accepted label is written as **one JSON file**
(`hotato.review-label.v1`) at
`<registry>/serve/<workspace>/review-labels/<label_id>.json`, beside the
audit log and outside the derived sidecar, so labels survive a restart and a
`--rebuild-scores`. Each file records the call, the rubric, the human label,
the reviewer, the automated verdict it reviews (`fail`: the scorer surfaced
a candidate moment), the scorer version, config hash, and evidence digest,
and a UTC timestamp. `label_id` is the content address of the record; a new
file never replaces an existing one. Labels are only written by this POST: no
view and no worker writes one.

`hotato test calibrate --review-labels DIR` reads these files and reports
per-rubric agreement (see [`docs/RUBRIC.md`](RUBRIC.md)).

### Pin-to-contract (`POST /calls/<id>/pin`)

Each top-ranked candidate moment on a SCORED call carries a small form:
choose `expect yield` or `expect hold` and pin. The POST delegates to the
same fleet machinery the CLI drives -- ingest the recorded audio
(content-addressed), re-scan it, then
`fleet contract create --from-candidate` semantics
(`FleetAPI.contract_from_candidate`): the human label, the sealed portable
`.hotato` contract bundle, and the registry registration land in one atomic
step, under agent id `production` in the serve workspace. On success the
page shows the contract id and bundle path (with JavaScript on, inline; with
it off, as a result page), and the feed's contract count moves.

A pin **refuses with its reason -- HTTP 4xx, no artifact** -- exactly where
the CLI would: a NOT_SCORABLE/ERROR call, a candidate reference that does
not exist, a recording that changed on disk since scoring (the re-scan must
reproduce the chosen moment's onset), a stale page (the form binds the score
record's `evidence_sha256`; a rebuilt sidecar refuses), or a trust-preflight
refusal. The mint + label + registration step is atomic, so a refused pin
leaves no contract, no label, and no registry row.

Both write routes (the pin and the review label) are fenced three ways: the
same bearer/cookie auth as every view (an unauthenticated POST is 401), the
session cookie's `SameSite=Strict`, and a same-origin check -- a
cookie-authenticated POST must carry an `Origin` (or `Referer`) header
matching the request's own `Host`, so a forged cross-site form is refused
403 before any handler runs; a request presenting the bearer secret itself
needs no origin header. Every attempt, accepted or refused, appends one
line to the audit log.

## Auth

Every request is authenticated against one shared **bearer token**:

- **Browser:** open `/?token=<token>` once; the server mints an in-memory,
  HttpOnly session cookie and redirects to remove the token from the URL.
- **Agent / API / `curl`:** send `Authorization: Bearer <token>`.

The token is compared in constant time (`hmac.compare_digest`). Without
`--token`/`--token-file`, one is generated with `secrets.token_urlsafe` on
first start and stored `0600` at `<registry>/serve/<workspace>/token`, so
a restart keeps the same URL. Sessions live only in memory, never
persisted, never cross-tenant. The session cookie is `HttpOnly` +
`SameSite=Strict`, and both write routes add a same-origin check on
cookie-authenticated POSTs (see
[Pin-to-contract](#pin-to-contract-post-callsidpin)).

## Audit log

Every request appends one JSONL line to
`<registry>/serve/<workspace>/audit.jsonl` (created `0600`):

```json
{"ts":"2026-07-12T18:04:11Z","who":"Ab3xQ_p1…","method":"GET","path":"/scenarios","query":"status=FAIL","status":200,"remote":"127.0.0.1"}
```

`who` is a token/session **prefix**, never the secret; the `token`
parameter is stripped from the recorded query. The audit log is the only
file the serve layer writes on a read; a pin-to-contract POST additionally
writes its contract bundle and registry rows through the fleet machinery, a
review-label POST writes its one label file, and each attempt is one audit
line.

## Binding 127.0.0.1 by default

The server binds loopback (`127.0.0.1`) unless you pass `--host`. A
non-loopback bind (e.g. `--host 0.0.0.0`, to reach the workspace from
another machine) prints a prominent warning -- it exposes the workspace to
your local network. Token auth still applies; an SSH tunnel or a reverse
proxy you control is the tighter choice over binding a wide interface.

## Zero egress

The server only opens a **listening** socket: no outbound connection, and
nothing it imports phones home -- audio, traces, and evaluations stay on
the machine. A test whitelists loopback and fails if any view attempts an
external connection, backed by a threat-model row.
