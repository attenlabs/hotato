# hotato cloud: the team web app

A web app for a team: scored production calls, persona test runs, alert rules, and the
connections that feed them, in one place. The same app runs self-hosted or hosted.
It is an optional extra (`pip install 'hotato[cloud]'`); the hotato core stays
stdlib-only and never imports it.

## Self-host in one command

```bash
docker compose up
```

From a fresh clone this builds the console, starts Postgres, generates the secrets, seeds a
read-only demo workspace and prints the URL and the first sign-in's password. Open
`http://localhost:8080`. Everyone else joins through an invite link from Settings. Settings,
upgrades and the one-click hosts: [`SELF-HOST.md`](SELF-HOST.md).

Advanced: to pass every secret by hand, with no demo seed, use the manual compose file. The
first visit to `/signup` then creates the first account and its organisation; after that
sign-up closes unless you set `HOTATO_CLOUD_ALLOW_SIGNUP=true`.

```bash
export HOTATO_CLOUD_SECRET=$(python3 -c "import secrets; print(secrets.token_urlsafe(48))")
export POSTGRES_PASSWORD=$(python3 -c "import secrets; print(secrets.token_urlsafe(24))")
docker compose -f docker-compose.cloud.yml up -d --build
```

Create an account inside either container with `hotato cloud admin create-user someone@example.com`.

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
webhook (Vapi server URL, Retell webhook URL) at the project's ingest URL and send a project
API token in a header:

```text
POST https://hotato.example.com/p/<project-id>/ingest/vapi
POST https://hotato.example.com/p/<project-id>/ingest/retell
Authorization: Bearer <project API token>      (or X-Hotato-Token: <token>)
```

The token needs the `ingest` scope. Two platform-native proofs also apply:

- **Retell** signs each webhook with its API key (`X-Retell-Signature: v=<ms>,d=<hex>`).
  With the project's Retell key saved, hotato checks that signature (within 5 minutes) and
  the token can be left off. A request that carries a signature that does not match is
  refused even with a token.
- **Vapi**: save the assistant's server URL secret under Settings > Connections. From then
  on each Vapi webhook must carry it in `X-Vapi-Secret` as well as the token.

A token in the URL (`?token=`) is refused by default: URLs end up in proxy and load-balancer
logs. A server that still needs it for an older integration sets
`HOTATO_CLOUD_QUERY_TOKENS=true`; such requests are answered with a `Deprecation: true` header.

A Vapi `end-of-call-report` or a Retell `call_ended` / `call_analyzed` event answers 202 and
queues the call as a background job: its recording is fetched with the project's saved key and
scored by the same run as **Pull calls now**, so rules and alerts apply. Other events answer
200 and are ignored; a call already stored is not fetched again, and the same call sent twice
while it waits is queued once. The receiver never moves the scheduled monitor's cursor.

A call whose recording is not ready yet is tried again 2, 7, 17 and 30 minutes after the
event, five tries in all; after the fifth it is stored unscored. When the project's scheduled
monitor pulls the same platform, the call joins the monitor's retry queue instead.

## Background jobs and limits

**Pull calls now**, **Run test set** (and the re-check after **Add to test set**) and webhook
calls run as background jobs, so the page answers at once and shows the job's progress until
it finishes. Jobs are stored in the `cloud_jobs` table; each server process runs up to four at
a time.

- One pull and one test-set run can be in flight per project. A second click while one runs
  opens the running one instead of starting another.
- Each member can start 6 pulls and test-set runs in 10 minutes, across projects. Past that
  the page says how many minutes until the next can start. Pinning a call still adds it to the
  test set; only the re-check waits.
- A job whose server stopped (a restart, a crash) is marked failed: after 15 minutes queued or
  30 minutes running. Its place frees up and the page says to start it again.
- The test set keeps its newest 200 runs; older runs are deleted with their cases, review
  items and recordings.
- With plans on, a scheduled scenario run due while the organisation's hard-limit plan has
  no simulation minutes left is skipped: no run is created, the schedule moves to its next
  interval, and the Tests page lists the skip with its reason.
- Finished jobs are deleted after 30 days.

