# hotato cloud: the team web app

A web app for a team: scored production calls, persona test runs, alert rules, and the
connections that feed them, in one place. The same app runs self-hosted or hosted.
It is an optional extra (`pip install 'hotato[cloud]'`); the hotato core stays
stdlib-only and never imports it.

## Self-host in one command

```bash
export HOTATO_CLOUD_SECRET=$(python3 -c "import secrets; print(secrets.token_urlsafe(48))")
export POSTGRES_PASSWORD=$(python3 -c "import secrets; print(secrets.token_urlsafe(24))")
docker compose -f docker-compose.cloud.yml up -d --build
```

Open `http://127.0.0.1:8080`. The first visit to `/signup` creates the first account and
its organisation; after that sign-up closes unless you set `HOTATO_CLOUD_ALLOW_SIGNUP=true`.
Everyone else joins through an invite link from Settings, or you run
`hotato cloud admin create-user someone@example.com` inside the container.

Without Docker: `pip install 'hotato[cloud]'`, set `HOTATO_CLOUD_SECRET`, run
`hotato cloud serve --port 8080` (SQLite file `hotato-cloud.sqlite3` in the working directory).

## First run: connect a platform, pull calls

The project nav is Overview, Agents, Calls, Scenarios, Runs, Evaluators, Review, Alerts and
Settings (plus Billing for owners when plans are on). A project with no connection, no calls
and no runs opens on three setup steps:

1. Pick your platform: one tile per supported connection (Vapi, Retell, Twilio).
2. Paste its key (owners). It is saved encrypted, as under Settings > Connections, with the
   same **Test connection** check.
3. **Pull calls now** runs the scheduled monitor's pull once, right away: the first pull takes
   the newest 20 calls of the last 7 days, later pulls the calls created since. Each call is
   stored; a two-channel recording is scored (a scored call on the plan). The page lists the
   first calls with a link to the latest one.

A project without traffic can **Run a sample test** instead: one should-yield and one
should-hold persona call a Vapi or Retell agent picked from the platform's agent list, with the
Run test form's defaults. **Open the demo workspace** appears when the server has one.
`?setup=skip` on the project URL opens the Overview.

**Agents** lists the agents on the connected platforms (Vapi assistants, Retell agents) merged
with the agent ids on the project's calls, one row per platform and agent: last call time, calls
in the last 7 days and the pass rate over them (the share with no critical incident). A
connection with neither shows one row for itself. An agent's page lists its recent calls.

## End-of-call webhook

Vapi and Retell can send each finished call as it ends. Point the platform's end-of-call
webhook (Vapi server URL, Retell webhook URL) at:

```text
https://hotato.example.com/p/<project-id>/ingest/vapi?token=<project API token>
https://hotato.example.com/p/<project-id>/ingest/retell?token=<project API token>
```

The token can also go in an `X-Hotato-Token` or `Authorization: Bearer` header. A Vapi
`end-of-call-report` or a Retell `call_ended` / `call_analyzed` event answers 202 and queues
the call: its recording is fetched with the project's saved key and scored by the same run as
**Pull calls now**, so rules and alerts apply. Other events answer 200 and are ignored; a call
already stored is not fetched again. The receiver never moves the scheduled monitor's cursor;
a call whose recording is not ready yet joins the monitor's retry queue when the monitor pulls
the same platform.

## Send data to it

1. In Settings create an API token (shown once; stored as a hash). Note the project id.
2. Push artifacts from any machine. This needs no extra install:

```bash
hotato cloud push ./out --url https://hotato.example.com --project <project-id> --token $HOTATO_TOKEN
```

`push` reads a file or a directory of `.json` / `.jsonl`, posts each `hotato.testrun.v1` to
`POST /api/v1/projects/{id}/testruns` and each `hotato.monitorevent.v1` (batched) to
`POST /api/v1/projects/{id}/events`. It refuses to send a token over plain http to a non-local
host. Re-posting the same `run_id` or `call_id` replaces the earlier record.

Validation is strict: required fields and types are enforced, an unknown `schema` string is
rejected with HTTP 422 and a path-qualified message, a batch is all-or-nothing. Extra keys are
ignored, so a newer producer does not break ingest.

The monitor fetches alert rules with `GET /api/v1/projects/{id}/rules` (bearer token). Rules
are edited under Alerts.

## Scheduled monitor

The app can also pull and score a project's calls itself. Under Settings > Connections an
owner picks a schedule (off, every hour, every 6 hours, every day) and one of the project's
saved Vapi, Retell or Twilio connections; under Alerts they save the destinations the rules
send to: Slack, Microsoft
Teams, a JSON webhook, a PagerDuty routing key and email recipients. Webhook URLs and the
routing key are stored encrypted and never shown again; a blank field keeps the saved value.

Runs happen when a scheduler calls the tick, for example every 5 minutes from cron or a Cloud
Run job:

```bash
python -m hotato.cloud monitor-tick
```

Each tick runs every project whose next run is due. A run pulls the calls created since the
last one, scores each recording, stores it as a call in the console, counts it as a scored
call on the plan and sends the alerts its rules fire, each linking to the call's console page.
A run is claimed before it starts, so overlapping ticks never run a project twice, and a
repeated run stores nothing twice. Recordings and reports live in a scratch directory removed
after the run. The last run's time, calls, alerts and status (or the vendor error) show under
Settings > Connections and Alerts. On the Free plan a project at its monthly allowance is skipped with status `limit`, and
one notice a month goes to its destinations (never PagerDuty). Exit 0 when the tick ran, 2 when
the configuration is unusable.

