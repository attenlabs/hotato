# Run the team server yourself

`hotato cloud serve` runs the hotato console for a team: accounts,
organisations, roles, projects and API tokens, on a shared database. It is the
same app as `hotato ui` (the one-machine console, [LOCAL-UI.md](LOCAL-UI.md)),
installed with pip and run as one Python process.

## Install

```bash
HOTATO=X.Y.Z    # the release you install
pip install "hotato[cloud,sso,saml]==$HOTATO" \
  -c "https://raw.githubusercontent.com/attenlabs/hotato/v$HOTATO/constraints/cloud.txt"
```

Use Python 3.11 or newer for the server. On 3.9 and 3.10, pip can install some of the
packages only in older versions with known security holes.

The `cloud` extra adds the web stack and the Postgres driver (psycopg); leave out `sso`
(OpenID Connect) or `saml` if you do not need them. The file after `-c` names one exact
version of every package, the one this release is tested with, so two servers get the same
packages. Version 2.7.0 and older have no such file: leave the `-c` line out there.
`hotato cloud push` needs no extra; a CI machine can push with a plain
`pip install hotato`.

## Settings

The server reads its settings from the environment.

| Variable | Needed | What it does |
|---|---|---|
| `HOTATO_CLOUD_SECRET` | yes | at least 16 characters; encrypts stored provider keys, seals cookies and signs forms. Changing it signs everyone out. |
| `DATABASE_URL` | for a team | the database. Default `sqlite:///hotato-cloud.sqlite3` in the working directory. Postgres: `postgresql://USER:PASSWORD@HOST:5432/DB` (`postgres://` is accepted too). |
| `HOTATO_CLOUD_ARTIFACT_DIR` | no | where call recordings are kept (default `hotato-cloud-artifacts` in the working directory) |
| `HOTATO_CLOUD_PUBLIC_URL` | no | the address people open, for example `https://hotato.example.com`; alert links point under it |
| `HOTATO_CLOUD_ADMIN_TOKEN` | no | whoever enters it on `/signup` creates the first account (`HOTATO_CLOUD_ADMIN_TOKEN_FILE` reads it from a file) |
| `HOTATO_CLOUD_ALLOW_SIGNUP` | no | `true` lets anyone who reaches `/signup` create an account. Default off: people join by invite. |
| `HOTATO_CLOUD_VERIFY_EMAIL` | no | `true` makes open sign-up go through an emailed link, so a new account owns its address. Default: on when open sign-up is on and the server can send email. |

Generate a secret:

