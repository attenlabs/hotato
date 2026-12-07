> Retired: this page documents a command that goes in the next release. See [RETIRED.md](../RETIRED.md).

# Self-host hotato in your own cloud / VPC

hotato ships two things you can run on infrastructure you control:

- **The console** (`hotato cloud serve`): the team web app for agents, test
  runs, scored production calls with their two-channel timelines and incident
  markers, alert rules and connections. `docker compose up` starts it with
  Postgres and a seeded demo workspace. One-click configs cover Render,
  Railway and Fly, and a Helm chart covers Kubernetes. See [`CLOUD.md`](../CLOUD.md)
  for what the console does.
- **The evidence workspace** (`hotato serve`): the read-only, token-authenticated
  view over the registry and content-addressed evidence store, offline by
  default. It runs from the same compose file behind the `workspace` profile;
  see [Evidence workspace](#evidence-workspace-hotato-serve).

---

## Console with Docker

Needs Docker Engine 24+ and the Compose v2 plugin, v2.24+. From a fresh clone:

```bash
git clone https://github.com/attenlabs/hotato
cd hotato
docker compose up
```

Port 8080 taken? `HOTATO_PORT=8081 docker compose up`.

Compose builds the console image from this checkout (`Dockerfile.cloud`),
starts Postgres, seeds the demo workspace, and prints where to go:

```text
hotato console
  Open:     http://localhost:8080
  Demo:     http://localhost:8080/demo  (read-only, no sign-in)
  Sign in:  admin@hotato.local
  Password: <generated>  (stored in /var/lib/hotato/hotato_admin_password)
```

Add `-d` to run it in the background; `docker compose logs console` prints the
same lines again. Sign in with that account: it owns its own organisation
(`Workspace`, one `Default` project) and can open the demo organisation
read-only from the home page.

On the first start, the `Default` project gets copies of the demo's failing
calls, recordings included, tagged `sample`. They are the owner's to change:
open one from Calls, press **Add to test set**, then **Run test set** on the
test set page, and the pinned failure re-measures as a CI contract. **Remove
sample data** on the Calls page deletes the copies and their recordings
(contracts already pinned stay); a later start does not copy them again. The
demo organisation itself stays read-only.

Calls of your own arrive through a connection (Settings > Connections, then
**Pull calls now**) or from your machine: create a push token under Settings >
API tokens, then run `hotato cloud push ./out --url <console URL> --project
<project id> --token <token>`.

What runs:

| Service | What it is |
|---|---|
| `secrets` | One-shot: generates the Postgres password into the `hotato-secrets` volume (the `POSTGRES_PASSWORD` from `.env` instead, when set) |
| `db` | Postgres 16; no published port, reachable on the compose network only |
| `console` | The console behind `deploy/cloud-start.py`; published on `127.0.0.1:8080` |

The start script (the image entrypoint) does the same on every host: it reads
each setting from its variable or a `<NAME>_FILE`, generates the console secret
and the first sign-in's password once into `HOTATO_STATE_DIR` when they are not
given, waits for the database, creates any missing tables, seeds (or refreshes)
the demo organisation with `hotato.cloud.demoseed`, creates the first sign-in
(copying the demo's failing calls into its project the first time), prints the
lines above, and starts `hotato cloud serve`.

The demo workspace comes from the recordings bundled with hotato and goes
through the console's own scoring path with no network: two projects (a Vapi
line and a Retell line), production calls over the last 30 days with their
measured timing and fired alerts, two persona test runs with recordings and
timelines, and a red-team run. Each start moves its dates up to the current
hour; the row counts stay the same, and no other project is touched. The
demo account has no password: `/demo` opens it read-only, and every write from
a demo session is refused.

### Settings

Every setting is optional. Copy the example and edit it:

```bash
cp deploy/hotato.env.example .env
chmod 0600 .env
docker compose up -d
```

| Variable | Default | Meaning |
|---|---|---|
| `HOTATO_PORT` | `8080` | Host port, bound to `127.0.0.1` |
| `HOTATO_ADMIN_EMAIL` | `admin@hotato.local` | The first sign-in, created once. Set it to an existing account's email to create none |
| `HOTATO_ADMIN_PASSWORD` | generated | Used only when that account is created |
| `HOTATO_CLOUD_SECRET` | generated | Encrypts saved provider keys; keep it with your backups |
| `POSTGRES_PASSWORD` | generated | Read by Postgres only when it first creates its data directory |
| `DATABASE_URL` | the bundled Postgres | An external Postgres (`postgresql://user:pw@host:5432/db`) |
| `HOTATO_SEED_DEMO` | `true` | Seed or refresh the demo organisation on every start |
| `HOTATO_CLOUD_DEMO_ORG` | `demo` | The organisation `/demo` opens; empty (with `HOTATO_SEED_DEMO=false`) turns `/demo` off |
| `HOTATO_CLOUD_TRUST_PROXY`, `HOTATO_CLOUD_PUBLIC_URL` | off, unset | Behind a TLS-terminating proxy: trust its headers, and the URL alerts link to |
| `HOTATO_CLOUD_IMAGE` | `hotato-cloud:local` | `ghcr.io/attenlabs/hotato:cloud` runs the published image instead of a local build |

Every other console variable in [`CLOUD.md`](../CLOUD.md#environment-variables)
(SMTP, plans, body limit) passes through from `.env` as well.

Add teammates from Settings with an invite link, or create an account inside
the container. `hotato-console exec` runs a command with the same settled
settings the console uses:

```bash
docker compose exec console hotato-console exec hotato cloud admin create-user someone@example.com
```

Put a TLS-terminating reverse proxy in front for anything beyond your own
machine, and set `HOTATO_CLOUD_TRUST_PROXY=true` and `HOTATO_CLOUD_PUBLIC_URL`.

### Background work

Pulls, test-set runs and end-of-call webhook calls run as background jobs
inside the console process (up to four at a time), stored in the database so a
restart loses none of them. One pull and one test-set run can be in flight per
project, each member can start 6 of them in 10 minutes, and the test set keeps
its newest 200 runs. A webhook call whose recording is not ready is tried
again over 30 minutes, then stored unscored. With plans on, a scheduled
scenario run at the plan limit is skipped and listed on the Tests page. Details:
[`CLOUD.md`](../CLOUD.md#background-jobs-and-limits).

Schedule `python -m hotato.cloud monitor-tick` every 5 minutes (cron, a
Kubernetes CronJob, a Cloud Run job) for the scheduled monitor; the same tick
also runs any job a restart left waiting.

Point Vapi and Retell end-of-call webhooks at
`https://<host>/p/<project-id>/ingest/<vapi|retell>` and send the project API
token in an `Authorization: Bearer` header. A `?token=` query parameter also
works and is removed from the console's access log, but a proxy in front may
log it.

### Advanced: pass every secret by hand

`docker-compose.cloud.yml` remains for installs that pass every secret by hand
(`HOTATO_CLOUD_SECRET` and `POSTGRES_PASSWORD` exported, no demo seed, the
first visit to `/signup` creates the first account):

```bash
export HOTATO_CLOUD_SECRET=$(python3 -c "import secrets; print(secrets.token_urlsafe(48))")
export POSTGRES_PASSWORD=$(python3 -c "import secrets; print(secrets.token_urlsafe(24))")
docker compose -f docker-compose.cloud.yml up -d --build
```

---

## Console on Render

`render.yaml` is a Render Blueprint: a Docker web service built from
`Dockerfile.cloud`, a Render Postgres database wired in as `DATABASE_URL`,
generated `HOTATO_CLOUD_SECRET` and `HOTATO_ADMIN_PASSWORD`, and the demo seed.

1. In the Render dashboard choose **New > Blueprint** and pick your fork of
   this repository.
2. Apply. The deploy log prints the URL, the `/demo` link and the sign-in.
   The password is the service's `HOTATO_ADMIN_PASSWORD` variable
   (Environment tab).

Recordings of console test runs live on the instance's disk and are replaced
on each deploy (the demo's are re-seeded on start). Attach a Render disk and
set `HOTATO_CLOUD_ARTIFACT_DIR` to a directory on it to keep them.

---

## Console on Railway

`railway.json` builds `Dockerfile.cloud` and gates each deploy on `/healthz`.

1. **New Project > Deploy from GitHub repo**, pick your fork.
2. Add a database: **+ New > Database > PostgreSQL**.
3. On the hotato service, set the variables:

   ```text
   DATABASE_URL=${{Postgres.DATABASE_URL}}
   HOTATO_CLOUD_SECRET=<48 random characters>
   HOTATO_ADMIN_PASSWORD=<a password, 10+ characters>
   HOTATO_SEED_DEMO=true
   HOTATO_CLOUD_TRUST_PROXY=true
   ```

   Generate the secret with
   `python3 -c "import secrets; print(secrets.token_urlsafe(48))"`.
4. **Settings > Networking > Generate Domain**. The deploy log prints the URL
   (from `RAILWAY_PUBLIC_DOMAIN`), the `/demo` link and the sign-in.

---

## Console on Fly.io

`fly.toml` builds `Dockerfile.cloud`, serves on port 8080 behind Fly's TLS
proxy with a `/healthz` check, and turns on the demo seed.

```bash
fly launch --copy-config --no-deploy --name <your-app>
fly postgres create --name <your-app>-db
fly postgres attach <your-app>-db --app <your-app>      # sets DATABASE_URL
fly secrets set --app <your-app> \
  HOTATO_CLOUD_SECRET=$(python3 -c "import secrets; print(secrets.token_urlsafe(48))") \
  HOTATO_ADMIN_PASSWORD=$(python3 -c "import secrets; print(secrets.token_urlsafe(16))")
fly deploy --app <your-app>
fly logs --app <your-app>       # the URL, the /demo link and the sign-in
```

As on Render, test-run recordings live on the machine's disk; mount a Fly
volume and point `HOTATO_CLOUD_ARTIFACT_DIR` at it to keep them.

---

## Console on Kubernetes (Helm)

The chart in `deploy/helm/hotato` runs the console as a Deployment with a
Service, an optional Ingress, and either a single-instance Postgres
StatefulSet in the release or an external database. It needs no chart
repository and no dependency download.

```bash
helm install hotato ./deploy/helm/hotato
kubectl port-forward svc/hotato 8080:80      # then http://localhost:8080
```

The install notes print the URL, the `/demo` link, the sign-in and the
command that reads its password from the chart's Secret. Common values:

```bash
# behind an ingress controller, with TLS
helm install hotato ./deploy/helm/hotato \
  --set ingress.enabled=true --set ingress.className=nginx \
  --set ingress.hosts[0].host=hotato.example.com \
  --set ingress.hosts[0].paths[0].path=/ \
  --set ingress.hosts[0].paths[0].pathType=Prefix \
  --set ingress.tls[0].hosts[0]=hotato.example.com \
  --set ingress.tls[0].secretName=hotato-tls

# an external Postgres instead of the bundled one
helm install hotato ./deploy/helm/hotato \
  --set postgresql.enabled=false \
  --set externalDatabase.existingSecret=hotato-db --set externalDatabase.existingSecretKey=url

# keep test-run recordings on a volume
helm install hotato ./deploy/helm/hotato --set persistence.enabled=true
```

The console secret, the first sign-in's password and the Postgres password
are generated on install and kept on every `helm upgrade` (the chart reads
them back from its Secret with `lookup`). Tools that render without cluster
access (`helm template`, Argo CD, Flux) cannot read them back and would
generate new ones on every sync: create the Secret yourself and set
`secrets.existingSecret` there. Back up the Secret before `helm uninstall`;
the Postgres volume outlives the release and keeps the old password. Turning
the ingress on also turns on `HOTATO_CLOUD_TRUST_PROXY` and sets the public
URL from the first host. Keep `replicaCount: 1` with the demo seed on (every
replica seeds on start).

---

## Upgrade the console

On start the console creates any missing tables and adds the columns a newer
release lists; it does not rewrite existing data. Back up first (below).

```bash
# Docker
git pull                         # or check out the release tag you want
docker compose up -d --build

# Helm
helm upgrade hotato ./deploy/helm/hotato --reset-then-reuse-values
```

Render and Railway redeploy on each push to the tracked branch; on Fly run
`fly deploy`. Generated secrets survive an upgrade: they live in the
`hotato-state` volume (Docker) or the chart's Secret (Helm).

Moving from `docker-compose.cloud.yml` to the default stack: put the same
`POSTGRES_PASSWORD` and `HOTATO_CLOUD_SECRET` in `.env`, and set
`HOTATO_ADMIN_EMAIL` to your existing owner's email. The default stack's
database volume is `hotato_hotato-cloud-db`, the name the old file used when
run from a directory named `hotato`.

---

## Back up the console

Everything is in Postgres, plus the console secret and test-run recordings in
the `hotato-state` volume. Saved provider keys cannot be decrypted without
the secret, so back it up with the database.

```bash
# database
docker compose exec -T db pg_dump -U hotato hotato > hotato-console.sql
# secret, first sign-in password, recordings
docker run --rm -v hotato_hotato-state:/state -v "$PWD":/backup alpine \
  tar czf /backup/hotato-state.tgz -C /state .
```

Restore into a fresh stack:

```bash
docker compose up -d db
docker compose exec -T db psql -U hotato hotato < hotato-console.sql
docker run --rm -v hotato_hotato-state:/state -v "$PWD":/backup alpine \
  sh -c "cd /state && tar xzf /backup/hotato-state.tgz && chown -R 10001 /state"
docker compose up -d
```

On Kubernetes:

```bash
kubectl exec statefulset/hotato-postgresql -- pg_dump -U hotato hotato > hotato-console.sql
kubectl get secret hotato -o yaml > hotato-secret.yaml      # store it like a password
```

Render, Railway and Fly Postgres take their own scheduled backups; keep a copy
of `HOTATO_CLOUD_SECRET` with them.

---

# Evidence workspace (`hotato serve`)

Run the conversation-QA evidence workspace on infrastructure you control.
Call audio, transcripts, traces, and evaluations stay on your machine; the
workspace binds a local port and stops there. It sits behind the `workspace`
compose profile: pass `--profile workspace`, or put
`COMPOSE_PROFILES=workspace` in `.env` and every `docker compose` command below
includes it. This part covers: build, bring up, connect your calls, add a
local judge, back up, upgrade.

The stack is small on purpose:

- **hotato**: the `pip`-installable package. A stdlib-only core, runtime
  dependency list empty, so the default image needs no network and no
  third-party package to run it.
- **`hotato serve`**: the token-authenticated workspace (calls, trends, the
  review queue, suite health, failure clusters, failure records, release
  readiness, plus scenario-matrix and conversation-inspector drill-ins; two
  write routes, pinning a call to a contract and recording a review label). See [`docs/WORKSPACE.md`](../WORKSPACE.md).
- **Ollama** (optional): a local model judge scoring a transcript against
  criteria you write, opt-in behind a compose profile; the default stays local.

---

## Prerequisites

- Docker Engine 24+ and the Docker Compose v2 plugin, v2.24+ (`docker compose`,
  not the legacy `docker-compose`; the optional `env_file` uses the long-form
  `required:` field added in v2.24). Check with `docker compose version`.
- ~1 GB of disk for the default image; a persistent volume for `/data`.
- Docker alone builds and runs the default stack -- self-hosted, offline,
  nothing else needed. (The optional judge model download is the one
  exception; see [Enable the local model judge](#enable-the-local-model-judge-optional).)

What makes up the deployment:

| File | What it is |
|---|---|
| `Dockerfile` | Multi-stage, slim, non-root image that installs hotato from source |
| `docker-compose.yml` | The console stack by default; the workspace service (`workspace` profile), an optional judge, and a one-shot demo seeder |
| `deploy/entrypoint.sh` | Injects the bearer token from a secret/env, then starts the server |
| `deploy/healthcheck.py` | The container HEALTHCHECK (authenticated GET over loopback) |
| `deploy/seed-demo.py` | Seeds a small, clearly-labelled example dataset (optional) |
| `deploy/verify-zero-egress.sh` | Proves the default stack makes no external calls (see below) |
| `deploy/hotato.env.example` | Optional environment (token, judge model name) |

---

## Build

From the repository root:

```bash
docker compose build hotato-workspace
```

Builds `hotato-selfhost:local` from local source. Two extras build in with
build args when you need them in the workspace container:

```bash
# add a local faster-whisper ASR pass (offline once a model is cached):
docker compose build --build-arg WITH_TRANSCRIBE=1 hotato-workspace
# add the Ed25519 evidence-signing layer (cryptography):
docker compose build --build-arg WITH_SIGN=1 hotato-workspace
```

The default build installs the stdlib-only core, keeping the image small and
offline. Heavier live-capture and diarization extras run inside your own
voice pipeline instead, kept out of this container by design.

---

## Bring it up

```bash
docker compose --profile workspace up -d
```

The workspace publishes to host loopback only:

```
http://127.0.0.1:8321
```

Only `127.0.0.1:8321` is published. The container binds `0.0.0.0:8321`
internally -- the interface a published port requires, hence the expected
non-loopback-bind warning at start -- but the compose mapping
(`127.0.0.1:8321:8321`) keeps it host-loopback-only. Reach it from your
laptop via an SSH tunnel or your own reverse proxy; leave the binding
as-is.

Open the workspace with the bearer token (see
[Credentials](#credentials-and-the-bearer-token)):

```bash
# print the token the server generated on first start
docker compose exec hotato-workspace cat /data/serve/default/token
# then open http://127.0.0.1:8321/?token=<token> once in a browser
```

Health: the container's HEALTHCHECK authenticates to the server over
loopback and checks a view returns `200`; `docker compose ps` shows
`healthy` once serving.

---

## First boot: example data

Fill the five views with a small, labelled **example** dataset (two
releases, three scenarios, pass/fail/inconclusive across the five
dimensions, both direct and simulated origins) by running the one-shot
seeder:

```bash
docker compose run --rm hotato-init
```

The seeder lives in its own `workspace-demo` compose profile, so
`docker compose --profile workspace up -d` skips it; naming the service
above runs it directly. This data is labeled and scoped to itself -- it says nothing
about any agent you run. Each conversation's `origin` (direct vs
simulated) is tracked separately, so the two never mix.

> `hotato start --demo` writes a separate *sweep report* (`hotato-sweep.json`
> + HTML dashboard); this seeder instead populates the workspace itself,
> through the same public API the CLI uses.

Keep your own calls clear of the example rows by ingesting into a
**different workspace id** (the demo lives in `default`), or reset the
volume first:

```bash
# your own data in its own workspace, leaving the demo in `default`:
docker compose exec hotato-workspace hotato fleet ingest --home /data -w acme ...
# or wipe the workspace (demo + all its data) and start clean; the console's
# volumes are left alone:
docker compose rm -sf hotato-workspace && docker volume rm hotato_hotato-data
```

`python3 /opt/hotato-deploy/seed-demo.py --clear` prints the reset
guidance -- a volume reset is the reliable way to clear it, since the
registry resets at the volume level.

---

## Connect your own data

The workspace reads the registry + evidence store under `/data`. Your CLI
runs inside the same container against the same `/data`, so everything it
shows comes from calls you ingest.

Score and register a two-channel recording (caller on channel 0, agent on
channel 1): mount the folder holding your recordings, then run the CLI in
the container:

```bash
# make your recordings available at /calls inside the container
docker compose run --rm -v /path/to/your/recordings:/calls:ro \
  hotato-workspace hotato fleet ingest --home /data -w default \
  --agent support-bot /calls/one-call.wav
```

Open the workspace next: the conversation, its evidence, and any
evaluations appear in the inspector and the health view. The full lifecycle
-- register an agent, run a suite, compare releases, review failures --
uses the same `docker compose exec hotato-workspace hotato …` pattern:

```bash
docker compose exec hotato-workspace hotato fleet agent add \
  --home /data -w default --agent-id support-bot --stack vapi
docker compose exec hotato-workspace hotato fleet status --home /data -w default
```

`--home /data` points the CLI at the same registry the server serves with
`--registry /data`. Reviews and labels stay CLI-driven; the workspace stays
read-only, writing only to its own audit log.

Fetching calls from a hosted voice provider (`hotato pull` / `capture`)
reaches that provider's API with credentials you supply -- an opt-in path,
separate from the default stack, listed in [`docs/EGRESS.md`](../EGRESS.md).

---

## Enable the local model judge (optional)

The rubric lane scores a transcript against criteria with a local model.
The default judge is an Ollama daemon; enable it with the `judge` profile:

```bash
docker compose --profile workspace --profile judge up -d
```

The Ollama service stays off any published port, reachable only on the
private compose network via `HOTATO_JUDGE_ENDPOINT=http://ollama:11434`.
Pull the pinned judge model once (`qwen3:4b-instruct-2507-q4_K_M`,
`hotato rubric run`'s default, so no `--judge-model` flag needed later):

```bash
docker compose exec ollama ollama pull qwen3:4b-instruct-2507-q4_K_M
```

> **This pull downloads model weights from the internet** -- the one
> documented download. It happens once, into the `ollama-models` volume;
> after that, inference runs offline.

Run the rubric lane in the container, pointing it at a rubrics file and
transcript you supply (author one per [`docs/RUBRIC.md`](../RUBRIC.md), then
mount or copy both into `/data`). The judge hostname (`ollama`) isn't
loopback, so hotato's endpoint gate asks for `--judge-egress-opt-in` --
even though that traffic never leaves the private compose network, since
the gate keys on hostname, not on where the packet travels:

```bash
docker compose exec hotato-workspace hotato rubric run \
  --rubrics /data/rubric.json --transcript /data/transcript.json \
  --judge-egress-opt-in --judge-endpoint http://ollama:11434
```

Advisory by default: a rubric FAIL is reported but the exit code stays `0`;
add `--gate` to fail CI on a FAIL. The judge uses the pinned
`qwen3:4b-instruct-2507-q4_K_M` model pulled above; pass `--judge-model <id>` for another. The result is
model-judged (`deterministic: false`), on its own lane, apart from the
deterministic assertion counts.

### Pre-seed the judge model for an air-gapped deploy

On a connected machine, pull the model into a named volume, then move that
volume (or its backing directory) to the air-gapped host:

```bash
# on a connected machine
docker volume create ollama-models
docker run --rm -v ollama-models:/root/.ollama ollama/ollama:latest \
  sh -c "ollama serve & sleep 5 && ollama pull qwen3:4b-instruct-2507-q4_K_M"
# back up the volume and restore it as `hotato_ollama-models` on the target
docker run --rm -v ollama-models:/data -v "$PWD":/backup alpine \
  tar czf /backup/ollama-models.tgz -C /data .
```

With the model already in the volume, the air-gapped stack runs the judge
with no download.

---

## Credentials and the bearer token

Every request to the workspace is authenticated against one shared bearer
token, compared in constant time. Three ways to provide it (precedence high
to low):

1. **A Docker secret** (best): mount a secret file at
   `/run/secrets/hotato_token`; the entrypoint passes it as `--token-file`,
   keeping the token off the command line. Example `docker-compose.yml`
   addition:

   ```yaml
   services:
     hotato-workspace:
       secrets:
         - hotato_token
   secrets:
     hotato_token:
       file: ./deploy/hotato_token.txt   # chmod 0600
   ```

2. **An env var**: set `HOTATO_SERVE_TOKEN` in `deploy/hotato.env` (copied
   from `deploy/hotato.env.example`); the entrypoint writes it to a `0600`
   file in the container and passes `--token-file`, keeping it off the
   command line.

3. **Generated**: set nothing and the server generates a token with
   `secrets.token_urlsafe` on first start, stored `0600` at
   `/data/serve/default/token`; read it with
   `docker compose exec hotato-workspace cat /data/serve/default/token`.

The token file and audit log are written owner-only (`0600`). Keep
`deploy/hotato.env` and any token file `0600` on the host too, and out of
version control.

---

## Backup and restore

Everything the workspace needs lives in the `/data` volume: the registry
(SQLite), the content-addressed evidence store, the serve token, and the
audit log. Back up that one volume:

```bash
# back up hotato_hotato-data to ./hotato-data-backup.tgz
docker run --rm -v hotato_hotato-data:/data -v "$PWD":/backup alpine \
  tar czf /backup/hotato-data-backup.tgz -C /data .

# restore into a fresh volume
docker volume create hotato_hotato-data
docker run --rm -v hotato_hotato-data:/data -v "$PWD":/backup alpine \
  sh -c "cd /data && tar xzf /backup/hotato-data-backup.tgz"
```

Because the evidence store is content-addressed (sha256), a restored
artifact is the same bytes that produced the original verdict; any digest
mismatch is caught and surfaced explicitly.

---

## Upgrade

The image installs hotato from the source in this repository, so upgrading
is a rebuild:

```bash
git pull                       # or check out the release tag you want
docker compose build --pull hotato-workspace   # rebuild the image
docker compose --profile workspace up -d       # recreate the workspace container
```

The `/data` volume is untouched by a rebuild, so your registry and evidence
survive the upgrade; the registry re-asserts its (idempotent) schema on
open. Back up `/data` before a major upgrade, like any stateful service.

---

## Zero-migration promise

The `/data` registry and content-addressed evidence store use hotato's own
versioned schemas, so conversation artifacts, conversation tests, and
dashboards move with the `/data` volume to a new host and open unchanged.
Self-host is the whole QA platform, running on infrastructure you own.

---

## Air-gapped deployment

The workspace runs offline at run time, so it
works on an air-gapped host once the image is present: bring the image over
instead of pulling it on the target:

```bash
# on a connected machine
docker compose build hotato-workspace
docker save hotato-selfhost:local | gzip > hotato-selfhost.tar.gz
# move the tarball to the air-gapped host, then:
gunzip -c hotato-selfhost.tar.gz | docker load
docker compose --profile workspace up -d hotato-workspace
```

This is air-gapped once its one-time steps are done: the judge profile
needs the model pull above, unless you pre-seed the `ollama-models` volume.
With the image loaded (and the model volume pre-seeded, if you use the
judge), the whole stack runs fully offline.

---

## What "stays offline" covers

- This covers the default stack's run-time behaviour: the workspace server
  binds a listening socket and stops there, imports nothing that phones
  home, and keeps audio, traces, and evaluations on the machine. The
  workspace's own writes stay local too: its append-only audit log, plus
  the contract bundles and registry rows a pin-to-contract POST creates
  through the fleet machinery.
- The default workspace runs on a normal Docker bridge so its port can
  publish; the guarantee rests on the server's own behaviour. Verify it
  directly on your own machine, independent of any firewall:

  ```bash
  ./deploy/verify-zero-egress.sh
  ```

  It (1) confirms only `127.0.0.1:8321` is published, (2) runs the same
  image on an `internal` Docker network with egress physically removed and
  shows the workspace still answers a view with `200` -- proof the server
  needs nothing external -- and (3) lists ESTABLISHED connections inside the
  running container and confirms every one stays internal.

- **Every opt-in path that reaches the network is named explicitly.** The
  local judge talks to the in-stack Ollama over the private network (plus the
  one-time model pull); `hotato pull` / `capture` fetch calls from a
  provider you configure; a hosted judge or the pyannoteAI diarizer send
  data off-box only behind an explicit `--judge-egress-opt-in` /
  `--egress-opt-in` flag. All enumerated, command by command, in
  [`docs/EGRESS.md`](../EGRESS.md) and [`docs/THREAT-MODEL.md`](../THREAT-MODEL.md).

A capability that lacks its input for a given run returns INCONCLUSIVE --
plain and consistent, whether you self-host or not.

---

## See also

- [`docs/WORKSPACE.md`](../WORKSPACE.md): the five views, auth, and the audit log
- [`docs/EGRESS.md`](../EGRESS.md): every network call site, command by command
- [`docs/THREAT-MODEL.md`](../THREAT-MODEL.md): the offline / opt-in split and the
  workspace's threat-model row
- [`SECURITY.md`](../../SECURITY.md): posture summary and reporting a vulnerability