Tenants never reach the server's own monitor destinations: only the project's saved ones are
used. With `HOTATO_CLOUD_PRIVATE_TARGETS` off, a webhook URL that reaches a loopback or
private-network host is refused when saved and skipped when a run delivers.

## Environment variables

| Variable | Meaning |
|---|---|
| `HOTATO_CLOUD_SECRET` | Required, 16+ characters. Encrypts stored API keys (Fernet) and keys CSRF tokens. The app refuses to start without it. Changing it makes saved connection keys unreadable: re-enter them. |
| `DATABASE_URL` | SQLAlchemy URL. Default `sqlite:///hotato-cloud.sqlite3`. Postgres: `postgresql://user:pw@host/db`. |
| `HOTATO_CLOUD_ALLOW_SIGNUP` | `true` lets anyone create an organisation. Default false (the first account is always allowed). |
| `HOTATO_CLOUD_SECURE_COOKIES` | Force the Secure cookie flag on or off. Default: on when the request is https. |
| `HOTATO_CLOUD_TRUST_PROXY` | `true` when behind one reverse proxy: trust `X-Forwarded-Proto` and the last `X-Forwarded-For` hop. Leave false when exposed directly. |
| `HOTATO_CLOUD_MAX_BODY_BYTES` | Ingest body limit, default 8 MiB. |
| `HOTATO_CLOUD_PUBLIC_URL` | The console's public base URL, for example `https://hotato.example.com`. Scheduled-monitor alerts link to `<url>/p/<project>/calls/<call>`. |
| `HOTATO_CLOUD_DEMO_ORG` | The organisation `/demo` opens read-only without an account: its id, or the slug of a demo org's name (lowercased, other characters as dashes; only an org the seeder made the demo matches a slug). Unset = `/demo` answers 404. See [Public demo workspace](#public-demo-workspace). |
| `HOTATO_SMTP_HOST`, `HOTATO_SMTP_FROM` | The SMTP relay for email alerts (both required for email). Always STARTTLS. |
| `HOTATO_SMTP_PORT`, `HOTATO_SMTP_USER`, `HOTATO_SMTP_PASSWORD` | Relay port (default 587) and optional login. |

Run it behind a TLS-terminating proxy for anything but local use.

## Public demo workspace

`/demo` opens one organisation read-only to anyone, with no account: a visitor
browses its projects, calls, test runs, recordings and alerts, under a banner
marking it as the demo with a **Start free** link to signup.

```bash
export HOTATO_CLOUD_DEMO_ORG=demo
python3 deploy/seed-demo.py --cloud    # same DATABASE_URL and secret as the app
```

The seeder fills the org with that id, or the demo org whose name slugs to the
value; with neither, it creates the org under that id. It never adopts an
existing org by a slug of its name: point it at an existing org by id. The data
comes from the recordings bundled with hotato, through the console's own code paths
and with no network: two projects (Vapi and Retell), 40 calls over the last 30
days scored by the scheduled monitor's path with their fired alerts, two persona
test runs with their recordings and timelines, and a red-team run of the shipped
probes against a scripted example agent with three seeded defects. It writes no
plan usage, saves no provider key and leaves the monitor schedule off. Re-running
replaces the seeded rows in place and moves their dates up to the hour of the
run, so the row counts stay the same; other projects in the org are left alone.

A demo session is a signed cookie, so opening the demo writes nothing. It acts
as a viewer account that belongs to the demo org only and has no password. One
dependency on the whole app refuses every request other than GET, HEAD and
OPTIONS from a demo session with 403, ahead of every page and API route, so a
demo session never writes, never counts usage and never reaches a provider.
Opening `/login` or `/signup` ends the demo session.

## Roles

Owners manage tokens, connections, members, invites and projects. Members read everything in
their organisation's projects and edit alert rules. Only owners change the scheduled monitor
and alert destinations.

## Backup

Everything is in the database. Postgres:
`docker compose -f docker-compose.cloud.yml exec db pg_dump -U hotato hotato > hotato-backup.sql`.
SQLite: `sqlite3 hotato-cloud.sqlite3 ".backup out.sqlite3"`. Keep `HOTATO_CLOUD_SECRET` with
the backup: saved connection keys cannot be decrypted without it. Restore: load the dump into an
empty database and start the app with the same secret.

## Upgrade

```bash
git pull
docker compose -f docker-compose.cloud.yml up -d --build
```

On start the app creates any tables that are missing. It does not alter existing tables, so back
up first; a release that changes a column carries a migration note in the changelog.

## Security notes

Passwords: Argon2. Sessions: random token in an HttpOnly, SameSite=Lax cookie (Secure over
https), stored hashed, 14 days. Forms carry a CSRF token bound to the session, plus an Origin
check. Login, sign-up and invite attempts are rate limited per address and per email. API tokens
and invite links are stored as SHA-256 hashes. Every project query is joined to the caller's
membership; a project that is not yours answers 404. Pages send a strict Content-Security-Policy
(no inline script) and escape all stored text.