```bash
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

The remaining settings are optional:

| Variable | Default | What it does | Example |
|---|---|---|---|
| `HOTATO_CLOUD_ARTIFACT_CACHE_MB` | `0` (no bound) | With `HOTATO_CLOUD_ARTIFACT_BUCKET` set, the most megabytes of artifact files kept in the local cache; oldest files are evicted first, but never a file not yet uploaded or one used in the last two minutes. | `512` |
| `HOTATO_CLOUD_ARTIFACT_PREFIX` | empty (bucket root) | Prefix added to object names in the artifact bucket, with forward slashes; needs `HOTATO_CLOUD_ARTIFACT_BUCKET` to have any effect. | `prod` |
| `HOTATO_CLOUD_AUDIT_INGEST` | off | `true`, `1`, `yes` or `on` records high-volume machine ingest (events, test runs, transcripts, webhooks, OTLP) in the audit log; writes are always recorded. | `true` |
| `HOTATO_CLOUD_DB_MAX_OVERFLOW` | unset (SQLAlchemy's default is 10) | How many database connections a process may open beyond the pool; ignored on SQLite. | `20` |
| `HOTATO_CLOUD_DB_POOL_SIZE` | unset (SQLAlchemy's default is 5) | How many database connections each server process keeps open; add the pool and overflow and multiply by the number of processes to stay under the database's connection limit. Ignored on SQLite. | `10` |
| `HOTATO_CLOUD_EMAIL_ALERTS_PER_DAY` | `200` (`0` = no cap) | Most alert emails one organisation can send through SMTP per UTC day; after that email is skipped until the day ends and logged once. Slack, Teams, webhooks and PagerDuty are unaffected. | `50` |
| `HOTATO_CLOUD_GCS_ENDPOINT` | empty (Google's endpoint) | Base URL for the Cloud Storage JSON API, for an emulator or a different storage service; only used with `HOTATO_CLOUD_ARTIFACT_BUCKET`. | `http://127.0.0.1:4443` |
| `HOTATO_CLOUD_GCS_TOKEN` | empty (the metadata-server token) | Static access token for Cloud Storage instead of asking the metadata server for a service-account token; for local runs and tests. | `ya29.a0...` |
| `HOTATO_CLOUD_LINK_MAX_PER_HOUR` | `200` | Most sign-up and sign-in link emails the whole server sends per hour; past it the request still shows the "check your email" page, nothing is sent, and one alert is logged. | `50` |
| `HOTATO_CLOUD_LOG_FORMAT` | `text` (`json` or `text`) | `json` writes one JSON object per line, with the request id and the fields Cloud Logging and Error Reporting read. | `json` |
| `HOTATO_CLOUD_MAIL_OUTBOX` | empty (send through SMTP) | Directory that sign-in emails are written to as `.eml` files instead of being sent; for local runs and tests. Never set it on a hosted install. | `/tmp/hotato-outbox` |
| `HOTATO_CLOUD_OPEN_FIRST_SIGNUP` | off | `true` lets anyone who opens `/signup` create the first account of an install with no admin token set (a dev box, or an app run without `hotato cloud serve` on loopback). | `true` |
| `HOTATO_CLOUD_PRESIDIO_MODEL` | `en_core_web_lg` | spaCy model Presidio loads when transcript redaction uses the `presidio` engine. | `en_core_web_sm` |
| `HOTATO_CLOUD_QUERY_TOKENS` | off (deprecated) | `true` accepts a project API token in the request URL as `?token=`; by default tokens must be sent in the `Authorization` header. | `true` |
| `HOTATO_CLOUD_REDACT_ENGINE` | `auto` | Which engine masks PII in transcripts: `auto` (Presidio when installed and it loads, else `regex`), `regex`, or `presidio`. Unknown values fall back to `auto`. | `regex` |
| `HOTATO_CLOUD_REGION` | empty (line omitted) | Text, up to 40 characters, shown as "Service region" on the workspace Security page; it does not change where data is stored. | `eu-central-1` |

## Start it

```bash
export HOTATO_CLOUD_SECRET='...'
export DATABASE_URL='postgresql://hotato:...@db.internal:5432/hotato'
hotato cloud serve --host 127.0.0.1 --port 8080
```

The server creates its tables on first start, and adds any new columns when a
newer hotato starts against an older database. Without `DATABASE_URL` it uses
a SQLite file, which suits one person trying it out.

## The first account

Create it from the command line before anyone else can reach the server:

```bash
hotato cloud admin create-user you@example.com --org 'My team'
```

It asks for the password (or reads `HOTATO_CLOUD_NEW_PASSWORD` in a script)
and prints the first project's id. Run it with the same `HOTATO_CLOUD_SECRET`
and `DATABASE_URL` as the server.

While the server has no account, `serve` on a loopback address (`127.0.0.1`,
`localhost`, `::1`) lets the first visitor of `/signup` create it. A reverse
proxy on the same machine reaches that loopback address, so create the first
account (or set `HOTATO_CLOUD_ADMIN_TOKEN`) before the proxy goes live. On any
other address the first account needs the admin token or `create-user`.

## Push results to it

In a project's **Settings**, create an API token. Then, from any machine:

```bash
hotato cloud push ./hotato-output --url https://hotato.example.com \
  --project PROJECT_ID --token "$HOTATO_CLOUD_TOKEN"
```

`push` sends every `hotato.testrun.v1` and `hotato.monitorevent.v1` file under
the path and names the files it skips. `--url`, `--project` and `--token` can
come from `HOTATO_CLOUD_URL`, `HOTATO_CLOUD_PROJECT` and `HOTATO_CLOUD_TOKEN`.
It refuses to send the token over plain `http` to a host that is not local,
unless `--allow-insecure` is given.

Never put a password or token in `--url`; the token goes in `--token`. An address
with an `@`, or with a `%` in its host part, is refused before any name lookup.
Write an `@` that belongs to the path as `%40`. Without an `@`, as in
`https://SECRET/team`, `push` cannot tell a secret from a host name: it looks the
name up and prints it in the error line.

## The calls list