The platform agent list (Agents, the sample-test picker) is cached for 5 minutes per key, and
a platform error for 60 seconds. **Refresh** on the Agents page lists every platform again
now; saving a new key lists it afresh.

`python -m hotato.cloud monitor-tick` and `python -m hotato.cloud --drain` also run every
queued job that is due, including a webhook retry whose timer died with a restart.

### The worker

`python -m hotato.cloud worker` does all of the periodic work once and exits: the project
monitors that are due, the queued background jobs whose time has come, then the due scenario
schedules and queued test runs until none is left (or `--budget-s`, default 3000 seconds, is
spent). Run it every minute from cron or a scheduled job. It prints one JSON summary line and
exits 1 when a phase raised. Overlapping runs are safe: each monitor, job and test run is
claimed atomically, and each phase is held by a lease in the `cloud_worker_leases` table, so a
run that starts while another is still draining test runs skips that phase and does the rest.
A lease whose holder died expires after 15 minutes.

With `HOTATO_CLOUD_BACKGROUND=queue` the web server only queues test runs and jobs, and the
worker runs them. Use it where the server gets no CPU between requests (Cloud Run with CPU
allocated only during requests); a test run then starts at the worker's next run.

The daily work stays in `python -m hotato.cloud.retention`: each workspace's retention policy,
the purge of deleted projects and workspaces whose grace period is over, and audit-log
pseudonymisation. Run it once a day (the hosted app's `hosted_retention_cron`).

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

Runs happen when a scheduler calls the tick ([the worker](#the-worker) includes it), for example every 5 minutes from cron or a Cloud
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

**Signed JSON webhooks.** When a JSON webhook URL is first saved the console shows a signing
secret (`whsec_...`) once. Every JSON webhook delivery carries
`X-Hotato-Signature: t=<unix seconds>,v1=<hex>`, the HMAC-SHA256 of `<t>.<raw body>` under
the secret. **Rotate the signing secret** under Alerts makes a new one; for 24 hours each
delivery carries a `v1=` for both, so the receiver can switch without a gap. Check it like
this (Python):

```python
import hashlib, hmac, time

def hotato_signature_ok(raw_body: bytes, header: str, secret: str) -> bool:
    parts = [p.split("=", 1) for p in header.split(",") if "=" in p]
    t = next((v for k, v in parts if k == "t"), "")
    if not t.isdigit() or abs(time.time() - int(t)) > 300:   # refuse replays
        return False
    want = hmac.new(secret.encode(), t.encode() + b"." + raw_body, hashlib.sha256).hexdigest()
    return any(k == "v1" and hmac.compare_digest(v, want) for k, v in parts)
```

Slack, Teams and PagerDuty deliveries are unsigned: those services authenticate by their URL
or routing key.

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
| `HOTATO_CLOUD_QUERY_TOKENS` | `true` still accepts `?token=` on the webhook ingest URL (deprecated; answered with `Deprecation: true`). Default false: send `Authorization: Bearer`. |
| `HOTATO_CLOUD_PWNED_CHECK` | `true` also refuses new passwords found in the Have I Been Pwned corpus (k-anonymity range API: only the first 5 hex characters of the SHA-1 leave the server). Default false. If the service cannot be reached the password is accepted. |
| `HOTATO_CLOUD_DELETE_GRACE_DAYS` | Days between "Delete project" or "Delete workspace" and the purge. Default 7. |
| `HOTATO_SMTP_HOST`, `HOTATO_SMTP_FROM` | The SMTP relay for email alerts (both required for email). Always STARTTLS. |
| `HOTATO_SMTP_PORT`, `HOTATO_SMTP_USER`, `HOTATO_SMTP_PASSWORD` | Relay port (default 587) and optional login. |
| `HOTATO_CLOUD_ARTIFACT_DIR` | Where recordings of console runs, contract bundles and review fixtures are kept. Default `hotato-cloud-artifacts`. |
| `HOTATO_CLOUD_ARTIFACT_BUCKET` | A Cloud Storage bucket that holds those files; the directory above is then a local cache. Reads fetch a missing file from the bucket; retention and removals delete from it. Authenticates as the instance's service account (metadata server). Unset = the directory is the store. |
| `HOTATO_CLOUD_ARTIFACT_PREFIX`, `HOTATO_CLOUD_ARTIFACT_CACHE_MB` | Object name prefix in the bucket; the most the local cache keeps (files already in the bucket are evicted oldest first). Default none / 0 = no bound. |
| `HOTATO_CLOUD_BACKGROUND` | `thread` (default): test runs and jobs run on in-process threads. `queue`: they wait for [the worker](#the-worker). |
| `HOTATO_CLOUD_RATE_LIMIT_PER_MIN`, `HOTATO_CLOUD_RATE_LIMIT_BURST` | Requests a minute per API token (project or SCIM; a request with a bearer token, or `?token=` while `HOTATO_CLOUD_QUERY_TOKENS` is on), or per client address without one, and the burst allowed. Past it: HTTP 429 with `Retry-After` in seconds (JSON under `/api/`). Counted in each server process. `/healthz`, `/health` and `/static/` are exempt. `/health` answers what `/healthz` does; use it for checks from outside, because Cloud Run reserves `/healthz` on run.app and answers it with its own 404. Default 0 = no limit. |
| `HOTATO_CLOUD_DB_POOL_SIZE`, `HOTATO_CLOUD_DB_MAX_OVERFLOW` | Database connections each process keeps open, and may open beyond that under load. Default 5 and 10. Keep (processes x both) under the database's connection limit. The hosted worker and retention jobs set 2 and 0. |
| `HOTATO_CLOUD_LOG_FORMAT` | `json`: one JSON object a line with `severity`, `request_id` and, for an exception, the Cloud Error Reporting event fields. Default plain text. |

Every response carries `X-Request-ID`: the caller's own when it sends a short one (letters,
digits, `.`, `_`, `:`, `-`, at most 128), else a new one. Log lines written while serving the
request carry the same id, and an unhandled error answers 500 naming it.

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

## Enterprise controls

A workspace owner finds these under **Security** (`/orgs/<org id>/security`).

- **Single sign-on (OIDC).** Needs `pip install 'hotato[sso]'` (the Docker image
  has it). First the owner adds the email domain and proves it with a DNS TXT
  record `_hotato-challenge.<domain>` = `hotato-domain-verification=<token>`.
  Then they register hotato in the IdP with the redirect URI shown
  (`<HOTATO_CLOUD_PUBLIC_URL>/sso/callback`), and enter the issuer, client id
  and secret. Before SSO can be turned on, "Test sign-in" must pass.
  - People sign in at `/sso`.
  - First sign-ins can join the workspace on their own, as the default role.
  - "Require SSO" sends anyone with an email on a verified domain to SSO. The
    workspace's owners keep the password form as a break-glass.
  - The flow is the authorization code flow with PKCE and a nonce. The ID token
    is checked against the IdP's keys.
  - Works with Google Workspace, Okta, Entra ID (tenant issuer), Auth0,
    Keycloak and Dex.
  - SAML is not built in. For a SAML-only IdP, put a Keycloak or Dex bridge in
    front of it.
- **Audit log.** One append-only, hash-chained log per workspace
  (`/orgs/<org id>/audit`, download as `audit.jsonl` or `audit.csv`). Each
  entry has an actor, an action, a target, the IP and a time. The database
  refuses UPDATE and DELETE on it.
  - It records sign-ins (including failed ones), sign-outs, settings changes,
    downloads and retention purges.
  - API ingest is logged only with `HOTATO_CLOUD_AUDIT_INGEST=true`.
  - The page checks the chain and shows "broken" if an entry was changed.
- **Retention.** Days to keep, set per workspace, for calls, recordings,
  transcripts and test runs. The purge job runs
  `python -m hotato.cloud.retention [--dry-run]`; schedule it daily (cron, or a
  Kubernetes CronJob with the same image and env; the hosted stack runs it
  as the Cloud Run job `hotato-cloud-retention` at 03:30 UTC). Billing counts, the pinned
  test set and the audit log are never purged.
- **PII redaction.** Per workspace. When it is on, transcripts and test-case
  transcripts are masked as they are stored ([EMAIL], [PHONE], [NAME] and
  others). The purge job masks transcripts stored before it was turned on.
  The engine is set by `HOTATO_CLOUD_REDACT_ENGINE`: `auto` (the default),
  `regex` or `presidio`. Presidio needs `hotato[redact]` and a spaCy model
  (`HOTATO_CLOUD_PRESIDIO_MODEL`); without them hotato falls back to regex.
- **Sign-in policy.** Require two-factor sign-in (no, for owners, for everyone), an idle
  timeout and a longest session. Each person gets the strictest setting among their
  workspaces, from their next request. Requiring two-factor sign-in needs it on the owner's
  own account first. SSO sign-ins leave the second factor to the IdP.
  - With SSO, **re-check** sets how often (minutes) a session is checked with the IdP by a
    refresh-token grant (hotato asks for `offline_access`). A refusal signs the person out at
    once; an IdP that cannot be reached is given twice the interval. Without a refresh token
    the person signs in again through the IdP.
  - **Audit personal data** sets after how many days the name, email, address and browser
    of audit entries are replaced by a keyed pseudonym (the daily job does it). The hash
    chain stays valid: entries store a salted commitment to those fields, not the fields.
    Entries written before this release keep their personal fields in the chain itself and
    cannot be pseudonymised.
- **User provisioning (SCIM 2.0).** Base URL `<public URL>/scim/v2`, authenticated by a
  SCIM token created on the Security page. Users (create, read, filter
  `userName eq "..."`, replace, patch, delete) and Groups (members by add, remove or
  replace), plus `ServiceProviderConfig`, `ResourceTypes` and `Schemas`. Tested with the
  request shapes Okta and Microsoft Entra ID send (Entra's capitalised `Replace` and string
  booleans included).
  - Only emails on the workspace's verified domains can be provisioned.
  - `active: false` or DELETE removes the person from the workspace and signs them out.
  - Give a pushed group a role on the Security page: its members get the highest role of
    their groups. Members of no group with a role keep the role they have.
  - The last owner is never removed or demoted by SCIM (409).
- **Deletion.** "Delete project" (project settings) and "Delete workspace" (Security) close
  it at once and purge it, with its recordings, bundles and run files (from the artifact
  bucket too, when `HOTATO_CLOUD_ARTIFACT_BUCKET` is set), after
  `HOTATO_CLOUD_DELETE_GRACE_DAYS` (default 7) days; until then an owner can cancel on the
  Security page. The purge runs in the daily retention job; if the artifact bucket cannot be
  reached, that deletion waits for the next run. The audit log keeps the deletion record,
  with a deleted workspace's emails, addresses and user agents pseudonymised. In the hosted
  app the bucket keeps deleted objects restorable for `hosted_artifact_soft_delete_days`
  (default 7).
- **Personal data.** Each person downloads what hotato holds about them at
  **Account > Download your personal data**, and can delete their account there (refused
  while they are a workspace's only owner; their call comments stay, signed "deleted
  account", and their audit entries from this release on are pseudonymised; older entries keep their
  fields, as above). An owner downloads a member's data
  for their workspace from the member list.
- **Audit log API.** `GET /api/v1/orgs/<org id>/audit?after=<seq>&limit=<1-1000>` (JSON, with
  `next` for paging) and `GET /api/v1/orgs/<org id>/audit.ndjson` (every match, streamed).
  Filters: `action`, `actor` (user id), `since`, `until` (ISO 8601). Authenticate with a
  project API token that has the `audit:read` scope, or as a signed-in owner or auditor.
- **Bulk export.** `/orgs/<org id>/export?format=jsonl|csv[&project=<id>][&audio=1]`
  returns one zip with calls, test runs, test cases, contracts and labels for
  each project.

## Roles

| Role | Can |
|---|---|
| owner | Everything: tokens, connections, members and roles, invites, projects, the scheduled monitor, alert destinations, Security. |
| member | Read every project of the workspace, start runs, comment, review and edit alert rules. |
| viewer | Read only. |
| auditor | Read only, plus the audit log (page, downloads and API). |

An owner changes a member's role from the member list; the person's sessions end so the new
role applies at once, and a workspace always keeps one owner. A **project role** (no access,
viewer, member or auditor) overrides the workspace role for one project; owners always keep
every project.

## Accounts and API tokens

- **Account page** (`/account`, the email at the top right): change password (signs out the
  other sessions), list and sign out sessions, turn on two-factor sign-in, download personal
  data, delete the account.
- **Two-factor sign-in** uses an authenticator app (TOTP, RFC 6238, 30-second codes, each code
  used once) and 10 single-use recovery codes. It applies to password and email-link
  sign-ins. Five wrong codes end the sign-in attempt.
- **Passwords** are at least 10 characters, not a common password, and must not contain the
  email name. After 5 wrong passwords in a row the account locks for 1 minute, doubling each
  further miss up to an hour; a right password resets it.
- **API tokens** belong to one project and carry scopes: `ingest` (send calls, events and
  runs), `read` (read alert rules), `audit:read` (read the workspace audit log). A token can
  expire after 30, 90 or 365 days. **Rotate** makes a new token with the same name and scopes
  and keeps the old one working for 24 hours. Each token shows when and from which address it
  was last used. Tokens made before scopes existed keep `ingest` and `read`.

## Backup

Everything except recordings, contract bundles and review fixtures is in the database; those
are files under `HOTATO_CLOUD_ARTIFACT_DIR` (back the directory up with the database), or
objects in `HOTATO_CLOUD_ARTIFACT_BUCKET`. Postgres:
`docker compose -f docker-compose.cloud.yml exec db pg_dump -U hotato hotato > hotato-backup.sql`.
SQLite: `sqlite3 hotato-cloud.sqlite3 ".backup out.sqlite3"`. Keep `HOTATO_CLOUD_SECRET` with
the backup: saved connection keys cannot be decrypted without it. Restore: load the dump into an
empty database and start the app with the same secret.

### The hosted app (Cloud SQL)

The hosted app's database is a Cloud SQL instance (`autopilot/infra/hosted.tf`). What its
configuration gives, at the defaults:

- Automated daily backups, the newest 14 kept, and point-in-time recovery from 7 days of
  write-ahead log. Recovery point: a restore can return to any chosen moment in the last 7
  days; what was written after that moment is not in the restored copy.
- `hosted_db_availability_type` `ZONAL` (default): one zone, no standby. If the zone fails, the
  database is down until it recovers or is restored into a new instance. `REGIONAL`: a standby
  in a second zone takes over automatically. It needs a dedicated-core `hosted_db_tier`.
- `hosted_db_backup_location`: where the backups are stored. Empty (default) is Cloud SQL's
  default location; naming a region other than the instance's keeps backups out of its region.
- Recordings live in a separate bucket with soft delete (`hosted_artifact_soft_delete_days`,
  default 7): a deleted object can be restored for that long.

No recovery time objective is stated here: it is what a restore drill measures. Run
`autopilot/ops/restore-drill.sh` (prints the steps; `--go` runs them). It restores a recent
point in time into a new scratch instance, waits until it serves, optionally counts the main
tables (`DRILL_PSQL=1`), prints how many minutes the restore took, and deletes the scratch
instance. It never writes to the production instance. Keep the printed line from each drill.

## Upgrade

```bash
git pull
docker compose -f docker-compose.cloud.yml up -d --build
```

On start the app creates any tables that are missing and adds, once, the columns a newer
release added to existing tables (`ADDED_COLUMNS` in `src/hotato/cloud/db.py`: each nullable or
with a default, so existing rows keep working). It never drops or changes a column. Back up
first; a release that needs more carries a migration note in the changelog.

## Security notes

Passwords: Argon2, with the policy and lockout above. Sessions: random token in an HttpOnly,
SameSite=Lax cookie (Secure over https), stored hashed, 14 days unless a workspace sets a
shorter limit or an idle timeout. A two-factor challenge in progress is a separate short-lived
cookie; a session exists only once every required factor passed. Forms carry a CSRF token bound to the session, plus an Origin
check. Login, sign-up and invite attempts are rate limited per address and per email. API tokens
and invite links are stored as SHA-256 hashes. Every project query is joined to the caller's
membership; a project that is not yours answers 404. Pages send a strict Content-Security-Policy
(no inline script) and escape all stored text.