The Calls page filters by agent, verdict, fault, tag, period, text and the value
of a timing figure (for example slow replies at least 1). A call with no figure
for the chosen metric is left out, never counted as zero. **Download CSV** gives
every call the filters match (up to 50,000), not only the page on screen; a cell
that could run as a formula in a spreadsheet is saved as text. Select calls to
add a tag, send them to review or add them to the test set; viewers can read and
download but not change.

Lists show an agent by the name its platform gives it (Vapi and Retell list their
agents) and by its id when the platform gives none or cannot be reached. The
old 0-100 stability score is gone from every page; the Overview counts calls with
no critical incident instead.

## Behind a TLS reverse proxy

Keep `serve` on `127.0.0.1` and let a reverse proxy (nginx, Caddy, a load
balancer) terminate TLS and forward to `http://127.0.0.1:8080`. Then tell the
server what the proxy sends:

| Variable | Effect |
|---|---|
| `HOTATO_CLOUD_TRUST_PROXY=true` | the client address is the last `X-Forwarded-For` entry, and `X-Forwarded-Proto: https` marks cookies `Secure`. Set it only when every request comes through the proxy. |
| `HOTATO_CLOUD_SECURE_COOKIES=true` | always mark cookies `Secure`, whatever the request says |
| `HOTATO_CLOUD_PROXY_SECRET` | a shared secret (16+ characters) the proxy sends in `X-Hotato-Proxy-Secret`; requests that carry it are counted from `X-Hotato-Client-IP` (else `CF-Connecting-IP`) |
| `HOTATO_CLOUD_PUBLIC_URL` | the `https://` address the proxy serves |

Behind a TLS proxy, set `HOTATO_CLOUD_PUBLIC_URL` or `HOTATO_CLOUD_TRUST_PROXY=true`
before you update. Sign-in and every other form compare the scheme, host and port
of the browser's `Origin` with the address the server sees. Without either setting
the server sees `http`, the browser sends `https`, and every form answers 403
"cross-origin form post refused". With `HOTATO_CLOUD_TRUST_PROXY=true` the proxy
must also pass on `X-Forwarded-Proto: https` and the original `Host`.

The client address is what the rate limit (`HOTATO_CLOUD_RATE_LIMIT_PER_MIN`)
and the audit log record.

## SAML sign-on

```bash
pip install 'hotato[saml]'
```

The `saml` extra adds python3-saml and xmlsec (both ship wheels). Without it
the server starts as usual and the SAML page says which extra to install.

An organisation owner opens Security and data, then "Set up SAML 2.0 sign-on".
The page shows hotato's entity id and the address to send responses to, and its
metadata once the settings are saved. The owner enters the identity provider's entity id, sign-on address
and certificate, or pastes or uploads its metadata XML. hotato never fetches
metadata from an address. A test sign-on has to pass before SAML can be turned
on or required. One sign-on method can be on at a time: OpenID Connect or SAML.

Set `HOTATO_CLOUD_PUBLIC_URL` to the `https://` address people use. The
entity id, the response address and the checks on destination and recipient
are built from it. The provider's response is posted from the provider's
site, so the cookie that ties it to the browser is `SameSite=None` and needs
https.

Who may join, which email domains count, required sign-on, roles, removed
members and people deactivated through SCIM follow the OpenID Connect rules.
Requiring SAML ends the open sessions of people on the verified domains who
signed in another way; owners keep their password. The provider must sign the assertion;
a signed response alone is refused. Sign-on started at the provider is off
until the owner turns it on. Each assertion is accepted once; the record is in
the database, so a restart or a second server does not forget it. Clock skew
is one minute.

A SAML session lasts at most 24 hours. It is shorter when the provider sends an
earlier `SessionNotOnOrAfter` or the workspace's sign-in policy is shorter.
hotato cannot ask a SAML provider whether a person still has access, so someone
removed at the provider can keep an open session until then; remove or
deactivate them in hotato, or through SCIM, to end it at once. Turning SAML off,
removing it or moving it to another provider ends every session it opened, the
owner's own included. The same holds for OpenID Connect. An owner who only signs
in that way sets a password on the account page first; `hotato cloud admin
reset-user EMAIL --set-password` on the server is the way back in.

To change the provider's certificate, save the new one. The old one stops at
once and every session SAML opened ends. For a planned change, enter the number
of days (up to 30) to accept both; sessions then stay open. "Stop accepting it
now" ends that time early and ends every session SAML opened.

Removing an email domain from a workspace ends the sessions its sign-on opened
for people on that domain. From then on neither its provider nor its directory
(SCIM) can open, rename or activate an account on that domain; the directory can
still take the person out of this workspace. The people stay members until then
or until you remove them on the members page. To give people new addresses,
rename them in the directory before you remove the old domain.

Sign-up does not prove who owns a mailbox unless `HOTATO_CLOUD_VERIFY_EMAIL` is on. So when a first single sign-on (SAML
or OpenID Connect) or the directory (SCIM) names an address that already has an
account here, and that account is not a member of the workspace, the account
loses its password, second factor, linked sign-ons and open sessions. From then
on the person signs in through the provider. A member keeps the password.
The API tokens and unused invitations made with the account go too.
The same happens the first time somebody signs in with an emailed link to an
account that has a password and no second factor: the link proves they own the
mailbox, and the account page lets them set a new password. An account with a
second factor is still asked for it and loses nothing. An account whose owner
has proved the address once is never reset again. A password login that was
already under way at that moment is refused.

An invitation names one email address, works once, and is accepted only with
that address. Whoever holds the link can open the account, so send the link to
that mailbox and nowhere else. Invitations made before 2.6.1 have no address
and no longer work: send them again.

If a second factor that is not theirs locks a person out, or an account may be
in the wrong hands, reset it on the server:

```bash
hotato cloud admin reset-user person@example.com
```

That removes the password, second factor, open sessions, linked sign-ons, API
tokens and unused invitations of the account. It stays in its workspaces. On a
server without email or single sign-on, add `--set-password`.

After an upgrade, list what deserves a look:

```bash
hotato cloud admin check-accounts
```

It names accounts with a password that also came in by single sign-on, SCIM or
an emailed link and whose owner never proved the address, and API and SCIM tokens whose maker left or is no longer an
owner. It changes none of them. It exits 0 when it lists nothing, 1 when it
lists something and 2 when it could not look, for example because the database
has no accounts: set `DATABASE_URL` as the server has it. It cannot see who is
behind an account that joined by invitation, so also read the list of members of
each workspace. Upgrading does not remove a person who is already in.

When a person is removed, deactivated, deleted or stops being an owner, the API tokens they made in
the workspace's projects are revoked, and the unused invitations to it that they made or
that name their address are deleted. Make a new token first for a job that still needs one. A SCIM token belongs to the workspace and stays; replace it on
the Security page when the owner who made it leaves.

An email address whose part before the @ is in an unusual form, such as with a
full-width letter, a comma or an invisible character, is refused at sign-on, in SCIM user
names, at sign-up and on invitations. It is not read as the plain address, which
could be another person's. Letters of other scripts are accepted, also those that
look like a Latin letter: such an address is a separate account.

Starting a sign-on is never refused for being one too many, so nobody can lock out
the others at their address; the oldest unfinished ones are dropped. Responses that nobody here asked for and that fail are written to the
audit log up to 20 times in 15 minutes for one address; a good one always signs
its person in. The audit log names each change: `saml.turned_on`,
`saml.required`, `saml.made_optional`, `saml.turned_off`, `saml.deleted`,
`saml.certificate_replaced`, `saml.certificate_added` and
`saml.provider_changed`.

SAML uses three tables (`saml_connections`, `saml_requests`,
`saml_assertions_seen`), which a newer hotato adds to an older database on
start. Sign-on is by the HTTP-Redirect binding to the provider and the
HTTP-POST binding back.

## Scheduled work

Production monitors, scheduled test sets, webhook retries and queued test runs
run when the worker runs. Start it every minute from cron or a systemd timer,
with the server's environment:

```bash
python -m hotato.cloud worker
```

## Deletion and retention

Schedule this **separately**, once a day, with the server's environment and
access to the same database and artifact folder. Neither `serve` nor the
minute worker runs it for you:

```bash
python -m hotato.cloud.retention
```

Use `--dry-run` for retention counts only (not scheduled project or workspace
deletions). Under **Security and data**, set 1 to 3650 days or leave a field blank
for no separate limit. A pass per workspace selects up to 500 of each kind,
oldest first, and tries up to 500 queued file removals. Related rows go with
their parent. Run again to work through a backlog. Check the exit status:
file failures can need another pass even when rows are already gone.

- Call age uses start time, or scoring time if missing. Calls take their
  recordings, transcripts, comments, tags, traces, linked alerts and reviews
  (including fixtures) with them. Recording and transcript limits can remove
  those separately while leaving the call and scores.
- Run age uses receipt time. Queued and running simulations wait. Cases,
  reviews and simulation recordings go with the run.
- Call and run retention does **not** remove billing usage (including call IDs),
  project issue decisions, pinned contracts (including copied audio and source
  labels), or the audit log. Removing sample calls also leaves pins in place.
  Remove the pins separately if you need those copies gone.

Export before scheduling deletion. A project closes immediately and drops
out of workspace exports. An owner can cancel on **Security and data** during
`HOTATO_CLOUD_DELETE_GRACE_DAYS` (default 7). The next purge after that deletes
project rows and artifacts, except files still shared. Workspace deletion
includes all projects, tokens, invitations and memberships. It ends member
account sessions and this workspace's SSO sessions, not other workspaces'
SSO sessions or the accounts themselves. Keep the artifact folder private to
hotato, with no symlinks. Backups, downloads, provider copies and previously
sent reports are outside this job. A client's report path isn't a server file.

The append-only audit chain survives. It retains times, action, status,
workspace and actor IDs, target metadata (including route IDs, changes and
deletion counts), and hashes. New download entries omit query strings.
Workspace deletion pseudonymises stored actor labels and clears IP and user
agent in the separate audit personal-data records. Owners can also set an
age for this. It cannot rewrite older immutable entries or their targets.

## Scheduled reports

A project owner can set up a daily or weekly report on the project's Reports
page: the calls scored and not scored, the main faults with counts out of the
calls scored, what changed against the period before, and a link to the calls
behind each number. It is counted from the stored calls; no model writes it.
Pick the hour and time zone (a weekly one also a day), the agents (none ticked
means all), the people on the team who get the email (none ticked means the
whole team) and, if you like, a Slack incoming-webhook address. A report can
be previewed, sent now, paused and deleted.

- It is sent by the worker (the `reports` phase of `python -m hotato.cloud
  worker`), so the worker must run, as under Scheduled work below.
- Email needs the same mail settings as sign-in links and alerts:
  `HOTATO_SMTP_HOST` and `HOTATO_SMTP_FROM` (and `HOTATO_SMTP_USER` and
  `HOTATO_SMTP_PASSWORD` if the mail server asks for a login). Set
  `HOTATO_CLOUD_PUBLIC_URL` so the links in the message open from anywhere.
  Without mail settings the page says so and a report can go to Slack only.
- The Slack address is kept encrypted and checked like an alert webhook: when
  `HOTATO_CLOUD_PRIVATE_TARGETS` is off, a loopback or private-network host is
  refused.
- Two workers do not send the same period twice, and people who already got it do
  not get it again after a restart. One case is left: if the worker stops after
  the mail server or Slack took a message and before hotato noted that down,
  the same report arrives there twice. After a long time down, only the latest
  period is sent. A send that fails is tried again after 5, 15 and 45 minutes, four
  tries in all, and the reason shows on the page.
- The hour follows the clock of the time zone, so it stays at the same local
  hour across summer and winter time changes.
- The email list is checked at every send: a person who has left the team, or
  lost access to the project, gets nothing more.
- With fewer than 10 scored calls in either period the report says there are
  too few calls to compare and shows no change.

## The demo organisation

`/demo` opens one organisation read-only, without an account. Fill it with
example data from the recordings bundled with hotato. Start the server once before, so
that the database has all its tables:

```bash
HOTATO_CLOUD_DEMO_ORG=demo python -m hotato.cloud.demoseed
```

Use the server's `HOTATO_CLOUD_SECRET` and `DATABASE_URL`. The command creates
the organisation `demo` and prints a summary. Set `HOTATO_CLOUD_DEMO_ORG=demo`
on the server too. Without this setting, `/demo` answers 404.

**Choose a new, dedicated ID.** An exact ID can also select an existing
organisation with no members. Treat **all** its projects and recordings as
public, including any that predate the seed. A name alone cannot select an
unseeded organisation. The seeder refuses workspaces with regular members,
workspaces pending deletion and conflicts with the reserved demo account.
It will not move that account from another workspace.

The demo needs the seeded viewer as its only member, and that viewer must
belong only to this workspace. Otherwise `/demo` answers 404. Re-running the
command refreshes the example rows in one database transaction. Each local
recording is replaced as a complete file. If you use an artifact bucket,
publishing the recordings is a separate step after the database commit.

## Issues

The Issues page lists faults that keep happening, one line for each agent and
fault: the agent talked over the caller, kept talking when the caller cut in,
went silent for a long time, or kept the caller waiting for a reply. Each line shows how many calls
had the fault out of how many were scored, when it was first and last seen, the
last eight weeks as bars, and links to the calls with the second the fault
happened.

Nothing is copied: the list is worked out from the stored calls each time it
opens, so a deleted call drops out of the count at once. A call whose recording
could not be measured is not counted as clean; the page shows how many were not
scored.

An owner or member can mark an issue open, acknowledged or resolved, with an
optional note. The page keeps who set it and when. A resolved issue opens
again by itself when the fault appears in a call that started after it was
resolved, and says so. A viewer can read issues but not change them. Filter by
state, agent, fault and call dates; sort by calls affected, last seen or first
seen. The state lives in one small table, `issue_states`, which a newer hotato
adds to an older database on start.

## Back up

A backup has four parts. Without one of them a restore is not complete.

| Part | Where it is |
|---|---|
| The database | the file or server that `DATABASE_URL` names |
| The recordings | `HOTATO_CLOUD_ARTIFACT_DIR`, or the bucket `HOTATO_CLOUD_ARTIFACT_BUCKET` names |
| The server secret | `HOTATO_CLOUD_SECRET` |
| The hotato version | `hotato --version` |

**Keep the secret.** It encrypts the saved platform keys, the single sign-on
secret, alert addresses and second factors. With another secret the server
starts, but nobody can read those values again, and people with a second factor
cannot sign in. Keep it in a password manager, apart from the backup: whoever
has both can read the platform keys.

Stop the server and the timers that run the worker and the retention job, so the
database and the recordings belong together. Then, on SQLite:

```bash
B=/backup/hotato-$(date +%F)
umask 077 && mkdir -p "$B"
python -c 'import sqlite3, sys; sqlite3.connect(sys.argv[1]).backup(sqlite3.connect(sys.argv[2]))' \
  hotato-cloud.sqlite3 "$B/hotato-cloud.sqlite3"
cp -a hotato-cloud-artifacts "$B/artifacts"
hotato --version > "$B/version.txt"
```

On PostgreSQL, use this in place of the `python -c` command (`pg_dump` has to be at
least as new as the server):

```bash
pg_dump --format=custom --file="$B/hotato.dump" "$DATABASE_URL"
```

Start the server and the timers again. The commands read the folder the server
runs in; use your own paths if you set `HOTATO_CLOUD_ARTIFACT_DIR` or another
database file. A backup holds call recordings. Calls that you or a retention policy
delete later are still in it, so delete old backups too.

## Restore

Install the version in `version.txt`. Restore beside what is there, and delete the
old data only when the restored server works.

SQLite:

```bash
mkdir restored && cd restored
cp "$B/hotato-cloud.sqlite3" hotato-cloud.sqlite3
cp -a "$B/artifacts" hotato-cloud-artifacts
export DATABASE_URL=sqlite:///hotato-cloud.sqlite3
export HOTATO_CLOUD_ARTIFACT_DIR="$PWD/hotato-cloud-artifacts"
```

PostgreSQL, into a new empty database (`ADMIN_URL` names the same server with a
user who may create databases):

```bash
mkdir restored && cd restored
psql "$ADMIN_URL" -c 'CREATE DATABASE hotato_restored OWNER hotato'
export DATABASE_URL='postgresql://hotato:...@db.internal:5432/hotato_restored'
pg_restore --no-owner --exit-on-error --dbname="$DATABASE_URL" "$B/hotato.dump"
cp -a "$B/artifacts" hotato-cloud-artifacts
export HOTATO_CLOUD_ARTIFACT_DIR="$PWD/hotato-cloud-artifacts"
```

Set `HOTATO_CLOUD_SECRET` to the secret the backup was made with. Then run the check
below before you start the server for everybody.

What was stored after the backup is gone. Accounts, tokens and memberships are as they
were then: remove again whoever you removed since. A scheduled report that went out
after the backup can be sent again.

## Test a backup

Do this from time to time, on another machine or in another folder. Restore as above, do
not start the worker, and leave the mail settings out, so that the copy sends nothing.
Save this as `check_restore.py`:

```python
"""Can this server read its saved secrets, and is every recording there?"""
import os
from sqlalchemy import select
from hotato.cloud import app, db
from hotato.cloud.config import Settings
from hotato.cloud.security import Vault

settings = Settings.from_env()
engine = db.engine_for(settings)
vault = Vault(settings.secret)
found = {"secrets": 0, "recordings": 0}
bad = {"secrets": 0, "recordings": 0}
with engine.connect() as conn:
    for table in db.Base.metadata.sorted_tables:
        for column in table.columns:
            secret = column.name.endswith("_enc")
            if not secret and column.name not in ("audio_path", "bundle_path"):
                continue
            for value in conn.scalars(select(column).where(column.is_not(None), column != "")):
                kind = "secrets" if secret else "recordings"
                found[kind] += 1
                try:
                    ok = bool(vault.decrypt(value)) if secret else os.path.exists(
                        os.path.join(settings.artifact_dir, value))
                except ValueError:
                    ok = False
                bad[kind] += not ok
for kind in found:
    print(f"{kind}: {found[kind]} in the database, {bad[kind]} cannot be read")
raise SystemExit(1 if any(bad.values()) else 0)
```

```bash
python check_restore.py
HOTATO_CLOUD_BACKGROUND=queue hotato cloud serve --port 8099
```

The first command has to end with `0 cannot be read` on both lines. On the second, open
`http://127.0.0.1:8099`, sign in and play one recording. With a bucket for the recordings
the script counts them as missing, because it looks only at the folder.

## Upgrade

1. Read the changes in [CHANGELOG.md](../CHANGELOG.md), also "After the update" where there is one.
2. Make a backup, as above. A newer hotato changes the database when it starts.
3. Stop the server and the timers, install the new version as under Install, and start it again.
4. Run `hotato cloud admin check-accounts`.

### If the upgrade stops halfway

The server finishes the database upgrade before it takes requests. Some
changes may already be saved when it stops. Leave the timers off, fix the
cause of the error and start the **new** version again. It adds any missing
tables and columns and finishes marking accounts with a proved email address.
If you need to go back, restore the backup as described below.

On SQLite, an older version could leave the audit log table without one or
both of the triggers that prevent edits and deletions. **Startup repairs
missing triggers automatically**, without replacing the table or its entries.
If SQLite refuses the repair, the server does not start. The repair cannot
recover entries already changed or lost. Open **Audit log** in each workspace
to check the hash chain of the entries you have.

## Go back to the version before

Use the backup you made before the upgrade. Older versions are not tested with a
database that a newer one has changed. Stop the server and the timers, install the older
version (`pip install 'hotato[cloud]==X.Y.Z'` with the number in `version.txt`), restore as
above, and start it. Only the latest version gets security fixes
([SECURITY.md](../SECURITY.md)), so upgrade again as soon as you can.

## Request and workspace limits

Set these environment variables on each server, then restart it. The new
size, row, time and workspace settings take positive whole numbers. The
request rate limit is **off by default**. Behind a shared proxy, configure
trusted client addresses as described above before turning it on, or every
user shares one limit. Anonymous demo reads count too.

| Variable | Default | What happens at the limit |
|---|---:|---|
| `HOTATO_CLOUD_RATE_LIMIT_PER_MIN` | 0 (off) | Per process per token or client IP. Behind a reverse proxy, set `HOTATO_CLOUD_TRUST_PROXY` or `HOTATO_CLOUD_PROXY_SECRET` first, or every user shares one bucket. HTTP 429, “Too many requests”, `Retry-After`. Set 0 to disable. Health and static files are exempt. Token traffic also has a 4× address limit. |
| `HOTATO_CLOUD_RATE_LIMIT_BURST` | same as rate | Token bucket capacity; 0 uses the rate. |
| `HOTATO_CLOUD_MAX_BODY_BYTES` | 8388608 | HTTP 413 “body larger than … bytes”. Includes forms, multipart overhead, webhook raw bytes and SCIM. The recording upload below has its own limit. |
| `HOTATO_CLOUD_MAX_QUERY_BYTES` | 16384 | Encoded query string; HTTP 414 “query larger than … bytes”. |
| `HOTATO_CLOUD_MAX_SCAN_ROWS` | 100000 | HTTP 413 for a larger calls date window **before** text, agent, verdict or metric filtering, overview week, dashboard period including comparisons, alert history, audit verification combined cases of two compared runs, or total repeat outcomes in one run. Narrow the dates where possible. |
| `HOTATO_CLOUD_MAX_EXPORT_ROWS` | 100000 | HTTP 413 instead of a partial download. Calls CSV also has a hard 50000 candidate limit before metric filtering. Workspace ZIP counts table rows and comments across projects; project count is checked separately. Also limits scenario ZIP, CI contract count, audit download and total personal JSON list entries. Also bounds the number of source files in a ZIP separately from its row count. |
| `HOTATO_CLOUD_MAX_EXPORT_BYTES` | 536870912 | HTTP 413 “export exceeds row or byte limit”. CSV, audit and personal JSON bytes, or ZIP payload before compression (including nested contract source files); not ZIP overhead. |
| `HOTATO_CLOUD_MAX_SCENARIOS` | 2000 | Saved cases per project, including probes. HTTP 409 on creation or a batch that would exceed it; 413 on listing an already larger project. Import still accepts at most 200 cases and 500000 bytes per selection. |
| `HOTATO_CLOUD_MAX_ACTIVE_RUNS` | 8 | Workspace queued/running console tests. HTTP 429 on another manual launch, including onboarding and saved scenarios. |
| `HOTATO_CLOUD_MAX_ACTIVE_WEBHOOKS` | 100 | Workspace queued/running webhook jobs including waiting retries. HTTP 429 on admission of a new call; retry later. Already queued calls are acknowledged. |
| `HOTATO_CLOUD_MAX_ISSUES_PER_HOUR` | 60 | Per workspace in the preceding hour, separately for invitations, SCIM tokens and project API tokens (including rotations). HTTP 429; wait before issuing more. |
| `HOTATO_CLOUD_MAX_ACTIVE_EXPORTS` | 4 | Concurrent ZIP, CSV, audit download and personal JSON requests per process, through the last send. HTTP 429 “too many active exports”, retry after 5 seconds. |
| `HOTATO_CLOUD_MAX_CASE_REPEATS` | 100 | HTTP 413 before accepting or expanding more repeats per case (declared, passed or actual). Applies to pushed runs and stored results. Console repeats still stop at 10. |
| `HOTATO_CLOUD_MAX_ACTIVE_UPLOADS` | 4 | Concurrent recording uploads per process, including multipart parsing. HTTP 429 “too many active recording uploads”, retry after 5 seconds. |
| `HOTATO_CLOUD_MAX_UPLOAD_AUDIO_SECONDS` | 7200 | Combined duration of new recordings in one upload, including WAV. HTTP 413 “recording upload exceeds audio duration limit”. |
| `HOTATO_CLOUD_MAX_DECODE_SECONDS` | 30 | Total ffmpeg time for one recording upload. HTTP 408 “recording decode time limit exceeded”. |
| `HOTATO_CLOUD_MAX_DECODED_BYTES` | 134217728 | Each converted WAV must be smaller; HTTP 413 rather than scoring a prefix. Native WAV needs no conversion. |

Recording uploads still allow 10 files, 100 MiB each, 250 MiB total including
multipart overhead. If a monitor already holds the project lease, an upload gets
409 “project is scoring another recording; retry later” rather than waiting
for lease expiry. Earlier files in a batch may already have been scored if a
later conversion fails. Playback streams stored WAV files. For large exports
choose one project, omit audio or shorten the CSV date range. Web exports spool to temporary files above 1 MiB so a limit error can be returned before a
successful download starts. Provide space for concurrent exports and uploads.

These are admission checks, not storage quotas, database statement timeouts or
limits on all processes combined. Index scans, counts, individual large JSON
values and audio analysis still cost work. Use retention, disk monitoring,
edge rate and concurrency limits and separate queue workers on shared installs.

The password signup form also checks 10 attempts per client address per
hour (429 “Too many sign-ups”). Password login checks 20 failures per
address or 8 per email in 15 minutes (429 “Too many sign-in attempts”).
These checks are independent of the request bucket. Cleanup on an attempt
removes at most 100 expired attempt rows.
